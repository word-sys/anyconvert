"""Tests for Step 76: Corrupted / Truncated XRef Auto-Reconstruction Engine."""

from __future__ import annotations

import zlib

import pytest

from anyconvert import convert, pdf_to_document_ir
from anyconvert.exceptions import PDFSyntaxError
from anyconvert.pdf.document import PDFDocument
from anyconvert.pdf.parser import PDFDict, PDFIndirectRef, PDFName, PDFString
from anyconvert.pdf.xref import XRefResolver


def _build_valid_pdf(
    text: str = "Hello Recovered World",
    *,
    include_info: bool = True,
    extra_objs: list[bytes] | None = None,
) -> tuple[bytes, int, bytes]:
    """Build a valid minimal PDF and return (body_bytes, xref_pos, full_bytes)."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    compressed = zlib.compress(content)

    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
        (
            b"3 0 obj\n"
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\n"
            b"endobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode(
                "ascii"
            )
            + compressed
            + b"\nendstream\nendobj\n"
        ),
    ]
    if include_info:
        objs.append(
            b"6 0 obj\n<< /Title (Recovered Report) /Author (Repair Engine) >>\nendobj\n"
        )
    if extra_objs:
        objs.extend(extra_objs)

    body = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for obj in objs:
        offsets.append(len(body))
        body.extend(obj)

    xref_pos = len(body)
    trailer_info = b" /Info 6 0 R" if include_info else b""
    xref_lines = [
        f"xref\n0 {len(objs) + 1}\n0000000000 65535 f\r\n".encode("ascii")
    ]
    for off in offsets:
        xref_lines.append(f"{off:010d} 00000 n\r\n".encode("ascii"))
    trailer = (
        b"".join(xref_lines)
        + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R".encode("ascii")
        + trailer_info
        + f" >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    body_bytes = bytes(body)
    return body_bytes, xref_pos, body_bytes + trailer


def test_healthy_pdf_is_not_reconstructed() -> None:
    """Normal valid PDFs use the native xref table without reconstruction."""
    _, _, full_pdf = _build_valid_pdf()
    with PDFDocument(full_pdf) as doc:
        assert doc.resolver.is_reconstructed is False
        assert doc.page_count == 1
        assert b"Hello Recovered World" in doc.get_page_content_bytes(doc.get_page(0))


def test_missing_xref_and_startxref_end_to_end() -> None:
    """PDF with no xref table, no trailer, and no startxref opens and converts cleanly."""
    body_bytes, _, _ = _build_valid_pdf("Missing XRef Recovery")
    damaged = body_bytes + b"%%EOF\n"

    with PDFDocument(damaged) as doc:
        assert doc.resolver.is_reconstructed is True
        assert doc.page_count == 1
        assert b"Missing XRef Recovery" in doc.get_page_content_bytes(doc.get_page(0))
        meta = doc.get_metadata()
        assert meta.get("Title") == "Recovered Report"

    ir = pdf_to_document_ir(damaged)
    assert len(ir.pages) == 1
    assert b"Missing XRef Recovery" in convert(damaged, output_format="txt")

    docx_bytes = convert(damaged, output_format="docx")
    assert docx_bytes[:2] == b"PK"
    assert len(docx_bytes) > 500


@pytest.mark.parametrize("bad_offset", [b"0", b"-12", b"999999", b"15", b"notanint"])
def test_corrupted_startxref_offsets(bad_offset: bytes) -> None:
    """Invalid, out-of-range, wrong, and non-integer startxref pointers auto-repair."""
    body_bytes, _, _ = _build_valid_pdf("Bad StartXRef")
    damaged = body_bytes + b"startxref\n" + bad_offset + b"\n%%EOF\n"

    with PDFDocument(damaged) as doc:
        assert doc.resolver.is_reconstructed is True
        assert doc.page_count == 1
        assert b"Bad StartXRef" in doc.get_page_content_bytes(doc.get_page(0))


def test_truncated_classic_xref_without_trailer() -> None:
    """Classic xref table truncated mid-subsection without a trailer reconstructs /Root and /Info."""
    body_bytes, xref_pos, _ = _build_valid_pdf("Truncated Table")
    damaged = (
        body_bytes
        + b"xref\n0 7\n0000000000 65535 f\r\n0000000009 00000 n\r\n"
        + f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )

    with PDFDocument(damaged) as doc:
        assert doc.resolver.is_reconstructed is True
        assert doc.page_count == 1
        assert b"Truncated Table" in doc.get_page_content_bytes(doc.get_page(0))
        assert doc.get_metadata().get("Author") == "Repair Engine"


def test_valid_xref_with_missing_root_repairs_catalog() -> None:
    """Syntactically valid xref whose trailer omits /Root repairs via PDFDocument.catalog."""
    body_bytes, xref_pos, full_pdf = _build_valid_pdf("Missing Root Key")
    damaged = full_pdf.replace(b"/Root 1 0 R ", b"")
    assert len(damaged) != len(full_pdf)
    assert f"startxref\n{xref_pos}".encode("ascii") in damaged
    assert len(body_bytes) == xref_pos

    with PDFDocument(damaged) as doc:
        assert doc.catalog["Type"] == PDFName("Catalog")
        assert doc.resolver.is_reconstructed is True
        assert doc.page_count == 1
        assert b"Missing Root Key" in doc.get_page_content_bytes(doc.get_page(0))


def test_shifted_byte_offsets_prepended_header() -> None:
    """Prepending junk bytes before %PDF-1.4 shifts every xref offset and still repairs."""
    _, _, full_pdf = _build_valid_pdf("Shifted Header Payload")
    prefix = b"X-Junk-Transport-Header: 1\r\n"
    assert len(prefix) == 28
    damaged = prefix + full_pdf

    with PDFDocument(damaged) as doc:
        assert doc.resolver.is_reconstructed is True
        assert doc.page_count == 1
        assert b"Shifted Header Payload" in doc.get_page_content_bytes(doc.get_page(0))


def test_shifted_entry_offsets_inside_valid_xref() -> None:
    """Valid startxref pointing to a valid xref with shifted entry offsets self-heals on resolve."""
    body_bytes, _, _ = _build_valid_pdf("Shifted Entry Offset")
    offs = [
        body_bytes.find(f"{oid} 0 obj".encode("ascii")) for oid in range(1, 7)
    ]
    xref_pos = len(body_bytes)
    lines = [b"xref\n0 7\n0000000000 65535 f\r\n"]
    for off in offs:
        lines.append(f"{off + 10:010d} 00000 n\r\n".encode("ascii"))
    damaged = (
        body_bytes
        + b"".join(lines)
        + f"trailer\n<< /Size 7 /Root 1 0 R /Info 6 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )

    resolver = XRefResolver(damaged)
    assert resolver.table.reconstructed is False
    catalog = resolver.resolve_object(1)
    assert isinstance(catalog, PDFDict)
    assert catalog["Type"] == PDFName("Catalog")
    assert resolver.is_reconstructed is True

    with PDFDocument(damaged) as doc:
        assert doc.page_count == 1
        assert b"Shifted Entry Offset" in doc.get_page_content_bytes(doc.get_page(0))


def test_incremental_updates_keep_latest_revision() -> None:
    """Forward linear reconstruction lets later incremental updates overwrite earlier revisions."""
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
        b"5 0 obj\n(First Revision)\nendobj\n"
        b"5 0 obj\n(Second Revision)\nendobj\n"
        b"%%EOF\n"
    )

    resolver = XRefResolver(pdf)
    assert resolver.is_reconstructed is True
    obj5 = resolver.resolve_object(5)
    assert isinstance(obj5, PDFString)
    assert obj5.as_bytes() == b"Second Revision"


def test_corrupted_xref_stream_recovers_obj_stm() -> None:
    """When a /Type /XRef stream is corrupt, /Type /ObjStm objects and /Root are recovered."""
    # Pack catalog (1), pages (2), page (3), and scalar (10) inside ObjStm 5
    body_parts = [
        b"<< /Type /Catalog /Pages 2 0 R >> ",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >> ",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >> ",
        b"(Inside ObjStm)",
    ]
    header_tokens: list[bytes] = []
    rel = 0
    for oid, part in zip((1, 2, 3, 10), body_parts):
        header_tokens.append(f"{oid} {rel} ".encode("ascii"))
        rel += len(part)
    header = b"".join(header_tokens)
    stm_payload = zlib.compress(header + b"".join(body_parts))

    pdf_header = b"%PDF-1.5\n"
    obj_stm = (
        f"5 0 obj\n<< /Type /ObjStm /N 4 /First {len(header)} /Length {len(stm_payload)} /Filter /FlateDecode >>\nstream\n".encode(
            "ascii"
        )
        + stm_payload
        + b"\nendstream\nendobj\n"
    )
    corrupt_xref_data = b"not-valid-zlib-data"
    xref_pos = len(pdf_header) + len(obj_stm)
    corrupt_xref = (
        f"6 0 obj\n<< /Type /XRef /Size 11 /Root 1 0 R /W [1 2 1] /Filter /FlateDecode /Length {len(corrupt_xref_data)} >>\nstream\n".encode(
            "ascii"
        )
        + corrupt_xref_data
        + b"\nendstream\nendobj\n"
        + f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    damaged = pdf_header + obj_stm + corrupt_xref

    with PDFDocument(damaged) as doc:
        assert doc.resolver.is_reconstructed is True
        assert doc.trailer.get("Root") == PDFIndirectRef(1, 0)
        assert doc.page_count == 1
        obj10 = doc.resolver.resolve_object(10)
        assert isinstance(obj10, PDFString)
        assert obj10.as_bytes() == b"Inside ObjStm"


def test_false_positive_resistance_in_streams_strings_and_comments() -> None:
    """Fake object/trailer markers inside streams, strings, and comments are ignored."""
    fake_stream_payload = (
        b"99 0 obj\n<< /Type /Catalog /Pages 98 0 R >>\nendobj\n"
        b"trailer\n<< /Size 100 /Root 99 0 R >>\n"
    )
    extras = [
        (
            f"7 0 obj\n<< /Length {len(fake_stream_payload)} >>\nstream\n".encode(
                "ascii"
            )
            + fake_stream_payload
            + b"\nendstream\nendobj\n"
        ),
        b"8 0 obj\n(88 0 obj << /Type /Catalog >> endobj)\nendobj\n",
        b"% 77 0 obj << /Type /Catalog >> endobj\n",
    ]
    body_bytes, _, _ = _build_valid_pdf("Real Document", extra_objs=extras)
    damaged = body_bytes + b"%%EOF\n"

    with PDFDocument(damaged) as doc:
        assert doc.resolver.is_reconstructed is True
        assert doc.trailer.get("Root") == PDFIndirectRef(1, 0)
        assert doc.resolver.table.get_entry(99) is None
        assert doc.resolver.table.get_entry(88) is None
        assert doc.resolver.table.get_entry(77) is None
        assert doc.page_count == 1
        assert b"Real Document" in doc.get_page_content_bytes(doc.get_page(0))


def test_truncated_trailing_object_recovers_earlier_objects() -> None:
    """A partial/truncated object at EOF does not prevent recovering preceding valid objects."""
    body_bytes, _, _ = _build_valid_pdf("Survives EOF Truncation")
    damaged = body_bytes + b"99 0 obj\n<< /Type /Annot /Contents (cut off"

    with PDFDocument(damaged) as doc:
        assert doc.resolver.is_reconstructed is True
        assert doc.page_count == 1
        assert b"Survives EOF Truncation" in doc.get_page_content_bytes(doc.get_page(0))
        assert doc.resolver.table.get_entry(99) is None


@pytest.mark.parametrize(
    "invalid_data",
    [b"", b"plain text garbage without pdf objects", b"%PDF-1.4\n%%EOF\n"],
)
def test_invalid_non_pdf_data_still_raises(invalid_data: bytes) -> None:
    """Buffers with zero valid indirect objects still raise PDFSyntaxError."""
    with pytest.raises(PDFSyntaxError):
        PDFDocument(invalid_data).catalog
