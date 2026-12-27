"""Tests for Step 79: Fault-Tolerant Lexing for Malformed Tokens & Delimiters."""

from __future__ import annotations

import zlib

import pytest

from anyconvert import convert, pdf_to_document_ir
from anyconvert.exceptions import PDFSyntaxError
from anyconvert.pdf.document import PDFDocument
from anyconvert.pdf.lexer import PDFLexer, TokenType
from anyconvert.pdf.parser import PDFArray, PDFDict, PDFIndirectObject, PDFName, PDFNull, PDFParser, PDFString


def test_unescaped_open_paren_in_dict_metadata() -> None:
    """Unescaped extra '(' inside dictionary metadata string recovers both keys."""
    raw = b"<< /Title (Report (Draft) /Author (Alice) >>"
    parser = PDFParser(raw, lenient=True)
    obj = parser.parse_object()
    assert isinstance(obj, PDFDict)
    assert isinstance(obj["Title"], PDFString)
    assert obj["Title"].as_bytes() == b"Report (Draft"
    assert isinstance(obj["Author"], PDFString)
    assert obj["Author"].as_bytes() == b"Alice"


def test_unescaped_open_paren_in_content_stream() -> None:
    """Unescaped extra '(' in content stream literal string still yields Tj operator."""
    stream = b"BT /F1 12 Tf 72 720 Td (Hello (World) Tj ET"
    lex = PDFLexer(stream, lenient=True)
    tokens = []
    while True:
        tok = lex.next_token()
        if tok.type == TokenType.EOF:
            break
        tokens.append(tok)

    str_tok = next(t for t in tokens if t.type == TokenType.STRING)
    assert bytes(str_tok.value) == b"Hello (World"
    assert any(t.type == TokenType.KEYWORD and t.value == "Tj" for t in tokens)
    assert any(t.type == TokenType.KEYWORD and t.value == "ET" for t in tokens)


def test_unescaped_close_paren_in_literal_string() -> None:
    """Unescaped ')' followed by prose text before final ') Tj' stays inside string."""
    lex = PDFLexer(b"(Price: 5) dollars) Tj", lenient=True)
    tok_str = lex.next_token()
    tok_op = lex.next_token()
    assert tok_str.type == TokenType.STRING
    assert bytes(tok_str.value) == b"Price: 5) dollars"
    assert tok_op.type == TokenType.KEYWORD
    assert tok_op.value == "Tj"

    # Balanced adjacent strings in TJ array remain unaffected
    lex_tj = PDFLexer(b"[(A) -20 (B)] TJ", lenient=True)
    vals = []
    while True:
        t = lex_tj.next_token()
        if t.type == TokenType.EOF:
            break
        vals.append((t.type, bytes(t.value) if t.type == TokenType.STRING else t.value))
    assert vals == [
        (TokenType.DELIMITER, "["),
        (TokenType.STRING, b"A"),
        (TokenType.NUMBER, -20),
        (TokenType.STRING, b"B"),
        (TokenType.DELIMITER, "]"),
        (TokenType.KEYWORD, "TJ"),
    ]


def test_lenient_vs_strict_lexer_modes() -> None:
    """Lenient mode recovers malformed tokens while strict mode raises PDFSyntaxError."""
    # Unterminated literal string
    with pytest.raises(PDFSyntaxError):
        PDFLexer(b"(unterminated", lenient=False).next_token()
    tok_s = PDFLexer(b"(unterminated", lenient=True).next_token()
    assert tok_s.type == TokenType.STRING
    assert bytes(tok_s.value) == b"unterminated"

    # Unterminated hex string and dirty hex string
    with pytest.raises(PDFSyntaxError):
        PDFLexer(b"<4865", lenient=False).next_token()
    assert PDFLexer(b"<4865", lenient=True).next_token().value == b"He"

    with pytest.raises(PDFSyntaxError):
        PDFLexer(b"<48ZZ65>", lenient=False).next_token()
    assert PDFLexer(b"<48ZZ65>", lenient=True).next_token().value == b"He"

    # Stray '>'
    with pytest.raises(PDFSyntaxError):
        PDFLexer(b">", lenient=False).next_token()
    gt_tok = PDFLexer(b">", lenient=True).next_token()
    assert gt_tok.type == TokenType.DELIMITER and gt_tok.value == ">"

    # Missing endstream
    strict_stm = PDFLexer(b"stream\nHELLO", lenient=False)
    strict_stm.next_token()
    with pytest.raises(PDFSyntaxError, match="endstream"):
        strict_stm.scan_stream_bounds(length_hint=None)

    lenient_stm = PDFLexer(b"stream\nHELLO\nendobj", lenient=True)
    lenient_stm.next_token()
    assert lenient_stm.scan_stream_bounds(length_hint=None).tobytes() == b"HELLO"


def test_no_infinite_loop_on_stray_delimiters() -> None:
    """Stray '{', '}', ')', and '>' tokens always advance the lexer cursor."""
    lex = PDFLexer(b"{ } ) > << >> [ ]", lenient=True)
    collected = []
    for _ in range(20):
        tok = lex.next_token()
        if tok.type == TokenType.EOF:
            break
        collected.append((tok.type, tok.value))
    assert collected == [
        (TokenType.DELIMITER, "{"),
        (TokenType.DELIMITER, "}"),
        (TokenType.DELIMITER, ")"),
        (TokenType.DELIMITER, ">"),
        (TokenType.DELIMITER, "<<"),
        (TokenType.DELIMITER, ">>"),
        (TokenType.DELIMITER, "["),
        (TokenType.DELIMITER, "]"),
    ]


def test_missing_whitespace_around_delimiters() -> None:
    """Compact tokens lacking whitespace between delimiters parse cleanly."""
    obj = PDFParser(b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj", lenient=True).parse_object()
    assert isinstance(obj, PDFIndirectObject)
    assert isinstance(obj.value, PDFDict)
    assert obj.value["Type"] == PDFName("Catalog")

    lex = PDFLexer(b"BT/F1 12 Tf(Compact)Tj[1 2]TJ ET", lenient=True)
    toks = []
    while True:
        t = lex.next_token()
        if t.type == TokenType.EOF:
            break
        toks.append((t.type, bytes(t.value) if t.type == TokenType.STRING else t.value))
    assert (TokenType.KEYWORD, "BT") in toks
    assert (TokenType.NAME, "F1") in toks
    assert (TokenType.STRING, b"Compact") in toks
    assert (TokenType.KEYWORD, "Tj") in toks
    assert (TokenType.KEYWORD, "TJ") in toks

    # Trailing horizontal whitespace after 'stream' keyword
    stm_lex = PDFLexer(b"stream   \r\nABC\r\nendstream", lenient=True)
    stm_lex.next_token()
    assert stm_lex.scan_stream_bounds(length_hint=3).tobytes() == b"ABC"


def test_mismatched_brackets_and_malformed_dicts_and_arrays() -> None:
    """Mismatched '>', extra '>>', missing ']', dangling keys, and non-Name keys recover."""
    # Single '>' closing dict
    d1 = PDFParser(b"<< /Type /Page >", lenient=True).parse_object()
    assert isinstance(d1, PDFDict) and d1["Type"] == PDFName("Page")

    # Extra trailing '>>' after dict inside indirect object
    o2 = PDFParser(b"1 0 obj << /Type /Catalog >> >> endobj", lenient=True).parse_object()
    assert isinstance(o2, PDFIndirectObject) and isinstance(o2.value, PDFDict)
    assert o2.value["Type"] == PDFName("Catalog")

    # Missing ']' inside array before '>>'
    d3 = PDFParser(b"<< /MediaBox [0 0 612 792 >>", lenient=True).parse_object()
    assert isinstance(d3, PDFDict)
    assert isinstance(d3["MediaBox"], PDFArray)
    assert list(d3["MediaBox"]) == [0, 0, 612, 792]

    # Extra ']' inside dict closes dict gracefully
    d4 = PDFParser(b"<< /Type /Page ] /Rotate 90 >>", lenient=True).parse_object()
    assert isinstance(d4, PDFDict) and d4["Type"] == PDFName("Page")

    # Missing '>>' before 'endobj'
    o5 = PDFParser(b"3 0 obj << /Type /Page /Rotate 180 endobj", lenient=True).parse_object()
    assert isinstance(o5, PDFIndirectObject) and isinstance(o5.value, PDFDict)
    assert o5.value["Rotate"] == 180

    # Dangling key without value
    d6 = PDFParser(b"<< /Type /Page /Empty >>", lenient=True).parse_object()
    assert isinstance(d6, PDFDict) and isinstance(d6["Empty"], PDFNull)

    # Stray non-Name token where key is expected
    d7 = PDFParser(b"<< 123 /Type /Page >>", lenient=True).parse_object()
    assert isinstance(d7, PDFDict) and d7["Type"] == PDFName("Page")


def test_scientific_notation_numbers() -> None:
    """Scientific notation floats are parsed as TokenType.NUMBER."""
    lex = PDFLexer(b"1e-5 -2.5E+3 1e3 1e99999", lenient=True)
    t1, t2, t3, t4 = lex.next_token(), lex.next_token(), lex.next_token(), lex.next_token()
    assert t1.type == TokenType.NUMBER and t1.value == pytest.approx(1e-5)
    assert t2.type == TokenType.NUMBER and t2.value == pytest.approx(-2500.0)
    assert t3.type == TokenType.NUMBER and t3.value == pytest.approx(1000.0)
    # Non-finite overflow stays a KEYWORD rather than crashing or emitting inf
    assert t4.type == TokenType.KEYWORD


def test_end_to_end_broken_non_compliant_pdf() -> None:
    """Non-compliant PDF combining malformed tokens and delimiters converts cleanly."""
    content = b"BT/F1 12 Tf 7.2e1 7.2e2 Td(Fault Tolerant (Demo)Tj ET"
    comp = zlib.compress(content)

    # Combines: missing whitespace around delimiters, unescaped paren in /Title,
    # single '>' closing dict, missing '>>' before endobj, extra '>>', and
    # scientific notation coordinates inside content stream.
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>>>endobj\n"
        b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>\nendobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R"
        b"/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R/MediaBox[0 0 612 792>>endobj\n"
        b"4 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica endobj\n"
        + f"5 0 obj<</Length {len(comp)}/Filter/FlateDecode>>stream\n".encode("ascii")
        + comp
        + b"\nendstream\nendobj\n"
        b"6 0 obj<</Title(Broken (Generator)/Author(Tester)>>endobj\n"
        b"%%EOF\n"
    )

    with PDFDocument(pdf) as doc:
        assert doc.page_count == 1
        meta = doc.get_metadata()
        assert meta.get("Title") == "Broken (Generator"
        assert meta.get("Author") == "Tester"

    ir = pdf_to_document_ir(pdf)
    assert len(ir.pages) == 1

    txt = convert(pdf, output_format="txt")
    assert b"Fault Tolerant (Demo" in txt

    docx = convert(pdf, output_format="docx")
    assert docx[:2] == b"PK"
    assert len(docx) > 500
