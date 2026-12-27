"""Pure-Python CommonMark + GFM Markdown-to-DocumentIR parser.

Converts Markdown text, files, or UTF-8 bytes into a validated DocumentIR hierarchy
with computed spatial BoundingBox geometry, pagination, and rich styling so Markdown
can be converted directly into DOCX, ODT, HTML, PPTX, ODP, EPUB, RTF, Typst, LaTeX,
SVG, CSV, XLSX, JSON AST, and plaintext.
"""

from __future__ import annotations

import base64
import binascii
import pathlib
import re
import struct
from typing import Dict, List, Optional, Tuple, Union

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
    Paragraph,
    Table,
    TableCell,
    TableRow,
    TextRun,
    VectorBlock,
    detect_image_format,
)
from anyconvert.ir.validator import validate_document_ir
from anyconvert.typography.cjk import should_insert_space
from anyconvert.utils.png import parse_png
from anyconvert.utils.webp import parse_webp_info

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

_LINK_COLOR = Color(5, 99, 193)
_CODE_COLOR = Color(36, 41, 46)
_QUOTE_COLOR = Color(90, 96, 105)
_DIVIDER_COLOR = Color(200, 204, 210)
_TABLE_HEADER_BG = Color(240, 243, 247)

_ATX_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+[ \t]*)?$")
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)$")
_HR_RE = re.compile(r"^ {0,3}(?:(\*[ \t]*){3,}|(-[ \t]*){3,}|(_[ \t]*){3,})$")
_PAGEBREAK_RE = re.compile(r"^ {0,3}<!--\s*pagebreak\s*-->[ \t]*$", re.IGNORECASE)
_IMAGE_LINE_RE = re.compile(
    r"""^!\[(?P<alt>[^\]]*)\]\((?P<target><[^>]+>|[^)\s]+)(?:[ \t]+["'][^"']*["'])?\)[ \t]*$"""
)
_BLOCKQUOTE_RE = re.compile(r"^ {0,3}((?:>[ \t]?)+)(.*)$")
_TASK_ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)[-*+][ \t]+\[(?P<mark>[ xX])\][ \t]+(?P<text>.*)$")
_UL_ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>[-*+])[ \t]+(?P<text>.*)$")
_OL_ITEM_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>\d+[.)])[ \t]+(?P<text>.*)$")
_TABLE_DELIM_CELL_RE = re.compile(r"^:?-{1,}:?$")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_DATA_URI_RE = re.compile(r"^data:image/[^;,]+;base64,(?P<data>.+)$", re.IGNORECASE | re.DOTALL)
_AUTOLINK_RE = re.compile(r"<((?:https?://|mailto:)[^>\s]+)>")
_LINK_RE = re.compile(r"""\[(?P<label>(?:\\.|[^\]\\])+)\]\((?P<url><[^>]+>|[^)\s]+)(?:[ \t]+["'][^"']*["'])?\)""")
_ESCAPABLE_CHARS = frozenset("\\`*_{}[]()#+-.!|~<>")

_FRONTMATTER_KEY_MAP: Dict[str, str] = {
    "title": "Title",
    "author": "Author",
    "description": "Subject",
    "subject": "Subject",
    "keywords": "Keywords",
    "date": "CreationDate",
    "lastmod": "ModDate",
    "creator": "Creator",
    "producer": "Producer",
}


# ==============================================================================
# Frontmatter & Image Helpers
# ==============================================================================


def _extract_yaml_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """Extract leading YAML frontmatter metadata if present and return (metadata, body)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text

    end_idx: Optional[int] = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    metadata: Dict[str, str] = {}
    for raw_line in lines[1:end_idx]:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        clean_key = key.strip().lower()
        clean_val = val.strip()
        if (
            len(clean_val) >= 2
            and clean_val[0] == clean_val[-1]
            and clean_val[0] in ('"', "'")
        ):
            clean_val = clean_val[1:-1]
        elif clean_val.startswith("[") and clean_val.endswith("]"):
            items = [
                it.strip().strip("\"'") for it in clean_val[1:-1].split(",") if it.strip()
            ]
            clean_val = ", ".join(items)
        mapped_key = _FRONTMATTER_KEY_MAP.get(clean_key, key.strip())
        if clean_val:
            metadata[mapped_key] = clean_val

    body = "\n".join(lines[end_idx + 1 :])
    return metadata, body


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


def _load_markdown_image(
    target: str,
    base_dir: Optional[pathlib.Path],
) -> Optional[Tuple[bytes, str, Optional[int], Optional[int]]]:
    """Load image bytes from a Base64 Data URI or local file path."""
    cleaned = target.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        cleaned = cleaned[1:-1].strip()

    raw: Optional[bytes] = None
    data_match = _DATA_URI_RE.match(cleaned)
    if data_match:
        b64_payload = re.sub(r"\s+", "", data_match.group("data"))
        try:
            raw = base64.b64decode(b64_payload, validate=False)
        except (binascii.Error, ValueError):
            return None
    elif not cleaned.lower().startswith(("http://", "https://", "ftp://")):
        candidate = pathlib.Path(cleaned)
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


# ==============================================================================
# Inline CommonMark + GFM Parser
# ==============================================================================


def _append_run(
    runs: List[TextRun],
    text: str,
    font_name: str,
    font_size: float,
    color: Color,
    is_bold: bool,
    is_italic: bool,
    is_underline: bool,
    is_strikethrough: bool,
) -> None:
    """Append a TextRun, coalescing with the previous run when styling is identical."""
    if not text:
        return
    if runs:
        prev = runs[-1]
        if (
            prev.font_name == font_name
            and abs(prev.font_size - font_size) < 1e-4
            and prev.color == color
            and prev.is_bold == is_bold
            and prev.is_italic == is_italic
            and prev.is_underline == is_underline
            and prev.is_strikethrough == is_strikethrough
        ):
            prev.text += text
            return
    runs.append(
        TextRun(
            text=text,
            font_name=font_name,
            font_size=font_size,
            color=color,
            is_bold=is_bold,
            is_italic=is_italic,
            is_underline=is_underline,
            is_strikethrough=is_strikethrough,
        )
    )


def _find_closing_delim(text: str, start: int, delim: str) -> int:
    """Find closing delimiter starting at start, skipping backslash escapes."""
    dlen = len(delim)
    n = len(text)
    pos = start
    while pos <= n - dlen:
        if text[pos] == "\\" and pos + 1 < n:
            pos += 2
            continue
        if text[pos : pos + dlen] == delim:
            # For single '*' or '_', do not match part of a double delimiter run
            if dlen == 1 and pos + 1 < n and text[pos + 1] == delim:
                pos += 2
                continue
            return pos
        pos += 1
    return -1


def parse_inline_markdown(
    text: str,
    *,
    font_name: str = "Calibri",
    mono_font: str = "Courier New",
    font_size: float = 11.0,
    color: Optional[Color] = None,
    is_bold: bool = False,
    is_italic: bool = False,
    is_underline: bool = False,
    is_strikethrough: bool = False,
) -> List[TextRun]:
    """Parse inline CommonMark + GFM markup into styled TextRun instances."""
    eff_color = color if color is not None else Color.black()
    runs: List[TextRun] = []

    def _emit(s: str) -> None:
        _append_run(
            runs, s, font_name, font_size, eff_color,
            is_bold, is_italic, is_underline, is_strikethrough,
        )

    def _recurse(
        inner: str,
        *,
        c_font: str = font_name,
        c_size: float = font_size,
        c_color: Color = eff_color,
        b: bool = is_bold,
        it: bool = is_italic,
        u: bool = is_underline,
        st: bool = is_strikethrough,
    ) -> None:
        nested = parse_inline_markdown(
            inner,
            font_name=c_font,
            mono_font=mono_font,
            font_size=c_size,
            color=c_color,
            is_bold=b,
            is_italic=it,
            is_underline=u,
            is_strikethrough=st,
        )
        for nr in nested:
            _append_run(
                runs, nr.text, nr.font_name, nr.font_size, nr.color,
                nr.is_bold, nr.is_italic, nr.is_underline, nr.is_strikethrough,
            )

    pos = 0
    n = len(text)
    buf: List[str] = []

    def _flush() -> None:
        if buf:
            _emit("".join(buf))
            buf.clear()

    while pos < n:
        ch = text[pos]

        # Backslash escape
        if ch == "\\" and pos + 1 < n and text[pos + 1] in _ESCAPABLE_CHARS:
            buf.append(text[pos + 1])
            pos += 2
            continue

        # Inline <br> / <br/>
        if ch == "<":
            br_m = _BR_RE.match(text, pos)
            if br_m:
                buf.append("\n")
                pos = br_m.end()
                continue
            auto_m = _AUTOLINK_RE.match(text, pos)
            if auto_m:
                _flush()
                url = auto_m.group(1)
                _append_run(
                    runs, url, font_name, font_size, _LINK_COLOR,
                    is_bold, is_italic, True, is_strikethrough,
                )
                pos = auto_m.end()
                continue

        # Inline code span (1 or more backticks)
        if ch == "`":
            tick_end = pos
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            ticks = text[pos:tick_end]
            close_idx = text.find(ticks, tick_end)
            if close_idx != -1:
                _flush()
                code_text = text[tick_end:close_idx]
                if len(code_text) >= 2 and code_text.startswith(" ") and code_text.endswith(" "):
                    code_text = code_text[1:-1]
                _append_run(
                    runs,
                    code_text,
                    mono_font,
                    max(8.5, font_size - 1.0),
                    _CODE_COLOR,
                    is_bold,
                    False,
                    is_underline,
                    is_strikethrough,
                )
                pos = close_idx + len(ticks)
                continue
            buf.append(ticks)
            pos = tick_end
            continue

        # Inline link [label](url)
        if ch == "[":
            link_m = _LINK_RE.match(text, pos)
            if link_m:
                _flush()
                label = link_m.group("label")
                _recurse(label, c_color=_LINK_COLOR, u=True)
                pos = link_m.end()
                continue

        # Strikethrough ~~...~~
        if ch == "~" and pos + 1 < n and text[pos + 1] == "~":
            end = _find_closing_delim(text, pos + 2, "~~")
            if end != -1:
                _flush()
                _recurse(text[pos + 2 : end], st=True)
                pos = end + 2
                continue

        # Bold-italic (*** / ___), bold (** / __), italic (* / _)
        if ch in ("*", "_"):
            if text[pos : pos + 3] == ch * 3:
                end = _find_closing_delim(text, pos + 3, ch * 3)
                if end != -1:
                    _flush()
                    _recurse(text[pos + 3 : end], b=True, it=True)
                    pos = end + 3
                    continue
            if text[pos : pos + 2] == ch * 2:
                end = _find_closing_delim(text, pos + 2, ch * 2)
                if end != -1:
                    _flush()
                    _recurse(text[pos + 2 : end], b=True)
                    pos = end + 2
                    continue
            # Avoid intra-word underscores (e.g. foo_bar_baz)
            if ch == "_" and pos > 0 and text[pos - 1].isalnum():
                buf.append(ch)
                pos += 1
                continue
            end = _find_closing_delim(text, pos + 1, ch)
            if end != -1 and end > pos + 1:
                if ch == "_" and end + 1 < n and text[end + 1].isalnum():
                    buf.append(ch)
                    pos += 1
                    continue
                _flush()
                _recurse(text[pos + 1 : end], it=True)
                pos = end + 1
                continue

        buf.append(ch)
        pos += 1

    _flush()
    return runs


# ==============================================================================
# GFM Pipe Table Parsing Helpers
# ==============================================================================


def _split_pipe_row(line: str) -> List[str]:
    """Split a GFM table row respecting backslash-escaped pipe characters."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]

    cells: List[str] = []
    curr: List[str] = []
    pos = 0
    n = len(s)
    while pos < n:
        if s[pos] == "\\" and pos + 1 < n and s[pos + 1] == "|":
            curr.append("|")
            pos += 2
            continue
        if s[pos] == "|":
            cells.append("".join(curr).strip())
            curr.clear()
            pos += 1
            continue
        curr.append(s[pos])
        pos += 1
    cells.append("".join(curr).strip())
    return cells


def _parse_delimiter_row(line: str) -> Optional[List[Alignment]]:
    """Parse a GFM table delimiter row (| :--- | :---: | ---: |), or return None."""
    if "-" not in line or "|" not in line:
        return None
    cells = _split_pipe_row(line)
    if not cells:
        return None
    alignments: List[Alignment] = []
    for cell in cells:
        compact = cell.replace(" ", "").replace("\t", "")
        if not _TABLE_DELIM_CELL_RE.match(compact):
            return None
        if compact.startswith(":") and compact.endswith(":"):
            alignments.append(Alignment.CENTER)
        elif compact.endswith(":"):
            alignments.append(Alignment.RIGHT)
        else:
            alignments.append(Alignment.LEFT)
    return alignments


def _is_block_boundary(line: str) -> bool:
    """Return True if line starts a block construct that interrupts a plain paragraph."""
    if not line.strip():
        return True
    if _PAGEBREAK_RE.match(line):
        return True
    if _FENCE_OPEN_RE.match(line):
        return True
    if _ATX_HEADING_RE.match(line):
        return True
    if _HR_RE.match(line):
        return True
    if _BLOCKQUOTE_RE.match(line):
        return True
    if _IMAGE_LINE_RE.match(line.strip()):
        return True
    if _TASK_ITEM_RE.match(line) or _UL_ITEM_RE.match(line) or _OL_ITEM_RE.match(line):
        return True
    return False


# ==============================================================================
# Main Markdown -> DocumentIR Converter
# ==============================================================================


class _PageLayoutBuilder:
    """Places DocumentIR blocks sequentially with deterministic BoundingBoxes and pagination."""

    def __init__(
        self,
        page_width: float,
        page_height: float,
        margin: float,
    ) -> None:
        self.page_width = page_width
        self.page_height = page_height
        self.margin = margin
        self.content_width = max(72.0, page_width - 2.0 * margin)
        self.max_y = page_height - margin
        self.cursor_y = margin
        self.pages: List[DocumentPage] = []
        self._new_page()

    def _new_page(self) -> None:
        page = DocumentPage(
            page_number=len(self.pages) + 1,
            width=self.page_width,
            height=self.page_height,
            margin_top=self.margin,
            margin_bottom=self.margin,
            margin_left=self.margin,
            margin_right=self.margin,
            blocks=[],
        )
        self.pages.append(page)
        self.cursor_y = self.margin

    def page_break(self) -> None:
        if self.pages[-1].blocks:
            self._new_page()

    def add_block(self, block: BlockNode, height: float, gap_after: float = 0.0) -> None:
        eff_h = max(1.0, height)
        if self.pages[-1].blocks and self.cursor_y + eff_h > self.max_y:
            self._new_page()

        x0 = self.margin
        y0 = self.cursor_y
        x1 = self.margin + self.content_width
        y1 = y0 + eff_h

        if isinstance(block, Paragraph):
            block.bbox = BoundingBox(x0 + block.indent_left, y0, max(x0 + block.indent_left + 1.0, x1), y1)
        elif isinstance(block, Table):
            block.bbox = BoundingBox(x0, y0, x1, y1)
        elif isinstance(block, VectorBlock):
            block.bbox = BoundingBox(x0, y0, x1, y1)
        elif isinstance(block, ImageBlock):
            iw = max(1.0, min(self.content_width, block.bbox.width))
            ih = max(1.0, block.bbox.height)
            block.bbox = BoundingBox(x0, y0, x0 + iw, y0 + ih)
            y1 = y0 + ih

        self.pages[-1].blocks.append(block)
        self.cursor_y = y1 + max(0.0, gap_after)


def _estimate_paragraph_height(p: Paragraph, content_width: float) -> float:
    """Estimate vertical height of a Paragraph in points for deterministic bbox layout."""
    if not p.runs:
        return 12.0
    max_sz = max(r.font_size for r in p.runs)
    avail_w = max(72.0, content_width - p.indent_left)
    chars_per_line = max(12.0, avail_w / max(4.0, max_sz * 0.52))
    total_lines = 0
    for seg in p.text.split("\n"):
        total_lines += max(1, int((len(seg) + chars_per_line - 1) // chars_per_line))
    line_h = max_sz * max(1.0, p.line_spacing)
    return max(max_sz, total_lines * line_h)


def _resolve_markdown_source(
    source: Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader],
    base_dir: Optional[pathlib.Path],
) -> Tuple[str, Optional[pathlib.Path]]:
    if isinstance(source, pathlib.Path):
        return source.read_text(encoding="utf-8"), (base_dir or source.parent)
    if isinstance(source, ByteReader):
        raw = bytes(source.slice(0, source.length))
        return raw.decode("utf-8"), base_dir
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source).decode("utf-8"), base_dir
    if isinstance(source, str):
        if "\n" not in source and "\r" not in source and len(source) <= 4096:
            try:
                candidate = pathlib.Path(source)
                if candidate.is_file():
                    return candidate.read_text(encoding="utf-8"), (base_dir or candidate.parent)
            except OSError:
                pass
        return source, base_dir
    raise TypeError(f"Unsupported Markdown source type: {type(source).__name__}")


def markdown_to_document_ir(
    source: Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader],
    *,
    base_dir: Optional[pathlib.Path] = None,
    page_width: float = 612.0,
    page_height: float = 792.0,
    margin: float = 72.0,
    base_font: str = "Calibri",
    mono_font: str = "Courier New",
    base_font_size: float = 11.0,
    split_pages_on_hr: bool = False,
) -> DocumentIR:
    """Parse CommonMark + GFM Markdown into a validated DocumentIR hierarchy.

    Args:
        source: Markdown string, file path, Path, bytes, or ByteReader.
        base_dir: Base directory for resolving relative local image paths.
        page_width: Target page width in points (default US Letter 612.0).
        page_height: Target page height in points (default US Letter 792.0).
        margin: Uniform page margin in points (default 72.0).
        base_font: Default proportional font family name.
        mono_font: Default monospace font family name for code spans/blocks.
        base_font_size: Default body font size in points.
        split_pages_on_hr: When True, horizontal rules ('---') start a new page.

    Returns:
        Validated DocumentIR instance ready for any registered emitter.
    """
    raw_text, eff_base_dir = _resolve_markdown_source(source, base_dir)
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    metadata, body = _extract_yaml_frontmatter(normalized)

    layout = _PageLayoutBuilder(page_width=page_width, page_height=page_height, margin=margin)
    lines = body.split("\n")
    n = len(lines)
    i = 0

    while i < n:
        line = lines[i]

        # Blank line
        if not line.strip():
            i += 1
            continue

        # Explicit form-feed or <!-- pagebreak -->
        if line.strip() == "\f" or _PAGEBREAK_RE.match(line):
            layout.page_break()
            i += 1
            continue

        # Fenced code block (``` or ~~~)
        fence_m = _FENCE_OPEN_RE.match(line)
        if fence_m:
            fence = fence_m.group(1)
            fence_char = fence[0]
            fence_len = len(fence)
            code_lines: List[str] = []
            i += 1
            while i < n:
                cand = lines[i]
                stripped = cand.lstrip()
                if (
                    stripped.startswith(fence_char * fence_len)
                    and not stripped.strip(fence_char)
                ):
                    i += 1
                    break
                code_lines.append(cand)
                i += 1
            code_text = "\n".join(code_lines)
            code_para = Paragraph(
                runs=[
                    TextRun(
                        text=code_text,
                        font_name=mono_font,
                        font_size=max(8.5, base_font_size - 1.5),
                        color=_CODE_COLOR,
                    )
                ],
                line_spacing=1.15,
                space_before=4.0,
                space_after=6.0,
                indent_left=12.0,
            )
            layout.add_block(
                code_para,
                _estimate_paragraph_height(code_para, layout.content_width),
                gap_after=6.0,
            )
            continue

        # ATX Heading (# .. ######)
        atx_m = _ATX_HEADING_RE.match(line)
        if atx_m:
            lvl = len(atx_m.group(1))
            h_text = (atx_m.group(2) or "").strip()
            h_size = _HEADING_SIZES[lvl]
            h_runs = parse_inline_markdown(
                h_text,
                font_name=base_font,
                mono_font=mono_font,
                font_size=h_size,
                is_bold=True,
            )
            h_para = Paragraph(
                runs=h_runs,
                heading_level=_HEADING_LEVELS[lvl],
                line_spacing=1.15,
                space_before=12.0 if lvl <= 2 else 8.0,
                space_after=4.0,
            )
            layout.add_block(
                h_para,
                _estimate_paragraph_height(h_para, layout.content_width),
                gap_after=6.0,
            )
            i += 1
            continue

        # Horizontal rule (---, ***, ___) or page break
        if _HR_RE.match(line):
            if split_pages_on_hr:
                layout.page_break()
            else:
                x0 = layout.margin
                x1 = layout.margin + layout.content_width
                y_mid = layout.cursor_y + 4.0
                hr_vec = VectorBlock(
                    svg_path=f"M {x0:.1f} {y_mid:.1f} L {x1:.1f} {y_mid:.1f}",
                    bbox=BoundingBox(x0, layout.cursor_y, x1, layout.cursor_y + 8.0),
                    stroke_color=_DIVIDER_COLOR,
                    stroke_width=1.0,
                )
                layout.add_block(hr_vec, height=8.0, gap_after=6.0)
            i += 1
            continue

        # GFM Pipe Table (header + delimiter + body rows)
        if "|" in line and i + 1 < n:
            col_aligns = _parse_delimiter_row(lines[i + 1])
            if col_aligns is not None:
                header_cells = _split_pipe_row(line)
                num_cols = max(len(col_aligns), len(header_cells))
                while len(col_aligns) < num_cols:
                    col_aligns.append(Alignment.LEFT)

                def _build_row(
                    raw_cells: List[str],
                    *,
                    is_header: bool,
                ) -> TableRow:
                    padded = list(raw_cells[:num_cols])
                    while len(padded) < num_cols:
                        padded.append("")
                    t_cells: List[TableCell] = []
                    col_w = layout.content_width / max(1, num_cols)
                    for c_idx, cell_text in enumerate(padded):
                        cell_runs = parse_inline_markdown(
                            cell_text,
                            font_name=base_font,
                            mono_font=mono_font,
                            font_size=max(9.0, base_font_size - 1.0),
                            is_bold=is_header,
                        )
                        c_para = Paragraph(
                            runs=cell_runs,
                            alignment=col_aligns[c_idx],
                            line_spacing=1.1,
                        )
                        borders = {
                            "top": Border(style="solid", width=0.5),
                            "bottom": Border(style="solid", width=0.5),
                            "left": Border(style="solid", width=0.5),
                            "right": Border(style="solid", width=0.5),
                        }
                        t_cells.append(
                            TableCell(
                                content=[c_para],
                                width=col_w,
                                height=20.0,
                                background_color=_TABLE_HEADER_BG if is_header else None,
                                borders=borders,
                            )
                        )
                    return TableRow(cells=t_cells, height=20.0, is_header=is_header)

                t_rows: List[TableRow] = [_build_row(header_cells, is_header=True)]
                i += 2
                while i < n and lines[i].strip() and "|" in lines[i]:
                    t_rows.append(_build_row(_split_pipe_row(lines[i]), is_header=False))
                    i += 1

                col_widths = [layout.content_width / max(1, num_cols)] * num_cols
                tbl = Table(rows=t_rows, col_widths=col_widths, alignment=Alignment.CENTER)
                layout.add_block(tbl, height=max(20.0, len(t_rows) * 20.0), gap_after=8.0)
                continue

        # Standalone Image (![alt](target))
        img_m = _IMAGE_LINE_RE.match(line.strip())
        if img_m:
            alt = img_m.group("alt").strip()
            target = img_m.group("target").strip()
            loaded = _load_markdown_image(target, eff_base_dir)
            if loaded is not None:
                img_bytes, img_fmt, pw, ph = loaded
                if pw and ph and pw > 0 and ph > 0:
                    max_w = layout.content_width
                    max_h = max(72.0, (layout.page_height - 2.0 * layout.margin) * 0.65)
                    scale = min(1.0, max_w / pw, max_h / ph)
                    disp_w = max(16.0, pw * scale)
                    disp_h = max(16.0, ph * scale)
                else:
                    disp_w = min(layout.content_width, 300.0)
                    disp_h = 180.0
                img_block = ImageBlock(
                    image_bytes=img_bytes,
                    bbox=BoundingBox(layout.margin, layout.cursor_y, layout.margin + disp_w, layout.cursor_y + disp_h),
                    alt_text=alt,
                    format=img_fmt,
                    pixel_width=pw,
                    pixel_height=ph,
                )
                layout.add_block(img_block, height=disp_h, gap_after=8.0)
            else:
                fb_text = f"[Image: {alt}]" if alt else f"[Image: {target}]"
                fb_para = Paragraph(
                    runs=[
                        TextRun(
                            text=fb_text,
                            font_name=base_font,
                            font_size=base_font_size,
                            color=_QUOTE_COLOR,
                            is_italic=True,
                        )
                    ]
                )
                layout.add_block(
                    fb_para,
                    _estimate_paragraph_height(fb_para, layout.content_width),
                    gap_after=6.0,
                )
            i += 1
            continue

        # Blockquote (> ...)
        bq_m = _BLOCKQUOTE_RE.match(line)
        if bq_m:
            quote_depth = bq_m.group(1).count(">")
            quote_lines: List[str] = [bq_m.group(2).strip()]
            i += 1
            while i < n:
                nxt_bq = _BLOCKQUOTE_RE.match(lines[i])
                if not nxt_bq or nxt_bq.group(1).count(">") != quote_depth:
                    break
                quote_lines.append(nxt_bq.group(2).strip())
                i += 1
            joined_q = " ".join(q for q in quote_lines if q)
            q_runs = parse_inline_markdown(
                joined_q,
                font_name=base_font,
                mono_font=mono_font,
                font_size=base_font_size,
                color=_QUOTE_COLOR,
                is_italic=True,
            )
            q_para = Paragraph(
                runs=q_runs,
                indent_left=24.0 * max(1, quote_depth),
                space_before=2.0,
                space_after=4.0,
            )
            layout.add_block(
                q_para,
                _estimate_paragraph_height(q_para, layout.content_width),
                gap_after=6.0,
            )
            continue

        # GFM Task list item (- [ ] / - [x])
        task_m = _TASK_ITEM_RE.match(line)
        if task_m:
            indent_spaces = len(task_m.group("indent").expandtabs(2))
            level = indent_spaces // 2
            checked = task_m.group("mark").lower() == "x"
            marker = "\u2611" if checked else "\u2610"
            item_runs = parse_inline_markdown(
                task_m.group("text").strip(),
                font_name=base_font,
                mono_font=mono_font,
                font_size=base_font_size,
            )
            t_para = Paragraph(
                runs=item_runs,
                list_marker=marker,
                list_level=level,
                indent_left=18.0 * (level + 1),
                space_after=2.0,
            )
            layout.add_block(
                t_para,
                _estimate_paragraph_height(t_para, layout.content_width),
                gap_after=3.0,
            )
            i += 1
            continue

        # Unordered list item (-, *, +)
        ul_m = _UL_ITEM_RE.match(line)
        if ul_m:
            indent_spaces = len(ul_m.group("indent").expandtabs(2))
            level = indent_spaces // 2
            item_runs = parse_inline_markdown(
                ul_m.group("text").strip(),
                font_name=base_font,
                mono_font=mono_font,
                font_size=base_font_size,
            )
            ul_para = Paragraph(
                runs=item_runs,
                list_marker="\u2022",
                list_level=level,
                indent_left=18.0 * (level + 1),
                space_after=2.0,
            )
            layout.add_block(
                ul_para,
                _estimate_paragraph_height(ul_para, layout.content_width),
                gap_after=3.0,
            )
            i += 1
            continue

        # Ordered list item (1., 2))
        ol_m = _OL_ITEM_RE.match(line)
        if ol_m:
            indent_spaces = len(ol_m.group("indent").expandtabs(2))
            level = indent_spaces // 2
            marker = ol_m.group("marker")
            item_runs = parse_inline_markdown(
                ol_m.group("text").strip(),
                font_name=base_font,
                mono_font=mono_font,
                font_size=base_font_size,
            )
            ol_para = Paragraph(
                runs=item_runs,
                list_marker=marker,
                list_level=level,
                indent_left=18.0 * (level + 1),
                space_after=2.0,
            )
            layout.add_block(
                ol_para,
                _estimate_paragraph_height(ol_para, layout.content_width),
                gap_after=3.0,
            )
            i += 1
            continue

        # Setext Heading (Title\n=== or Title\n---)
        if i + 1 < n:
            setext_m = _SETEXT_UNDERLINE_RE.match(lines[i + 1])
            if setext_m:
                lvl = 1 if setext_m.group(1).startswith("=") else 2
                h_size = _HEADING_SIZES[lvl]
                h_runs = parse_inline_markdown(
                    line.strip(),
                    font_name=base_font,
                    mono_font=mono_font,
                    font_size=h_size,
                    is_bold=True,
                )
                h_para = Paragraph(
                    runs=h_runs,
                    heading_level=_HEADING_LEVELS[lvl],
                    line_spacing=1.15,
                    space_before=12.0,
                    space_after=4.0,
                )
                layout.add_block(
                    h_para,
                    _estimate_paragraph_height(h_para, layout.content_width),
                    gap_after=6.0,
                )
                i += 2
                continue

        # Standard paragraph (collect contiguous soft-wrapped lines)
        para_parts: List[str] = []
        while i < n:
            curr = lines[i]
            if para_parts and _is_block_boundary(curr):
                break
            if para_parts and "|" in curr and i + 1 < n and _parse_delimiter_row(lines[i + 1]) is not None:
                break
            if not curr.strip():
                break

            hard_break = curr.endswith("  ") or curr.endswith("\\")
            cleaned = curr[:-1].rstrip() if curr.endswith("\\") else curr.strip()
            if para_parts and not para_parts[-1].endswith("\n"):
                if should_insert_space(para_parts[-1], cleaned):
                    para_parts.append(" ")
            para_parts.append(cleaned)
            if hard_break:
                para_parts.append("\n")
            i += 1

        joined_text = "".join(para_parts).rstrip("\n")
        p_runs = parse_inline_markdown(
            joined_text,
            font_name=base_font,
            mono_font=mono_font,
            font_size=base_font_size,
        )
        para = Paragraph(runs=p_runs, line_spacing=1.15, space_after=4.0)
        layout.add_block(
            para,
            _estimate_paragraph_height(para, layout.content_width),
            gap_after=6.0,
        )

    doc_ir = DocumentIR(pages=layout.pages, metadata=metadata)
    validate_document_ir(doc_ir)
    return doc_ir


__all__ = [
    "parse_inline_markdown",
    "markdown_to_document_ir",
]
