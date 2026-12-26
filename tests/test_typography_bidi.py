"""Comprehensive tests for pure-Python Unicode Bidirectional Algorithm (UAX #9).

Covers:
- Character/script inspection and glyph mirroring helpers.
- Paragraph direction detection (rules P2-P3 with isolate skipping).
- Explicit embeddings, overrides, isolates, and overflow depth guard (>125).
- Weak types (W1-W7), paired brackets (N0, BD16), neutrals (N1-N2), implicit levels (I1-I2).
- Whitespace reset (L1), reordering (L2), combining marks (L3), and mirroring (L4).
- Visual-to-logical involution and layout clustering integration (cluster.py).
- RTL emission in DOCX, PPTX, HTML5 (flow/canvas), and Markdown via synthetic Arabic/Hebrew PDF.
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
from anyconvert.emitters.docx import DocxEmitter
from anyconvert.emitters.html.canvas import CanvasHTMLRenderer
from anyconvert.emitters.html.flow import FlowHTMLRenderer
from anyconvert.emitters.pptx import PptxEmitter
from anyconvert.ir.model import (
    DocumentIR,
    DocumentPage,
    Paragraph,
    TextRun,
)
from anyconvert.layout.cluster import (
    TextWord,
    cluster_characters_to_words,
    cluster_words_to_lines,
)
from anyconvert.pdf.content.interpreter import TextElement
from anyconvert.typography import (
    FSI,
    LRE,
    LRI,
    LRM,
    LRO,
    MAX_BIDI_DEPTH,
    PDF,
    PDI,
    RLE,
    RLI,
    RLM,
    RLO,
    bidi_class,
    detect_base_direction,
    get_display,
    has_arabic_chars,
    has_hebrew_chars,
    has_rtl_chars,
    infer_visual_direction,
    is_rtl_char,
    mirror_char,
    reorder_visual_runs_to_logical,
    reorder_visual_text_to_logical,
    reorder_visual_token_strings,
    resolve_bidi_paragraph,
    resolve_visual_run_levels,
)


# ==============================================================================
# Helpers
# ==============================================================================


def _make_glyphs_ltr(
    visual_text: str,
    start_x: float = 72.0,
    y: float = 700.0,
    step_x: float = 8.0,
    font_name: str = "Helvetica",
    font_size: float = 12.0,
) -> List[TextElement]:
    """Build per-character PDF TextElements laid out visually left-to-right."""
    elements: List[TextElement] = []
    x = start_x
    for ch in visual_text:
        elements.append(
            TextElement(
                text=ch,
                bbox=BoundingBox(x, y, x + step_x * 0.75, y + font_size),
                origin=Point(x, y),
                font_name=font_name,
                font_size=font_size,
                color=Color.black(),
            )
        )
        x += step_x
    return elements


def _build_synthetic_bidi_pdf() -> bytes:
    """Create a synthetic PDF containing visually ordered Arabic & Hebrew lines via /ToUnicode CMap."""
    # Map simple single-byte codes (0x80..) to Arabic & Hebrew glyphs
    code_to_unicode: Dict[int, str] = {
        # Arabic: مرحبا بالعالم
        0x80: "\u0645",  # م
        0x81: "\u0631",  # ر
        0x82: "\u062d",  # ح
        0x83: "\u0628",  # ب
        0x84: "\u0627",  # ا
        0x85: "\u0644",  # ل
        0x86: "\u0639",  # ع
        # Hebrew: שלום עולם
        0x90: "\u05e9",  # ש
        0x91: "\u05dc",  # ל
        0x92: "\u05d5",  # ו
        0x93: "\u05dd",  # ם
        0x94: "\u05e2",  # ע
    }
    uni_to_code: Dict[str, int] = {v: k for k, v in code_to_unicode.items()}

    def encode_hex(text: str) -> bytes:
        raw = bytearray()
        for ch in text:
            if ch in uni_to_code:
                raw.append(uni_to_code[ch])
            else:
                raw.append(ord(ch))
        return b"<" + raw.hex().upper().encode("ascii") + b">"

    # Build ToUnicode CMap stream
    bfchar_lines = [
        f"<{code:02X}> <{ord(uni):04X}>" for code, uni in sorted(code_to_unicode.items())
    ]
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

    # Logical lines converted to visual display order (exact simulation of PDF visual layout)
    ar_visual = get_display("مرحبا Hello 2025 بالعالم")
    he_visual = get_display("שלום World 42 עולם")
    en_visual = "Plain English Summary 2025"

    # Build content stream: place each glyph using separate Tj so layout engine clusters them
    # Use distinct word counts/offsets per line so borderless-table detection treats them as prose.
    content_ops: List[bytes] = []
    for y_pos, x_start, text in (
        (700, 72.0, ar_visual),
        (660, 72.0, he_visual),
        (620, 72.0, en_visual),
    ):
        x = x_start
        for ch in text:
            if ch == " ":
                x += 4.5
                continue
            glyph_w = 5.5 if ch.isascii() else 6.8
            content_ops.append(
                f"BT /F1 12 Tf {x:.1f} {y_pos:.1f} Td ".encode("ascii")
                + encode_hex(ch)
                + b" Tj ET\n"
            )
            x += glyph_w + 0.5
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
# 1. Character Inspection & Direction Detection Tests
# ==============================================================================


def test_bidi_character_helpers() -> None:
    assert bidi_class("A") == "L"
    assert bidi_class("\u05d0") == "R"   # Hebrew Alef
    assert bidi_class("\u0627") == "AL"  # Arabic Alef
    assert bidi_class("5") == "EN"
    assert bidi_class("\u0665") == "AN"  # Arabic-Indic digit 5
    assert bidi_class("") == "ON"

    assert is_rtl_char("\u05e9") is True
    assert is_rtl_char("\u0645") is True
    assert is_rtl_char("A") is False
    assert is_rtl_char("1") is False

    assert has_rtl_chars("Hello") is False
    assert has_rtl_chars("Hello שלום") is True
    assert has_rtl_chars(f"a{RLI}b{PDI}") is True

    assert has_arabic_chars("مرحبا") is True
    assert has_arabic_chars("שלום") is False
    assert has_hebrew_chars("שלום") is True
    assert has_hebrew_chars("مرحبا") is False

    assert mirror_char("(") == ")"
    assert mirror_char(")") == "("
    assert mirror_char("[") == "]"
    assert mirror_char("]") == "["
    assert mirror_char("«") == "»"
    assert mirror_char("A") == "A"


def test_detect_base_direction_p2_p3_and_isolates() -> None:
    assert detect_base_direction("") == "L"
    assert detect_base_direction("", default="R") == "R"
    assert detect_base_direction("12345 !@#", default="L") == "L"
    assert detect_base_direction("12345 !@#", default="R") == "R"
    assert detect_base_direction("Hello שלום") == "L"
    assert detect_base_direction("שלום Hello") == "R"
    assert detect_base_direction("مرحبا Hello") == "R"
    # Leading isolated RTL span must be skipped per UAX #9 P2
    assert detect_base_direction(f"{RLI}שלום{PDI} Hello") == "L"
    assert detect_base_direction(f"{LRI}Hello{PDI} مرحبا") == "R"
    assert detect_base_direction(f"{FSI}שלום{PDI} English") == "L"
    # Invalid direction raises ValueError
    with pytest.raises(ValueError, match="base_direction"):
        resolve_bidi_paragraph("abc", base_direction="invalid")
    with pytest.raises(ValueError, match="base_direction"):
        reorder_visual_text_to_logical("שלום", base_direction="invalid")
    with pytest.raises(ValueError, match="base_direction"):
        resolve_visual_run_levels(["שלום"], base_direction="invalid")


# ==============================================================================
# 2. UAX #9 Logical-to-Visual Resolution Tests
# ==============================================================================


def test_uax9_pure_and_mixed_arabic_hebrew() -> None:
    # Pure LTR
    res_ltr = resolve_bidi_paragraph("Hello World 123")
    assert res_ltr.base_direction == "L"
    assert res_ltr.base_level == 0
    assert res_ltr.visual_text == "Hello World 123"
    assert len(res_ltr.runs) == 1
    assert res_ltr.runs[0].is_rtl is False

    # Empty paragraph
    res_empty = resolve_bidi_paragraph("")
    assert res_empty.visual_text == ""
    assert res_empty.levels == ()
    assert res_empty.visual_order == ()
    assert res_empty.runs == ()

    # Pure Hebrew
    assert get_display("שלום") == "םולש"
    res_he = resolve_bidi_paragraph("שלום")
    assert res_he.base_direction == "R"
    assert res_he.base_level == 1
    assert res_he.levels == (1, 1, 1, 1)
    assert res_he.runs[0].is_rtl is True

    # Pure Arabic
    assert get_display("مرحبا") == "ابحرم"

    # Mixed Arabic + English + numbers
    mixed_ar = "مرحبا Hello 2025 بالعالم"
    assert get_display(mixed_ar) == "ملاعلاب Hello 2025 ابحرم"

    # Mixed Hebrew + English + numbers
    mixed_he = "שלום World 42 עולם"
    assert get_display(mixed_he) == "םלוע World 42 םולש"


def test_uax9_weak_rules_numbers_separators_terminators() -> None:
    # W2: European digits after Arabic letter become AN (level 2, kept LTR)
    assert get_display("السنة 2025") == "2025 ةنسلا"
    # Arabic-Indic digits (AN) stay LTR within RTL paragraph
    assert get_display("رقم ١٢٣") == "١٢٣ مقر"
    # W4: Single CS/ES between EN..EN or AN..AN
    # Per UAX #9 W2/W4: after AL, digits become AN; CS applies to AN..AN, ES applies only to EN..EN.
    assert get_display("السعر 12.50") == "12.50 رعسلا"
    assert get_display("رقم 1,000") == "1,000 مقر"
    assert get_display("عدد 1+2") == "2+1 ددع"
    assert get_display("כמות 1+2") == "1+2 תומכ"
    # W5: Currency terminator adjacent to EN
    assert get_display("שלום $100 עולם") == "םלוע $100 םולש"
    assert get_display("מחיר 50% היום") == "םויה 50% ריחמ"
    # W7: EN after L becomes L inside RTL paragraph
    assert get_display("אמר Test 123 כאן") == "ןאכ Test 123 רמא"


def test_uax9_paired_brackets_and_mirroring_n0_l4() -> None:
    # RTL paragraph with LTR inside parens -> outer parens mirror to RTL (level 1)
    assert get_display("שלום (Hello) עולם") == "םלוע (Hello) םולש"
    # LTR paragraph with RTL inside parens -> outer parens stay LTR (level 0)
    assert get_display("Say (שלום) now") == "Say (םולש) now"
    # RTL paragraph with RTL inside parens
    assert get_display("אמר (שלום) עכשיו") == "וישכע (םולש) רמא"
    # Single unmirrored flag check
    assert get_display("(שלום)", base_direction="R", apply_mirroring=False) == ")םולש("
    assert get_display("(שלום)", base_direction="R", apply_mirroring=True) == "(םולש)"
    # Nested brackets
    assert get_display("אמר [שלום (Hello)] כאן") == "ןאכ [(Hello) םולש] רמא"
    # Canonical bracket equivalence U+2329 <-> U+3009
    assert get_display("אמר \u2329שלום\u3009 כאן") == "ןאכ \u3008םולש\u232a רמא"


def test_uax9_explicit_controls_isolates_and_depth_guard() -> None:
    # Explicit override RLO reverses ASCII characters
    assert get_display(f"{RLO}ABC{PDF}") == "CBA"
    # Explicit override LRO keeps RTL characters left-to-right
    assert get_display(f"{LRO}שלום{PDF}", base_direction="R") == "שלום"
    # Explicit embedding RLE / LRE
    assert get_display(f"start {RLE}שלום 1{PDF} end") == "start 1 םולש end"
    # Isolates LRI / RLI / FSI .. PDI prevent bleeding across runs
    assert get_display(f"{FSI}مرحبا{PDI} - {FSI}Hello{PDI}", base_direction="L") == "ابحرم - Hello"
    assert get_display(f"{RLI}א{PDI} {RLI}ב{PDI}", base_direction="L") == "א ב"
    assert get_display(f"{LRI}a + b{PDI} שלום", base_direction="R") == "םולש a + b"
    # Strip explicit controls optional flag
    raw_with_controls = resolve_bidi_paragraph(f"{RLO}AB{PDF}", strip_explicit=False)
    assert RLO in raw_with_controls.visual_text
    assert PDF in raw_with_controls.visual_text
    stripped = resolve_bidi_paragraph(f"{RLO}AB{PDF}", strip_explicit=True)
    assert stripped.visual_text == "BA"

    # Deep nesting beyond MAX_BIDI_DEPTH (125) must not crash or overflow stack
    deep = (RLE * (MAX_BIDI_DEPTH + 10)) + "abc" + (PDF * (MAX_BIDI_DEPTH + 10))
    assert get_display(deep) in ("abc", "cba")
    deep_iso = (RLI * (MAX_BIDI_DEPTH + 5)) + "שלום" + (PDI * (MAX_BIDI_DEPTH + 5))
    assert get_display(deep_iso) == "םולש"


def test_uax9_combining_marks_l3_and_multiline_l1() -> None:
    # Arabic base letter + Fatha (NSM U+064E): combining mark stays AFTER its base char
    arabic_with_harakat = "\u0645\u064e\u0631\u0652\u062d\u064e\u0628\u064b\u0627"  # مَرْحَبًا
    vis_ar = get_display(arabic_with_harakat)
    # Last base char م followed immediately by Fatha \u064e
    assert vis_ar.endswith("\u0645\u064e")
    assert vis_ar.startswith("\u0627")

    # Hebrew Shin + Qamats (NSM U+05B8) + Lamed + Vav + Final Mem
    hebrew_niqqud = "\u05e9\u05b8\u05dc\u05d5\u05b9\u05dd"  # שָׁלוֹם (simplified)
    vis_he = get_display(hebrew_niqqud)
    assert vis_he.endswith("\u05e9\u05b8")
    assert vis_he.startswith("\u05dd")

    # L1: trailing whitespace resets to base level
    res_ws = resolve_bidi_paragraph("Hello שלום   ", base_direction="L")
    assert res_ws.levels[-1] == 0
    assert res_ws.visual_text.endswith("   ")

    # Multi-paragraph get_display preserves \r\n, \n, and \u2029
    multi = "שלום\nHello\r\nمرحبا\u2029World"
    assert get_display(multi) == "םולש\nHello\r\nابحرم\u2029World"
    assert get_display("") == ""


# ==============================================================================
# 3. Visual-to-Logical Involution & Layout Clustering Integration Tests
# ==============================================================================


@pytest.mark.parametrize(
    "logical",
    [
        "مرحبا",
        "שלום",
        "مرحبا Hello 2025 بالعالم",
        "שלום World 42 עולם",
        "אמר (שלום) עכשיו",
        "שלום (Hello) עולם",
        "Say (שלום) now",
        "The word שלום עולם means peace",
        "\u0645\u064e\u0631\u0652\u062d\u064e\u0628\u064b\u0627",
        "Plain English 123",
    ],
)
def test_visual_to_logical_involution(logical: str) -> None:
    base_dir = detect_base_direction(logical)
    visual = get_display(logical, base_direction=base_dir)
    recovered = reorder_visual_text_to_logical(visual, base_direction=base_dir)
    assert recovered == logical


def test_visual_token_helpers_and_infer_direction() -> None:
    assert infer_visual_direction(["123", "..."], default="R") == "R"
    assert infer_visual_direction(["123", "..."], default="L") == "L"
    assert infer_visual_direction(["Hello", "World"]) == "L"
    assert infer_visual_direction(["םולש", "םלוע"]) == "R"
    assert infer_visual_direction(["םלוע", "Hello", "םולש"]) == "R"
    assert infer_visual_direction(["Hello", "םולש", "world"]) == "L"
    assert infer_visual_direction(["مرحبا", "a"]) == "R"  # more RTL than LTR chars

    assert reorder_visual_token_strings([]) == ""
    assert reorder_visual_token_strings(["שלום"]) == "שלום"
    assert reorder_visual_token_strings(["Hello", "World"]) == "HelloWorld"
    # Multi-char visual token mix: visual ["עולם", "(", "שלום", ")"] -> logical "(שלום)עולם"
    assert reorder_visual_token_strings(["עולם", "(", "שלום", ")"]) == "(שלום)עולם"
    assert reorder_visual_runs_to_logical(["only"], lambda s: s) == ["only"]
    assert reorder_visual_runs_to_logical(["Hello", "World"], lambda s: s) == ["Hello", "World"]


def test_cluster_rtl_words_and_lines() -> None:
    # 1. Pure Hebrew glyphs placed visually left-to-right: ם ו ל ש -> שלום
    he_glyphs = _make_glyphs_ltr("םולש", start_x=100.0, y=700.0, step_x=7.0)
    he_words = cluster_characters_to_words(he_glyphs, page_height=792.0)
    assert len(he_words) == 1
    assert he_words[0].text == "שלום"

    # 2. Mixed Arabic + English + digits line laid out visually left-to-right
    visual_ar_line = get_display("مرحبا Hello 2025 بالعالم")
    ar_glyphs = _make_glyphs_ltr(visual_ar_line, start_x=72.0, y=700.0, step_x=7.0)
    ar_words = cluster_characters_to_words(ar_glyphs, page_height=792.0)
    ar_lines = cluster_words_to_lines(ar_words)
    assert len(ar_lines) == 1
    assert ar_lines[0].text == "مرحبا Hello 2025 بالعالم"
    assert ar_lines[0].is_rtl is True

    # 3. LTR English sentence with embedded visual Hebrew phrase
    visual_mixed_ltr = get_display("The word שלום עולם means peace", base_direction="L")
    ltr_glyphs = _make_glyphs_ltr(visual_mixed_ltr, start_x=72.0, y=650.0, step_x=7.0)
    ltr_words = cluster_characters_to_words(ltr_glyphs, page_height=792.0)
    ltr_lines = cluster_words_to_lines(ltr_words)
    assert len(ltr_lines) == 1
    assert ltr_lines[0].text == "The word שלום עולם means peace"
    assert ltr_lines[0].is_rtl is False

    # 4. Standalone mirrored brackets as separate words do not mutate caller TextWord objects
    paren_words = [
        TextWord("וישכע", BoundingBox(50, 100, 80, 112), 110, "Helv", 12, Color.black()),
        TextWord("(", BoundingBox(85, 100, 90, 112), 110, "Helv", 12, Color.black()),
        TextWord("םולש", BoundingBox(95, 100, 125, 112), 110, "Helv", 12, Color.black()),
        TextWord(")", BoundingBox(130, 100, 135, 112), 110, "Helv", 12, Color.black()),
        TextWord("רמא", BoundingBox(140, 100, 165, 112), 110, "Helv", 12, Color.black()),
    ]
    paren_lines = cluster_words_to_lines(paren_words)
    assert len(paren_lines) == 1
    assert paren_lines[0].text == "רמא ( םולש ) וישכע"
    assert paren_words[1].text == "("  # Original caller word unmutated
    assert paren_words[3].text == ")"

    # 5. Multi-column gap still splits before bidi reordering
    col_words = [
        TextWord("שלום", BoundingBox(50, 100, 90, 112), 110, "Helv", 12, Color.black()),
        TextWord("עולם", BoundingBox(95, 100, 135, 112), 110, "Helv", 12, Color.black()),
        # 165pt column gap (> 30pt threshold)
        TextWord("Hello", BoundingBox(300, 100, 340, 112), 110, "Helv", 12, Color.black()),
    ]
    col_lines = cluster_words_to_lines(col_words)
    assert len(col_lines) == 2
    assert col_lines[0].is_rtl is True
    assert col_lines[1].is_rtl is False

    # 6. apply_bidi=False preserves raw visual order
    raw_lines = cluster_words_to_lines(ar_words, apply_bidi=False)
    assert raw_lines[0].is_rtl is False


# ==============================================================================
# 4. Emitters & End-to-End Arabic/Hebrew PDF Conversion Tests
# ==============================================================================


def test_emitters_rtl_direction_flags() -> None:
    ar_para = Paragraph(
        runs=[TextRun("مرحبا Hello 2025 بالعالم", "Arial", 12.0, Color.black())],
        bbox=BoundingBox(72, 72, 500, 90),
    )
    ltr_para = Paragraph(
        runs=[TextRun("Pure English text", "Arial", 12.0, Color.black())],
        bbox=BoundingBox(72, 100, 500, 118),
    )
    doc = DocumentIR(pages=[DocumentPage(1, 612.0, 792.0, blocks=[ar_para, ltr_para])])

    # DOCX: <w:bidi/> and <w:rtl/> + w:cs only on RTL paragraph/run
    docx_bytes = DocxEmitter().emit(doc)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")
    ET.fromstring(doc_xml)
    assert doc_xml.count("<w:bidi/>") == 1
    assert doc_xml.count("<w:rtl/>") == 1
    assert 'w:cs="Arial"' in doc_xml
    assert "مرحبا Hello 2025 بالعالم" in doc_xml

    # PPTX: rtl="1" and <a:cs/> only on RTL paragraph/run
    pptx_bytes = PptxEmitter().emit(doc)
    with zipfile.ZipFile(io.BytesIO(pptx_bytes)) as zf:
        s1_xml = zf.read("ppt/slides/slide1.xml").decode("utf-8")
    ET.fromstring(s1_xml)
    assert s1_xml.count('rtl="1"') == 1
    assert s1_xml.count('<a:cs typeface="Arial"/>') == 1

    # HTML flow & canvas
    flow_html = FlowHTMLRenderer().render_body(doc)
    assert flow_html.count('dir="rtl"') == 1
    assert "مرحبا Hello 2025 بالعالم" in flow_html

    canvas_html = CanvasHTMLRenderer().render_body(doc)
    assert canvas_html.count('dir="rtl"') == 1
    assert "مرحبا Hello 2025 بالعالم" in canvas_html

    # HTML flow list items
    list_para = Paragraph(
        runs=[TextRun("• שלום עולם", "Arial", 12.0, Color.black())],
        list_marker="•",
    )
    list_html = FlowHTMLRenderer().render_list([list_para], "ul")
    assert '<li dir="rtl">' in list_html


def test_end_to_end_bidi_pdf_to_docx_pptx_html_md() -> None:
    pdf_bytes = _build_synthetic_bidi_pdf()

    expected_ar = "مرحبا Hello 2025 بالعالم"
    expected_he = "שלום World 42 עולם"
    expected_en = "Plain English Summary 2025"

    # DOCX
    docx_bytes = convert_bytes(pdf_bytes, output_format="docx", mode=ConversionMode.FLOW)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        docx_xml = zf.read("word/document.xml").decode("utf-8")
    ET.fromstring(docx_xml)
    assert expected_ar in docx_xml
    assert expected_he in docx_xml
    assert expected_en in docx_xml
    assert docx_xml.count("<w:bidi/>") == 2
    assert docx_xml.count("<w:rtl/>") == 2

    # Verify OOXML <w:pPr> ordering: <w:bidi/> precedes <w:spacing> and <w:jc>
    ns_w = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    docx_root = ET.fromstring(docx_xml)
    for ppr in docx_root.findall(".//w:pPr", ns_w):
        tags = [child.tag.split("}")[-1] for child in list(ppr)]
        if "bidi" in tags:
            b_idx = tags.index("bidi")
            if "spacing" in tags:
                assert b_idx < tags.index("spacing")
            if "jc" in tags:
                assert b_idx < tags.index("jc")

    # PPTX
    pptx_bytes = convert_bytes(pdf_bytes, output_format="pptx", mode=ConversionMode.CANVAS)
    with zipfile.ZipFile(io.BytesIO(pptx_bytes)) as zf:
        s1_xml = zf.read("ppt/slides/slide1.xml").decode("utf-8")
    ET.fromstring(s1_xml)
    assert expected_ar in s1_xml
    assert expected_he in s1_xml
    assert expected_en in s1_xml
    assert s1_xml.count('rtl="1"') == 2

    # HTML (flow & canvas)
    html_flow = convert_bytes(pdf_bytes, output_format="html", mode=ConversionMode.FLOW).decode("utf-8")
    assert expected_ar in html_flow
    assert expected_he in html_flow
    assert html_flow.count('dir="rtl"') == 2

    html_canvas = convert_bytes(pdf_bytes, output_format="html", mode=ConversionMode.CANVAS).decode("utf-8")
    assert expected_ar in html_canvas
    assert expected_he in html_canvas
    assert html_canvas.count('dir="rtl"') == 2

    # Markdown
    md_text = convert_bytes(pdf_bytes, output_format="md", mode=ConversionMode.FLOW).decode("utf-8")
    assert expected_ar in md_text
    assert expected_he in md_text
    assert expected_en in md_text
