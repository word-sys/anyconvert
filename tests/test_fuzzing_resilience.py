"""Step 80: Fuzzing & Torture Test Suite for PDF parser and filter resilience."""

from __future__ import annotations

import random
import zlib

import pytest

from anyconvert import convert, pdf_to_document_ir
from anyconvert.exceptions import AnyConvertError, PDFObjectError, PDFSyntaxError
from anyconvert.pdf.content.interpreter import ContentInterpreter
from anyconvert.pdf.document import PDFDocument
from anyconvert.pdf.filters import (
    ascii_85_decode,
    ascii_hex_decode,
    flate_decode,
    lzw_decode,
    run_length_decode,
)
from anyconvert.pdf.graphics.state import MAX_GRAPHICS_STATE_DEPTH
from anyconvert.pdf.lexer import PDFLexer, TokenType
from anyconvert.pdf.parser import PDFIndirectRef, PDFParser
from anyconvert.pdf.xref import XRefResolver
from tests.test_api_cli_e2e import build_synthetic_multipage_pdf


def _wrap_pdf(objs: list[bytes]) -> bytes:
    """Wrap indirect object definitions into a classic-xref PDF byte buffer."""
    body = bytearray(b"%PDF-1.4\n")
    offs: list[int] = []
    for obj in objs:
        offs.append(len(body))
        body.extend(obj)
    xref_pos = len(body)
    body.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f\r\n".encode("ascii"))
    for off in offs:
        body.extend(f"{off:010d} 00000 n\r\n".encode("ascii"))
    body.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(body)


def test_cyclic_indirect_references_raise_pdf_object_error() -> None:
    """Self-referential and mutually cyclic indirect references never recurse forever."""
    self_ref_pdf = _wrap_pdf([b"1 0 obj\n1 0 R\nendobj\n"])
    resolver_self = XRefResolver(self_ref_pdf)
    with pytest.raises(PDFObjectError):
        resolver_self.dereference(PDFIndirectRef(1, 0))

    mutual_pdf = _wrap_pdf(
        [
            b"1 0 obj\n2 0 R\nendobj\n",
            b"2 0 obj\n1 0 R\nendobj\n",
        ]
    )
    resolver_mutual = XRefResolver(mutual_pdf)
    with pytest.raises(PDFObjectError):
        resolver_mutual.dereference(PDFIndirectRef(1, 0))


def test_cyclic_obj_stm_raises_pdf_object_error() -> None:
    """Self-referential Type 2 /ObjStm entry raises PDFObjectError instead of recursing."""
    header = b"%PDF-1.5\n"
    # /Type /XRef stream declaring object 1 as compressed inside object 1 itself
    raw_xref = bytes([2, 0, 1, 0])
    comp_xref = zlib.compress(raw_xref)
    xref_pos = len(header)
    pdf = (
        header
        + f"2 0 obj\n<< /Type /XRef /Size 3 /W [1 2 1] /Index [1 1] /Filter /FlateDecode /Length {len(comp_xref)} >>\nstream\n".encode(
            "ascii"
        )
        + comp_xref
        + f"\nendstream\nendobj\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    resolver = XRefResolver(pdf)
    with pytest.raises(PDFObjectError):
        resolver.resolve_object(1)


def test_cyclic_page_tree_terminates_cleanly() -> None:
    """Cyclic /Pages -> /Kids pointing back to ancestor terminates cleanly."""
    pdf = _wrap_pdf(
        [
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
            b"2 0 obj\n<< /Type /Pages /Kids [3 0 R 2 0 R] >>\nendobj\n",
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n",
        ]
    )
    with PDFDocument(pdf) as doc:
        assert doc.page_count == 1


def test_self_referential_form_xobject_terminates_cleanly() -> None:
    """A Form XObject invoking itself via /Fm1 Do terminates without RecursionError."""
    form_stream = b"/Fm1 Do"
    page_stream = b"BT /F1 12 Tf 72 720 Td (Safe Page Text) Tj ET\n/Fm1 Do"
    pdf = _wrap_pdf(
        [
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
            b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
            (
                b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                b"/Resources << /Font << /F1 4 0 R >> /XObject << /Fm1 6 0 R >> >> "
                b"/Contents 5 0 R >>\nendobj\n"
            ),
            b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
            (
                f"5 0 obj\n<< /Length {len(page_stream)} >>\nstream\n".encode("ascii")
                + page_stream
                + b"\nendstream\nendobj\n"
            ),
            (
                f"6 0 obj\n<< /Type /XObject /Subtype /Form /BBox [0 0 100 100] "
                f"/Resources << /XObject << /Fm1 6 0 R >> >> /Length {len(form_stream)} >>\nstream\n".encode(
                    "ascii"
                )
                + form_stream
                + b"\nendstream\nendobj\n"
            ),
        ]
    )
    txt = convert(pdf, output_format="txt")
    assert b"Safe Page Text" in txt


def test_deep_nesting_and_stray_delimiters_do_not_overflow_stack() -> None:
    """Deeply nested arrays/dicts and thousands of stray '>>' never raise RecursionError."""
    deep_arr = b"[" * 500 + b"]" * 500
    with pytest.raises(PDFSyntaxError, match="nesting depth"):
        PDFParser(deep_arr, lenient=True).parse_object()

    deep_dict = b"<< /A " * 500 + b"1" + b" >>" * 500
    with pytest.raises(PDFSyntaxError, match="nesting depth"):
        PDFParser(deep_dict, lenient=True).parse_object()

    stray = b">>" * 2500
    assert PDFParser(stray, lenient=True).parse_object() is None

    # Deeply nested content-stream arrays and 5000 q pushes
    interp = ContentInterpreter()
    interp.interpret(b"[" * 500 + b"]" * 500 + b" TJ\n" + b"q " * 5000)
    assert len(interp._state_stack._stack) <= MAX_GRAPHICS_STATE_DEPTH


def test_resource_and_header_abuse_torture() -> None:
    """Forged /Count, /Index, /W, and /ObjStm /N values terminate quickly and safely."""
    forged_count_pdf = _wrap_pdf(
        [
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
            b"2 0 obj\n<< /Type /Pages /Count 999999999 /Kids [3 0 R] >>\nendobj\n",
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n",
        ]
    )
    with PDFDocument(forged_count_pdf) as doc:
        assert doc.page_count == 1
    assert isinstance(convert(forged_count_pdf, output_format="txt"), bytes)

    # Forged /Type /XRef with huge /Index count and tiny payload
    tiny_xref_payload = bytes([1, 0, 9, 0])
    header = b"%PDF-1.5\n"
    xref_off = len(header)
    forged_index_pdf = (
        header
        + f"1 0 obj\n<< /Type /XRef /Size 2 /W [1 2 1] /Index [0 999999999] /Length {len(tiny_xref_payload)} >>\nstream\n".encode(
            "ascii"
        )
        + tiny_xref_payload
        + f"\nendstream\nendobj\nstartxref\n{xref_off}\n%%EOF\n".encode("ascii")
    )
    try:
        PDFDocument(forged_index_pdf).catalog
    except AnyConvertError:
        pass

    # Forged /Type /XRef with non-integer /W array
    forged_w_pdf = (
        header
        + b"1 0 obj\n<< /Type /XRef /Size 2 /W [/Bad /Type /Arr] /Length 4 >>\nstream\nabcd\nendstream\nendobj\n"
        + f"startxref\n{xref_off}\n%%EOF\n".encode("ascii")
    )
    try:
        PDFDocument(forged_w_pdf).catalog
    except AnyConvertError:
        pass

    # Forged /ObjStm with absurd /N value
    obj_stm_body = b"10 0 12345"
    comp_stm = zlib.compress(obj_stm_body)
    forged_objstm_pdf = _wrap_pdf(
        [
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
            b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n",
            (
                f"4 0 obj\n<< /Type /ObjStm /N 999999999 /First 5 /Filter /FlateDecode /Length {len(comp_stm)} >>\nstream\n".encode(
                    "ascii"
                )
                + comp_stm
                + b"\nendstream\nendobj\n"
            ),
        ]
    )
    with PDFDocument(forged_objstm_pdf) as doc:
        assert doc.page_count == 1


def test_deterministic_mutation_fuzzing() -> None:
    """60 seeded mutations of a valid multi-page PDF never crash with unhandled exceptions."""
    rng = random.Random(20261227)
    base_pdf = build_synthetic_multipage_pdf()
    base_len = len(base_pdf)

    for _ in range(60):
        buf = bytearray(base_pdf)
        op = rng.choice(("flip", "burst", "delete", "insert", "splice_trailer"))
        if op == "flip":
            for _ in range(rng.randint(1, 12)):
                idx = rng.randrange(len(buf))
                buf[idx] = rng.randrange(256)
        elif op == "burst":
            start = rng.randrange(max(1, len(buf) - 64))
            width = rng.randint(4, min(48, len(buf) - start))
            buf[start : start + width] = bytes(rng.randrange(256) for _ in range(width))
        elif op == "delete":
            start = rng.randrange(max(1, len(buf) - 16))
            width = rng.randint(1, min(128, len(buf) - start))
            del buf[start : start + width]
        elif op == "insert":
            pos = rng.randrange(len(buf))
            junk = bytes(rng.randrange(256) for _ in range(rng.randint(1, 40)))
            buf[pos:pos] = junk
        else:
            trailer_idx = buf.rfind(b"trailer")
            if trailer_idx != -1:
                buf[trailer_idx:] = b"trailer\n<< /Root 999 0 R /Prev -1 >>\nstartxref\nXYZ\n%%EOF\n"

        mutant = bytes(buf)
        try:
            with PDFDocument(mutant) as doc:
                _ = doc.page_count
        except AnyConvertError:
            pass
        try:
            _ = pdf_to_document_ir(mutant)
        except AnyConvertError:
            pass
        try:
            _ = convert(mutant, output_format="txt")
        except AnyConvertError:
            pass

    assert len(base_pdf) == base_len


def test_prefix_truncation_sweep() -> None:
    """Truncating a valid multi-page PDF at 40 evenly spaced offsets never crashes unhandled."""
    base_pdf = build_synthetic_multipage_pdf()
    total = len(base_pdf)
    step = max(1, total // 40)
    offsets = list(range(0, total, step))[:40]
    for off in offsets:
        truncated = base_pdf[:off]
        try:
            _ = convert(truncated, output_format="txt")
        except AnyConvertError:
            pass


def test_hostile_content_stream_fuzzing() -> None:
    """40 adversarial and random binary content streams never crash ContentInterpreter."""
    rng = random.Random(20261227 + 1)
    adversarial: list[bytes] = [
        b"",
        b"BT ET",
        b"Tj TJ ' \" cm Tm Td TD Tf Tc Tw Tz TL Tr Ts",
        b"0 0 0 0 0 0 cm q q q Q Q Q Q Q",
        b"1e999 -1e999 NaN Inf rg RG k K g G",
        b"((((( unclosed string",
        b"))))) extra closes",
        b"<GGGG invalid hex",
        b"[[[[[[[ unclosed arrays",
        b"/F99 0 Tf (Zero Font Size) Tj",
        b"/MissingXObj Do",
        b"1 2 3 d 999999 w",
        b"BI /W 1 /H 1 ID \x00\xff EI",
        b"BDC BMC EMC MP DP",
        b"m l c v y re h S s f F f* B B* b b* n W W*",
    ]
    for _ in range(25):
        length = rng.randint(1, 256)
        adversarial.append(bytes(rng.randrange(256) for _ in range(length)))

    for payload in adversarial:
        interp = ContentInterpreter()
        try:
            _ = interp.interpret(payload)
        except AnyConvertError:
            pass


def test_random_noise_and_filter_fuzzing() -> None:
    """25 random noise payloads across lexer, parser, converter, and all stream filters."""
    rng = random.Random(20261227 + 2)
    payloads: list[bytes] = []
    for i in range(25):
        raw = bytes(rng.randrange(256) for _ in range(rng.randint(0, 512)))
        payloads.append(b"%PDF-1.4\n" + raw if i % 2 == 0 else raw)

    for data in payloads:
        lex = PDFLexer(data, lenient=True)
        for _ in range(500):
            tok = lex.next_token()
            if tok.type == TokenType.EOF:
                break

        parser = PDFParser(data, lenient=True)
        for _ in range(200):
            try:
                obj = parser.parse_object()
            except AnyConvertError:
                break
            if obj is None:
                break

        try:
            _ = convert(data, output_format="txt")
        except AnyConvertError:
            pass

        for fn in (
            flate_decode,
            lzw_decode,
            ascii_85_decode,
            ascii_hex_decode,
            run_length_decode,
        ):
            try:
                _ = fn(data)
            except AnyConvertError:
                pass
