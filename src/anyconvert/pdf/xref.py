"""PDF cross-reference (xref) indexing and compressed object stream resolution.

Implements complete cross-reference resolution adhering to PDF 32000-1 §7.5:
- Backwards scanning from EOF to locate startxref.
- Classic ASCII xref tables and trailer dictionaries.
- Incremental updates and multi-revision /Prev pointer traversal.
- Cross-reference streams (/Type /XRef) with /W and /Index decoding.
- Flate / PNG predictor row reversal for cross-reference stream payloads.
- Compressed object streams (/Type /ObjStm) with /N and /First parsing.
- Linear byte-scan auto-reconstruction for missing, truncated, or shifted XRef tables.
"""

from __future__ import annotations

import bisect
from collections import OrderedDict
import re
import zlib
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, cast

from anyconvert.common.reader import ByteReader
from anyconvert.exceptions import PDFObjectError, PDFSyntaxError
from anyconvert.pdf.lexer import PDFLexer, TokenType
from anyconvert.pdf.parser import (
    PDFArray,
    PDFDict,
    PDFHexString,
    PDFIndirectObject,
    PDFIndirectRef,
    PDFName,
    PDFObject,
    PDFParser,
    PDFStream,
    PDFString,
)

DEFAULT_OBJECT_CACHE_MAX_ENTRIES: int = 2048
DEFAULT_OBJECT_CACHE_MAX_BYTES: int = 32 * 1024 * 1024
DEFAULT_OBJ_STM_CACHE_MAX_ENTRIES: int = 16
DEFAULT_OBJ_STM_CACHE_MAX_BYTES: int = 16 * 1024 * 1024

_OBJ_HEADER_RE = re.compile(
    rb"(?<![0-9A-Za-z_/.])(\d+)[ \t\r\n\x00\f]+(\d+)[ \t\r\n\x00\f]+obj"
    rb"(?=$|[\x00\t\n\f\r \(\)\[\]<>/{}%])"
)
_TRAILER_RE = re.compile(rb"(?<![0-9A-Za-z_/.])trailer(?=$|[\x00\t\n\f\r <%])")
_INFO_KEYS: frozenset[str] = frozenset(
    {
        "Title",
        "Author",
        "Subject",
        "Keywords",
        "Creator",
        "Producer",
        "CreationDate",
        "ModDate",
    }
)
_TRAILER_XREF_STREAM_KEYS: Tuple[str, ...] = ("Root", "Info", "Encrypt", "ID", "Size")


def _is_inside_comment(view: memoryview, offset: int) -> bool:
    """Return True if byte offset lies after '%' on the same line."""
    i = offset - 1
    while i >= 0:
        b = view[i]
        if b == 0x0A or b == 0x0D:
            return False
        if b == 0x25:  # '%'
            return True
        i -= 1
    return False


def _offset_in_ranges(offset: int, ranges: Sequence[Tuple[int, int]]) -> bool:
    """Return True if offset falls within any sorted non-overlapping [start, end) range."""
    if not ranges:
        return False
    idx = bisect.bisect_right(ranges, (offset, float("inf"))) - 1
    if idx >= 0:
        start, end = ranges[idx]
        return start <= offset < end
    return False


@dataclass(frozen=True, slots=True)
class CacheStats:
    """Telemetry snapshot for XRefResolver bounded LRU caches."""

    object_count: int
    object_bytes: int
    object_hits: int
    object_misses: int
    object_evictions: int
    obj_stm_count: int
    obj_stm_bytes: int
    obj_stm_hits: int
    obj_stm_misses: int
    obj_stm_evictions: int


def _estimate_object_bytes(obj: PDFObject) -> int:
    """Fast shallow memory estimate in bytes for LRU cache budgeting."""
    if isinstance(obj, PDFStream):
        decoded_sz = len(obj._decoded_cache) if obj._decoded_cache is not None else 0
        return 256 + decoded_sz + len(obj.dict) * 96
    if isinstance(obj, PDFDict):
        return 128 + len(obj) * 96
    if isinstance(obj, PDFArray):
        return 64 + len(obj) * 48
    if isinstance(obj, (PDFString, PDFHexString)):
        val_sz = len(obj.value) if isinstance(obj.value, bytes) else 64
        return 64 + val_sz
    if isinstance(obj, PDFName):
        return 64 + len(obj.name)
    if isinstance(obj, (str, bytes)):
        return 64 + len(obj)
    return 64


@dataclass(frozen=True, slots=True)
class XRefEntry:
    """Represents a single cross-reference table or stream entry.

    Attributes:
        obj_id: Object identifier number.
        generation: Generation number.
        offset: Byte offset in the file (for Type 1) or next free object ID (for Type 0).
        is_free: True if the object is in the free list (Type 0).
        in_obj_stm: True if the object is stored inside a compressed /ObjStm (Type 2).
        obj_stm_id: Object ID of the containing /ObjStm stream (for Type 2).
        index_in_stm: Zero-based index within the /ObjStm (for Type 2).
    """

    obj_id: int
    generation: int
    offset: int
    is_free: bool = False
    in_obj_stm: bool = False
    obj_stm_id: Optional[int] = None
    index_in_stm: Optional[int] = None


class XRefTable:
    """Aggregated cross-reference index and trailer dictionary across all revisions."""

    __slots__ = ("entries", "trailer", "reconstructed")

    def __init__(self) -> None:
        self.entries: Dict[int, XRefEntry] = {}
        self.trailer: PDFDict = PDFDict()
        self.reconstructed: bool = False

    def add_entry(self, entry: XRefEntry) -> None:
        """Add an entry if not already present (newer revisions take precedence)."""
        if entry.obj_id not in self.entries:
            self.entries[entry.obj_id] = entry

    def set_entry(self, entry: XRefEntry) -> None:
        """Set or overwrite an entry unconditionally (for forward linear scans)."""
        self.entries[entry.obj_id] = entry

    def get_entry(self, obj_id: int) -> Optional[XRefEntry]:
        """Retrieve cross-reference entry for object ID."""
        return self.entries.get(obj_id)

    def __len__(self) -> int:
        return len(self.entries)

    def __repr__(self) -> str:
        return (
            f"XRefTable(entries_count={len(self.entries)}, "
            f"trailer_keys={list(self.trailer.keys())}, "
            f"reconstructed={self.reconstructed})"
        )


def reverse_png_predictor(data: bytes, columns: int, bpp: int = 1) -> bytes:
    """Reverse PNG row predictors (10-15) for cross-reference or image stream data.

    Args:
        data: Compressed or raw data stream with predictor bytes.
        columns: Number of bytes per row excluding the 1-byte predictor tag.
        bpp: Bytes per pixel / bytes per sample (defaults to 1 for xref).

    Returns:
        bytes: Unpredicted decoded bytes.
    """
    row_len = 1 + columns
    if len(data) % row_len != 0:
        # If not an exact multiple, return raw data as fallback
        return data

    num_rows = len(data) // row_len
    out = bytearray(num_rows * columns)
    prev_row = bytearray(columns)

    for r in range(num_rows):
        row_start = r * row_len
        pred_type = data[row_start]
        row_data = data[row_start + 1 : row_start + row_len]
        curr_row = bytearray(columns)

        if pred_type == 0:  # None
            curr_row[:] = row_data
        elif pred_type == 1:  # Sub
            for c in range(columns):
                left = curr_row[c - bpp] if c >= bpp else 0
                curr_row[c] = (row_data[c] + left) & 0xFF
        elif pred_type == 2:  # Up
            for c in range(columns):
                up = prev_row[c]
                curr_row[c] = (row_data[c] + up) & 0xFF
        elif pred_type == 3:  # Average
            for c in range(columns):
                left = curr_row[c - bpp] if c >= bpp else 0
                up = prev_row[c]
                curr_row[c] = (row_data[c] + ((left + up) >> 1)) & 0xFF
        elif pred_type == 4:  # Paeth
            for c in range(columns):
                left = curr_row[c - bpp] if c >= bpp else 0
                up = prev_row[c]
                upper_left = prev_row[c - bpp] if c >= bpp else 0

                p = left + up - upper_left
                pa = abs(p - left)
                pb = abs(p - up)
                pc = abs(p - upper_left)

                if pa <= pb and pa <= pc:
                    pr = left
                elif pb <= pc:
                    pr = up
                else:
                    pr = upper_left

                curr_row[c] = (row_data[c] + pr) & 0xFF
        else:
            curr_row[:] = row_data

        out[r * columns : (r + 1) * columns] = curr_row
        prev_row = curr_row

    return bytes(out)


class XRefResolver:
    """Resolves cross-reference tables, xref streams, and compressed object streams.

    Maintains dual-limit (entry count and estimated byte budget) bounded LRU caches
    for parsed indirect objects and decompressed ``/ObjStm`` offset indices so giant
    documents stay within predictable memory limits.
    """

    __slots__ = (
        "_reader",
        "_table",
        "_obj_stm_cache",
        "_obj_stm_sizes",
        "_obj_stm_bytes",
        "_obj_stm_hits",
        "_obj_stm_misses",
        "_obj_stm_evictions",
        "_max_obj_stm_cache",
        "_max_obj_stm_bytes",
        "_object_cache",
        "_object_sizes",
        "_object_bytes",
        "_object_hits",
        "_object_misses",
        "_object_evictions",
        "_max_cache_objects",
        "_max_cache_bytes",
        "_resolving_obj_stms",
    )

    def __init__(
        self,
        reader: ByteReader | bytes | bytearray | memoryview,
        *,
        max_cache_objects: int = DEFAULT_OBJECT_CACHE_MAX_ENTRIES,
        max_cache_bytes: int = DEFAULT_OBJECT_CACHE_MAX_BYTES,
        max_obj_stm_cache: int = DEFAULT_OBJ_STM_CACHE_MAX_ENTRIES,
        max_obj_stm_bytes: int = DEFAULT_OBJ_STM_CACHE_MAX_BYTES,
    ) -> None:
        """Initialize XRefResolver with byte data source and bounded LRU cache limits."""
        if max_cache_objects < 0:
            raise ValueError(f"max_cache_objects must be >= 0, got {max_cache_objects}")
        if max_cache_bytes < 0:
            raise ValueError(f"max_cache_bytes must be >= 0, got {max_cache_bytes}")
        if max_obj_stm_cache < 0:
            raise ValueError(f"max_obj_stm_cache must be >= 0, got {max_obj_stm_cache}")
        if max_obj_stm_bytes < 0:
            raise ValueError(f"max_obj_stm_bytes must be >= 0, got {max_obj_stm_bytes}")

        self._reader: ByteReader = (
            reader if isinstance(reader, ByteReader) else ByteReader(reader)
        )
        self._table: Optional[XRefTable] = None

        self._max_obj_stm_cache: int = max_obj_stm_cache
        self._max_obj_stm_bytes: int = max_obj_stm_bytes
        # Lazy /ObjStm index: obj_stm_id -> (decompressed_view, {obj_id: (abs_start, abs_end)})
        self._obj_stm_cache: OrderedDict[int, Tuple[memoryview, Dict[int, Tuple[int, int]]]] = OrderedDict()
        self._obj_stm_sizes: Dict[int, int] = {}
        self._obj_stm_bytes: int = 0
        self._obj_stm_hits: int = 0
        self._obj_stm_misses: int = 0
        self._obj_stm_evictions: int = 0

        self._max_cache_objects: int = max_cache_objects
        self._max_cache_bytes: int = max_cache_bytes
        self._object_cache: OrderedDict[int, PDFObject] = OrderedDict()
        self._object_sizes: Dict[int, int] = {}
        self._object_bytes: int = 0
        self._object_hits: int = 0
        self._object_misses: int = 0
        self._object_evictions: int = 0
        self._resolving_obj_stms: Set[int] = set()

    @property
    def reader(self) -> ByteReader:
        """Underlying byte reader."""
        return self._reader

    @property
    def cache_stats(self) -> CacheStats:
        """Return a snapshot of object and /ObjStm LRU cache utilization."""
        return CacheStats(
            object_count=len(self._object_cache),
            object_bytes=self._object_bytes,
            object_hits=self._object_hits,
            object_misses=self._object_misses,
            object_evictions=self._object_evictions,
            obj_stm_count=len(self._obj_stm_cache),
            obj_stm_bytes=self._obj_stm_bytes,
            obj_stm_hits=self._obj_stm_hits,
            obj_stm_misses=self._obj_stm_misses,
            obj_stm_evictions=self._obj_stm_evictions,
        )

    def clear_caches(self) -> None:
        """Release all cached indirect objects, stream decode caches, and /ObjStm views."""
        for cached_obj in self._object_cache.values():
            if isinstance(cached_obj, PDFStream):
                cached_obj.release_decoded_cache()
        self._object_cache.clear()
        self._object_sizes.clear()
        self._object_bytes = 0

        for view, _ in self._obj_stm_cache.values():
            try:
                view.release()
            except (ValueError, BufferError):
                pass
        self._obj_stm_cache.clear()
        self._obj_stm_sizes.clear()
        self._obj_stm_bytes = 0

    def _cache_get_object(self, obj_id: int) -> Optional[PDFObject]:
        obj = self._object_cache.get(obj_id)
        if obj is not None:
            self._object_cache.move_to_end(obj_id)
            self._object_hits += 1
            return obj
        self._object_misses += 1
        return None

    def _cache_put_object(self, obj_id: int, obj: PDFObject) -> None:
        if self._max_cache_objects == 0 or self._max_cache_bytes == 0:
            return
        est = _estimate_object_bytes(obj)
        if est > self._max_cache_bytes:
            return

        if obj_id in self._object_cache:
            old_sz = self._object_sizes.pop(obj_id, 0)
            self._object_bytes = max(0, self._object_bytes - old_sz)
            self._object_cache[obj_id] = obj
            self._object_sizes[obj_id] = est
            self._object_bytes += est
            self._object_cache.move_to_end(obj_id)
            return

        while self._object_cache and (
            len(self._object_cache) >= self._max_cache_objects
            or self._object_bytes + est > self._max_cache_bytes
        ):
            evict_id, evict_obj = self._object_cache.popitem(last=False)
            evict_sz = self._object_sizes.pop(evict_id, 0)
            self._object_bytes = max(0, self._object_bytes - evict_sz)
            self._object_evictions += 1
            if isinstance(evict_obj, PDFStream):
                evict_obj.release_decoded_cache()

        self._object_cache[obj_id] = obj
        self._object_sizes[obj_id] = est
        self._object_bytes += est

    def _cache_get_obj_stm(
        self, obj_stm_id: int
    ) -> Optional[Tuple[memoryview, Dict[int, Tuple[int, int]]]]:
        entry = self._obj_stm_cache.get(obj_stm_id)
        if entry is not None:
            self._obj_stm_cache.move_to_end(obj_stm_id)
            self._obj_stm_hits += 1
            return entry
        self._obj_stm_misses += 1
        return None

    def _cache_put_obj_stm(
        self,
        obj_stm_id: int,
        entry: Tuple[memoryview, Dict[int, Tuple[int, int]]],
    ) -> None:
        if self._max_obj_stm_cache == 0 or self._max_obj_stm_bytes == 0:
            return
        uncompressed_view, offsets_map = entry
        est = len(uncompressed_view) + len(offsets_map) * 80 + 256
        if est > self._max_obj_stm_bytes:
            return

        if obj_stm_id in self._obj_stm_cache:
            old_sz = self._obj_stm_sizes.pop(obj_stm_id, 0)
            self._obj_stm_bytes = max(0, self._obj_stm_bytes - old_sz)
            self._obj_stm_cache[obj_stm_id] = entry
            self._obj_stm_sizes[obj_stm_id] = est
            self._obj_stm_bytes += est
            self._obj_stm_cache.move_to_end(obj_stm_id)
            return

        while self._obj_stm_cache and (
            len(self._obj_stm_cache) >= self._max_obj_stm_cache
            or self._obj_stm_bytes + est > self._max_obj_stm_bytes
        ):
            evict_id, (evict_view, _) = self._obj_stm_cache.popitem(last=False)
            evict_sz = self._obj_stm_sizes.pop(evict_id, 0)
            self._obj_stm_bytes = max(0, self._obj_stm_bytes - evict_sz)
            self._obj_stm_evictions += 1
            try:
                evict_view.release()
            except (ValueError, BufferError):
                pass

        self._obj_stm_cache[obj_stm_id] = entry
        self._obj_stm_sizes[obj_stm_id] = est
        self._obj_stm_bytes += est

    def close(self) -> None:
        """Release cached objects, /ObjStm buffers, and underlying reader resources."""
        self.clear_caches()
        self._reader.close()

    @property
    def table(self) -> XRefTable:
        """Cross-reference table (lazily loaded on first access)."""
        if self._table is None:
            self._table = self.load_xref_table()
        return self._table

    @property
    def is_reconstructed(self) -> bool:
        """Return True if the active cross-reference table was auto-reconstructed."""
        return self.table.reconstructed

    def locate_startxref(self) -> int:
        """Scan backwards from EOF to locate startxref pointer.

        Returns:
            int: Byte offset of the primary cross-reference section.

        Raises:
            PDFSyntaxError: If startxref keyword or pointer is missing.
        """
        reader = self._reader
        # Search in the last 4096 bytes of the file
        search_start = max(0, reader.length - 4096)
        idx = reader.rfind(b"startxref", start=search_start)
        if idx == -1:
            # Fallback search across entire file
            idx = reader.rfind(b"startxref")
            if idx == -1:
                raise PDFSyntaxError("Missing 'startxref' keyword in PDF trailer")

        # Parse integer offset following 'startxref'
        sub_reader = reader.sub_reader(idx + len(b"startxref"), reader.length)
        lexer = PDFLexer(sub_reader)
        tok = lexer.next_token()

        if tok.type != TokenType.NUMBER or not isinstance(tok.value, int):
            raise PDFSyntaxError(
                f"Expected integer offset after startxref at {idx}, got {tok}",
                offset=idx,
            )

        return int(tok.value)

    def load_xref_table(self) -> XRefTable:
        """Traverse all cross-reference sections, falling back to linear reconstruction."""
        try:
            table = XRefTable()
            visited_offsets: Set[int] = set()

            start_offset = self.locate_startxref()
            if start_offset <= 0 or start_offset >= self._reader.length:
                raise PDFSyntaxError(
                    f"Invalid startxref offset {start_offset} for length {self._reader.length}",
                    offset=start_offset,
                )
            next_offset: Optional[int] = start_offset

            while next_offset is not None:
                if next_offset <= 0 or next_offset >= self._reader.length:
                    raise PDFSyntaxError(
                        f"Invalid /Prev xref offset {next_offset} for length {self._reader.length}",
                        offset=next_offset,
                    )
                if next_offset in visited_offsets:
                    break  # Prevent circular revision loop
                visited_offsets.add(next_offset)

                self._reader.seek(next_offset)
                self._reader.skip_whitespace()

                # Determine whether this offset points to a classic 'xref' or an XRef stream
                if self._reader.match(b"xref"):
                    prev = self._parse_classic_xref(table, next_offset)
                else:
                    prev = self._parse_stream_xref(table, next_offset)

                next_offset = prev

            if not any(not e.is_free for e in table.entries.values()):
                raise PDFSyntaxError("Cross-reference table contains no live object entries")

            return table
        except (PDFSyntaxError, PDFObjectError, EOFError, ValueError, TypeError, zlib.error):
            return self.reconstruct_xref_table()

    def repair_xref_table(self) -> XRefTable:
        """Force linear reconstruction of the XRef table and clear stale caches."""
        rebuilt = self.reconstruct_xref_table()
        self._table = rebuilt
        self.clear_caches()
        return rebuilt

    def reconstruct_xref_table(self) -> XRefTable:
        """Rebuild the cross-reference table and trailer via a linear byte scan.

        Scans forward for valid ``N G obj`` indirect object definitions while
        skipping comments and stream payloads, unpacks any ``/Type /ObjStm``
        compressed object streams, and recovers trailer keys (including ``/Root``,
        ``/Info``, and ``/Encrypt``) from any readable trailer dicts or object types.

        Raises:
            PDFSyntaxError: If no valid PDF indirect objects exist in the buffer.
        """
        view = self._reader.view
        length = len(view)
        table = XRefTable()
        obj_offsets: Dict[int, int] = {}
        stream_ranges: List[Tuple[int, int]] = []
        catalog_ref: Optional[PDFIndirectRef] = None
        info_ref: Optional[PDFIndirectRef] = None
        encrypt_ref: Optional[PDFIndirectRef] = None
        xref_stream_dicts: List[Tuple[int, PDFDict]] = []
        obj_stm_candidates: Dict[int, Tuple[int, PDFStream]] = {}

        def _classify_dict(d: PDFDict, ref: PDFIndirectRef) -> None:
            nonlocal catalog_ref, info_ref, encrypt_ref
            type_val = d.get("Type")
            if type_val == PDFName("Catalog"):
                catalog_ref = ref
            elif d.get("Filter") == PDFName("Standard") or all(
                k in d for k in ("V", "R", "O", "U")
            ):
                encrypt_ref = ref
            elif type_val is None and any(k in d for k in _INFO_KEYS):
                info_ref = ref

        pos = 0
        while pos < length:
            m = _OBJ_HEADER_RE.search(view, pos)
            if m is None:
                break

            obj_start = m.start(1)
            if _is_inside_comment(view, obj_start):
                pos = m.end()
                continue

            obj_id = int(m.group(1))
            gen = int(m.group(2))
            if obj_id <= 0 or gen < 0 or gen > 65535:
                pos = m.end()
                continue

            self._reader.seek(obj_start)
            try:
                parsed = PDFParser(self._reader, lenient=False).parse_object()
            except (PDFSyntaxError, EOFError, ValueError):
                if self._reader.find(b"endobj", start=m.end()) == -1:
                    pos = m.end()
                    continue
                self._reader.seek(obj_start)
                try:
                    parsed = PDFParser(self._reader, lenient=True).parse_object()
                except (PDFSyntaxError, EOFError, ValueError):
                    pos = m.end()
                    continue

            if not isinstance(parsed, PDFIndirectObject) or parsed.obj_id != obj_id:
                pos = m.end()
                continue

            end_pos = max(m.end(), self._reader.pos)
            table.set_entry(
                XRefEntry(
                    obj_id=obj_id,
                    generation=gen,
                    offset=obj_start,
                    is_free=False,
                )
            )
            obj_offsets[obj_id] = obj_start

            val = parsed.value
            if isinstance(val, PDFDict):
                _classify_dict(val, PDFIndirectRef(obj_id, gen))
            elif isinstance(val, PDFStream):
                stream_ranges.append((obj_start, end_pos))
                sdict = val.dict
                type_val = sdict.get("Type")
                if type_val == PDFName("XRef"):
                    xref_stream_dicts.append((obj_start, sdict))
                elif type_val == PDFName("ObjStm"):
                    obj_stm_candidates[obj_id] = (obj_start, val)

            pos = end_pos

        # Unpack any compressed /Type /ObjStm streams discovered during the scan
        for stm_id, (stm_offset, stm_obj) in obj_stm_candidates.items():
            num_objects = stm_obj.dict.get("N")
            first_offset = stm_obj.dict.get("First")
            if (
                not isinstance(num_objects, int)
                or not isinstance(first_offset, int)
                or num_objects < 0
                or first_offset < 0
            ):
                continue

            try:
                uncompressed = stm_obj.decode(resolver=None, cache=False)
            except Exception:
                continue

            header_reader = ByteReader(uncompressed)
            lexer = PDFLexer(header_reader)
            entries: List[Tuple[int, int]] = []
            for _ in range(num_objects):
                tok_id = lexer.next_token()
                tok_off = lexer.next_token()
                if tok_id.type != TokenType.NUMBER or tok_off.type != TokenType.NUMBER:
                    break
                entries.append((int(tok_id.value), int(tok_off.value)))

            total_len = len(uncompressed)
            for idx, (inner_id, rel_off) in enumerate(entries):
                if inner_id <= 0:
                    continue
                if inner_id not in obj_offsets or stm_offset >= obj_offsets[inner_id]:
                    table.set_entry(
                        XRefEntry(
                            obj_id=inner_id,
                            generation=0,
                            offset=0,
                            is_free=False,
                            in_obj_stm=True,
                            obj_stm_id=stm_id,
                            index_in_stm=idx,
                        )
                    )
                    obj_offsets[inner_id] = stm_offset

                if catalog_ref is None or info_ref is None or encrypt_ref is None:
                    abs_start = first_offset + rel_off
                    abs_end = (
                        first_offset + entries[idx + 1][1]
                        if idx + 1 < len(entries)
                        else total_len
                    )
                    if 0 <= abs_start < abs_end <= total_len:
                        try:
                            inner_val = PDFParser(
                                ByteReader(uncompressed[abs_start:abs_end])
                            ).parse_object()
                        except Exception:
                            continue
                        if isinstance(inner_val, PDFDict):
                            _classify_dict(inner_val, PDFIndirectRef(inner_id, 0))

        if not table.entries:
            raise PDFSyntaxError(
                "Cannot reconstruct XRef table: no valid PDF objects found"
            )

        # Recover trailer metadata from readable trailer dicts and /Type /XRef streams
        candidate_trailers: List[Tuple[int, PDFDict, bool]] = []
        for tm in _TRAILER_RE.finditer(view):
            t_start = tm.start()
            if _offset_in_ranges(t_start, stream_ranges) or _is_inside_comment(
                view, t_start
            ):
                continue
            self._reader.seek(tm.end())
            self._reader.skip_whitespace_and_comments()
            try:
                t_obj = PDFParser(self._reader).parse_object()
            except (PDFSyntaxError, EOFError, ValueError):
                continue
            if isinstance(t_obj, PDFDict):
                candidate_trailers.append((t_start, t_obj, False))

        for off, xdict in xref_stream_dicts:
            candidate_trailers.append((off, xdict, True))

        # Newer revision offsets take precedence
        candidate_trailers.sort(key=lambda item: item[0], reverse=True)
        for _, tdict, is_xref_stream in candidate_trailers:
            if is_xref_stream:
                for k in _TRAILER_XREF_STREAM_KEYS:
                    if k in tdict and k not in table.trailer:
                        table.trailer[k] = tdict[k]
            else:
                for k, v in tdict.items():
                    if k == "Prev":
                        continue
                    if k not in table.trailer:
                        table.trailer[k] = v

        # Replace stale /Root pointing to a non-existent object
        root_val = table.trailer.get("Root")
        if isinstance(root_val, PDFIndirectRef) and root_val.obj_id not in table.entries:
            if catalog_ref is not None:
                table.trailer["Root"] = catalog_ref
            else:
                del table.trailer["Root"]

        if "Root" not in table.trailer and catalog_ref is not None:
            table.trailer["Root"] = catalog_ref
        if "Info" not in table.trailer and info_ref is not None:
            table.trailer["Info"] = info_ref
        if "Encrypt" not in table.trailer and encrypt_ref is not None:
            table.trailer["Encrypt"] = encrypt_ref

        min_size = max(table.entries.keys()) + 1
        existing_size = table.trailer.get("Size")
        if not isinstance(existing_size, int) or existing_size < min_size:
            table.trailer["Size"] = min_size

        table.reconstructed = True
        return table

    def _parse_classic_xref(self, table: XRefTable, offset: int) -> Optional[int]:
        """Parse classic ASCII xref table and trailer at offset."""
        reader = self._reader
        reader.seek(offset)
        reader.skip_whitespace()

        if not reader.match(b"xref", consume=True):
            raise PDFSyntaxError(f"Expected 'xref' at offset {offset}", offset=offset)

        # Parse subsections
        while True:
            reader.skip_whitespace_and_comments()
            if reader.match(b"trailer"):
                break

            if reader.is_eof:
                raise PDFSyntaxError(
                    f"Truncated classic xref table at offset {reader.pos}",
                    offset=reader.pos,
                )

            # Read subsection header: start_id count
            header_line = reader.read_line().decode("ascii", errors="replace").strip()
            if not header_line:
                continue

            parts = header_line.split()
            if len(parts) != 2:
                raise PDFSyntaxError(
                    f"Invalid xref subsection header '{header_line}' at offset {reader.pos}",
                    offset=reader.pos,
                )

            try:
                start_id = int(parts[0])
                count = int(parts[1])
            except ValueError as err:
                raise PDFSyntaxError(
                    f"Non-integer xref subsection header '{header_line}'",
                    offset=reader.pos,
                ) from err

            if start_id < 0 or count < 0:
                raise PDFSyntaxError(
                    f"Negative xref subsection header {start_id} {count}",
                    offset=reader.pos,
                )

            # Read count entries (supports standard 20-byte CRLF/SP+LF and 19-byte LF lines)
            for i in range(count):
                if reader.is_eof:
                    raise PDFSyntaxError(
                        f"Truncated xref subsection at entry {start_id + i}",
                        offset=reader.pos,
                    )
                entry_line = reader.read_line()
                line_str = entry_line.decode("ascii", errors="replace").strip()
                tokens = line_str.split()
                if len(tokens) < 3 or tokens[2] not in ("f", "n"):
                    raise PDFSyntaxError(
                        f"Malformed xref entry '{line_str}' at offset {reader.pos}",
                        offset=reader.pos,
                    )

                try:
                    ent_offset = int(tokens[0])
                    ent_gen = int(tokens[1])
                except ValueError as err:
                    raise PDFSyntaxError(
                        f"Invalid numeric xref entry '{line_str}'",
                        offset=reader.pos,
                    ) from err

                if ent_offset < 0 or ent_gen < 0:
                    raise PDFSyntaxError(
                        f"Negative xref entry values '{line_str}'",
                        offset=reader.pos,
                    )

                obj_id = start_id + i
                is_free = tokens[2] == "f"
                entry = XRefEntry(
                    obj_id=obj_id,
                    generation=ent_gen,
                    offset=ent_offset,
                    is_free=is_free,
                )
                table.add_entry(entry)

        # Parse trailer
        reader.skip_whitespace_and_comments()
        if not reader.match(b"trailer", consume=True):
            raise PDFSyntaxError(
                f"Missing 'trailer' keyword after classic xref at offset {reader.pos}",
                offset=reader.pos,
            )

        reader.skip_whitespace_and_comments()
        parser = PDFParser(reader)
        trailer_obj = parser.parse_object()
        if not isinstance(trailer_obj, PDFDict):
            raise PDFSyntaxError(
                f"Expected trailer dictionary, got {type(trailer_obj).__name__}",
                offset=reader.pos,
            )

        # Merge into table trailer (first read trailer values take precedence)
        for k, v in trailer_obj.items():
            if k not in table.trailer:
                table.trailer[k] = v

        # Follow /Prev pointer if present
        prev_val = trailer_obj.get("Prev")
        if isinstance(prev_val, int):
            return prev_val

        return None

    def _parse_stream_xref(self, table: XRefTable, offset: int) -> Optional[int]:
        """Parse cross-reference stream (/Type /XRef) at offset."""
        self._reader.seek(offset)
        parser = PDFParser(self._reader)
        obj = parser.parse_object()

        if not isinstance(obj, PDFIndirectObject) or not isinstance(obj.value, PDFStream):
            raise PDFSyntaxError(
                f"Expected XRef stream at offset {offset}, got {type(obj).__name__}",
                offset=offset,
            )

        stream: PDFStream = obj.value
        sdict: PDFDict = stream.dict

        if "Type" in sdict and sdict.get("Type") != PDFName("XRef"):
            raise PDFSyntaxError(
                f"Expected /Type /XRef stream at offset {offset}, got {sdict.get('Type')}",
                offset=offset,
            )

        # Merge trailer dictionary entries
        for k, v in sdict.items():
            if k not in table.trailer:
                table.trailer[k] = v

        # Read /W array: [w0, w1, w2]
        w_array = sdict.get("W")
        if not isinstance(w_array, (list, PDFArray)) or len(w_array) < 3:
            raise PDFSyntaxError("XRef stream missing or invalid /W array", offset=offset)

        try:
            w0 = int(w_array[0])
            w1 = int(w_array[1])
            w2 = int(w_array[2])
        except (TypeError, ValueError) as err:
            raise PDFSyntaxError(
                f"XRef stream /W array contains non-integer values at offset {offset}",
                offset=offset,
            ) from err
        entry_size = w0 + w1 + w2
        if w0 < 0 or w1 < 0 or w2 < 0 or entry_size <= 0:
            raise PDFSyntaxError(
                f"Invalid XRef stream /W field widths [{w0}, {w1}, {w2}]",
                offset=offset,
            )

        # Read /Index array: pairs [start_id, count, ...]
        index_array = sdict.get("Index")
        ranges: List[Tuple[int, int]] = []

        if isinstance(index_array, (list, PDFArray)):
            for i in range(0, len(index_array), 2):
                if i + 1 < len(index_array):
                    try:
                        r_start = int(index_array[i])
                        r_count = int(index_array[i + 1])
                    except (TypeError, ValueError) as err:
                        raise PDFSyntaxError(
                            f"XRef stream /Index array contains non-integer values at offset {offset}",
                            offset=offset,
                        ) from err
                    if r_count > 0:
                        ranges.append((r_start, r_count))
        else:
            # Default is [0, Size]
            size_val = sdict.get("Size")
            if isinstance(size_val, int):
                ranges.append((0, size_val))

        # Decompress stream data
        raw_data = stream.get_raw_bytes()
        filter_val = sdict.get("Filter")

        decompressed: bytes
        if filter_val == PDFName("FlateDecode") or filter_val == "FlateDecode":
            try:
                decompressed = zlib.decompress(raw_data)
            except Exception as err:
                raise PDFSyntaxError(f"Failed to decompress XRef stream at {offset}: {err}") from err
        else:
            decompressed = raw_data

        # Check for /DecodeParms with Predictor
        dec_parms = sdict.get("DecodeParms")
        if isinstance(dec_parms, PDFDict):
            predictor = dec_parms.get("Predictor", 1)
            columns = dec_parms.get("Columns", entry_size)
            if isinstance(predictor, int) and predictor >= 10:
                decompressed = reverse_png_predictor(decompressed, columns=int(columns), bpp=1)

        # Parse binary entries
        data_len = len(decompressed)
        data_pos = 0

        for start_id, count in ranges:
            for i in range(count):
                if data_pos + entry_size > data_len:
                    break

                # Field 1: Type (default is 1 if w0 == 0)
                f0 = 1
                if w0 > 0:
                    f0 = int.from_bytes(decompressed[data_pos : data_pos + w0], "big")
                    data_pos += w0

                # Field 2: Offset or ObjStm ID
                f1 = 0
                if w1 > 0:
                    f1 = int.from_bytes(decompressed[data_pos : data_pos + w1], "big")
                    data_pos += w1

                # Field 3: Generation or Index within ObjStm
                f2 = 0
                if w2 > 0:
                    f2 = int.from_bytes(decompressed[data_pos : data_pos + w2], "big")
                    data_pos += w2

                obj_id = start_id + i

                if f0 == 0:  # Free object
                    table.add_entry(
                        XRefEntry(obj_id=obj_id, generation=f2, offset=f1, is_free=True)
                    )
                elif f0 == 1:  # Normal uncompressed object
                    table.add_entry(
                        XRefEntry(obj_id=obj_id, generation=f2, offset=f1, is_free=False)
                    )
                elif f0 == 2:  # Compressed in object stream
                    table.add_entry(
                        XRefEntry(
                            obj_id=obj_id,
                            generation=0,
                            offset=0,
                            is_free=False,
                            in_obj_stm=True,
                            obj_stm_id=f1,
                            index_in_stm=f2,
                        )
                    )

        # Follow /Prev pointer if present
        prev_val = sdict.get("Prev")
        if isinstance(prev_val, int):
            return prev_val

        return None

    def resolve_object(self, obj_id: int) -> PDFObject:
        """Resolve and return the PDFObject corresponding to obj_id.

        Args:
            obj_id: Indirect object ID.

        Returns:
            PDFObject: Parsed object.

        Raises:
            PDFObjectError: If object ID does not exist in xref table or cannot be read.
        """
        cached = self._cache_get_object(obj_id)
        if cached is not None:
            return cached

        entry = self.table.get_entry(obj_id)
        if entry is None or entry.is_free:
            raise PDFObjectError(f"Object {obj_id} not found in cross-reference table", obj_id=obj_id)

        obj: PDFObject

        # Case 1: Compressed within an /ObjStm
        if entry.in_obj_stm:
            assert entry.obj_stm_id is not None
            assert entry.index_in_stm is not None
            try:
                obj = self._resolve_from_obj_stm(
                    entry.obj_stm_id, obj_id, entry.index_in_stm
                )
            except (PDFSyntaxError, PDFObjectError, EOFError, ValueError, zlib.error):
                if not self.table.reconstructed:
                    try:
                        self.repair_xref_table()
                    except PDFSyntaxError as err:
                        raise PDFObjectError(
                            f"Failed to resolve compressed object {obj_id}",
                            obj_id=obj_id,
                        ) from err
                    return self.resolve_object(obj_id)
                raise
            self._cache_put_object(obj_id, obj)
            return obj

        # Case 2: Standard uncompressed object at file offset
        parsed: Optional[PDFObject] = None
        if 0 <= entry.offset < self._reader.length:
            self._reader.seek(entry.offset)
            parser = PDFParser(self._reader)
            try:
                parsed = parser.parse_object()
            except (PDFSyntaxError, EOFError, ValueError):
                parsed = None

        if not isinstance(parsed, PDFIndirectObject) or parsed.obj_id != obj_id:
            if not self.table.reconstructed:
                try:
                    self.repair_xref_table()
                except PDFSyntaxError as err:
                    raise PDFObjectError(
                        f"Failed to parse object {obj_id} at offset {entry.offset}",
                        obj_id=obj_id,
                    ) from err
                return self.resolve_object(obj_id)
            raise PDFObjectError(
                f"Failed to parse object {obj_id} at offset {entry.offset}",
                obj_id=obj_id,
            )

        obj = cast(PDFObject, parsed.value)
        self._cache_put_object(obj_id, obj)
        return obj

    def _resolve_from_obj_stm(
        self, obj_stm_id: int, target_obj_id: int, index_in_stm: int
    ) -> PDFObject:
        """Lazily resolve a single object stored inside a compressed /Type /ObjStm stream."""
        if obj_stm_id in self._resolving_obj_stms or obj_stm_id == target_obj_id:
            raise PDFObjectError(
                f"Circular /ObjStm reference detected for object {obj_stm_id}",
                obj_id=obj_stm_id,
            )

        index_entry = self._cache_get_obj_stm(obj_stm_id)
        if index_entry is None:
            self._resolving_obj_stms.add(obj_stm_id)
            try:
                stm_obj = self.resolve_object(obj_stm_id)
            finally:
                self._resolving_obj_stms.discard(obj_stm_id)

            if not isinstance(stm_obj, PDFStream):
                raise PDFObjectError(
                    f"Object {obj_stm_id} expected to be /ObjStm stream, got {type(stm_obj).__name__}",
                    obj_id=obj_stm_id,
                )

            sdict = stm_obj.dict
            num_objects = sdict.get("N")
            first_offset = sdict.get("First")

            if (
                not isinstance(num_objects, int)
                or not isinstance(first_offset, int)
                or num_objects < 0
                or first_offset < 0
            ):
                raise PDFObjectError(
                    f"/ObjStm {obj_stm_id} missing or invalid /N or /First parameters",
                    obj_id=obj_stm_id,
                )

            uncompressed = stm_obj.decode(resolver=self, cache=False)
            uncompressed_view = memoryview(uncompressed).toreadonly()

            # Parse only the integer header table [obj_id, relative_offset]
            header_reader = ByteReader(uncompressed_view)
            lexer = PDFLexer(header_reader)

            entries: List[Tuple[int, int]] = []
            max_pairs = min(num_objects, len(uncompressed_view) // 2 + 1)
            for _ in range(max_pairs):
                tok_id = lexer.next_token()
                tok_off = lexer.next_token()
                if tok_id.type != TokenType.NUMBER or tok_off.type != TokenType.NUMBER:
                    break
                entries.append((int(tok_id.value), int(tok_off.value)))

            offsets_map: Dict[int, Tuple[int, int]] = {}
            total_len = len(uncompressed_view)
            for i, (oid, rel_off) in enumerate(entries):
                abs_start = first_offset + rel_off
                abs_end = (
                    first_offset + entries[i + 1][1]
                    if i + 1 < len(entries)
                    else total_len
                )
                offsets_map[oid] = (abs_start, abs_end)

            index_entry = (uncompressed_view, offsets_map)
            self._cache_put_obj_stm(obj_stm_id, index_entry)

        uncompressed_view, offsets_map = index_entry
        span = offsets_map.get(target_obj_id)
        if span is None:
            raise PDFObjectError(
                f"Object {target_obj_id} not found in /ObjStm {obj_stm_id}",
                obj_id=target_obj_id,
            )

        abs_start, abs_end = span
        if not (0 <= abs_start <= abs_end <= len(uncompressed_view)):
            raise PDFObjectError(
                f"Invalid /ObjStm {obj_stm_id} slice [{abs_start}:{abs_end}] for object {target_obj_id}",
                obj_id=target_obj_id,
            )

        # Demand-driven: parse ONLY the requested object from the zero-copy slice
        obj_reader = ByteReader(uncompressed_view[abs_start:abs_end])
        parser = PDFParser(obj_reader)
        obj_val = parser.parse_object()
        if obj_val is None:
            raise PDFObjectError(
                f"Failed to parse object {target_obj_id} from /ObjStm {obj_stm_id}",
                obj_id=target_obj_id,
            )
        return obj_val

    def dereference(self, obj: Any) -> Any:
        """Resolve PDFIndirectRef iteratively to its concrete underlying value."""
        curr: Any = obj
        seen: Set[int] = set()
        while isinstance(curr, PDFIndirectRef):
            if curr.obj_id in seen:
                raise PDFObjectError(
                    f"Circular indirect reference cycle detected at object {curr.obj_id}",
                    obj_id=curr.obj_id,
                )
            seen.add(curr.obj_id)
            curr = self.resolve_object(curr.obj_id)
        return curr
