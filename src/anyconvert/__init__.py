"""anyconvert: Enterprise document conversion engine in pure Python.

High-performance, zero-dependency PDF document conversion to DOCX, PPTX, ODT, ODP,
TXT, SVG, HTML, Markdown, EPUB, RTF, Typst, LaTeX, JSON AST, CSV, and XLSX with
mathematical precision and dual-mode layout reconstruction.
"""

from __future__ import annotations

from anyconvert.api import (
    ConversionMode,
    ConverterRegistry,
    ConverterRoute,
    convert,
    convert_bytes,
    docx_to_document_ir,
    get_default_registry,
    html_to_document_ir,
    image_to_document_ir,
    images_to_document_ir,
    images_to_pdf,
    list_converters,
    markdown_to_document_ir,
    pdf_to_document_ir,
)
from anyconvert.exceptions import (
    AnyConvertError,
    EmitterError,
    IRBuilderError,
    IRError,
    IRValidationError,
    LayoutError,
    PackagingError,
    PDFFontError,
    PDFError,
    PDFObjectError,
    PDFPasswordRequiredError,
    PDFSecurityError,
    PDFStreamError,
    PDFSyntaxError,
    PDFUnsupportedFilterError,
    SerializationError,
    SpatialIndexError,
    TableReconstructionError,
    UnsupportedFormatError,
    XYCutError,
)
from anyconvert.ir.model import DocumentIR, DocumentPage
from anyconvert.pdf.document import PDFDocument

__version__ = "0.1.17"
__author__ = "Barın Güzeldemirci (word-sys)"
__license__ = "Apache-2.0"

__all__ = [
    "__version__",
    "__author__",
    "__license__",
    "convert",
    "convert_bytes",
    "pdf_to_document_ir",
    "docx_to_document_ir",
    "html_to_document_ir",
    "images_to_document_ir",
    "image_to_document_ir",
    "images_to_pdf",
    "markdown_to_document_ir",
    "ConverterRegistry",
    "ConverterRoute",
    "get_default_registry",
    "list_converters",
    "ConversionMode",
    "DocumentIR",
    "DocumentPage",
    "PDFDocument",
    "AnyConvertError",
    "PDFError",
    "PDFSyntaxError",
    "PDFObjectError",
    "PDFSecurityError",
    "PDFPasswordRequiredError",
    "PDFUnsupportedFilterError",
    "PDFFontError",
    "PDFStreamError",
    "LayoutError",
    "SpatialIndexError",
    "XYCutError",
    "TableReconstructionError",
    "IRError",
    "IRValidationError",
    "IRBuilderError",
    "EmitterError",
    "PackagingError",
    "SerializationError",
    "UnsupportedFormatError",
]
