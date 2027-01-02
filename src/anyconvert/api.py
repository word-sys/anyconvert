"""High-level conversion API for anyconvert.

Provides zero-dependency unified conversion functions:
- convert(): Convert from file path, Path, or bytes to target format file or bytes.
- convert_bytes(): Convert from in-memory PDF bytes to target format bytes.
- pdf_to_document_ir(): Parse a PDF into a validated DocumentIR hierarchy.
"""

from __future__ import annotations

import multiprocessing
import os
import pathlib
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from anyconvert.common.reader import ByteReader
from anyconvert.converters.dispatcher import (
    ConversionOptions,
    ConverterRegistry,
    ConverterRoute,
    SourceInput,
    get_default_registry,
)
from anyconvert.converters.docx_to_ir import docx_to_document_ir
from anyconvert.converters.html_to_ir import html_to_document_ir
from anyconvert.converters.image_to_ir import (
    image_to_document_ir,
    images_to_document_ir,
    images_to_pdf,
)
from anyconvert.converters.md_to_ir import markdown_to_document_ir
from anyconvert.emitters.base import BaseEmitter, ConversionMode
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
from anyconvert.exceptions import (
    AnyConvertError,
    PDFSyntaxError,
    SerializationError,
    UnsupportedFormatError,
)
from anyconvert.ir.builder import DocumentIRBuilder
from anyconvert.ir.model import BlockNode, DocumentIR, DocumentPage, Table
from anyconvert.layout.cluster import cluster_characters_to_words, cluster_words_to_lines
from anyconvert.layout.flow import (
    detect_repeating_headers_footers,
    is_footer_candidate,
    is_header_candidate,
    is_page_number_pattern,
)
from anyconvert.pdf.content.interpreter import ContentInterpreter, InterpreterOutput
from anyconvert.pdf.document import PDFDocument
from anyconvert.pdf.parser import PDFArray, PDFDict, PDFIndirectRef

SUPPORTED_FORMATS: Set[str] = {
    "docx",
    "pptx",
    "odt",
    "odp",
    "txt",
    "svg",
    "html",
    "md",
    "epub",
    "rtf",
    "typst",
    "latex",
    "json",
    "csv",
    "xlsx",
    "pdf",
}


def _resolve_conversion_mode(mode: Union[ConversionMode, str]) -> ConversionMode:
    """Normalize and validate ConversionMode from string or enum."""
    if isinstance(mode, ConversionMode):
        return mode
    if isinstance(mode, str):
        normalized = mode.lower().strip()
        if normalized == "flow":
            return ConversionMode.FLOW
        elif normalized == "canvas":
            return ConversionMode.CANVAS
        raise ValueError(
            f"Invalid conversion mode: '{mode}'. Must be 'flow' or 'canvas'."
        )
    raise TypeError(f"Invalid mode type: {type(mode).__name__}. Must be ConversionMode or str.")


def _resolve_image_extraction(
    extract_images: Optional[Union[bool, str, pathlib.Path]],
    output_path: Optional[Union[str, pathlib.Path]],
) -> Tuple[Optional[pathlib.Path], Optional[str]]:
    """Resolve target directory and Markdown link prefix for image extraction."""
    if extract_images is None or extract_images is False:
        return None, None

    if extract_images is True or (isinstance(extract_images, str) and not extract_images.strip()):
        if output_path is not None:
            img_dir = pathlib.Path(output_path).parent / "images"
        else:
            img_dir = pathlib.Path("images")
        return img_dir, "images"

    if isinstance(extract_images, (str, pathlib.Path)):
        img_dir = pathlib.Path(extract_images)
        if output_path is not None:
            base_dir = pathlib.Path(output_path).resolve().parent
            target_dir = img_dir.resolve()
            try:
                rel = os.path.relpath(target_dir, start=base_dir)
                link_prefix = pathlib.Path(rel).as_posix()
            except ValueError:
                link_prefix = img_dir.as_posix()
            return img_dir, link_prefix

        if not img_dir.is_absolute():
            return img_dir, img_dir.as_posix()
        try:
            rel = os.path.relpath(img_dir, start=pathlib.Path.cwd())
            link_prefix = pathlib.Path(rel).as_posix()
        except ValueError:
            link_prefix = img_dir.as_posix()
        return img_dir, link_prefix

    raise TypeError(
        f"Invalid extract_images type: {type(extract_images).__name__}. Must be bool, str, Path, or None."
    )


def _get_emitter(
    output_format: str,
    image_dir: Optional[Union[str, pathlib.Path]] = None,
    image_link_prefix: Optional[str] = None,
    table_index: Optional[int] = None,
    export_tables_only: bool = False,
) -> BaseEmitter:
    """Instantiate and return the appropriate emitter for the requested format."""
    fmt = output_format.lower().strip().lstrip(".")
    if fmt == "docx":
        return DocxEmitter()
    elif fmt == "pptx":
        return PptxEmitter()
    elif fmt == "odt":
        return OdtEmitter()
    elif fmt == "odp":
        return OdpEmitter()
    elif fmt == "txt":
        return TxtEmitter()
    elif fmt == "svg":
        return SvgEmitter()
    elif fmt == "html":
        return HTMLEmitter()
    elif fmt in ("md", "markdown"):
        return MarkdownEmitter(
            image_dir=image_dir,
            image_link_prefix=image_link_prefix,
        )
    elif fmt == "epub":
        return EpubEmitter()
    elif fmt == "rtf":
        return RtfEmitter()
    elif fmt in ("typst", "typ"):
        return TypstEmitter(
            image_dir=image_dir,
            image_link_prefix=image_link_prefix,
        )
    elif fmt in ("latex", "tex"):
        return LatexEmitter(
            image_dir=image_dir,
            image_link_prefix=image_link_prefix,
        )
    elif fmt == "json":
        return JsonEmitter()
    elif fmt == "csv":
        return CsvEmitter(
            table_index=table_index,
            export_tables_only=export_tables_only,
        )
    elif fmt == "xlsx":
        return XlsxEmitter(
            table_index=table_index,
            export_tables_only=export_tables_only,
        )
    raise UnsupportedFormatError(
        format_name=output_format,
        supported_formats=sorted(list(SUPPORTED_FORMATS)),
    )


def _filter_document_ir_tables(
    doc_ir: DocumentIR,
    *,
    table_index: Optional[int] = None,
    export_tables_only: bool = False,
) -> DocumentIR:
    """Filter a DocumentIR to retain only Table blocks (or a specific table_index)."""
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


PARALLEL_PAGE_THRESHOLD: int = 20

# Module-level worker state initialized once per worker process (fork & spawn safe)
_WORKER_DOC: Optional[PDFDocument] = None
_WORKER_BUILDER: Optional[DocumentIRBuilder] = None
_WORKER_INTERPRETED: Dict[int, Tuple[InterpreterOutput, float, float]] = {}


def _resolve_jobs(jobs: int) -> int:
    """Validate and normalize the requested worker process count."""
    if isinstance(jobs, bool) or not isinstance(jobs, int):
        raise TypeError(f"jobs must be an int, got {type(jobs).__name__}")
    if jobs < 0:
        raise ValueError(f"jobs must be >= 0, got {jobs}")
    if jobs == 0:
        return max(1, os.cpu_count() or 1)
    return jobs


def _partition_page_indices(page_count: int, num_chunks: int) -> List[List[int]]:
    """Split ``range(page_count)`` evenly into contiguous non-empty index chunks."""
    if page_count <= 0:
        return []
    k = max(1, min(page_count, num_chunks))
    base, rem = divmod(page_count, k)
    chunks: List[List[int]] = []
    start = 0
    for idx in range(k):
        size = base + (1 if idx < rem else 0)
        chunks.append(list(range(start, start + size)))
        start += size
    return chunks


def _interpret_single_page(
    doc: PDFDocument, page_idx: int
) -> Tuple[InterpreterOutput, float, float]:
    """Interpret one PDF page into ``(InterpreterOutput, width_pt, height_pt)``."""
    page_dict = doc.get_page(page_idx)
    x0, y0, x1, y1 = doc.get_page_box(page_dict)
    page_w = max(1.0, abs(x1 - x0))
    page_h = max(1.0, abs(y1 - y0))

    raw_res = page_dict.get("Resources")
    if isinstance(raw_res, PDFIndirectRef):
        raw_res = doc.resolver.dereference(raw_res)
    page_res = raw_res if isinstance(raw_res, PDFDict) else PDFDict()

    content_bytes = doc.get_page_content_bytes(page_dict)
    interpreter = ContentInterpreter(resources=page_res, resolver=doc.resolver)
    output = interpreter.interpret(content_bytes)
    return output, page_w, page_h


def _extract_margin_candidates(
    lines: Sequence[Any],
    page_height: float = 792.0,
    top_margin: float = 72.0,
    bottom_margin: float = 72.0,
) -> Tuple[Set[str], Set[str]]:
    """Extract per-page header/footer text candidates matching detect_repeating_headers_footers."""
    p_headers: Set[str] = set()
    p_footers: Set[str] = set()
    for line in lines:
        text = str(line.text).strip()
        if not text or is_page_number_pattern(text):
            continue
        if is_header_candidate(line, page_height, top_margin):
            p_headers.add(text)
        elif is_footer_candidate(line, page_height, bottom_margin):
            p_footers.add(text)
    return p_headers, p_footers


def _init_pdf_worker(worker_source: Union[str, bytes], password: str) -> None:
    """Initialize lazy PDFDocument and DocumentIRBuilder once per worker process."""
    global _WORKER_DOC, _WORKER_BUILDER, _WORKER_INTERPRETED
    doc = PDFDocument(worker_source, auth_key=password)
    _WORKER_DOC = doc
    _WORKER_BUILDER = DocumentIRBuilder(resolver=doc.resolver)
    _WORKER_INTERPRETED = {}


def _worker_interpret_chunk(
    page_indices: List[int],
) -> List[Tuple[int, Set[str], Set[str]]]:
    """Interpret a chunk of pages in a worker and return compact margin candidates."""
    assert _WORKER_DOC is not None
    results: List[Tuple[int, Set[str], Set[str]]] = []
    for page_idx in page_indices:
        output, page_w, page_h = _interpret_single_page(_WORKER_DOC, page_idx)
        _WORKER_INTERPRETED[page_idx] = (output, page_w, page_h)
        words = cluster_characters_to_words(output.text_elements, page_height=page_h)
        lines = cluster_words_to_lines(words)
        p_headers, p_footers = _extract_margin_candidates(lines)
        results.append((page_idx, p_headers, p_footers))
    return results


def _worker_build_chunk(
    task: Tuple[List[int], Set[str], Set[str], str],
) -> List[Tuple[int, DocumentPage]]:
    """Build final DocumentPage objects in a worker for a chunk of page indices."""
    assert _WORKER_DOC is not None and _WORKER_BUILDER is not None
    page_indices, known_headers, known_footers, mode_value = task
    conv_mode = _resolve_conversion_mode(mode_value)
    built: List[Tuple[int, DocumentPage]] = []
    for page_idx in page_indices:
        cached = _WORKER_INTERPRETED.pop(page_idx, None)
        if cached is None:
            output, page_w, page_h = _interpret_single_page(_WORKER_DOC, page_idx)
        else:
            output, page_w, page_h = cached
        page = _WORKER_BUILDER.build_page(
            output=output,
            page_width=page_w,
            page_height=page_h,
            page_number=page_idx + 1,
            known_headers=known_headers,
            known_footers=known_footers,
            mode=conv_mode,
        )
        built.append((page_idx, page))
    return built


def _process_pages_parallel(
    worker_source: Union[str, bytes],
    password: str,
    page_count: int,
    conv_mode: ConversionMode,
    worker_count: int,
) -> List[DocumentPage]:
    """Interpret and build PDF pages across a multiprocessing worker pool."""
    chunks = _partition_page_indices(page_count, worker_count)
    with multiprocessing.Pool(
        processes=worker_count,
        initializer=_init_pdf_worker,
        initargs=(worker_source, password),
    ) as pool:
        margin_chunks = pool.map(_worker_interpret_chunk, chunks)

        header_counts: Dict[str, int] = {}
        footer_counts: Dict[str, int] = {}
        for chunk_res in margin_chunks:
            for _, p_headers, p_footers in chunk_res:
                for h in p_headers:
                    header_counts[h] = header_counts.get(h, 0) + 1
                for f in p_footers:
                    footer_counts[f] = footer_counts.get(f, 0) + 1

        known_headers = {h for h, count in header_counts.items() if count >= 2}
        known_footers = {f for f, count in footer_counts.items() if count >= 2}

        build_tasks = [
            (chunk, known_headers, known_footers, conv_mode.value) for chunk in chunks
        ]
        built_chunks = pool.map(_worker_build_chunk, build_tasks)

    ordered: List[Tuple[int, DocumentPage]] = [
        item for chunk_pages in built_chunks for item in chunk_pages
    ]
    ordered.sort(key=lambda pair: pair[0])
    return [page for _, page in ordered]


def _process_pages_sequential(
    doc: PDFDocument,
    ir_builder: DocumentIRBuilder,
    conv_mode: ConversionMode,
) -> List[DocumentPage]:
    """Interpret and build all PDF pages sequentially in the current process."""
    interpreted_pages: List[Tuple[InterpreterOutput, float, float]] = []
    pages_lines: List[List[Any]] = []

    for page_idx in range(doc.page_count):
        output, page_w, page_h = _interpret_single_page(doc, page_idx)
        interpreted_pages.append((output, page_w, page_h))
        words = cluster_characters_to_words(output.text_elements, page_height=page_h)
        lines = cluster_words_to_lines(words)
        pages_lines.append(lines)

    known_headers: Set[str] = set()
    known_footers: Set[str] = set()
    if len(pages_lines) > 1:
        known_headers, known_footers = detect_repeating_headers_footers(pages_lines)

    pages: List[DocumentPage] = []
    for page_idx, (output, page_w, page_h) in enumerate(interpreted_pages):
        built_page = ir_builder.build_page(
            output=output,
            page_width=page_w,
            page_height=page_h,
            page_number=page_idx + 1,
            known_headers=known_headers,
            known_footers=known_footers,
            mode=conv_mode,
        )
        pages.append(built_page)
    return pages


def pdf_to_document_ir(
    source: Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader, DocumentIR],
    password: str = "",
    mode: Union[ConversionMode, str] = ConversionMode.FLOW,
    jobs: int = 1,
) -> DocumentIR:
    """Parse a PDF document source into a fully validated DocumentIR hierarchy.

    Args:
        source: File path, Path, raw bytes, ByteReader, or existing DocumentIR.
        password: Optional decryption password for encrypted PDFs.
        mode: Layout conversion mode (ConversionMode.FLOW or ConversionMode.CANVAS).
        jobs: Number of worker processes (1 = sequential, 0 = auto CPU count).
            Parallel processing activates when jobs > 1 and page_count > 20.

    Returns:
        DocumentIR: Validated intermediate representation of the document.

    Raises:
        PDFSyntaxError: If the PDF structure is corrupted or contains no pages.
        PDFPasswordRequiredError: If the document is password-protected and an incorrect or empty password was given.
        ValueError: If jobs is negative.
    """
    effective_jobs = _resolve_jobs(jobs)
    if isinstance(source, DocumentIR):
        return source

    conv_mode = _resolve_conversion_mode(mode)
    reader: ByteReader
    source_path_str: Optional[str] = None
    if isinstance(source, (str, pathlib.Path)):
        resolved_path = pathlib.Path(source)
        source_path_str = str(resolved_path.resolve())
        raw_bytes = resolved_path.read_bytes()
        reader = ByteReader(raw_bytes)
    elif isinstance(source, ByteReader):
        reader = source
    elif isinstance(source, (bytes, bytearray, memoryview)):
        reader = ByteReader(source)
    else:
        raise TypeError(f"Unsupported source type: {type(source).__name__}")

    doc = PDFDocument(reader, auth_key=password)

    if doc.page_count == 0:
        raise PDFSyntaxError("PDF contains no valid pages")

    ir_builder = DocumentIRBuilder(resolver=doc.resolver)
    pages: Optional[List[DocumentPage]] = None

    if effective_jobs > 1 and doc.page_count > PARALLEL_PAGE_THRESHOLD:
        worker_count = min(effective_jobs, doc.page_count)
        worker_source: Union[str, bytes]
        if source_path_str is not None:
            worker_source = source_path_str
        elif isinstance(source, ByteReader):
            worker_source = source.to_bytes()
        elif isinstance(source, (bytes, bytearray, memoryview)):
            worker_source = bytes(source)
        else:
            worker_source = reader.to_bytes()

        try:
            pages = _process_pages_parallel(
                worker_source=worker_source,
                password=password,
                page_count=doc.page_count,
                conv_mode=conv_mode,
                worker_count=worker_count,
            )
        except (PermissionError, OSError):
            pages = None

    if pages is None:
        pages = _process_pages_sequential(doc, ir_builder, conv_mode)

    metadata = doc.get_metadata()
    outlines = doc.get_outlines()
    return ir_builder.build_document(pages, metadata=metadata, outlines=outlines)


def convert(
    input_path: SourceInput,
    output_format: str = "docx",
    output_path: Optional[Union[str, pathlib.Path]] = None,
    mode: Union[ConversionMode, str] = ConversionMode.FLOW,
    password: str = "",
    extract_images: Optional[Union[bool, str, pathlib.Path]] = None,
    table_index: Optional[int] = None,
    export_tables_only: bool = False,
    source_format: Optional[str] = None,
    jobs: int = 1,
) -> bytes:
    """Convert a supported document source into a target document format.

    Args:
        input_path: File path, Path object, raw bytes, ByteReader, or DocumentIR.
        output_format: Target format ('docx', 'pptx', 'odt', 'odp', 'txt', 'svg',
            'html', 'md', 'epub', 'rtf', 'typst', 'latex', 'json', 'csv', 'xlsx').
        output_path: Optional file path to write output. If None, output is only returned as bytes.
        mode: Layout mode, either ConversionMode.FLOW / 'flow' or ConversionMode.CANVAS / 'canvas'.
        password: Optional password if the PDF document is encrypted.
        extract_images: When truthy or a directory path, write extracted images to disk and link
            them in Markdown, Typst, and LaTeX outputs.
        table_index: Optional 0-based index to export only a specific table.
        export_tables_only: When True, export only detected tables and fail if no tables exist.
        source_format: Optional explicit source format override (auto-detected by default).
        jobs: Number of parallel worker processes for PDFs over 20 pages (0 = auto CPU count).

    Returns:
        bytes: Converted document binary payload.

    Raises:
        UnsupportedFormatError: If the requested source or target format is not supported.
        ValueError: If mode is not 'flow' or 'canvas', or if jobs is negative.
        AnyConvertError: If parsing, layout, or serialization fails.
    """
    conv_mode = _resolve_conversion_mode(mode)
    effective_jobs = _resolve_jobs(jobs)
    img_dir, img_prefix = _resolve_image_extraction(extract_images, output_path)
    out_path = pathlib.Path(output_path) if output_path is not None else None

    options = ConversionOptions(
        mode=conv_mode,
        password=password,
        output_path=out_path,
        image_dir=img_dir,
        image_link_prefix=img_prefix,
        table_index=table_index,
        export_tables_only=export_tables_only,
        jobs=effective_jobs,
    )
    result_bytes = get_default_registry().convert(
        source=input_path,
        target_format=output_format,
        source_format=source_format,
        options=options,
    )

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(result_bytes)

    return result_bytes


def convert_bytes(
    pdf_bytes: Union[bytes, bytearray, memoryview],
    output_format: str = "docx",
    mode: Union[ConversionMode, str] = ConversionMode.FLOW,
    password: str = "",
    extract_images: Optional[Union[bool, str, pathlib.Path]] = None,
    table_index: Optional[int] = None,
    export_tables_only: bool = False,
    source_format: Optional[str] = None,
    jobs: int = 1,
) -> bytes:
    """Convert raw in-memory document bytes into target format bytes.

    Args:
        pdf_bytes: Raw bytes of the input document.
        output_format: Target format ('docx', 'pptx', 'odt', 'odp', 'txt', 'svg',
            'html', 'md', 'epub', 'rtf', 'typst', 'latex', 'json', 'csv', 'xlsx').
        mode: Layout mode ('flow' or 'canvas').
        password: Optional password if the PDF document is encrypted.
        extract_images: Optional image extraction directory path or True for default 'images/'.
        table_index: Optional 0-based index to export only a specific table.
        export_tables_only: When True, export only detected tables and fail if no tables exist.
        source_format: Optional explicit source format override (auto-detected by default).
        jobs: Number of parallel worker processes for PDFs over 20 pages (0 = auto CPU count).

    Returns:
        bytes: Converted document binary payload.
    """
    return convert(
        input_path=pdf_bytes,
        output_format=output_format,
        output_path=None,
        mode=mode,
        password=password,
        extract_images=extract_images,
        table_index=table_index,
        export_tables_only=export_tables_only,
        source_format=source_format,
        jobs=jobs,
    )


def list_converters(
    source_format: Optional[str] = None,
    target_format: Optional[str] = None,
) -> List[ConverterRoute]:
    """Return all registered (source_format, target_format) converter routes."""
    return get_default_registry().list_routes(
        source_format=source_format,
        target_format=target_format,
    )


__all__ = [
    "SUPPORTED_FORMATS",
    "PARALLEL_PAGE_THRESHOLD",
    "ConversionMode",
    "ConverterRegistry",
    "ConverterRoute",
    "get_default_registry",
    "list_converters",
    "convert",
    "convert_bytes",
    "pdf_to_document_ir",
    "docx_to_document_ir",
    "html_to_document_ir",
    "images_to_document_ir",
    "image_to_document_ir",
    "images_to_pdf",
    "markdown_to_document_ir",
]
