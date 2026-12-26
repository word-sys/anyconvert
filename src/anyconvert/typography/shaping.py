"""Pure-Python Arabic letter joining, contextual analysis, and Presentation Forms shaping.

Implements Unicode Arabic cursive joining (UAX / Unicode Standard §9.2) using only the
Python standard library:
- Joining types: Dual (D), Right (R), Left (L), Join-Causing (C), Transparent (T),
  and Non-Joining (U).
- Contextual forms: isolated, final, initial, and medial via Unicode Arabic
  Presentation Forms-B (U+FE80..U+FEF4) and extended Persian/Urdu Forms-A.
- Mandatory Lam-Alef ligatures (U+FEF5..U+FEFC) with transparent harakat support.
- Harakat transparency, tatweel joining, ZWJ/ZWNJ join controls, unshaping back to
  canonical Arabic (U+0600..U+06FF), and visual-order detection for PDF extraction.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple
import unicodedata

from anyconvert.typography.bidi import get_display, has_arabic_chars


class JoiningType(str, Enum):
    """Unicode Arabic cursive joining type."""

    DUAL = "D"
    RIGHT = "R"
    LEFT = "L"
    JOIN_CAUSING = "C"
    TRANSPARENT = "T"
    NON_JOINING = "U"


class ArabicForm(str, Enum):
    """Contextual glyph form for Arabic cursive shaping."""

    ISOLATED = "isolated"
    FINAL = "final"
    INITIAL = "initial"
    MEDIAL = "medial"


@dataclass(frozen=True, slots=True)
class ArabicLetterForms:
    """Presentation form glyphs for an Arabic letter."""

    isolated: str
    final: Optional[str] = None
    initial: Optional[str] = None
    medial: Optional[str] = None

    def get(self, form: ArabicForm) -> str:
        """Return the glyph for the requested form, falling back to isolated."""
        if form == ArabicForm.MEDIAL and self.medial is not None:
            return self.medial
        if form == ArabicForm.INITIAL and self.initial is not None:
            return self.initial
        if form == ArabicForm.FINAL and self.final is not None:
            return self.final
        return self.isolated


# Joining control and elongation characters
TATWEEL: str = "\u0640"
ZWJ: str = "\u200d"
ZWNJ: str = "\u200c"

# Standard Arabic Presentation Forms-B (U+FE80..U+FEF4) and extended Forms-A
ARABIC_SHAPING_TABLE: Dict[str, ArabicLetterForms] = {
    # Standard Arabic letters (U+0621..U+064A)
    "\u0621": ArabicLetterForms("\ufe80"),                                    # Hamza
    "\u0622": ArabicLetterForms("\ufe81", "\ufe82"),                          # Alef with Madda above
    "\u0623": ArabicLetterForms("\ufe83", "\ufe84"),                          # Alef with Hamza above
    "\u0624": ArabicLetterForms("\ufe85", "\ufe86"),                          # Waw with Hamza above
    "\u0625": ArabicLetterForms("\ufe87", "\ufe88"),                          # Alef with Hamza below
    "\u0626": ArabicLetterForms("\ufe89", "\ufe8a", "\ufe8b", "\ufe8c"),      # Yeh with Hamza above
    "\u0627": ArabicLetterForms("\ufe8d", "\ufe8e"),                          # Alef
    "\u0628": ArabicLetterForms("\ufe8f", "\ufe90", "\ufe91", "\ufe92"),      # Beh
    "\u0629": ArabicLetterForms("\ufe93", "\ufe94"),                          # Teh Marbuta
    "\u062a": ArabicLetterForms("\ufe95", "\ufe96", "\ufe97", "\ufe98"),      # Teh
    "\u062b": ArabicLetterForms("\ufe99", "\ufe9a", "\ufe9b", "\ufe9c"),      # Theh
    "\u062c": ArabicLetterForms("\ufe9d", "\ufe9e", "\ufe9f", "\ufea0"),      # Jeem
    "\u062d": ArabicLetterForms("\ufea1", "\ufea2", "\ufea3", "\ufea4"),      # Hah
    "\u062e": ArabicLetterForms("\ufea5", "\ufea6", "\ufea7", "\ufea8"),      # Khah
    "\u062f": ArabicLetterForms("\ufea9", "\ufeaa"),                          # Dal
    "\u0630": ArabicLetterForms("\ufeab", "\ufeac"),                          # Thal
    "\u0631": ArabicLetterForms("\ufead", "\ufeae"),                          # Reh
    "\u0632": ArabicLetterForms("\ufeaf", "\ufeb0"),                          # Zain
    "\u0633": ArabicLetterForms("\ufeb1", "\ufeb2", "\ufeb3", "\ufeb4"),      # Seen
    "\u0634": ArabicLetterForms("\ufeb5", "\ufeb6", "\ufeb7", "\ufeb8"),      # Sheen
    "\u0635": ArabicLetterForms("\ufeb9", "\ufeba", "\ufebb", "\ufebc"),      # Sad
    "\u0636": ArabicLetterForms("\ufebd", "\ufebe", "\ufebf", "\ufec0"),      # Dad
    "\u0637": ArabicLetterForms("\ufec1", "\ufec2", "\ufec3", "\ufec4"),      # Tah
    "\u0638": ArabicLetterForms("\ufec5", "\ufec6", "\ufec7", "\ufec8"),      # Zah
    "\u0639": ArabicLetterForms("\ufec9", "\ufeca", "\ufecb", "\ufecc"),      # Ain
    "\u063a": ArabicLetterForms("\ufecd", "\ufece", "\ufecf", "\ufed0"),      # Ghain
    "\u0641": ArabicLetterForms("\ufed1", "\ufed2", "\ufed3", "\ufed4"),      # Feh
    "\u0642": ArabicLetterForms("\ufed5", "\ufed6", "\ufed7", "\ufed8"),      # Qaf
    "\u0643": ArabicLetterForms("\ufed9", "\ufeda", "\ufedb", "\ufedc"),      # Kaf
    "\u0644": ArabicLetterForms("\ufedd", "\ufede", "\ufedf", "\ufee0"),      # Lam
    "\u0645": ArabicLetterForms("\ufee1", "\ufee2", "\ufee3", "\ufee4"),      # Meem
    "\u0646": ArabicLetterForms("\ufee5", "\ufee6", "\ufee7", "\ufee8"),      # Noon
    "\u0647": ArabicLetterForms("\ufee9", "\ufeea", "\ufeeb", "\ufeec"),      # Heh
    "\u0648": ArabicLetterForms("\ufeed", "\ufeee"),                          # Waw
    "\u0649": ArabicLetterForms("\ufeef", "\ufef0"),                          # Alef Maksura
    "\u064a": ArabicLetterForms("\ufef1", "\ufef2", "\ufef3", "\ufef4"),      # Yeh
    # Extended Persian / Urdu / Arabic Presentation Forms-A
    "\u0671": ArabicLetterForms("\ufb50", "\ufb51"),                          # Alef Wasla
    "\u0679": ArabicLetterForms("\ufb66", "\ufb67", "\ufb68", "\ufb69"),      # Tteh
    "\u067e": ArabicLetterForms("\ufb56", "\ufb57", "\ufb58", "\ufb59"),      # Peh
    "\u0686": ArabicLetterForms("\ufb7a", "\ufb7b", "\ufb7c", "\ufb7d"),      # Tcheh
    "\u0688": ArabicLetterForms("\ufb88", "\ufb89"),                          # Ddal
    "\u0691": ArabicLetterForms("\ufb8c", "\ufb8d"),                          # Rreh
    "\u0698": ArabicLetterForms("\ufb8a", "\ufb8b"),                          # Jeh
    "\u06a4": ArabicLetterForms("\ufb6a", "\ufb6b", "\ufb6c", "\ufb6d"),      # Veh
    "\u06a9": ArabicLetterForms("\ufb8e", "\ufb8f", "\ufb90", "\ufb91"),      # Keheh
    "\u06af": ArabicLetterForms("\ufb92", "\ufb93", "\ufb94", "\ufb95"),      # Gaf
    "\u06ba": ArabicLetterForms("\ufb9e", "\ufb9f"),                          # Noon Ghunna
    "\u06be": ArabicLetterForms("\ufbaa", "\ufbab", "\ufbac", "\ufbad"),      # Heh Doachashmee
    "\u06c0": ArabicLetterForms("\ufba4", "\ufba5"),                          # Heh with Yeh above
    "\u06c1": ArabicLetterForms("\ufba6", "\ufba7", "\ufba8", "\ufba9"),      # Heh Goal
    "\u06cc": ArabicLetterForms("\ufbfc", "\ufbfd", "\ufbfe", "\ufbff"),      # Farsi Yeh
    "\u06d2": ArabicLetterForms("\ufbae", "\ufbaf"),                          # Yeh Barree
}

# Mandatory Lam + Alef ligatures: alef_variant -> (isolated_glyph, final_glyph)
LAM_ALEF_LIGATURES: Dict[str, Tuple[str, str]] = {
    "\u0622": ("\ufef5", "\ufef6"),  # Lam with Alef with Madda above
    "\u0623": ("\ufef7", "\ufef8"),  # Lam with Alef with Hamza above
    "\u0625": ("\ufef9", "\ufefa"),  # Lam with Alef with Hamza below
    "\u0627": ("\ufefb", "\ufefc"),  # Lam with Alef
}

# Combined Shadda + Harakat presentation ligatures (reverse normalization)
_COMBINED_SHADDA_MAP: Dict[str, str] = {
    "\ufc5e": "\u0651\u064c",  # Shadda + Dammatan
    "\ufc5f": "\u0651\u064d",  # Shadda + Kasratan
    "\ufc60": "\u0651\u064e",  # Shadda + Fatha
    "\ufc61": "\u0651\u064f",  # Shadda + Damma
    "\ufc62": "\u0651\u0650",  # Shadda + Kasra
    "\ufc63": "\u0651\u0670",  # Shadda + Superscript Alef
}

# Precompute reverse lookup tables
_PRESENTATION_TO_BASE: Dict[str, str] = {}
_PRESENTATION_TO_FORM: Dict[str, ArabicForm] = {}
_PRESENTATION_JOINING: Dict[str, JoiningType] = {}

for _base_ch, _forms in ARABIC_SHAPING_TABLE.items():
    _jt = (
        JoiningType.DUAL
        if _forms.initial is not None and _forms.medial is not None
        else (JoiningType.RIGHT if _forms.final is not None else JoiningType.NON_JOINING)
    )
    _PRESENTATION_TO_BASE[_forms.isolated] = _base_ch
    _PRESENTATION_TO_FORM[_forms.isolated] = ArabicForm.ISOLATED
    _PRESENTATION_JOINING[_forms.isolated] = _jt
    if _forms.final is not None:
        _PRESENTATION_TO_BASE[_forms.final] = _base_ch
        _PRESENTATION_TO_FORM[_forms.final] = ArabicForm.FINAL
        _PRESENTATION_JOINING[_forms.final] = _jt
    if _forms.initial is not None:
        _PRESENTATION_TO_BASE[_forms.initial] = _base_ch
        _PRESENTATION_TO_FORM[_forms.initial] = ArabicForm.INITIAL
        _PRESENTATION_JOINING[_forms.initial] = _jt
    if _forms.medial is not None:
        _PRESENTATION_TO_BASE[_forms.medial] = _base_ch
        _PRESENTATION_TO_FORM[_forms.medial] = ArabicForm.MEDIAL
        _PRESENTATION_JOINING[_forms.medial] = _jt

for _alef_ch, (_iso_lig, _fin_lig) in LAM_ALEF_LIGATURES.items():
    _pair = "\u0644" + _alef_ch
    _PRESENTATION_TO_BASE[_iso_lig] = _pair
    _PRESENTATION_TO_BASE[_fin_lig] = _pair
    _PRESENTATION_TO_FORM[_iso_lig] = ArabicForm.ISOLATED
    _PRESENTATION_TO_FORM[_fin_lig] = ArabicForm.FINAL
    _PRESENTATION_JOINING[_iso_lig] = JoiningType.RIGHT
    _PRESENTATION_JOINING[_fin_lig] = JoiningType.RIGHT

for _shadda_lig, _shadda_exp in _COMBINED_SHADDA_MAP.items():
    _PRESENTATION_TO_BASE[_shadda_lig] = _shadda_exp

_COMBINING_CATEGORIES = frozenset({"Mn", "Me", "Cf"})


# ==============================================================================
# Character Inspection Helpers
# ==============================================================================


def is_arabic_harakat(ch: str) -> bool:
    """Return True if ch is an Arabic diacritic / tashkeel / harakat combining mark."""
    if not ch:
        return False
    cp = ord(ch[0])
    return (
        0x0610 <= cp <= 0x061A
        or 0x064B <= cp <= 0x065F
        or cp == 0x0670
        or 0x06D6 <= cp <= 0x06DC
        or 0x06DF <= cp <= 0x06E4
        or 0x06E7 <= cp <= 0x06E8
        or 0x06EA <= cp <= 0x06ED
    )


def get_joining_type(ch: str) -> JoiningType:
    """Return the Unicode Arabic cursive joining type for a single character."""
    if not ch:
        return JoiningType.NON_JOINING
    c = ch[0]
    if c == ZWJ or c == TATWEEL:
        return JoiningType.JOIN_CAUSING
    if c == ZWNJ:
        return JoiningType.NON_JOINING
    if is_arabic_harakat(c) or unicodedata.category(c) in _COMBINING_CATEGORIES:
        return JoiningType.TRANSPARENT

    forms = ARABIC_SHAPING_TABLE.get(c)
    if forms is not None:
        if forms.initial is not None and forms.medial is not None:
            return JoiningType.DUAL
        if forms.final is not None:
            return JoiningType.RIGHT
        return JoiningType.NON_JOINING

    pres_jt = _PRESENTATION_JOINING.get(c)
    if pres_jt is not None:
        return pres_jt

    return JoiningType.NON_JOINING


def detect_presentation_form(ch: str) -> Optional[ArabicForm]:
    """Return the ArabicForm of a Presentation Forms-B/A glyph, or None."""
    if not ch:
        return None
    return _PRESENTATION_TO_FORM.get(ch[0])


def has_arabic_presentation_forms(text: str) -> bool:
    """Return True if text contains any Arabic Presentation Forms glyph in our tables."""
    for ch in text:
        if ch in _PRESENTATION_TO_BASE or ch in _PRESENTATION_TO_FORM:
            return True
    return False


def is_presentation_forms_visual_order(text: str) -> bool:
    """Heuristic check whether Arabic Presentation Forms glyphs are stored in visual order.

    In logical RTL order, transitions advance INITIAL -> MEDIAL/FINAL and
    MEDIAL -> MEDIAL/FINAL. In reversed visual LTR order (common in raw PDF text
    streams), transitions appear as FINAL -> MEDIAL/INITIAL and MEDIAL -> INITIAL.
    """
    logical_hits = 0
    visual_hits = 0
    prev_form: Optional[ArabicForm] = None

    for ch in text:
        if is_arabic_harakat(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        form = _PRESENTATION_TO_FORM.get(ch)
        if form is None:
            prev_form = None
            continue
        if prev_form is not None:
            if prev_form == ArabicForm.INITIAL and form in (ArabicForm.MEDIAL, ArabicForm.FINAL):
                logical_hits += 1
            elif prev_form == ArabicForm.MEDIAL and form == ArabicForm.FINAL:
                logical_hits += 1
            elif prev_form == ArabicForm.FINAL and form in (ArabicForm.MEDIAL, ArabicForm.INITIAL):
                visual_hits += 1
            elif prev_form == ArabicForm.MEDIAL and form == ArabicForm.INITIAL:
                visual_hits += 1
        prev_form = form

    return visual_hits > logical_hits


def unshape_arabic(text: str) -> str:
    """Convert Arabic Presentation Forms-B/A glyphs back to canonical Unicode Arabic."""
    if not text or not has_arabic_presentation_forms(text):
        return text
    return "".join(_PRESENTATION_TO_BASE.get(ch, ch) for ch in text)


# ==============================================================================
# Contextual Analysis and Shaping Engine
# ==============================================================================


def _resolve_unit_joining_types(
    joining_types: Sequence[JoiningType],
    *,
    support_zwj: bool = True,
) -> Tuple[List[bool], List[bool]]:
    """For each unit, compute (connects_prev, connects_next) skipping transparent marks.

    In logical Arabic order, "prev" is the preceding (right-hand) character and "next"
    is the following (left-hand) character.
    """
    n = len(joining_types)
    connects_prev = [False] * n
    connects_next = [False] * n

    def _eff(jt: JoiningType) -> JoiningType:
        if not support_zwj and jt == JoiningType.JOIN_CAUSING:
            # Tatweel still exists in text; only ZWJ bypasses if disabled at call site
            return jt
        return jt

    for i in range(n):
        jt = joining_types[i]
        if jt in (JoiningType.TRANSPARENT, JoiningType.NON_JOINING):
            continue

        # Nearest non-transparent neighbor on the right (previous in logical order)
        prev_jt = JoiningType.NON_JOINING
        j = i - 1
        while j >= 0:
            if joining_types[j] != JoiningType.TRANSPARENT:
                prev_jt = _eff(joining_types[j])
                break
            j -= 1

        # Nearest non-transparent neighbor on the left (next in logical order)
        next_jt = JoiningType.NON_JOINING
        k = i + 1
        while k < n:
            if joining_types[k] != JoiningType.TRANSPARENT:
                next_jt = _eff(joining_types[k])
                break
            k += 1

        prev_can_connect_next = prev_jt in (
            JoiningType.DUAL,
            JoiningType.LEFT,
            JoiningType.JOIN_CAUSING,
        )
        next_can_connect_prev = next_jt in (
            JoiningType.DUAL,
            JoiningType.RIGHT,
            JoiningType.JOIN_CAUSING,
        )

        if jt in (JoiningType.RIGHT, JoiningType.DUAL) and prev_can_connect_next:
            connects_prev[i] = True
        if jt in (JoiningType.LEFT, JoiningType.DUAL) and next_can_connect_prev:
            connects_next[i] = True

    return connects_prev, connects_next


def _form_from_connections(connect_prev: bool, connect_next: bool) -> ArabicForm:
    if connect_prev and connect_next:
        return ArabicForm.MEDIAL
    if connect_prev:
        return ArabicForm.FINAL
    if connect_next:
        return ArabicForm.INITIAL
    return ArabicForm.ISOLATED


def analyze_arabic_forms(
    text: str,
    *,
    support_zwj: bool = True,
) -> List[Tuple[str, Optional[ArabicForm]]]:
    """Analyze contextual Arabic joining forms for each character in text.

    Returns a list of (char, form) pairs matching len(text). Non-Arabic letters,
    harakat, and join controls receive None as their form.
    """
    if not text:
        return []

    joining_types: List[JoiningType] = []
    for ch in text:
        if ch == ZWJ and not support_zwj:
            joining_types.append(JoiningType.TRANSPARENT)
        else:
            joining_types.append(get_joining_type(ch))

    connects_prev, connects_next = _resolve_unit_joining_types(
        joining_types, support_zwj=support_zwj
    )

    result: List[Tuple[str, Optional[ArabicForm]]] = []
    for idx, ch in enumerate(text):
        is_letter = ch in ARABIC_SHAPING_TABLE or ch in _PRESENTATION_TO_FORM
        if is_letter:
            form = _form_from_connections(connects_prev[idx], connects_next[idx])
            result.append((ch, form))
        else:
            result.append((ch, None))
    return result


def shape_arabic(
    text: str,
    *,
    shape_ligatures: bool = True,
    delete_harakat: bool = False,
    delete_tatweel: bool = False,
    support_zwj: bool = True,
    strip_join_controls: bool = False,
) -> str:
    """Shape logical-order Arabic text into connected Presentation Forms-B/A glyphs.

    Idempotent: passing already-shaped text unshapes first and re-shapes cleanly.
    """
    if not text or (not has_arabic_chars(text) and not has_arabic_presentation_forms(text)):
        return text

    # Normalize existing presentation forms so shaping is idempotent
    working = unshape_arabic(text)

    if delete_harakat or delete_tatweel:
        filtered: List[str] = []
        for ch in working:
            if delete_harakat and is_arabic_harakat(ch):
                continue
            if delete_tatweel and ch == TATWEEL:
                continue
            filtered.append(ch)
        working = "".join(filtered)

    if not working:
        return ""

    # Build shaping units, optionally collapsing mandatory Lam-Alef ligatures
    # Each unit: (output_kind, payload, joining_type)
    # output_kind: "char" | "lam_alef"
    units: List[Tuple[str, str, JoiningType]] = []
    i = 0
    n = len(working)
    while i < n:
        ch = working[i]
        if shape_ligatures and ch == "\u0644":
            # Look ahead past transparent combining marks for an Alef variant
            j = i + 1
            intervening: List[str] = []
            while j < n and (
                is_arabic_harakat(working[j])
                or (working[j] != ZWJ and working[j] != ZWNJ and unicodedata.category(working[j]) in _COMBINING_CATEGORIES)
            ):
                intervening.append(working[j])
                j += 1
            if j < n and working[j] in LAM_ALEF_LIGATURES:
                alef_variant = working[j]
                units.append(("lam_alef", alef_variant, JoiningType.RIGHT))
                for mark in intervening:
                    units.append(("char", mark, JoiningType.TRANSPARENT))
                i = j + 1
                continue

        if ch == ZWJ and not support_zwj:
            jt = JoiningType.TRANSPARENT
        else:
            jt = get_joining_type(ch)
        units.append(("char", ch, jt))
        i += 1

    joining_types = [u[2] for u in units]
    connects_prev, connects_next = _resolve_unit_joining_types(
        joining_types, support_zwj=support_zwj
    )

    out: List[str] = []
    for idx, (kind, payload, _) in enumerate(units):
        if kind == "lam_alef":
            iso_lig, fin_lig = LAM_ALEF_LIGATURES[payload]
            out.append(fin_lig if connects_prev[idx] else iso_lig)
            continue

        if strip_join_controls and (payload == ZWJ or payload == ZWNJ):
            continue

        forms = ARABIC_SHAPING_TABLE.get(payload)
        if forms is None:
            out.append(payload)
            continue

        form = _form_from_connections(connects_prev[idx], connects_next[idx])
        out.append(forms.get(form))

    return "".join(out)


def shape_arabic_for_display(
    text: str,
    base_direction: str = "auto",
    *,
    shape_ligatures: bool = True,
    delete_harakat: bool = False,
    delete_tatweel: bool = False,
    apply_mirroring: bool = True,
    strip_explicit: bool = True,
) -> str:
    """Shape logical-order Arabic text and apply UAX #9 bidi reordering for visual display."""
    if not text:
        return ""
    shaped = shape_arabic(
        text,
        shape_ligatures=shape_ligatures,
        delete_harakat=delete_harakat,
        delete_tatweel=delete_tatweel,
    )
    return get_display(
        shaped,
        base_direction=base_direction,
        apply_mirroring=apply_mirroring,
        strip_explicit=strip_explicit,
    )


__all__ = [
    "TATWEEL",
    "ZWJ",
    "ZWNJ",
    "JoiningType",
    "ArabicForm",
    "ArabicLetterForms",
    "ARABIC_SHAPING_TABLE",
    "LAM_ALEF_LIGATURES",
    "is_arabic_harakat",
    "get_joining_type",
    "detect_presentation_form",
    "has_arabic_presentation_forms",
    "is_presentation_forms_visual_order",
    "unshape_arabic",
    "analyze_arabic_forms",
    "shape_arabic",
    "shape_arabic_for_display",
]
