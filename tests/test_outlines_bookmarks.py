"""Tests for Step 81: PDF Outlines & Bookmarks Tree Extraction."""

from __future__ import annotations

import io
import zipfile
import zlib

import pytest

from anyconvert import convert, pdf_to_document_ir
from anyconvert.common.color import Color
from anyconvert.exceptions import IRValidationError, SerializationError
from anyconvert.ir import (
    DocumentIR,
    DocumentPage,
    OutlineItem,
    Paragraph,
    TextRun,
    validate_document_ir,
)
from anyconvert.pdf.document import PDFDocument
from tests.test_api_cli_e2e import build_encrypted_pdf


def _build_pdf(
    objects: dict[int, bytes],
    *,
    root_id: int = 1,
    info_id: int | None = None,
) -> bytes:
    """Assemble a classic-xref PDF 1.4 byte buffer from an {obj_id: body_bytes} map."""
    max_id = max(objects)
    buf = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for oid in range(1, max_id + 1):
        if oid in objects:
            offsets[oid] = len(buf)
            buf.extend(f"{oid} 0 obj\n".encode("ascii"))
            buf.extend(objects[oid])
            buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {max_id + 1}\n0000000000 65535 f\r\n".encode("ascii"))
    for oid in range(1, max_id + 1):
        if oid in offsets:
            buf.extend(f"{offsets[oid]:010d} 00000 n\r\n".encode("ascii"))
        else:
            buf.extend(b"0000000000 65535 f\r\n")
    info_part = f" /Info {info_id} 0 R" if info_id is not None else ""
    buf.extend(
        f"trailer\n<< /Size {max_id + 1} /Root {root_id} 0 R{info_part} >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)


def _content_stream_obj(text: str) -> bytes:
    payload = f"BT /F1 14 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    comp = zlib.compress(payload)
    return (
        f"<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
        + comp
        + b"\nendstream"
    )


def _build_bookmarked_3page_pdf() -> bytes:
    """Build a 3-page PDF with 3-level nested outlines, /Dest, /GoTo, /URI, and UTF-16BE title."""
    utf16_title = (b"\xfe\xff" + "Café Guide".encode("utf-16-be")).hex().upper().encode("ascii")
    objs: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R /Outlines 10 0 R >>",
        2: b"<< /Type /Pages /Count 3 /Kids [3 0 R 4 0 R 5 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 6 0 R >> >> /Contents 7 0 R >>",
        4: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 6 0 R >> >> /Contents 8 0 R >>",
        5: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 6 0 R >> >> /Contents 9 0 R >>",
        6: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        7: _content_stream_obj("Chapter One Introduction"),
        8: _content_stream_obj("Chapter Two Architecture"),
        9: _content_stream_obj("Chapter Three Appendix"),
        # Outlines root
        10: b"<< /Type /Outlines /First 11 0 R /Last 15 0 R /Count 5 >>",
        # Chapter 1 (page 1 via /XYZ, collapsed Count -1)
        11: b"<< /Title (Chapter One Introduction) /Parent 10 0 R /First 12 0 R /Last 12 0 R /Next 14 0 R /Count -1 /Dest [3 0 R /XYZ 0 720 null] >>",
        # Section 1.1 (level 2, UTF-16BE title, /FitH top=500)
        12: b"<< /Title <" + utf16_title + b"> /Parent 11 0 R /First 13 0 R /Last 13 0 R /Dest [3 0 R /FitH 500] >>",
        # Subsection 1.1.1 (level 3, /GoTo action to page 2 via integer index 1)
        13: b"<< /Title (Deep Detail) /Parent 12 0 R /A << /S /GoTo /D [1 /Fit] >> >>",
        # Chapter 2 (level 1, page 2 via /GoTo action)
        14: b"<< /Title (Chapter Two Architecture) /Parent 10 0 R /Prev 11 0 R /Next 15 0 R /A << /S /GoTo /D [4 0 R /XYZ 72 680 0] >> >>",
        # External link bookmark (level 1, /URI action)
        15: b"<< /Title (Reference Docs) /Parent 10 0 R /Prev 14 0 R /Next 16 0 R /A << /S /URI /URI (https://example.org/docs) >> >>",
        # Chapter 3 (level 1, unmatched title anchor test)
        16: b"<< /Title (Standalone Bookmark) /Parent 10 0 R /Prev 15 0 R /Dest [5 0 R /Fit] >>",
    }
    return _build_pdf(objs)


def test_hierarchical_outlines_extraction() -> None:
    """Extract 3-level nested outlines with /Dest, /GoTo, /URI, /Count, and UTF-16BE titles."""
    pdf = _build_bookmarked_3page_pdf()
    with PDFDocument(pdf) as doc:
        outlines = doc.get_outlines()

    assert len(outlines) == 4

    ch1 = outlines[0]
    assert ch1.title == "Chapter One Introduction"
    assert ch1.level == 1
    assert ch1.page_number == 1
    assert ch1.top == 720.0
    assert ch1.is_open is False
    assert len(ch1.children) == 1

    sec = ch1.children[0]
    assert sec.title == "Café Guide"
    assert sec.level == 2
    assert sec.page_number == 1
    assert sec.top == 500.0
    assert sec.is_open is True
    assert len(sec.children) == 1

    sub = sec.children[0]
    assert sub.title == "Deep Detail"
    assert sub.level == 3
    assert sub.page_number == 2
    assert sub.top is None

    ch2 = outlines[1]
    assert ch2.title == "Chapter Two Architecture"
    assert ch2.page_number == 2
    assert ch2.top == 680.0

    ext = outlines[2]
    assert ext.title == "Reference Docs"
    assert ext.page_number is None
    assert ext.uri == "https://example.org/docs"

    ch3 = outlines[3]
    assert ch3.title == "Standalone Bookmark"
    assert ch3.page_number == 3


def test_named_destinations_v11_and_v12_name_tree() -> None:
    """Resolve named destinations from both PDF 1.1 /Dests dict and PDF 1.2+ /Names/Dests tree."""
    # PDF 1.1 /Dests dictionary
    pdf_v11 = _build_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R /Dests 6 0 R /Outlines 7 0 R >>",
            2: b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
            3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
            4: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
            6: b"<< /Intro [3 0 R /Fit] /SecTwo << /D [4 0 R /FitH 400] >> >>",
            7: b"<< /Type /Outlines /First 8 0 R /Last 9 0 R >>",
            8: b"<< /Title (Intro) /Parent 7 0 R /Next 9 0 R /Dest /Intro >>",
            9: b"<< /Title (Section Two) /Parent 7 0 R /Prev 8 0 R /Dest (SecTwo) >>",
        }
    )
    with PDFDocument(pdf_v11) as doc:
        out = doc.get_outlines()
    assert [(o.title, o.page_number, o.top) for o in out] == [
        ("Intro", 1, None),
        ("Section Two", 2, 400.0),
    ]

    # PDF 1.2+ /Names -> /Dests name tree with /Kids and /Limits
    pdf_v12 = _build_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R /Names << /Dests 6 0 R >> /Outlines 9 0 R >>",
            2: b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
            3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
            4: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
            6: b"<< /Kids [7 0 R 8 0 R] >>",
            7: b"<< /Limits [(alpha) (alpha)] /Names [(alpha) [3 0 R /XYZ 0 600 null]] >>",
            8: b"<< /Limits [(omega) (omega)] /Names [(omega) << /D [4 0 R /FitBH 350] >>] >>",
            9: b"<< /Type /Outlines /First 10 0 R /Last 11 0 R >>",
            10: b"<< /Title (Alpha) /Parent 9 0 R /Next 11 0 R /Dest (alpha) >>",
            11: b"<< /Title (Omega) /Parent 9 0 R /Prev 10 0 R /A << /S /GoTo /D (omega) >> >>",
        }
    )
    with PDFDocument(pdf_v12) as doc:
        out12 = doc.get_outlines()
    assert [(o.title, o.page_number, o.top) for o in out12] == [
        ("Alpha", 1, 600.0),
        ("Omega", 2, 350.0),
    ]


def test_outline_cycle_and_missing_outlines() -> None:
    """Circular /Next and /First links terminate cleanly; absent /Outlines returns []."""
    cyclic = _build_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R /Outlines 4 0 R >>",
            2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
            4: b"<< /Type /Outlines /First 5 0 R >>",
            5: b"<< /Title (Loop A) /Parent 4 0 R /First 6 0 R /Next 6 0 R /Dest [3 0 R /Fit] >>",
            6: b"<< /Title (Loop B) /Parent 5 0 R /First 5 0 R /Next 5 0 R /Dest [3 0 R /Fit] >>",
        }
    )
    with PDFDocument(cyclic) as doc:
        items = doc.get_outlines()
    assert len(items) == 1
    assert items[0].title == "Loop A"

    no_outlines = _build_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
        }
    )
    with PDFDocument(no_outlines) as doc:
        assert doc.get_outlines() == []
    assert pdf_to_document_ir(no_outlines).outlines == []


def test_encrypted_pdf_outline_title_decryption() -> None:
    """Outline /Title strings are decrypted properly when a PDF is encrypted."""
    base_enc = build_encrypted_pdf(input_code=b"secretpw")
    with PDFDocument(base_enc, password="secretpw") as doc:
        assert doc.get_outlines() == []
        handler = doc.security_handler
        assert handler is not None
        # RC4 (V=1/R=2) is symmetric so decrypt_data produces valid ciphertext
        enc_title = handler.decrypt_data(
            b"Encrypted Chapter", obj_id=99, gen=0, is_stream=False
        )
        from anyconvert.pdf.parser import PDFString

        decoded = doc._decode_pdf_text(PDFString(enc_title), enclosing_ref=(99, 0))
        assert decoded == "Encrypted Chapter"


def test_outline_validation_and_json_ast_roundtrip() -> None:
    """DocumentIR outlines validate strictly and round-trip through JSON AST."""
    doc_ir = DocumentIR(
        pages=[
            DocumentPage(
                page_number=1,
                width=612.0,
                height=792.0,
                blocks=[Paragraph(runs=[TextRun("Intro", "Helvetica", 12.0, Color.black())])],
            )
        ],
        metadata={"Title": "Outline Test"},
        outlines=[
            OutlineItem(
                title="Part 1",
                level=1,
                page_number=1,
                top=720.0,
                is_open=False,
                children=[
                    OutlineItem(title="External", level=2, uri="https://example.com"),
                ],
            )
        ],
    )
    validate_document_ir(doc_ir)
    as_json = doc_ir.to_json()
    restored = DocumentIR.from_json(as_json)
    assert restored == doc_ir

    # Backwards compatibility: omitting "outlines" key defaults to []
    raw_dict = doc_ir.to_dict()
    del raw_dict["outlines"]
    compat = DocumentIR.from_dict(raw_dict)
    assert compat.outlines == []

    # Invalid outline rejected by validator and serializer
    bad_ir = DocumentIR(
        pages=doc_ir.pages,
        outlines=[OutlineItem(title="Bad", level=0)],
    )
    with pytest.raises(IRValidationError):
        validate_document_ir(bad_ir)

    bad_dict = doc_ir.to_dict()
    bad_dict["outlines"][0]["page_number"] = 0
    with pytest.raises(SerializationError):
        DocumentIR.from_dict(bad_dict)


def test_bookmarked_pdf_emits_docx_epub_and_html_navigation() -> None:
    """Bookmarked PDF emits Word Navigation Pane, EPUB nav/NCX, and HTML TOC."""
    pdf = _build_bookmarked_3page_pdf()
    ir = pdf_to_document_ir(pdf)
    assert len(ir.outlines) == 4

    # 1. DOCX navigation pane headings, outlineLvl, and bookmarks
    docx_bytes = convert(pdf, output_format="docx")
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        styles_xml = zf.read("word/styles.xml").decode("utf-8")
        doc_xml = zf.read("word/document.xml").decode("utf-8")
    assert '<w:outlineLvl w:val="0"/>' in styles_xml
    assert '<w:outlineLvl w:val="5"/>' in styles_xml
    assert "<w:bookmarkStart " in doc_xml
    assert "<w:bookmarkEnd " in doc_xml
    assert '<w:pStyle w:val="Heading1"/>' in doc_xml
    assert '<w:pStyle w:val="Heading2"/>' in doc_xml
    assert "Standalone Bookmark" in doc_xml

    # 2. EPUB nav.xhtml and toc.ncx match PDF bookmarks hierarchy
    epub_bytes = convert(pdf, output_format="epub")
    with zipfile.ZipFile(io.BytesIO(epub_bytes)) as zf:
        nav_xml = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        ncx_xml = zf.read("OEBPS/toc.ncx").decode("utf-8")
    assert "Chapter One Introduction" in nav_xml
    assert "Café Guide" in nav_xml
    assert "Deep Detail" in nav_xml
    assert "Chapter Two Architecture" in nav_xml
    assert "Standalone Bookmark" in nav_xml
    assert "Café Guide" in ncx_xml
    assert "Deep Detail" in ncx_xml

    # 3. HTML semantic <nav class="document-toc" role="doc-toc">
    html_str = convert(pdf, output_format="html").decode("utf-8")
    assert '<nav class="document-toc" role="doc-toc"' in html_str
    assert 'href="#page-1"' in html_str
    assert 'href="#page-2"' in html_str
    assert 'href="#page-3"' in html_str
    assert 'href="https://example.org/docs"' in html_str
    assert "Café Guide" in html_str
