"""Comprehensive tests for CJK typography, Kinsoku Shori line breaking, and PDF clustering.

Covers:
- Script & character classification (Ideographs, Hiragana, Katakana, Hangul, Bopomofo, punctuation).
- East Asian display width measurement (narrow=1, wide/fullwidth=2, combining=0).
- Kinsoku Shori rules: Gyoto (line-start prohibited), Gyomatsu (line-end prohibited),
  Bunri Kinshi (inseparable pairs), Burasage (hanging punctuation), mixed Latin/Hangul handling.
- Character/word/line clustering and paragraph reflow without spurious spaces.
- DOCX <w:kinsoku/> + w:eastAsia emission and end-to-end synthetic Chinese/Japanese PDF conversion.
"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from typing import Dict, List

import pytest

from anyconvert.api import ConversionMode, convert_bytes
from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox, Point
from anyconvert.layout.cluster import (
    cluster_characters_to_words,
    cluster_words_to_lines,
)
from anyconvert.layout.paragraph import cluster_lines_to_paragraphs
from anyconvert.pdf.content.interpreter import TextElement
from anyconvert.typography import (
    KINSOKU_LINE_END_PROHIBITED,
    KINSOKU_LINE_START_PROHIBITED,
    can_break_between,
    cjk_char_display_width,
    cjk_display_width,
    detect_cjk_script,
    find_line_break_opportunities,
    has_cjk_chars,
    is_bopomofo,
    is_cjk_char,
    is_cjk_ideograph,
    is_cjk_no_space_char,
    is_cjk_punctuation,
    is_hangul,
    is_hiragana,
    is_katakana,
    join_cjk_tokens,
    should_insert_space,
    wrap_cjk_text,
)


# ==============================================================================
# Helpers
# ==============================================================================


def _make_cjk_glyphs(
    text: str,
    start_x: float = 72.0,
    y: float = 700.0,
    glyph_w: float = 10.0,
    gap: float = 2.0,
    font_name: str = "NotoSansCJK",
    font_size: float = 12.0,
    is_bold: bool = False,
) -> List[TextElement]:
    elements: List[TextElement] = []
    x = start_x
    for ch in text:
        elements.append(
            TextElement(
                text=ch,
                bbox=BoundingBox(x, y, x + glyph_w, y + font_size),
                origin=Point(x, y),
                font_name=font_name,
                font_size=font_size,
                color=Color.black(),
                is_bold=is_bold,
            )
        )
        x += glyph_w + gap
    return elements


def _build_synthetic_cjk_pdf() -> bytes:
    """Create a synthetic PDF containing wrapped Chinese prose, Japanese text, and English via /ToUnicode."""
    zh_line1 = "中华人民共和国"
    zh_line2 = "历史悠久文化灿烂。"
    ja_line = "日本語「東京」の文章。"
    en_line = "English Summary Document"

    unique_cjk = sorted({ch for s in (zh_line1, zh_line2, ja_line) for ch in s if not ch.isascii()})
    code_to_uni: Dict[int, str] = {0x80 + idx: ch for idx, ch in enumerate(unique_cjk)}
    uni_to_code: Dict[str, int] = {ch: code for code, ch in code_to_uni.items()}

    def encode_hex(text: str) -> bytes:
        raw = bytearray()
        for ch in text:
            raw.append(uni_to_code.get(ch, ord(ch)))
        return b"<" + raw.hex().upper().encode("ascii") + b">"

    bfchar_lines = [f"<{code:02X}> <{ord(uni):04X}>" for code, uni in sorted(code_to_uni.items())]
    cmap_stream = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n"
        "<00> <FF>\n"
        "endcodespacerange\n"
        f"{len(bfchar_lines)} beginbfchar\n"
        + "\n".join(bfchar_lines)
        + "\n"
        "endbfchar\n"
        "endcmap\n"
    ).encode("ascii")

    content_ops: List[bytes] = []
    # Two closely spaced Chinese lines (gap=2pt -> same wrapped paragraph)
    # Separated Japanese line (gap=28pt -> separate paragraph)
    # Separated English line (gap=28pt -> pure LTR paragraph)
    for y_pos, text in (
        (700.0, zh_line1),
        (686.0, zh_line2),
        (646.0, ja_line),
        (606.0, en_line),
    ):
        x = 72.0
        for ch in text:
            if ch == " ":
                x += 5.0
                continue
            glyph_w = 5.5 if ch.isascii() else 10.0
            gap = 0.5 if ch.isascii() else 0.8
            content_ops.append(
                f"BT /F1 12 Tf {x:.1f} {y_pos:.1f} Td ".encode("ascii")
                + encode_hex(ch)
                + b" Tj ET\n"
            )
            x += glyph_w + gap
    content_stream = b"".join(content_ops)

    objs: List[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(content_stream)} >>\nstream\n".encode("ascii")
            + content_stream
            + b"endstream\nendobj\n"
        ),
        (
            b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding /WinAnsiEncoding /ToUnicode 6 0 R >>\nendobj\n"
        ),
        (
            f"6 0 obj\n<< /Length {len(cmap_stream)} >>\nstream\n".encode("ascii")
            + cmap_stream
            + b"endstream\nendobj\n"
        ),
    ]

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets: List[int] = [0]
    for obj in objs:
        offsets.append(out.tell())
        out.write(obj)

    xref_pos = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f\r\n".encode("ascii"))
    for off in offsets[1:]:
        out.write(f"{off:010d} 00000 n\r\n".encode("ascii"))

    trailer = f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    out.write(trailer.encode("ascii"))
    return out.getvalue()


# ==============================================================================
# 1. Script Classification & Width Tests
# ==============================================================================


def test_cjk_character_and_script_classification() -> None:
    assert is_cjk_ideograph("中") is True
    assert is_cjk_ideograph("\u3400") is True   # Ext A
    assert is_cjk_ideograph("\U00020000") is True  # Ext B
    assert is_cjk_ideograph("A") is False
    assert is_cjk_ideograph("") is False

    assert is_hiragana("あ") is True
    assert is_hiragana("ア") is False
    assert is_hiragana("") is False

    assert is_katakana("ア") is True
    assert is_katakana("ｱ") is True  # Halfwidth Katakana
    assert is_katakana("あ") is False
    assert is_katakana("") is False

    assert is_hangul("한") is True
    assert is_hangul("ㄱ") is True
    assert is_hangul("中") is False
    assert is_hangul("") is False

    assert is_bopomofo("ㄅ") is True
    assert is_bopomofo("A") is False
    assert is_bopomofo("") is False

    assert is_cjk_punctuation("。") is True
    assert is_cjk_punctuation("「") is True
    assert is_cjk_punctuation("（") is True
    assert is_cjk_punctuation(".") is False
    assert is_cjk_punctuation("") is False

    assert is_cjk_char("中") is True
    assert is_cjk_char("あ") is True
    assert is_cjk_char("한") is True
    assert is_cjk_char("A") is False

    assert is_cjk_no_space_char("中") is True
    assert is_cjk_no_space_char("あ") is True
    assert is_cjk_no_space_char("。") is True
    assert is_cjk_no_space_char("한") is False       # Korean uses word spaces
    assert is_cjk_no_space_char("\u3000") is False   # Ideographic space
    assert is_cjk_no_space_char("") is False

    assert has_cjk_chars("Hello 世界") is True
    assert has_cjk_chars("Hello World") is False

    assert detect_cjk_script("中文内容") == "zh"
    assert detect_cjk_script("日本語の文章") == "ja"
    assert detect_cjk_script("한국어 문서") == "ko"
    assert detect_cjk_script("English only") is None

    assert cjk_char_display_width("") == 0
    assert cjk_char_display_width("\u0301") == 0  # Combining acute accent
    assert cjk_char_display_width("A") == 1
    assert cjk_char_display_width("中") == 2
    assert cjk_char_display_width("。") == 2
    assert cjk_display_width("AB中。") == 6


# ==============================================================================
# 2. Kinsoku Shori Line-Breaking Tests
# ==============================================================================


def test_kinsoku_shori_rules_and_wrap() -> None:
    # Gyoto (line-start prohibited)
    assert can_break_between("語", "。") is False
    assert can_break_between("語", "、") is False
    assert can_break_between("語", "」") is False
    assert can_break_between("き", "ゃ") is False
    assert can_break_between("カ", "ー") is False
    assert can_break_between("人", "々") is False

    # Gyomatsu (line-end prohibited)
    assert can_break_between("「", "東") is False
    assert can_break_between("（", "注") is False
    assert can_break_between("¥", "1") is False

    # Bunri Kinshi (inseparable pairs)
    assert can_break_between("…", "…") is False
    assert can_break_between("—", "—") is False

    # Empty / Latin / Hangul word integrity
    assert can_break_between("", "a") is False
    assert can_break_between("a", "b") is False
    assert can_break_between("한", "글", keep_hangul_words=True) is False
    assert can_break_between("한", "글", keep_hangul_words=False) is True
    assert can_break_between("中", "文") is True
    assert can_break_between("語", "P") is True  # CJK/Latin boundary

    opps = find_line_break_opportunities("「日本語」")
    # Cannot break after 「 or before 」 -> only between 日|本 and 本|語
    assert opps == [2, 3]
    assert find_line_break_opportunities("a") == []

    # Wrap Chinese sentence: "。" must never start a line
    lines_zh = wrap_cjk_text("中文测试内容。", max_width=10)
    assert len(lines_zh) == 2
    assert all(line[0] not in KINSOKU_LINE_START_PROHIBITED for line in lines_zh if line)

    # Wrap with opening bracket: "「" must never end a line
    lines_open = wrap_cjk_text("今日は「東京」へ行く", max_width=8)
    assert all(line[-1] not in KINSOKU_LINE_END_PROHIBITED for line in lines_open if line)

    # Wrap with hanging punctuation (Burasage): allow trailing "。" past max_width
    lines_hang = wrap_cjk_text("一二三四。", max_width=8, hanging_punctuation=True)
    assert lines_hang == ["一二三四。"]

    # Wrap with inseparable ellipsis "……": never split between the two dots
    lines_ell = wrap_cjk_text("一二三……四", max_width=8)
    assert not (lines_ell[0].endswith("…") and lines_ell[1].startswith("…"))

    # Mixed CJK + English keeps "Python" intact
    lines_mix = wrap_cjk_text("使用Python开发工具", max_width=10)
    assert any("Python" in line for line in lines_mix)

    # Overlong unbreakable token makes forward progress via hard break
    lines_long = wrap_cjk_text("ABCDEFGHIJKL", max_width=5)
    assert "".join(lines_long) == "ABCDEFGHIJKL"
    assert len(lines_long) == 3

    # Explicit newlines & empty input / invalid max_width
    assert wrap_cjk_text("一二\n\n三四", max_width=10) == ["一二", "", "三四"]
    assert wrap_cjk_text("", max_width=10) == []
    with pytest.raises(ValueError, match="max_width"):
        wrap_cjk_text("中文", max_width=0)


# ==============================================================================
# 3. CJK Token Joining, Clustering & Paragraph Reflow Tests
# ==============================================================================


def test_cjk_spacing_heuristics_and_join() -> None:
    assert should_insert_space("", "中") is False
    assert should_insert_space("中 ", "文") is False
    # No physical gap (wrapped line join)
    assert should_insert_space("中", "文") is False
    assert should_insert_space("東京", "。") is False
    assert should_insert_space("Hello", "世界") is False
    assert should_insert_space("Hello", "World") is True
    assert should_insert_space("안녕", "하세요") is True

    # With physical horizontal gap on same line
    assert should_insert_space("中", "文", gap_pt=2.5, font_size=12.0) is False
    assert should_insert_space("中", "文", gap_pt=10.0, font_size=12.0) is True
    assert should_insert_space("안녕", "하세요", gap_pt=4.0, font_size=12.0) is True
    assert should_insert_space("한글", "문서", gap_pt=0.5, font_size=12.0) is False
    assert should_insert_space("Hello", "World", gap_pt=3.0, font_size=12.0) is True

    assert join_cjk_tokens([]) == ""
    assert join_cjk_tokens(["", "中", "", "文"]) == "中文"
    assert join_cjk_tokens(["中文", "内容。"]) == "中文内容。"
    assert join_cjk_tokens(["Hello", "World"]) == "Hello World"


def test_cluster_cjk_words_lines_and_paragraphs() -> None:
    # 1. Chinese glyphs with typical tracking (gap=2.5pt at 12pt) cluster as one word
    zh_glyphs = _make_cjk_glyphs("中华人民共和国", gap=2.5, font_size=12.0)
    zh_words = cluster_characters_to_words(zh_glyphs, page_height=792.0)
    assert len(zh_words) == 1
    assert zh_words[0].text == "中华人民共和国"

    # 2. Style change inside Japanese line (bold + regular) produces NO spurious space
    bold_part = _make_cjk_glyphs("重要", start_x=72.0, y=700.0, gap=2.0, is_bold=True)
    reg_part = _make_cjk_glyphs("な情報。", start_x=96.0, y=700.0, gap=2.0, is_bold=False)
    ja_words = cluster_characters_to_words(bold_part + reg_part, page_height=792.0)
    assert len(ja_words) == 2
    ja_lines = cluster_words_to_lines(ja_words)
    assert len(ja_lines) == 1
    assert ja_lines[0].text == "重要な情報。"

    # 3. Korean Hangul preserves inter-word space when gap > word threshold
    ko1 = _make_cjk_glyphs("안녕하세요", start_x=72.0, y=700.0, glyph_w=10.0, gap=0.5)
    ko2 = _make_cjk_glyphs("세계", start_x=130.0, y=700.0, glyph_w=10.0, gap=0.5)
    ko_words = cluster_characters_to_words(ko1 + ko2, page_height=792.0)
    assert len(ko_words) == 2
    ko_lines = cluster_words_to_lines(ko_words)
    assert ko_lines[0].text == "안녕하세요 세계"

    # 4. Multi-line wrapped Chinese paragraph reflows without spaces across line breaks
    zh_l1 = cluster_words_to_lines(
        cluster_characters_to_words(_make_cjk_glyphs("今天天气", y=700.0, gap=2.0), page_height=792.0)
    )
    zh_l2 = cluster_words_to_lines(
        cluster_characters_to_words(_make_cjk_glyphs("非常好。", y=686.0, gap=2.0), page_height=792.0)
    )
    zh_paras = cluster_lines_to_paragraphs(zh_l1 + zh_l2)
    assert len(zh_paras) == 1
    assert zh_paras[0].text == "今天天气非常好。"


# ==============================================================================
# 4. End-to-End Synthetic Chinese / Japanese PDF Conversion Tests
# ==============================================================================


def test_end_to_end_cjk_pdf_to_docx_html_md() -> None:
    pdf_bytes = _build_synthetic_cjk_pdf()

    expected_zh = "中华人民共和国历史悠久文化灿烂。"
    expected_ja = "日本語「東京」の文章。"
    expected_en = "English Summary Document"

    # DOCX
    docx_bytes = convert_bytes(pdf_bytes, output_format="docx", mode=ConversionMode.FLOW)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        docx_xml = zf.read("word/document.xml").decode("utf-8")
    root = ET.fromstring(docx_xml)
    assert expected_zh in docx_xml
    assert expected_ja in docx_xml
    assert expected_en in docx_xml
    assert docx_xml.count("<w:kinsoku/>") == 2
    assert 'w:eastAsia="Helvetica"' in docx_xml

    # Verify OOXML <w:pPr> sequence: <w:kinsoku/> precedes <w:bidi/>, <w:spacing>, and <w:jc>
    ns_w = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    for ppr in root.findall(".//w:pPr", ns_w):
        tags = [child.tag.split("}")[-1] for child in list(ppr)]
        if "kinsoku" in tags:
            k_idx = tags.index("kinsoku")
            if "spacing" in tags:
                assert k_idx < tags.index("spacing")
            if "jc" in tags:
                assert k_idx < tags.index("jc")

    # HTML
    html_out = convert_bytes(pdf_bytes, output_format="html", mode=ConversionMode.FLOW).decode("utf-8")
    assert expected_zh in html_out
    assert expected_ja in html_out
    assert expected_en in html_out

    # Markdown
    md_out = convert_bytes(pdf_bytes, output_format="md", mode=ConversionMode.FLOW).decode("utf-8")
    assert expected_zh in md_out
    assert expected_ja in md_out
    assert expected_en in md_out
