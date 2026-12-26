"""Unit and integration tests for SFNT, OpenType GSUB ligatures, GPOS/kern kerning, and post v2."""

from __future__ import annotations

import io
import struct
import unittest
import zipfile
from typing import Dict, List, Optional, Sequence, Tuple

from anyconvert.api import ConversionMode, convert_bytes, pdf_to_document_ir
from anyconvert.exceptions import PDFFontError
from anyconvert.pdf.typography.font import BaseFont, FontMetrics
from anyconvert.pdf.typography.sfnt import SFNTFont


def _build_cmap_format4(char_to_gid: Dict[int, int]) -> bytes:
    """Build a cmap table containing a Format 4 subtable mapping BMP codepoints to GIDs."""
    # Group contiguous codepoints with identical delta (gid - cp)
    items = sorted(char_to_gid.items())
    segments: List[Tuple[int, int, int]] = []
    for cp, gid in items:
        delta = gid - cp
        if segments and cp == segments[-1][1] + 1 and delta == segments[-1][2]:
            s, _, d = segments[-1]
            segments[-1] = (s, cp, d)
        else:
            segments.append((cp, cp, delta))
    segments.append((0xFFFF, 0xFFFF, 1))

    seg_count = len(segments)
    seg_count_x2 = seg_count * 2
    length = 16 + seg_count * 8

    fmt4 = bytearray()
    fmt4.extend(struct.pack(">HHHHHHH", 4, length, 0, seg_count_x2, 0, 0, 0))
    for _, end_cp, _ in segments:
        fmt4.extend(struct.pack(">H", end_cp))
    fmt4.extend(struct.pack(">H", 0))  # reservedPad
    for start_cp, _, _ in segments:
        fmt4.extend(struct.pack(">H", start_cp))
    for _, _, delta in segments:
        fmt4.extend(struct.pack(">h", delta))
    for _ in segments:
        fmt4.extend(struct.pack(">H", 0))  # idRangeOffset = 0

    cmap = bytearray()
    cmap.extend(struct.pack(">HH", 0, 1))
    cmap.extend(struct.pack(">HHI", 3, 1, 12))
    cmap.extend(fmt4)
    return bytes(cmap)


def _assemble_sfnt(tables: List[Tuple[bytes, bytes]]) -> bytes:
    """Assemble raw SFNT binary container from (tag, table_bytes) pairs."""
    num_tables = len(tables)
    header = struct.pack(">I4H", 0x00010000, num_tables, 64, 2, 32)
    curr_offset = 12 + num_tables * 16
    records = bytearray()
    payload = bytearray()
    for tag, tbl_bytes in tables:
        records.extend(struct.pack(">4sIII", tag, 0, curr_offset, len(tbl_bytes)))
        payload.extend(tbl_bytes)
        curr_offset += len(tbl_bytes)
    return header + bytes(records) + bytes(payload)


def build_synthetic_sfnt(
    units_per_em: int = 2048,
    ascender: int = 1600,
    descender: int = -400,
    glyph_widths: list[int] | None = None,
    extra_tables: Optional[List[Tuple[bytes, bytes]]] = None,
    char_to_gid: Optional[Dict[int, int]] = None,
) -> bytes:
    """Construct a minimal valid binary TrueType SFNT container for testing."""
    if glyph_widths is None:
        glyph_widths = [1024, 1200, 800]  # Glyph 0 (missing), Glyph 1 ('A'), Glyph 2 ('B')

    num_glyphs = len(glyph_widths)

    # 1. 'head' table (54 bytes)
    head_table = bytearray(54)
    struct.pack_into(">H", head_table, 18, units_per_em)
    struct.pack_into(">hhhh", head_table, 36, -100, -200, 1500, 1800)

    # 2. 'maxp' table (32 bytes)
    maxp_table = bytearray(32)
    struct.pack_into(">H", maxp_table, 4, num_glyphs)

    # 3. 'hhea' table (36 bytes)
    hhea_table = bytearray(36)
    struct.pack_into(">hh", hhea_table, 4, ascender, descender)
    struct.pack_into(">H", hhea_table, 34, num_glyphs)

    # 4. 'hmtx' table
    hmtx_table = bytearray()
    for w in glyph_widths:
        hmtx_table.extend(struct.pack(">Hh", w, 0))

    # 5. 'cmap' table
    cmap_map = char_to_gid if char_to_gid is not None else {65: 1, 66: 2}
    cmap_table = _build_cmap_format4(cmap_map)

    # 6. 'OS/2' table (96 bytes)
    os2_table = bytearray(96)
    struct.pack_into(">H", os2_table, 4, 700)
    struct.pack_into(">H", os2_table, 62, 0x21)
    struct.pack_into(">hh", os2_table, 86, 500, 700)

    tables: List[Tuple[bytes, bytes]] = [
        (b"OS/2", bytes(os2_table)),
        (b"cmap", cmap_table),
        (b"head", bytes(head_table)),
        (b"hhea", bytes(hhea_table)),
        (b"hmtx", bytes(hmtx_table)),
        (b"maxp", bytes(maxp_table)),
    ]
    if extra_tables:
        tables.extend(extra_tables)
    return _assemble_sfnt(tables)


def _build_gsub_ligature_table(
    lig_sets: Dict[int, Sequence[Tuple[int, Sequence[int]]]],
    *,
    feature_tag: bytes = b"liga",
    coverage_format: int = 1,
    use_extension: bool = False,
) -> bytes:
    """Build a synthetic OpenType GSUB table containing LookupType 4 (optionally via Type 7)."""
    first_gids = sorted(lig_sets.keys())

    # Coverage table
    if coverage_format == 1:
        cov = struct.pack(">HH", 1, len(first_gids)) + struct.pack(
            f">{len(first_gids)}H", *first_gids
        )
    else:
        # Format 2: RangeRecord per contiguous run
        cov_parts = bytearray(struct.pack(">HH", 2, len(first_gids)))
        for idx, gid in enumerate(first_gids):
            cov_parts.extend(struct.pack(">HHH", gid, gid, idx))
        cov = bytes(cov_parts)

    # LigatureSet tables
    set_blobs: List[bytes] = []
    for fg in first_gids:
        entries = lig_sets[fg]
        lig_blobs: List[bytes] = []
        for lig_gid, rest in entries:
            lig_blobs.append(
                struct.pack(f">{2 + len(rest)}H", lig_gid, 1 + len(rest), *rest)
            )
        header_len = 2 + 2 * len(lig_blobs)
        offs: List[int] = []
        cur = header_len
        for blob in lig_blobs:
            offs.append(cur)
            cur += len(blob)
        set_blobs.append(
            struct.pack(">H", len(lig_blobs))
            + struct.pack(f">{len(offs)}H", *offs)
            + b"".join(lig_blobs)
        )

    # LigatureSubstFormat1 subtable
    sub_hdr_len = 6 + 2 * len(set_blobs)
    cov_off = sub_hdr_len
    set_offs: List[int] = []
    cur = cov_off + len(cov)
    for sb in set_blobs:
        set_offs.append(cur)
        cur += len(sb)
    lig_subtable = (
        struct.pack(">HHH", 1, cov_off, len(set_blobs))
        + struct.pack(f">{len(set_offs)}H", *set_offs)
        + cov
        + b"".join(set_blobs)
    )

    if use_extension:
        ext_subtable = struct.pack(">HHI", 1, 4, 8) + lig_subtable
        lookup_type = 7
        subtable = ext_subtable
    else:
        lookup_type = 4
        subtable = lig_subtable

    lookup_tbl = struct.pack(">HHHH", lookup_type, 0, 1, 8) + subtable
    lookup_list = struct.pack(">HH", 1, 4) + lookup_tbl

    # FeatureList with single feature pointing to lookup index 0
    feat_tbl = struct.pack(">HHH", 0, 1, 0)
    feat_list = struct.pack(">H4sH", 1, feature_tag, 8) + feat_tbl

    # GSUB header: version 1.0, scriptList=0, featureList=10, lookupList=10+len(feat_list)
    feat_list_off = 10
    lookup_list_off = feat_list_off + len(feat_list)
    header = struct.pack(">HHHHH", 1, 0, 0, feat_list_off, lookup_list_off)
    return header + feat_list + lookup_list


def _build_gpos_pair_format1_table(
    pairs: Sequence[Tuple[int, int, int]],
    *,
    use_extension: bool = False,
) -> bytes:
    """Build a synthetic GPOS table with LookupType 2 Format 1 (xAdvance1 adjustment)."""
    by_first: Dict[int, List[Tuple[int, int]]] = {}
    for g1, g2, x_adv in pairs:
        by_first.setdefault(g1, []).append((g2, x_adv))

    first_gids = sorted(by_first.keys())
    cov = struct.pack(">HH", 1, len(first_gids)) + struct.pack(
        f">{len(first_gids)}H", *first_gids
    )

    ps_blobs: List[bytes] = []
    for g1 in first_gids:
        entries = by_first[g1]
        buf = bytearray(struct.pack(">H", len(entries)))
        for g2, x_adv in entries:
            # valueFormat1 = 0x0004 (xAdvance), valueFormat2 = 0
            buf.extend(struct.pack(">Hh", g2, x_adv))
        ps_blobs.append(bytes(buf))

    hdr_len = 10 + 2 * len(ps_blobs)
    cov_off = hdr_len
    ps_offs: List[int] = []
    cur = cov_off + len(cov)
    for pb in ps_blobs:
        ps_offs.append(cur)
        cur += len(pb)

    pos_subtable = (
        struct.pack(">HHHHH", 1, cov_off, 0x0004, 0x0000, len(ps_blobs))
        + struct.pack(f">{len(ps_offs)}H", *ps_offs)
        + cov
        + b"".join(ps_blobs)
    )

    if use_extension:
        subtable = struct.pack(">HHI", 1, 2, 8) + pos_subtable
        lookup_type = 9
    else:
        subtable = pos_subtable
        lookup_type = 2

    lookup_tbl = struct.pack(">HHHH", lookup_type, 0, 1, 8) + subtable
    lookup_list = struct.pack(">HH", 1, 4) + lookup_tbl
    feat_tbl = struct.pack(">HHH", 0, 1, 0)
    feat_list = struct.pack(">H4sH", 1, b"kern", 8) + feat_tbl
    feat_list_off = 10
    lookup_list_off = feat_list_off + len(feat_list)
    header = struct.pack(">HHHHH", 1, 0, 0, feat_list_off, lookup_list_off)
    return header + feat_list + lookup_list


def _build_gpos_pair_format2_table(
    covered_gids: Sequence[int],
    class1_map: Dict[int, int],
    class2_map: Dict[int, int],
    class1_count: int,
    class2_count: int,
    matrix: Dict[Tuple[int, int], int],
) -> bytes:
    """Build a synthetic GPOS table with LookupType 2 Format 2 (class-based kerning)."""
    cov = struct.pack(">HH", 1, len(covered_gids)) + struct.pack(
        f">{len(covered_gids)}H", *covered_gids
    )

    def _build_cls_def(cmap: Dict[int, int]) -> bytes:
        items = sorted(cmap.items())
        out = bytearray(struct.pack(">HH", 2, len(items)))
        for gid, cls in items:
            out.extend(struct.pack(">HHH", gid, gid, cls))
        return bytes(out)

    cd1 = _build_cls_def(class1_map)
    cd2 = _build_cls_def(class2_map)
    # Matrix of valueFormat1=0x0004 (int16), valueFormat2=0
    mat_buf = bytearray()
    for c1 in range(class1_count):
        for c2 in range(class2_count):
            mat_buf.extend(struct.pack(">h", matrix.get((c1, c2), 0)))

    cov_off = 16 + len(mat_buf)
    cd1_off = cov_off + len(cov)
    cd2_off = cd1_off + len(cd1)
    pos_subtable = (
        struct.pack(
            ">HHHHHHHH",
            2,
            cov_off,
            0x0004,
            0x0000,
            cd1_off,
            cd2_off,
            class1_count,
            class2_count,
        )
        + bytes(mat_buf)
        + cov
        + cd1
        + cd2
    )

    lookup_tbl = struct.pack(">HHHH", 2, 0, 1, 8) + pos_subtable
    lookup_list = struct.pack(">HH", 1, 4) + lookup_tbl
    feat_tbl = struct.pack(">HHH", 0, 1, 0)
    feat_list = struct.pack(">H4sH", 1, b"kern", 8) + feat_tbl
    feat_list_off = 10
    lookup_list_off = feat_list_off + len(feat_list)
    header = struct.pack(">HHHHH", 1, 0, 0, feat_list_off, lookup_list_off)
    return header + feat_list + lookup_list


def _build_legacy_kern_table(pairs: Sequence[Tuple[int, int, int]]) -> bytes:
    """Build a legacy TrueType 'kern' version 0 Format 0 horizontal kerning table."""
    pair_bytes = b"".join(struct.pack(">HHh", l_g, r_g, v) for l_g, r_g, v in pairs)
    sub_len = 14 + len(pair_bytes)
    subtable = (
        struct.pack(">HHHHHHH", 0, sub_len, 0x0001, len(pairs), 0, 0, 0)
        + pair_bytes
    )
    return struct.pack(">HH", 0, 1) + subtable


def _build_post_format2_table(glyph_names: Sequence[str]) -> bytes:
    """Build a TrueType 'post' Format 2.0 table mapping GIDs to ASCII glyph names."""
    header = bytearray(32)
    struct.pack_into(">I", header, 0, 0x00020000)

    indices: List[int] = []
    pascal = bytearray()
    custom_idx = 258
    for name in glyph_names:
        if name == "fi":
            indices.append(192)
        elif name == "fl":
            indices.append(193)
        else:
            raw = name.encode("ascii")
            indices.append(custom_idx)
            custom_idx += 1
            pascal.append(len(raw))
            pascal.extend(raw)

    return (
        bytes(header)
        + struct.pack(f">H{len(indices)}H", len(indices), *indices)
        + bytes(pascal)
    )


def _build_ligature_pdf_without_tounicode(sfnt_bytes: bytes, content_stream: bytes) -> bytes:
    """Build a synthetic PDF with Type 0 /Identity-H font embedding sfnt_bytes and NO /ToUnicode."""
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
        # Type 0 font intentionally lacking /ToUnicode
        (
            b"5 0 obj\n<< /Type /Font /Subtype /Type0 /BaseFont /LigatureTest "
            b"/Encoding /Identity-H /DescendantFonts [6 0 R] >>\nendobj\n"
        ),
        (
            b"6 0 obj\n<< /Type /Font /Subtype /CIDFontType2 /BaseFont /LigatureTest "
            b"/FontDescriptor 7 0 R /DW 500 >>\nendobj\n"
        ),
        (
            b"7 0 obj\n<< /Type /FontDescriptor /FontName /LigatureTest "
            b"/FontFile2 8 0 R /Ascent 800 /Descent -200 >>\nendobj\n"
        ),
        (
            f"8 0 obj\n<< /Length {len(sfnt_bytes)} >>\nstream\n".encode("ascii")
            + sfnt_bytes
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


class TestSFNTFont(unittest.TestCase):
    """Tests for TrueType / OpenType SFNT font parser, GSUB ligatures, and GPOS kerning."""

    def test_base_font_and_metrics(self) -> None:
        metrics = FontMetrics(ascender=750.0, descender=-250.0)
        base = BaseFont(name="TestFont", metrics=metrics, widths={65: 600.0})
        self.assertEqual(base.get_width(65), 600.0)
        self.assertEqual(base.get_width(66), 500.0)
        self.assertEqual(base.to_unicode(65), "A")
        self.assertEqual(base.to_unicode(1000), "\ufffd")

    def test_synthetic_sfnt_parsing(self) -> None:
        sfnt_bytes = build_synthetic_sfnt(
            units_per_em=2048,
            ascender=1600,
            descender=-400,
            glyph_widths=[1024, 1200, 800],
        )
        font = SFNTFont(sfnt_bytes, name="SyntheticTrueType")

        self.assertEqual(font.metrics.units_per_em, 2048)
        self.assertAlmostEqual(font.metrics.ascender, 781.25)
        self.assertAlmostEqual(font.metrics.descender, -195.3125)
        self.assertIsNotNone(font.metrics.bbox)
        assert font.metrics.bbox is not None
        self.assertAlmostEqual(font.metrics.bbox.x0, -100 * (1000.0 / 2048.0))

        self.assertEqual(font.get_glyph_id(65), 1)
        self.assertEqual(font.get_glyph_id(66), 2)
        self.assertIsNone(font.get_glyph_id(67))

        self.assertAlmostEqual(font.get_width(65), 585.9375)
        self.assertAlmostEqual(font.get_width(66), 390.625)

        self.assertTrue(font.metrics.is_bold)
        self.assertTrue(font.metrics.is_italic)

    def test_truncated_sfnt_raises(self) -> None:
        with self.assertRaises(PDFFontError):
            SFNTFont(b"\x00\x01\x00\x00")

    def test_gsub_ligatures_direct_chained_and_extension(self) -> None:
        # Chars: o(1), f(2), i(3), c(4), e(5), l(6), g(7), h(8), t(9)
        # Ligatures (unmapped in cmap): fi(10), fl(11), ffi(12 chained from fi+i? f+fi!), ffl(13)
        char_to_gid = {
            ord("o"): 1, ord("f"): 2, ord("i"): 3, ord("c"): 4, ord("e"): 5,
            ord("l"): 6, ord("g"): 7, ord("h"): 8, ord("t"): 9,
        }
        gsub_cov1 = _build_gsub_ligature_table(
            {
                2: [
                    (12, (2, 3)),   # f + f + i -> GID 12 (ffi)
                    (13, (2, 6)),   # f + f + l -> GID 13 (ffl)
                    (10, (3,)),     # f + i -> GID 10 (fi)
                    (11, (6,)),     # f + l -> GID 11 (fl)
                ],
                # Also test chained recursive ligature: fi(10) + f(2) -> GID 14 ("fif")
                10: [(14, (2,))],
            },
            coverage_format=1,
            use_extension=False,
        )
        sfnt = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 15,
            char_to_gid=char_to_gid,
            extra_tables=[(b"GSUB", gsub_cov1)],
        )
        font = SFNTFont(sfnt, name="LigFont")
        self.assertEqual(font.gsub_ligatures[10], (2, 3))
        self.assertEqual(font.ligature_unicode_map[10], "fi")
        self.assertEqual(font.ligature_unicode_map[11], "fl")
        self.assertEqual(font.ligature_unicode_map[12], "ffi")
        self.assertEqual(font.ligature_unicode_map[13], "ffl")
        self.assertEqual(font.ligature_unicode_map[14], "fif")
        self.assertEqual(font.glyph_id_to_unicode(12), "ffi")
        self.assertEqual(font.to_unicode(11), "fl")

        # Coverage Format 2 + LookupType 7 Extension Substitution
        gsub_ext = _build_gsub_ligature_table(
            {2: [(10, (3,)), (11, (6,))]},
            coverage_format=2,
            use_extension=True,
        )
        sfnt_ext = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 12,
            char_to_gid=char_to_gid,
            extra_tables=[(b"GSUB", gsub_ext)],
        )
        font_ext = SFNTFont(sfnt_ext, name="ExtLigFont")
        self.assertEqual(font_ext.glyph_id_to_unicode(10), "fi")
        self.assertEqual(font_ext.glyph_id_to_unicode(11), "fl")

    def test_gpos_and_legacy_kern_parsing(self) -> None:
        # GID 1='A', 2='V', 3='T', 4='o'
        cmap = {ord("A"): 1, ord("V"): 2, ord("T"): 3, ord("o"): 4}

        # 1. GPOS Format 1 explicit pair (scaled at 2000 UPM -> -160 becomes -80.0)
        gpos_f1 = _build_gpos_pair_format1_table([(1, 2, -160)], use_extension=False)
        sfnt_f1 = build_synthetic_sfnt(
            units_per_em=2000,
            glyph_widths=[1000] * 5,
            char_to_gid=cmap,
            extra_tables=[(b"GPOS", gpos_f1)],
        )
        font_f1 = SFNTFont(sfnt_f1, name="KernF1")
        self.assertAlmostEqual(font_f1.get_kerning(1, 2), -80.0)
        self.assertAlmostEqual(font_f1.get_kerning_for_chars("A", "V"), -80.0)
        self.assertEqual(font_f1.get_kerning_for_chars("A", "Z"), 0.0)
        self.assertEqual(font_f1.get_kerning_for_chars("", "V"), 0.0)
        self.assertIn((1, 2), font_f1.gpos_kerning_pairs)

        # 2. GPOS LookupType 9 Extension -> Format 1
        gpos_ext = _build_gpos_pair_format1_table([(3, 4, -100)], use_extension=True)
        sfnt_ext = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 5,
            char_to_gid=cmap,
            extra_tables=[(b"GPOS", gpos_ext)],
        )
        font_ext = SFNTFont(sfnt_ext, name="KernExt")
        self.assertAlmostEqual(font_ext.get_kerning_for_chars("T", "o"), -100.0)

        # 3. GPOS Format 2 class-based kerning
        gpos_f2 = _build_gpos_pair_format2_table(
            covered_gids=[1, 3],
            class1_map={1: 1, 3: 1},
            class2_map={2: 1, 4: 2},
            class1_count=2,
            class2_count=3,
            matrix={(1, 1): -70, (1, 2): -45},
        )
        sfnt_f2 = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 5,
            char_to_gid=cmap,
            extra_tables=[(b"GPOS", gpos_f2)],
        )
        font_f2 = SFNTFont(sfnt_f2, name="KernF2")
        self.assertAlmostEqual(font_f2.get_kerning_for_chars("A", "V"), -70.0)
        self.assertAlmostEqual(font_f2.get_kerning_for_chars("T", "o"), -45.0)
        self.assertEqual(font_f2.get_kerning_for_chars("A", "T"), 0.0)

        # 4. Legacy TrueType 'kern' Format 0 fallback
        kern_tbl = _build_legacy_kern_table([(1, 2, -60)])
        sfnt_kern = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 5,
            char_to_gid=cmap,
            extra_tables=[(b"kern", kern_tbl)],
        )
        font_kern = SFNTFont(sfnt_kern, name="LegacyKern")
        self.assertAlmostEqual(font_kern.get_kerning_for_chars("A", "V"), -60.0)

    def test_post_format2_ligature_fallback(self) -> None:
        cmap = {ord("a"): 1}
        post_tbl = _build_post_format2_table([".notdef", "a", "fi", "fl", "f_f_i", "f_f_l"])
        sfnt = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 6,
            char_to_gid=cmap,
            extra_tables=[(b"post", post_tbl)],
        )
        font = SFNTFont(sfnt, name="PostV2")
        self.assertEqual(font.glyph_id_to_unicode(2), "fi")
        self.assertEqual(font.glyph_id_to_unicode(3), "fl")
        self.assertEqual(font.glyph_id_to_unicode(4), "ffi")
        self.assertEqual(font.glyph_id_to_unicode(5), "ffl")

    def test_truncated_layout_tables_do_not_crash(self) -> None:
        sfnt = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 4,
            extra_tables=[
                (b"GSUB", b"\x00\x01\x00\x00\x00"),
                (b"GPOS", b"\x00\x01\x00\x00\x00\x00\x00\x10\x00\x20"),
                (b"kern", b"\x00\x00\x00\x01\x00\x00"),
                (b"post", struct.pack(">I", 0x00020000) + b"\x00" * 30),
            ],
        )
        font = SFNTFont(sfnt, name="CorruptLayout")
        self.assertEqual(font.gsub_ligatures, {})
        self.assertEqual(font.get_kerning(1, 2), 0.0)

    def test_end_to_end_pdf_ligatures_without_tounicode(self) -> None:
        # "office" encoded as [o(1), ffi(12), c(4), e(5)]
        # "flight" encoded as [fl(11), i(3), g(7), h(8), t(9)]
        char_to_gid = {
            ord("o"): 1, ord("f"): 2, ord("i"): 3, ord("c"): 4, ord("e"): 5,
            ord("l"): 6, ord("g"): 7, ord("h"): 8, ord("t"): 9,
        }
        gsub = _build_gsub_ligature_table(
            {
                2: [
                    (12, (2, 3)),  # ffi
                    (13, (2, 6)),  # ffl
                    (10, (3,)),    # fi
                    (11, (6,)),    # fl
                ]
            }
        )
        sfnt = build_synthetic_sfnt(
            units_per_em=1000,
            glyph_widths=[500] * 14,
            char_to_gid=char_to_gid,
            extra_tables=[(b"GSUB", gsub)],
        )

        # Build two-byte Identity-H CID strings (no /ToUnicode stream!)
        office_hex = b"<0001000C00040005>"  # o + ffi + c + e
        flight_hex = b"<000B0003000700080009>"  # fl + i + g + h + t
        content = (
            b"BT /F1 12 Tf 72 700 Td " + office_hex + b" Tj ET\n"
            b"BT /F1 12 Tf 72 670 Td " + flight_hex + b" Tj ET\n"
        )
        pdf_bytes = _build_ligature_pdf_without_tounicode(sfnt, content)

        doc_ir = pdf_to_document_ir(pdf_bytes)
        all_text = " ".join(
            getattr(b, "text", "") for b in doc_ir.pages[0].blocks
        )
        self.assertIn("office", all_text)
        self.assertIn("flight", all_text)

        txt_out = convert_bytes(pdf_bytes, output_format="txt", mode=ConversionMode.FLOW).decode("utf-8")
        self.assertIn("office", txt_out)
        self.assertIn("flight", txt_out)

        docx_bytes = convert_bytes(pdf_bytes, output_format="docx", mode=ConversionMode.FLOW)
        with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
            docx_xml = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("office", docx_xml)
        self.assertIn("flight", docx_xml)


if __name__ == "__main__":
    unittest.main()
