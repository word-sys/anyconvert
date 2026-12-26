"""Pure-Python CJK (Chinese, Japanese, Korean) typography and Kinsoku Shori line breaking.

Implements JIS X 4051 / W3C JLREQ line-breaking rules and space-free CJK clustering
using only the Python standard library (unicodedata):
- Script classification for CJK Ideographs, Hiragana, Katakana, Hangul, Bopomofo,
  and CJK/Fullwidth punctuation.
- East Asian display width measurement (narrow=1, wide/fullwidth=2, combining=0).
- Kinsoku Shori rules: line-start prohibited (Gyoto Kinsoku), line-end prohibited
  (Gyomatsu Kinsoku), inseparable characters (Bunri Kinshi), and hanging punctuation
  (Burasage).
- Space-insertion heuristics for clustering CJK glyphs and reflowing wrapped lines
  without inserting spurious ASCII spaces while preserving Korean and Latin spacing.
"""

from __future__ import annotations

from typing import Callable, FrozenSet, List, Optional, Sequence
import unicodedata

# Gyoto Kinsoku: characters prohibited from starting a wrapped line
KINSOKU_LINE_START_PROHIBITED: FrozenSet[str] = frozenset(
    # Closing brackets and quotes
    "」』）】〕〉》｝］〗〙〛｠｣)]}"
    # Terminators, commas, and sentence punctuation
    "、。，．.,:;!?！？｡､"
    # Middle dots, prolonged sound, iteration marks
    "・･ー々〆〇ヽヾゝゞ"
    # Small Japanese kana (sokuon and yoon)
    "ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヵヶ"
    # Dashes, waves, and ellipses
    "‐‑–—―〜～…‥"
)

# Gyomatsu Kinsoku: characters prohibited from ending a wrapped line
KINSOKU_LINE_END_PROHIBITED: FrozenSet[str] = frozenset(
    # Opening brackets and quotes
    "「『（【〔〈《｛［〖〘〚｟｢([{"
    # Prefix currency and symbol signs
    "¥￥$£€〒＃"
)

# Bunri Kinshi: characters that must not be split across lines when repeated
KINSOKU_INSEPARABLE: FrozenSet[str] = frozenset("—―…‥〳〴〵")

# Burasage: punctuation permitted to hang past the right margin
KINSOKU_HANGING_PUNCTUATION: FrozenSet[str] = frozenset("、。，．.,")

_LATIN_WORD_CONNECTORS: FrozenSet[str] = frozenset("'_-")
_COMBINING_CATEGORIES: FrozenSet[str] = frozenset({"Mn", "Me", "Cf"})


# ==============================================================================
# Character & Script Classification Helpers
# ==============================================================================


def is_cjk_ideograph(ch: str) -> bool:
    """Return True if ch is a CJK Unified or Compatibility Ideograph (Hanzi/Kanji/Hanja)."""
    if not ch:
        return False
    cp = ord(ch[0])
    return (
        0x4E00 <= cp <= 0x9FFF      # CJK Unified Ideographs
        or 0x3400 <= cp <= 0x4DBF   # CJK Extension A
        or 0xF900 <= cp <= 0xFAFF   # CJK Compatibility Ideographs
        or 0x20000 <= cp <= 0x2CEAF  # CJK Extensions B-F
    )


def is_hiragana(ch: str) -> bool:
    """Return True if ch is in the Japanese Hiragana block."""
    if not ch:
        return False
    cp = ord(ch[0])
    return 0x3040 <= cp <= 0x309F


def is_katakana(ch: str) -> bool:
    """Return True if ch is in the Japanese Katakana or Halfwidth Katakana blocks."""
    if not ch:
        return False
    cp = ord(ch[0])
    return (
        0x30A0 <= cp <= 0x30FF
        or 0x31F0 <= cp <= 0x31FF
        or 0xFF65 <= cp <= 0xFF9F
    )


def is_hangul(ch: str) -> bool:
    """Return True if ch is a Korean Hangul syllable or Jamo character."""
    if not ch:
        return False
    cp = ord(ch[0])
    return (
        0xAC00 <= cp <= 0xD7AF      # Hangul Syllables
        or 0x1100 <= cp <= 0x11FF   # Hangul Jamo
        or 0x3130 <= cp <= 0x318F   # Hangul Compatibility Jamo
        or 0xA960 <= cp <= 0xA97F   # Hangul Jamo Extended-A
        or 0xD7B0 <= cp <= 0xD7FF   # Hangul Jamo Extended-B
    )


def is_bopomofo(ch: str) -> bool:
    """Return True if ch is a Bopomofo (Zhuyin) character."""
    if not ch:
        return False
    cp = ord(ch[0])
    return 0x3100 <= cp <= 0x312F or 0x31A0 <= cp <= 0x31BF


def is_cjk_punctuation(ch: str) -> bool:
    """Return True if ch is CJK symbol/punctuation, fullwidth, or vertical form."""
    if not ch:
        return False
    cp = ord(ch[0])
    return (
        0x3000 <= cp <= 0x303F      # CJK Symbols and Punctuation
        or 0xFF01 <= cp <= 0xFF60   # Fullwidth ASCII/punctuation
        or 0xFFE0 <= cp <= 0xFFE6   # Fullwidth currency/symbols
        or 0xFE10 <= cp <= 0xFE19   # Vertical Forms
        or 0xFE30 <= cp <= 0xFE4F   # CJK Compatibility Forms
    )


def is_cjk_char(ch: str) -> bool:
    """Return True if ch belongs to any CJK script or CJK punctuation range."""
    return (
        is_cjk_ideograph(ch)
        or is_hiragana(ch)
        or is_katakana(ch)
        or is_hangul(ch)
        or is_bopomofo(ch)
        or is_cjk_punctuation(ch)
    )


def is_cjk_no_space_char(ch: str) -> bool:
    """Return True for CJK characters that join without inter-word ASCII spaces.

    Excludes Korean Hangul (which uses spaces between words) and the ideographic space U+3000.
    """
    if not ch or ch[0] == "\u3000":
        return False
    return (
        is_cjk_ideograph(ch)
        or is_hiragana(ch)
        or is_katakana(ch)
        or is_bopomofo(ch)
        or is_cjk_punctuation(ch)
    )


def has_cjk_chars(text: str) -> bool:
    """Return True if text contains any CJK script or CJK punctuation character."""
    for ch in text:
        if is_cjk_char(ch):
            return True
    return False


def detect_cjk_script(text: str) -> Optional[str]:
    """Detect the dominant CJK language script tag ('ja', 'ko', 'zh') or None."""
    has_ideograph = False
    for ch in text:
        if is_hiragana(ch) or is_katakana(ch):
            return "ja"
        if is_hangul(ch):
            return "ko"
        if is_cjk_ideograph(ch) or is_bopomofo(ch):
            has_ideograph = True
    return "zh" if has_ideograph else None


def cjk_char_display_width(ch: str) -> int:
    """Return monospace display cell width of a single character (0, 1, or 2)."""
    if not ch:
        return 0
    c = ch[0]
    if unicodedata.category(c) in _COMBINING_CATEGORIES:
        return 0
    if unicodedata.east_asian_width(c) in ("W", "F"):
        return 2
    return 1


def cjk_display_width(text: str) -> int:
    """Return total monospace display cell width of text."""
    return sum(cjk_char_display_width(ch) for ch in text)


# ==============================================================================
# Kinsoku Shori Line-Breaking Engine
# ==============================================================================


def _is_non_cjk_word_char(ch: str) -> bool:
    """Return True for non-CJK letters, digits, or intra-word connectors."""
    if not ch or is_cjk_char(ch) or ch.isspace():
        return False
    return ch.isalnum() or ch in _LATIN_WORD_CONNECTORS


def can_break_between(
    prev_ch: str,
    next_ch: str,
    *,
    keep_hangul_words: bool = True,
) -> bool:
    """Determine whether a line break is permitted between prev_ch and next_ch per Kinsoku Shori."""
    if not prev_ch or not next_ch:
        return False

    p = prev_ch[-1]
    n = next_ch[0]

    # Kinsoku rules take priority over character-class break opportunities
    if n in KINSOKU_LINE_START_PROHIBITED:
        return False
    if p in KINSOKU_LINE_END_PROHIBITED:
        return False
    if p in KINSOKU_INSEPARABLE and n == p:
        return False

    if p.isspace() or n.isspace():
        return True

    # Keep non-CJK words and numbers intact
    if _is_non_cjk_word_char(p) and _is_non_cjk_word_char(n):
        return False

    # Prefer breaking Korean Hangul at word spaces when enabled
    if keep_hangul_words and is_hangul(p) and is_hangul(n):
        return False

    if is_cjk_char(p) or is_cjk_char(n):
        return True

    return False


def find_line_break_opportunities(
    text: str,
    *,
    keep_hangul_words: bool = True,
) -> List[int]:
    """Return all valid character indices where text may wrap per Kinsoku Shori rules."""
    n = len(text)
    if n <= 1:
        return []
    return [
        i
        for i in range(1, n)
        if can_break_between(text[i - 1], text[i], keep_hangul_words=keep_hangul_words)
    ]


def _wrap_single_line(
    line: str,
    max_width: float,
    width_fn: Callable[[str], float],
    hanging_punctuation: bool,
    keep_hangul_words: bool,
) -> List[str]:
    if not line:
        return [""]

    n = len(line)
    result: List[str] = []
    start = 0

    while start < n:
        # Skip leading ASCII spaces on wrapped continuation lines
        if start > 0:
            while start < n and line[start] in (" ", "\t"):
                start += 1
            if start >= n:
                break

        width = 0.0
        pos = start
        while pos < n:
            ch_w = width_fn(line[pos])
            if pos > start and width + ch_w > max_width:
                break
            width += ch_w
            pos += 1

        # Remaining text fits completely on one line
        if pos >= n:
            result.append(line[start:n].rstrip(" \t"))
            break

        # Burasage: permit hanging a single trailing punctuation char past the margin
        if (
            hanging_punctuation
            and line[pos] in KINSOKU_HANGING_PUNCTUATION
            and (pos + 1 >= n or line[pos + 1] not in KINSOKU_LINE_START_PROHIBITED)
        ):
            pos += 1
            result.append(line[start:pos].rstrip(" \t"))
            start = pos
            continue

        # Scan backward for the rightmost legal Kinsoku break position
        break_idx: Optional[int] = None
        for k in range(pos, start, -1):
            if can_break_between(
                line[k - 1], line[k], keep_hangul_words=keep_hangul_words
            ):
                break_idx = k
                break

        if break_idx is None:
            # Fallback hard break to guarantee forward progress on overlong tokens
            break_idx = max(start + 1, pos)

        result.append(line[start:break_idx].rstrip(" \t"))
        start = break_idx

    return result if result else [""]


def wrap_cjk_text(
    text: str,
    max_width: float,
    *,
    width_fn: Optional[Callable[[str], float]] = None,
    hanging_punctuation: bool = False,
    keep_hangul_words: bool = True,
) -> List[str]:
    """Wrap CJK and mixed-script text respecting Kinsoku Shori line-breaking rules.

    Args:
        text: Input string (may include explicit newline characters).
        max_width: Maximum line width in units returned by width_fn (default: display cells).
        width_fn: Optional per-character width callback (defaults to cjk_char_display_width).
        hanging_punctuation: Allow punctuation in KINSOKU_HANGING_PUNCTUATION past max_width.
        keep_hangul_words: Avoid breaking inside contiguous Hangul words when True.

    Returns:
        List of wrapped lines.
    """
    if max_width <= 0:
        raise ValueError(f"max_width must be positive, got {max_width}")
    if not text:
        return []

    eff_width_fn: Callable[[str], float] = (
        width_fn if width_fn is not None else (lambda ch: float(cjk_char_display_width(ch)))
    )

    wrapped: List[str] = []
    for paragraph in text.split("\n"):
        wrapped.extend(
            _wrap_single_line(
                paragraph,
                max_width=max_width,
                width_fn=eff_width_fn,
                hanging_punctuation=hanging_punctuation,
                keep_hangul_words=keep_hangul_words,
            )
        )
    return wrapped


# ==============================================================================
# CJK Token & Line Joining Heuristics
# ==============================================================================


def should_insert_space(
    left_text: str,
    right_text: str,
    *,
    gap_pt: Optional[float] = None,
    font_size: float = 12.0,
) -> bool:
    """Decide whether an ASCII space should separate two adjacent text tokens or lines."""
    if not left_text or not right_text:
        return False
    lch = left_text[-1]
    rch = right_text[0]
    if lch.isspace() or rch.isspace():
        return False

    eff_size = max(1.0, font_size)

    if gap_pt is not None:
        if is_cjk_no_space_char(lch) and is_cjk_no_space_char(rch):
            return gap_pt >= eff_size * 0.55
        if is_hangul(lch) and is_hangul(rch):
            return gap_pt > eff_size * 0.18
        if is_cjk_no_space_char(lch) != is_cjk_no_space_char(rch):
            if is_cjk_punctuation(lch) or is_cjk_punctuation(rch):
                return gap_pt >= eff_size * 0.55
            return gap_pt > eff_size * 0.18
        return True

    # Joining wrapped lines across a paragraph (no physical horizontal gap)
    if is_cjk_no_space_char(lch) and is_cjk_no_space_char(rch):
        return False
    if is_cjk_punctuation(lch) or is_cjk_punctuation(rch):
        return False
    if (is_cjk_no_space_char(lch) and not is_hangul(rch)) or (
        is_cjk_no_space_char(rch) and not is_hangul(lch)
    ):
        return False
    return True


def join_cjk_tokens(
    tokens: Sequence[str],
    *,
    gaps_pt: Optional[Sequence[float]] = None,
    font_size: float = 12.0,
) -> str:
    """Join tokens inserting ASCII spaces only where script and gap heuristics require them."""
    if not tokens:
        return ""

    parts: List[str] = []
    prev_tok: Optional[str] = None
    for idx, tok in enumerate(tokens):
        if not tok:
            continue
        if prev_tok is not None:
            gap = gaps_pt[idx - 1] if (gaps_pt is not None and idx - 1 < len(gaps_pt)) else None
            if should_insert_space(prev_tok, tok, gap_pt=gap, font_size=font_size):
                parts.append(" ")
        parts.append(tok)
        prev_tok = tok
    return "".join(parts)


__all__ = [
    "KINSOKU_LINE_START_PROHIBITED",
    "KINSOKU_LINE_END_PROHIBITED",
    "KINSOKU_INSEPARABLE",
    "KINSOKU_HANGING_PUNCTUATION",
    "is_cjk_ideograph",
    "is_hiragana",
    "is_katakana",
    "is_hangul",
    "is_bopomofo",
    "is_cjk_punctuation",
    "is_cjk_char",
    "is_cjk_no_space_char",
    "has_cjk_chars",
    "detect_cjk_script",
    "cjk_char_display_width",
    "cjk_display_width",
    "can_break_between",
    "find_line_break_opportunities",
    "wrap_cjk_text",
    "should_insert_space",
    "join_cjk_tokens",
]
