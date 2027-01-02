"""PDF document high-level object model and catalog/page tree resolver.

Provides access to document metadata, catalog, encryption dictionary,
and hierarchical page tree traversal with attribute inheritance.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import pathlib
import re
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union

from anyconvert.common.reader import BitReader, ByteReader
from anyconvert.exceptions import (
    PDFError,
    PDFObjectError,
    PDFPasswordRequiredError,
    PDFSecurityError,
    PDFSyntaxError,
)
from anyconvert.ir.model import OutlineItem
from anyconvert.pdf.crypto.handler import SecurityHandler
from anyconvert.pdf.parser import (
    PDFArray,
    PDFDict,
    PDFHexString,
    PDFIndirectObject,
    PDFIndirectRef,
    PDFName,
    PDFNull,
    PDFObject,
    PDFParser,
    PDFStream,
    PDFString,
)
from anyconvert.pdf.xref import XRefResolver


MAX_PAGE_TREE_DEPTH: int = 64
MAX_TRUSTED_PAGE_COUNT: int = 100_000
MAX_OUTLINE_DEPTH: int = 32
MAX_OUTLINE_ITEMS: int = 10_000


_HINT_TABLE_KEYS: Tuple[str, ...] = ("S", "T", "O", "A", "E", "V", "I", "C", "L", "R", "B")


@dataclass(frozen=True, slots=True)
class LinearizationInfo:
    """Linearization parameter dictionary metadata (ISO 32000-1 Annex F.2)."""

    version: float
    file_length: int
    primary_hint_offset: int
    primary_hint_length: int
    overflow_hint_offset: Optional[int]
    overflow_hint_length: Optional[int]
    first_page_obj_id: int
    first_page_end_offset: int
    page_count: int
    main_xref_offset: int
    first_page_index: int
    obj_id: int
    is_valid_length: bool


@dataclass(frozen=True, slots=True)
class PageOffsetHintHeader:
    """Page offset hint table header (ISO 32000-1 Annex F.4.2 Table F.3)."""

    least_objects_per_page: int
    first_page_object_offset: int
    bits_delta_objects: int
    least_page_length: int
    bits_delta_page_length: int
    least_content_offset: int
    bits_delta_content_offset: int
    least_content_length: int
    bits_delta_content_length: int
    bits_shared_object_count: int
    bits_shared_object_id: int
    bits_numerator: int
    denominator: int


@dataclass(frozen=True, slots=True)
class PageHintEntry:
    """Decoded page offset hint entry for a single page."""

    page_index: int
    num_objects: int
    byte_offset: int
    byte_length: int
    content_offset: int
    content_length: int
    shared_object_indices: Tuple[int, ...]
    shared_object_numerators: Tuple[int, ...]


@dataclass(frozen=True, slots=True)
class SharedObjectHintHeader:
    """Shared object hint table header (ISO 32000-1 Annex F.4.3 Table F.5)."""

    first_shared_obj_id: int
    first_shared_obj_offset: int
    num_first_page_shared: int
    total_shared_entries: int
    bits_objects_per_group: int
    least_group_length: int
    bits_delta_group_length: int


@dataclass(frozen=True, slots=True)
class SharedObjectHintEntry:
    """Decoded shared object group entry."""

    index: int
    byte_length: int
    num_objects: int
    has_signature: bool


@dataclass(frozen=True, slots=True)
class PrimaryHintTable:
    """Parsed primary hint stream containing page offset and optional shared object tables."""

    page_header: PageOffsetHintHeader
    pages: Tuple[PageHintEntry, ...]
    shared_header: Optional[SharedObjectHintHeader]
    shared_objects: Tuple[SharedObjectHintEntry, ...]
    table_offsets: Dict[str, int]


def _read_uint_bits(br: BitReader, width: int) -> int:
    """Read an unsigned integer of width bits, returning 0 when width is 0."""
    if width <= 0:
        return 0
    return br.read_bits(width)


def _adjust_hint_offset(raw_offset: int, info: LinearizationInfo) -> int:
    """Adjust stored Annex F hint byte offset for primary hint stream placement."""
    if raw_offset >= info.primary_hint_offset:
        return raw_offset + info.primary_hint_length
    return raw_offset


def parse_linearization_dict(reader: ByteReader) -> Optional[LinearizationInfo]:
    """Inspect the first 1024 bytes of a PDF for a /Linearized parameter dictionary."""
    if reader.length <= 0:
        return None

    head_len = min(1024, reader.length)
    head = reader.sub_reader(0, head_len)
    pdf_idx = head.find(b"%PDF-")
    if pdf_idx == -1:
        return None

    head.seek(pdf_idx)
    head.read_line_view()
    head.skip_whitespace_and_comments()

    try:
        obj = PDFParser(head).parse_object()
    except Exception:
        return None

    if not isinstance(obj, PDFIndirectObject) or not isinstance(obj.value, PDFDict):
        return None

    ldict = obj.value
    if "Linearized" not in ldict:
        return None

    version_val = ldict.get("Linearized")
    if isinstance(version_val, bool) or not isinstance(version_val, (int, float)):
        return None

    file_length = ldict.get("L")
    hint_arr = ldict.get("H")
    first_page_obj_id = ldict.get("O")
    first_page_end = ldict.get("E")
    page_count = ldict.get("N")
    main_xref_offset = ldict.get("T")
    first_page_index = ldict.get("P", 0)

    if (
        isinstance(file_length, bool)
        or not isinstance(file_length, int)
        or file_length <= 0
    ):
        return None
    if not isinstance(hint_arr, (list, PDFArray)) or len(hint_arr) not in (2, 4):
        return None

    parsed_h: List[int] = []
    for item in hint_arr:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            return None
        parsed_h.append(item)

    if (
        isinstance(first_page_obj_id, bool)
        or not isinstance(first_page_obj_id, int)
        or first_page_obj_id <= 0
    ):
        return None
    if (
        isinstance(first_page_end, bool)
        or not isinstance(first_page_end, int)
        or first_page_end < 0
    ):
        return None
    if (
        isinstance(page_count, bool)
        or not isinstance(page_count, int)
        or page_count < 0
    ):
        return None
    if (
        isinstance(main_xref_offset, bool)
        or not isinstance(main_xref_offset, int)
        or main_xref_offset < 0
    ):
        return None
    if (
        isinstance(first_page_index, bool)
        or not isinstance(first_page_index, int)
        or first_page_index < 0
    ):
        return None

    overflow_off: Optional[int] = parsed_h[2] if len(parsed_h) == 4 else None
    overflow_len: Optional[int] = parsed_h[3] if len(parsed_h) == 4 else None

    return LinearizationInfo(
        version=float(version_val),
        file_length=file_length,
        primary_hint_offset=parsed_h[0],
        primary_hint_length=parsed_h[1],
        overflow_hint_offset=overflow_off,
        overflow_hint_length=overflow_len,
        first_page_obj_id=first_page_obj_id,
        first_page_end_offset=first_page_end,
        page_count=page_count,
        main_xref_offset=main_xref_offset,
        first_page_index=first_page_index,
        obj_id=obj.obj_id,
        is_valid_length=(file_length == reader.length),
    )


def parse_primary_hint_stream(
    stream: PDFStream,
    info: LinearizationInfo,
    *,
    resolver: Any = None,
    decrypt_fn: Optional[Callable[[bytes], bytes]] = None,
) -> PrimaryHintTable:
    """Decode an Annex F primary hint stream into page offset and shared object tables."""
    sdict = stream.dict
    table_offsets: Dict[str, int] = {}
    for key in _HINT_TABLE_KEYS:
        val = sdict.get(key)
        if not isinstance(val, bool) and isinstance(val, int) and val >= 0:
            table_offsets[key] = val

    decoded = stream.decode(resolver=resolver, decrypt_fn=decrypt_fn, cache=False)
    if len(decoded) < 36:
        raise PDFSyntaxError(
            f"Primary hint stream too short ({len(decoded)} bytes; expected at least 36)"
        )

    pr = ByteReader(decoded)
    least_objects = pr.read_uint32_be()
    first_page_obj_off = pr.read_uint32_be()
    bits_delta_objects = pr.read_uint16_be()
    least_page_len = pr.read_uint32_be()
    bits_delta_page_len = pr.read_uint16_be()
    least_content_off = pr.read_uint32_be()
    bits_delta_content_off = pr.read_uint16_be()
    least_content_len = pr.read_uint32_be()
    bits_delta_content_len = pr.read_uint16_be()
    bits_shared_count = pr.read_uint16_be()
    bits_shared_id = pr.read_uint16_be()
    bits_numerator = pr.read_uint16_be()
    denominator = pr.read_uint16_be()

    for width_name, width_val in (
        ("bits_delta_objects", bits_delta_objects),
        ("bits_delta_page_length", bits_delta_page_len),
        ("bits_delta_content_offset", bits_delta_content_off),
        ("bits_delta_content_length", bits_delta_content_len),
        ("bits_shared_object_count", bits_shared_count),
        ("bits_shared_object_id", bits_shared_id),
        ("bits_numerator", bits_numerator),
    ):
        if width_val > 32:
            raise PDFSyntaxError(
                f"Invalid hint table bit width {width_name}={width_val} (max 32)"
            )

    page_header = PageOffsetHintHeader(
        least_objects_per_page=least_objects,
        first_page_object_offset=first_page_obj_off,
        bits_delta_objects=bits_delta_objects,
        least_page_length=least_page_len,
        bits_delta_page_length=bits_delta_page_len,
        least_content_offset=least_content_off,
        bits_delta_content_offset=bits_delta_content_off,
        least_content_length=least_content_len,
        bits_delta_content_length=bits_delta_content_len,
        bits_shared_object_count=bits_shared_count,
        bits_shared_object_id=bits_shared_id,
        bits_numerator=bits_numerator,
        denominator=denominator,
    )

    n_pages = info.page_count
    br = BitReader(pr, msb_first=True)

    # Table F.4 section 1: number of objects per page
    num_objects: List[int] = [
        least_objects + _read_uint_bits(br, bits_delta_objects)
        for _ in range(n_pages)
    ]
    br.align_to_byte()

    # Table F.4 section 2: page length in bytes
    page_lengths: List[int] = [
        least_page_len + _read_uint_bits(br, bits_delta_page_len)
        for _ in range(n_pages)
    ]
    br.align_to_byte()

    # Table F.4 section 3: number of shared objects referenced per page
    shared_counts: List[int] = [
        _read_uint_bits(br, bits_shared_count) for _ in range(n_pages)
    ]
    br.align_to_byte()

    # Table F.4 section 4: shared object indices for each page
    shared_indices_per_page: List[Tuple[int, ...]] = [
        tuple(_read_uint_bits(br, bits_shared_id) for _ in range(shared_counts[p]))
        for p in range(n_pages)
    ]
    br.align_to_byte()

    # Table F.4 section 5: fractional position numerators for each shared object ref
    shared_nums_per_page: List[Tuple[int, ...]] = [
        tuple(_read_uint_bits(br, bits_numerator) for _ in range(shared_counts[p]))
        for p in range(n_pages)
    ]
    br.align_to_byte()

    # Table F.4 section 6: content stream offset from page object start
    content_offsets: List[int] = [
        least_content_off + _read_uint_bits(br, bits_delta_content_off)
        for _ in range(n_pages)
    ]
    br.align_to_byte()

    # Table F.4 section 7: content stream length
    content_lengths: List[int] = [
        least_content_len + _read_uint_bits(br, bits_delta_content_len)
        for _ in range(n_pages)
    ]
    br.align_to_byte()

    pages: List[PageHintEntry] = []
    unadjusted_offset = first_page_obj_off
    for i in range(n_pages):
        if i > 0:
            unadjusted_offset += page_lengths[i - 1]
        pages.append(
            PageHintEntry(
                page_index=i,
                num_objects=num_objects[i],
                byte_offset=_adjust_hint_offset(unadjusted_offset, info),
                byte_length=page_lengths[i],
                content_offset=content_offsets[i],
                content_length=content_lengths[i],
                shared_object_indices=shared_indices_per_page[i],
                shared_object_numerators=shared_nums_per_page[i],
            )
        )

    shared_header: Optional[SharedObjectHintHeader] = None
    shared_objects: Tuple[SharedObjectHintEntry, ...] = ()

    shared_off = table_offsets.get("S")
    if shared_off is not None and 0 < shared_off < len(decoded):
        try:
            sr = ByteReader(decoded[shared_off:])
            if sr.remaining >= 24:
                first_shared_obj_id = sr.read_uint32_be()
                raw_first_shared_off = sr.read_uint32_be()
                num_first_page_shared = sr.read_uint32_be()
                total_shared_entries = sr.read_uint32_be()
                bits_objects_per_group = sr.read_uint16_be()
                least_group_length = sr.read_uint32_be()
                bits_delta_group_length = sr.read_uint16_be()

                if bits_objects_per_group <= 32 and bits_delta_group_length <= 32:
                    sbr = BitReader(sr, msb_first=True)

                    group_lengths: List[int] = [
                        least_group_length + _read_uint_bits(sbr, bits_delta_group_length)
                        for _ in range(total_shared_entries)
                    ]
                    sbr.align_to_byte()

                    sig_flags: List[bool] = [
                        bool(sbr.read_bits(1)) for _ in range(total_shared_entries)
                    ]
                    sbr.align_to_byte()

                    has_any_sig = False
                    for flag in sig_flags:
                        if flag:
                            has_any_sig = True
                            sbr.skip_bits(128)
                    if has_any_sig:
                        sbr.align_to_byte()

                    group_obj_counts: List[int] = [
                        1 + _read_uint_bits(sbr, bits_objects_per_group)
                        for _ in range(total_shared_entries)
                    ]
                    sbr.align_to_byte()

                    shared_header = SharedObjectHintHeader(
                        first_shared_obj_id=first_shared_obj_id,
                        first_shared_obj_offset=_adjust_hint_offset(
                            raw_first_shared_off, info
                        ),
                        num_first_page_shared=num_first_page_shared,
                        total_shared_entries=total_shared_entries,
                        bits_objects_per_group=bits_objects_per_group,
                        least_group_length=least_group_length,
                        bits_delta_group_length=bits_delta_group_length,
                    )
                    shared_objects = tuple(
                        SharedObjectHintEntry(
                            index=idx,
                            byte_length=group_lengths[idx],
                            num_objects=group_obj_counts[idx],
                            has_signature=sig_flags[idx],
                        )
                        for idx in range(total_shared_entries)
                    )
        except (EOFError, ValueError):
            shared_header = None
            shared_objects = ()

    return PrimaryHintTable(
        page_header=page_header,
        pages=tuple(pages),
        shared_header=shared_header,
        shared_objects=shared_objects,
        table_offsets=table_offsets,
    )


_PDF_DATE_RE = re.compile(
    r"^D:(\d{4})"
    r"(?:(\d{2})"
    r"(?:(\d{2})"
    r"(?:(\d{2})"
    r"(?:(\d{2})"
    r"(?:(\d{2}))?)?)?)?)?"
    r"(?:([Z+-])(?:(\d{2})'?(\d{2})?'?)?)?$"
)


def parse_pdf_date(raw_date: str) -> str:
    """Convert a PDF date string (D:YYYYMMDDHHmmSSOHH'mm') to ISO 8601 when valid."""
    cleaned = raw_date.strip()
    if not cleaned:
        return ""
    match = _PDF_DATE_RE.match(cleaned)
    if not match:
        return cleaned

    year_s, mon_s, day_s, hour_s, min_s, sec_s, tz_sign, tz_h_s, tz_m_s = match.groups()
    if mon_s is not None and not (1 <= int(mon_s) <= 12):
        return cleaned
    if day_s is not None and not (1 <= int(day_s) <= 31):
        return cleaned
    if hour_s is not None and not (0 <= int(hour_s) <= 23):
        return cleaned
    if min_s is not None and not (0 <= int(min_s) <= 59):
        return cleaned
    if sec_s is not None and not (0 <= int(sec_s) <= 59):
        return cleaned

    date_parts = [year_s]
    if mon_s is not None:
        date_parts.append(mon_s)
        if day_s is not None:
            date_parts.append(day_s)
    iso = "-".join(date_parts)

    if hour_s is not None:
        time_h = hour_s
        time_m = min_s or "00"
        time_s = sec_s or "00"
        iso = f"{iso}T{time_h}:{time_m}:{time_s}"
        if tz_sign == "Z":
            iso = f"{iso}Z"
        elif tz_sign in ("+", "-") and tz_h_s is not None:
            tz_h = tz_h_s
            tz_m = tz_m_s or "00"
            iso = f"{iso}{tz_sign}{tz_h}:{tz_m}"

    return iso


class PDFDocument:
    """Represents a parsed PDF document with access to trailer, catalog, and page tree."""

    __slots__ = (
        "_resolver",
        "_catalog",
        "_info",
        "_pages_root",
        "_page_count_cache",
        "_page_refs",
        "_page_dicts",
        "_max_page_cache",
        "_security_handler",
        "_linearization_checked",
        "_linearization_info",
        "_primary_hint_table_checked",
        "_primary_hint_table",
    )

    def __init__(
        self,
        source: Union[str, pathlib.Path, bytes, bytearray, ByteReader],
        password: str = "",
        auth_key: str = "",
        *,
        max_cache_objects: Optional[int] = None,
        max_cache_bytes: Optional[int] = None,
        max_page_cache: int = 256,
    ) -> None:
        """Initialize PDFDocument from file path, bytes, or ByteReader.

        Args:
            source: File path, raw bytes, or ByteReader.
            password: Optional password for encrypted documents.
            auth_key: Optional authentication key for encrypted documents.
            max_cache_objects: Optional override for XRefResolver object cache entry cap.
            max_cache_bytes: Optional override for XRefResolver object cache byte budget.
            max_page_cache: Maximum number of leaf page dicts retained in the LRU page cache.
        """
        reader: ByteReader
        if isinstance(source, (str, pathlib.Path)):
            data = pathlib.Path(source).read_bytes()
            reader = ByteReader(data)
        elif isinstance(source, ByteReader):
            reader = source
        else:
            reader = ByteReader(source)

        resolver_kwargs: Dict[str, int] = {}
        if max_cache_objects is not None:
            resolver_kwargs["max_cache_objects"] = max_cache_objects
        if max_cache_bytes is not None:
            resolver_kwargs["max_cache_bytes"] = max_cache_bytes

        self._resolver: XRefResolver = XRefResolver(reader, **resolver_kwargs)
        self._catalog: Optional[PDFDict] = None
        self._info: Optional[PDFDict] = None
        self._pages_root: Optional[PDFDict] = None
        self._page_count_cache: Optional[int] = None
        self._page_refs: Optional[List[PDFDict]] = None
        self._page_dicts: OrderedDict[int, PDFDict] = OrderedDict()
        self._max_page_cache: int = max(0, max_page_cache)
        self._security_handler: Optional[SecurityHandler] = None
        self._linearization_checked: bool = False
        self._linearization_info: Optional[LinearizationInfo] = None
        self._primary_hint_table_checked: bool = False
        self._primary_hint_table: Optional[PrimaryHintTable] = None

        key_val = auth_key if auth_key else password

        # Authenticate if encrypted
        if "Encrypt" in self.trailer:
            encrypt_obj = self._resolver.dereference(self.trailer.get("Encrypt"))
            if isinstance(encrypt_obj, PDFDict):
                doc_ids = self.trailer.get("ID")
                id_seq = doc_ids if isinstance(doc_ids, (list, PDFArray)) else None
                handler = SecurityHandler(encrypt_obj, id_seq)
                if not handler.authenticate(auth_key=key_val):
                    raise PDFPasswordRequiredError(
                        "PDF document is password protected; incorrect or missing password"
                    )
                self._security_handler = handler

    @property
    def resolver(self) -> XRefResolver:
        """Underlying XRefResolver."""
        return self._resolver

    def close(self) -> None:
        """Release cached pages, underlying PDF reader, and parser resources."""
        self._page_dicts.clear()
        self._page_refs = None
        self._primary_hint_table = None
        self._resolver.close()

    @property
    def linearization(self) -> Optional[LinearizationInfo]:
        """Parsed /Linearized dictionary metadata if present at the start of the file."""
        if not self._linearization_checked:
            self._linearization_checked = True
            self._linearization_info = parse_linearization_dict(self._resolver.reader)
        return self._linearization_info

    @property
    def is_linearized(self) -> bool:
        """Return True if the document is a valid linearized (Fast Web View) PDF."""
        lin = self.linearization
        return lin is not None and lin.is_valid_length

    @property
    def primary_hint_table(self) -> Optional[PrimaryHintTable]:
        """Lazily parse and return the primary hint stream table for linearized PDFs."""
        if self._primary_hint_table_checked:
            return self._primary_hint_table

        self._primary_hint_table_checked = True
        if not self.is_linearized:
            return None

        lin = self.linearization
        if lin is None:
            return None

        hint_off = lin.primary_hint_offset
        reader = self._resolver.reader
        if hint_off <= 0 or hint_off >= reader.length:
            return None

        try:
            sub = reader.sub_reader(hint_off, reader.length)
            obj = PDFParser(sub).parse_object()
            if not isinstance(obj, PDFIndirectObject) or not isinstance(
                obj.value, PDFStream
            ):
                return None

            stream = obj.value
            decrypt_fn: Optional[Callable[[bytes], bytes]] = None
            handler = self._security_handler
            if handler is not None:
                oid = obj.obj_id
                gen = obj.generation

                def _decrypt(
                    raw_data: bytes, _oid: int = oid, _gen: int = gen
                ) -> bytes:
                    return handler.decrypt_data(
                        raw_data, obj_id=_oid, gen=_gen, is_stream=True
                    )

                decrypt_fn = _decrypt

            self._primary_hint_table = parse_primary_hint_stream(
                stream, lin, resolver=self._resolver, decrypt_fn=decrypt_fn
            )
        except Exception:
            self._primary_hint_table = None

        return self._primary_hint_table

    def locate_page_hint(self, page_index: int) -> Optional[PageHintEntry]:
        """Return the decoded primary hint table entry for page_index, if available."""
        hint_table = self.primary_hint_table
        if hint_table is None:
            return None
        if 0 <= page_index < len(hint_table.pages):
            return hint_table.pages[page_index]
        return None

    def _resolve_linearized_first_page(self) -> Optional[PDFDict]:
        """Resolve the linearized first page directly via /O without walking /Kids."""
        lin = self.linearization
        if lin is None or not lin.is_valid_length:
            return None

        try:
            page_obj = self._resolver.resolve_object(lin.first_page_obj_id)
        except (PDFObjectError, PDFSyntaxError):
            return None

        if not isinstance(page_obj, PDFDict) or not self._is_leaf_page(page_obj):
            return None

        inherited: Dict[str, Any] = {}
        seen_parents: Set[int] = {lin.first_page_obj_id}
        parent_ref = page_obj.get("Parent")
        while isinstance(parent_ref, PDFIndirectRef):
            if parent_ref.obj_id in seen_parents:
                break
            seen_parents.add(parent_ref.obj_id)
            try:
                parent_obj = self._resolver.dereference(parent_ref)
            except (PDFObjectError, PDFSyntaxError):
                break
            if not isinstance(parent_obj, PDFDict):
                break
            for attr in ("MediaBox", "CropBox", "Resources", "Rotate"):
                if attr not in inherited and attr in parent_obj:
                    inherited[attr] = parent_obj[attr]
            parent_ref = parent_obj.get("Parent")

        return self._apply_inherited(page_obj, inherited)

    def get_first_page(self) -> PDFDict:
        """Retrieve the linearized first page (/P, usually 0) using the fast path."""
        lin = self.linearization
        if lin is not None and lin.is_valid_length:
            return self.get_page(lin.first_page_index)
        return self.get_page(0)

    def __enter__(self) -> PDFDocument:
        """Context management entry."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Context management exit releasing resources."""
        self.close()

    @property
    def trailer(self) -> PDFDict:
        """Merged trailer dictionary."""
        return self._resolver.table.trailer

    @property
    def catalog(self) -> PDFDict:
        """Root document catalog dictionary (/Root)."""
        if self._catalog is None:
            root_ref = self.trailer.get("Root")
            if root_ref is None and not self._resolver.is_reconstructed:
                try:
                    self._resolver.repair_xref_table()
                except PDFSyntaxError:
                    pass
                root_ref = self.trailer.get("Root")
            if root_ref is None:
                raise PDFSyntaxError("PDF trailer missing /Root catalog pointer")
            catalog_obj = self._resolver.dereference(root_ref)
            if not isinstance(catalog_obj, PDFDict):
                raise PDFSyntaxError(
                    f"Expected PDFDict for /Root catalog, got {type(catalog_obj).__name__}"
                )
            self._catalog = catalog_obj
        return self._catalog

    @property
    def info(self) -> Optional[PDFDict]:
        """Document information metadata dictionary (/Info), if present."""
        if self._info is None and "Info" in self.trailer:
            info_ref = self.trailer.get("Info")
            info_obj = self._resolver.dereference(info_ref)
            if isinstance(info_obj, PDFDict):
                self._info = info_obj
        return self._info

    @property
    def is_encrypted(self) -> bool:
        """Return True if the document has an /Encrypt dictionary."""
        return "Encrypt" in self.trailer

    def _get_pages_root(self) -> PDFDict:
        """Return and cache the root /Pages dictionary from catalog."""
        if self._pages_root is None:
            pages_root_ref = self.catalog.get("Pages")
            if pages_root_ref is None:
                raise PDFSyntaxError("Catalog dictionary missing /Pages pointer")
            pages_root = self._resolver.dereference(pages_root_ref)
            if not isinstance(pages_root, PDFDict):
                raise PDFSyntaxError("Catalog /Pages is not a dictionary")
            self._pages_root = pages_root
        return self._pages_root

    @property
    def page_count(self) -> int:
        """Total number of pages in the document (O(1) via /Pages /Count when available)."""
        if self._page_count_cache is not None:
            return self._page_count_cache
        if self._page_refs is not None:
            self._page_count_cache = len(self._page_refs)
            return self._page_count_cache

        lin = self.linearization
        if lin is not None and lin.is_valid_length and lin.page_count >= 0:
            self._page_count_cache = lin.page_count
            return lin.page_count

        pages_root = self._get_pages_root()
        raw_count = self._resolver.dereference(pages_root.get("Count"))
        if isinstance(raw_count, int) and 0 <= raw_count <= MAX_TRUSTED_PAGE_COUNT:
            self._page_count_cache = raw_count
            return raw_count

        self._ensure_page_tree()
        assert self._page_refs is not None
        self._page_count_cache = len(self._page_refs)
        return self._page_count_cache

    def _ensure_page_tree(self) -> None:
        """Traverse the page tree (/Pages -> /Kids) and cache all leaf /Page dictionaries."""
        if self._page_refs is not None:
            return

        pages_root = self._get_pages_root()
        leaves: List[PDFDict] = []
        visited: Set[int] = set()
        pages_root_ref = self.catalog.get("Pages")
        if isinstance(pages_root_ref, PDFIndirectRef):
            visited.add(pages_root_ref.obj_id)
        # Inheritable attributes stack
        self._collect_pages(pages_root, inherited={}, out_leaves=leaves, visited=visited)
        self._page_refs = leaves
        self._page_count_cache = len(leaves)

    def _collect_pages(
        self,
        node: PDFDict,
        inherited: Dict[str, Any],
        out_leaves: List[PDFDict],
        visited: Optional[Set[int]] = None,
        depth: int = 0,
    ) -> None:
        """Recursively collect leaf Page dictionaries, propagating inherited attributes."""
        if depth > MAX_PAGE_TREE_DEPTH:
            return
        seen = visited if visited is not None else set()
        curr_inherited = dict(inherited)
        for attr in ("MediaBox", "CropBox", "Resources", "Rotate"):
            if attr in node:
                curr_inherited[attr] = node[attr]

        if self._is_leaf_page(node):
            out_leaves.append(self._apply_inherited(node, curr_inherited))
            return

        kids = self._resolver.dereference(node.get("Kids"))
        if isinstance(kids, (list, PDFArray)):
            for kid_ref in kids:
                if isinstance(kid_ref, PDFIndirectRef):
                    if kid_ref.obj_id in seen:
                        continue
                    seen.add(kid_ref.obj_id)
                kid_obj = self._resolver.dereference(kid_ref)
                if isinstance(kid_obj, PDFDict):
                    self._collect_pages(kid_obj, curr_inherited, out_leaves, seen, depth + 1)

    @staticmethod
    def _is_leaf_page(node: PDFDict) -> bool:
        node_type = node.get("Type")
        if node_type == "Page" or node_type == PDFName("Page"):
            return True
        if node_type == "Pages" or node_type == PDFName("Pages"):
            return False
        return "Kids" not in node

    @staticmethod
    def _apply_inherited(page_node: PDFDict, inherited: Dict[str, Any]) -> PDFDict:
        page_dict = PDFDict(page_node)
        for attr, val in inherited.items():
            if attr not in page_dict:
                page_dict[attr] = val
        return page_dict

    def _resolve_page_lazy(self, page_index: int) -> Optional[PDFDict]:
        """Resolve a single page dictionary on demand in O(1)/O(log N) without loading siblings."""
        pages_root_ref = self.catalog.get("Pages")
        node = self._get_pages_root()
        inherited: Dict[str, Any] = {}
        remaining = page_index
        visited: Set[int] = set()
        if isinstance(pages_root_ref, PDFIndirectRef):
            visited.add(pages_root_ref.obj_id)

        while True:
            for attr in ("MediaBox", "CropBox", "Resources", "Rotate"):
                if attr in node:
                    inherited[attr] = node[attr]

            kids = self._resolver.dereference(node.get("Kids"))
            if not isinstance(kids, (list, PDFArray)):
                return None

            node_count = self._resolver.dereference(node.get("Count"))
            # O(1) fast path for flat /Pages nodes where every kid is a single leaf /Page
            if (
                isinstance(node_count, int)
                and len(kids) == node_count
                and 0 <= remaining < len(kids)
            ):
                kid_obj = self._resolver.dereference(kids[remaining])
                if isinstance(kid_obj, PDFDict) and self._is_leaf_page(kid_obj):
                    return self._apply_inherited(kid_obj, inherited)

            # Balanced tree O(log N) walk: skip entire subtrees using /Count
            descended = False
            for kid_ref in kids:
                kid_obj = self._resolver.dereference(kid_ref)
                if not isinstance(kid_obj, PDFDict):
                    continue
                if self._is_leaf_page(kid_obj):
                    if remaining == 0:
                        return self._apply_inherited(kid_obj, inherited)
                    remaining -= 1
                else:
                    sub_count = self._resolver.dereference(kid_obj.get("Count"))
                    if not isinstance(sub_count, int) or sub_count < 0:
                        return None
                    if remaining >= sub_count:
                        remaining -= sub_count
                        continue
                    if isinstance(kid_ref, PDFIndirectRef):
                        if kid_ref.obj_id in visited:
                            return None
                        visited.add(kid_ref.obj_id)
                    node = kid_obj
                    descended = True
                    break

            if not descended:
                return None

    def get_page(self, page_index: int) -> PDFDict:
        """Retrieve the page dictionary for zero-based page index on demand.

        Args:
            page_index: Zero-based index (0 <= page_index < page_count).

        Returns:
            PDFDict: Page dictionary with inherited attributes resolved.

        Raises:
            IndexError: If page_index is out of range.
        """
        if page_index < 0:
            raise IndexError(
                f"Page index {page_index} out of range (total pages: {self.page_count})"
            )

        cached = self._page_dicts.get(page_index)
        if cached is not None:
            self._page_dicts.move_to_end(page_index)
            return cached

        if self._page_refs is not None:
            if page_index >= len(self._page_refs):
                raise IndexError(
                    f"Page index {page_index} out of range (total pages: {len(self._page_refs)})"
                )
            return self._page_refs[page_index]

        total = self.page_count
        if page_index >= total:
            raise IndexError(
                f"Page index {page_index} out of range (total pages: {total})"
            )

        lin = self.linearization
        if lin is not None and lin.is_valid_length and page_index == lin.first_page_index:
            fast_page = self._resolve_linearized_first_page()
            if fast_page is not None:
                if self._max_page_cache > 0:
                    while len(self._page_dicts) >= self._max_page_cache:
                        self._page_dicts.popitem(last=False)
                    self._page_dicts[page_index] = fast_page
                return fast_page

        lazy_page = self._resolve_page_lazy(page_index)
        if lazy_page is not None:
            if self._max_page_cache > 0:
                while len(self._page_dicts) >= self._max_page_cache:
                    self._page_dicts.popitem(last=False)
                self._page_dicts[page_index] = lazy_page
            return lazy_page

        # Fallback for malformed trees with inaccurate or missing intermediate /Count
        self._ensure_page_tree()
        assert self._page_refs is not None
        if page_index >= len(self._page_refs):
            raise IndexError(
                f"Page index {page_index} out of range (total pages: {len(self._page_refs)})"
            )
        return self._page_refs[page_index]

    def iter_pages(
        self,
        start: int = 0,
        end: Optional[int] = None,
    ) -> Iterator[Tuple[int, PDFDict]]:
        """Yield ``(page_index, page_dict)`` pairs lazily for ``[start, end)``."""
        total = self.page_count
        stop = total if end is None else min(total, max(0, end))
        begin = max(0, start)
        for idx in range(begin, stop):
            try:
                yield idx, self.get_page(idx)
            except IndexError:
                break

    def get_page_box(
        self, page_dict: PDFDict, box_name: str = "MediaBox"
    ) -> Tuple[float, float, float, float]:
        """Extract bounding box coordinates [x0, y0, x1, y1] for a page.

        Args:
            page_dict: Target page dictionary.
            box_name: 'MediaBox', 'CropBox', 'BleedBox', 'TrimBox', or 'ArtBox'.

        Returns:
            Tuple[float, float, float, float]: (x0, y0, x1, y1). Defaults to standard letter (0, 0, 612, 792).
        """
        raw_box = self._resolver.dereference(page_dict.get(box_name))
        if raw_box is None and box_name != "MediaBox":
            raw_box = self._resolver.dereference(page_dict.get("MediaBox"))

        if isinstance(raw_box, (list, PDFArray)) and len(raw_box) >= 4:
            try:
                x0 = float(self._resolver.dereference(raw_box[0]))
                y0 = float(self._resolver.dereference(raw_box[1]))
                x1 = float(self._resolver.dereference(raw_box[2]))
                y1 = float(self._resolver.dereference(raw_box[3]))
                return (x0, y0, x1, y1)
            except (ValueError, TypeError):
                pass

        # Standard Letter fallback (8.5 x 11 inches at 72 dpi)
        return (0.0, 0.0, 612.0, 792.0)

    def get_page_rotation(self, page_dict: PDFDict) -> int:
        """Return clockwise page rotation in degrees (0, 90, 180, 270)."""
        rot = self._resolver.dereference(page_dict.get("Rotate", 0))
        if isinstance(rot, int):
            return rot % 360
        return 0

    @property
    def security_handler(self) -> Optional[SecurityHandler]:
        """Security handler if document is encrypted."""
        return self._security_handler

    def get_metadata(self) -> Dict[str, str]:
        """Extract document metadata key-value pairs from /Info dictionary."""
        meta: Dict[str, str] = {}
        info_dict = self.info
        if not info_dict:
            return meta

        info_ref = self.trailer.get("Info")
        enclosing_ref: Optional[Tuple[int, int]] = (
            (info_ref.obj_id, info_ref.generation)
            if isinstance(info_ref, PDFIndirectRef)
            else None
        )

        for k, raw_v in info_dict.items():
            key_name = str(k).lstrip("/")
            obj_ref = enclosing_ref
            v: Any = raw_v
            if isinstance(raw_v, PDFIndirectRef):
                obj_ref = (raw_v.obj_id, raw_v.generation)
                v = self._resolver.dereference(raw_v)

            if v is None or isinstance(v, PDFNull):
                continue

            val_str = ""
            if isinstance(v, (PDFString, PDFHexString)):
                if self._security_handler is not None and obj_ref is not None:
                    try:
                        dec_bytes = self._security_handler.decrypt_data(
                            v.as_bytes(),
                            obj_id=obj_ref[0],
                            gen=obj_ref[1],
                            is_stream=False,
                        )
                        v = PDFString(value=dec_bytes)
                    except Exception:
                        pass
                val_str = v.as_text()
            elif isinstance(v, PDFName):
                val_str = v.name
            elif isinstance(v, str):
                val_str = v
            elif isinstance(v, bytes):
                val_str = v.decode("latin-1", errors="replace")
            else:
                val_str = str(v)

            val_str = val_str.strip("\x00").strip()
            if not val_str:
                continue

            if key_name in ("CreationDate", "ModDate"):
                val_str = parse_pdf_date(val_str)

            meta[key_name] = val_str
        return meta

    def get_page_content_streams(
        self, page_dict: PDFDict
    ) -> List[Tuple[PDFStream, Optional[Tuple[int, int]]]]:
        """Return lazy ``(PDFStream, optional_obj_ref)`` handles for a page without decompressing."""
        contents_ref = page_dict.get("Contents")
        if contents_ref is None:
            return []

        stream_entries: List[Tuple[PDFStream, Optional[Tuple[int, int]]]] = []

        if isinstance(contents_ref, PDFIndirectRef):
            obj = self._resolver.resolve_object(contents_ref.obj_id)
            if isinstance(obj, PDFStream):
                stream_entries.append((obj, (contents_ref.obj_id, contents_ref.generation)))
            elif isinstance(obj, (list, PDFArray)):
                for item in obj:
                    if isinstance(item, PDFIndirectRef):
                        s = self._resolver.resolve_object(item.obj_id)
                        if isinstance(s, PDFStream):
                            stream_entries.append((s, (item.obj_id, item.generation)))
                    elif isinstance(item, PDFStream):
                        stream_entries.append((item, None))
        elif isinstance(contents_ref, PDFStream):
            stream_entries.append((contents_ref, None))
        elif isinstance(contents_ref, (list, PDFArray)):
            for item in contents_ref:
                if isinstance(item, PDFIndirectRef):
                    s = self._resolver.resolve_object(item.obj_id)
                    if isinstance(s, PDFStream):
                        stream_entries.append((s, (item.obj_id, item.generation)))
                elif isinstance(item, PDFStream):
                    stream_entries.append((item, None))

        return stream_entries

    def get_page_image_streams(self, page_dict: PDFDict) -> Dict[str, PDFStream]:
        """Return lazy ``{name: PDFStream}`` handles for Image XObjects without decompressing them."""
        resources = self._resolver.dereference(page_dict.get("Resources"))
        if not isinstance(resources, PDFDict):
            return {}
        xobjects = self._resolver.dereference(resources.get("XObject"))
        if not isinstance(xobjects, PDFDict):
            return {}

        images: Dict[str, PDFStream] = {}
        for k, raw_ref in xobjects.items():
            xobj = self._resolver.dereference(raw_ref)
            if not isinstance(xobj, PDFStream):
                continue
            subtype = self._resolver.dereference(xobj.dict.get("Subtype"))
            if subtype == "Image" or subtype == PDFName("Image"):
                images[str(k).lstrip("/")] = xobj
        return images

    def get_page_content_bytes(self, page_dict: PDFDict) -> bytes:
        """Extract, decrypt, decompress, and concatenate all /Contents stream payloads for a page.

        Returns:
            bytes: Decompressed content stream bytes.
        """
        stream_entries = self.get_page_content_streams(page_dict)
        if not stream_entries:
            return b""

        handler = self._security_handler
        out_chunks: List[bytes] = []
        for stm, ref_tuple in stream_entries:
            decrypt_fn: Optional[Callable[[bytes], bytes]] = None
            if handler is not None and ref_tuple is not None:
                oid, gen = ref_tuple

                def _decrypt(raw_data: bytes, _oid: int = oid, _gen: int = gen) -> bytes:
                    try:
                        return handler.decrypt_data(
                            raw_data, obj_id=_oid, gen=_gen, is_stream=True
                        )
                    except Exception:
                        return raw_data

                decrypt_fn = _decrypt

            try:
                decompressed = stm.decode(
                    resolver=self._resolver,
                    decrypt_fn=decrypt_fn,
                    cache=False,
                )
                out_chunks.append(decompressed)
            except Exception:
                raw_fallback = stm.get_raw_bytes()
                if decrypt_fn is not None:
                    raw_fallback = decrypt_fn(raw_fallback)
                out_chunks.append(raw_fallback)

        return b"\n".join(out_chunks)

    def _decode_pdf_text(
        self,
        raw_val: Any,
        enclosing_ref: Optional[Tuple[int, int]] = None,
    ) -> str:
        """Dereference, decrypt if needed, and decode a PDF string or name to text."""
        obj_ref = enclosing_ref
        v: Any = raw_val
        if isinstance(raw_val, PDFIndirectRef):
            obj_ref = (raw_val.obj_id, raw_val.generation)
            try:
                v = self._resolver.dereference(raw_val)
            except (PDFObjectError, PDFSyntaxError):
                return ""
        if v is None or isinstance(v, PDFNull):
            return ""
        if isinstance(v, (PDFString, PDFHexString)):
            if self._security_handler is not None and obj_ref is not None:
                try:
                    dec_bytes = self._security_handler.decrypt_data(
                        v.as_bytes(),
                        obj_id=obj_ref[0],
                        gen=obj_ref[1],
                        is_stream=False,
                    )
                    v = PDFString(value=dec_bytes)
                except Exception:
                    pass
            return str(v.as_text()).strip("\x00").strip()
        if isinstance(v, PDFName):
            return v.name.strip("\x00").strip()
        if isinstance(v, str):
            return v.strip("\x00").strip()
        if isinstance(v, bytes):
            return v.decode("latin-1", errors="replace").strip("\x00").strip()
        return str(v).strip("\x00").strip()

    def _build_page_obj_id_map(self) -> Dict[int, int]:
        """Map each leaf /Page indirect object ID to its 1-based page number."""
        mapping: Dict[int, int] = {}
        try:
            pages_root = self._get_pages_root()
        except (PDFError, PDFSyntaxError):
            return mapping

        visited: Set[int] = set()
        pages_root_ref = self.catalog.get("Pages")
        if isinstance(pages_root_ref, PDFIndirectRef):
            visited.add(pages_root_ref.obj_id)

        next_page_num = [1]

        def _walk(node: PDFDict, node_obj_id: Optional[int], depth: int) -> None:
            if depth > MAX_PAGE_TREE_DEPTH:
                return
            if self._is_leaf_page(node):
                if node_obj_id is not None and node_obj_id not in mapping:
                    mapping[node_obj_id] = next_page_num[0]
                next_page_num[0] += 1
                return
            try:
                kids = self._resolver.dereference(node.get("Kids"))
            except (PDFObjectError, PDFSyntaxError):
                return
            if not isinstance(kids, (list, PDFArray)):
                return
            for kid_ref in kids:
                kid_oid: Optional[int] = None
                if isinstance(kid_ref, PDFIndirectRef):
                    if kid_ref.obj_id in visited:
                        continue
                    visited.add(kid_ref.obj_id)
                    kid_oid = kid_ref.obj_id
                try:
                    kid_obj = self._resolver.dereference(kid_ref)
                except (PDFObjectError, PDFSyntaxError):
                    continue
                if isinstance(kid_obj, PDFDict):
                    _walk(kid_obj, kid_oid, depth + 1)

        root_oid = pages_root_ref.obj_id if isinstance(pages_root_ref, PDFIndirectRef) else None
        _walk(pages_root, root_oid, 0)
        return mapping

    def _lookup_name_tree_dest(
        self,
        node: PDFDict,
        target_name: str,
        visited: Set[int],
        depth: int,
    ) -> Any:
        """Recursively look up target_name in a PDF /Names -> /Dests name tree."""
        if depth > MAX_OUTLINE_DEPTH:
            return None

        limits = node.get("Limits")
        if limits is not None:
            try:
                limits_arr = self._resolver.dereference(limits)
            except (PDFObjectError, PDFSyntaxError):
                limits_arr = None
            if isinstance(limits_arr, (list, PDFArray)) and len(limits_arr) >= 2:
                lo = self._decode_pdf_text(limits_arr[0])
                hi = self._decode_pdf_text(limits_arr[1])
                if lo and hi and (target_name < lo or target_name > hi):
                    return None

        names_raw = node.get("Names")
        if names_raw is not None:
            try:
                names_arr = self._resolver.dereference(names_raw)
            except (PDFObjectError, PDFSyntaxError):
                names_arr = None
            if isinstance(names_arr, (list, PDFArray)):
                for idx in range(0, len(names_arr) - 1, 2):
                    key_str = self._decode_pdf_text(names_arr[idx])
                    if key_str == target_name:
                        return names_arr[idx + 1]

        kids_raw = node.get("Kids")
        if kids_raw is not None:
            try:
                kids_arr = self._resolver.dereference(kids_raw)
            except (PDFObjectError, PDFSyntaxError):
                kids_arr = None
            if isinstance(kids_arr, (list, PDFArray)):
                for kid_ref in kids_arr:
                    kid_key = (
                        kid_ref.obj_id
                        if isinstance(kid_ref, PDFIndirectRef)
                        else id(kid_ref)
                    )
                    if kid_key in visited:
                        continue
                    visited.add(kid_key)
                    try:
                        kid_obj = self._resolver.dereference(kid_ref)
                    except (PDFObjectError, PDFSyntaxError):
                        continue
                    if isinstance(kid_obj, PDFDict):
                        found = self._lookup_name_tree_dest(
                            kid_obj, target_name, visited, depth + 1
                        )
                        if found is not None:
                            return found

        return None

    def _lookup_named_destination(self, name: str) -> Any:
        """Resolve a named destination from PDF 1.1 /Dests or PDF 1.2+ /Names/Dests."""
        if not name:
            return None

        # 1. PDF 1.1 Catalog /Dests dictionary
        dests_raw = self.catalog.get("Dests")
        if dests_raw is not None:
            try:
                dests_obj = self._resolver.dereference(dests_raw)
            except (PDFObjectError, PDFSyntaxError):
                dests_obj = None
            if isinstance(dests_obj, PDFDict):
                if name in dests_obj:
                    return dests_obj.get(name)
                stripped = name.lstrip("/")
                if stripped in dests_obj:
                    return dests_obj.get(stripped)

        # 2. PDF 1.2+ Catalog /Names -> /Dests name tree
        names_raw = self.catalog.get("Names")
        if names_raw is not None:
            try:
                names_dict = self._resolver.dereference(names_raw)
            except (PDFObjectError, PDFSyntaxError):
                names_dict = None
            if isinstance(names_dict, PDFDict) and "Dests" in names_dict:
                try:
                    dests_tree = self._resolver.dereference(names_dict.get("Dests"))
                except (PDFObjectError, PDFSyntaxError):
                    dests_tree = None
                if isinstance(dests_tree, PDFDict):
                    return self._lookup_name_tree_dest(dests_tree, name, set(), 0)

        return None

    def _resolve_destination(
        self,
        dest_obj: Any,
        page_obj_map: Dict[int, int],
        total_pages: int,
    ) -> Tuple[Optional[int], Optional[float]]:
        """Resolve a PDF explicit or named destination to (1-based page_number, top_pt)."""
        if dest_obj is None:
            return None, None

        try:
            dest = self._resolver.dereference(dest_obj)
        except (PDFObjectError, PDFSyntaxError):
            return None, None

        # Follow named destination lookup once
        if isinstance(dest, (PDFName, PDFString, PDFHexString, str)):
            name_str = self._decode_pdf_text(dest)
            named_val = self._lookup_named_destination(name_str)
            if named_val is None:
                return None, None
            try:
                dest = self._resolver.dereference(named_val)
            except (PDFObjectError, PDFSyntaxError):
                return None, None

        # Unwrap destination dictionary { /D [...] }
        if isinstance(dest, PDFDict) and "D" in dest:
            try:
                dest = self._resolver.dereference(dest.get("D"))
            except (PDFObjectError, PDFSyntaxError):
                return None, None

        if not isinstance(dest, (list, PDFArray)) or len(dest) == 0:
            return None, None

        page_ref = dest[0]
        page_num: Optional[int] = None
        if isinstance(page_ref, PDFIndirectRef):
            page_num = page_obj_map.get(page_ref.obj_id)
        elif isinstance(page_ref, int) and not isinstance(page_ref, bool):
            if 0 <= page_ref < total_pages:
                page_num = page_ref + 1

        if page_num is not None and (page_num < 1 or (total_pages > 0 and page_num > total_pages)):
            page_num = None

        top_val: Optional[float] = None
        if len(dest) >= 2:
            try:
                fit_obj = self._resolver.dereference(dest[1])
            except (PDFObjectError, PDFSyntaxError):
                fit_obj = None
            fit_name = (
                fit_obj.name
                if isinstance(fit_obj, PDFName)
                else (str(fit_obj).lstrip("/") if fit_obj is not None else "")
            )
            raw_top: Any = None
            if fit_name == "XYZ" and len(dest) >= 4:
                raw_top = dest[3]
            elif fit_name in ("FitH", "FitBH") and len(dest) >= 3:
                raw_top = dest[2]
            elif fit_name == "FitR" and len(dest) >= 6:
                raw_top = dest[5]
            if raw_top is not None:
                try:
                    raw_top = self._resolver.dereference(raw_top)
                except (PDFObjectError, PDFSyntaxError):
                    raw_top = None
                if isinstance(raw_top, (int, float)) and not isinstance(raw_top, bool):
                    top_val = float(raw_top)

        return page_num, top_val

    def get_outlines(self) -> List[OutlineItem]:
        """Extract the PDF /Outlines bookmark tree as a list of OutlineItem nodes."""
        outlines_raw = self.catalog.get("Outlines")
        if outlines_raw is None:
            return []
        try:
            outlines_root = self._resolver.dereference(outlines_raw)
        except (PDFObjectError, PDFSyntaxError):
            return []
        if not isinstance(outlines_root, PDFDict):
            return []

        first_ref = outlines_root.get("First")
        if first_ref is None:
            return []

        page_obj_map = self._build_page_obj_id_map()
        total_pages = len(page_obj_map) if page_obj_map else self.page_count
        visited: Set[int] = set()
        if isinstance(outlines_raw, PDFIndirectRef):
            visited.add(outlines_raw.obj_id)
        seen_count = [0]

        def _walk_level(start_ref: Any, level: int) -> List[OutlineItem]:
            if level > MAX_OUTLINE_DEPTH or start_ref is None:
                return []
            items: List[OutlineItem] = []
            curr_ref: Any = start_ref
            while curr_ref is not None and seen_count[0] < MAX_OUTLINE_ITEMS:
                ref_tuple: Optional[Tuple[int, int]] = None
                if isinstance(curr_ref, PDFIndirectRef):
                    if curr_ref.obj_id in visited:
                        break
                    visited.add(curr_ref.obj_id)
                    ref_tuple = (curr_ref.obj_id, curr_ref.generation)
                    try:
                        node = self._resolver.dereference(curr_ref)
                    except (PDFObjectError, PDFSyntaxError):
                        break
                elif isinstance(curr_ref, PDFDict):
                    node_key = id(curr_ref)
                    if node_key in visited:
                        break
                    visited.add(node_key)
                    node = curr_ref
                else:
                    break

                if not isinstance(node, PDFDict):
                    break

                seen_count[0] += 1
                title = self._decode_pdf_text(node.get("Title"), enclosing_ref=ref_tuple)
                page_num: Optional[int] = None
                top: Optional[float] = None
                uri: Optional[str] = None

                if "Dest" in node:
                    page_num, top = self._resolve_destination(
                        node.get("Dest"), page_obj_map, total_pages
                    )
                elif "A" in node:
                    action_raw = node.get("A")
                    action_ref_tuple = (
                        (action_raw.obj_id, action_raw.generation)
                        if isinstance(action_raw, PDFIndirectRef)
                        else ref_tuple
                    )
                    try:
                        action_obj = self._resolver.dereference(action_raw)
                    except (PDFObjectError, PDFSyntaxError):
                        action_obj = None
                    if isinstance(action_obj, PDFDict):
                        try:
                            s_obj = self._resolver.dereference(action_obj.get("S"))
                        except (PDFObjectError, PDFSyntaxError):
                            s_obj = None
                        s_name = (
                            s_obj.name
                            if isinstance(s_obj, PDFName)
                            else (str(s_obj).lstrip("/") if s_obj is not None else "")
                        )
                        if s_name == "GoTo" and "D" in action_obj:
                            page_num, top = self._resolve_destination(
                                action_obj.get("D"), page_obj_map, total_pages
                            )
                        elif s_name == "URI" and "URI" in action_obj:
                            decoded_uri = self._decode_pdf_text(
                                action_obj.get("URI"), enclosing_ref=action_ref_tuple
                            )
                            if decoded_uri:
                                uri = decoded_uri

                raw_count = node.get("Count")
                try:
                    count_val = self._resolver.dereference(raw_count) if raw_count is not None else None
                except (PDFObjectError, PDFSyntaxError):
                    count_val = None
                is_open = not (
                    isinstance(count_val, int)
                    and not isinstance(count_val, bool)
                    and count_val < 0
                )

                children: List[OutlineItem] = []
                if "First" in node and level < MAX_OUTLINE_DEPTH:
                    children = _walk_level(node.get("First"), level + 1)

                if title or children:
                    items.append(
                        OutlineItem(
                            title=title,
                            level=level,
                            page_number=page_num,
                            top=top,
                            uri=uri,
                            is_open=is_open,
                            children=children,
                        )
                    )

                curr_ref = node.get("Next")
            return items

        return _walk_level(first_ref, 1)
