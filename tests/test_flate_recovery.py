"""Tests for Step 78: Truncated & Corrupted Stream Deflate Recovery."""

from __future__ import annotations

import zlib

import pytest

from anyconvert import convert, pdf_to_document_ir
from anyconvert.exceptions import PDFSyntaxError
from anyconvert.pdf.document import PDFDocument
from anyconvert.pdf.filters import (
    FlateRecoveryResult,
    decode_stream,
    flate_decode,
    flate_decode_with_info,
)
from anyconvert.pdf.parser import PDFDict


def _make_compressible_text(lines: int = 80) -> bytes:
    return b"\n".join(
        f"Line {i:03d}: Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel.".encode(
            "ascii"
        )
        for i in range(lines)
    )


def test_healthy_flate_stream_reports_no_recovery() -> None:
    """Complete zlib stream decompresses cleanly with was_truncated_or_corrupt=False."""
    payload = _make_compressible_text(40)
    compressed = zlib.compress(payload)
    result = flate_decode_with_info(compressed)
    assert isinstance(result, FlateRecoveryResult)
    assert result.data == payload
    assert result.was_truncated_or_corrupt is False
    assert result.error is None


@pytest.mark.parametrize("ratio", [0.4, 0.6, 0.85])
def test_truncated_zlib_stream_recovers_prefix(ratio: float) -> None:
    """Artificially truncated zlib streams recover substantial prefix data."""
    payload = _make_compressible_text(200)
    compressed = zlib.compress(payload)
    cut = max(16, int(len(compressed) * ratio))
    truncated = compressed[:cut]

    result = flate_decode_with_info(truncated, lenient=True)
    assert result.was_truncated_or_corrupt is True
    assert result.error is not None and len(result.error) > 0
    assert len(result.data) > 0
    assert payload.startswith(result.data)
    assert flate_decode(truncated) == result.data


def test_strict_mode_raises_on_truncated_zlib_stream() -> None:
    """lenient=False preserves strict PDFSyntaxError behavior on truncated streams."""
    payload = _make_compressible_text(120)
    truncated = zlib.compress(payload)[:-12]
    with pytest.raises(PDFSyntaxError):
        flate_decode(truncated, lenient=False)
    with pytest.raises(PDFSyntaxError):
        decode_stream(truncated, "/FlateDecode", lenient=False)


def test_mid_stream_corrupt_block_salvages_earlier_data() -> None:
    """Mid-stream corruption recovers intact output up to the corrupted deflate block."""
    # Force multiple flush boundaries so earlier blocks are cleanly decodable
    comp = zlib.compressobj(level=6)
    part1 = _make_compressible_text(120) + b"\n"
    part2 = _make_compressible_text(120)
    c1 = comp.compress(part1) + comp.flush(zlib.Z_FULL_FLUSH)
    c2 = comp.compress(part2) + comp.flush(zlib.Z_FINISH)

    corrupted_c2 = bytearray(c2)
    for i in range(min(32, len(corrupted_c2))):
        corrupted_c2[i] ^= 0xFF
    corrupted = c1 + bytes(corrupted_c2)

    result = flate_decode_with_info(corrupted, lenient=True)
    assert result.was_truncated_or_corrupt is True
    assert len(result.data) >= len(part1)
    assert result.data.startswith(part1)


def test_corrupted_adler32_recovers_full_payload() -> None:
    """Flipping the trailing Adler-32 checksum byte still recovers 100% of plaintext."""
    payload = _make_compressible_text(60)
    compressed = bytearray(zlib.compress(payload))
    compressed[-1] ^= 0xFF

    result = flate_decode_with_info(bytes(compressed), lenient=True)
    assert result.was_truncated_or_corrupt is True
    assert result.data == payload


def test_leading_whitespace_before_zlib_header() -> None:
    """Leading whitespace before a valid zlib stream is stripped cleanly."""
    payload = b"Hello with leading whitespace"
    compressed = b"\r\n  " + zlib.compress(payload)
    result = flate_decode_with_info(compressed)
    assert result.data == payload
    assert result.was_truncated_or_corrupt is False


def test_truncated_raw_deflate_stream_recovers_prefix() -> None:
    """Truncated raw deflate stream (no zlib header) recovers intact prefix."""
    payload = _make_compressible_text(150)
    comp = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
    raw_deflate = comp.compress(payload) + comp.flush()
    truncated = raw_deflate[: int(len(raw_deflate) * 0.6)]

    result = flate_decode_with_info(truncated, lenient=True)
    assert result.was_truncated_or_corrupt is True
    assert len(result.data) > 0
    assert payload.startswith(result.data)


def test_truncated_flate_with_png_and_tiff_predictors() -> None:
    """Truncated Flate streams with PNG/TIFF predictors salvage all complete rows."""
    # PNG Predictor 12 (Up): 80 rows of 16 bytes + 1-byte filter tag (0 = None)
    png_rows = [bytes([0]) + bytes([(r * 7 + c) & 0xFF for c in range(16)]) for r in range(80)]
    raw_png = b"".join(png_rows)
    png_comp = zlib.compress(raw_png, level=1)
    png_trunc = png_comp[: int(len(png_comp) * 0.6)]
    png_params = PDFDict({"Predictor": 12, "Columns": 16, "Colors": 1, "BitsPerComponent": 8})
    png_out = flate_decode(png_trunc, params=png_params, lenient=True)
    assert len(png_out) > 0
    assert len(png_out) % 16 == 0
    expected_png_plain = b"".join(row[1:] for row in png_rows)
    assert expected_png_plain.startswith(png_out)

    # TIFF Predictor 2: 80 rows of 16 bytes (horizontal diff of constant row -> [10, 0, 0, ...])
    tiff_rows = [bytes([10 + (r & 0x0F)]) + bytes([1] * 15) for r in range(80)]
    tiff_comp = zlib.compress(b"".join(tiff_rows), level=1)
    tiff_trunc = tiff_comp[: int(len(tiff_comp) * 0.6)]
    tiff_params = PDFDict({"Predictor": 2, "Columns": 16, "Colors": 1, "BitsPerComponent": 8})
    tiff_out = flate_decode(tiff_trunc, params=tiff_params, lenient=True)
    assert len(tiff_out) > 0
    assert len(tiff_out) % 16 == 0
    assert tiff_out[0] == 10 and tiff_out[1] == 11 and tiff_out[2] == 12


@pytest.mark.parametrize("garbage", [b"invalid zlib data", b"not-valid-zlib", b"\x78\x9c"])
def test_unrecoverable_garbage_still_raises(garbage: bytes) -> None:
    """Completely unrecoverable non-deflate garbage raises PDFSyntaxError."""
    with pytest.raises(PDFSyntaxError):
        flate_decode(garbage, lenient=True)


def test_end_to_end_pdf_with_truncated_content_stream() -> None:
    """PDF with an artificially truncated Flate content stream still renders partial text."""
    # Build a multi-line content stream large enough that 55% truncation retains early lines
    lines = ["BT /F1 12 Tf 72 760 Td 14 TL"]
    lines.append("(HEADER_SURVIVES_TRUNCATION) Tj T*")
    for i in range(180):
        lines.append(f"(Row {i:03d} payload data for partial deflate recovery verification) Tj T*")
    lines.append("ET")
    content = "\n".join(lines).encode("latin-1")

    full_comp = zlib.compress(content, level=1)
    trunc_comp = full_comp[: int(len(full_comp) * 0.55)]

    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(trunc_comp)} /Filter /FlateDecode >>\nstream\n".encode(
                "ascii"
            )
            + trunc_comp
            + b"\nendstream\nendobj\n"
        ),
    ]
    body = bytearray(b"%PDF-1.4\n")
    offs: list[int] = []
    for o in objs:
        offs.append(len(body))
        body.extend(o)
    xref_pos = len(body)
    body.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f\r\n".encode("ascii"))
    for off in offs:
        body.extend(f"{off:010d} 00000 n\r\n".encode("ascii"))
    body.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    pdf_bytes = bytes(body)

    with PDFDocument(pdf_bytes) as doc:
        page_content = doc.get_page_content_bytes(doc.get_page(0))
        assert b"HEADER_SURVIVES_TRUNCATION" in page_content
        assert len(page_content) < len(content)

    ir = pdf_to_document_ir(pdf_bytes)
    assert len(ir.pages) == 1

    txt = convert(pdf_bytes, output_format="txt")
    assert b"HEADER_SURVIVES_TRUNCATION" in txt

    docx = convert(pdf_bytes, output_format="docx")
    assert docx[:2] == b"PK"
    assert len(docx) > 500
