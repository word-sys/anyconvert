"""PDF document high-level object model and catalog/page tree resolver.

Provides access to document metadata, catalog, encryption dictionary,
and hierarchical page tree traversal with attribute inheritance.
"""

from __future__ import annotations

from collections import OrderedDict
import pathlib
import re
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union

from anyconvert.common.reader import ByteReader
from anyconvert.exceptions import (
    PDFError,
    PDFObjectError,
    PDFPasswordRequiredError,
    PDFSecurityError,
    PDFSyntaxError,
)
from anyconvert.pdf.crypto.handler import SecurityHandler
from anyconvert.pdf.parser import (
    PDFArray,
    PDFDict,
    PDFHexString,
    PDFIndirectRef,
    PDFName,
    PDFNull,
    PDFObject,
    PDFStream,
    PDFString,
)
from anyconvert.pdf.xref import XRefResolver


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
        self._resolver.close()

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

        pages_root = self._get_pages_root()
        raw_count = self._resolver.dereference(pages_root.get("Count"))
        if isinstance(raw_count, int) and raw_count >= 0:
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
    ) -> None:
        """Recursively collect leaf Page dictionaries, propagating inherited attributes."""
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
                    self._collect_pages(kid_obj, curr_inherited, out_leaves, seen)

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
            yield idx, self.get_page(idx)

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
