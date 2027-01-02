"""Universal Document Intermediate Representation (DIR) object models.

Provides strictly typed, serialization-agnostic dataclasses representing document
structure, text runs, paragraphs, tables, images, shapes, headers/footers, and pages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Dict, List, Mapping, Optional, Union

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox


class Alignment(Enum):
    """Horizontal text or block alignment."""

    LEFT = auto()
    CENTER = auto()
    RIGHT = auto()
    JUSTIFIED = auto()


class HeadingLevel(Enum):
    """Standard hierarchical heading levels."""

    H1 = 1
    H2 = 2
    H3 = 3
    H4 = 4
    H5 = 5
    H6 = 6


@dataclass(slots=True)
class TextRun:
    """An inline sequence of text sharing uniform typographic and styling attributes."""

    text: str
    font_name: str
    font_size: float
    color: Color
    is_bold: bool = False
    is_italic: bool = False
    is_underline: bool = False
    is_strikethrough: bool = False
    tracking: float = 0.0
    baseline_offset: float = 0.0
    bbox: Optional[BoundingBox] = None


@dataclass(slots=True)
class Paragraph:
    """A structural block of text composed of styled inline text runs."""

    runs: List[TextRun] = field(default_factory=list)
    alignment: Alignment = Alignment.LEFT
    heading_level: Optional[HeadingLevel] = None
    line_spacing: float = 1.15
    space_before: float = 0.0
    space_after: float = 0.0
    indent_left: float = 0.0
    indent_right: float = 0.0
    indent_first_line: float = 0.0
    list_marker: Optional[str] = None
    list_level: int = 0
    bbox: Optional[BoundingBox] = None

    @property
    def text(self) -> str:
        """Aggregated plaintext of all runs."""
        return "".join(r.text for r in self.runs)


@dataclass(slots=True)
class Border:
    """Styling specification for a table or box border."""

    style: str = "solid"  # 'solid', 'dashed', 'dotted', 'none'
    width: float = 1.0
    color: Color = field(default_factory=lambda: Color(0, 0, 0))


@dataclass(slots=True)
class TableCell:
    """A single cell within a table grid, supporting nested content and spanning."""

    content: List[BlockNode] = field(default_factory=list)
    col_span: int = 1
    row_span: int = 1
    width: float = 0.0
    height: float = 0.0
    background_color: Optional[Color] = None
    borders: Dict[str, Border] = field(default_factory=dict)  # 'top', 'bottom', 'left', 'right'


@dataclass(slots=True)
class TableRow:
    """A horizontal row of cells within a table."""

    cells: List[TableCell] = field(default_factory=list)
    height: float = 0.0
    is_header: bool = False


@dataclass(slots=True)
class Table:
    """A 2D structured grid of rows, columns, and cells."""

    rows: List[TableRow] = field(default_factory=list)
    col_widths: List[float] = field(default_factory=list)
    alignment: Alignment = Alignment.CENTER
    bbox: Optional[BoundingBox] = None


def detect_image_format(data: bytes) -> str:
    """Detect image format from binary magic bytes."""
    if not data:
        return "unknown"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xFF\xD8\xFF"):
        return "jpeg"
    if data.startswith(b"\x00\x00\x00\x0cjP") or data.startswith(b"\xFF\x4F\xFF\x51"):
        return "jp2"
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith(b"II*\x00") or data.startswith(b"MM\x00*"):
        return "tiff"
    sample = data[:500].lstrip()
    if sample.startswith(b"<svg") or (sample.startswith(b"<?xml") and b"<svg" in sample):
        return "svg"
    return "unknown"


@dataclass(slots=True)
class ImageBlock:
    """Raster or vector image block."""

    image_bytes: bytes
    bbox: BoundingBox
    alt_text: str = ""
    rotation: float = 0.0
    format: str = "png"
    pixel_width: Optional[int] = None
    pixel_height: Optional[int] = None

    def __init__(
        self,
        image_bytes: bytes = b"",
        bbox: Optional[BoundingBox] = None,
        alt_text: str = "",
        rotation: float = 0.0,
        format: str = "png",
        pixel_width: Optional[int] = None,
        pixel_height: Optional[int] = None,
        png_bytes: Optional[bytes] = None,
    ) -> None:
        self.image_bytes = png_bytes if png_bytes is not None else image_bytes
        self.bbox = bbox if bbox is not None else BoundingBox(0.0, 0.0, 0.0, 0.0)
        self.alt_text = alt_text
        self.rotation = rotation
        self.format = format
        self.pixel_width = pixel_width
        self.pixel_height = pixel_height

    @property
    def png_bytes(self) -> bytes:
        return self.image_bytes

    @png_bytes.setter
    def png_bytes(self, value: bytes) -> None:
        self.image_bytes = value

    @property
    def mime_type(self) -> str:
        fmt = self.format.lower()
        if fmt == "png":
            return "image/png"
        if fmt in ("jpeg", "jpg"):
            return "image/jpeg"
        if fmt == "webp":
            return "image/webp"
        if fmt == "gif":
            return "image/gif"
        if fmt == "bmp":
            return "image/bmp"
        if fmt == "tiff":
            return "image/tiff"
        if fmt == "svg":
            return "image/svg+xml"
        if fmt in ("jp2", "jpx"):
            return "image/jp2"
        return "application/octet-stream"

    @property
    def file_extension(self) -> str:
        fmt = self.format.lower()
        if fmt in ("jpeg", "jpg"):
            return ".jpeg"
        if fmt in ("jp2", "jpx"):
            return ".jp2"
        if fmt == "svg":
            return ".svg"
        if fmt == "webp":
            return ".webp"
        if fmt == "gif":
            return ".gif"
        if fmt == "bmp":
            return ".bmp"
        if fmt == "tiff":
            return ".tiff"
        return ".png"

    def sync_format(self) -> str:
        detected = detect_image_format(self.image_bytes)
        if detected != "unknown":
            self.format = detected
        if self.format == "webp" and (self.pixel_width is None or self.pixel_height is None):
            from anyconvert.utils.webp import parse_webp_info

            info = parse_webp_info(self.image_bytes)
            if info is not None:
                self.pixel_width = info.width
                self.pixel_height = info.height
        return self.format


@dataclass(slots=True)
class VectorBlock:
    """A vector graphic shape or path in presentation layout."""

    svg_path: str
    bbox: BoundingBox
    fill_color: Optional[Color] = None
    stroke_color: Optional[Color] = None
    stroke_width: float = 1.0
    fill_rule: str = "nonzero"
    fill_alpha: float = 1.0
    stroke_alpha: float = 1.0
    line_cap: int = 0
    line_join: int = 0
    miter_limit: float = 10.0
    dash_array: List[float] = field(default_factory=list)
    dash_phase: float = 0.0


BlockNode = Union[Paragraph, Table, ImageBlock, VectorBlock]


@dataclass(slots=True)
class PageHeaderFooter:
    """A running marginal header or footer region."""

    content: List[Paragraph] = field(default_factory=list)
    is_footer: bool = False


@dataclass(slots=True)
class DocumentPage:
    """A single document page containing layout blocks and marginal headers/footers."""

    page_number: int
    width: float   # Points (1 pt = 1/72 inch)
    height: float  # Points
    margin_top: float = 72.0
    margin_bottom: float = 72.0
    margin_left: float = 72.0
    margin_right: float = 72.0
    blocks: List[BlockNode] = field(default_factory=list)
    header: Optional[PageHeaderFooter] = None
    footer: Optional[PageHeaderFooter] = None


@dataclass(slots=True)
class OutlineItem:
    """A node in a hierarchical document outline (table of contents / bookmark tree)."""

    title: str
    level: int = 1
    page_number: Optional[int] = None
    top: Optional[float] = None
    uri: Optional[str] = None
    is_open: bool = True
    children: List[OutlineItem] = field(default_factory=list)


@dataclass(slots=True)
class DocumentIR:
    """Root container representing the entire document in Intermediate Representation."""

    pages: List[DocumentPage] = field(default_factory=list)
    metadata: Dict[str, str] = field(default_factory=dict)
    outlines: List[OutlineItem] = field(default_factory=list)

    def to_dict(
        self,
        *,
        include_images: bool = True,
        validate: bool = True,
    ) -> Dict[str, Any]:
        """Serialize this DocumentIR into a schema-validated JSON AST dictionary."""
        from anyconvert.ir.serializer import document_ir_to_dict

        return document_ir_to_dict(
            self,
            include_images=include_images,
            validate=validate,
        )

    def to_json(
        self,
        *,
        indent: Optional[int] = 2,
        include_images: bool = True,
        ensure_ascii: bool = False,
        validate: bool = True,
    ) -> str:
        """Serialize this DocumentIR into a schema-validated JSON AST string."""
        from anyconvert.ir.serializer import serialize_document_ir

        return serialize_document_ir(
            self,
            indent=indent,
            include_images=include_images,
            ensure_ascii=ensure_ascii,
            validate=validate,
        )

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        validate: bool = True,
    ) -> DocumentIR:
        """Reconstruct a DocumentIR instance from a parsed JSON AST dictionary."""
        from anyconvert.ir.serializer import document_ir_from_dict

        return document_ir_from_dict(data, validate=validate)

    @classmethod
    def from_json(
        cls,
        payload: Union[str, bytes, bytearray],
        *,
        validate: bool = True,
    ) -> DocumentIR:
        """Reconstruct a DocumentIR instance from a JSON AST string or UTF-8 bytes."""
        from anyconvert.ir.serializer import deserialize_document_ir

        return deserialize_document_ir(payload, validate=validate)


__all__ = [
    "Alignment",
    "HeadingLevel",
    "TextRun",
    "Paragraph",
    "Border",
    "TableCell",
    "TableRow",
    "Table",
    "ImageBlock",
    "VectorBlock",
    "BlockNode",
    "PageHeaderFooter",
    "DocumentPage",
    "OutlineItem",
    "DocumentIR",
    "detect_image_format",
]
