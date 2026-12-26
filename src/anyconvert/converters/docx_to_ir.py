"""Pure-Python WordprocessingML (DOCX) to DocumentIR converter.

Parses ISO/IEC 29500 (ECMA-376) .docx archives into validated DocumentIR
hierarchies using only Python's standard library and internal OPC/IR utilities,
enabling DOCX conversion to HTML, Markdown, TXT, ODT, PPTX, ODP, EPUB, RTF,
Typst, LaTeX, SVG, CSV, XLSX, and JSON AST.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import pathlib
import posixpath
import re
import struct
from typing import Dict, List, Optional, Set, Tuple, Union
import xml.etree.ElementTree as ET

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.common.reader import ByteReader
from anyconvert.exceptions import PackagingError
from anyconvert.ir.model import (
    Alignment,
    BlockNode,
    Border,
    DocumentIR,
    DocumentPage,
    HeadingLevel,
    ImageBlock,
    PageHeaderFooter,
    Paragraph,
    Table,
    TableCell,
    TableRow,
    TextRun,
    detect_image_format,
)
from anyconvert.ir.validator import validate_document_ir
from anyconvert.packaging.opc import (
    OPCPackage,
    OPCPart,
    RT_CORE_PROPERTIES,
    RT_FOOTER,
    RT_HEADER,
    RT_NUMBERING,
    RT_OFFICE_DOCUMENT,
    RT_STYLES,
)
from anyconvert.utils.png import parse_png
from anyconvert.utils.webp import parse_webp_info

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_DCTERMS_NS = "http://purl.org/dc/terms/"

_DEFAULT_PAGE_WIDTH = 612.0
_DEFAULT_PAGE_HEIGHT = 792.0
_DEFAULT_MARGIN = 72.0
_DEFAULT_FONT_NAME = "Calibri"
_DEFAULT_FONT_SIZE = 11.0
_DEFAULT_COLOR = Color(0, 0, 0)
_DEFAULT_LINE_SPACING = 1.15
_LINK_COLOR = Color(5, 99, 193)

_EMU_PER_PT = 12700.0
_DXA_PER_PT = 20.0
_HALF_PT_PER_PT = 2.0
_EIGHTH_PT_PER_PT = 8.0

_ALIGN_MAP: Dict[str, Alignment] = {
    "left": Alignment.LEFT,
    "start": Alignment.LEFT,
    "center": Alignment.CENTER,
    "right": Alignment.RIGHT,
    "end": Alignment.RIGHT,
    "both": Alignment.JUSTIFIED,
    "distribute": Alignment.JUSTIFIED,
}

_OUTLINE_TO_HEADING: Dict[int, HeadingLevel] = {
    0: HeadingLevel.H1,
    1: HeadingLevel.H2,
    2: HeadingLevel.H3,
    3: HeadingLevel.H4,
    4: HeadingLevel.H5,
    5: HeadingLevel.H6,
}

_BORDER_STYLE_MAP: Dict[str, str] = {
    "none": "none",
    "nil": "none",
    "dotted": "dotted",
    "dashed": "dashed",
    "dashsmallgap": "dashed",
    "dotdash": "dashed",
    "dotdotdash": "dashed",
    "dashdotstroked": "dashed",
    "double": "solid",
    "single": "solid",
    "thick": "solid",
    "hairline": "solid",
    "wave": "solid",
    "doublewave": "solid",
    "triple": "solid",
    "thin": "solid",
    "inset": "solid",
    "outset": "solid",
}

_HEX_COLOR_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
_HEADING_NAME_RE = re.compile(r"^heading\s*([1-6])$")
_PLACEHOLDER_RE = re.compile(r"%([1-9])")

_CORE_META_MAP: Dict[str, str] = {
    "title": "Title",
    "creator": "Author",
    "subject": "Subject",
    "keywords": "Keywords",
    "created": "CreationDate",
    "modified": "ModDate",
}

DocxSource = Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader, DocumentIR]


# ==============================================================================
# XML & Unit Helpers
# ==============================================================================


def _local_name(tag: str) -> str:
    """Return the local XML element name stripped of any Clark-notation namespace."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _w_attr(elem: ET.Element, name: str) -> Optional[str]:
    """Retrieve a WordprocessingML attribute value (namespaced or unqualified)."""
    val = elem.get(f"{{{_W_NS}}}{name}")
    if val is not None:
        return val
    return elem.get(name)


def _r_attr(elem: ET.Element, name: str) -> Optional[str]:
    """Retrieve an Office Document Relationships attribute value."""
    val = elem.get(f"{{{_R_NS}}}{name}")
    if val is not None:
        return val
    return elem.get(name)


def _find_child(elem: ET.Element, local: str) -> Optional[ET.Element]:
    """Return the first direct child matching local name."""
    for child in elem:
        if _local_name(child.tag) == local:
            return child
    return None


def _find_children(elem: ET.Element, local: str) -> List[ET.Element]:
    """Return all direct children matching local name."""
    return [child for child in elem if _local_name(child.tag) == local]


def _find_descendant(elem: ET.Element, local: str) -> Optional[ET.Element]:
    """Return the first descendant (excluding self) matching local name."""
    for node in elem.iter():
        if node is not elem and _local_name(node.tag) == local:
            return node
    return None


def _find_descendants(elem: ET.Element, local: str) -> List[ET.Element]:
    """Return all descendants (excluding self) matching local name."""
    return [node for node in elem.iter() if node is not elem and _local_name(node.tag) == local]


def _parse_int(val: Optional[str]) -> Optional[int]:
    if val is None:
        return None
    stripped = val.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError:
        try:
            return int(round(float(stripped)))
        except ValueError:
            return None


def _dxa_to_pt(val: Optional[str]) -> Optional[float]:
    parsed = _parse_int(val)
    if parsed is None:
        return None
    return parsed / _DXA_PER_PT


def _half_pt_to_pt(val: Optional[str]) -> Optional[float]:
    parsed = _parse_int(val)
    if parsed is None:
        return None
    return parsed / _HALF_PT_PER_PT


def _emu_to_pt(val: Optional[str]) -> Optional[float]:
    parsed = _parse_int(val)
    if parsed is None:
        return None
    return parsed / _EMU_PER_PT


def _bool_prop(elem: Optional[ET.Element]) -> Optional[bool]:
    """Parse an OOXML toggle property such as <w:b/> or <w:b w:val='0'/>."""
    if elem is None:
        return None
    raw = _w_attr(elem, "val")
    if raw is None:
        return True
    norm = raw.strip().lower()
    if norm in ("0", "false", "off", "none"):
        return False
    return True


def _parse_hex_color(val: Optional[str]) -> Optional[Color]:
    """Parse a 6-digit RGB hex color string, ignoring 'auto' and 'clear'."""
    if not val:
        return None
    cleaned = val.strip().lstrip("#")
    if cleaned.lower() in ("auto", "clear", ""):
        return None
    if not _HEX_COLOR_RE.match(cleaned):
        return None
    r = int(cleaned[0:2], 16)
    g = int(cleaned[2:4], 16)
    b = int(cleaned[4:6], 16)
    return Color(r, g, b)


def _resolve_rel_part_name(base_part_name: str, target: str) -> Optional[str]:
    """Resolve a relative or rooted OPC relationship target against base_part_name."""
    clean = target.split("#", 1)[0].replace("\\", "/").strip()
    if not clean:
        return None
    if clean.startswith("/"):
        joined = clean.lstrip("/")
    else:
        base_dir = posixpath.dirname(base_part_name)
        joined = posixpath.join(base_dir, clean) if base_dir else clean
    norm = posixpath.normpath(joined).lstrip("/")
    if not norm or norm == "." or norm.startswith(".."):
        return None
    return norm


def _parse_xml_bytes(data: bytes, part_name: str) -> ET.Element:
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise PackagingError(f"Malformed XML in {part_name}: {exc}") from exc


def _parse_jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    """Extract (width, height) from JPEG SOF marker using only stdlib."""
    if not data.startswith(b"\xFF\xD8"):
        return None
    pos = 2
    n = len(data)
    while pos < n - 1:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3) and seg_len >= 7:
            height, width = struct.unpack_from(">HH", data, pos + 3)
            if width > 0 and height > 0:
                return int(width), int(height)
            return None
        pos += seg_len
    return None


def _image_pixel_size(data: bytes, fmt: str) -> Optional[Tuple[int, int]]:
    """Extract (pixel_width, pixel_height) for PNG, WebP, or JPEG payloads."""
    try:
        if fmt == "png":
            pw, ph, _, _, _ = parse_png(data)
            return pw, ph
        if fmt == "webp":
            w_info = parse_webp_info(data)
            if w_info is not None:
                return w_info.width, w_info.height
        if fmt in ("jpeg", "jpg"):
            return _parse_jpeg_size(data)
    except Exception:
        return None
    return None


def _to_roman(value: int, *, upper: bool = False) -> str:
    if value <= 0:
        return str(value)
    pairs = (
        (1000, "m"),
        (900, "cm"),
        (500, "d"),
        (400, "cd"),
        (100, "c"),
        (90, "xc"),
        (50, "l"),
        (40, "xl"),
        (10, "x"),
        (9, "ix"),
        (5, "v"),
        (4, "iv"),
        (1, "i"),
    )
    out: List[str] = []
    rem = value
    for num, sym in pairs:
        count, rem = divmod(rem, num)
        if count:
            out.append(sym * count)
    result = "".join(out)
    return result.upper() if upper else result


def _to_alpha(value: int, *, upper: bool = False) -> str:
    if value <= 0:
        return str(value)
    out: List[str] = []
    rem = value
    while rem > 0:
        rem -= 1
        out.append(chr(ord("a") + (rem % 26)))
        rem //= 26
    result = "".join(reversed(out))
    return result.upper() if upper else result


def _format_num_value(value: int, num_fmt: str) -> str:
    fmt = num_fmt.lower()
    if fmt == "lowerletter":
        return _to_alpha(value, upper=False)
    if fmt == "upperletter":
        return _to_alpha(value, upper=True)
    if fmt == "lowerroman":
        return _to_roman(value, upper=False)
    if fmt == "upperroman":
        return _to_roman(value, upper=True)
    if fmt == "decimalzero":
        return f"{value:02d}"
    return str(value)


def _detect_heading_from_name(text: str) -> Optional[HeadingLevel]:
    norm = " ".join(text.strip().lower().split())
    if not norm:
        return None
    if norm == "title":
        return HeadingLevel.H1
    if norm == "subtitle":
        return HeadingLevel.H2
    match = _HEADING_NAME_RE.match(norm)
    if match:
        return _OUTLINE_TO_HEADING.get(int(match.group(1)) - 1)
    return None


# ==============================================================================
# Style Model & Parser (word/styles.xml)
# ==============================================================================


@dataclass(slots=True)
class _RunStyleProps:
    font_name: Optional[str] = None
    font_size: Optional[float] = None
    color: Optional[Color] = None
    is_bold: Optional[bool] = None
    is_italic: Optional[bool] = None
    is_underline: Optional[bool] = None
    is_strikethrough: Optional[bool] = None
    tracking: Optional[float] = None
    baseline_offset: Optional[float] = None
    r_style: Optional[str] = None

    def overlay(self, other: _RunStyleProps) -> _RunStyleProps:
        return _RunStyleProps(
            font_name=other.font_name if other.font_name is not None else self.font_name,
            font_size=other.font_size if other.font_size is not None else self.font_size,
            color=other.color if other.color is not None else self.color,
            is_bold=other.is_bold if other.is_bold is not None else self.is_bold,
            is_italic=other.is_italic if other.is_italic is not None else self.is_italic,
            is_underline=other.is_underline if other.is_underline is not None else self.is_underline,
            is_strikethrough=(
                other.is_strikethrough
                if other.is_strikethrough is not None
                else self.is_strikethrough
            ),
            tracking=other.tracking if other.tracking is not None else self.tracking,
            baseline_offset=(
                other.baseline_offset
                if other.baseline_offset is not None
                else self.baseline_offset
            ),
            r_style=other.r_style if other.r_style is not None else self.r_style,
        )


@dataclass(slots=True)
class _ParaStyleProps:
    alignment: Optional[Alignment] = None
    heading_level: Optional[HeadingLevel] = None
    line_spacing: Optional[float] = None
    space_before: Optional[float] = None
    space_after: Optional[float] = None
    indent_left: Optional[float] = None
    indent_right: Optional[float] = None
    indent_first_line: Optional[float] = None
    num_id: Optional[int] = None
    ilvl: Optional[int] = None
    page_break_before: Optional[bool] = None
    frame_bbox: Optional[BoundingBox] = None
    p_style: Optional[str] = None
    sect_pr: Optional[ET.Element] = None
    run_props: _RunStyleProps = field(default_factory=_RunStyleProps)

    def overlay(self, other: _ParaStyleProps) -> _ParaStyleProps:
        return _ParaStyleProps(
            alignment=other.alignment if other.alignment is not None else self.alignment,
            heading_level=(
                other.heading_level if other.heading_level is not None else self.heading_level
            ),
            line_spacing=(
                other.line_spacing if other.line_spacing is not None else self.line_spacing
            ),
            space_before=(
                other.space_before if other.space_before is not None else self.space_before
            ),
            space_after=other.space_after if other.space_after is not None else self.space_after,
            indent_left=other.indent_left if other.indent_left is not None else self.indent_left,
            indent_right=(
                other.indent_right if other.indent_right is not None else self.indent_right
            ),
            indent_first_line=(
                other.indent_first_line
                if other.indent_first_line is not None
                else self.indent_first_line
            ),
            num_id=other.num_id if other.num_id is not None else self.num_id,
            ilvl=other.ilvl if other.ilvl is not None else self.ilvl,
            page_break_before=(
                other.page_break_before
                if other.page_break_before is not None
                else self.page_break_before
            ),
            frame_bbox=other.frame_bbox if other.frame_bbox is not None else self.frame_bbox,
            p_style=other.p_style if other.p_style is not None else self.p_style,
            sect_pr=other.sect_pr if other.sect_pr is not None else self.sect_pr,
            run_props=self.run_props.overlay(other.run_props),
        )


@dataclass(slots=True)
class _StyleDef:
    style_id: str
    style_type: str
    name: str
    based_on: Optional[str]
    is_default: bool
    p_props: _ParaStyleProps
    r_props: _RunStyleProps


def _parse_rpr(elem: Optional[ET.Element]) -> _RunStyleProps:
    props = _RunStyleProps()
    if elem is None:
        return props

    r_style_el = _find_child(elem, "rStyle")
    if r_style_el is not None:
        props.r_style = _w_attr(r_style_el, "val")

    r_fonts_el = _find_child(elem, "rFonts")
    if r_fonts_el is not None:
        for attr in ("ascii", "hAnsi", "cs", "eastAsia"):
            val = _w_attr(r_fonts_el, attr)
            if val and val.strip():
                props.font_name = val.strip()
                break

    b_el = _find_child(elem, "b")
    b_val = _bool_prop(b_el)
    if b_val is not None:
        props.is_bold = b_val

    i_el = _find_child(elem, "i")
    i_val = _bool_prop(i_el)
    if i_val is not None:
        props.is_italic = i_val

    u_el = _find_child(elem, "u")
    u_val = _bool_prop(u_el)
    if u_val is not None:
        props.is_underline = u_val

    strike_el = _find_child(elem, "strike")
    if strike_el is None:
        strike_el = _find_child(elem, "dstrike")
    s_val = _bool_prop(strike_el)
    if s_val is not None:
        props.is_strikethrough = s_val

    sz_el = _find_child(elem, "sz")
    if sz_el is None:
        sz_el = _find_child(elem, "szCs")
    if sz_el is not None:
        sz_pt = _half_pt_to_pt(_w_attr(sz_el, "val"))
        if sz_pt is not None and sz_pt > 0.0:
            props.font_size = max(1.0, sz_pt)

    color_el = _find_child(elem, "color")
    if color_el is not None:
        parsed_c = _parse_hex_color(_w_attr(color_el, "val"))
        if parsed_c is not None:
            props.color = parsed_c

    spacing_el = _find_child(elem, "spacing")
    if spacing_el is not None:
        tr_pt = _dxa_to_pt(_w_attr(spacing_el, "val"))
        if tr_pt is not None:
            props.tracking = tr_pt

    vert_el = _find_child(elem, "vertAlign")
    if vert_el is not None:
        v_val = (_w_attr(vert_el, "val") or "").strip().lower()
        ref_size = props.font_size if props.font_size is not None else _DEFAULT_FONT_SIZE
        if v_val == "superscript":
            props.baseline_offset = ref_size * 0.35
        elif v_val == "subscript":
            props.baseline_offset = -ref_size * 0.25
        elif v_val == "baseline":
            props.baseline_offset = 0.0
    else:
        pos_el = _find_child(elem, "position")
        if pos_el is not None:
            pos_pt = _half_pt_to_pt(_w_attr(pos_el, "val"))
            if pos_pt is not None:
                props.baseline_offset = pos_pt

    return props


def _parse_ppr(elem: Optional[ET.Element], *, ref_font_size: float = _DEFAULT_FONT_SIZE) -> _ParaStyleProps:
    props = _ParaStyleProps()
    if elem is None:
        return props

    p_style_el = _find_child(elem, "pStyle")
    if p_style_el is not None:
        props.p_style = _w_attr(p_style_el, "val")

    outline_el = _find_child(elem, "outlineLvl")
    if outline_el is not None:
        lvl = _parse_int(_w_attr(outline_el, "val"))
        if lvl is not None and lvl in _OUTLINE_TO_HEADING:
            props.heading_level = _OUTLINE_TO_HEADING[lvl]

    jc_el = _find_child(elem, "jc")
    if jc_el is not None:
        jc_val = (_w_attr(jc_el, "val") or "").strip().lower()
        if jc_val in _ALIGN_MAP:
            props.alignment = _ALIGN_MAP[jc_val]

    sp_el = _find_child(elem, "spacing")
    if sp_el is not None:
        before_pt = _dxa_to_pt(_w_attr(sp_el, "before"))
        if before_pt is not None and before_pt >= 0.0:
            props.space_before = before_pt
        after_pt = _dxa_to_pt(_w_attr(sp_el, "after"))
        if after_pt is not None and after_pt >= 0.0:
            props.space_after = after_pt
        line_raw = _parse_int(_w_attr(sp_el, "line"))
        if line_raw is not None and line_raw > 0:
            line_rule = (_w_attr(sp_el, "lineRule") or "auto").strip().lower()
            if line_rule == "auto":
                props.line_spacing = max(0.5, line_raw / 240.0)
            else:
                line_pt = line_raw / _DXA_PER_PT
                props.line_spacing = max(0.5, line_pt / max(1.0, ref_font_size))

    ind_el = _find_child(elem, "ind")
    if ind_el is not None:
        left_pt = _dxa_to_pt(_w_attr(ind_el, "left"))
        if left_pt is None:
            left_pt = _dxa_to_pt(_w_attr(ind_el, "start"))
        if left_pt is not None:
            props.indent_left = max(0.0, left_pt)

        right_pt = _dxa_to_pt(_w_attr(ind_el, "right"))
        if right_pt is None:
            right_pt = _dxa_to_pt(_w_attr(ind_el, "end"))
        if right_pt is not None:
            props.indent_right = max(0.0, right_pt)

        first_pt = _dxa_to_pt(_w_attr(ind_el, "firstLine"))
        hanging_pt = _dxa_to_pt(_w_attr(ind_el, "hanging"))
        if first_pt is not None:
            props.indent_first_line = first_pt
        elif hanging_pt is not None:
            props.indent_first_line = -hanging_pt

    num_pr_el = _find_child(elem, "numPr")
    if num_pr_el is not None:
        num_id_el = _find_child(num_pr_el, "numId")
        ilvl_el = _find_child(num_pr_el, "ilvl")
        nid = _parse_int(_w_attr(num_id_el, "val")) if num_id_el is not None else None
        ilvl = _parse_int(_w_attr(ilvl_el, "val")) if ilvl_el is not None else None
        if nid is not None:
            props.num_id = nid
        if ilvl is not None:
            props.ilvl = max(0, ilvl)

    pb_el = _find_child(elem, "pageBreakBefore")
    pb_val = _bool_prop(pb_el)
    if pb_val is not None:
        props.page_break_before = pb_val

    frame_el = _find_child(elem, "framePr")
    if frame_el is not None:
        fx = _dxa_to_pt(_w_attr(frame_el, "x"))
        fy = _dxa_to_pt(_w_attr(frame_el, "y"))
        fw = _dxa_to_pt(_w_attr(frame_el, "w"))
        fh = _dxa_to_pt(_w_attr(frame_el, "h"))
        if fx is not None and fy is not None and fw is not None and fh is not None:
            if fw > 0.0 and fh > 0.0:
                props.frame_bbox = BoundingBox(fx, fy, fx + fw, fy + fh)

    sect_el = _find_child(elem, "sectPr")
    if sect_el is not None:
        props.sect_pr = sect_el

    rpr_el = _find_child(elem, "rPr")
    if rpr_el is not None:
        props.run_props = _parse_rpr(rpr_el)

    return props


class _StyleCatalog:
    """Cycle-safe WordprocessingML style inheritance resolver."""

    def __init__(self) -> None:
        self.doc_default_r: _RunStyleProps = _RunStyleProps()
        self.doc_default_p: _ParaStyleProps = _ParaStyleProps()
        self.styles: Dict[str, _StyleDef] = {}
        self.default_para_style_id: Optional[str] = None
        self._resolved_p_cache: Dict[str, _ParaStyleProps] = {}
        self._resolved_r_cache: Dict[str, _RunStyleProps] = {}

    @classmethod
    def from_xml(cls, xml_bytes: bytes, part_name: str) -> _StyleCatalog:
        catalog = cls()
        root = _parse_xml_bytes(xml_bytes, part_name)

        doc_defaults = _find_child(root, "docDefaults")
        if doc_defaults is not None:
            rpr_def = _find_child(doc_defaults, "rPrDefault")
            if rpr_def is not None:
                catalog.doc_default_r = _parse_rpr(_find_child(rpr_def, "rPr"))
            ppr_def = _find_child(doc_defaults, "pPrDefault")
            if ppr_def is not None:
                ref_sz = (
                    catalog.doc_default_r.font_size
                    if catalog.doc_default_r.font_size is not None
                    else _DEFAULT_FONT_SIZE
                )
                catalog.doc_default_p = _parse_ppr(_find_child(ppr_def, "pPr"), ref_font_size=ref_sz)

        for st_el in _find_children(root, "style"):
            style_id = _w_attr(st_el, "styleId")
            if not style_id:
                continue
            style_type = (_w_attr(st_el, "type") or "paragraph").strip().lower()
            is_def_raw = (_w_attr(st_el, "default") or "").strip().lower()
            is_default = is_def_raw in ("1", "true", "on")

            name_el = _find_child(st_el, "name")
            name = _w_attr(name_el, "val") or "" if name_el is not None else ""

            based_el = _find_child(st_el, "basedOn")
            based_on = _w_attr(based_el, "val") if based_el is not None else None

            r_props = _parse_rpr(_find_child(st_el, "rPr"))
            ref_sz = r_props.font_size or catalog.doc_default_r.font_size or _DEFAULT_FONT_SIZE
            p_props = _parse_ppr(_find_child(st_el, "pPr"), ref_font_size=ref_sz)

            if p_props.heading_level is None and style_type == "paragraph":
                p_props.heading_level = _detect_heading_from_name(style_id) or _detect_heading_from_name(name)

            catalog.styles[style_id] = _StyleDef(
                style_id=style_id,
                style_type=style_type,
                name=name,
                based_on=based_on,
                is_default=is_default,
                p_props=p_props,
                r_props=r_props,
            )
            if style_type == "paragraph" and is_default:
                catalog.default_para_style_id = style_id

        if catalog.default_para_style_id is None and "Normal" in catalog.styles:
            catalog.default_para_style_id = "Normal"

        return catalog

    def resolve_paragraph_style(
        self,
        style_id: Optional[str],
        _visiting: Optional[Set[str]] = None,
    ) -> _ParaStyleProps:
        eff_id = style_id if style_id is not None else self.default_para_style_id
        base = replace(self.doc_default_p, run_props=replace(self.doc_default_r))
        if eff_id is None or eff_id not in self.styles:
            if eff_id is not None:
                heading = _detect_heading_from_name(eff_id)
                if heading is not None:
                    base.heading_level = heading
            return base

        if eff_id in self._resolved_p_cache:
            return self._resolved_p_cache[eff_id]

        visiting = _visiting if _visiting is not None else set()
        if eff_id in visiting:
            return base
        visiting.add(eff_id)

        st = self.styles[eff_id]
        if st.based_on and st.based_on in self.styles:
            parent_p = self.resolve_paragraph_style(st.based_on, visiting)
        elif self.default_para_style_id and eff_id != self.default_para_style_id:
            parent_p = self.resolve_paragraph_style(self.default_para_style_id, visiting)
        else:
            parent_p = base

        merged = parent_p.overlay(st.p_props)
        merged.run_props = merged.run_props.overlay(st.r_props)
        if merged.heading_level is None:
            merged.heading_level = _detect_heading_from_name(st.style_id) or _detect_heading_from_name(st.name)

        visiting.discard(eff_id)
        self._resolved_p_cache[eff_id] = merged
        return merged

    def resolve_run_style(
        self,
        style_id: Optional[str],
        _visiting: Optional[Set[str]] = None,
    ) -> _RunStyleProps:
        if not style_id or style_id not in self.styles:
            return _RunStyleProps()
        if style_id in self._resolved_r_cache:
            return self._resolved_r_cache[style_id]

        visiting = _visiting if _visiting is not None else set()
        if style_id in visiting:
            return _RunStyleProps()
        visiting.add(style_id)

        st = self.styles[style_id]
        base = self.resolve_run_style(st.based_on, visiting) if st.based_on else _RunStyleProps()
        merged = base.overlay(st.r_props)

        visiting.discard(style_id)
        self._resolved_r_cache[style_id] = merged
        return merged


# ==============================================================================
# Numbering Model & State (word/numbering.xml)
# ==============================================================================


@dataclass(slots=True)
class _LevelDef:
    num_fmt: str = "decimal"
    lvl_text: str = "%1."
    start: int = 1
    indent_left_pt: Optional[float] = None


@dataclass(slots=True)
class _NumDef:
    abstract_id: int
    start_overrides: Dict[int, int] = field(default_factory=dict)


class _ListNumberingState:
    """Tracks WordprocessingML abstract/concrete list definitions and running counters."""

    def __init__(self) -> None:
        self._abstract_nums: Dict[int, Dict[int, _LevelDef]] = {}
        self._nums: Dict[int, _NumDef] = {}
        self._counters: Dict[Tuple[int, int], int] = {}

    @classmethod
    def from_xml(cls, xml_bytes: bytes, part_name: str) -> _ListNumberingState:
        state = cls()
        root = _parse_xml_bytes(xml_bytes, part_name)

        for abs_el in _find_children(root, "abstractNum"):
            abs_id = _parse_int(_w_attr(abs_el, "abstractNumId"))
            if abs_id is None:
                continue
            levels: Dict[int, _LevelDef] = {}
            for lvl_el in _find_children(abs_el, "lvl"):
                ilvl = _parse_int(_w_attr(lvl_el, "ilvl"))
                if ilvl is None:
                    continue
                fmt_el = _find_child(lvl_el, "numFmt")
                txt_el = _find_child(lvl_el, "lvlText")
                start_el = _find_child(lvl_el, "start")
                ppr_el = _find_child(lvl_el, "pPr")
                ind_el = _find_child(ppr_el, "ind") if ppr_el is not None else None
                ind_left = _dxa_to_pt(_w_attr(ind_el, "left")) if ind_el is not None else None
                levels[ilvl] = _LevelDef(
                    num_fmt=(_w_attr(fmt_el, "val") or "decimal").strip() if fmt_el is not None else "decimal",
                    lvl_text=(_w_attr(txt_el, "val") or "%1.") if txt_el is not None else "%1.",
                    start=max(0, _parse_int(_w_attr(start_el, "val")) or 1) if start_el is not None else 1,
                    indent_left_pt=ind_left,
                )
            state._abstract_nums[abs_id] = levels

        for num_el in _find_children(root, "num"):
            num_id = _parse_int(_w_attr(num_el, "numId"))
            abs_ref_el = _find_child(num_el, "abstractNumId")
            abs_id = _parse_int(_w_attr(abs_ref_el, "val")) if abs_ref_el is not None else None
            if num_id is None or abs_id is None:
                continue
            overrides: Dict[int, int] = {}
            for ov_el in _find_children(num_el, "lvlOverride"):
                ilvl = _parse_int(_w_attr(ov_el, "ilvl"))
                so_el = _find_child(ov_el, "startOverride")
                so_val = _parse_int(_w_attr(so_el, "val")) if so_el is not None else None
                if ilvl is not None and so_val is not None:
                    overrides[ilvl] = so_val
            state._nums[num_id] = _NumDef(abstract_id=abs_id, start_overrides=overrides)

        return state

    @staticmethod
    def _normalize_bullet(lvl_text: str, ilvl: int) -> str:
        cleaned = lvl_text.strip()
        if cleaned and not any(0xF000 <= ord(ch) <= 0xF8FF for ch in cleaned):
            return cleaned
        if ilvl == 0:
            return "\u2022"
        if ilvl == 1:
            return "o"
        return "\u25aa"

    def next_marker(self, num_id: int, ilvl: int) -> Tuple[Optional[str], Optional[float]]:
        """Compute the display marker and optional default indent for (num_id, ilvl)."""
        if num_id <= 0:
            return None, None

        level_def: Optional[_LevelDef] = None
        start_override: Optional[int] = None
        num_def = self._nums.get(num_id)
        if num_def is not None:
            start_override = num_def.start_overrides.get(ilvl)
            abs_levels = self._abstract_nums.get(num_def.abstract_id)
            if abs_levels:
                level_def = abs_levels.get(ilvl)

        if level_def is None:
            if num_id == 1:
                return self._normalize_bullet("", ilvl), None
            fmt = "decimal"
            lvl_text = f"%{ilvl + 1}."
            start_val = 1
            indent_left = None
        else:
            fmt = level_def.num_fmt
            lvl_text = level_def.lvl_text
            start_val = start_override if start_override is not None else level_def.start
            indent_left = level_def.indent_left_pt

        if fmt.lower() == "none":
            return None, indent_left
        if fmt.lower() == "bullet":
            return self._normalize_bullet(lvl_text, ilvl), indent_left

        # Ordered list: increment counter for (num_id, ilvl) and reset deeper levels
        key = (num_id, ilvl)
        if key not in self._counters:
            current = start_val
        else:
            current = self._counters[key] + 1
        self._counters[key] = current

        deeper = [k for k in self._counters if k[0] == num_id and k[1] > ilvl]
        for dk in deeper:
            del self._counters[dk]

        def _replace_placeholder(match: re.Match[str]) -> str:
            ref_level = int(match.group(1)) - 1
            if ref_level == ilvl:
                return _format_num_value(current, fmt)
            ref_val = self._counters.get((num_id, ref_level), 1)
            ref_fmt = fmt
            if num_def is not None:
                abs_levels_inner = self._abstract_nums.get(num_def.abstract_id)
                if abs_levels_inner and ref_level in abs_levels_inner:
                    ref_fmt = abs_levels_inner[ref_level].num_fmt
            return _format_num_value(ref_val, ref_fmt)

        if _PLACEHOLDER_RE.search(lvl_text):
            return _PLACEHOLDER_RE.sub(_replace_placeholder, lvl_text), indent_left
        return f"{_format_num_value(current, fmt)}.", indent_left


# ==============================================================================
# Spatial Layout & Pagination Helper
# ==============================================================================


@dataclass(slots=True)
class _SectionConfig:
    width: float = _DEFAULT_PAGE_WIDTH
    height: float = _DEFAULT_PAGE_HEIGHT
    margin_top: float = _DEFAULT_MARGIN
    margin_bottom: float = _DEFAULT_MARGIN
    margin_left: float = _DEFAULT_MARGIN
    margin_right: float = _DEFAULT_MARGIN
    header: Optional[PageHeaderFooter] = None
    footer: Optional[PageHeaderFooter] = None

    def normalized(self) -> _SectionConfig:
        w = max(72.0, self.width)
        h = max(72.0, self.height)
        ml = max(0.0, self.margin_left)
        mr = max(0.0, self.margin_right)
        mt = max(0.0, self.margin_top)
        mb = max(0.0, self.margin_bottom)
        if ml + mr >= w:
            scale = (w * 0.4) / (ml + mr)
            ml *= scale
            mr *= scale
        if mt + mb >= h:
            scale = (h * 0.4) / (mt + mb)
            mt *= scale
            mb *= scale
        return _SectionConfig(
            width=w,
            height=h,
            margin_top=mt,
            margin_bottom=mb,
            margin_left=ml,
            margin_right=mr,
            header=self.header,
            footer=self.footer,
        )


def _estimate_paragraph_height(para: Paragraph, content_width: float) -> float:
    text = para.text
    max_size = max((r.font_size for r in para.runs), default=_DEFAULT_FONT_SIZE)
    line_h = max_size * max(1.0, para.line_spacing)
    if not text:
        return max(line_h, _DEFAULT_FONT_SIZE)
    avail_w = max(36.0, content_width - para.indent_left - para.indent_right)
    avg_char_w = max(2.5, max_size * 0.5)
    chars_per_line = max(1, int(avail_w / avg_char_w))
    total_lines = 0
    for seg in text.split("\n"):
        total_lines += max(1, (len(seg) + chars_per_line - 1) // chars_per_line)
    return max(line_h, total_lines * line_h)


def _estimate_table_height(table: Table, content_width: float) -> float:
    total = 0.0
    n_cols = max(1, len(table.col_widths))
    avg_col_w = max(36.0, content_width / n_cols)
    for row in table.rows:
        row_h = max(0.0, row.height)
        for cell in row.cells:
            cell_w = cell.width if cell.width > 0.0 else avg_col_w * max(1, cell.col_span)
            cell_h = 8.0
            for blk in cell.content:
                if isinstance(blk, Paragraph):
                    cell_h += _estimate_paragraph_height(blk, max(24.0, cell_w - 8.0))
                elif isinstance(blk, Table):
                    cell_h += _estimate_table_height(blk, max(24.0, cell_w - 8.0))
                elif isinstance(blk, ImageBlock):
                    cell_h += max(12.0, blk.bbox.height)
            row_h = max(row_h, cell_h)
        total += max(18.0, row_h)
    return max(20.0, total)


class _PageCursor:
    """Maintains paginated DocumentPage list and assigns top-down BoundingBoxes."""

    def __init__(self, section: _SectionConfig) -> None:
        self.section = section.normalized()
        self.pages: List[DocumentPage] = []
        self.cursor_y: float = self.section.margin_top
        self.new_page()

    @property
    def current_page(self) -> DocumentPage:
        return self.pages[-1]

    @property
    def content_width(self) -> float:
        return max(36.0, self.section.width - self.section.margin_left - self.section.margin_right)

    @property
    def max_y(self) -> float:
        return self.section.height - self.section.margin_bottom

    def apply_section(self, section: _SectionConfig) -> None:
        self.section = section.normalized()
        page = self.current_page
        page.width = self.section.width
        page.height = self.section.height
        page.margin_top = self.section.margin_top
        page.margin_bottom = self.section.margin_bottom
        page.margin_left = self.section.margin_left
        page.margin_right = self.section.margin_right
        page.header = self.section.header
        page.footer = self.section.footer

    def new_page(self) -> DocumentPage:
        page = DocumentPage(
            page_number=len(self.pages) + 1,
            width=self.section.width,
            height=self.section.height,
            margin_top=self.section.margin_top,
            margin_bottom=self.section.margin_bottom,
            margin_left=self.section.margin_left,
            margin_right=self.section.margin_right,
            header=self.section.header,
            footer=self.section.footer,
        )
        self.pages.append(page)
        self.cursor_y = self.section.margin_top
        return page

    def add_block(
        self,
        block: BlockNode,
        est_height: float,
        *,
        space_before: float = 0.0,
        gap_after: float = 4.0,
        explicit_bbox: Optional[BoundingBox] = None,
    ) -> None:
        eff_h = max(1.0, est_height)
        if explicit_bbox is not None:
            x0 = explicit_bbox.x0
            y0 = explicit_bbox.y0
            x1 = max(x0 + 1.0, explicit_bbox.x1)
            y1 = max(y0 + 1.0, explicit_bbox.y1)
            block.bbox = BoundingBox(x0, y0, x1, y1)
            self.current_page.blocks.append(block)
            return

        if (
            self.current_page.blocks
            and self.cursor_y + space_before + eff_h > self.max_y
        ):
            self.new_page()

        if self.current_page.blocks:
            self.cursor_y += max(0.0, space_before)

        x0 = self.section.margin_left
        x1 = max(x0 + 1.0, self.section.width - self.section.margin_right)
        y0 = self.cursor_y
        y1 = y0 + eff_h

        if isinstance(block, ImageBlock):
            img_w = max(1.0, min(self.content_width, block.bbox.width if block.bbox.width > 0.0 else self.content_width))
            block.bbox = BoundingBox(x0, y0, x0 + img_w, y0 + eff_h)
        else:
            block.bbox = BoundingBox(x0, y0, x1, y1)

        self.current_page.blocks.append(block)
        self.cursor_y = y1 + max(0.0, gap_after)


# ==============================================================================
# Core DOCX Parser
# ==============================================================================


def _append_run(runs: List[TextRun], new_run: TextRun) -> None:
    if not new_run.text:
        return
    if runs:
        prev = runs[-1]
        if (
            prev.font_name == new_run.font_name
            and abs(prev.font_size - new_run.font_size) < 1e-6
            and prev.color == new_run.color
            and prev.is_bold == new_run.is_bold
            and prev.is_italic == new_run.is_italic
            and prev.is_underline == new_run.is_underline
            and prev.is_strikethrough == new_run.is_strikethrough
            and abs(prev.tracking - new_run.tracking) < 1e-6
            and abs(prev.baseline_offset - new_run.baseline_offset) < 1e-6
        ):
            prev.text += new_run.text
            return
    runs.append(new_run)


class _DocxParser:
    def __init__(self, pkg: OPCPackage, doc_part: OPCPart) -> None:
        self.pkg = pkg
        self.doc_part = doc_part
        self.styles = self._load_styles()
        self.numbering = self._load_numbering()
        self.metadata = self._load_metadata()

    def _find_related_part(self, base_part: OPCPart, rel_type: str, fallback: str) -> Optional[OPCPart]:
        rels = base_part.find_relationships_by_type(rel_type)
        if not rels:
            suffix = rel_type.rsplit("/", 1)[-1]
            rels = [
                r
                for r in base_part.relationships.values()
                if r.target_mode == "Internal" and r.rel_type.endswith(f"/{suffix}")
            ]
        for rel in rels:
            if rel.target_mode != "Internal":
                continue
            resolved = _resolve_rel_part_name(base_part.part_name, rel.target)
            if resolved and resolved in self.pkg.parts:
                return self.pkg.parts[resolved]
        return self.pkg.parts.get(fallback)

    def _load_styles(self) -> _StyleCatalog:
        part = self._find_related_part(self.doc_part, RT_STYLES, "word/styles.xml")
        if part is None:
            return _StyleCatalog()
        return _StyleCatalog.from_xml(part.content, part.part_name)

    def _load_numbering(self) -> _ListNumberingState:
        part = self._find_related_part(self.doc_part, RT_NUMBERING, "word/numbering.xml")
        if part is None:
            return _ListNumberingState()
        return _ListNumberingState.from_xml(part.content, part.part_name)

    def _load_metadata(self) -> Dict[str, str]:
        core_part: Optional[OPCPart] = None
        for rel in self.pkg.package_relationships.values():
            if rel.target_mode != "Internal":
                continue
            if rel.rel_type == RT_CORE_PROPERTIES or rel.rel_type.endswith("/core-properties"):
                resolved = _resolve_rel_part_name("", rel.target)
                if resolved and resolved in self.pkg.parts:
                    core_part = self.pkg.parts[resolved]
                    break
        if core_part is None:
            core_part = self.pkg.parts.get("docProps/core.xml")
        if core_part is None:
            return {}

        metadata: Dict[str, str] = {}
        try:
            root = ET.fromstring(core_part.content)
        except ET.ParseError:
            return metadata

        for child in root:
            local = _local_name(child.tag).lower()
            mapped = _CORE_META_MAP.get(local)
            if mapped and child.text and child.text.strip():
                metadata[mapped] = child.text.strip()
        return metadata

    def _parse_section(self, sect_el: Optional[ET.Element], *, load_hf: bool = True) -> _SectionConfig:
        cfg = _SectionConfig()
        if sect_el is not None:
            pg_sz = _find_child(sect_el, "pgSz")
            if pg_sz is not None:
                pw = _dxa_to_pt(_w_attr(pg_sz, "w"))
                ph = _dxa_to_pt(_w_attr(pg_sz, "h"))
                if pw is not None and pw > 0.0:
                    cfg.width = pw
                if ph is not None and ph > 0.0:
                    cfg.height = ph

            pg_mar = _find_child(sect_el, "pgMar")
            if pg_mar is not None:
                mt = _dxa_to_pt(_w_attr(pg_mar, "top"))
                mr = _dxa_to_pt(_w_attr(pg_mar, "right"))
                mb = _dxa_to_pt(_w_attr(pg_mar, "bottom"))
                ml = _dxa_to_pt(_w_attr(pg_mar, "left"))
                if mt is not None:
                    cfg.margin_top = mt
                if mr is not None:
                    cfg.margin_right = mr
                if mb is not None:
                    cfg.margin_bottom = mb
                if ml is not None:
                    cfg.margin_left = ml

        if load_hf:
            cfg.header = self._load_header_footer(sect_el, is_footer=False)
            cfg.footer = self._load_header_footer(sect_el, is_footer=True)

        return cfg.normalized()

    def _load_header_footer(
        self,
        sect_el: Optional[ET.Element],
        *,
        is_footer: bool,
    ) -> Optional[PageHeaderFooter]:
        ref_tag = "footerReference" if is_footer else "headerReference"
        rel_type = RT_FOOTER if is_footer else RT_HEADER
        target_part: Optional[OPCPart] = None

        if sect_el is not None:
            refs = _find_children(sect_el, ref_tag)
            chosen_rid: Optional[str] = None
            for ref in refs:
                ref_type = (_w_attr(ref, "type") or "default").strip().lower()
                rid = _r_attr(ref, "id")
                if rid and ref_type == "default":
                    chosen_rid = rid
                    break
                if rid and chosen_rid is None:
                    chosen_rid = rid
            if chosen_rid and chosen_rid in self.doc_part.relationships:
                rel = self.doc_part.relationships[chosen_rid]
                if rel.target_mode == "Internal":
                    resolved = _resolve_rel_part_name(self.doc_part.part_name, rel.target)
                    if resolved and resolved in self.pkg.parts:
                        target_part = self.pkg.parts[resolved]

        if target_part is None:
            fallback = "word/footer1.xml" if is_footer else "word/header1.xml"
            target_part = self._find_related_part(self.doc_part, rel_type, fallback)

        if target_part is None:
            return None

        try:
            root = ET.fromstring(target_part.content)
        except ET.ParseError:
            return None

        paragraphs: List[Paragraph] = []
        for p_el in _find_children(root, "p"):
            items = self._extract_paragraph_items(p_el, rel_part=target_part, content_width=468.0)
            for item, _explicit in items:
                if isinstance(item, Paragraph) and item.runs:
                    paragraphs.append(item)

        if not paragraphs:
            return None
        return PageHeaderFooter(content=paragraphs, is_footer=is_footer)

    def _parse_drawing(
        self,
        drawing_el: ET.Element,
        rel_part: OPCPart,
        content_width: float,
    ) -> Optional[Tuple[ImageBlock, Optional[BoundingBox]]]:
        blip = _find_descendant(drawing_el, "blip")
        if blip is None:
            return None
        rid = _r_attr(blip, "embed") or _r_attr(blip, "link")
        if not rid or rid not in rel_part.relationships:
            return None
        rel = rel_part.relationships[rid]
        if rel.target_mode != "Internal":
            return None
        resolved = _resolve_rel_part_name(rel_part.part_name, rel.target)
        if not resolved or resolved not in self.pkg.parts:
            return None
        img_bytes = self.pkg.parts[resolved].content
        fmt = detect_image_format(img_bytes)
        if fmt == "unknown":
            return None

        dims = _image_pixel_size(img_bytes, fmt)
        pw, ph = dims if dims is not None else (None, None)

        width_pt: Optional[float] = None
        height_pt: Optional[float] = None
        extent = _find_descendant(drawing_el, "extent")
        if extent is not None:
            width_pt = _emu_to_pt(extent.get("cx"))
            height_pt = _emu_to_pt(extent.get("cy"))
        if width_pt is None or height_pt is None or width_pt <= 0.0 or height_pt <= 0.0:
            ext = _find_descendant(drawing_el, "ext")
            if ext is not None:
                width_pt = _emu_to_pt(ext.get("cx"))
                height_pt = _emu_to_pt(ext.get("cy"))

        if width_pt is None or height_pt is None or width_pt <= 0.0 or height_pt <= 0.0:
            if pw is not None and ph is not None and pw > 0 and ph > 0:
                scale = min(1.0, max(36.0, content_width) / float(pw))
                width_pt = float(pw) * scale
                height_pt = float(ph) * scale
            else:
                width_pt = min(200.0, max(36.0, content_width))
                height_pt = 120.0

        width_pt = max(1.0, width_pt)
        height_pt = max(1.0, height_pt)

        alt_text = ""
        doc_pr = _find_descendant(drawing_el, "docPr")
        if doc_pr is not None:
            alt_text = (doc_pr.get("descr") or doc_pr.get("name") or "").strip()
        if not alt_text:
            cnv_pr = _find_descendant(drawing_el, "cNvPr")
            if cnv_pr is not None:
                alt_text = (cnv_pr.get("descr") or cnv_pr.get("name") or "").strip()

        explicit_bbox: Optional[BoundingBox] = None
        anchor = _find_child(drawing_el, "anchor")
        if anchor is not None:
            pos_h = _find_child(anchor, "positionH")
            pos_v = _find_child(anchor, "positionV")
            if (
                pos_h is not None
                and pos_v is not None
                and (pos_h.get("relativeFrom") or "").strip().lower() == "page"
                and (pos_v.get("relativeFrom") or "").strip().lower() == "page"
            ):
                off_h = _find_child(pos_h, "posOffset")
                off_v = _find_child(pos_v, "posOffset")
                x_pt = _emu_to_pt(off_h.text if off_h is not None else None)
                y_pt = _emu_to_pt(off_v.text if off_v is not None else None)
                if x_pt is not None and y_pt is not None:
                    explicit_bbox = BoundingBox(x_pt, y_pt, x_pt + width_pt, y_pt + height_pt)

        bbox = explicit_bbox if explicit_bbox is not None else BoundingBox(0.0, 0.0, width_pt, height_pt)
        img_block = ImageBlock(
            image_bytes=img_bytes,
            bbox=bbox,
            alt_text=alt_text,
            format=fmt,
            pixel_width=pw,
            pixel_height=ph,
        )
        return img_block, explicit_bbox

    def _build_paragraph_node(
        self,
        runs: List[TextRun],
        p_props: _ParaStyleProps,
        list_marker: Optional[str],
        list_indent: Optional[float],
    ) -> Paragraph:
        indent_left = p_props.indent_left if p_props.indent_left is not None else 0.0
        if p_props.indent_left is None and list_indent is not None:
            indent_left = max(0.0, list_indent)
        return Paragraph(
            runs=list(runs),
            alignment=p_props.alignment if p_props.alignment is not None else Alignment.LEFT,
            heading_level=p_props.heading_level,
            line_spacing=p_props.line_spacing if p_props.line_spacing is not None else _DEFAULT_LINE_SPACING,
            space_before=p_props.space_before if p_props.space_before is not None else 0.0,
            space_after=p_props.space_after if p_props.space_after is not None else 0.0,
            indent_left=indent_left,
            indent_right=p_props.indent_right if p_props.indent_right is not None else 0.0,
            indent_first_line=p_props.indent_first_line if p_props.indent_first_line is not None else 0.0,
            list_marker=list_marker,
            list_level=p_props.ilvl if (list_marker and p_props.ilvl is not None) else 0,
        )

    def _resolve_paragraph_props(self, p_el: ET.Element) -> Tuple[_ParaStyleProps, Optional[str], Optional[float]]:
        ppr_el = _find_child(p_el, "pPr")
        direct_p = _parse_ppr(ppr_el)
        style_p = self.styles.resolve_paragraph_style(direct_p.p_style)
        # Re-parse line spacing using effective font size if exact/atLeast
        eff_font_sz = style_p.run_props.font_size or _DEFAULT_FONT_SIZE
        if ppr_el is not None:
            direct_p = _parse_ppr(ppr_el, ref_font_size=eff_font_sz)
        merged_p = style_p.overlay(direct_p)

        list_marker: Optional[str] = None
        list_indent: Optional[float] = None
        if merged_p.num_id is not None:
            ilvl = merged_p.ilvl if merged_p.ilvl is not None else 0
            list_marker, list_indent = self.numbering.next_marker(merged_p.num_id, ilvl)
        return merged_p, list_marker, list_indent

    def _extract_paragraph_items(
        self,
        p_el: ET.Element,
        rel_part: OPCPart,
        content_width: float,
    ) -> List[Tuple[Optional[BlockNode], Optional[BoundingBox]]]:
        """Extract sequence of Blocks (and None sentinel for page breaks) from <w:p>."""
        merged_p, list_marker, list_indent = self._resolve_paragraph_props(p_el)
        out: List[Tuple[Optional[BlockNode], Optional[BoundingBox]]] = []
        current_runs: List[TextRun] = []
        marker_emitted = False

        if merged_p.page_break_before:
            out.append((None, None))

        def _flush_runs() -> None:
            nonlocal marker_emitted
            if current_runs or (list_marker and not marker_emitted):
                para = self._build_paragraph_node(
                    current_runs,
                    merged_p,
                    list_marker if not marker_emitted else None,
                    list_indent,
                )
                out.append((para, merged_p.frame_bbox))
                current_runs.clear()
                marker_emitted = True

        def _walk_inline(parent: ET.Element, in_hyperlink: bool) -> None:
            for child in parent:
                tag = _local_name(child.tag)
                if tag in ("pPr", "del", "bookmarkStart", "bookmarkEnd", "proofErr", "commentRangeStart", "commentRangeEnd"):
                    continue
                if tag == "hyperlink":
                    _walk_inline(child, True)
                    continue
                if tag in ("ins", "smartTag", "fldSimple", "customXml"):
                    _walk_inline(child, in_hyperlink)
                    continue
                if tag == "sdt":
                    sdt_content = _find_child(child, "sdtContent")
                    if sdt_content is not None:
                        _walk_inline(sdt_content, in_hyperlink)
                    continue
                if tag != "r":
                    continue

                direct_r = _parse_rpr(_find_child(child, "rPr"))
                r_style_props = self.styles.resolve_run_style(direct_r.r_style)
                merged_r = merged_p.run_props.overlay(r_style_props).overlay(direct_r)

                color = merged_r.color
                is_underline = merged_r.is_underline
                if in_hyperlink:
                    if direct_r.color is None and r_style_props.color is None:
                        color = _LINK_COLOR
                    if direct_r.is_underline is None and r_style_props.is_underline is None:
                        is_underline = True

                font_name = merged_r.font_name or _DEFAULT_FONT_NAME
                font_size = max(1.0, merged_r.font_size if merged_r.font_size is not None else _DEFAULT_FONT_SIZE)
                eff_color = color if color is not None else _DEFAULT_COLOR
                is_bold = bool(merged_r.is_bold) if merged_r.is_bold is not None else False
                is_italic = bool(merged_r.is_italic) if merged_r.is_italic is not None else False
                eff_underline = bool(is_underline) if is_underline is not None else False
                is_strike = bool(merged_r.is_strikethrough) if merged_r.is_strikethrough is not None else False
                tracking = merged_r.tracking if merged_r.tracking is not None else 0.0
                baseline = merged_r.baseline_offset if merged_r.baseline_offset is not None else 0.0

                for r_child in child:
                    r_tag = _local_name(r_child.tag)
                    if r_tag in ("rPr", "instrText", "fldChar", "delText", "delInstrText"):
                        continue
                    if r_tag == "t":
                        txt = r_child.text or ""
                        if txt:
                            _append_run(
                                current_runs,
                                TextRun(
                                    text=txt,
                                    font_name=font_name,
                                    font_size=font_size,
                                    color=eff_color,
                                    is_bold=is_bold,
                                    is_italic=is_italic,
                                    is_underline=eff_underline,
                                    is_strikethrough=is_strike,
                                    tracking=tracking,
                                    baseline_offset=baseline,
                                ),
                            )
                    elif r_tag == "tab":
                        _append_run(
                            current_runs,
                            TextRun(
                                text="\t",
                                font_name=font_name,
                                font_size=font_size,
                                color=eff_color,
                                is_bold=is_bold,
                                is_italic=is_italic,
                                is_underline=eff_underline,
                                is_strikethrough=is_strike,
                                tracking=tracking,
                                baseline_offset=baseline,
                            ),
                        )
                    elif r_tag == "cr":
                        _append_run(
                            current_runs,
                            TextRun(
                                text="\n",
                                font_name=font_name,
                                font_size=font_size,
                                color=eff_color,
                                is_bold=is_bold,
                                is_italic=is_italic,
                                is_underline=eff_underline,
                                is_strikethrough=is_strike,
                                tracking=tracking,
                                baseline_offset=baseline,
                            ),
                        )
                    elif r_tag == "noBreakHyphen":
                        _append_run(
                            current_runs,
                            TextRun(
                                text="-",
                                font_name=font_name,
                                font_size=font_size,
                                color=eff_color,
                                is_bold=is_bold,
                                is_italic=is_italic,
                                is_underline=eff_underline,
                                is_strikethrough=is_strike,
                                tracking=tracking,
                                baseline_offset=baseline,
                            ),
                        )
                    elif r_tag == "br":
                        br_type = (_w_attr(r_child, "type") or "").strip().lower()
                        if br_type == "page":
                            _flush_runs()
                            out.append((None, None))
                        else:
                            _append_run(
                                current_runs,
                                TextRun(
                                    text="\n",
                                    font_name=font_name,
                                    font_size=font_size,
                                    color=eff_color,
                                    is_bold=is_bold,
                                    is_italic=is_italic,
                                    is_underline=eff_underline,
                                    is_strikethrough=is_strike,
                                    tracking=tracking,
                                    baseline_offset=baseline,
                                ),
                            )
                    elif r_tag == "drawing":
                        parsed_img = self._parse_drawing(r_child, rel_part=rel_part, content_width=content_width)
                        if parsed_img is not None:
                            _flush_runs()
                            img_block, explicit_bbox = parsed_img
                            out.append((img_block, explicit_bbox))

        _walk_inline(p_el, False)
        _flush_runs()

        if merged_p.sect_pr is not None:
            sect_type_el = _find_child(merged_p.sect_pr, "type")
            sect_type = (_w_attr(sect_type_el, "val") or "nextPage").strip().lower() if sect_type_el is not None else "nextpage"
            if sect_type != "continuous":
                out.append((None, None))

        return out

    @staticmethod
    def _parse_borders(borders_el: Optional[ET.Element]) -> Dict[str, Border]:
        borders: Dict[str, Border] = {}
        if borders_el is None:
            return borders
        for side in ("top", "bottom", "left", "right"):
            side_el = _find_child(borders_el, side)
            if side_el is None:
                continue
            raw_val = (_w_attr(side_el, "val") or "").strip().lower()
            if not raw_val:
                continue
            style = _BORDER_STYLE_MAP.get(raw_val, "solid")
            sz_raw = _parse_int(_w_attr(side_el, "sz"))
            if style == "none":
                width_pt = 0.0
            elif sz_raw is not None and sz_raw > 0:
                width_pt = sz_raw / _EIGHTH_PT_PER_PT
            else:
                width_pt = 1.0
            color = _parse_hex_color(_w_attr(side_el, "color")) or _DEFAULT_COLOR
            borders[side] = Border(style=style, width=width_pt, color=color)
        return borders

    def _parse_table(self, tbl_el: ET.Element, rel_part: OPCPart, content_width: float) -> Optional[Table]:
        tbl_pr = _find_child(tbl_el, "tblPr")
        alignment = Alignment.CENTER
        table_borders: Dict[str, Border] = {}
        if tbl_pr is not None:
            jc_el = _find_child(tbl_pr, "jc")
            if jc_el is not None:
                jc_val = (_w_attr(jc_el, "val") or "").strip().lower()
                alignment = _ALIGN_MAP.get(jc_val, Alignment.CENTER)
            table_borders = self._parse_borders(_find_child(tbl_pr, "tblBorders"))

        col_widths: List[float] = []
        grid_el = _find_child(tbl_el, "tblGrid")
        if grid_el is not None:
            for gc_el in _find_children(grid_el, "gridCol"):
                w_pt = _dxa_to_pt(_w_attr(gc_el, "w"))
                col_widths.append(max(0.0, w_pt) if w_pt is not None else 0.0)

        rows: List[TableRow] = []
        active_vmerge: Dict[int, TableCell] = {}
        max_cols = len(col_widths)
        inferred_col_widths: Dict[int, float] = {}

        for tr_el in _find_children(tbl_el, "tr"):
            tr_pr = _find_child(tr_el, "trPr")
            row_height = 0.0
            is_header = False
            if tr_pr is not None:
                th_el = _find_child(tr_pr, "trHeight")
                if th_el is not None:
                    h_pt = _dxa_to_pt(_w_attr(th_el, "val"))
                    if h_pt is not None and h_pt > 0.0:
                        row_height = h_pt
                hdr_el = _find_child(tr_pr, "tblHeader")
                if _bool_prop(hdr_el):
                    is_header = True

            cells: List[TableCell] = []
            col_idx = 0
            for tc_el in _find_children(tr_el, "tc"):
                tc_pr = _find_child(tc_el, "tcPr")
                col_span = 1
                cell_width = 0.0
                bg_color: Optional[Color] = None
                cell_borders = dict(table_borders)
                vmerge_mode: Optional[str] = None

                if tc_pr is not None:
                    gs_el = _find_child(tc_pr, "gridSpan")
                    if gs_el is not None:
                        gs_val = _parse_int(_w_attr(gs_el, "val"))
                        if gs_val is not None and gs_val >= 1:
                            col_span = gs_val

                    vm_el = _find_child(tc_pr, "vMerge")
                    if vm_el is not None:
                        vmerge_mode = (_w_attr(vm_el, "val") or "continue").strip().lower()

                    tcw_el = _find_child(tc_pr, "tcW")
                    if tcw_el is not None:
                        tcw_type = (_w_attr(tcw_el, "type") or "dxa").strip().lower()
                        if tcw_type == "dxa":
                            w_pt = _dxa_to_pt(_w_attr(tcw_el, "w"))
                            if w_pt is not None and w_pt > 0.0:
                                cell_width = w_pt

                    shd_el = _find_child(tc_pr, "shd")
                    if shd_el is not None:
                        bg_color = _parse_hex_color(_w_attr(shd_el, "fill"))

                    parsed_cb = self._parse_borders(_find_child(tc_pr, "tcBorders"))
                    if parsed_cb:
                        cell_borders.update(parsed_cb)

                if vmerge_mode is not None and vmerge_mode != "restart":
                    origin = active_vmerge.get(col_idx)
                    if origin is not None:
                        origin.row_span += 1
                        col_idx += col_span
                        max_cols = max(max_cols, col_idx)
                        continue

                if cell_width <= 0.0 and col_idx < len(col_widths):
                    cell_width = sum(col_widths[col_idx : col_idx + col_span])
                if cell_width > 0.0 and col_span == 1 and col_idx not in inferred_col_widths:
                    inferred_col_widths[col_idx] = cell_width

                eff_cell_w = cell_width if cell_width > 0.0 else max(36.0, content_width / max(1, max_cols))
                cell_content: List[BlockNode] = []
                for c_child in tc_el:
                    c_tag = _local_name(c_child.tag)
                    if c_tag == "p":
                        p_items = self._extract_paragraph_items(c_child, rel_part=rel_part, content_width=eff_cell_w)
                        for blk, _explicit in p_items:
                            if blk is not None:
                                cell_content.append(blk)
                    elif c_tag == "tbl":
                        nested_tbl = self._parse_table(c_child, rel_part=rel_part, content_width=max(24.0, eff_cell_w - 8.0))
                        if nested_tbl is not None:
                            cell_content.append(nested_tbl)

                cell = TableCell(
                    content=cell_content,
                    col_span=col_span,
                    row_span=1,
                    width=cell_width,
                    background_color=bg_color,
                    borders=cell_borders,
                )

                if vmerge_mode == "restart":
                    active_vmerge[col_idx] = cell
                    for covered in range(col_idx + 1, col_idx + col_span):
                        active_vmerge.pop(covered, None)
                else:
                    for covered in range(col_idx, col_idx + col_span):
                        active_vmerge.pop(covered, None)

                cells.append(cell)
                col_idx += col_span
                max_cols = max(max_cols, col_idx)

            if cells:
                rows.append(TableRow(cells=cells, height=row_height, is_header=is_header))

        if not rows:
            return None

        if max_cols <= 0:
            max_cols = max(sum(c.col_span for c in r.cells) for r in rows)

        if not col_widths:
            default_w = content_width / max(1, max_cols)
            col_widths = [inferred_col_widths.get(idx, default_w) for idx in range(max_cols)]
        elif len(col_widths) < max_cols:
            default_w = content_width / max(1, max_cols)
            for idx in range(len(col_widths), max_cols):
                col_widths.append(inferred_col_widths.get(idx, default_w))

        return Table(rows=rows, col_widths=col_widths, alignment=alignment)

    def _walk_body_children(self, parent: ET.Element, cursor: _PageCursor) -> None:
        for child in parent:
            tag = _local_name(child.tag)
            if tag == "sdt":
                sdt_content = _find_child(child, "sdtContent")
                if sdt_content is not None:
                    self._walk_body_children(sdt_content, cursor)
                continue
            if tag == "p":
                items = self._extract_paragraph_items(
                    child,
                    rel_part=self.doc_part,
                    content_width=cursor.content_width,
                )
                for blk, explicit_bbox in items:
                    if blk is None:
                        if cursor.current_page.blocks:
                            cursor.new_page()
                        continue
                    if isinstance(blk, Paragraph):
                        est_h = _estimate_paragraph_height(blk, cursor.content_width)
                        cursor.add_block(
                            blk,
                            est_h,
                            space_before=blk.space_before,
                            gap_after=max(2.0, blk.space_after),
                            explicit_bbox=explicit_bbox,
                        )
                    elif isinstance(blk, ImageBlock):
                        cursor.add_block(
                            blk,
                            max(1.0, blk.bbox.height),
                            gap_after=6.0,
                            explicit_bbox=explicit_bbox,
                        )
            elif tag == "tbl":
                table = self._parse_table(
                    child,
                    rel_part=self.doc_part,
                    content_width=cursor.content_width,
                )
                if table is not None:
                    est_h = _estimate_table_height(table, cursor.content_width)
                    cursor.add_block(table, est_h, space_before=4.0, gap_after=8.0)

    def parse(self) -> DocumentIR:
        doc_root = _parse_xml_bytes(self.doc_part.content, self.doc_part.part_name)
        body_el = _find_child(doc_root, "body")
        if body_el is None:
            raise PackagingError("DOCX word/document.xml missing <w:body>")

        sect_el = _find_child(body_el, "sectPr")
        section = self._parse_section(sect_el, load_hf=True)
        cursor = _PageCursor(section)
        self._walk_body_children(body_el, cursor)

        doc_ir = DocumentIR(pages=cursor.pages, metadata=self.metadata)
        validate_document_ir(doc_ir)
        return doc_ir


# ==============================================================================
# Public Entrypoint
# ==============================================================================


def _open_opc_package(source: DocxSource) -> OPCPackage:
    if isinstance(source, (str, pathlib.Path)):
        return OPCPackage.parse(source)
    if isinstance(source, bytes):
        return OPCPackage.parse(source)
    if isinstance(source, (bytearray, memoryview)):
        return OPCPackage.parse(bytes(source))
    if isinstance(source, ByteReader):
        return OPCPackage.parse(bytes(source.slice(0, source.length)))
    raise TypeError(f"Unsupported source type: {type(source).__name__}")


def _resolve_main_document_part(pkg: OPCPackage) -> OPCPart:
    for rel in pkg.package_relationships.values():
        if rel.target_mode != "Internal":
            continue
        if rel.rel_type == RT_OFFICE_DOCUMENT or rel.rel_type.endswith("/officeDocument"):
            resolved = _resolve_rel_part_name("", rel.target)
            if resolved and resolved in pkg.parts:
                return pkg.parts[resolved]
    doc_part = pkg.parts.get("word/document.xml")
    if doc_part is None:
        raise PackagingError("DOCX package missing word/document.xml")
    return doc_part


def docx_to_document_ir(source: DocxSource) -> DocumentIR:
    """Parse a WordprocessingML (.docx) file or byte buffer into a validated DocumentIR.

    Args:
        source: File path, Path, raw bytes, bytearray, memoryview, ByteReader, or DocumentIR.

    Returns:
        Validated DocumentIR representation of the Word document.

    Raises:
        PackagingError: If the archive is invalid, missing word/document.xml, or contains malformed XML.
        TypeError: If source has an unsupported type.
    """
    if isinstance(source, DocumentIR):
        return source
    pkg = _open_opc_package(source)
    doc_part = _resolve_main_document_part(pkg)
    return _DocxParser(pkg, doc_part).parse()


__all__ = [
    "docx_to_document_ir",
]
