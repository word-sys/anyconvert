"""TrueType and OpenType (SFNT) table directory, metrics, GSUB, and GPOS parser.

Parses binary SFNT containers adhering to ISO/IEC 14496-22 (OpenType) and Apple TrueType:
- Table directory: head, hhea, hmtx, maxp, cmap, OS/2, post, GSUB, GPOS, kern.
- Extracts unitsPerEm, ascender, descender, horizontal advance widths, and glyph mappings.
- Supports cmap formats 0, 4, and 12.
- Supports OpenType GSUB LookupType 4 (ligatures) and LookupType 7 (extension) for
  resolving standard ligatures (fi, fl, ffi, ffl, ff, st) without a /ToUnicode CMap.
- Supports OpenType GPOS LookupType 2 (formats 1 & 2) and LookupType 9 (extension),
  plus legacy TrueType kern format 0 fallback for horizontal kerning.
- Supports post Format 2.0 glyph name fallback for ligature resolution.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from anyconvert.common.geometry import BoundingBox
from anyconvert.exceptions import PDFFontError
from anyconvert.pdf.typography.encodings import glyph_name_to_unicode
from anyconvert.pdf.typography.font import BaseFont, FontMetrics


@dataclass(frozen=True, slots=True)
class SFNTTableRecord:
    """Represents an entry in the SFNT table directory."""

    tag: str
    checksum: int
    offset: int
    length: int


@dataclass(frozen=True, slots=True)
class GPOSClassKerningSubtable:
    """Class-based GPOS LookupType 2 Format 2 horizontal kerning subtable."""

    coverage: FrozenSet[int]
    class_def1: Dict[int, int]
    class_def2: Dict[int, int]
    class_pairs: Dict[Tuple[int, int], float]


# Canonical Unicode expansions for Alphabetic Presentation Form ligatures
_UNICODE_LIGATURE_EXPANSION: Dict[int, str] = {
    0xFB00: "ff",
    0xFB01: "fi",
    0xFB02: "fl",
    0xFB03: "ffi",
    0xFB04: "ffl",
    0xFB05: "st",
    0xFB06: "st",
}

# Common post Format 2.0 glyph names for standard Latin ligatures
_POST_LIGATURE_NAMES: Dict[str, str] = {
    "ff": "ff",
    "fi": "fi",
    "fl": "fl",
    "ffi": "ffi",
    "ffl": "ffl",
    "f_f": "ff",
    "f_i": "fi",
    "f_l": "fl",
    "f_f_i": "ffi",
    "f_f_l": "ffl",
    "st": "st",
    "s_t": "st",
    "ct": "ct",
    "c_t": "ct",
}

# Apple Mac Roman standard glyph name indices used by post Format 2.0 for ligatures
_MAC_STANDARD_LIGATURE_NAMES: Dict[int, str] = {
    192: "fi",
    193: "fl",
}

_GSUB_PREFERRED_FEATURES: FrozenSet[str] = frozenset({"liga", "clig", "rlig", "dlig"})
_GPOS_PREFERRED_FEATURES: FrozenSet[str] = frozenset({"kern"})

# Maximum range span guarded against corrupt Coverage/ClassDef Format 2 records
_MAX_RANGE_SPAN: int = 65536


# ==============================================================================
# OpenType Layout Binary Subtable Helpers
# ==============================================================================


def _parse_coverage(data: bytes, offset: int) -> List[int]:
    """Parse an OpenType Coverage table (Format 1 or Format 2) into covered glyph IDs."""
    if offset < 0 or offset + 4 > len(data):
        return []
    fmt, count = struct.unpack_from(">HH", data, offset)
    pos = offset + 4
    glyphs: List[int] = []

    if fmt == 1:
        for _ in range(count):
            if pos + 2 > len(data):
                break
            glyphs.append(struct.unpack_from(">H", data, pos)[0])
            pos += 2
    elif fmt == 2:
        for _ in range(count):
            if pos + 6 > len(data):
                break
            start_gid, end_gid, _start_cov_idx = struct.unpack_from(">HHH", data, pos)
            pos += 6
            if end_gid < start_gid or (end_gid - start_gid) >= _MAX_RANGE_SPAN:
                continue
            glyphs.extend(range(start_gid, end_gid + 1))

    return glyphs


def _parse_class_def(data: bytes, offset: int) -> Dict[int, int]:
    """Parse an OpenType ClassDef table (Format 1 or Format 2) into {gid: class_id}."""
    if offset < 0 or offset + 4 > len(data):
        return {}
    fmt = struct.unpack_from(">H", data, offset)[0]
    mapping: Dict[int, int] = {}

    if fmt == 1:
        if offset + 6 > len(data):
            return mapping
        start_gid, glyph_count = struct.unpack_from(">HH", data, offset + 2)
        pos = offset + 6
        for i in range(glyph_count):
            if pos + 2 > len(data):
                break
            cls = struct.unpack_from(">H", data, pos)[0]
            if cls != 0:
                mapping[start_gid + i] = cls
            pos += 2
    elif fmt == 2:
        range_count = struct.unpack_from(">H", data, offset + 2)[0]
        pos = offset + 4
        for _ in range(range_count):
            if pos + 6 > len(data):
                break
            start_gid, end_gid, cls = struct.unpack_from(">HHH", data, pos)
            pos += 6
            if end_gid < start_gid or (end_gid - start_gid) >= _MAX_RANGE_SPAN:
                continue
            if cls != 0:
                for gid in range(start_gid, end_gid + 1):
                    mapping[gid] = cls

    return mapping


def _value_record_size(value_format: int) -> int:
    """Return byte size of an OpenType GPOS ValueRecord for the given bitmask."""
    return 2 * bin(value_format & 0xFF).count("1")


def _read_value_record_x_advance(data: bytes, offset: int, value_format: int) -> int:
    """Read signed xAdvance adjustment from a GPOS ValueRecord, or 0 if absent."""
    if not (value_format & 0x0004):
        return 0
    pos = offset
    if value_format & 0x0001:
        pos += 2
    if value_format & 0x0002:
        pos += 2
    if pos + 2 > len(data):
        return 0
    return int(struct.unpack_from(">h", data, pos)[0])


def _parse_feature_lookup_order(
    data: bytes,
    feature_list_off: int,
    preferred_tags: FrozenSet[str],
    lookup_count: int,
) -> List[int]:
    """Return lookup indices ordered with preferred OpenType feature tags first."""
    ordered: List[int] = []
    seen: Set[int] = set()

    if 0 < feature_list_off and feature_list_off + 2 <= len(data):
        feat_count = struct.unpack_from(">H", data, feature_list_off)[0]
        pos = feature_list_off + 2
        for _ in range(feat_count):
            if pos + 6 > len(data):
                break
            tag_bytes, feat_rel_off = struct.unpack_from(">4sH", data, pos)
            pos += 6
            tag = tag_bytes.decode("ascii", errors="replace")
            if tag not in preferred_tags:
                continue
            feat_abs = feature_list_off + feat_rel_off
            if feat_abs + 4 > len(data):
                continue
            idx_count = struct.unpack_from(">H", data, feat_abs + 2)[0]
            idx_pos = feat_abs + 4
            for _ in range(idx_count):
                if idx_pos + 2 > len(data):
                    break
                l_idx = struct.unpack_from(">H", data, idx_pos)[0]
                idx_pos += 2
                if l_idx < lookup_count and l_idx not in seen:
                    seen.add(l_idx)
                    ordered.append(l_idx)

    # Append any remaining lookups not explicitly listed under preferred tags
    for l_idx in range(lookup_count):
        if l_idx not in seen:
            ordered.append(l_idx)

    return ordered


def _is_preferred_unicode(code_point: int) -> bool:
    """Return True when code_point is a non-PUA, non-presentation-ligature BMP scalar."""
    if code_point in _UNICODE_LIGATURE_EXPANSION:
        return False
    if 0xE000 <= code_point <= 0xF8FF:
        return False
    return 0x20 <= code_point <= 0xFFFF


class SFNTFont(BaseFont):
    """Parses and resolves TrueType / OpenType font tables and typographic metrics."""

    __slots__ = (
        "_data",
        "_tables",
        "_glyph_widths",
        "_cmap_char_to_glyph",
        "_num_glyphs",
        "_glyph_to_unicode",
        "_gsub_ligatures",
        "_ligature_unicode_map",
        "_gpos_pair_kerning",
        "_gpos_class_kerning",
        "_kern_pair_kerning",
        "_post_glyph_names",
    )

    def __init__(self, data: bytes, name: str = "EmbeddedFont") -> None:
        """Initialize SFNTFont by parsing raw TrueType/OpenType font bytes.

        Args:
            data: Raw SFNT binary data stream.
            name: Font name identifier.

        Raises:
            PDFFontError: If font data is malformed or missing required tables.
        """
        super().__init__(name=name)
        self._data: bytes = data
        self._tables: Dict[str, SFNTTableRecord] = {}
        self._glyph_widths: Dict[int, float] = {}
        self._cmap_char_to_glyph: Dict[int, int] = {}
        self._num_glyphs: int = 0
        self._glyph_to_unicode: Dict[int, str] = {}
        self._gsub_ligatures: Dict[int, Tuple[int, ...]] = {}
        self._ligature_unicode_map: Dict[int, str] = {}
        self._gpos_pair_kerning: Dict[Tuple[int, int], float] = {}
        self._gpos_class_kerning: List[GPOSClassKerningSubtable] = []
        self._kern_pair_kerning: Dict[Tuple[int, int], float] = {}
        self._post_glyph_names: Dict[int, str] = {}

        self._parse_table_directory()
        self._parse_tables()

    @property
    def gsub_ligatures(self) -> Dict[int, Tuple[int, ...]]:
        """Return copy of GSUB ligature map {ligature_gid: (component_gid_1, ...)}."""
        return dict(self._gsub_ligatures)

    @property
    def ligature_unicode_map(self) -> Dict[int, str]:
        """Return copy of resolved ligature Unicode map {ligature_gid: 'fi'|'fl'|...}."""
        return dict(self._ligature_unicode_map)

    @property
    def gpos_kerning_pairs(self) -> Dict[Tuple[int, int], float]:
        """Return copy of explicit GPOS Format 1 horizontal kerning pairs (1/1000 em)."""
        return dict(self._gpos_pair_kerning)

    def _get_table_data(self, tag: str) -> Optional[bytes]:
        """Return raw slice for table tag, or None if table is not present."""
        record = self._tables.get(tag)
        if record is None:
            return None
        end = record.offset + record.length
        if end > len(self._data):
            return None
        return self._data[record.offset : end]

    def _parse_table_directory(self) -> None:
        """Parse 12-byte SFNT header and table directory records."""
        data = self._data
        if len(data) < 12:
            raise PDFFontError("SFNT font data too small (< 12 bytes)", font_name=self.name)

        sfnt_version, num_tables = struct.unpack_from(">IH", data, 0)[:2]
        # Valid sfnt versions: 0x00010000 (TrueType), 0x4F54544F ('OTTO' OpenType/CFF), 0x74727565 ('true')
        valid_versions = (0x00010000, 0x4F54544F, 0x74727565)
        if sfnt_version not in valid_versions:
            pass

        pos = 12
        if len(data) < pos + num_tables * 16:
            raise PDFFontError(
                f"SFNT table directory truncated ({num_tables} tables expected)",
                font_name=self.name,
            )

        for _ in range(num_tables):
            tag_bytes, checksum, offset, length = struct.unpack_from(">4sIII", data, pos)
            pos += 16
            tag = tag_bytes.decode("ascii", errors="replace")
            self._tables[tag] = SFNTTableRecord(
                tag=tag,
                checksum=checksum,
                offset=offset,
                length=length,
            )

    def _parse_tables(self) -> None:
        """Parse head, maxp, hhea, hmtx, OS/2, post, cmap, GSUB, GPOS, and kern tables."""
        # 1. Parse 'head'
        head_data = self._get_table_data("head")
        if head_data is None or len(head_data) < 54:
            raise PDFFontError("Missing or corrupt 'head' table in SFNT font", font_name=self.name)

        units_per_em = struct.unpack_from(">H", head_data, 18)[0]
        if units_per_em <= 0:
            units_per_em = 1000

        x_min, y_min, x_max, y_max = struct.unpack_from(">hhhh", head_data, 36)
        scale = 1000.0 / units_per_em

        self.metrics.units_per_em = units_per_em
        self.metrics.bbox = BoundingBox(
            x0=x_min * scale,
            y0=y_min * scale,
            x1=x_max * scale,
            y1=y_max * scale,
        )

        # 2. Parse 'maxp'
        maxp_data = self._get_table_data("maxp")
        num_glyphs = 0
        if maxp_data is not None and len(maxp_data) >= 6:
            num_glyphs = struct.unpack_from(">H", maxp_data, 4)[0]
        self._num_glyphs = num_glyphs

        # 3. Parse 'hhea'
        hhea_data = self._get_table_data("hhea")
        num_h_metrics = 0
        if hhea_data is not None and len(hhea_data) >= 36:
            ascender, descender = struct.unpack_from(">hh", hhea_data, 4)
            num_h_metrics = struct.unpack_from(">H", hhea_data, 34)[0]
            self.metrics.ascender = ascender * scale
            self.metrics.descender = descender * scale

        # 4. Parse 'hmtx' (Horizontal metrics)
        hmtx_data = self._get_table_data("hmtx")
        last_width = 0.0
        if hmtx_data is not None:
            pos = 0
            for gid in range(num_h_metrics):
                if pos + 4 <= len(hmtx_data):
                    adv_width, _ = struct.unpack_from(">Hh", hmtx_data, pos)
                    norm_width = adv_width * scale
                    self._glyph_widths[gid] = norm_width
                    last_width = norm_width
                    pos += 4

            for gid in range(num_h_metrics, num_glyphs):
                self._glyph_widths[gid] = last_width

        if 0 in self._glyph_widths:
            self.metrics.default_width = self._glyph_widths[0]
        elif last_width > 0:
            self.metrics.default_width = last_width

        # 5. Parse 'OS/2' (Optional)
        os2_data = self._get_table_data("OS/2")
        if os2_data is not None and len(os2_data) >= 64:
            us_weight = struct.unpack_from(">H", os2_data, 4)[0]
            fs_selection = struct.unpack_from(">H", os2_data, 62)[0]
            self.metrics.is_bold = (us_weight >= 700) or bool(fs_selection & 0x20)
            self.metrics.is_italic = bool(fs_selection & 0x01)

            if len(os2_data) >= 90:
                sx_height, s_cap_height = struct.unpack_from(">hh", os2_data, 86)
                if s_cap_height > 0:
                    self.metrics.cap_height = s_cap_height * scale
                if sx_height > 0:
                    self.metrics.x_height = sx_height * scale

        # 6. Parse 'post' (Optional, including Format 2.0 glyph names)
        post_data = self._get_table_data("post")
        if post_data is not None and len(post_data) >= 16:
            italic_raw, is_fixed = struct.unpack_from(">iI", post_data, 4)[:2]
            self.metrics.italic_angle = italic_raw / 65536.0
            self.metrics.is_monospace = is_fixed != 0
            self._parse_post_glyph_names(post_data)

        # 7. Parse 'cmap' table
        cmap_data = self._get_table_data("cmap")
        if cmap_data is not None:
            self._parse_cmap_table(cmap_data)

        # 8. Parse optional OpenType layout tables ('GSUB', 'GPOS', 'kern')
        gsub_data = self._get_table_data("GSUB")
        if gsub_data is not None:
            self._parse_gsub_table(gsub_data)

        gpos_data = self._get_table_data("GPOS")
        if gpos_data is not None:
            self._parse_gpos_table(gpos_data, scale=scale)

        kern_data = self._get_table_data("kern")
        if kern_data is not None:
            self._parse_kern_table(kern_data, scale=scale)

        # Build reverse glyph-to-Unicode and resolved ligature maps
        self._build_glyph_unicode_map()

        # Build character code -> width map from cmap and glyph widths
        for char_code, gid in self._cmap_char_to_glyph.items():
            if gid in self._glyph_widths:
                self.widths[char_code] = self._glyph_widths[gid]

    def _parse_post_glyph_names(self, data: bytes) -> None:
        """Parse glyph names from a post Format 2.0 table."""
        if len(data) < 34:
            return
        version = struct.unpack_from(">I", data, 0)[0]
        if version != 0x00020000:
            return

        num_glyphs = struct.unpack_from(">H", data, 32)[0]
        idx_table_end = 34 + num_glyphs * 2
        if idx_table_end > len(data):
            return

        name_indices = struct.unpack_from(f">{num_glyphs}H", data, 34)
        pascal_names: List[str] = []
        pos = idx_table_end
        while pos < len(data):
            length = data[pos]
            pos += 1
            if pos + length > len(data):
                break
            pascal_names.append(data[pos : pos + length].decode("ascii", errors="replace"))
            pos += length

        for gid, n_idx in enumerate(name_indices):
            if n_idx < 258:
                mac_name = _MAC_STANDARD_LIGATURE_NAMES.get(n_idx)
                if mac_name is not None:
                    self._post_glyph_names[gid] = mac_name
            else:
                custom_idx = n_idx - 258
                if custom_idx < len(pascal_names):
                    self._post_glyph_names[gid] = pascal_names[custom_idx]

    def _parse_cmap_table(self, data: bytes) -> None:
        """Parse character-to-glyph mapping table."""
        if len(data) < 4:
            return

        version, num_subtables = struct.unpack_from(">HH", data, 0)
        subtable_offsets: List[int] = []

        pos = 4
        for _ in range(num_subtables):
            if pos + 8 > len(data):
                break
            plat_id, enc_id, offset = struct.unpack_from(">HHI", data, pos)
            pos += 8
            subtable_offsets.append(offset)

        for offset in subtable_offsets:
            if offset + 6 > len(data):
                continue
            format_type = struct.unpack_from(">H", data, offset)[0]

            if format_type == 4:
                self._parse_cmap_format_4(data, offset)
                break
            elif format_type == 12:
                self._parse_cmap_format_12(data, offset)
                break
            elif format_type == 0 and not self._cmap_char_to_glyph:
                self._parse_cmap_format_0(data, offset)

    def _parse_cmap_format_0(self, data: bytes, offset: int) -> None:
        """Parse cmap Format 0 (standard 256-byte table)."""
        if offset + 6 + 256 > len(data):
            return
        for char_code in range(256):
            gid = data[offset + 6 + char_code]
            if gid != 0:
                self._cmap_char_to_glyph[char_code] = gid

    def _parse_cmap_format_4(self, data: bytes, offset: int) -> None:
        """Parse cmap Format 4 (segmented mapping for 16-bit BMP Unicode)."""
        if offset + 14 > len(data):
            return

        length = struct.unpack_from(">H", data, offset + 2)[0]
        seg_count_x2 = struct.unpack_from(">H", data, offset + 6)[0]
        seg_count = seg_count_x2 // 2
        if offset + 14 + seg_count * 8 > len(data):
            return

        end_code_offset = offset + 14
        start_code_offset = end_code_offset + seg_count * 2 + 2
        id_delta_offset = start_code_offset + seg_count * 2
        id_range_offset_base = id_delta_offset + seg_count * 2

        end_codes = struct.unpack_from(f">{seg_count}H", data, end_code_offset)
        start_codes = struct.unpack_from(f">{seg_count}H", data, start_code_offset)
        id_deltas = struct.unpack_from(f">{seg_count}h", data, id_delta_offset)

        for i in range(seg_count):
            start = start_codes[i]
            end = end_codes[i]
            delta = id_deltas[i]
            range_off_pos = id_range_offset_base + i * 2
            range_off = struct.unpack_from(">H", data, range_off_pos)[0]

            if start == 0xFFFF or end == 0xFFFF:
                break

            for code in range(start, end + 1):
                if range_off == 0:
                    gid = (code + delta) & 0xFFFF
                else:
                    glyph_pos = range_off_pos + range_off + (code - start) * 2
                    if glyph_pos + 2 <= len(data):
                        val = struct.unpack_from(">H", data, glyph_pos)[0]
                        gid = (val + delta) & 0xFFFF if val != 0 else 0
                    else:
                        gid = 0

                if gid != 0:
                    self._cmap_char_to_glyph[code] = gid

    def _parse_cmap_format_12(self, data: bytes, offset: int) -> None:
        """Parse cmap Format 12 (segmented 32-bit Unicode coverage)."""
        if offset + 16 > len(data):
            return

        n_groups = struct.unpack_from(">I", data, offset + 12)[0]
        pos = offset + 16
        for _ in range(n_groups):
            if pos + 12 > len(data):
                break
            start_char, end_char, start_gid = struct.unpack_from(">III", data, pos)
            pos += 12

            for code in range(start_char, end_char + 1):
                gid = start_gid + (code - start_char)
                self._cmap_char_to_glyph[code] = gid

    # ==========================================================================
    # OpenType GSUB Table (Ligature Substitution)
    # ==========================================================================

    def _parse_gsub_table(self, data: bytes) -> None:
        """Parse OpenType GSUB v1.0/v1.1 ligature substitutions (LookupType 4 & 7)."""
        if len(data) < 10:
            return
        major_ver, _minor_ver, _script_off, feat_off, lookup_list_off = struct.unpack_from(
            ">HHHHH", data, 0
        )
        if major_ver != 1 or lookup_list_off <= 0 or lookup_list_off + 2 > len(data):
            return

        lookup_count = struct.unpack_from(">H", data, lookup_list_off)[0]
        lookup_order = _parse_feature_lookup_order(
            data, feat_off, _GSUB_PREFERRED_FEATURES, lookup_count
        )

        for l_idx in lookup_order:
            off_pos = lookup_list_off + 2 + l_idx * 2
            if off_pos + 2 > len(data):
                continue
            lookup_abs = lookup_list_off + struct.unpack_from(">H", data, off_pos)[0]
            if lookup_abs + 6 > len(data):
                continue
            lookup_type, _lookup_flag, subtable_count = struct.unpack_from(
                ">HHH", data, lookup_abs
            )
            if lookup_type not in (4, 7):
                continue

            for s_idx in range(subtable_count):
                s_off_pos = lookup_abs + 6 + s_idx * 2
                if s_off_pos + 2 > len(data):
                    break
                sub_abs = lookup_abs + struct.unpack_from(">H", data, s_off_pos)[0]
                if lookup_type == 4:
                    self._parse_gsub_ligature_subtable(data, sub_abs)
                elif lookup_type == 7:
                    if sub_abs + 8 > len(data):
                        continue
                    ext_fmt, ext_type, ext_rel = struct.unpack_from(">HHI", data, sub_abs)
                    if ext_fmt == 1 and ext_type == 4:
                        self._parse_gsub_ligature_subtable(data, sub_abs + ext_rel)

    def _parse_gsub_ligature_subtable(self, data: bytes, offset: int) -> None:
        """Parse GSUB LookupType 4 Format 1 ligature substitution subtable."""
        if offset < 0 or offset + 6 > len(data):
            return
        subst_fmt, cov_rel, lig_set_count = struct.unpack_from(">HHH", data, offset)
        if subst_fmt != 1:
            return

        covered = _parse_coverage(data, offset + cov_rel)
        limit = min(len(covered), lig_set_count)
        for i in range(limit):
            set_off_pos = offset + 6 + i * 2
            if set_off_pos + 2 > len(data):
                break
            lig_set_abs = offset + struct.unpack_from(">H", data, set_off_pos)[0]
            if lig_set_abs + 2 > len(data):
                continue
            first_gid = covered[i]
            lig_count = struct.unpack_from(">H", data, lig_set_abs)[0]
            for j in range(lig_count):
                lig_off_pos = lig_set_abs + 2 + j * 2
                if lig_off_pos + 2 > len(data):
                    break
                lig_abs = lig_set_abs + struct.unpack_from(">H", data, lig_off_pos)[0]
                if lig_abs + 4 > len(data):
                    continue
                lig_gid, comp_count = struct.unpack_from(">HH", data, lig_abs)
                if comp_count < 2 or lig_abs + 4 + (comp_count - 1) * 2 > len(data):
                    continue
                rest_gids = struct.unpack_from(f">{comp_count - 1}H", data, lig_abs + 4)
                if lig_gid not in self._gsub_ligatures:
                    self._gsub_ligatures[lig_gid] = (first_gid, *rest_gids)

    # ==========================================================================
    # OpenType GPOS Table & Legacy kern Fallback (Horizontal Kerning)
    # ==========================================================================

    def _parse_gpos_table(self, data: bytes, scale: float) -> None:
        """Parse OpenType GPOS v1.0/v1.1 horizontal kerning (LookupType 2 & 9)."""
        if len(data) < 10:
            return
        major_ver, _minor_ver, _script_off, feat_off, lookup_list_off = struct.unpack_from(
            ">HHHHH", data, 0
        )
        if major_ver != 1 or lookup_list_off <= 0 or lookup_list_off + 2 > len(data):
            return

        lookup_count = struct.unpack_from(">H", data, lookup_list_off)[0]
        lookup_order = _parse_feature_lookup_order(
            data, feat_off, _GPOS_PREFERRED_FEATURES, lookup_count
        )

        for l_idx in lookup_order:
            off_pos = lookup_list_off + 2 + l_idx * 2
            if off_pos + 2 > len(data):
                continue
            lookup_abs = lookup_list_off + struct.unpack_from(">H", data, off_pos)[0]
            if lookup_abs + 6 > len(data):
                continue
            lookup_type, _lookup_flag, subtable_count = struct.unpack_from(
                ">HHH", data, lookup_abs
            )
            if lookup_type not in (2, 9):
                continue

            for s_idx in range(subtable_count):
                s_off_pos = lookup_abs + 6 + s_idx * 2
                if s_off_pos + 2 > len(data):
                    break
                sub_abs = lookup_abs + struct.unpack_from(">H", data, s_off_pos)[0]
                if lookup_type == 2:
                    self._parse_gpos_pair_pos_subtable(data, sub_abs, scale=scale)
                elif lookup_type == 9:
                    if sub_abs + 8 > len(data):
                        continue
                    ext_fmt, ext_type, ext_rel = struct.unpack_from(">HHI", data, sub_abs)
                    if ext_fmt == 1 and ext_type == 2:
                        self._parse_gpos_pair_pos_subtable(data, sub_abs + ext_rel, scale=scale)

    def _parse_gpos_pair_pos_subtable(self, data: bytes, offset: int, scale: float) -> None:
        """Parse GPOS LookupType 2 PairPos subtable (Format 1 explicit pairs or Format 2 classes)."""
        if offset < 0 or offset + 8 > len(data):
            return
        pos_fmt, cov_rel, vf1, vf2 = struct.unpack_from(">HHHH", data, offset)
        vr1_size = _value_record_size(vf1)
        vr2_size = _value_record_size(vf2)
        covered = _parse_coverage(data, offset + cov_rel)

        if pos_fmt == 1:
            if offset + 10 > len(data):
                return
            pair_set_count = struct.unpack_from(">H", data, offset + 8)[0]
            rec_size = 2 + vr1_size + vr2_size
            limit = min(len(covered), pair_set_count)
            for i in range(limit):
                ps_off_pos = offset + 10 + i * 2
                if ps_off_pos + 2 > len(data):
                    break
                ps_abs = offset + struct.unpack_from(">H", data, ps_off_pos)[0]
                if ps_abs + 2 > len(data):
                    continue
                first_gid = covered[i]
                pair_count = struct.unpack_from(">H", data, ps_abs)[0]
                rec_pos = ps_abs + 2
                for _ in range(pair_count):
                    if rec_pos + rec_size > len(data):
                        break
                    second_gid = struct.unpack_from(">H", data, rec_pos)[0]
                    x_adv1 = _read_value_record_x_advance(data, rec_pos + 2, vf1)
                    x_adv2 = _read_value_record_x_advance(data, rec_pos + 2 + vr1_size, vf2)
                    kern_val = (x_adv1 + x_adv2) * scale
                    if kern_val != 0.0 and (first_gid, second_gid) not in self._gpos_pair_kerning:
                        self._gpos_pair_kerning[(first_gid, second_gid)] = kern_val
                    rec_pos += rec_size

        elif pos_fmt == 2:
            if offset + 16 > len(data):
                return
            cls1_rel, cls2_rel, cls1_count, cls2_count = struct.unpack_from(
                ">HHHH", data, offset + 8
            )
            class_def1 = _parse_class_def(data, offset + cls1_rel)
            class_def2 = _parse_class_def(data, offset + cls2_rel)
            rec_size = vr1_size + vr2_size
            class_pairs: Dict[Tuple[int, int], float] = {}
            rec_pos = offset + 16
            for c1 in range(cls1_count):
                for c2 in range(cls2_count):
                    if rec_pos + rec_size > len(data):
                        break
                    x_adv1 = _read_value_record_x_advance(data, rec_pos, vf1)
                    x_adv2 = _read_value_record_x_advance(data, rec_pos + vr1_size, vf2)
                    kern_val = (x_adv1 + x_adv2) * scale
                    if kern_val != 0.0:
                        class_pairs[(c1, c2)] = kern_val
                    rec_pos += rec_size
            if class_pairs and covered:
                self._gpos_class_kerning.append(
                    GPOSClassKerningSubtable(
                        coverage=frozenset(covered),
                        class_def1=class_def1,
                        class_def2=class_def2,
                        class_pairs=class_pairs,
                    )
                )

    def _parse_kern_table(self, data: bytes, scale: float) -> None:
        """Parse legacy TrueType 'kern' version 0 Format 0 horizontal kerning pairs."""
        if len(data) < 4:
            return
        version, num_tables = struct.unpack_from(">HH", data, 0)
        if version != 0:
            return

        pos = 4
        for _ in range(num_tables):
            if pos + 6 > len(data):
                break
            _sub_ver, sub_len, coverage = struct.unpack_from(">HHH", data, pos)
            if sub_len < 6 or pos + sub_len > len(data):
                break
            is_horizontal = bool(coverage & 0x0001)
            is_minimum = bool(coverage & 0x0002)
            is_cross_stream = bool(coverage & 0x0004)
            sub_fmt = (coverage >> 8) & 0xFF
            if is_horizontal and not is_minimum and not is_cross_stream and sub_fmt == 0:
                if pos + 14 <= len(data):
                    n_pairs = struct.unpack_from(">H", data, pos + 6)[0]
                    pair_pos = pos + 14
                    for _ in range(n_pairs):
                        if pair_pos + 6 > pos + sub_len:
                            break
                        left_gid, right_gid, val = struct.unpack_from(">HHh", data, pair_pos)
                        pair_pos += 6
                        if val != 0 and (left_gid, right_gid) not in self._kern_pair_kerning:
                            self._kern_pair_kerning[(left_gid, right_gid)] = val * scale
            pos += sub_len

    # ==========================================================================
    # Glyph-to-Unicode & Ligature Expansion
    # ==========================================================================

    def _build_glyph_unicode_map(self) -> None:
        """Construct reverse glyph-to-Unicode map incorporating cmap, GSUB ligatures, and post."""
        # 1. Reverse cmap preferring standard BMP printable scalars over PUA / presentation ligs
        raw_pref: Dict[int, int] = {}
        for char_code, gid in self._cmap_char_to_glyph.items():
            prev_cp = raw_pref.get(gid)
            if prev_cp is None:
                raw_pref[gid] = char_code
            elif not _is_preferred_unicode(prev_cp) and _is_preferred_unicode(char_code):
                raw_pref[gid] = char_code

        for gid, cp in raw_pref.items():
            if cp in _UNICODE_LIGATURE_EXPANSION:
                self._glyph_to_unicode[gid] = _UNICODE_LIGATURE_EXPANSION[cp]
            else:
                self._glyph_to_unicode[gid] = chr(cp)

        # 2. Expand GSUB ligatures (including chained recursive ligatures like ffi -> fi + i)
        def _resolve_lig(gid: int, visiting: Set[int]) -> Optional[str]:
            if gid in self._ligature_unicode_map:
                return self._ligature_unicode_map[gid]
            comps = self._gsub_ligatures.get(gid)
            if comps is None or gid in visiting:
                return self._glyph_to_unicode.get(gid)
            visiting.add(gid)
            parts: List[str] = []
            for comp_gid in comps:
                text = _resolve_lig(comp_gid, visiting)
                if not text:
                    visiting.discard(gid)
                    return None
                parts.append(text)
            visiting.discard(gid)
            expanded = "".join(parts)
            self._ligature_unicode_map[gid] = expanded
            return expanded

        for lig_gid in list(self._gsub_ligatures.keys()):
            expanded = _resolve_lig(lig_gid, set())
            if expanded:
                self._glyph_to_unicode[lig_gid] = expanded

        # 3. Fallback via post Format 2.0 glyph names for still-unmapped GIDs
        for gid, g_name in self._post_glyph_names.items():
            if gid in self._glyph_to_unicode:
                continue
            if g_name in _POST_LIGATURE_NAMES:
                lig_text = _POST_LIGATURE_NAMES[g_name]
                self._glyph_to_unicode[gid] = lig_text
                self._ligature_unicode_map[gid] = lig_text
            else:
                mapped = glyph_name_to_unicode(g_name)
                if mapped:
                    self._glyph_to_unicode[gid] = mapped

    # ==========================================================================
    # Public Query API
    # ==========================================================================

    def get_glyph_id(self, char_code: int) -> Optional[int]:
        """Return Glyph ID for character code, or None if unmapped."""
        return self._cmap_char_to_glyph.get(char_code)

    def get_glyph_width_by_id(self, glyph_id: int) -> float:
        """Return advance width for Glyph ID (normalized to 1/1000 units)."""
        return self._glyph_widths.get(glyph_id, self.metrics.default_width)

    def glyph_id_to_unicode(self, glyph_id: int) -> Optional[str]:
        """Resolve a Glyph ID to Unicode text via cmap, GSUB ligatures, or post names."""
        return self._glyph_to_unicode.get(glyph_id)

    def get_kerning(self, first_gid: int, second_gid: int) -> float:
        """Return horizontal kerning adjustment for (first_gid, second_gid) in 1/1000 em."""
        pair = (first_gid, second_gid)
        if pair in self._gpos_pair_kerning:
            return self._gpos_pair_kerning[pair]
        for sub in self._gpos_class_kerning:
            if first_gid in sub.coverage:
                c1 = sub.class_def1.get(first_gid, 0)
                c2 = sub.class_def2.get(second_gid, 0)
                val = sub.class_pairs.get((c1, c2))
                if val is not None:
                    return val
        return self._kern_pair_kerning.get(pair, 0.0)

    def get_kerning_for_chars(self, first_char: str, second_char: str) -> float:
        """Return horizontal kerning adjustment between two Unicode characters in 1/1000 em."""
        if not first_char or not second_char:
            return 0.0
        g1 = self._cmap_char_to_glyph.get(ord(first_char[0]))
        g2 = self._cmap_char_to_glyph.get(ord(second_char[0]))
        if g1 is None or g2 is None:
            return 0.0
        return self.get_kerning(g1, g2)

    def to_unicode(self, char_code: int) -> str:
        """Translate character code or fallback GID to Unicode string (expanding ligatures)."""
        if char_code in self.to_unicode_map:
            return self.to_unicode_map[char_code]
        if char_code in self._cmap_char_to_glyph:
            if char_code in _UNICODE_LIGATURE_EXPANSION:
                return _UNICODE_LIGATURE_EXPANSION[char_code]
            return chr(char_code)
        resolved = self.glyph_id_to_unicode(char_code)
        if resolved is not None:
            return resolved
        return super().to_unicode(char_code)


__all__ = [
    "SFNTTableRecord",
    "GPOSClassKerningSubtable",
    "SFNTFont",
]
