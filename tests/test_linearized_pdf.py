"""Tests for Step 77: Linearized PDF ('Fast Web View') Hint Stream Parser."""

from __future__ import annotations

import struct
import zlib

from anyconvert import convert, pdf_to_document_ir
from anyconvert.pdf.document import (
    PDFDocument,
    PageHintEntry,
    PageOffsetHintHeader,
    PrimaryHintTable,
    SharedObjectHintHeader,
)
from anyconvert.pdf.parser import PDFDict, PDFName


class _BitWriter:
    """Minimal MSB-first bit writer for constructing Annex F hint table fixtures."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._acc = 0
        self._bits = 0

    def write_bits(self, value: int, width: int) -> None:
        for i in range(width - 1, -1, -1):
            self._acc = (self._acc << 1) | ((value >> i) & 1)
            self._bits += 1
            if self._bits == 8:
                self._buf.append(self._acc)
                self._acc = 0
                self._bits = 0

    def align_to_byte(self) -> None:
        if self._bits > 0:
            self._buf.append(self._acc << (8 - self._bits))
            self._acc = 0
            self._bits = 0

    def to_bytes(self) -> bytes:
        self.align_to_byte()
        return bytes(self._buf)


def _encode_hint_stream_payload(
    *,
    num_objects: list[int],
    first_page_offset: int,
    page_lengths: list[int],
    content_offsets: list[int],
    content_lengths: list[int],
    shared_indices: list[list[int]],
    shared_numerators: list[list[int]],
    denominator: int = 16,
    shared_info: tuple[int, int, int, list[int], list[int], list[bool]] | None = None,
) -> tuple[bytes, int | None]:
    """Encode ISO 32000-1 Table F.3/F.4 and optional Table F.5/F.6 bytes."""

    def _bits_needed(max_val: int) -> int:
        return 0 if max_val <= 0 else max_val.bit_length()

    least_obj = min(num_objects)
    bits_obj = _bits_needed(max(num_objects) - least_obj)
    least_len = min(page_lengths)
    bits_len = _bits_needed(max(page_lengths) - least_len)
    least_coff = min(content_offsets)
    bits_coff = _bits_needed(max(content_offsets) - least_coff)
    least_clen = min(content_lengths)
    bits_clen = _bits_needed(max(content_lengths) - least_clen)

    max_scount = max((len(s) for s in shared_indices), default=0)
    bits_scount = _bits_needed(max_scount)
    max_sid = max((idx for s in shared_indices for idx in s), default=0)
    bits_sid = _bits_needed(max_sid)
    max_num = max((n for s in shared_numerators for n in s), default=0)
    bits_num = _bits_needed(max_num)

    header = struct.pack(
        ">IIHIHIHIHHHHH",
        least_obj,
        first_page_offset,
        bits_obj,
        least_len,
        bits_len,
        least_coff,
        bits_coff,
        least_clen,
        bits_clen,
        bits_scount,
        bits_sid,
        bits_num,
        denominator,
    )
    assert len(header) == 36

    bw = _BitWriter()
    for val in num_objects:
        bw.write_bits(val - least_obj, bits_obj)
    bw.align_to_byte()

    for val in page_lengths:
        bw.write_bits(val - least_len, bits_len)
    bw.align_to_byte()

    for refs in shared_indices:
        bw.write_bits(len(refs), bits_scount)
    bw.align_to_byte()

    for refs in shared_indices:
        for sid in refs:
            bw.write_bits(sid, bits_sid)
    bw.align_to_byte()

    for nums in shared_numerators:
        for num in nums:
            bw.write_bits(num, bits_num)
    bw.align_to_byte()

    for val in content_offsets:
        bw.write_bits(val - least_coff, bits_coff)
    bw.align_to_byte()

    for val in content_lengths:
        bw.write_bits(val - least_clen, bits_clen)
    bw.align_to_byte()

    payload = bytearray(header)
    payload.extend(bw.to_bytes())

    shared_offset: int | None = None
    if shared_info is not None:
        (
            first_shared_id,
            first_shared_off,
            num_first_shared,
            group_lengths,
            group_obj_counts,
            sig_flags,
        ) = shared_info
        shared_offset = len(payload)
        least_glen = min(group_lengths)
        bits_glen = _bits_needed(max(group_lengths) - least_glen)
        max_obj_delta = max(c - 1 for c in group_obj_counts)
        bits_gobj = _bits_needed(max_obj_delta)

        sheader = struct.pack(
            ">IIIIHIH",
            first_shared_id,
            first_shared_off,
            num_first_shared,
            len(group_lengths),
            bits_gobj,
            least_glen,
            bits_glen,
        )
        assert len(sheader) == 24

        sbw = _BitWriter()
        for glen in group_lengths:
            sbw.write_bits(glen - least_glen, bits_glen)
        sbw.align_to_byte()

        for flag in sig_flags:
            sbw.write_bits(1 if flag else 0, 1)
        sbw.align_to_byte()

        has_sig = any(sig_flags)
        for flag in sig_flags:
            if flag:
                for _ in range(16):
                    sbw.write_bits(0xAB, 8)
        if has_sig:
            sbw.align_to_byte()

        for count in group_obj_counts:
            sbw.write_bits(count - 1, bits_gobj)
        sbw.align_to_byte()

        payload.extend(sheader)
        payload.extend(sbw.to_bytes())

    return bytes(payload), shared_offset


def _build_linearized_pdf(
    *,
    num_pages: int = 3,
    first_page_index: int = 0,
    hint_before_first_page: bool = True,
    corrupt_hint_stream: bool = False,
    with_shared_signature: bool = True,
) -> bytes:
    """Build a genuine Annex F linearized PDF with exact fixed-width offsets."""
    # Object IDs:
    # 1: Linearization dict
    # 2: Catalog
    # 3: Pages root (defines inherited MediaBox)
    # 4: Shared font F1
    # 5: PrimaryHintStream
    # For each page p in 0..num_pages-1:
    #   page_id = 6 + p * 2
    #   content_id = 7 + p * 2
    catalog_id = 2
    pages_id = 3
    font_id = 4
    hint_id = 5
    page_ids = [6 + p * 2 for p in range(num_pages)]
    content_ids = [7 + p * 2 for p in range(num_pages)]
    first_page_obj_id = page_ids[first_page_index]
    max_obj_id = 5 + num_pages * 2

    header = b"%PDF-1.6\n%\xe2\xe3\xcf\xd3\n"

    def _make_lin_dict(
        file_len: int,
        hint_off: int,
        hint_len: int,
        first_end: int,
        main_xref: int,
    ) -> bytes:
        p_entry = f" /P {first_page_index:04d}" if first_page_index != 0 else ""
        return (
            f"1 0 obj\n<< /Linearized 1 /L {file_len:08d} "
            f"/H [ {hint_off:08d} {hint_len:08d} ] "
            f"/O {first_page_obj_id:04d} /E {first_end:08d} "
            f"/N {num_pages:04d} /T {main_xref:08d}{p_entry} >>\nendobj\n"
        ).encode("ascii")

    catalog_bytes = (
        f"{catalog_id} 0 obj\n<< /Type /Catalog /Pages {pages_id} 0 R >>\nendobj\n"
    ).encode("ascii")
    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    pages_bytes = (
        f"{pages_id} 0 obj\n<< /Type /Pages /Count {num_pages} "
        f"/MediaBox [0 0 612 792] /Kids [ {kids_str} ] >>\nendobj\n"
    ).encode("ascii")
    font_bytes = (
        f"{font_id} 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n"
    ).encode("ascii")

    page_obj_bytes: list[bytes] = []
    content_obj_bytes: list[bytes] = []
    raw_content_lens: list[int] = []
    for p in range(num_pages):
        pid = page_ids[p]
        cid = content_ids[p]
        txt = f"BT /F1 12 Tf 72 720 Td (Linearized Page {p + 1}) Tj ET".encode("latin-1")
        comp = zlib.compress(txt)
        raw_content_lens.append(len(comp))
        page_obj_bytes.append(
            (
                f"{pid} 0 obj\n<< /Type /Page /Parent {pages_id} 0 R "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                f"/Contents {cid} 0 R >>\nendobj\n"
            ).encode("ascii")
        )
        content_obj_bytes.append(
            f"{cid} 0 obj\n<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode(
                "ascii"
            )
            + comp
            + b"\nendstream\nendobj\n"
        )

    # First-pass placeholder hint stream size calculation
    def _assemble(hint_stream_obj: bytes) -> tuple[bytes, dict[int, int], int, int, int, int]:
        out = bytearray(header)
        offsets: dict[int, int] = {}

        # Part 2: Linearization dict (placeholder values)
        offsets[1] = len(out)
        lin_placeholder = _make_lin_dict(0, 0, 0, 0, 0)
        out.extend(lin_placeholder)

        # Part 4: Catalog
        offsets[catalog_id] = len(out)
        out.extend(catalog_bytes)

        hint_off = 0
        hint_len = len(hint_stream_obj)

        if hint_before_first_page:
            hint_off = len(out)
            offsets[hint_id] = hint_off
            out.extend(hint_stream_obj)

        # Part 6: First page (at first_page_index)
        offsets[page_ids[first_page_index]] = len(out)
        out.extend(page_obj_bytes[first_page_index])
        offsets[content_ids[first_page_index]] = len(out)
        out.extend(content_obj_bytes[first_page_index])
        first_end = len(out)

        if not hint_before_first_page:
            hint_off = len(out)
            offsets[hint_id] = hint_off
            out.extend(hint_stream_obj)

        # Part 7: Remaining pages
        for p in range(num_pages):
            if p == first_page_index:
                continue
            offsets[page_ids[p]] = len(out)
            out.extend(page_obj_bytes[p])
            offsets[content_ids[p]] = len(out)
            out.extend(content_obj_bytes[p])

        # Part 8: Pages tree & shared font
        offsets[pages_id] = len(out)
        out.extend(pages_bytes)
        offsets[font_id] = len(out)
        out.extend(font_bytes)

        # Part 11: Main xref table covering all objects
        main_xref = len(out)
        lines = [f"xref\n0 {max_obj_id + 1}\n0000000000 65535 f\r\n".encode("ascii")]
        for oid in range(1, max_obj_id + 1):
            lines.append(f"{offsets[oid]:010d} 00000 n\r\n".encode("ascii"))
        out.extend(b"".join(lines))
        out.extend(
            f"trailer\n<< /Size {max_obj_id + 1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{main_xref}\n%%EOF\n".encode("ascii")
        )

        # Patch Part 2 with exact same-length fixed-width values
        patched_lin = _make_lin_dict(len(out), hint_off, hint_len, first_end, main_xref)
        assert len(patched_lin) == len(lin_placeholder)
        out[offsets[1] : offsets[1] + len(patched_lin)] = patched_lin
        return bytes(out), offsets, hint_off, hint_len, first_end, main_xref

    # Measure offsets with a dummy hint object first, then encode real hint stream
    dummy_hint = (
        f"{hint_id} 0 obj\n<< /Type /PrimaryHintStream /S 000000 /Length 000000 "
        f"/Filter /FlateDecode >>\nstream\n\nendstream\nendobj\n"
    ).encode("ascii")
    # Build real hint stream payload iteratively until length stabilizes
    hint_obj = dummy_hint
    for _ in range(3):
        _, offsets, hint_off, hint_len, _, _ = _assemble(hint_obj)

        def _unadjust(abs_off: int) -> int:
            return abs_off - hint_len if abs_off > hint_off else abs_off

        ordered_pages = list(range(num_pages))
        p_offsets = [offsets[page_ids[p]] for p in ordered_pages]
        p_lengths = [
            len(page_obj_bytes[p]) + len(content_obj_bytes[p]) for p in ordered_pages
        ]
        c_offsets = [
            offsets[content_ids[p]] - offsets[page_ids[p]] for p in ordered_pages
        ]
        shared_indices = [[0] for _ in ordered_pages]
        shared_nums = [[8] for _ in ordered_pages]

        raw_hint, shared_off = _encode_hint_stream_payload(
            num_objects=[2] * num_pages,
            first_page_offset=_unadjust(p_offsets[0]),
            page_lengths=p_lengths,
            content_offsets=c_offsets,
            content_lengths=raw_content_lens,
            shared_indices=shared_indices,
            shared_numerators=shared_nums,
            denominator=16,
            shared_info=(
                font_id,
                _unadjust(offsets[font_id]),
                1,
                [len(font_bytes)],
                [1],
                [with_shared_signature],
            ),
        )
        assert shared_off is not None
        comp_hint = b"not-valid-zlib" if corrupt_hint_stream else zlib.compress(raw_hint)
        new_hint_obj = (
            f"{hint_id} 0 obj\n<< /Type /PrimaryHintStream /S {shared_off:06d} "
            f"/Length {len(comp_hint):06d} /Filter /FlateDecode >>\nstream\n".encode(
                "ascii"
            )
            + comp_hint
            + b"\nendstream\nendobj\n"
        )
        if len(new_hint_obj) == len(hint_obj):
            hint_obj = new_hint_obj
            break
        hint_obj = new_hint_obj

    final_pdf, _, _, _, _, _ = _assemble(hint_obj)
    return final_pdf


def test_linearized_dict_detection_and_primary_hint_stream_before_page0() -> None:
    """Detect /Linearized dict and decode Table F.3/F.4 + F.5/F.6 when hint precedes page 0."""
    pdf = _build_linearized_pdf(
        num_pages=3,
        hint_before_first_page=True,
        with_shared_signature=True,
    )
    with PDFDocument(pdf) as doc:
        assert doc.is_linearized is True
        lin = doc.linearization
        assert lin is not None
        assert lin.version == 1.0
        assert lin.file_length == len(pdf)
        assert lin.page_count == 3
        assert lin.first_page_index == 0
        assert lin.is_valid_length is True

        hint = doc.primary_hint_table
        assert isinstance(hint, PrimaryHintTable)
        assert isinstance(hint.page_header, PageOffsetHintHeader)
        assert hint.page_header.denominator == 16
        assert len(hint.pages) == 3

        for i in range(3):
            entry = doc.locate_page_hint(i)
            assert isinstance(entry, PageHintEntry)
            assert entry.page_index == i
            assert entry.num_objects == 2
            assert entry.shared_object_indices == (0,)
            assert entry.shared_object_numerators == (8,)
            # Verify adjusted byte offset points directly at the page object header
            expected_hdr = f"{6 + i * 2} 0 obj\n".encode("ascii")
            assert pdf[entry.byte_offset : entry.byte_offset + len(expected_hdr)] == expected_hdr

        assert isinstance(hint.shared_header, SharedObjectHintHeader)
        assert hint.shared_header.first_shared_obj_id == 4
        assert hint.shared_header.total_shared_entries == 1
        assert len(hint.shared_objects) == 1
        assert hint.shared_objects[0].has_signature is True
        assert hint.shared_objects[0].num_objects == 1
        assert "S" in hint.table_offsets


def test_linearized_hint_offset_adjustment_when_hint_after_page0() -> None:
    """Offsets after the primary hint stream are adjusted accurately per Annex F.4.2."""
    pdf = _build_linearized_pdf(
        num_pages=3,
        hint_before_first_page=False,
        with_shared_signature=False,
    )
    with PDFDocument(pdf) as doc:
        assert doc.is_linearized is True
        hint = doc.primary_hint_table
        assert hint is not None
        for i in range(3):
            entry = doc.locate_page_hint(i)
            assert entry is not None
            expected_hdr = f"{6 + i * 2} 0 obj\n".encode("ascii")
            assert pdf[entry.byte_offset : entry.byte_offset + len(expected_hdr)] == expected_hdr
        assert doc.locate_page_hint(-1) is None
        assert doc.locate_page_hint(3) is None


def test_linearized_first_page_fast_path_skips_siblings() -> None:
    """On a 50-page linearized PDF, page_count and get_first_page avoid loading pages 1..49."""
    pdf = _build_linearized_pdf(num_pages=50, hint_before_first_page=True)
    with PDFDocument(pdf) as doc:
        assert doc.is_linearized is True
        assert doc.page_count == 50
        first_page = doc.get_first_page()
        assert first_page["Type"] == PDFName("Page")
        # Inherited MediaBox walked strictly via /Parent without touching siblings
        assert doc.get_page_box(first_page, "MediaBox") == (0.0, 0.0, 612.0, 792.0)
        assert b"Linearized Page 1" in doc.get_page_content_bytes(first_page)

        # Sibling page objects (page 1..49 -> obj_ids 8, 10, ..., 104) must remain uncached
        cached_ids = set(doc.resolver._object_cache.keys())
        sibling_ids = {6 + p * 2 for p in range(1, 50)}
        assert cached_ids.isdisjoint(sibling_ids)


def test_linearized_nonzero_first_page_index() -> None:
    """Non-zero /P entry is honored by get_first_page()."""
    pdf = _build_linearized_pdf(num_pages=4, first_page_index=2)
    with PDFDocument(pdf) as doc:
        assert doc.is_linearized is True
        assert doc.linearization is not None
        assert doc.linearization.first_page_index == 2
        fp = doc.get_first_page()
        assert b"Linearized Page 3" in doc.get_page_content_bytes(fp)


def test_linearized_end_to_end_conversion() -> None:
    """Linearized multi-page PDF converts cleanly to DocumentIR, TXT, and DOCX."""
    pdf = _build_linearized_pdf(num_pages=3)
    ir = pdf_to_document_ir(pdf)
    assert len(ir.pages) == 3

    txt = convert(pdf, output_format="txt")
    assert b"Linearized Page 1" in txt
    assert b"Linearized Page 2" in txt
    assert b"Linearized Page 3" in txt

    docx = convert(pdf, output_format="docx")
    assert docx[:2] == b"PK"
    assert len(docx) > 500


def test_stale_linearized_pdf_falls_back_cleanly() -> None:
    """Appending trailing bytes invalidates /L so is_linearized is False yet PDF still opens."""
    pdf = _build_linearized_pdf(num_pages=2) + b"\n% trailing incremental comment\n"
    with PDFDocument(pdf) as doc:
        assert doc.linearization is not None
        assert doc.linearization.is_valid_length is False
        assert doc.is_linearized is False
        assert doc.primary_hint_table is None
        assert doc.page_count == 2
        assert b"Linearized Page 1" in doc.get_page_content_bytes(doc.get_page(0))


def test_truncated_linearized_pdf_recovers_first_page() -> None:
    """Partial linearized PDF truncated after first page still opens via XRef reconstruction."""
    pdf = _build_linearized_pdf(num_pages=3)
    marker = pdf.find(b"8 0 obj\n")
    assert marker > 0
    partial = pdf[:marker] + b"%%EOF\n"
    with PDFDocument(partial) as doc:
        assert doc.is_linearized is False
        assert doc.resolver.is_reconstructed is True
        page0 = doc.resolver.resolve_object(6)
        assert isinstance(page0, PDFDict)
        assert page0["Type"] == PDFName("Page")


def test_corrupt_hint_stream_degrades_gracefully() -> None:
    """Corrupt Flate payload in primary hint stream returns None without breaking conversion."""
    pdf = _build_linearized_pdf(num_pages=2, corrupt_hint_stream=True)
    with PDFDocument(pdf) as doc:
        assert doc.is_linearized is True
        assert doc.primary_hint_table is None
        assert doc.locate_page_hint(0) is None
        assert b"Linearized Page 1" in doc.get_page_content_bytes(doc.get_page(0))


def test_non_linearized_pdf_reports_false() -> None:
    """Standard non-linearized PDF reports is_linearized=False and no hint table."""
    body = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
    )
    offs = [body.find(f"{oid} 0 obj".encode("ascii")) for oid in (1, 2, 3)]
    xref_pos = len(body)
    xref = (
        b"xref\n0 4\n0000000000 65535 f\r\n"
        + b"".join(f"{o:010d} 00000 n\r\n".encode("ascii") for o in offs)
        + f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    with PDFDocument(body + xref) as doc:
        assert doc.linearization is None
        assert doc.is_linearized is False
        assert doc.primary_hint_table is None
        assert doc.locate_page_hint(0) is None
