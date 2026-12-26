"""Zero-copy memoryview invariants, stream boundary scanning, and tracemalloc verification tests."""

from __future__ import annotations

import tracemalloc

import pytest

from anyconvert.api import pdf_to_document_ir
from anyconvert.common.reader import (
    PDF_DELIM_TABLE,
    PDF_STOP_TABLE,
    PDF_WS_TABLE,
    ByteReader,
)
from anyconvert.exceptions import PDFSyntaxError
from anyconvert.pdf.lexer import PDFLexer, TokenType, _NAME_CACHE
from anyconvert.pdf.parser import PDFIndirectObject, PDFParser, PDFStream, PDFString
from tests.test_api_cli_e2e import build_synthetic_multipage_pdf


# ==============================================================================
# 1. ByteReader Zero-Copy Invariants
# ==============================================================================


def test_bytereader_readonly_views_and_zero_copy_subreader() -> None:
    raw = b"Header\r\n" + (b"X" * 200000) + b"\nMARKER_TARGET\nTrailer\n%%EOF"
    reader = ByteReader(raw)
    assert reader.view.readonly is True
    assert PDF_WS_TABLE[0x20] == 1 and PDF_WS_TABLE[ord("A")] == 0
    assert PDF_DELIM_TABLE[ord("(")] == 1 and PDF_DELIM_TABLE[ord("A")] == 0
    assert PDF_STOP_TABLE[0x0A] == 1 and PDF_STOP_TABLE[ord("/")] == 1 and PDF_STOP_TABLE[ord("Z")] == 0

    line_view = reader.read_line_view()
    assert isinstance(line_view, memoryview) and line_view.readonly is True
    assert line_view.tobytes() == b"Header"
    assert reader.slice(0, 6).readonly is True
    assert reader.peek_bytes(4).readonly is True
    assert reader.read_bytes(4).readonly is True
    assert reader.read_exact(4).readonly is True

    # sub_reader preserves raw buffer fast path for find/rfind
    sub = reader.sub_reader(8, len(raw) - 5)
    assert sub.view.readonly is True
    assert sub.match_at(sub.length - 8, b"Trailer") is True
    assert sub.find(b"MARKER_TARGET") == 200001
    assert sub.rfind(b"Trailer") == sub.length - 8

    # Chunked fallback on sliced external memoryview across 64 KiB boundary
    boundary_pos = 65533
    big = bytearray(140000)
    big[boundary_pos : boundary_pos + 10] = b"BOUNDARY!!"
    ext_mv = memoryview(big)[1 : len(big) - 1]
    ext_reader = ByteReader(ext_mv)
    assert ext_reader._raw_buf is None
    assert ext_reader.find(b"BOUNDARY!!") == boundary_pos - 1
    assert ext_reader.rfind(b"BOUNDARY!!") == boundary_pos - 1
    assert ext_reader.find(b"NOT_PRESENT") == -1
    assert ext_reader.rfind(b"NOT_PRESENT") == -1


def test_bytereader_search_zero_copy_allocations() -> None:
    buf = b"A" * (4 * 1024 * 1024) + b"NEEDLE_END"
    reader = ByteReader(buf)

    tracemalloc.start()
    try:
        for _ in range(10):
            assert reader.find(b"NEEDLE_END") == 4 * 1024 * 1024
            assert reader.rfind(b"NEEDLE_END") == 4 * 1024 * 1024
            assert reader.match_at(4 * 1024 * 1024, b"NEEDLE_END") is True
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 64 * 1024, f"Expected <64 KiB peak during zero-copy search, got {peak} bytes (current={current})"


# ==============================================================================
# 2. PDFLexer Zero-Copy Tokens, Fast Paths & Stream Bounds
# ==============================================================================


def test_lexer_zero_copy_tokens_and_edge_cases() -> None:
    payload = (
        b"<< /Type /Page /CustomUnseenName /Esc#20Name "
        b"/S1 (Hello (nested) World) "
        b"/S2 (Esc\\nTab\\tOct\\101Cont\\\r\nEnd) "
        b"/H1 <48656C6C6F> /H2 < 48 65 6C 6C 6 > "
        b"/Nums [0 42 -17 +9 3.14 -.002 12.] true false null >>"
    )
    lexer = PDFLexer(payload)
    tokens = []
    while True:
        tok = lexer.next_token()
        assert isinstance(tok.raw_bytes, memoryview) and tok.raw_bytes.readonly is True
        assert tok.raw_view is tok.raw_bytes
        if tok.type == TokenType.EOF:
            break
        tokens.append(tok)

    # Unescaped literal string value is a read-only zero-copy memoryview
    s1_tok = next(t for t in tokens if t.type == TokenType.STRING and t.value == b"Hello (nested) World")
    assert isinstance(s1_tok.value, memoryview) and s1_tok.value.readonly is True

    # Escaped literal string decodes cleanly to bytes
    s2_tok = next(t for t in tokens if t.type == TokenType.STRING and t.value != b"Hello (nested) World")
    assert isinstance(s2_tok.value, bytes)
    assert s2_tok.value == b"Esc\nTab\tOctAContEnd"

    # Hex strings (even unspaced fast path and spaced odd-nibble path)
    hex_toks = [t for t in tokens if t.type == TokenType.HEX_STRING]
    assert hex_toks[0].value == b"Hello"
    assert hex_toks[1].value == b"Hell`"

    # Names (cached, uncached, hex-escaped)
    names = [t.value for t in tokens if t.type == TokenType.NAME]
    assert "Type" in names and "Page" in names and "CustomUnseenName" in names and "Esc Name" in names
    # Verify cached keys are plain bytes (never pinning the source buffer)
    for k in _NAME_CACHE:
        assert isinstance(k, bytes)

    # Numbers
    nums = [t.value for t in tokens if t.type == TokenType.NUMBER]
    assert nums == [0, 42, -17, 9, 3.14, -0.002, 12.0]

    # Invalid hex string character raises PDFSyntaxError
    with pytest.raises(PDFSyntaxError):
        PDFLexer(b"<48ZZ>").next_token()

    # Unterminated hex string raises PDFSyntaxError
    with pytest.raises(PDFSyntaxError):
        PDFLexer(b"<4865").next_token()


def test_scan_stream_bounds_valid_fallback_and_errors() -> None:
    # Fast path with accurate /Length
    raw_ok = b"stream\r\nABCDE\r\nendstream"
    lex_ok = PDFLexer(raw_ok)
    assert lex_ok.next_token().value == "stream"
    mv_ok = lex_ok.scan_stream_bounds(length_hint=5)
    assert isinstance(mv_ok, memoryview) and mv_ok.readonly is True
    assert mv_ok.tobytes() == b"ABCDE"

    # Fallback when length_hint is inaccurate (scans to endstream and trims CRLF)
    raw_fb = b"stream\nHELLO STREAM\r\nendstream"
    lex_fb = PDFLexer(raw_fb)
    assert lex_fb.next_token().value == "stream"
    mv_fb = lex_fb.scan_stream_bounds(length_hint=999)
    assert isinstance(mv_fb, memoryview) and mv_fb.readonly is True
    assert mv_fb.tobytes() == b"HELLO STREAM"

    # Missing endstream raises PDFSyntaxError
    lex_bad = PDFLexer(b"stream\nNO_TERMINATOR")
    assert lex_bad.next_token().value == "stream"
    with pytest.raises(PDFSyntaxError, match="endstream"):
        lex_bad.scan_stream_bounds(length_hint=None)


# ==============================================================================
# 3. Large Payload Allocation Overhead Verification & E2E Regression
# ==============================================================================


def test_lexer_and_parser_peak_allocation_stays_low() -> None:
    # Build ~512 KiB PDF containing large unescaped strings and a large binary stream
    big_string = b"S" * 160000
    big_stream = b"Z" * 320000
    payload = (
        b"1 0 obj << /Type /Page /Note ("
        + big_string
        + b") >> endobj\n"
        + f"2 0 obj << /Length {len(big_stream)} >>\nstream\n".encode("ascii")
        + big_stream
        + b"\nendstream\nendobj\n"
    )
    reader = ByteReader(payload)

    tracemalloc.start()
    try:
        parser = PDFParser(reader)
        obj1 = parser.parse_object()
        obj2 = parser.parse_object()
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert isinstance(obj1, PDFIndirectObject)
    note = obj1.value["Note"]
    assert isinstance(note, PDFString)
    assert isinstance(note.value, memoryview)
    assert len(note.value) == len(big_string)

    assert isinstance(obj2, PDFIndirectObject)
    stm = obj2.value
    assert isinstance(stm, PDFStream)
    assert isinstance(stm.data, memoryview)
    assert len(stm.data) == len(big_stream)

    # Zero-copy parsing must not duplicate the 480 KiB payload in memory
    assert peak < 128 * 1024, f"Expected <128 KiB peak for 480 KiB zero-copy parse, got {peak} bytes"


def test_multipage_pdf_end_to_end_regression() -> None:
    pdf_bytes = build_synthetic_multipage_pdf()
    doc_ir = pdf_to_document_ir(pdf_bytes)
    assert len(doc_ir.pages) >= 1
    all_text = "\n".join(
        blk.text for pg in doc_ir.pages for blk in pg.blocks if hasattr(blk, "text")
    )
    assert "Annual Corporate Report 2026" in all_text
