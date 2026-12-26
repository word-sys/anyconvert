"""Comprehensive tests for Arabic letter joining, contextual analysis, and Presentation Forms shaping.

Covers:
- Unicode UCD name verification of every entry in ARABIC_SHAPING_TABLE and LAM_ALEF_LIGATURES.
- Joining types (D, R, C, T, U) and contextual form analysis (isolated, final, initial, medial).
- Standard Arabic words, non-joining Hamza, and extended Persian/Urdu letters.
- Mandatory Lam-Alef ligatures (all 4 variants, isolated & final, with intervening harakat).
- Harakat transparency, tatweel joining, ZWJ/ZWNJ join controls, idempotency, and round-trip unshaping.
- Visual display pipeline (shape_arabic_for_display) and Presentation Forms visual-order detection.
- Layout clustering (cluster.py), TxtCanvasEmitter, and SvgEmitter integration.
"""

from __future__ import annotations

import unicodedata
import xml.etree.ElementTree as ET

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox, Point
from anyconvert.emitters.svg import SvgEmitter
from anyconvert.emitters.txt.canvas import TxtCanvasEmitter
from anyconvert.ir.model import DocumentIR, DocumentPage, Paragraph, TextRun
from anyconvert.layout.cluster import cluster_characters_to_words, cluster_words_to_lines
from anyconvert.pdf.content.interpreter import TextElement
from anyconvert.typography import (
    ARABIC_SHAPING_TABLE,
    LAM_ALEF_LIGATURES,
    TATWEEL,
    ZWJ,
    ZWNJ,
    ArabicForm,
    JoiningType,
    analyze_arabic_forms,
    detect_presentation_form,
    get_joining_type,
    has_arabic_presentation_forms,
    is_arabic_harakat,
    is_presentation_forms_visual_order,
    shape_arabic,
    shape_arabic_for_display,
    unshape_arabic,
)


# ==============================================================================
# 1. Unicode UCD Integrity Tests
# ==============================================================================


def test_shaping_table_matches_unicode_names() -> None:
    """Validate every Presentation Forms-B/A glyph in our tables against unicodedata.name()."""
    for base_ch, forms in ARABIC_SHAPING_TABLE.items():
        base_name = unicodedata.name(base_ch)
        assert "ARABIC LETTER" in base_name, f"Unexpected base char {base_ch!r}: {base_name}"

        for form_enum, suffix in (
            (ArabicForm.ISOLATED, "ISOLATED FORM"),
            (ArabicForm.FINAL, "FINAL FORM"),
            (ArabicForm.INITIAL, "INITIAL FORM"),
            (ArabicForm.MEDIAL, "MEDIAL FORM"),
        ):
            glyph = getattr(forms, form_enum.value)
            if glyph is None:
                continue
            glyph_name = unicodedata.name(glyph)
            assert suffix in glyph_name, (
                f"{base_name} ({form_enum.value}): expected {suffix!r} in {glyph_name!r}"
            )
            assert detect_presentation_form(glyph) == form_enum

    for alef_ch, (iso_lig, fin_lig) in LAM_ALEF_LIGATURES.items():
        iso_name = unicodedata.name(iso_lig)
        fin_name = unicodedata.name(fin_lig)
        assert "LIGATURE LAM WITH ALEF" in iso_name and "ISOLATED FORM" in iso_name
        assert "LIGATURE LAM WITH ALEF" in fin_name and "FINAL FORM" in fin_name
        assert detect_presentation_form(iso_lig) == ArabicForm.ISOLATED
        assert detect_presentation_form(fin_lig) == ArabicForm.FINAL
        assert unshape_arabic(iso_lig) == "\u0644" + alef_ch
        assert unshape_arabic(fin_lig) == "\u0644" + alef_ch


# ==============================================================================
# 2. Joining Types & Contextual Analysis Tests
# ==============================================================================


def test_joining_types_and_harakat_detection() -> None:
    assert get_joining_type("") == JoiningType.NON_JOINING
    assert get_joining_type("A") == JoiningType.NON_JOINING
    assert get_joining_type("\u0621") == JoiningType.NON_JOINING  # Hamza
    assert get_joining_type(ZWNJ) == JoiningType.NON_JOINING
    assert get_joining_type(ZWJ) == JoiningType.JOIN_CAUSING
    assert get_joining_type(TATWEEL) == JoiningType.JOIN_CAUSING
    assert get_joining_type("\u0627") == JoiningType.RIGHT        # Alef
    assert get_joining_type("\u062f") == JoiningType.RIGHT        # Dal
    assert get_joining_type("\u0631") == JoiningType.RIGHT        # Reh
    assert get_joining_type("\u0648") == JoiningType.RIGHT        # Waw
    assert get_joining_type("\u0628") == JoiningType.DUAL         # Beh
    assert get_joining_type("\u0644") == JoiningType.DUAL         # Lam
    assert get_joining_type("\u0645") == JoiningType.DUAL         # Meem
    assert get_joining_type("\u064e") == JoiningType.TRANSPARENT  # Fatha
    assert get_joining_type("\u0651") == JoiningType.TRANSPARENT  # Shadda

    # Presentation forms map back to their base letter's joining type
    assert get_joining_type("\ufe91") == JoiningType.DUAL         # Beh initial
    assert get_joining_type("\ufe8e") == JoiningType.RIGHT        # Alef final
    assert get_joining_type("\ufefb") == JoiningType.RIGHT        # Lam-Alef isolated

    assert is_arabic_harakat("\u064e") is True
    assert is_arabic_harakat("\u064f") is True
    assert is_arabic_harakat("\u0650") is True
    assert is_arabic_harakat("\u0651") is True
    assert is_arabic_harakat("\u0652") is True
    assert is_arabic_harakat("\u0628") is False
    assert is_arabic_harakat("") is False
    assert detect_presentation_form("") is None
    assert detect_presentation_form("A") is None


def test_analyze_arabic_forms_common_words() -> None:
    assert analyze_arabic_forms("") == []

    # مرحبا = م(init) ر(fin) ح(init) ب(med) ا(fin)
    analysis = analyze_arabic_forms("مرحبا")
    assert analysis == [
        ("\u0645", ArabicForm.INITIAL),
        ("\u0631", ArabicForm.FINAL),
        ("\u062d", ArabicForm.INITIAL),
        ("\u0628", ArabicForm.MEDIAL),
        ("\u0627", ArabicForm.FINAL),
    ]

    # ماء = م(init) ا(fin) ء(iso)
    hamza_analysis = analyze_arabic_forms("ماء")
    assert hamza_analysis == [
        ("\u0645", ArabicForm.INITIAL),
        ("\u0627", ArabicForm.FINAL),
        ("\u0621", ArabicForm.ISOLATED),
    ]

    # Mixed text: non-Arabic chars get None
    mixed_analysis = analyze_arabic_forms("Hi مَ!")
    assert mixed_analysis[0] == ("H", None)
    assert mixed_analysis[1] == ("i", None)
    assert mixed_analysis[2] == (" ", None)
    assert mixed_analysis[3] == ("\u0645", ArabicForm.ISOLATED)
    assert mixed_analysis[4] == ("\u064e", None)
    assert mixed_analysis[5] == ("!", None)


def test_shape_arabic_words_and_persian_urdu() -> None:
    # Pure LTR / empty fast path
    assert shape_arabic("") == ""
    assert shape_arabic("Hello World 123") == "Hello World 123"

    # مرحبا -> ﻣﺮﺣﺒﺎ
    assert shape_arabic("مرحبا") == "\ufee3\ufeae\ufea3\ufe92\ufe8e"
    # كتاب -> ﻛﺘﺎﺏ
    assert shape_arabic("كتاب") == "\ufedb\ufe98\ufe8e\ufe8f"
    # مدرسة -> ﻣﺪﺭﺳﺔ
    assert shape_arabic("مدرسة") == "\ufee3\ufeaa\ufead\ufeb3\ufe94"
    # العربية -> ﺍﻟﻌﺮﺑﻴﺔ
    assert shape_arabic("العربية") == "\ufe8d\ufedf\ufecc\ufeae\ufe91\ufef4\ufe94"
    # ماء -> ﻣﺎﺀ
    assert shape_arabic("ماء") == "\ufee3\ufe8e\ufe80"

    # Extended Persian / Urdu letters
    # پژوهش -> ﭘﮋﻭﻫﺶ (Peh init, Jeh fin? Wait: Peh is D, Jeh is R -> connected!)
    assert shape_arabic("\u067e\u0698\u0648\u0647\u0634") == "\ufb58\ufb8b\ufeed\ufeeb\ufeb6"
    # گچپژ -> ﮔﭽﭙﮋ
    assert shape_arabic("\u06af\u0686\u067e\u0698") == "\ufb94\ufb7d\ufb59\ufb8b"
    # Persian کتاب using Keheh (U+06A9)
    assert shape_arabic("\u06a9\u062a\u0627\u0628") == "\ufb90\ufe98\ufe8e\ufe8f"


# ==============================================================================
# 3. Lam-Alef Ligatures, Harakat, Tatweel, ZWJ/ZWNJ & Idempotency Tests
# ==============================================================================


def test_lam_alef_ligatures() -> None:
    # Isolated variants
    assert shape_arabic("\u0644\u0627") == "\ufefb"  # لا
    assert shape_arabic("\u0644\u0623") == "\ufef7"  # لأ
    assert shape_arabic("\u0644\u0625") == "\ufef9"  # لإ
    assert shape_arabic("\u0644\u0622") == "\ufef5"  # لآ

    # Final (connected from preceding dual-joining letter)
    assert shape_arabic("السلام") == "\ufe8d\ufedf\ufeb4\ufefc\ufee1"  # ا ل س ﻼ م
    assert shape_arabic("بالأمس") == "\ufe91\ufe8e\ufef7\ufee3\ufeb2"  # ب ا لأ م س
    assert shape_arabic("الإسلام") == "\ufe8d\ufef9\ufeb3\ufefc\ufee1"  # ا لإ س ﻼ م

    # Intervening harakat stays attached after the Lam-Alef ligature
    assert shape_arabic("\u0644\u064e\u0627") == "\ufefb\u064e"

    # shape_ligatures=False keeps separate Lam + Alef glyphs
    assert shape_arabic("\u0644\u0627", shape_ligatures=False) == "\ufedf\ufe8e"


def test_harakat_tatweel_zwj_zwnj_and_idempotency() -> None:
    # Harakat transparency: letters stay connected across diacritics
    harakat_word = "\u0645\u064e\u0631\u0652\u062d\u064e\u0628\u064b\u0627"  # مَرْحَبًا
    shaped_h = shape_arabic(harakat_word)
    assert shaped_h == "\ufee3\u064e\ufeae\u0652\ufea3\u064e\ufe92\u064b\ufe8e"
    assert shape_arabic(harakat_word, delete_harakat=True) == "\ufee3\ufeae\ufea3\ufe92\ufe8e"
    assert shape_arabic("\u064e", delete_harakat=True) == ""

    # Tatweel join-causing
    tatweel_word = f"\u0645{TATWEEL}\u0631\u062d\u0628\u0627"
    assert shape_arabic(tatweel_word, delete_tatweel=True) == "\ufee3\ufeae\ufea3\ufe92\ufe8e"
    assert TATWEEL in shape_arabic(tatweel_word, delete_tatweel=False)

    # ZWJ forces joining; ZWNJ breaks joining
    assert shape_arabic(f"\u0628{ZWJ}") == f"\ufe91{ZWJ}"
    assert shape_arabic(f"\u0628{ZWJ}", strip_join_controls=True) == "\ufe91"
    assert shape_arabic(f"\u0628{ZWJ}", support_zwj=False, strip_join_controls=True) == "\ufe8f"

    persian_zwnj = f"\u0645\u06cc{ZWNJ}\u062e\u0648\u0627\u0647\u0645"  # می‌خواهم
    shaped_zwnj = shape_arabic(persian_zwnj, strip_join_controls=True)
    # Meem(init) + Farsi Yeh(fin) + Khah(init) + Waw(fin) + Alef(iso) + Heh(init) + Meem(fin)
    assert shaped_zwnj == "\ufee3\ufbfd\ufea7\ufeee\ufe8d\ufeeb\ufee2"

    # Idempotency & round-trip unshaping
    samples = ["مرحبا", "السلام", "العربية", "كتاب", "مدرسة", "بالأمس", harakat_word]
    for s in samples:
        shaped = shape_arabic(s)
        assert shape_arabic(shaped) == shaped
        assert unshape_arabic(shaped) == s

    # Combined Shadda + Harakat presentation ligatures reverse cleanly
    assert unshape_arabic("\ufc60") == "\u0651\u064e"
    assert unshape_arabic("\ufc5e") == "\u0651\u064c"


# ==============================================================================
# 4. Display Pipeline & Visual-Order Detection Tests
# ==============================================================================


def test_shape_arabic_for_display_and_visual_order_detection() -> None:
    assert shape_arabic_for_display("") == ""
    logical = "السلام 2025"
    display = shape_arabic_for_display(logical)
    # Visually: "2025" (LTR) + " " + isolated Meem + final Lam-Alef + med Seen + fin Lam + iso Alef
    assert display == "2025 \ufee1\ufefc\ufeb4\ufedf\ufe8d"

    # Visual order detection on Presentation Forms-B
    shaped_logical = shape_arabic("السلام")
    shaped_visual = shape_arabic_for_display("السلام")
    assert is_presentation_forms_visual_order(shaped_logical) is False
    assert is_presentation_forms_visual_order(shaped_visual) is True
    assert is_presentation_forms_visual_order("Hello") is False
    assert has_arabic_presentation_forms(shaped_logical) is True
    assert has_arabic_presentation_forms("السلام") is False


# ==============================================================================
# 5. Layout Clustering, TXT Canvas & SVG Emitter Integration Tests
# ==============================================================================


def test_cluster_unshapes_arabic_presentation_forms() -> None:
    # 1. Single-token visual Presentation Forms-B word ("ﻡﻼﺴﻟﺍ") -> canonical "السلام"
    vis_word = shape_arabic_for_display("السلام")
    el_single = TextElement(
        text=vis_word,
        bbox=BoundingBox(100.0, 700.0, 140.0, 712.0),
        origin=Point(100.0, 700.0),
        font_name="Arial",
        font_size=12.0,
        color=Color.black(),
    )
    words_single = cluster_characters_to_words([el_single], page_height=792.0)
    assert len(words_single) == 1
    assert words_single[0].text == "السلام"

    # 2. Per-glyph visual Presentation Forms-B tokens laid out left-to-right -> canonical "السلام"
    glyphs = []
    x = 100.0
    for ch in vis_word:
        glyphs.append(
            TextElement(
                text=ch,
                bbox=BoundingBox(x, 700.0, x + 6.0, 712.0),
                origin=Point(x, 700.0),
                font_name="Arial",
                font_size=12.0,
                color=Color.black(),
            )
        )
        x += 6.8
    words_glyph = cluster_characters_to_words(glyphs, page_height=792.0)
    assert len(words_glyph) == 1
    assert words_glyph[0].text == "السلام"

    # 3. Raw word with apply_bidi=False preserves presentation forms unchanged
    words_raw = cluster_characters_to_words([el_single], page_height=792.0, apply_bidi=False)
    assert words_raw[0].text == vis_word

    # 4. Full line clustering preserves RTL flag on canonical word
    lines = cluster_words_to_lines(words_glyph)
    assert len(lines) == 1
    assert lines[0].text == "السلام"
    assert lines[0].is_rtl is True


def test_txt_canvas_and_svg_arabic_integration() -> None:
    ar_para = Paragraph(
        runs=[TextRun("السلام 2025", "Arial", 12.0, Color.black())],
        bbox=BoundingBox(72.0, 72.0, 260.0, 90.0),
    )
    ltr_para = Paragraph(
        runs=[TextRun("Plain English", "Arial", 12.0, Color.black())],
        bbox=BoundingBox(72.0, 120.0, 260.0, 138.0),
    )
    doc = DocumentIR(pages=[DocumentPage(1, 612.0, 792.0, blocks=[ar_para, ltr_para])])

    # TxtCanvasEmitter renders Arabic connected and visually ordered
    canvas_text = TxtCanvasEmitter().emit(doc).decode("utf-8")
    expected_display = shape_arabic_for_display("السلام 2025")
    assert expected_display in canvas_text
    assert "Plain English" in canvas_text

    # SvgEmitter emits direction="rtl" only on RTL <text> elements
    svg_xml = SvgEmitter().emit(doc).decode("utf-8")
    ET.fromstring(svg_xml)
    assert svg_xml.count('direction="rtl"') == 1
    assert "السلام 2025" in svg_xml
    assert "Plain English" in svg_xml
