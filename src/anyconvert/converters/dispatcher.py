"""Universal converter registry and dispatcher for any-to-any document conversions.

Provides a zero-dependency extensible hub-and-spoke (source -> DocumentIR -> target)
and direct ((source, target) -> bytes) conversion registry with automatic source
format detection, alias normalization, and CLI/API introspection.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import pathlib
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
import zipfile

from anyconvert.common.reader import ByteReader
from anyconvert.emitters.base import BaseEmitter, ConversionMode
from anyconvert.exceptions import SerializationError, UnsupportedFormatError
from anyconvert.ir.model import BlockNode, DocumentIR, DocumentPage, Table

SingleSourceInput = Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader, DocumentIR]
SourceInput = Union[
    SingleSourceInput,
    Sequence[Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader]],
]


@dataclass(slots=True)
class ConversionOptions:
    """Options passed through the converter registry to readers, filters, and emitters."""

    mode: ConversionMode = ConversionMode.FLOW
    password: str = ""
    output_path: Optional[pathlib.Path] = None
    image_dir: Optional[pathlib.Path] = None
    image_link_prefix: Optional[str] = None
    table_index: Optional[int] = None
    export_tables_only: bool = False
    jobs: int = 1
    extra: Dict[str, Any] = field(default_factory=dict)


SourceReader = Callable[[SourceInput, ConversionOptions], DocumentIR]
TargetEmitterFactory = Callable[[ConversionOptions], BaseEmitter]
DirectConverter = Callable[[SourceInput, ConversionOptions], bytes]


@dataclass(frozen=True, slots=True)
class ConverterRoute:
    """Metadata describing an available (source_format, target_format) conversion route."""

    source_format: str
    target_format: str
    kind: str  # 'direct' or 'ir'
    description: str = ""


FORMAT_ALIASES: Dict[str, str] = {
    "markdown": "md",
    "mdown": "md",
    "mkd": "md",
    "htm": "html",
    "xhtml": "html",
    "typ": "typst",
    "tex": "latex",
    "text": "txt",
    "jpg": "jpeg",
    "jpe": "jpeg",
    "tif": "tiff",
    "jpx": "jp2",
    "document_ir": "ir",
    "documentir": "ir",
}

_SNIFF_LIMIT = 65536


def normalize_format(fmt: str) -> str:
    """Normalize a format string or file extension to its canonical lowercase key."""
    cleaned = fmt.strip().lower().lstrip(".")
    return FORMAT_ALIASES.get(cleaned, cleaned)


def _sniff_zip_format(raw: bytes) -> Optional[str]:
    """Identify ZIP-backed office or e-book container formats when buffer is complete."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = set(zf.namelist())
            if "word/document.xml" in names:
                return "docx"
            if "ppt/presentation.xml" in names:
                return "pptx"
            if "xl/workbook.xml" in names:
                return "xlsx"
            if "mimetype" in names:
                mime = zf.read("mimetype").decode("ascii", errors="ignore").strip().lower()
                if "opendocument.text" in mime:
                    return "odt"
                if "opendocument.presentation" in mime:
                    return "odp"
                if "epub+zip" in mime:
                    return "epub"
    except (zipfile.BadZipFile, OSError, KeyError):
        return None
    return None


def _sniff_bytes_format(raw: bytes) -> Optional[str]:
    """Detect source document format from magic bytes or textual signatures."""
    if not raw:
        return None

    # PDF header may be preceded by up to 1024 bytes of junk/whitespace per ISO 32000-1
    if b"%PDF-" in raw[:1024]:
        return "pdf"

    # Raster image magic bytes
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xFF\xD8\xFF"):
        return "jpeg"
    if raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return "webp"
    if raw.startswith(b"BM"):
        return "bmp"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return "gif"
    if raw.startswith(b"II*\x00") or raw.startswith(b"MM\x00*"):
        return "tiff"
    if raw.startswith(b"\x00\x00\x00\x0cjP") or raw.startswith(b"\xFF\x4F\xFF\x51"):
        return "jp2"

    # ZIP-based containers (DOCX, PPTX, XLSX, ODT, ODP, EPUB)
    if raw.startswith(b"PK\x03\x04"):
        return _sniff_zip_format(raw)

    # Textual markup / JSON AST detection
    sample = raw[:4096].lstrip()
    if sample.startswith(b"{"):
        if b'"schema_version"' in sample or b'"pages"' in sample:
            return "json"

    low = sample.lower()
    if (
        low.startswith(b"<!doctype html")
        or low.startswith(b"<html")
        or low.startswith(b"<head")
        or low.startswith(b"<body")
    ):
        return "html"

    if low.startswith(b"<svg") or (low.startswith(b"<?xml") and b"<svg" in low):
        return "svg"

    return None


def detect_source_format(
    source: SourceInput,
    *,
    hint: Optional[str] = None,
    default: str = "pdf",
) -> str:
    """Detect the canonical source format of an input object, path, or byte buffer."""
    if hint is not None and hint.strip():
        return normalize_format(hint)

    if isinstance(source, DocumentIR):
        return "ir"

    if isinstance(source, (list, tuple)):
        if not source:
            raise ValueError("Empty source sequence")
        return "images"

    if isinstance(source, (str, pathlib.Path)):
        path = pathlib.Path(source)
        try:
            if path.is_dir():
                return "images"
        except OSError:
            pass
        if path.suffix:
            return normalize_format(path.suffix)
        try:
            if path.is_file():
                raw = path.read_bytes()
                sniffed = _sniff_bytes_format(raw)
                if sniffed is not None:
                    return sniffed
        except OSError:
            pass
        return normalize_format(default)

    if isinstance(source, ByteReader):
        sniffed = _sniff_bytes_format(bytes(source.slice(0, source.length)))
        return sniffed if sniffed is not None else normalize_format(default)

    if isinstance(source, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(source)
        sniffed = _sniff_bytes_format(raw_bytes)
        if sniffed is None and len(raw_bytes) > _SNIFF_LIMIT:
            sniffed = _sniff_bytes_format(raw_bytes[:_SNIFF_LIMIT])
        return sniffed if sniffed is not None else normalize_format(default)

    raise TypeError(f"Unsupported source type: {type(source).__name__}")


def _filter_ir_tables(
    doc_ir: DocumentIR,
    *,
    table_index: Optional[int] = None,
    export_tables_only: bool = False,
) -> DocumentIR:
    """Filter a DocumentIR to retain only Table blocks (or a specific 0-based table_index)."""
    if not export_tables_only and table_index is None:
        return doc_ir

    total_tables = sum(
        1 for page in doc_ir.pages for blk in page.blocks if isinstance(blk, Table)
    )
    if total_tables == 0:
        if table_index is not None:
            raise SerializationError(
                f"No tables found in document (requested table_index={table_index})"
            )
        raise SerializationError("No tables found in document (--export-tables-only)")

    if table_index is not None and (table_index < 0 or table_index >= total_tables):
        raise SerializationError(
            f"table_index {table_index} out of range (found {total_tables} table(s): 0..{total_tables - 1})"
        )

    filtered_pages: List[DocumentPage] = []
    running_idx = 0
    for page in doc_ir.pages:
        kept_blocks: List[BlockNode] = []
        for blk in page.blocks:
            if isinstance(blk, Table):
                if table_index is None or running_idx == table_index:
                    kept_blocks.append(blk)
                running_idx += 1
        if kept_blocks:
            filtered_pages.append(
                DocumentPage(
                    page_number=len(filtered_pages) + 1,
                    width=page.width,
                    height=page.height,
                    margin_top=page.margin_top,
                    margin_bottom=page.margin_bottom,
                    margin_left=page.margin_left,
                    margin_right=page.margin_right,
                    blocks=kept_blocks,
                    header=None,
                    footer=None,
                )
            )
    return DocumentIR(pages=filtered_pages, metadata=dict(doc_ir.metadata))


def _read_raw_bytes(source: SourceInput) -> bytes:
    """Read raw bytes from a path, ByteReader, or buffer-like source input."""
    if isinstance(source, (str, pathlib.Path)):
        return pathlib.Path(source).read_bytes()
    if isinstance(source, ByteReader):
        return bytes(source.slice(0, source.length))
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source)
    raise TypeError(f"Unsupported source type: {type(source).__name__}")


class ConverterRegistry:
    """Unified registry mapping (source_format, target_format) pairs to converter pipelines."""

    def __init__(self) -> None:
        self._readers: Dict[str, Tuple[SourceReader, str]] = {}
        self._emitters: Dict[str, Tuple[TargetEmitterFactory, str]] = {}
        self._direct: Dict[Tuple[str, str], Tuple[DirectConverter, str]] = {}

    def register_reader(
        self,
        source_format: str,
        reader: SourceReader,
        *,
        description: str = "",
    ) -> None:
        """Register a source-to-DocumentIR reader for source_format."""
        key = normalize_format(source_format)
        self._readers[key] = (reader, description)

    def register_emitter(
        self,
        target_format: str,
        factory: TargetEmitterFactory,
        *,
        description: str = "",
    ) -> None:
        """Register a DocumentIR-to-target emitter factory for target_format."""
        key = normalize_format(target_format)
        self._emitters[key] = (factory, description)

    def register_direct(
        self,
        source_format: str,
        target_format: str,
        converter: DirectConverter,
        *,
        description: str = "",
    ) -> None:
        """Register a direct (source_format, target_format) -> bytes converter pipeline."""
        src_key = normalize_format(source_format)
        dst_key = normalize_format(target_format)
        self._direct[(src_key, dst_key)] = (converter, description)

    def unregister_direct(self, source_format: str, target_format: str) -> bool:
        """Remove a previously registered direct converter route; return True if removed."""
        pair = (normalize_format(source_format), normalize_format(target_format))
        return self._direct.pop(pair, None) is not None

    def source_formats(self) -> List[str]:
        """Return sorted list of all supported source format identifiers."""
        sources = set(self._readers.keys())
        for src, _ in self._direct:
            sources.add(src)
        return sorted(sources)

    def target_formats(self) -> List[str]:
        """Return sorted list of all supported target format identifiers."""
        targets = set(self._emitters.keys())
        for _, dst in self._direct:
            targets.add(dst)
        return sorted(targets)

    def can_read(self, source_format: str) -> bool:
        """Return True if a source reader is registered for source_format."""
        return normalize_format(source_format) in self._readers

    def can_emit(self, target_format: str) -> bool:
        """Return True if a target emitter is registered for target_format."""
        return normalize_format(target_format) in self._emitters

    def supports(self, source_format: str, target_format: str) -> bool:
        """Return True if the registry can convert from source_format to target_format."""
        src = normalize_format(source_format)
        dst = normalize_format(target_format)
        if (src, dst) in self._direct:
            return True
        return src in self._readers and dst in self._emitters

    def list_routes(
        self,
        source_format: Optional[str] = None,
        target_format: Optional[str] = None,
    ) -> List[ConverterRoute]:
        """List all registered conversion routes, optionally filtered by source/target."""
        src_filter = normalize_format(source_format) if source_format else None
        dst_filter = normalize_format(target_format) if target_format else None

        routes: Dict[Tuple[str, str], ConverterRoute] = {}

        # Hub-and-spoke IR routes
        for src, (_, src_desc) in self._readers.items():
            if src_filter is not None and src != src_filter:
                continue
            for dst, (_, dst_desc) in self._emitters.items():
                if dst_filter is not None and dst != dst_filter:
                    continue
                if src == dst and src != "json":
                    continue
                desc = f"{src} -> DocumentIR -> {dst}"
                if src_desc or dst_desc:
                    desc = f"{src} -> DocumentIR -> {dst}"
                routes[(src, dst)] = ConverterRoute(
                    source_format=src,
                    target_format=dst,
                    kind="ir",
                    description=desc,
                )

        # Direct routes override hub-and-spoke entries for the same pair
        for (src, dst), (_, desc) in self._direct.items():
            if src_filter is not None and src != src_filter:
                continue
            if dst_filter is not None and dst != dst_filter:
                continue
            routes[(src, dst)] = ConverterRoute(
                source_format=src,
                target_format=dst,
                kind="direct",
                description=desc or f"direct {src} -> {dst}",
            )

        return [routes[key] for key in sorted(routes.keys())]

    def format_converters_table(self) -> str:
        """Render a clean plain-text summary table of all registered converter pipelines."""
        sources = self.source_formats()
        targets = self.target_formats()
        routes = self.list_routes()

        grouped: Dict[str, List[str]] = {}
        for route in routes:
            label = f"{route.target_format}*" if route.kind == "direct" else route.target_format
            grouped.setdefault(route.source_format, []).append(label)

        lines: List[str] = [
            "Registered Converters",
            "=====================",
            f"Sources ({len(sources)}): {', '.join(sources)}",
            f"Targets ({len(targets)}): {', '.join(targets)}",
            "",
            "Routes:",
        ]
        for src in sorted(grouped.keys()):
            lines.append(f"  {src:<6} -> {', '.join(grouped[src])}")

        has_direct = any(r.kind == "direct" for r in routes)
        if has_direct:
            lines.append("")
            lines.append("* direct converter pipeline")
        lines.append(f"Total routes: {len(routes)}")
        return "\n".join(lines)

    def read_to_ir(
        self,
        source: SourceInput,
        *,
        source_format: Optional[str] = None,
        options: Optional[ConversionOptions] = None,
    ) -> DocumentIR:
        """Parse source into a validated DocumentIR using its registered reader."""
        opts = options if options is not None else ConversionOptions()
        src_fmt = detect_source_format(source, hint=source_format)
        entry = self._readers.get(src_fmt)
        if entry is None:
            raise UnsupportedFormatError(
                format_name=src_fmt,
                supported_formats=self.source_formats(),
            )
        reader, _ = entry
        return reader(source, opts)

    def convert(
        self,
        source: SourceInput,
        target_format: str,
        *,
        source_format: Optional[str] = None,
        options: Optional[ConversionOptions] = None,
    ) -> bytes:
        """Dispatch conversion from source to target_format via direct or IR pipeline."""
        opts = options if options is not None else ConversionOptions()
        dst_fmt = normalize_format(target_format)

        # Validate target format early before reading disk or parsing input
        target_supported = (dst_fmt in self._emitters) or any(
            d == dst_fmt for _, d in self._direct
        )
        if not target_supported:
            raise UnsupportedFormatError(
                format_name=target_format,
                supported_formats=self.target_formats(),
            )

        src_fmt = detect_source_format(source, hint=source_format)

        # Prefer direct converter route when registered
        direct_entry = self._direct.get((src_fmt, dst_fmt))
        if direct_entry is not None:
            direct_fn, _ = direct_entry
            return direct_fn(source, opts)

        # Hub-and-spoke IR conversion pipeline
        reader_entry = self._readers.get(src_fmt)
        if reader_entry is None:
            raise UnsupportedFormatError(
                format_name=src_fmt,
                supported_formats=self.source_formats(),
            )
        emitter_entry = self._emitters.get(dst_fmt)
        if emitter_entry is None:
            raise UnsupportedFormatError(
                format_name=target_format,
                supported_formats=self.target_formats(),
            )

        reader, _ = reader_entry
        emitter_factory, _ = emitter_entry

        doc_ir = reader(source, opts)
        if dst_fmt not in ("csv", "xlsx") and (
            opts.export_tables_only or opts.table_index is not None
        ):
            doc_ir = _filter_ir_tables(
                doc_ir,
                table_index=opts.table_index,
                export_tables_only=opts.export_tables_only,
            )

        emitter = emitter_factory(opts)
        return emitter.emit(doc_ir, mode=opts.mode)


# ==============================================================================
# Default Global Registry
# ==============================================================================


def _narrow_single_source(source: SourceInput) -> SingleSourceInput:
    if isinstance(source, (list, tuple)):
        raise TypeError("Multiple input files are only supported for image conversions")
    if isinstance(source, (str, pathlib.Path, bytes, bytearray, memoryview, ByteReader, DocumentIR)):
        return source
    raise TypeError(f"Unsupported source type: {type(source).__name__}")


def _read_pdf_to_ir(source: SourceInput, options: ConversionOptions) -> DocumentIR:
    from anyconvert.api import pdf_to_document_ir

    return pdf_to_document_ir(
        _narrow_single_source(source),
        password=options.password,
        mode=options.mode,
        jobs=options.jobs,
    )


def _read_json_to_ir(source: SourceInput, _options: ConversionOptions) -> DocumentIR:
    if isinstance(source, DocumentIR):
        return source
    raw = _read_raw_bytes(source)
    return DocumentIR.from_json(raw)


def _read_ir_passthrough(source: SourceInput, _options: ConversionOptions) -> DocumentIR:
    if not isinstance(source, DocumentIR):
        raise TypeError(f"Expected DocumentIR for 'ir' source format, got {type(source).__name__}")
    return source


def _read_markdown_to_ir(source: SourceInput, options: ConversionOptions) -> DocumentIR:
    from anyconvert.converters.md_to_ir import markdown_to_document_ir

    single = _narrow_single_source(source)
    if isinstance(single, DocumentIR):
        return single
    split_hr = bool(options.extra.get("split_pages_on_hr", False))
    base_dir_opt = options.extra.get("base_dir")
    eff_base_dir = pathlib.Path(base_dir_opt) if isinstance(base_dir_opt, (str, pathlib.Path)) else None
    return markdown_to_document_ir(
        single,
        base_dir=eff_base_dir,
        split_pages_on_hr=split_hr,
    )


def _read_docx_to_ir(source: SourceInput, _options: ConversionOptions) -> DocumentIR:
    from anyconvert.converters.docx_to_ir import docx_to_document_ir

    return docx_to_document_ir(_narrow_single_source(source))


def _read_html_to_ir(source: SourceInput, options: ConversionOptions) -> DocumentIR:
    from anyconvert.converters.html_to_ir import html_to_document_ir

    single = _narrow_single_source(source)
    if isinstance(single, DocumentIR):
        return single
    base_dir_opt = options.extra.get("base_dir")
    eff_base_dir = (
        pathlib.Path(base_dir_opt)
        if isinstance(base_dir_opt, (str, pathlib.Path))
        else None
    )
    return html_to_document_ir(single, base_dir=eff_base_dir)


def _read_images_to_ir(source: SourceInput, options: ConversionOptions) -> DocumentIR:
    from anyconvert.converters.image_to_ir import images_to_document_ir

    extra = options.extra
    page_w = float(extra["page_width"]) if "page_width" in extra else None
    page_h = float(extra["page_height"]) if "page_height" in extra else None
    margin = float(extra["margin"]) if "margin" in extra else None
    dpi = float(extra.get("dpi", 96.0))
    recursive = bool(extra.get("recursive", False))
    title_opt = extra.get("title")
    title = str(title_opt) if title_opt is not None else None
    return images_to_document_ir(
        source,
        page_width=page_w,
        page_height=page_h,
        margin=margin,
        dpi=dpi,
        recursive=recursive,
        title=title,
    )


def _convert_images_to_pdf(source: SourceInput, options: ConversionOptions) -> bytes:
    from anyconvert.converters.image_to_ir import document_ir_images_to_pdf

    doc_ir = _read_images_to_ir(source, options)
    return document_ir_images_to_pdf(doc_ir)


def build_default_registry() -> ConverterRegistry:
    """Construct a ConverterRegistry preloaded with all built-in readers and emitters."""
    from anyconvert.emitters.csv import CsvEmitter
    from anyconvert.emitters.docx import DocxEmitter
    from anyconvert.emitters.epub import EpubEmitter
    from anyconvert.emitters.html import HTMLEmitter
    from anyconvert.emitters.json_ast import JsonEmitter
    from anyconvert.emitters.latex import LatexEmitter
    from anyconvert.emitters.md import MarkdownEmitter
    from anyconvert.emitters.odp import OdpEmitter
    from anyconvert.emitters.odt import OdtEmitter
    from anyconvert.emitters.pptx import PptxEmitter
    from anyconvert.emitters.rtf import RtfEmitter
    from anyconvert.emitters.svg import SvgEmitter
    from anyconvert.emitters.txt import TxtEmitter
    from anyconvert.emitters.typst import TypstEmitter
    from anyconvert.emitters.xlsx import XlsxEmitter

    registry = ConverterRegistry()

    # Built-in source readers
    registry.register_reader("pdf", _read_pdf_to_ir, description="PDF 1.0-2.0 parser")
    registry.register_reader("docx", _read_docx_to_ir, description="WordprocessingML (DOCX) parser")
    registry.register_reader("html", _read_html_to_ir, description="HTML5 DOM parser")
    registry.register_reader("md", _read_markdown_to_ir, description="CommonMark / GFM parser")
    registry.register_reader("json", _read_json_to_ir, description="DocumentIR JSON AST v1.0")
    registry.register_reader("ir", _read_ir_passthrough, description="In-memory DocumentIR")

    # Standalone image and multi-image/folder readers + direct Image -> PDF 1.4 routes
    for img_fmt in ("png", "jpeg", "webp", "bmp", "gif", "tiff", "images"):
        registry.register_reader(
            img_fmt,
            _read_images_to_ir,
            description=f"Standalone {img_fmt.upper()} image reader",
        )
        registry.register_direct(
            img_fmt,
            "pdf",
            _convert_images_to_pdf,
            description=f"Direct {img_fmt.upper()} -> PDF 1.4",
        )

    # Built-in target emitters (15 formats)
    registry.register_emitter("docx", lambda _o: DocxEmitter(), description="WordprocessingML")
    registry.register_emitter("pptx", lambda _o: PptxEmitter(), description="PresentationML")
    registry.register_emitter("odt", lambda _o: OdtEmitter(), description="OpenDocument Text")
    registry.register_emitter("odp", lambda _o: OdpEmitter(), description="OpenDocument Presentation")
    registry.register_emitter("txt", lambda _o: TxtEmitter(), description="Plaintext / box canvas")
    registry.register_emitter("svg", lambda _o: SvgEmitter(), description="W3C SVG 1.1")
    registry.register_emitter("html", lambda _o: HTMLEmitter(), description="Self-contained HTML5")
    registry.register_emitter(
        "md",
        lambda o: MarkdownEmitter(image_dir=o.image_dir, image_link_prefix=o.image_link_prefix),
        description="CommonMark / GFM",
    )
    registry.register_emitter("epub", lambda _o: EpubEmitter(), description="EPUB 3.3 e-book")
    registry.register_emitter("rtf", lambda _o: RtfEmitter(), description="RTF 1.9.1")
    registry.register_emitter(
        "typst",
        lambda o: TypstEmitter(image_dir=o.image_dir, image_link_prefix=o.image_link_prefix),
        description="Typst markup",
    )
    registry.register_emitter(
        "latex",
        lambda o: LatexEmitter(image_dir=o.image_dir, image_link_prefix=o.image_link_prefix),
        description="LaTeX2e source",
    )
    registry.register_emitter("json", lambda _o: JsonEmitter(), description="DocumentIR JSON AST")
    registry.register_emitter(
        "csv",
        lambda o: CsvEmitter(table_index=o.table_index, export_tables_only=o.export_tables_only),
        description="RFC 4180 CSV tables",
    )
    registry.register_emitter(
        "xlsx",
        lambda o: XlsxEmitter(table_index=o.table_index, export_tables_only=o.export_tables_only),
        description="SpreadsheetML workbook",
    )

    return registry


_DEFAULT_REGISTRY: Optional[ConverterRegistry] = None


def get_default_registry() -> ConverterRegistry:
    """Return the lazily initialized global ConverterRegistry singleton."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = build_default_registry()
    return _DEFAULT_REGISTRY


def reset_default_registry() -> None:
    """Reset the global ConverterRegistry singleton (useful for isolated tests)."""
    global _DEFAULT_REGISTRY
    _DEFAULT_REGISTRY = None


__all__ = [
    "FORMAT_ALIASES",
    "SourceInput",
    "ConversionOptions",
    "SourceReader",
    "TargetEmitterFactory",
    "DirectConverter",
    "ConverterRoute",
    "ConverterRegistry",
    "normalize_format",
    "detect_source_format",
    "build_default_registry",
    "get_default_registry",
    "reset_default_registry",
]
