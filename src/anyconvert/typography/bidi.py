"""Pure-Python Unicode Bidirectional Algorithm (UAX #9) and visual-to-logical reordering.

Implements the complete Unicode Bidirectional Algorithm using only the Python standard
library (unicodedata):
- Paragraph base direction detection (rules P2-P3 with isolate skipping).
- Explicit embeddings, overrides, and isolates (rules X1-X10, BD13, max depth 125).
- Weak type resolution (rules W1-W7).
- Paired bracket resolution and neutral type resolution (rules N0-N2, BD16).
- Implicit embedding level resolution (rules I1-I2).
- Line-level whitespace reset, reordering, combining-mark preservation, and glyph
  mirroring (rules L1-L4).
- Visual-to-logical reordering helpers for PDF extraction (glyph runs and word lines).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple, TypeVar
import unicodedata

T = TypeVar("T")

# Maximum explicit bidi nesting depth per UAX #9 (BD2 / X1)
MAX_BIDI_DEPTH: int = 125
_MAX_BRACKET_STACK: int = 63

# Unicode bidirectional format controls
LRM: str = "\u200e"
RLM: str = "\u200f"
ALM: str = "\u061c"
LRE: str = "\u202a"
RLE: str = "\u202b"
PDF: str = "\u202c"
LRO: str = "\u202d"
RLO: str = "\u202e"
LRI: str = "\u2066"
RLI: str = "\u2067"
FSI: str = "\u2068"
PDI: str = "\u2069"

_EXPLICIT_TYPES = frozenset({"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"})
_X9_REMOVED_TYPES = frozenset({"RLE", "LRE", "RLO", "LRO", "PDF", "BN"})
_ISOLATE_INITIATORS = frozenset({"LRI", "RLI", "FSI"})
_NI_TYPES = frozenset({"B", "S", "WS", "ON", "FSI", "LRI", "RLI", "PDI"})
_L1_RESET_TYPES = frozenset({"WS", "FSI", "LRI", "RLI", "PDI"})

# Standard paired brackets derived from Unicode BidiBrackets.txt
_BRACKET_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ("\u2045", "\u2046"),  # ⁅ ⁆
    ("\u207d", "\u207e"),  # ⁽ ⁾
    ("\u208d", "\u208e"),  # ₍ ₎
    ("\u2308", "\u2309"),  # ⌈ ⌉
    ("\u230a", "\u230b"),  # ⌊ ⌋
    ("\u2329", "\u232a"),  # 〈 〉
    ("\u2768", "\u2769"),
    ("\u276a", "\u276b"),
    ("\u276c", "\u276d"),
    ("\u276e", "\u276f"),
    ("\u2770", "\u2771"),
    ("\u2772", "\u2773"),
    ("\u2774", "\u2775"),
    ("\u27c5", "\u27c6"),
    ("\u27e6", "\u27e7"),
    ("\u27e8", "\u27e9"),  # ⟨ ⟩
    ("\u27ea", "\u27eb"),  # ⟪ ⟫
    ("\u27ec", "\u27ed"),  # ⟬ ⟭
    ("\u27ee", "\u27ef"),  # ⟮ ⟯
    ("\u2983", "\u2984"),  # ⦃ ⦄
    ("\u2985", "\u2986"),  # ⦅ ⦆
    ("\u2987", "\u2988"),  # ⦇ ⦈
    ("\u2989", "\u298a"),  # ⦉ ⦊
    ("\u298b", "\u298c"),  # ⦋ ⦌
    ("\u298d", "\u298e"),  # ⦍ ⦎
    ("\u298f", "\u2990"),  # ⦏ ⦐
    ("\u2991", "\u2992"),  # ⦑ ⦒
    ("\u2993", "\u2994"),  # ⦓ ⦔
    ("\u2995", "\u2996"),  # ⦕ ⦖
    ("\u2997", "\u2998"),  # ⦗ ⦘
    ("\u29d8", "\u29d9"),  # ⧘ ⧙
    ("\u29da", "\u29db"),  # ⧚ ⧛
    ("\u29fc", "\u29fd"),  # ⧼ ⧽
    ("\u2e22", "\u2e23"),  # ⸢ ⸣
    ("\u2e24", "\u2e25"),  # ⸤ ⸥
    ("\u2e26", "\u2e27"),  # ⸦ ⸧
    ("\u2e28", "\u2e29"),  # ⸨ ⸩
    ("\u3008", "\u3009"),  # 〈 〉
    ("\u300a", "\u300b"),  # 《 》
    ("\u300c", "\u300d"),  # 「 」
    ("\u300e", "\u300f"),  # 『 』
    ("\u3010", "\u3011"),  # 【 】
    ("\u3014", "\u3015"),  # 〔 〕
    ("\u3016", "\u3017"),  # 〖 〗
    ("\u3018", "\u3019"),  # 〘 〙
    ("\u301a", "\u301b"),  # 〚 〛
    ("\uff08", "\uff09"),  # （ ）
    ("\uff3b", "\uff3d"),  # ［ ］
    ("\uff5b", "\uff5d"),  # ｛ ｝
    ("\uff5f", "\uff60"),  # ｟ ｠
    ("\uff62", "\uff63"),  # ｢ ｣
)

BIDI_BRACKET_OPEN_TO_CLOSE: Dict[str, str] = {op: cl for op, cl in _BRACKET_PAIRS}
BIDI_BRACKET_CLOSE_TO_OPEN: Dict[str, str] = {cl: op for op, cl in _BRACKET_PAIRS}

# Canonical bracket equivalence per UAX #9 N0 (U+2329 <-> U+3008, U+232A <-> U+3009)
_CANONICAL_BRACKET_MAP: Dict[str, str] = {
    "\u2329": "\u3008",
    "\u232a": "\u3009",
}

# Symmetric glyph mirroring table per UAX #9 L4 / BidiMirroring.txt
_MIRROR_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ("<", ">"),
    ("\u00ab", "\u00bb"),  # « »
    ("\u2039", "\u203a"),  # ‹ ›
    ("\u2045", "\u2046"),  # ⁅ ⁆
    ("\u207d", "\u207e"),  # ⁽ ⁾
    ("\u208d", "\u208e"),  # ₍ ₎
    ("\u2264", "\u2265"),  # ≤ ≥
    ("\u2282", "\u2283"),  # ⊂ ⊃
    ("\u2286", "\u2287"),  # ⊆ ⊇
    ("\u2308", "\u2309"),  # ⌈ ⌉
    ("\u230a", "\u230b"),  # ⌊ ⌋
    ("\u2329", "\u232a"),  # 〈 〉
    ("\u27e6", "\u27e7"),
    ("\u27e8", "\u27e9"),  # ⟨ ⟩
    ("\u27ea", "\u27eb"),  # ⟪ ⟫
    ("\u27ec", "\u27ed"),  # ⟬ ⟭
    ("\u27ee", "\u27ef"),  # ⟮ ⟯
    ("\u2983", "\u2984"),  # ⦃ ⦄
    ("\u2985", "\u2986"),  # ⦅ ⦆
    ("\u2987", "\u2988"),  # ⦇ ⦈
    ("\u2989", "\u298a"),  # ⦉ ⦊
    ("\u298b", "\u298c"),  # ⦋ ⦌
    ("\u298d", "\u298e"),  # ⦍ ⦎
    ("\u298f", "\u2990"),  # ⦏ ⦐
    ("\u2991", "\u2992"),  # ⦑ ⦒
    ("\u2993", "\u2994"),  # ⦓ ⦔
    ("\u2995", "\u2996"),  # ⦕ ⦖
    ("\u2997", "\u2998"),  # ⦗ ⦘
    ("\u29d8", "\u29d9"),  # ⧘ ⧙
    ("\u29da", "\u29db"),  # ⧚ ⧛
    ("\u29fc", "\u29fd"),  # ⧼ ⧽
    ("\u2e22", "\u2e23"),  # ⸢ ⸣
    ("\u2e24", "\u2e25"),  # ⸤ ⸥
    ("\u2e26", "\u2e27"),  # ⸦ ⸧
    ("\u2e28", "\u2e29"),  # ⸨ ⸩
    ("\u3008", "\u3009"),  # 〈 〉
    ("\u300a", "\u300b"),  # 《 》
    ("\u300c", "\u300d"),  # 「 」
    ("\u300e", "\u300f"),  # 『 』
    ("\u3010", "\u3011"),  # 【 】
    ("\u3014", "\u3015"),  # 〔 〕
    ("\u3016", "\u3017"),  # 〖 〗
    ("\u3018", "\u3019"),  # 〘 〙
    ("\u301a", "\u301b"),  # 〚 〛
    ("\uff08", "\uff09"),  # （ ）
    ("\uff1c", "\uff1e"),  # ＜ ＞
    ("\uff3b", "\uff3d"),  # ［ ］
    ("\uff5b", "\uff5d"),  # ｛ ｝
    ("\uff5f", "\uff60"),  # ｟ ｠
    ("\uff62", "\uff63"),  # ｢ ｣
)

BIDI_MIRROR_MAP: Dict[str, str] = {}
for _a, _b in _MIRROR_PAIRS:
    BIDI_MIRROR_MAP[_a] = _b
    BIDI_MIRROR_MAP[_b] = _a


# ==============================================================================
# Character and Script Inspection Helpers
# ==============================================================================


def bidi_class(ch: str) -> str:
    """Return the Unicode bidirectional class for a single character."""
    if not ch:
        return "ON"
    bcls = unicodedata.bidirectional(ch[0])
    return bcls if bcls else "ON"


def is_rtl_char(ch: str) -> bool:
    """Return True if the character has strong right-to-left bidi class (R or AL)."""
    return bidi_class(ch) in ("R", "AL")


def has_rtl_chars(text: str) -> bool:
    """Return True if text contains any strong RTL character or explicit RTL control."""
    for ch in text:
        bcls = unicodedata.bidirectional(ch)
        if bcls in ("R", "AL", "RLE", "RLO", "RLI"):
            return True
    return False


def has_arabic_chars(text: str) -> bool:
    """Return True if text contains characters from Unicode Arabic blocks."""
    for ch in text:
        cp = ord(ch)
        if (
            0x0600 <= cp <= 0x06FF
            or 0x0750 <= cp <= 0x077F
            or 0x08A0 <= cp <= 0x08FF
            or 0xFB50 <= cp <= 0xFDFF
            or 0xFE70 <= cp <= 0xFEFF
        ):
            return True
    return False


def has_hebrew_chars(text: str) -> bool:
    """Return True if text contains characters from Unicode Hebrew blocks."""
    for ch in text:
        cp = ord(ch)
        if 0x0590 <= cp <= 0x05FF or 0xFB1D <= cp <= 0xFB4F:
            return True
    return False


def mirror_char(ch: str) -> str:
    """Return the bidi-mirrored glyph for a single character, or itself if unmirrored."""
    return BIDI_MIRROR_MAP.get(ch, ch)


# ==============================================================================
# Result Dataclasses
# ==============================================================================


@dataclass(frozen=True, slots=True)
class BidiRun:
    """A contiguous visual slice sharing a single resolved UAX #9 embedding level."""

    start: int
    end: int
    level: int
    text: str

    @property
    def is_rtl(self) -> bool:
        """Return True when the run has an odd (right-to-left) embedding level."""
        return (self.level & 1) == 1


@dataclass(frozen=True, slots=True)
class BidiParagraphResult:
    """Complete UAX #9 resolution result for a single paragraph."""

    base_level: int
    base_direction: str  # "L" or "R"
    levels: Tuple[int, ...]
    visual_order: Tuple[int, ...]
    visual_text: str
    runs: Tuple[BidiRun, ...]


# ==============================================================================
# Internal UAX #9 Algorithm Primitives
# ==============================================================================


@dataclass(slots=True)
class _StatusEntry:
    level: int
    override: str  # "N", "L", or "R"
    is_isolate: bool


@dataclass(slots=True)
class _IsolatingRunSeq:
    indices: List[int]
    sos: str
    eos: str


def _embedding_dir(level: int) -> str:
    return "R" if (level & 1) == 1 else "L"


def _canonical_bracket(ch: str) -> str:
    return _CANONICAL_BRACKET_MAP.get(ch, ch)


def _match_isolates(orig_types: Sequence[str]) -> Tuple[Dict[int, int], Dict[int, int]]:
    """Compute matching isolate initiator <-> PDI index maps (UAX #9 BD9)."""
    open_to_close: Dict[int, int] = {}
    close_to_open: Dict[int, int] = {}
    stack: List[int] = []
    for idx, btype in enumerate(orig_types):
        if btype in _ISOLATE_INITIATORS:
            stack.append(idx)
        elif btype == "PDI" and stack:
            opener = stack.pop()
            open_to_close[opener] = idx
            close_to_open[idx] = opener
    return open_to_close, close_to_open


def _detect_direction_from_types(
    types: Sequence[str],
    start: int,
    end: int,
    default: str = "L",
) -> str:
    """Implement UAX #9 rules P2-P3 on a slice of bidi types, skipping isolate spans."""
    isolate_depth = 0
    for idx in range(start, end):
        btype = types[idx]
        if btype in _ISOLATE_INITIATORS:
            isolate_depth += 1
            continue
        if btype == "PDI":
            if isolate_depth > 0:
                isolate_depth -= 1
            continue
        if isolate_depth > 0:
            continue
        if btype in ("R", "AL"):
            return "R"
        if btype == "L":
            return "L"
    return default


def detect_base_direction(text: str, default: str = "L") -> str:
    """Detect paragraph base direction ('L' or 'R') per UAX #9 rules P2 and P3.

    Skips characters enclosed within paired directional isolate sequences
    (LRI/RLI/FSI ... PDI) and returns the direction of the first strong character.
    """
    if not text:
        return default
    types = [bidi_class(ch) for ch in text]
    return _detect_direction_from_types(types, 0, len(types), default=default)


def _normalize_base_direction(base_direction: str, orig_types: Sequence[str]) -> str:
    norm = base_direction.upper().strip()
    if norm in ("L", "LTR"):
        return "L"
    if norm in ("R", "RTL"):
        return "R"
    if norm == "AUTO":
        return _detect_direction_from_types(orig_types, 0, len(orig_types), default="L")
    raise ValueError(f"Invalid base_direction: {base_direction!r}. Expected 'auto', 'L', or 'R'.")


def _resolve_explicit_levels(
    orig_types: Sequence[str],
    base_level: int,
    isolate_open_to_close: Dict[int, int],
) -> Tuple[List[int], List[str]]:
    """Apply UAX #9 rules X1-X8 to compute initial embedding levels and overrides."""
    n = len(orig_types)
    levels = [base_level] * n
    types = list(orig_types)

    stack: List[_StatusEntry] = [_StatusEntry(level=base_level, override="N", is_isolate=False)]
    overflow_isolate_count = 0
    overflow_embedding_count = 0
    valid_isolate_count = 0

    for idx in range(n):
        btype = orig_types[idx]
        top = stack[-1]

        if btype in ("RLE", "LRE", "RLO", "LRO", "RLI", "LRI", "FSI"):
            is_iso = btype in _ISOLATE_INITIATORS
            if is_iso:
                types[idx] = btype
                levels[idx] = top.level
                if top.override != "N":
                    types[idx] = top.override

            if btype == "FSI":
                close_idx = isolate_open_to_close.get(idx, n)
                fsi_dir = _detect_direction_from_types(orig_types, idx + 1, close_idx, default="L")
                want_rtl = fsi_dir == "R"
            else:
                want_rtl = btype in ("RLE", "RLO", "RLI")

            if want_rtl:
                next_level = (top.level + 1) | 1
            else:
                next_level = (top.level + 2) & ~1

            if next_level <= MAX_BIDI_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0:
                if is_iso:
                    valid_isolate_count += 1
                override = "N"
                if btype == "LRO":
                    override = "L"
                elif btype == "RLO":
                    override = "R"
                stack.append(_StatusEntry(level=next_level, override=override, is_isolate=is_iso))
            else:
                if is_iso:
                    overflow_isolate_count += 1
                elif overflow_isolate_count == 0:
                    overflow_embedding_count += 1

            if not is_iso:
                levels[idx] = stack[-1].level
        elif btype == "PDI":
            if overflow_isolate_count > 0:
                overflow_isolate_count -= 1
            elif valid_isolate_count > 0:
                overflow_embedding_count = 0
                while stack and not stack[-1].is_isolate:
                    stack.pop()
                if stack:
                    stack.pop()
                valid_isolate_count -= 1
            top = stack[-1]
            levels[idx] = top.level
            if top.override != "N":
                types[idx] = top.override
        elif btype == "PDF":
            if overflow_isolate_count > 0:
                pass
            elif overflow_embedding_count > 0:
                overflow_embedding_count -= 1
            elif len(stack) > 1 and not stack[-1].is_isolate:
                stack.pop()
            levels[idx] = stack[-1].level
        elif btype == "B":
            levels[idx] = base_level
            types[idx] = "B"
        elif btype == "BN":
            levels[idx] = top.level
            types[idx] = "BN"
        else:
            levels[idx] = top.level
            if top.override != "N":
                types[idx] = top.override

    return levels, types


def _build_isolating_run_sequences(
    orig_types: Sequence[str],
    types: Sequence[str],
    levels: Sequence[int],
    base_level: int,
    isolate_open_to_close: Dict[int, int],
    isolate_close_to_open: Dict[int, int],
) -> List[_IsolatingRunSeq]:
    """Build UAX #9 isolating run sequences (BD13 / rule X10)."""
    # Collect level runs excluding X9-removed characters
    level_runs: List[List[int]] = []
    curr_run: List[int] = []
    curr_level = -1

    for idx, btype in enumerate(orig_types):
        if btype in _X9_REMOVED_TYPES:
            continue
        lvl = levels[idx]
        if curr_run and lvl == curr_level:
            curr_run.append(idx)
        else:
            if curr_run:
                level_runs.append(curr_run)
            curr_run = [idx]
            curr_level = lvl
    if curr_run:
        level_runs.append(curr_run)

    if not level_runs:
        return []

    # Map character index -> run index
    char_to_run: Dict[int, int] = {}
    for r_idx, run in enumerate(level_runs):
        for ch_idx in run:
            char_to_run[ch_idx] = r_idx

    sequences: List[_IsolatingRunSeq] = []
    for r_idx, run in enumerate(level_runs):
        first_idx = run[0]
        # Skip runs that start with a PDI paired to an isolate initiator (they are chained below)
        if orig_types[first_idx] == "PDI" and first_idx in isolate_close_to_open:
            opener_idx = isolate_close_to_open[first_idx]
            if opener_idx in char_to_run:
                continue

        seq_indices: List[int] = []
        curr_r = r_idx
        while True:
            cur_list = level_runs[curr_r]
            seq_indices.extend(cur_list)
            last_idx = cur_list[-1]
            if orig_types[last_idx] in _ISOLATE_INITIATORS and last_idx in isolate_open_to_close:
                pdi_idx = isolate_open_to_close[last_idx]
                next_r = char_to_run.get(pdi_idx)
                if next_r is not None:
                    curr_r = next_r
                    continue
            break

        seq_level = levels[seq_indices[0]]

        # Preceding level for sos: walk backwards skipping X9-removed chars
        prev_level = base_level
        p = seq_indices[0] - 1
        while p >= 0:
            if orig_types[p] not in _X9_REMOVED_TYPES:
                prev_level = levels[p]
                break
            p -= 1
        sos = _embedding_dir(max(prev_level, seq_level))

        # Following level for eos: walk forwards skipping X9-removed chars
        last_seq_idx = seq_indices[-1]
        if orig_types[last_seq_idx] in _ISOLATE_INITIATORS and last_seq_idx not in isolate_open_to_close:
            next_level = base_level
        else:
            next_level = base_level
            q = last_seq_idx + 1
            n = len(orig_types)
            while q < n:
                if orig_types[q] not in _X9_REMOVED_TYPES:
                    next_level = levels[q]
                    break
                q += 1
        eos = _embedding_dir(max(next_level, seq_level))

        sequences.append(_IsolatingRunSeq(indices=seq_indices, sos=sos, eos=eos))

    return sequences


def _resolve_weak_types(types: List[str], seq: _IsolatingRunSeq) -> None:
    """Apply UAX #9 weak type rules W1-W7 in-place on an isolating run sequence."""
    idxs = seq.indices
    m = len(idxs)
    if m == 0:
        return

    # W1: NSM takes the type of the previous character (or sos at start).
    # Note: isolate initiators and PDI behave as ON for NSM per W1.
    prev_type = seq.sos
    for pos in range(m):
        i = idxs[pos]
        t = types[i]
        if t == "NSM":
            types[i] = "ON" if prev_type in ("LRI", "RLI", "FSI", "PDI") else prev_type
            prev_type = types[i]
        else:
            prev_type = t

    # W2: EN becomes AN when the last strong type is AL.
    last_strong = seq.sos
    for pos in range(m):
        i = idxs[pos]
        t = types[i]
        if t in ("R", "L", "AL"):
            last_strong = t
        elif t == "EN" and last_strong == "AL":
            types[i] = "AN"

    # W3: All AL become R.
    for i in idxs:
        if types[i] == "AL":
            types[i] = "R"

    # W4: Single ES between EN..EN -> EN; single CS between EN..EN or AN..AN -> EN/AN.
    for pos in range(1, m - 1):
        i = idxs[pos]
        t = types[i]
        if t == "ES":
            if types[idxs[pos - 1]] == "EN" and types[idxs[pos + 1]] == "EN":
                types[i] = "EN"
        elif t == "CS":
            pt = types[idxs[pos - 1]]
            nt = types[idxs[pos + 1]]
            if pt == "EN" and nt == "EN":
                types[i] = "EN"
            elif pt == "AN" and nt == "AN":
                types[i] = "AN"

    # W5: Sequence of ET adjacent to EN becomes EN.
    pos = 0
    while pos < m:
        if types[idxs[pos]] == "ET":
            run_start = pos
            while pos < m and types[idxs[pos]] == "ET":
                pos += 1
            run_end = pos
            before_en = run_start > 0 and types[idxs[run_start - 1]] == "EN"
            after_en = run_end < m and types[idxs[run_end]] == "EN"
            if before_en or after_en:
                for k in range(run_start, run_end):
                    types[idxs[k]] = "EN"
        else:
            pos += 1

    # W6: Remaining ES, ET, CS become ON.
    for i in idxs:
        if types[i] in ("ES", "ET", "CS"):
            types[i] = "ON"

    # W7: EN becomes L if last strong type (including sos) is L.
    last_strong = seq.sos
    for i in idxs:
        t = types[i]
        if t in ("R", "L"):
            last_strong = t
        elif t == "EN" and last_strong == "L":
            types[i] = "L"


def _strong_for_neutral(btype: str) -> str:
    """Map bidi type to 'L' or 'R' for neutral/bracket rules (EN and AN count as R)."""
    if btype == "L":
        return "L"
    if btype in ("R", "EN", "AN"):
        return "R"
    return btype


def _find_bracket_pairs(
    seq_indices: Sequence[int],
    chars: Sequence[Optional[str]],
    types: Sequence[str],
) -> List[Tuple[int, int]]:
    """Implement UAX #9 BD16 to find paired bracket positions within an isolating run sequence."""
    pairs: List[Tuple[int, int]] = []
    stack: List[Tuple[int, str]] = []  # (seq_pos, expected_close_canonical)

    for pos, ch_idx in enumerate(seq_indices):
        if types[ch_idx] != "ON":
            continue
        ch = chars[ch_idx]
        if ch is None:
            continue
        if ch in BIDI_BRACKET_OPEN_TO_CLOSE:
            if len(stack) >= _MAX_BRACKET_STACK:
                break
            expected_close = _canonical_bracket(BIDI_BRACKET_OPEN_TO_CLOSE[ch])
            stack.append((pos, expected_close))
        elif ch in BIDI_BRACKET_CLOSE_TO_OPEN:
            canon_close = _canonical_bracket(ch)
            for s_idx in range(len(stack) - 1, -1, -1):
                open_pos, expected_close = stack[s_idx]
                if expected_close == canon_close:
                    pairs.append((open_pos, pos))
                    del stack[s_idx:]
                    break

    pairs.sort(key=lambda pair: pair[0])
    return pairs


def _resolve_neutral_types(
    types: List[str],
    orig_types: Sequence[str],
    chars: Sequence[Optional[str]],
    seq: _IsolatingRunSeq,
    embed_dir: str,
) -> None:
    """Apply UAX #9 bracket and neutral rules N0, N1, N2 in-place on an isolating run sequence."""
    idxs = seq.indices
    m = len(idxs)
    if m == 0:
        return

    # N0: Paired brackets (BD16)
    bracket_pairs = _find_bracket_pairs(idxs, chars, types)
    for open_pos, close_pos in bracket_pairs:
        has_embed = False
        has_opp = False
        opp_dir = "L" if embed_dir == "R" else "R"

        for pos in range(open_pos + 1, close_pos):
            st = _strong_for_neutral(types[idxs[pos]])
            if st == embed_dir:
                has_embed = True
                break
            if st == opp_dir:
                has_opp = True

        resolved_dir: Optional[str] = None
        if has_embed:
            resolved_dir = embed_dir
        elif has_opp:
            # Look backwards for preceding strong type (or sos)
            prev_strong = seq.sos
            for pos in range(open_pos - 1, -1, -1):
                st = _strong_for_neutral(types[idxs[pos]])
                if st in ("L", "R"):
                    prev_strong = st
                    break
            resolved_dir = prev_strong

        if resolved_dir is not None:
            types[idxs[open_pos]] = resolved_dir
            types[idxs[close_pos]] = resolved_dir
            # Propagate resolved bracket direction to any immediately following original NSMs
            for b_pos in (open_pos, close_pos):
                k = b_pos + 1
                while k < m and orig_types[idxs[k]] == "NSM":
                    types[idxs[k]] = resolved_dir
                    k += 1

    # N1 & N2: Remaining NI runs
    pos = 0
    while pos < m:
        if types[idxs[pos]] in _NI_TYPES:
            run_start = pos
            while pos < m and types[idxs[pos]] in _NI_TYPES:
                pos += 1
            run_end = pos

            if run_start == 0:
                lead = seq.sos
            else:
                lead = _strong_for_neutral(types[idxs[run_start - 1]])

            if run_end == m:
                trail = seq.eos
            else:
                trail = _strong_for_neutral(types[idxs[run_end]])

            fill = lead if (lead in ("L", "R") and lead == trail) else embed_dir
            for k in range(run_start, run_end):
                types[idxs[k]] = fill
        else:
            pos += 1


def _resolve_implicit_levels(types: Sequence[str], levels: List[int], seq: _IsolatingRunSeq) -> None:
    """Apply UAX #9 implicit level rules I1 and I2 in-place."""
    for i in seq.indices:
        t = types[i]
        lvl = levels[i]
        if (lvl & 1) == 0:
            # I1: Even level
            if t == "R":
                levels[i] = lvl + 1
            elif t in ("AN", "EN"):
                levels[i] = lvl + 2
        else:
            # I2: Odd level
            if t in ("L", "EN", "AN"):
                levels[i] = lvl + 1


def _apply_l1_whitespace_reset(
    orig_types: Sequence[str],
    levels: List[int],
    base_level: int,
) -> None:
    """Apply UAX #9 rule L1 resetting trailing whitespace and segment/paragraph separators."""
    n = len(orig_types)
    for idx in range(n):
        btype = orig_types[idx]
        if btype in ("B", "S"):
            levels[idx] = base_level
            k = idx - 1
            while k >= 0 and (orig_types[k] in _L1_RESET_TYPES or orig_types[k] in _X9_REMOVED_TYPES):
                levels[k] = base_level
                k -= 1

    # End of line/paragraph
    k = n - 1
    while k >= 0 and (orig_types[k] in _L1_RESET_TYPES or orig_types[k] in _X9_REMOVED_TYPES):
        levels[k] = base_level
        k -= 1


def _apply_l2_reorder(order: List[int], levels: Sequence[int]) -> None:
    """Apply UAX #9 rule L2 reversing maximal contiguous slices from max_level down to lowest odd."""
    if not order:
        return
    order_levels = [levels[i] for i in order]
    max_level = max(order_levels)
    odd_levels = [lvl for lvl in order_levels if (lvl & 1) == 1]
    if not odd_levels:
        return
    lowest_odd = min(odd_levels)

    n = len(order)
    for lvl in range(max_level, lowest_odd - 1, -1):
        pos = 0
        while pos < n:
            if levels[order[pos]] >= lvl:
                start = pos
                while pos < n and levels[order[pos]] >= lvl:
                    pos += 1
                order[start:pos] = reversed(order[start:pos])
            else:
                pos += 1


def _apply_l3_nsm_reorder(
    order: List[int],
    orig_types: Sequence[str],
    levels: Sequence[int],
) -> None:
    """Apply UAX #9 rule L3 so combining marks remain immediately after their base character."""
    n = len(order)
    pos = 0
    while pos < n:
        ch_idx = order[pos]
        if orig_types[ch_idx] == "NSM" and (levels[ch_idx] & 1) == 1:
            lvl = levels[ch_idx]
            start = pos
            while pos < n and orig_types[order[pos]] == "NSM" and levels[order[pos]] == lvl:
                pos += 1
            # If the immediately following item at the same odd level was the base char
            # (logical index < first NSM index), reverse [nsm..., base] -> [base, nsm...].
            if pos < n and levels[order[pos]] == lvl and orig_types[order[pos]] != "NSM":
                if order[pos] < order[start]:
                    order[start : pos + 1] = reversed(order[start : pos + 1])
            pos += 1
        else:
            pos += 1


def _resolve_levels_from_types(
    orig_types: Sequence[str],
    chars: Sequence[Optional[str]],
    base_direction: str = "auto",
) -> Tuple[int, str, List[int]]:
    """Run full UAX #9 level resolution (P2-P3, X1-X10, W1-W7, N0-N2, I1-I2, L1)."""
    n = len(orig_types)
    resolved_dir = _normalize_base_direction(base_direction, orig_types)
    base_level = 1 if resolved_dir == "R" else 0
    if n == 0:
        return base_level, resolved_dir, []

    isolate_open_to_close, isolate_close_to_open = _match_isolates(orig_types)
    levels, types = _resolve_explicit_levels(orig_types, base_level, isolate_open_to_close)
    sequences = _build_isolating_run_sequences(
        orig_types=orig_types,
        types=types,
        levels=levels,
        base_level=base_level,
        isolate_open_to_close=isolate_open_to_close,
        isolate_close_to_open=isolate_close_to_open,
    )

    for seq in sequences:
        _resolve_weak_types(types, seq)
        embed_dir = _embedding_dir(levels[seq.indices[0]])
        _resolve_neutral_types(types, orig_types, chars, seq, embed_dir)
        _resolve_implicit_levels(types, levels, seq)

    # Propagate resolved levels onto X9-removed formatting characters
    last_lvl = base_level
    for idx, btype in enumerate(orig_types):
        if btype in _X9_REMOVED_TYPES:
            levels[idx] = last_lvl
        else:
            last_lvl = levels[idx]

    _apply_l1_whitespace_reset(orig_types, levels, base_level)
    return base_level, resolved_dir, levels


# ==============================================================================
# Public UAX #9 API
# ==============================================================================


def resolve_bidi_paragraph(
    text: str,
    base_direction: str = "auto",
    *,
    apply_mirroring: bool = True,
    strip_explicit: bool = False,
) -> BidiParagraphResult:
    """Resolve a single paragraph using UAX #9 (logical -> visual order).

    Args:
        text: Logical-order Unicode paragraph text.
        base_direction: 'auto' (P2/P3), 'L'/'LTR', or 'R'/'RTL'.
        apply_mirroring: When True, mirror L4-eligible glyphs at odd levels.
        strip_explicit: When True, omit explicit bidi control characters from visual_text/runs.

    Returns:
        BidiParagraphResult containing base level/direction, per-character levels,
        visual index ordering, reordered visual_text, and level-grouped BidiRuns.
    """
    orig_types = [bidi_class(ch) for ch in text]
    chars: List[Optional[str]] = list(text)
    base_level, resolved_dir, levels = _resolve_levels_from_types(
        orig_types=orig_types,
        chars=chars,
        base_direction=base_direction,
    )

    n = len(text)
    if n == 0:
        return BidiParagraphResult(
            base_level=base_level,
            base_direction=resolved_dir,
            levels=(),
            visual_order=(),
            visual_text="",
            runs=(),
        )

    order = list(range(n))
    _apply_l2_reorder(order, levels)
    _apply_l3_nsm_reorder(order, orig_types, levels)

    vis_chars: List[str] = []
    runs: List[BidiRun] = []
    run_chars: List[str] = []
    run_start = 0
    run_level: Optional[int] = None

    for idx in order:
        if strip_explicit and orig_types[idx] in _EXPLICIT_TYPES:
            continue
        ch = text[idx]
        lvl = levels[idx]
        if apply_mirroring and (lvl & 1) == 1:
            ch = BIDI_MIRROR_MAP.get(ch, ch)
        vis_pos = len(vis_chars)
        vis_chars.append(ch)

        if run_level is None:
            run_start = vis_pos
            run_level = lvl
            run_chars = [ch]
        elif lvl == run_level:
            run_chars.append(ch)
        else:
            runs.append(BidiRun(start=run_start, end=vis_pos, level=run_level, text="".join(run_chars)))
            run_start = vis_pos
            run_level = lvl
            run_chars = [ch]

    if run_level is not None:
        runs.append(
            BidiRun(start=run_start, end=len(vis_chars), level=run_level, text="".join(run_chars))
        )

    return BidiParagraphResult(
        base_level=base_level,
        base_direction=resolved_dir,
        levels=tuple(levels),
        visual_order=tuple(order),
        visual_text="".join(vis_chars),
        runs=tuple(runs),
    )


def get_display(
    text: str,
    base_direction: str = "auto",
    *,
    apply_mirroring: bool = True,
    strip_explicit: bool = True,
) -> str:
    """Convert logical-order text (single or multi-paragraph) into visual display order."""
    if not text:
        return ""

    # Preserve exact paragraph separators (\r\n, \n, \u2029)
    parts: List[str] = []
    start = 0
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
            para = text[start:i]
            parts.append(
                resolve_bidi_paragraph(
                    para,
                    base_direction=base_direction,
                    apply_mirroring=apply_mirroring,
                    strip_explicit=strip_explicit,
                ).visual_text
            )
            parts.append("\r\n")
            i += 2
            start = i
        elif ch in ("\n", "\u2029"):
            para = text[start:i]
            parts.append(
                resolve_bidi_paragraph(
                    para,
                    base_direction=base_direction,
                    apply_mirroring=apply_mirroring,
                    strip_explicit=strip_explicit,
                ).visual_text
            )
            parts.append(ch)
            i += 1
            start = i
        else:
            i += 1

    if start < n:
        parts.append(
            resolve_bidi_paragraph(
                text[start:n],
                base_direction=base_direction,
                apply_mirroring=apply_mirroring,
                strip_explicit=strip_explicit,
            ).visual_text
        )

    return "".join(parts)


# ==============================================================================
# Visual-to-Logical PDF Reordering Utilities
# ==============================================================================


def _token_bidi_class(token: str) -> Tuple[str, Optional[str]]:
    """Classify a multi-character text token into a representative UAX #9 bidi class."""
    if not token:
        return "ON", None
    if len(token) == 1:
        return bidi_class(token), token

    has_an = False
    has_en = False
    first_other: Optional[str] = None
    for ch in token:
        bcls = bidi_class(ch)
        if bcls in ("AL", "R", "L"):
            return bcls, None
        if bcls == "AN":
            has_an = True
        elif bcls == "EN":
            has_en = True
        elif first_other is None and bcls not in ("NSM", "BN"):
            first_other = bcls

    if has_an:
        return "AN", None
    if has_en:
        return "EN", None
    return first_other or "ON", None


def infer_visual_direction(tokens: Sequence[str], default: str = "L") -> str:
    """Infer logical paragraph base direction ('L' or 'R') from visually ordered tokens.

    Inspects edge strong directions and falls back to strong RTL vs LTR character counts
    when both scripts appear on opposite edges of a mixed visual line.
    """
    strong_seq: List[str] = []
    rtl_chars = 0
    ltr_chars = 0

    for tok in tokens:
        for ch in tok:
            bcls = bidi_class(ch)
            if bcls in ("R", "AL"):
                strong_seq.append("R")
                rtl_chars += 1
            elif bcls == "L":
                strong_seq.append("L")
                ltr_chars += 1

    if not strong_seq:
        return default

    if strong_seq[0] == "R" and strong_seq[-1] == "R":
        return "R"
    if strong_seq[0] == "L" and strong_seq[-1] == "L":
        return "L"
    if rtl_chars >= ltr_chars:
        return "R"
    return "L"


def reorder_visual_text_to_logical(
    visual_text: str,
    base_direction: str = "auto",
    *,
    unmirror: bool = True,
) -> str:
    """Convert visually ordered text (as extracted left-to-right from PDF) to logical order."""
    if not visual_text or not has_rtl_chars(visual_text):
        return visual_text

    norm = base_direction.upper().strip()
    if norm == "AUTO":
        resolved_dir = infer_visual_direction([ch for ch in visual_text], default="L")
    elif norm in ("R", "RTL"):
        resolved_dir = "R"
    elif norm in ("L", "LTR"):
        resolved_dir = "L"
    else:
        raise ValueError(f"Invalid base_direction: {base_direction!r}. Expected 'auto', 'L', or 'R'.")

    # UAX #9 L2+L3+L4 is an involution when applied with the paragraph's true base direction
    return resolve_bidi_paragraph(
        visual_text,
        base_direction=resolved_dir,
        apply_mirroring=unmirror,
        strip_explicit=False,
    ).visual_text


def resolve_visual_run_levels(
    texts: Sequence[str],
    base_direction: str = "auto",
) -> Tuple[str, Tuple[int, ...]]:
    """Resolve UAX #9 embedding levels for a sequence of visually ordered runs/words."""
    if not texts:
        default_dir = "R" if base_direction.upper().strip() in ("R", "RTL") else "L"
        return default_dir, ()

    norm = base_direction.upper().strip()
    if norm == "AUTO":
        resolved_dir = infer_visual_direction(texts, default="L")
    elif norm in ("R", "RTL"):
        resolved_dir = "R"
    elif norm in ("L", "LTR"):
        resolved_dir = "L"
    else:
        raise ValueError(f"Invalid base_direction: {base_direction!r}. Expected 'auto', 'L', or 'R'.")

    orig_types: List[str] = []
    chars: List[Optional[str]] = []
    for txt in texts:
        t_cls, t_ch = _token_bidi_class(txt)
        orig_types.append(t_cls)
        chars.append(t_ch)

    _, out_dir, levels = _resolve_levels_from_types(
        orig_types=orig_types,
        chars=chars,
        base_direction=resolved_dir,
    )
    return out_dir, tuple(levels)


def reorder_visual_runs_to_logical(
    items: Sequence[T],
    text_getter: Callable[[T], str],
    base_direction: str = "auto",
) -> List[T]:
    """Reorder a visually ordered sequence of runs/words into logical reading order."""
    if len(items) <= 1:
        return list(items)

    texts = [text_getter(item) for item in items]
    if not any(has_rtl_chars(t) for t in texts):
        return list(items)

    _, levels = resolve_visual_run_levels(texts, base_direction=base_direction)
    order = list(range(len(items)))
    _apply_l2_reorder(order, levels)
    return [items[i] for i in order]


def reorder_visual_token_strings(
    tokens: Sequence[str],
    base_direction: str = "auto",
    *,
    unmirror: bool = True,
) -> str:
    """Reorder adjacent visual tokens merged into a single word into logical Unicode text."""
    if not tokens:
        return ""
    if len(tokens) == 1 or not any(has_rtl_chars(t) for t in tokens):
        return "".join(tokens)

    if all(len(t) == 1 for t in tokens):
        return reorder_visual_text_to_logical(
            "".join(tokens),
            base_direction=base_direction,
            unmirror=unmirror,
        )

    _, levels = resolve_visual_run_levels(tokens, base_direction=base_direction)
    order = list(range(len(tokens)))
    _apply_l2_reorder(order, levels)

    out: List[str] = []
    for idx in order:
        tok = tokens[idx]
        if unmirror and len(tok) == 1 and (levels[idx] & 1) == 1:
            tok = BIDI_MIRROR_MAP.get(tok, tok)
        out.append(tok)
    return "".join(out)


__all__ = [
    "MAX_BIDI_DEPTH",
    "LRM",
    "RLM",
    "ALM",
    "LRE",
    "RLE",
    "PDF",
    "LRO",
    "RLO",
    "LRI",
    "RLI",
    "FSI",
    "PDI",
    "BIDI_BRACKET_OPEN_TO_CLOSE",
    "BIDI_BRACKET_CLOSE_TO_OPEN",
    "BIDI_MIRROR_MAP",
    "BidiRun",
    "BidiParagraphResult",
    "bidi_class",
    "is_rtl_char",
    "has_rtl_chars",
    "has_arabic_chars",
    "has_hebrew_chars",
    "mirror_char",
    "detect_base_direction",
    "resolve_bidi_paragraph",
    "get_display",
    "infer_visual_direction",
    "reorder_visual_text_to_logical",
    "resolve_visual_run_levels",
    "reorder_visual_runs_to_logical",
    "reorder_visual_token_strings",
]
