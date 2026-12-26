"""Universal bidirectional converter registry and format pipelines."""

from __future__ import annotations

from anyconvert.converters.dispatcher import (
    FORMAT_ALIASES,
    ConversionOptions,
    ConverterRegistry,
    ConverterRoute,
    DirectConverter,
    SourceInput,
    SourceReader,
    TargetEmitterFactory,
    build_default_registry,
    detect_source_format,
    get_default_registry,
    normalize_format,
    reset_default_registry,
)
from anyconvert.converters.docx_to_ir import docx_to_document_ir
from anyconvert.converters.html_to_ir import html_to_document_ir
from anyconvert.converters.image_to_ir import (
    collect_image_files,
    document_ir_images_to_pdf,
    image_to_document_ir,
    images_to_document_ir,
    images_to_pdf,
)
from anyconvert.converters.md_to_ir import (
    markdown_to_document_ir,
    parse_inline_markdown,
)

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
    "markdown_to_document_ir",
    "parse_inline_markdown",
    "docx_to_document_ir",
    "html_to_document_ir",
    "collect_image_files",
    "images_to_document_ir",
    "image_to_document_ir",
    "document_ir_images_to_pdf",
    "images_to_pdf",
]
