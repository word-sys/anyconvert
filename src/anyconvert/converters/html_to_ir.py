"""Pure-Python HTML5 DOM to DocumentIR converter.

Parses HTML5 documents using Python's standard ``html.parser`` module, maps
semantic tags, inline CSS styles, tables, lists, images, and inline SVGs into
a validated ``DocumentIR`` hierarchy ready for any registered emitter (DOCX,
ODT, Markdown, PPTX, ODP, EPUB, RTF, Typst, LaTeX, SVG, CSV, XLSX, JSON, TXT).
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field, replace
from html import escape as html_escape
from html.parser import HTMLParser
import pathlib
import re
import struct
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import unquote

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.common.reader import ByteReader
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
    VectorBlock,
    detect_image_format,
)
from anyconvert.ir.validator import validate_document_ir
from anyconvert.utils.png import parse_png
from anyconvert.utils.webp import parse_webp_info

_DEFAULT_PAGE_WIDTH = 612.0
_DEFAULT_PAGE_HEIGHT = 792.0
_DEFAULT_MARGIN = 72.0
_DEFAULT_FONT_NAME = "Calibri"
_DEFAULT_MONO_FONT = "Courier New"
_DEFAULT_FONT_SIZE = 11.0
_DEFAULT_COLOR = Color(0, 0, 0)
_DEFAULT_LINE_SPACING = 1.15

_LINK_COLOR = Color(5, 99, 193)
_CODE_COLOR = Color(36, 41, 46)
_QUOTE_COLOR = Color(90, 96, 105)
_DIVIDER_COLOR = Color(200, 204, 210)
_TABLE_HEADER_BG = Color(240, 243, 247)

_HEADING_LEVELS: Dict[int, HeadingLevel] = {
    1: HeadingLevel.H1,
    2: HeadingLevel.H2,
    3: HeadingLevel.H3,
    4: HeadingLevel.H4,
    5: HeadingLevel.H5,
    6: HeadingLevel.H6,
}

_HEADING_SIZES: Dict[int, float] = {
    1: 24.0,
    2: 20.0,
    3: 16.0,
    4: 14.0,
    5: 12.0,
    6: 11.0,
}

_VOID_TAGS: Set[str] = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}

_SKIP_TAGS: Set[str] = {
    "head",
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "object",
    "audio",
    "video",
    "canvas",
    "map",
    "datalist",
}

_CLOSES_P_TAGS: Set[str] = {
    "p",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "li",
    "table",
    "blockquote",
    "pre",
    "hr",
    "section",
    "article",
    "header",
    "footer",
    "main",
    "nav",
    "aside",
    "figure",
    "figcaption",
    "dl",
    "dt",
    "dd",
    "form",
    "address",
}

_CONTAINER_TAGS: Set[str] = {
    "body",
    "div",
    "section",
    "article",
    "main",
    "aside",
    "header",
    "footer",
    "nav",
    "figure",
    "figcaption",
    "details",
    "summary",
    "address",
    "form",
    "center",
}

_INLINE_TAGS: Set[str] = {
    "span",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "ins",
    "s",
    "strike",
    "del",
    "code",
    "kbd",
    "samp",
    "tt",
    "a",
    "sup",
    "sub",
    "small",
    "big",
    "mark",
    "abbr",
    "cite",
    "var",
    "dfn",
    "q",
    "time",
    "font",
    "label",
    "bdo",
    "bdi",
    "wbr",
}

_SVG_ATTR_CASE_MAP: Dict[str, str] = {
    "viewbox": "viewBox",
    "preserveaspectratio": "preserveAspectRatio",
    "strokewidth": "strokeWidth",
    "strokelinecap": "strokeLinecap",
    "strokelinejoin": "strokeLinejoin",
    "strokemiterlimit": "strokeMiterlimit",
    "strokedasharray": "strokeDasharray",
    "strokedashoffset": "strokeDashoffset",
    "strokeopacity": "strokeOpacity",
    "fillrule": "fillRule",
    "fillopacity": "fillOpacity",
    "cliprule": "clipRule",
    "clippath": "clipPath",
    "fontsize": "fontSize",
    "fontfamily": "fontFamily",
    "fontweight": "fontWeight",
    "fontstyle": "fontStyle",
    "textanchor": "textAnchor",
    "dominantbaseline": "dominantBaseline",
    "gradientunits": "gradientUnits",
    "gradienttransform": "gradientTransform",
    "patternunits": "patternUnits",
    "patterncontentunits": "patternContentUnits",
    "patterntransform": "patternTransform",
    "markerwidth": "markerWidth",
    "markerheight": "markerHeight",
    "refx": "refX",
    "refy": "refY",
    "spreadmethod": "spreadMethod",
    "basefrequency": "baseFrequency",
    "stddeviation": "stdDeviation",
}

_NAMED_COLORS: Dict[str, Color] = {
    "black": Color(0, 0, 0),
    "white": Color(255, 255, 255),
    "red": Color(255, 0, 0),
    "green": Color(0, 128, 0),
    "blue": Color(0, 0, 255),
    "gray": Color(128, 128, 128),
    "grey": Color(128, 128, 128),
    "navy": Color(0, 0, 128),
    "teal": Color(0, 128, 128),
    "maroon": Color(128, 0, 0),
    "purple": Color(128, 0, 128),
    "orange": Color(255, 165, 0),
    "yellow": Color(255, 255, 0),
    "silver": Color(192, 192, 192),
    "aqua": Color(0, 255, 255),
    "cyan": Color(0, 255, 255),
    "fuchsia": Color(255, 0, 255),
    "magenta": Color(255, 0, 255),
    "olive": Color(128, 128, 0),
    "lime": Color(0, 255, 0),
    "darkred": Color(139, 0, 0),
    "darkblue": Color(0, 0, 139),
    "darkgreen": Color(0, 100, 0),
    "lightgray": Color(211, 211, 211),
    "lightgrey": Color(211, 211, 211),
    "darkgray": Color(169, 169, 169),
    "darkgrey": Color(169, 169, 169),
    "dimgray": Color(105, 105, 105),
    "dimgrey": Color(105, 105, 105),
    "steelblue": Color(70, 130, 180),
    "crimson": Color(220, 20, 60),
    "gold": Color(255, 215, 0),
    "indigo": Color(75, 0, 130),
    "coral": Color(255, 127, 80),
    "slategray": Color(112, 128, 144),
    "slategrey": Color(112, 128, 144),
}

_FONT_SIZE_KEYWORDS: Dict[str, float] = {
    "xx-small": 7.0,
    "x-small": 8.0,
    "small": 9.5,
    "medium": 11.0,
    "large": 13.5,
    "x-large": 18.0,
    "xx-large": 24.0,
}

_LEGACY_FONT_SIZE_PT: Dict[int, float] = {
    1: 8.0,
    2: 10.0,
    3: 11.0,
    4: 13.0,
    5: 16.0,
    6: 20.0,
    7: 28.0,
}

_META_KEY_MAP: Dict[str, str] = {
    "author": "Author",
    "description": "Subject",
    "subject": "Subject",
    "keywords": "Keywords",
    "date": "CreationDate",
    "dcterms.created": "CreationDate",
    "creator": "Creator",
}

_CHARSET_META_RE = re.compile(
    rb"""charset\s*=\s*["']?([a-zA-Z0-9._-]+)["']?""",
    re.IGNORECASE,
)
_WS_COLLAPSE_RE = re.compile(r"[ \t\r\n\f]+")
_HEX6_RE = re.compile(r"^#([0-9a-fA-F]{6})$")
_HEX3_RE = re.compile(r"^#([0-9a-fA-F]{3})$")
_RGB_RE = re.compile(
    r"^rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*[0-9.]+)?\s*\)$",
    re.IGNORECASE,
)
_CSS_LEN_RE = re.compile(r"^([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*([a-z%]*)$", re.IGNORECASE)
_DATA_URI_B64_RE = re.compile(r"^data:(image/[^;,]+);base64,(.+)$", re.IGNORECASE | re.DOTALL)
_DATA_URI_SVG_RE = re.compile(r"^data:image/svg\+xml(?:;charset=[^;,]+)?,(.*)$", re.IGNORECASE | re.DOTALL)
_PAGEBREAK_COMMENT_RE = re.compile(r"^\s*pagebreak\s*$", re.IGNORECASE)

HtmlSource = Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader, DocumentIR]


# ==============================================================================
# Input Decoding Helpers
# ==============================================================================


def _decode_html_bytes(raw: bytes) -> str:
    """Decode HTML byte payloads honoring BOMs and leading <meta charset> declarations."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")

    match = _CHARSET_META_RE.search(raw[:2048])
    if match:
        declared = match.group(1).decode("ascii", errors="ignore").strip().lower()
        if declared:
            try:
                return raw.decode(declared, errors="replace")
            except LookupError:
                pass

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="replace")


def _resolve_html_source(
    source: Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader],
    base_dir: Optional[Union[str, pathlib.Path]],
) -> Tuple[str, Optional[pathlib.Path]]:
    eff_base = pathlib.Path(base_dir) if base_dir is not None else None
    if isinstance(source, pathlib.Path):
        raw = source.read_bytes()
        return _decode_html_bytes(raw), (eff_base or source.parent)
    if isinstance(source, ByteReader):
        raw = bytes(source.slice(0, source.length))
        return _decode_html_bytes(raw), eff_base
    if isinstance(source, (bytes, bytearray, memoryview)):
        return _decode_html_bytes(bytes(source)), eff_base
    if isinstance(source, str):
        if "\n" not in source and "\r" not in source and "<" not in source and len(source) <= 4096:
            try:
                candidate = pathlib.Path(source)
                if candidate.is_file():
                    return _decode_html_bytes(candidate.read_bytes()), (eff_base or candidate.parent)
            except OSError:
                pass
        return source, eff_base
    raise TypeError(f"Unsupported HTML source type: {type(source).__name__}")


# ==============================================================================
# HTML5 DOM Tree Builder
# ==============================================================================


@dataclass(slots=True)
class _HtmlNode:
    tag: str
    attrs: Dict[str, str] = field(default_factory=dict)
    children: List[_HtmlNode] = field(default_factory=list)
    text: str = ""


class _HtmlTreeBuilder(HTMLParser):
    """Permissive HTML5 DOM builder with implicit tag closing rules."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode(tag="#document")
        self._stack: List[_HtmlNode] = [self.root]

    @property
    def _current(self) -> _HtmlNode:
        return self._stack[-1]

    def _has_ancestor_before(self, targets: Set[str], barriers: Set[str]) -> Optional[int]:
        for idx in range(len(self._stack) - 1, 0, -1):
            tag = self._stack[idx].tag
            if tag in targets:
                return idx
            if tag in barriers:
                return None
        return None

    def _pop_to(self, idx: int) -> None:
        del self._stack[idx:]

    def _apply_implicit_closes(self, tag: str) -> None:
        if tag in _CLOSES_P_TAGS and self._current.tag == "p":
            self._stack.pop()

        if tag == "li":
            idx = self._has_ancestor_before({"li"}, {"ul", "ol"})
            if idx is not None:
                self._pop_to(idx)
        elif tag in ("dt", "dd"):
            idx = self._has_ancestor_before({"dt", "dd"}, {"dl"})
            if idx is not None:
                self._pop_to(idx)
        elif tag in ("td", "th"):
            idx = self._has_ancestor_before({"td", "th"}, {"tr", "table"})
            if idx is not None:
                self._pop_to(idx)
        elif tag == "tr":
            idx = self._has_ancestor_before({"td", "th", "tr"}, {"table", "thead", "tbody", "tfoot"})
            if idx is not None:
                self._pop_to(idx)
        elif tag in ("thead", "tbody", "tfoot"):
            idx = self._has_ancestor_before({"td", "th", "tr", "thead", "tbody", "tfoot"}, {"table"})
            if idx is not None:
                self._pop_to(idx)
        elif tag in _CLOSES_P_TAGS:
            # Also handle nested <p> closed by an inline-wrapped or whitespace-adjacent block
            if len(self._stack) > 1 and self._stack[-1].tag == "p":
                self._stack.pop()

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        low_tag = tag.lower()
        self._apply_implicit_closes(low_tag)
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = _HtmlNode(tag=low_tag, attrs=attr_dict)
        self._current.children.append(node)
        if low_tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        low_tag = tag.lower()
        self._apply_implicit_closes(low_tag)
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = _HtmlNode(tag=low_tag, attrs=attr_dict)
        self._current.children.append(node)

    def handle_endtag(self, tag: str) -> None:
        low_tag = tag.lower()
        if low_tag in _VOID_TAGS:
            return
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == low_tag:
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self._current.children.append(_HtmlNode(tag="#text", text=data))

    def handle_comment(self, data: str) -> None:
        self._current.children.append(_HtmlNode(tag="#comment", text=data))


def _parse_html_dom(html_text: str) -> _HtmlNode:
    builder = _HtmlTreeBuilder()
    builder.feed(html_text)
    builder.close()
    return builder.root


# ==============================================================================
# CSS & Attribute Helpers
# ==============================================================================


def _parse_inline_style(style_str: str) -> Dict[str, str]:
    styles: Dict[str, str] = {}
    if not style_str:
        return styles
    for decl in style_str.split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        clean_prop = prop.strip().lower()
        clean_val = val.strip()
        if clean_prop and clean_val:
            styles[clean_prop] = clean_val
    return styles


def _parse_css_color(value: Optional[str]) -> Optional[Color]:
    if not value:
        return None
    cleaned = value.strip().lower()
    if not cleaned or cleaned in ("inherit", "initial", "transparent", "none", "auto"):
        return None
    m6 = _HEX6_RE.match(cleaned)
    if m6:
        hx = m6.group(1)
        return Color(int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
    m3 = _HEX3_RE.match(cleaned)
    if m3:
        hx = m3.group(1)
        return Color(int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16))
    mrgb = _RGB_RE.match(cleaned)
    if mrgb:
        r = max(0, min(255, int(round(float(mrgb.group(1))))))
        g = max(0, min(255, int(round(float(mrgb.group(2))))))
        b = max(0, min(255, int(round(float(mrgb.group(3))))))
        return Color(r, g, b)
    return _NAMED_COLORS.get(cleaned)


def _parse_css_length_pt(
    value: Optional[str],
    ref_font_size: float = _DEFAULT_FONT_SIZE,
    *,
    default_unit: str = "px",
) -> Optional[float]:
    if not value:
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FONT_SIZE_KEYWORDS:
        return _FONT_SIZE_KEYWORDS[cleaned]
    match = _CSS_LEN_RE.match(cleaned)
    if not match:
        return None
    num = float(match.group(1))
    unit = match.group(2) or default_unit
    if unit == "pt":
        return num
    if unit == "px":
        return num * 0.75
    if unit == "in":
        return num * 72.0
    if unit == "cm":
        return num * (72.0 / 2.54)
    if unit == "mm":
        return num * (72.0 / 25.4)
    if unit in ("em", "rem"):
        return num * ref_font_size
    if unit == "%":
        return ref_font_size * (num / 100.0)
    return None


def _parse_css_font_family(value: str, base_font: str, mono_font: str) -> Optional[str]:
    for part in value.split(","):
        cleaned = part.strip().strip("\"'").strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in ("monospace", "ui-monospace"):
            return mono_font
        if low in ("serif", "ui-serif"):
            return "Times New Roman"
        if low in ("sans-serif", "system-ui", "ui-sans-serif"):
            return base_font
        if low in ("inherit", "initial"):
            return None
        return cleaned
    return None


def _is_hidden_node(node: _HtmlNode, style: Dict[str, str]) -> bool:
    if "hidden" in node.attrs:
        return True
    display = style.get("display", "").strip().lower()
    if display == "none":
        return True
    visibility = style.get("visibility", "").strip().lower()
    if visibility == "hidden":
        return True
    return False


def _class_tokens(node: _HtmlNode) -> Set[str]:
    cls = node.attrs.get("class", "")
    return {tok.lower() for tok in cls.split() if tok}


def _has_page_break_before(style: Dict[str, str]) -> bool:
    pbb = style.get("page-break-before", "").strip().lower()
    bb = style.get("break-before", "").strip().lower()
    return pbb in ("always", "page") or bb in ("page", "always")


def _has_page_break_after(style: Dict[str, str]) -> bool:
    pba = style.get("page-break-after", "").strip().lower()
    ba = style.get("break-after", "").strip().lower()
    return pba in ("always", "page") or ba in ("page", "always")


def _parse_alignment(node: _HtmlNode, style: Dict[str, str]) -> Optional[Alignment]:
    raw = style.get("text-align") or node.attrs.get("align")
    if not raw:
        return None
    norm = raw.strip().lower()
    if norm in ("left", "start"):
        return Alignment.LEFT
    if norm == "center":
        return Alignment.CENTER
    if norm in ("right", "end"):
        return Alignment.RIGHT
    if norm == "justify":
        return Alignment.JUSTIFIED
    return None


def _parse_css_border(value: str) -> Optional[Border]:
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned in ("none", "0", "hidden"):
        return Border(style="none", width=0.0, color=_DEFAULT_COLOR)
    style = "solid"
    width = 1.0
    color = _DEFAULT_COLOR
    for token in cleaned.split():
        if token in ("solid", "dashed", "dotted", "double", "groove", "ridge", "inset", "outset"):
            if token in ("dashed", "dotted"):
                style = token
            else:
                style = "solid"
        elif token in ("none", "hidden"):
            return Border(style="none", width=0.0, color=_DEFAULT_COLOR)
        else:
            parsed_len = _parse_css_length_pt(token, default_unit="px")
            if parsed_len is not None and parsed_len >= 0.0:
                width = parsed_len
            else:
                parsed_color = _parse_css_color(token)
                if parsed_color is not None:
                    color = parsed_color
    return Border(style=style, width=width, color=color)


def _node_plain_text(node: _HtmlNode) -> str:
    if node.tag == "#text":
        return node.text
    if node.tag == "#comment":
        return ""
    return "".join(_node_plain_text(child) for child in node.children)


def _find_first(root: _HtmlNode, tag_name: str) -> Optional[_HtmlNode]:
    if root.tag == tag_name:
        return root
    for child in root.children:
        found = _find_first(child, tag_name)
        if found is not None:
            return found
    return None


# ==============================================================================
# Image & Inline SVG Helpers
# ==============================================================================


def _parse_jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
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


def _load_html_image(
    src: str,
    base_dir: Optional[pathlib.Path],
) -> Optional[Tuple[bytes, str, Optional[int], Optional[int]]]:
    cleaned = src.strip()
    if not cleaned:
        return None

    raw: Optional[bytes] = None
    m_b64 = _DATA_URI_B64_RE.match(cleaned)
    if m_b64:
        b64_payload = re.sub(r"\s+", "", m_b64.group(2))
        try:
            raw = base64.b64decode(b64_payload, validate=False)
        except (binascii.Error, ValueError):
            return None
    else:
        m_svg = _DATA_URI_SVG_RE.match(cleaned)
        if m_svg:
            raw = unquote(m_svg.group(1)).encode("utf-8")
        elif not cleaned.lower().startswith(("http://", "https://", "ftp://", "//")):
            candidate = pathlib.Path(unquote(cleaned))
            if not candidate.is_absolute() and base_dir is not None:
                candidate = base_dir / candidate
            try:
                if candidate.is_file():
                    raw = candidate.read_bytes()
            except OSError:
                return None

    if not raw:
        return None

    fmt = detect_image_format(raw)
    if fmt == "unknown":
        return None

    dims = _image_pixel_size(raw, fmt)
    pw, ph = dims if dims is not None else (None, None)
    return raw, fmt, pw, ph


def _serialize_svg_node(node: _HtmlNode, *, is_root: bool = True) -> str:
    if node.tag == "#text":
        return html_escape(node.text, quote=False)
    if node.tag == "#comment":
        return ""
    attrs_parts: List[str] = []
    has_xmlns = False
    for k, v in node.attrs.items():
        attr_name = _SVG_ATTR_CASE_MAP.get(k.lower(), k)
        if attr_name == "xmlns":
            has_xmlns = True
        attrs_parts.append(f'{attr_name}="{html_escape(v, quote=True)}"')
    if is_root and not has_xmlns:
        attrs_parts.insert(0, 'xmlns="http://www.w3.org/2000/svg"')
    attr_str = f" {' '.join(attrs_parts)}" if attrs_parts else ""
    if not node.children:
        return f"<{node.tag}{attr_str}/>"
    inner = "".join(_serialize_svg_node(ch, is_root=False) for ch in node.children)
    return f"<{node.tag}{attr_str}>{inner}</{node.tag}>"


def _svg_dimensions_pt(node: _HtmlNode, content_width: float) -> Tuple[float, float]:
    style = _parse_inline_style(node.attrs.get("style", ""))
    w_pt = _parse_css_length_pt(style.get("width") or node.attrs.get("width"), default_unit="px")
    h_pt = _parse_css_length_pt(style.get("height") or node.attrs.get("height"), default_unit="px")
    if w_pt is not None and h_pt is not None and w_pt > 0.0 and h_pt > 0.0:
        return w_pt, h_pt

    viewbox = node.attrs.get("viewbox", "").strip()
    if viewbox:
        parts = re.split(r"[\s,]+", viewbox)
        if len(parts) == 4:
            try:
                vb_w = float(parts[2])
                vb_h = float(parts[3])
                if vb_w > 0.0 and vb_h > 0.0:
                    if w_pt is not None and w_pt > 0.0:
                        return w_pt, w_pt * (vb_h / vb_w)
                    if h_pt is not None and h_pt > 0.0:
                        return h_pt * (vb_w / vb_h), h_pt
                    scale = min(1.0, max(36.0, content_width) / vb_w)
                    return vb_w * scale, vb_h * scale
            except ValueError:
                pass

    return (
        max(1.0, w_pt) if (w_pt is not None and w_pt > 0.0) else min(200.0, content_width),
        max(1.0, h_pt) if (h_pt is not None and h_pt > 0.0) else 100.0,
    )


# ==============================================================================
# List Formatting Helpers
# ==============================================================================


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
    res = "".join(out)
    return res.upper() if upper else res


def _to_alpha(value: int, *, upper: bool = False) -> str:
    if value <= 0:
        return str(value)
    out: List[str] = []
    rem = value
    while rem > 0:
        rem -= 1
        out.append(chr(ord("a") + (rem % 26)))
        rem //= 26
    res = "".join(reversed(out))
    return res.upper() if upper else res


def _format_ordered_marker(index: int, list_type: str) -> str:
    if list_type == "a":
        return f"{_to_alpha(index, upper=False)}."
    if list_type == "A":
        return f"{_to_alpha(index, upper=True)}."
    if list_type == "i":
        return f"{_to_roman(index, upper=False)}."
    if list_type == "I":
        return f"{_to_roman(index, upper=True)}."
    return f"{index}."


def _bullet_marker_for_level(level: int) -> str:
    if level == 0:
        return "\u2022"
    if level == 1:
        return "o"
    return "\u25aa"


# ==============================================================================
# Spatial Layout & Pagination Builder
# ==============================================================================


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


class _PageLayoutBuilder:
    def __init__(self, page_width: float, page_height: float, margin: float) -> None:
        self.page_width = max(72.0, page_width)
        self.page_height = max(72.0, page_height)
        eff_margin = max(0.0, margin)
        if eff_margin * 2.0 >= min(self.page_width, self.page_height):
            eff_margin = min(self.page_width, self.page_height) * 0.1
        self.margin = eff_margin
        self.pages: List[DocumentPage] = []
        self.cursor_y: float = self.margin
        self.new_page()

    @property
    def current_page(self) -> DocumentPage:
        return self.pages[-1]

    @property
    def content_width(self) -> float:
        return max(36.0, self.page_width - self.margin * 2.0)

    @property
    def max_y(self) -> float:
        return self.page_height - self.margin

    def new_page(self) -> DocumentPage:
        page = DocumentPage(
            page_number=len(self.pages) + 1,
            width=self.page_width,
            height=self.page_height,
            margin_top=self.margin,
            margin_bottom=self.margin,
            margin_left=self.margin,
            margin_right=self.margin,
        )
        self.pages.append(page)
        self.cursor_y = self.margin
        return page

    def page_break(self) -> None:
        if (
            self.current_page.blocks
            or self.current_page.header is not None
            or self.current_page.footer is not None
        ):
            self.new_page()

    def add_block(
        self,
        block: BlockNode,
        est_height: float,
        *,
        space_before: float = 0.0,
        gap_after: float = 4.0,
    ) -> None:
        eff_h = max(1.0, est_height)
        if self.current_page.blocks and self.cursor_y + space_before + eff_h > self.max_y:
            self.new_page()

        if self.current_page.blocks:
            self.cursor_y += max(0.0, space_before)

        x0 = self.margin
        x1 = max(x0 + 1.0, self.page_width - self.margin)
        y0 = self.cursor_y
        y1 = y0 + eff_h

        if isinstance(block, ImageBlock):
            img_w = max(
                1.0,
                min(self.content_width, block.bbox.width if block.bbox.width > 0.0 else self.content_width),
            )
            block.bbox = BoundingBox(x0, y0, x0 + img_w, y0 + eff_h)
        elif isinstance(block, VectorBlock):
            y_mid = y0 + eff_h * 0.5
            block.svg_path = f"M {x0:.1f} {y_mid:.1f} L {x1:.1f} {y_mid:.1f}"
            block.bbox = BoundingBox(x0, y0, x1, y1)
        else:
            block.bbox = BoundingBox(x0, y0, x1, y1)

        self.current_page.blocks.append(block)
        self.cursor_y = y1 + max(0.0, gap_after)


# ==============================================================================
# Inline Style State & DOM-to-IR Converter
# ==============================================================================


@dataclass(slots=True)
class _InlineStyle:
    font_name: str
    font_size: float
    color: Color
    is_bold: bool = False
    is_italic: bool = False
    is_underline: bool = False
    is_strikethrough: bool = False
    baseline_offset: float = 0.0
    preformatted: bool = False


def _append_run(runs: List[TextRun], text: str, style: _InlineStyle) -> None:
    if not text:
        return
    if runs:
        prev = runs[-1]
        if (
            prev.font_name == style.font_name
            and abs(prev.font_size - style.font_size) < 1e-6
            and prev.color == style.color
            and prev.is_bold == style.is_bold
            and prev.is_italic == style.is_italic
            and prev.is_underline == style.is_underline
            and prev.is_strikethrough == style.is_strikethrough
            and abs(prev.baseline_offset - style.baseline_offset) < 1e-6
        ):
            prev.text += text
            return
    runs.append(
        TextRun(
            text=text,
            font_name=style.font_name,
            font_size=max(1.0, style.font_size),
            color=style.color,
            is_bold=style.is_bold,
            is_italic=style.is_italic,
            is_underline=style.is_underline,
            is_strikethrough=style.is_strikethrough,
            baseline_offset=style.baseline_offset,
        )
    )


def _normalize_paragraph_runs(runs: List[TextRun], *, preformatted: bool) -> List[TextRun]:
    if not runs:
        return []
    if preformatted:
        return [r for r in runs if r.text]

    cleaned: List[TextRun] = []
    for run in runs:
        if not run.text:
            continue
        cleaned.append(replace(run))

    if not cleaned:
        return []

    # Trim leading spaces at start of paragraph
    while cleaned:
        cleaned[0].text = cleaned[0].text.lstrip(" ")
        if cleaned[0].text:
            break
        cleaned.pop(0)

    # Trim trailing spaces at end of paragraph
    while cleaned:
        cleaned[-1].text = cleaned[-1].text.rstrip(" ")
        if cleaned[-1].text:
            break
        cleaned.pop()

    # Trim single spaces adjacent to explicit line breaks (\n)
    for idx in range(len(cleaned)):
        txt = cleaned[idx].text
        if "\n" in txt:
            txt = re.sub(r" *\n *", "\n", txt)
            cleaned[idx].text = txt
        if idx > 0 and cleaned[idx - 1].text.endswith("\n"):
            cleaned[idx].text = cleaned[idx].text.lstrip(" ")
        if idx + 1 < len(cleaned) and cleaned[idx + 1].text.startswith("\n"):
            cleaned[idx].text = cleaned[idx].text.rstrip(" ")

    return [r for r in cleaned if r.text]


class _HtmlToIrConverter:
    def __init__(
        self,
        *,
        base_dir: Optional[pathlib.Path],
        page_width: float,
        page_height: float,
        margin: float,
        base_font: str,
        mono_font: str,
        base_font_size: float,
    ) -> None:
        self.base_dir = base_dir
        self.base_font = base_font
        self.mono_font = mono_font
        self.base_font_size = max(1.0, base_font_size)
        self.layout = _PageLayoutBuilder(
            page_width=page_width,
            page_height=page_height,
            margin=margin,
        )
        self.metadata: Dict[str, str] = {}
        self._seen_page_container = False

    def _default_style(self) -> _InlineStyle:
        return _InlineStyle(
            font_name=self.base_font,
            font_size=self.base_font_size,
            color=_DEFAULT_COLOR,
        )

    def _apply_css_text_style(
        self,
        base: _InlineStyle,
        style: Dict[str, str],
    ) -> _InlineStyle:
        res = replace(base)
        color = _parse_css_color(style.get("color"))
        if color is not None:
            res.color = color

        ff = style.get("font-family")
        if ff:
            parsed_ff = _parse_css_font_family(ff, self.base_font, self.mono_font)
            if parsed_ff:
                res.font_name = parsed_ff

        fs = style.get("font-size")
        if fs:
            parsed_fs = _parse_css_length_pt(fs, ref_font_size=base.font_size, default_unit="px")
            if parsed_fs is not None and parsed_fs > 0.0:
                res.font_size = max(1.0, parsed_fs)

        fw = style.get("font-weight", "").strip().lower()
        if fw:
            if fw in ("bold", "bolder"):
                res.is_bold = True
            elif fw in ("normal", "lighter"):
                res.is_bold = False
            else:
                try:
                    res.is_bold = int(fw) >= 600
                except ValueError:
                    pass

        fst = style.get("font-style", "").strip().lower()
        if fst in ("italic", "oblique"):
            res.is_italic = True
        elif fst == "normal":
            res.is_italic = False

        td = style.get("text-decoration", "") or style.get("text-decoration-line", "")
        if td:
            td_low = td.strip().lower()
            if td_low == "none":
                res.is_underline = False
                res.is_strikethrough = False
            else:
                if "underline" in td_low:
                    res.is_underline = True
                if "line-through" in td_low:
                    res.is_strikethrough = True

        va = style.get("vertical-align", "").strip().lower()
        if va == "super":
            res.baseline_offset = res.font_size * 0.35
        elif va == "sub":
            res.baseline_offset = -res.font_size * 0.25

        return res

    def _extract_metadata(self, doc: _HtmlNode) -> None:
        head = _find_first(doc, "head")
        search_root = head if head is not None else doc
        title_node = _find_first(search_root, "title")
        if title_node is not None:
            title_text = _WS_COLLAPSE_RE.sub(" ", _node_plain_text(title_node)).strip()
            if title_text:
                self.metadata["Title"] = title_text

        for child in search_root.children:
            if child.tag != "meta":
                continue
            name = child.attrs.get("name", "").strip().lower()
            content = child.attrs.get("content", "").strip()
            mapped = _META_KEY_MAP.get(name)
            if mapped and content and mapped not in self.metadata:
                self.metadata[mapped] = content

    def _build_image_block(
        self,
        node: _HtmlNode,
        content_width: float,
    ) -> Optional[ImageBlock]:
        if node.tag == "svg":
            svg_str = _serialize_svg_node(node, is_root=True)
            svg_bytes = svg_str.encode("utf-8")
            svg_w_pt, svg_h_pt = _svg_dimensions_pt(node, content_width)
            if svg_w_pt > content_width and svg_w_pt > 0.0:
                scale = content_width / svg_w_pt
                svg_w_pt *= scale
                svg_h_pt *= scale
            alt = node.attrs.get("aria-label", "") or node.attrs.get("title", "")
            return ImageBlock(
                image_bytes=svg_bytes,
                bbox=BoundingBox(0.0, 0.0, max(1.0, svg_w_pt), max(1.0, svg_h_pt)),
                alt_text=alt,
                format="svg",
            )

        src = node.attrs.get("src", "")
        loaded = _load_html_image(src, self.base_dir)
        if loaded is None:
            return None
        raw_bytes, fmt, pw, ph = loaded
        style = _parse_inline_style(node.attrs.get("style", ""))
        w_pt = _parse_css_length_pt(style.get("width") or node.attrs.get("width"), default_unit="px")
        h_pt = _parse_css_length_pt(style.get("height") or node.attrs.get("height"), default_unit="px")

        if (w_pt is None or w_pt <= 0.0) and (h_pt is None or h_pt <= 0.0):
            if pw is not None and ph is not None and pw > 0 and ph > 0:
                w_pt = float(pw) * 0.75
                h_pt = float(ph) * 0.75
            else:
                w_pt = min(240.0, content_width)
                h_pt = 160.0
        elif w_pt is not None and w_pt > 0.0 and (h_pt is None or h_pt <= 0.0):
            if pw and ph:
                h_pt = w_pt * (float(ph) / float(pw))
            else:
                h_pt = w_pt * 0.75
        elif h_pt is not None and h_pt > 0.0 and (w_pt is None or w_pt <= 0.0):
            if pw and ph:
                w_pt = h_pt * (float(pw) / float(ph))
            else:
                w_pt = h_pt * 1.33

        eff_w = max(1.0, w_pt if w_pt is not None else 120.0)
        eff_h = max(1.0, h_pt if h_pt is not None else 80.0)
        if eff_w > content_width and eff_w > 0.0:
            scale = content_width / eff_w
            eff_w *= scale
            eff_h *= scale

        alt = node.attrs.get("alt", "").strip()
        return ImageBlock(
            image_bytes=raw_bytes,
            bbox=BoundingBox(0.0, 0.0, eff_w, eff_h),
            alt_text=alt,
            format=fmt,
            pixel_width=pw,
            pixel_height=ph,
        )

    def _collect_inline_items(
        self,
        nodes: Sequence[_HtmlNode],
        base_style: _InlineStyle,
        content_width: float,
    ) -> List[Union[TextRun, ImageBlock]]:
        """Walk inline DOM nodes, producing alternating TextRuns and ImageBlocks."""
        items: List[Union[TextRun, ImageBlock]] = []
        run_buf: List[TextRun] = []

        def _flush_runs() -> None:
            if run_buf:
                items.extend(run_buf)
                run_buf.clear()

        def _walk(node: _HtmlNode, style: _InlineStyle) -> None:
            if node.tag == "#comment":
                return
            if node.tag == "#text":
                txt = node.text if style.preformatted else _WS_COLLAPSE_RE.sub(" ", node.text)
                if txt:
                    _append_run(run_buf, txt, style)
                return
            if node.tag in _SKIP_TAGS:
                return

            css = _parse_inline_style(node.attrs.get("style", ""))
            if _is_hidden_node(node, css):
                return

            if node.tag == "br":
                _append_run(run_buf, "\n", style)
                return
            if node.tag in ("img", "svg"):
                img = self._build_image_block(node, content_width)
                if img is not None:
                    _flush_runs()
                    items.append(img)
                return

            next_style = replace(style)
            tag = node.tag
            if tag in ("strong", "b"):
                next_style.is_bold = True
            elif tag in ("em", "i", "cite", "var", "dfn"):
                next_style.is_italic = True
            elif tag in ("u", "ins"):
                next_style.is_underline = True
            elif tag in ("s", "strike", "del"):
                next_style.is_strikethrough = True
            elif tag in ("code", "kbd", "samp", "tt"):
                next_style.font_name = self.mono_font
                next_style.font_size = max(8.5, self.base_font_size - 1.0)
                next_style.color = _CODE_COLOR
            elif tag == "a" and node.attrs.get("href"):
                next_style.color = _LINK_COLOR
                next_style.is_underline = True
            elif tag == "sup":
                next_style.baseline_offset = style.font_size * 0.35
                next_style.font_size = max(7.0, style.font_size * 0.78)
            elif tag == "sub":
                next_style.baseline_offset = -style.font_size * 0.25
                next_style.font_size = max(7.0, style.font_size * 0.78)
            elif tag == "small":
                next_style.font_size = max(7.0, style.font_size * 0.85)
            elif tag == "big":
                next_style.font_size = style.font_size * 1.15
            elif tag == "font":
                f_color = _parse_css_color(node.attrs.get("color"))
                if f_color is not None:
                    next_style.color = f_color
                f_face = node.attrs.get("face")
                if f_face:
                    parsed_face = _parse_css_font_family(f_face, self.base_font, self.mono_font)
                    if parsed_face:
                        next_style.font_name = parsed_face
                f_size = node.attrs.get("size", "").strip()
                if f_size:
                    try:
                        sz_idx = max(1, min(7, int(f_size)))
                        next_style.font_size = _LEGACY_FONT_SIZE_PT[sz_idx]
                    except ValueError:
                        pass

            next_style = self._apply_css_text_style(next_style, css)

            if tag == "q":
                _append_run(run_buf, "\u201c", next_style)
                for ch in node.children:
                    _walk(ch, next_style)
                _append_run(run_buf, "\u201d", next_style)
                return

            for ch in node.children:
                _walk(ch, next_style)

        for n in nodes:
            _walk(n, base_style)
        _flush_runs()
        return items

    def _items_to_blocks(
        self,
        nodes: Sequence[_HtmlNode],
        base_style: _InlineStyle,
        content_width: float,
        *,
        alignment: Alignment = Alignment.LEFT,
        heading_level: Optional[HeadingLevel] = None,
        indent_left: float = 0.0,
        space_before: float = 0.0,
        space_after: float = 4.0,
        list_marker: Optional[str] = None,
        list_level: int = 0,
    ) -> List[BlockNode]:
        raw_items = self._collect_inline_items(nodes, base_style, content_width)
        blocks: List[BlockNode] = []
        run_acc: List[TextRun] = []
        marker_used = False

        def _flush_para() -> None:
            nonlocal marker_used
            norm = _normalize_paragraph_runs(run_acc, preformatted=base_style.preformatted)
            run_acc.clear()
            if norm or (list_marker and not marker_used):
                blocks.append(
                    Paragraph(
                        runs=norm,
                        alignment=alignment,
                        heading_level=heading_level,
                        line_spacing=_DEFAULT_LINE_SPACING,
                        space_before=space_before,
                        space_after=space_after,
                        indent_left=indent_left,
                        list_marker=list_marker if not marker_used else None,
                        list_level=list_level if not marker_used else 0,
                    )
                )
                marker_used = True

        for item in raw_items:
            if isinstance(item, TextRun):
                run_acc.append(item)
            else:
                _flush_para()
                blocks.append(item)
        _flush_para()
        return blocks

    def _emit_blocks(
        self,
        blocks: Sequence[BlockNode],
        content_width: float,
        *,
        gap_after: float = 4.0,
    ) -> None:
        for blk in blocks:
            if isinstance(blk, Paragraph):
                self.layout.add_block(
                    blk,
                    _estimate_paragraph_height(blk, content_width),
                    space_before=blk.space_before,
                    gap_after=max(gap_after, blk.space_after),
                )
            elif isinstance(blk, ImageBlock):
                self.layout.add_block(blk, max(1.0, blk.bbox.height), gap_after=6.0)
            elif isinstance(blk, Table):
                self.layout.add_block(
                    blk,
                    _estimate_table_height(blk, content_width),
                    space_before=4.0,
                    gap_after=8.0,
                )
            elif isinstance(blk, VectorBlock):
                self.layout.add_block(blk, max(1.0, blk.bbox.height), gap_after=6.0)

    def _is_page_container(self, node: _HtmlNode) -> bool:
        classes = _class_tokens(node)
        if node.tag == "article" and "page-flow" in classes:
            return True
        if node.tag == "section" and "document-page" in classes:
            return True
        return False

    def _is_marginal_region(self, node: _HtmlNode) -> Optional[bool]:
        classes = _class_tokens(node)
        role = node.attrs.get("role", "").strip().lower()
        if node.tag == "header" and ("page-header" in classes or role == "doc-pageheader"):
            return False
        if node.tag == "footer" and ("page-footer" in classes or role == "doc-pagefooter"):
            return True
        return None

    def _extract_hf_paragraphs(
        self,
        node: _HtmlNode,
        base_style: _InlineStyle,
    ) -> List[Paragraph]:
        collected = self._collect_blocks_from_children(
            node.children,
            base_style=base_style,
            content_width=self.layout.content_width,
            quote_depth=0,
            list_level=0,
        )
        return [b for b in collected if isinstance(b, Paragraph) and b.runs]

    def _collect_table_rows(
        self,
        table_node: _HtmlNode,
    ) -> Tuple[Optional[_HtmlNode], List[float], List[Tuple[_HtmlNode, bool]]]:
        caption: Optional[_HtmlNode] = None
        col_widths_raw: List[float] = []
        row_specs: List[Tuple[_HtmlNode, bool]] = []
        head_rows: List[Tuple[_HtmlNode, bool]] = []
        body_rows: List[Tuple[_HtmlNode, bool]] = []
        foot_rows: List[Tuple[_HtmlNode, bool]] = []

        for child in table_node.children:
            if child.tag == "caption" and caption is None:
                caption = child
            elif child.tag == "colgroup":
                for col in child.children:
                    if col.tag == "col":
                        c_style = _parse_inline_style(col.attrs.get("style", ""))
                        w_pt = _parse_css_length_pt(
                            c_style.get("width") or col.attrs.get("width"),
                            default_unit="px",
                        )
                        col_widths_raw.append(w_pt if (w_pt is not None and w_pt > 0.0) else 0.0)
            elif child.tag == "col":
                c_style = _parse_inline_style(child.attrs.get("style", ""))
                w_pt = _parse_css_length_pt(
                    c_style.get("width") or child.attrs.get("width"),
                    default_unit="px",
                )
                col_widths_raw.append(w_pt if (w_pt is not None and w_pt > 0.0) else 0.0)
            elif child.tag == "thead":
                for tr in child.children:
                    if tr.tag == "tr":
                        head_rows.append((tr, True))
            elif child.tag == "tbody":
                for tr in child.children:
                    if tr.tag == "tr":
                        body_rows.append((tr, False))
            elif child.tag == "tfoot":
                for tr in child.children:
                    if tr.tag == "tr":
                        foot_rows.append((tr, False))
            elif child.tag == "tr":
                body_rows.append((child, False))

        row_specs.extend(head_rows)
        row_specs.extend(body_rows)
        row_specs.extend(foot_rows)
        return caption, col_widths_raw, row_specs

    def _build_table(
        self,
        table_node: _HtmlNode,
        base_style: _InlineStyle,
        content_width: float,
    ) -> Tuple[Optional[Paragraph], Optional[Table]]:
        caption_node, col_hints, row_specs = self._collect_table_rows(table_node)
        caption_para: Optional[Paragraph] = None
        if caption_node is not None:
            cap_style = replace(base_style, is_bold=True)
            cap_blocks = self._items_to_blocks(
                caption_node.children,
                cap_style,
                content_width,
                alignment=Alignment.CENTER,
                space_before=4.0,
                space_after=2.0,
            )
            for cb in cap_blocks:
                if isinstance(cb, Paragraph):
                    caption_para = cb
                    break

        if not row_specs:
            return caption_para, None

        table_style = _parse_inline_style(table_node.attrs.get("style", ""))
        table_align = _parse_alignment(table_node, table_style) or Alignment.CENTER
        default_border: Optional[Border] = None
        if "border" in table_style:
            default_border = _parse_css_border(table_style["border"])
        elif table_node.attrs.get("border", "").strip() not in ("", "0"):
            default_border = Border(style="solid", width=0.75, color=_DEFAULT_COLOR)

        rows: List[TableRow] = []
        occupied: Set[Tuple[int, int]] = set()
        max_cols = len(col_hints)
        inferred_widths: Dict[int, float] = {}

        for r_idx, (tr_node, in_thead) in enumerate(row_specs):
            tr_style = _parse_inline_style(tr_node.attrs.get("style", ""))
            if _is_hidden_node(tr_node, tr_style):
                continue
            cell_nodes = [ch for ch in tr_node.children if ch.tag in ("td", "th")]
            if not cell_nodes:
                continue

            is_header = in_thead or all(c.tag == "th" for c in cell_nodes)
            row_cells: List[TableCell] = []
            c_idx = 0
            for c_node in cell_nodes:
                while (r_idx, c_idx) in occupied:
                    c_idx += 1

                c_style = _parse_inline_style(c_node.attrs.get("style", ""))
                try:
                    col_span = max(1, int(c_node.attrs.get("colspan", "1")))
                except ValueError:
                    col_span = 1
                try:
                    row_span = max(1, int(c_node.attrs.get("rowspan", "1")))
                except ValueError:
                    row_span = 1

                for dr in range(row_span):
                    for dc in range(col_span):
                        occupied.add((r_idx + dr, c_idx + dc))

                bg_color = _parse_css_color(c_style.get("background-color") or c_style.get("background") or c_node.attrs.get("bgcolor"))
                if bg_color is None and is_header:
                    bg_color = _TABLE_HEADER_BG

                borders: Dict[str, Border] = {}
                if default_border is not None:
                    borders = {
                        "top": default_border,
                        "bottom": default_border,
                        "left": default_border,
                        "right": default_border,
                    }
                all_b = c_style.get("border")
                if all_b:
                    parsed_b = _parse_css_border(all_b)
                    if parsed_b is not None:
                        for side in ("top", "bottom", "left", "right"):
                            borders[side] = parsed_b
                for side in ("top", "bottom", "left", "right"):
                    sb = c_style.get(f"border-{side}")
                    if sb:
                        parsed_sb = _parse_css_border(sb)
                        if parsed_sb is not None:
                            borders[side] = parsed_sb

                cell_w = _parse_css_length_pt(
                    c_style.get("width") or c_node.attrs.get("width"),
                    default_unit="px",
                )
                eff_cell_w = cell_w if (cell_w is not None and cell_w > 0.0) else 0.0
                if eff_cell_w > 0.0 and col_span == 1 and c_idx not in inferred_widths:
                    inferred_widths[c_idx] = eff_cell_w

                cell_align = _parse_alignment(c_node, c_style) or (
                    Alignment.LEFT if c_node.tag == "td" else Alignment.CENTER
                )
                cell_base_style = replace(
                    base_style,
                    font_size=max(8.5, base_style.font_size - 0.5),
                    is_bold=(True if c_node.tag == "th" else base_style.is_bold),
                )
                cell_base_style = self._apply_css_text_style(cell_base_style, c_style)

                est_inner_w = max(24.0, (eff_cell_w if eff_cell_w > 0.0 else content_width / max(1, len(cell_nodes))) - 8.0)
                cell_content = self._collect_blocks_from_children(
                    c_node.children,
                    base_style=cell_base_style,
                    content_width=est_inner_w,
                    default_alignment=cell_align,
                    quote_depth=0,
                    list_level=0,
                )

                row_cells.append(
                    TableCell(
                        content=cell_content,
                        col_span=col_span,
                        row_span=row_span,
                        width=eff_cell_w,
                        background_color=bg_color,
                        borders=borders,
                    )
                )
                c_idx += col_span
                max_cols = max(max_cols, c_idx)

            rows.append(TableRow(cells=row_cells, is_header=is_header))

        if not rows or max_cols <= 0:
            return caption_para, None

        col_widths: List[float] = []
        default_col_w = content_width / max(1, max_cols)
        for idx in range(max_cols):
            hint = col_hints[idx] if idx < len(col_hints) else 0.0
            if hint > 0.0:
                col_widths.append(hint)
            elif idx in inferred_widths:
                col_widths.append(inferred_widths[idx])
            else:
                col_widths.append(default_col_w)

        total_w = sum(col_widths)
        if total_w > 0.0 and total_w > content_width * 1.05:
            scale = content_width / total_w
            col_widths = [w * scale for w in col_widths]

        # Backfill missing cell widths from resolved col_widths
        occ_fill: Set[Tuple[int, int]] = set()
        for r_idx, row in enumerate(rows):
            c_idx = 0
            for cell in row.cells:
                while (r_idx, c_idx) in occ_fill:
                    c_idx += 1
                if cell.width <= 0.0:
                    cell.width = sum(col_widths[c_idx : c_idx + cell.col_span])
                for dr in range(cell.row_span):
                    for dc in range(cell.col_span):
                        occ_fill.add((r_idx + dr, c_idx + dc))
                c_idx += cell.col_span

        return caption_para, Table(rows=rows, col_widths=col_widths, alignment=table_align)

    def _collect_list_blocks(
        self,
        list_node: _HtmlNode,
        base_style: _InlineStyle,
        content_width: float,
        *,
        quote_depth: int,
        list_level: int,
    ) -> List[BlockNode]:
        is_ordered = list_node.tag == "ol"
        list_type = list_node.attrs.get("type", "1").strip() or "1"
        try:
            counter = int(list_node.attrs.get("start", "1"))
        except ValueError:
            counter = 1

        blocks: List[BlockNode] = []
        indent_left = 24.0 * quote_depth + 18.0 * (list_level + 1)

        for child in list_node.children:
            if child.tag != "li":
                continue
            li_style = _parse_inline_style(child.attrs.get("style", ""))
            if _is_hidden_node(child, li_style):
                continue

            if is_ordered:
                val_attr = child.attrs.get("value")
                if val_attr:
                    try:
                        counter = int(val_attr)
                    except ValueError:
                        pass
                marker = _format_ordered_marker(counter, list_type)
                counter += 1
            else:
                marker = _bullet_marker_for_level(list_level)

            eff_style = self._apply_css_text_style(base_style, li_style)
            inline_buf: List[_HtmlNode] = []
            marker_emitted = False

            def _flush_li_inline() -> None:
                nonlocal marker_emitted
                if not inline_buf:
                    return
                li_blocks = self._items_to_blocks(
                    inline_buf,
                    eff_style,
                    content_width,
                    indent_left=indent_left,
                    space_after=2.0,
                    list_marker=marker if not marker_emitted else None,
                    list_level=list_level if not marker_emitted else 0,
                )
                inline_buf.clear()
                if li_blocks:
                    blocks.extend(li_blocks)
                    marker_emitted = True

            for li_child in child.children:
                if li_child.tag in ("ul", "ol"):
                    _flush_li_inline()
                    blocks.extend(
                        self._collect_list_blocks(
                            li_child,
                            base_style,
                            content_width,
                            quote_depth=quote_depth,
                            list_level=list_level + 1,
                        )
                    )
                elif li_child.tag in ("p", "div", "blockquote", "pre", "table", "hr", "dl"):
                    _flush_li_inline()
                    sub = self._collect_blocks_from_children(
                        [li_child],
                        base_style=eff_style,
                        content_width=content_width,
                        quote_depth=quote_depth,
                        list_level=list_level,
                    )
                    for sb in sub:
                        if isinstance(sb, Paragraph) and not marker_emitted:
                            sb.list_marker = marker
                            sb.list_level = list_level
                            sb.indent_left = max(sb.indent_left, indent_left)
                            marker_emitted = True
                        blocks.append(sb)
                else:
                    inline_buf.append(li_child)
            _flush_li_inline()

        return blocks

    def _collect_blocks_from_children(
        self,
        children: Sequence[_HtmlNode],
        *,
        base_style: _InlineStyle,
        content_width: float,
        default_alignment: Alignment = Alignment.LEFT,
        quote_depth: int = 0,
        list_level: int = 0,
    ) -> List[BlockNode]:
        """Collect BlockNodes without mutating layout pages (used for cells, headers, lists)."""
        blocks: List[BlockNode] = []
        inline_buf: List[_HtmlNode] = []
        base_indent = 24.0 * quote_depth

        def _flush_inline() -> None:
            if not inline_buf:
                return
            blocks.extend(
                self._items_to_blocks(
                    inline_buf,
                    base_style,
                    content_width,
                    alignment=default_alignment,
                    indent_left=base_indent,
                )
            )
            inline_buf.clear()

        for node in children:
            if node.tag == "#comment":
                continue
            if node.tag == "#text":
                inline_buf.append(node)
                continue
            if node.tag in _SKIP_TAGS:
                continue
            style = _parse_inline_style(node.attrs.get("style", ""))
            if _is_hidden_node(node, style):
                continue

            tag = node.tag
            if tag in _INLINE_TAGS or tag in ("br", "img", "svg"):
                inline_buf.append(node)
                continue

            _flush_inline()

            if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                lvl = int(tag[1])
                h_style = replace(
                    base_style,
                    font_size=_HEADING_SIZES[lvl],
                    is_bold=True,
                )
                h_style = self._apply_css_text_style(h_style, style)
                align = _parse_alignment(node, style) or default_alignment
                blocks.extend(
                    self._items_to_blocks(
                        node.children,
                        h_style,
                        content_width,
                        alignment=align,
                        heading_level=_HEADING_LEVELS[lvl],
                        indent_left=base_indent,
                        space_before=10.0 if lvl <= 2 else 6.0,
                        space_after=4.0,
                    )
                )
            elif tag == "p":
                p_style = self._apply_css_text_style(base_style, style)
                align = _parse_alignment(node, style) or default_alignment
                blocks.extend(
                    self._items_to_blocks(
                        node.children,
                        p_style,
                        content_width,
                        alignment=align,
                        indent_left=base_indent,
                        space_after=4.0,
                    )
                )
            elif tag == "pre":
                pre_style = replace(
                    base_style,
                    font_name=self.mono_font,
                    font_size=max(8.5, self.base_font_size - 1.5),
                    color=_CODE_COLOR,
                    preformatted=True,
                )
                pre_style = self._apply_css_text_style(pre_style, style)
                blocks.extend(
                    self._items_to_blocks(
                        node.children,
                        pre_style,
                        content_width,
                        indent_left=base_indent + 12.0,
                        space_before=4.0,
                        space_after=6.0,
                    )
                )
            elif tag == "blockquote":
                bq_style = replace(base_style, color=_QUOTE_COLOR, is_italic=True)
                bq_style = self._apply_css_text_style(bq_style, style)
                blocks.extend(
                    self._collect_blocks_from_children(
                        node.children,
                        base_style=bq_style,
                        content_width=content_width,
                        default_alignment=default_alignment,
                        quote_depth=quote_depth + 1,
                        list_level=list_level,
                    )
                )
            elif tag in ("ul", "ol"):
                blocks.extend(
                    self._collect_list_blocks(
                        node,
                        base_style,
                        content_width,
                        quote_depth=quote_depth,
                        list_level=list_level,
                    )
                )
            elif tag == "dl":
                for dl_ch in node.children:
                    if dl_ch.tag == "dt":
                        dt_style = replace(base_style, is_bold=True)
                        blocks.extend(
                            self._items_to_blocks(
                                dl_ch.children,
                                dt_style,
                                content_width,
                                indent_left=base_indent,
                                space_before=4.0,
                                space_after=1.0,
                            )
                        )
                    elif dl_ch.tag == "dd":
                        blocks.extend(
                            self._items_to_blocks(
                                dl_ch.children,
                                base_style,
                                content_width,
                                indent_left=base_indent + 24.0,
                                space_after=3.0,
                            )
                        )
            elif tag == "hr":
                blocks.append(
                    VectorBlock(
                        svg_path="M 0.0 4.0 L 100.0 4.0",
                        bbox=BoundingBox(0.0, 0.0, 100.0, 8.0),
                        stroke_color=_DIVIDER_COLOR,
                        stroke_width=1.0,
                    )
                )
            elif tag == "table":
                cap, tbl = self._build_table(node, base_style, content_width)
                if cap is not None:
                    blocks.append(cap)
                if tbl is not None:
                    blocks.append(tbl)
            elif tag in _CONTAINER_TAGS:
                c_style = self._apply_css_text_style(base_style, style)
                c_align = _parse_alignment(node, style) or default_alignment
                blocks.extend(
                    self._collect_blocks_from_children(
                        node.children,
                        base_style=c_style,
                        content_width=content_width,
                        default_alignment=c_align,
                        quote_depth=quote_depth,
                        list_level=list_level,
                    )
                )
            else:
                blocks.extend(
                    self._collect_blocks_from_children(
                        node.children,
                        base_style=base_style,
                        content_width=content_width,
                        default_alignment=default_alignment,
                        quote_depth=quote_depth,
                        list_level=list_level,
                    )
                )

        _flush_inline()
        return blocks

    def _walk_flow(self, children: Sequence[_HtmlNode], base_style: _InlineStyle) -> None:
        inline_buf: List[_HtmlNode] = []

        def _flush_inline() -> None:
            if not inline_buf:
                return
            blks = self._items_to_blocks(
                inline_buf,
                base_style,
                self.layout.content_width,
            )
            inline_buf.clear()
            self._emit_blocks(blks, self.layout.content_width, gap_after=4.0)

        for node in children:
            if node.tag == "#comment":
                if _PAGEBREAK_COMMENT_RE.match(node.text):
                    _flush_inline()
                    self.layout.page_break()
                continue
            if node.tag == "#text":
                inline_buf.append(node)
                continue
            if node.tag in _SKIP_TAGS:
                continue

            style = _parse_inline_style(node.attrs.get("style", ""))
            if _is_hidden_node(node, style):
                continue

            if node.tag in _INLINE_TAGS or node.tag in ("br", "img", "svg"):
                inline_buf.append(node)
                continue

            _flush_inline()

            if _has_page_break_before(style):
                self.layout.page_break()

            if self._is_page_container(node):
                if self._seen_page_container:
                    self.layout.page_break()
                self._seen_page_container = True
                self._walk_flow(node.children, self._apply_css_text_style(base_style, style))
            else:
                marginal = self._is_marginal_region(node)
                if marginal is not None:
                    paras = self._extract_hf_paragraphs(node, base_style)
                    if paras:
                        hf = PageHeaderFooter(content=paras, is_footer=marginal)
                        if marginal:
                            self.layout.current_page.footer = hf
                        else:
                            self.layout.current_page.header = hf
                elif node.tag in _CONTAINER_TAGS:
                    self._walk_flow(node.children, self._apply_css_text_style(base_style, style))
                else:
                    blks = self._collect_blocks_from_children(
                        [node],
                        base_style=base_style,
                        content_width=self.layout.content_width,
                    )
                    self._emit_blocks(blks, self.layout.content_width, gap_after=5.0)

            if _has_page_break_after(style):
                self.layout.page_break()

        _flush_inline()

    def convert(self, doc: _HtmlNode) -> DocumentIR:
        self._extract_metadata(doc)
        body = _find_first(doc, "body")
        root_children = body.children if body is not None else doc.children
        self._walk_flow(root_children, self._default_style())

        doc_ir = DocumentIR(pages=self.layout.pages, metadata=self.metadata)
        validate_document_ir(doc_ir)
        return doc_ir


# ==============================================================================
# Public Entrypoint
# ==============================================================================


def html_to_document_ir(
    source: HtmlSource,
    *,
    base_dir: Optional[Union[str, pathlib.Path]] = None,
    page_width: float = _DEFAULT_PAGE_WIDTH,
    page_height: float = _DEFAULT_PAGE_HEIGHT,
    margin: float = _DEFAULT_MARGIN,
    base_font: str = _DEFAULT_FONT_NAME,
    mono_font: str = _DEFAULT_MONO_FONT,
    base_font_size: float = _DEFAULT_FONT_SIZE,
) -> DocumentIR:
    """Parse an HTML5 document into a validated DocumentIR hierarchy.

    Args:
        source: HTML string, file path, Path, bytes, bytearray, memoryview, ByteReader, or DocumentIR.
        base_dir: Base directory for resolving relative local image paths.
        page_width: Target page width in points (default US Letter 612.0).
        page_height: Target page height in points (default US Letter 792.0).
        margin: Uniform page margin in points (default 72.0).
        base_font: Default proportional font family name.
        mono_font: Default monospace font family name for code/pre elements.
        base_font_size: Default body font size in points.

    Returns:
        Validated DocumentIR instance ready for any registered emitter.

    Raises:
        TypeError: If source has an unsupported type.
    """
    if isinstance(source, DocumentIR):
        return source
    html_text, eff_base_dir = _resolve_html_source(source, base_dir)
    dom = _parse_html_dom(html_text)
    converter = _HtmlToIrConverter(
        base_dir=eff_base_dir,
        page_width=page_width,
        page_height=page_height,
        margin=margin,
        base_font=base_font,
        mono_font=mono_font,
        base_font_size=base_font_size,
    )
    return converter.convert(dom)


__all__ = [
    "html_to_document_ir",
]
