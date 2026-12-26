"""Comprehensive tests for DOCX-to-DocumentIR parsing and universal DOCX conversions."""

from __future__ import annotations

import io
import pathlib
import zipfile

import pytest

from anyconvert.api import convert, convert_bytes, docx_to_document_ir, list_converters
from anyconvert.cli import main
from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.common.reader import ByteReader
from anyconvert.converters import reset_default_registry
from anyconvert.emitters.base import ConversionMode
from anyconvert.emitters.docx import DocxEmitter
from anyconvert.exceptions import PackagingError
from anyconvert.ir.model import (
    Alignment,
    BlockNode,
    DocumentIR,
    DocumentPage,
    HeadingLevel,
    ImageBlock,
    PageHeaderFooter,
    Paragraph,
    Table,
    TableCell,
    TableRow,
    TextRun,
)
from anyconvert.utils.png import encode_rgba_png


def _make_sample_png(width: int = 8, height: int = 6) -> bytes:
    rgba = bytes([30, 120, 210, 255]) * (width * height)
    return encode_rgba_png(width, height, rgba)


def _make_minimal_jpeg(width: int = 16, height: int = 12) -> bytes:
    # Minimal valid JPEG stream with SOI, SOF0 (width/height), EOI
    sof0_payload = bytes([8, (height >> 8) & 0xFF, height & 0xFF, (width >> 8) & 0xFF, width & 0xFF, 1, 1, 0x11, 0])
    sof0_len = len(sof0_payload) + 2
    return b"\xFF\xD8\xFF\xC0" + sof0_len.to_bytes(2, "big") + sof0_payload + b"\xFF\xD9"


def _build_custom_docx(
    document_xml: str,
    *,
    styles_xml: str | None = None,
    numbering_xml: str | None = None,
    core_xml: str | None = None,
    doc_rels_xml: str | None = None,
    extra_parts: dict[str, bytes] | None = None,
) -> bytes:
    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '  <Default Extension="xml" ContentType="application/xml"/>',
        '  <Default Extension="png" ContentType="image/png"/>',
        '  <Default Extension="jpeg" ContentType="image/jpeg"/>',
        '  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
    ]
    if styles_xml is not None:
        content_types.append(
            '  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        )
    if numbering_xml is not None:
        content_types.append(
            '  <Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
        )
    if core_xml is not None:
        content_types.append(
            '  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
        '  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>',
    ]
    if core_xml is not None:
        root_rels.append(
            '  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        )
    root_rels.append("</Relationships>")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "\n".join(content_types))
        zf.writestr("_rels/.rels", "\n".join(root_rels))
        zf.writestr("word/document.xml", document_xml)
        if styles_xml is not None:
            zf.writestr("word/styles.xml", styles_xml)
        if numbering_xml is not None:
            zf.writestr("word/numbering.xml", numbering_xml)
        if core_xml is not None:
            zf.writestr("docProps/core.xml", core_xml)
        if doc_rels_xml is not None:
            zf.writestr("word/_rels/document.xml.rels", doc_rels_xml)
        if extra_parts:
            for name, payload in extra_parts.items():
                zf.writestr(name, payload)
    return buf.getvalue()


def _build_rich_document_ir() -> DocumentIR:
    png_bytes = _make_sample_png(12, 8)
    jpeg_bytes = _make_minimal_jpeg(20, 14)

    page1_blocks: list[BlockNode] = [
        Paragraph(
            runs=[TextRun("Quarterly Strategy Report", "Calibri", 24.0, Color(16, 48, 96), is_bold=True)],
            heading_level=HeadingLevel.H1,
            space_after=8.0,
        ),
        Paragraph(
            runs=[TextRun("Executive Overview", "Calibri", 18.0, Color(32, 64, 128), is_bold=True)],
            heading_level=HeadingLevel.H2,
            space_after=4.0,
        ),
        Paragraph(
            runs=[TextRun("Subheading H3", "Calibri", 14.0, Color(0, 0, 0), is_bold=True)],
            heading_level=HeadingLevel.H3,
        ),
        Paragraph(
            runs=[TextRun("Subheading H4", "Calibri", 12.0, Color(0, 0, 0), is_bold=True)],
            heading_level=HeadingLevel.H4,
        ),
        Paragraph(
            runs=[TextRun("Subheading H5", "Calibri", 11.0, Color(0, 0, 0), is_bold=True)],
            heading_level=HeadingLevel.H5,
        ),
        Paragraph(
            runs=[TextRun("Subheading H6", "Calibri", 10.0, Color(0, 0, 0), is_bold=True)],
            heading_level=HeadingLevel.H6,
        ),
        Paragraph(
            runs=[
                TextRun("Plain ", "Arial", 11.0, Color(0, 0, 0)),
                TextRun("bold", "Arial", 11.0, Color(200, 0, 0), is_bold=True),
                TextRun(" ", "Arial", 11.0, Color(0, 0, 0)),
                TextRun("italic", "Arial", 11.0, Color(0, 128, 0), is_italic=True),
                TextRun(" ", "Arial", 11.0, Color(0, 0, 0)),
                TextRun("under", "Arial", 11.0, Color(0, 0, 200), is_underline=True),
                TextRun(" ", "Arial", 11.0, Color(0, 0, 0)),
                TextRun("strike", "Arial", 11.0, Color(80, 80, 80), is_strikethrough=True, tracking=1.5),
            ],
            alignment=Alignment.CENTER,
            space_before=4.0,
            space_after=6.0,
            indent_left=18.0,
            indent_right=12.0,
            indent_first_line=10.0,
        ),
        Paragraph(
            runs=[TextRun("Line one\nLine two", "Arial", 11.0, Color(0, 0, 0))],
            alignment=Alignment.JUSTIFIED,
        ),
        Paragraph(
            runs=[TextRun("First bullet", "Calibri", 11.0, Color(0, 0, 0))],
            list_marker="•",
            list_level=0,
        ),
        Paragraph(
            runs=[TextRun("Nested bullet", "Calibri", 11.0, Color(0, 0, 0))],
            list_marker="o",
            list_level=1,
        ),
        Paragraph(
            runs=[TextRun("Step alpha", "Calibri", 11.0, Color(0, 0, 0))],
            list_marker="1.",
            list_level=0,
        ),
        Paragraph(
            runs=[TextRun("Step beta", "Calibri", 11.0, Color(0, 0, 0))],
            list_marker="2.",
            list_level=0,
        ),
        Table(
            rows=[
                TableRow(
                    is_header=True,
                    height=24.0,
                    cells=[
                        TableCell(
                            content=[Paragraph(runs=[TextRun("Metric", "Calibri", 11.0, Color(0, 0, 0), is_bold=True)])],
                            col_span=2,
                            width=240.0,
                            background_color=Color(220, 230, 242),
                        ),
                    ],
                ),
                TableRow(
                    cells=[
                        TableCell(
                            content=[Paragraph(runs=[TextRun("Revenue", "Calibri", 11.0, Color(0, 0, 0))])],
                            width=120.0,
                        ),
                        TableCell(
                            content=[Paragraph(runs=[TextRun("$1.2M", "Calibri", 11.0, Color(0, 0, 0))])],
                            width=120.0,
                        ),
                    ],
                ),
            ],
            col_widths=[120.0, 120.0],
            alignment=Alignment.CENTER,
        ),
        ImageBlock(
            image_bytes=png_bytes,
            bbox=BoundingBox(72.0, 400.0, 192.0, 480.0),
            alt_text="Blue Banner",
            format="png",
            pixel_width=12,
            pixel_height=8,
        ),
        ImageBlock(
            image_bytes=jpeg_bytes,
            bbox=BoundingBox(72.0, 500.0, 172.0, 570.0),
            alt_text="JPEG Chart",
            format="jpeg",
            pixel_width=20,
            pixel_height=14,
        ),
    ]

    page2_blocks: list[BlockNode] = [
        Paragraph(
            runs=[TextRun("Second Page Appendix", "Calibri", 16.0, Color(0, 0, 0), is_bold=True)],
            heading_level=HeadingLevel.H2,
        ),
        Paragraph(
            runs=[TextRun("Additional notes after explicit page break.", "Calibri", 11.0, Color(0, 0, 0))],
            alignment=Alignment.RIGHT,
        ),
    ]

    header = PageHeaderFooter(
        content=[Paragraph(runs=[TextRun("Confidential Draft", "Calibri", 9.0, Color(100, 100, 100))])],
        is_footer=False,
    )
    footer = PageHeaderFooter(
        content=[Paragraph(runs=[TextRun("Page Footer Text", "Calibri", 9.0, Color(100, 100, 100))])],
        is_footer=True,
    )

    return DocumentIR(
        pages=[
            DocumentPage(
                page_number=1,
                width=612.0,
                height=792.0,
                blocks=page1_blocks,
                header=header,
                footer=footer,
            ),
            DocumentPage(
                page_number=2,
                width=612.0,
                height=792.0,
                blocks=page2_blocks,
                header=header,
                footer=footer,
            ),
        ],
        metadata={
            "Title": "Quarterly Strategy Report",
            "Author": "AnyConvert QA",
            "Subject": "DOCX Round-Trip",
        },
    )


# ==============================================================================
# 1. Rich Round-Trip Tests (DocumentIR -> DocxEmitter -> docx_to_document_ir)
# ==============================================================================


def test_docx_roundtrip_rich_document() -> None:
    source_ir = _build_rich_document_ir()
    docx_bytes = DocxEmitter().emit(source_ir, mode=ConversionMode.FLOW)
    parsed = docx_to_document_ir(docx_bytes)

    assert len(parsed.pages) == 2
    assert parsed.metadata["Title"] == "Quarterly Strategy Report"
    assert parsed.metadata["Author"] == "AnyConvert QA"
    assert parsed.metadata["Subject"] == "DOCX Round-Trip"

    p1 = parsed.pages[0]
    assert p1.header is not None and "Confidential Draft" in p1.header.content[0].text
    assert p1.footer is not None and "Page Footer Text" in p1.footer.content[0].text

    paras = [b for b in p1.blocks if isinstance(b, Paragraph)]
    tables = [b for b in p1.blocks if isinstance(b, Table)]
    images = [b for b in p1.blocks if isinstance(b, ImageBlock)]

    # Headings H1-H6
    headings = [p.heading_level for p in paras[:6]]
    assert headings == [
        HeadingLevel.H1,
        HeadingLevel.H2,
        HeadingLevel.H3,
        HeadingLevel.H4,
        HeadingLevel.H5,
        HeadingLevel.H6,
    ]
    assert paras[0].text == "Quarterly Strategy Report"

    # Inline styling & alignment/indents
    styled = paras[6]
    assert styled.alignment == Alignment.CENTER
    assert styled.indent_left == pytest.approx(18.0, abs=0.2)
    assert styled.indent_right == pytest.approx(12.0, abs=0.2)
    assert styled.indent_first_line == pytest.approx(10.0, abs=0.2)
    by_text = {r.text: r for r in styled.runs}
    assert by_text["bold"].is_bold is True and by_text["bold"].color == Color(200, 0, 0)
    assert by_text["italic"].is_italic is True and by_text["italic"].color == Color(0, 128, 0)
    assert by_text["under"].is_underline is True and by_text["under"].color == Color(0, 0, 200)
    assert by_text["strike"].is_strikethrough is True and by_text["strike"].tracking == pytest.approx(1.5, abs=0.2)

    # Embedded line break
    assert paras[7].alignment == Alignment.JUSTIFIED
    assert paras[7].text == "Line one\nLine two"

    # Bullet and numbered lists
    assert paras[8].list_marker == "•" and paras[8].list_level == 0
    assert paras[9].list_marker == "o" and paras[9].list_level == 1
    assert paras[10].list_marker == "1." and paras[10].list_level == 0
    assert paras[11].list_marker == "2." and paras[11].list_level == 0

    # Table structure
    assert len(tables) == 1
    tbl = tables[0]
    assert tbl.col_widths == [pytest.approx(120.0, abs=0.5), pytest.approx(120.0, abs=0.5)]
    assert len(tbl.rows) == 2
    assert tbl.rows[0].is_header is True
    assert tbl.rows[0].cells[0].col_span == 2
    assert tbl.rows[0].cells[0].background_color == Color(220, 230, 242)
    assert tbl.rows[1].cells[0].content[0].text == "Revenue"  # type: ignore[union-attr]
    assert tbl.rows[1].cells[1].content[0].text == "$1.2M"  # type: ignore[union-attr]

    # Embedded PNG and JPEG images
    assert len(images) == 2
    assert images[0].format == "png"
    assert images[0].alt_text == "Blue Banner"
    assert images[0].image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert images[0].bbox.width == pytest.approx(120.0, abs=1.0)
    assert images[0].bbox.height == pytest.approx(80.0, abs=1.0)
    assert images[1].format == "jpeg"
    assert images[1].alt_text == "JPEG Chart"
    assert images[1].image_bytes.startswith(b"\xFF\xD8\xFF")

    # Second page after explicit <w:br w:type="page"/>
    p2_paras = [b for b in parsed.pages[1].blocks if isinstance(b, Paragraph)]
    assert p2_paras[0].heading_level == HeadingLevel.H2
    assert p2_paras[0].text == "Second Page Appendix"
    assert p2_paras[1].alignment == Alignment.RIGHT


def test_docx_canvas_mode_preserves_explicit_coordinates() -> None:
    png_bytes = _make_sample_png(10, 10)
    src = DocumentIR(
        pages=[
            DocumentPage(
                page_number=1,
                width=612.0,
                height=792.0,
                blocks=[
                    Paragraph(
                        runs=[TextRun("Positioned Text", "Arial", 12.0, Color.black())],
                        bbox=BoundingBox(100.0, 150.0, 260.0, 170.0),
                    ),
                    ImageBlock(
                        image_bytes=png_bytes,
                        bbox=BoundingBox(300.0, 220.0, 380.0, 300.0),
                        alt_text="Anchored Icon",
                        format="png",
                    ),
                ],
            )
        ]
    )
    docx_bytes = DocxEmitter().emit(src, mode=ConversionMode.CANVAS)
    parsed = docx_to_document_ir(docx_bytes)
    assert len(parsed.pages) == 1
    p_blk = next(b for b in parsed.pages[0].blocks if isinstance(b, Paragraph))
    img_blk = next(b for b in parsed.pages[0].blocks if isinstance(b, ImageBlock))
    assert p_blk.bbox is not None
    assert p_blk.bbox.x0 == pytest.approx(100.0, abs=1.0)
    assert p_blk.bbox.y0 == pytest.approx(150.0, abs=1.0)
    assert img_blk.bbox.x0 == pytest.approx(300.0, abs=1.0)
    assert img_blk.bbox.y0 == pytest.approx(220.0, abs=1.0)
    assert img_blk.bbox.width == pytest.approx(80.0, abs=1.0)
    assert img_blk.bbox.height == pytest.approx(80.0, abs=1.0)


# ==============================================================================
# 2. Real-World WordprocessingML Construct Tests
# ==============================================================================


def test_docx_styles_negation_numbering_vmerge_and_inline_constructs() -> None:
    styles_xml = """<?xml version="1.0" encoding="UTF-8"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="Georgia"/>
        <w:sz w:val="24"/>
      </w:rPr>
    </w:rPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:rPr><w:b/><w:i/><w:u w:val="single"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="DocTitle">
    <w:name w:val="Title"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr><w:outlineLvl w:val="0"/></w:pPr>
    <w:rPr><w:color w:val="123456"/><w:sz w:val="40"/></w:rPr>
  </w:style>
  <w:style w:type="character" w:styleId="EmphasisChar">
    <w:name w:val="Emphasis"/>
    <w:rPr><w:i/><w:color w:val="AA0000"/></w:rPr>
  </w:style>
</w:styles>"""

    numbering_xml = """<?xml version="1.0" encoding="UTF-8"?>
<w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:abstractNum w:abstractNumId="10">
    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="&#xF0B7;"/></w:lvl>
    <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2)"/></w:lvl>
  </w:abstractNum>
  <w:abstractNum w:abstractNumId="20">
    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="lowerRoman"/><w:lvlText w:val="%1."/></w:lvl>
  </w:abstractNum>
  <w:num w:numId="10"><w:abstractNumId w:val="10"/></w:num>
  <w:num w:numId="20">
    <w:abstractNumId w:val="20"/>
    <w:lvlOverride w:ilvl="0"><w:startOverride w:val="4"/></w:lvlOverride>
  </w:num>
</w:numbering>"""

    document_xml = """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <w:body>
    <w:p>
      <w:pPr><w:pStyle w:val="DocTitle"/></w:pPr>
      <w:r><w:t>Inherited Title</w:t></w:r>
    </w:p>
    <w:p>
      <w:r>
        <w:rPr><w:b w:val="0"/><w:i w:val="false"/><w:u w:val="none"/></w:rPr>
        <w:t>Negated</w:t>
      </w:r>
      <w:r><w:t xml:space="preserve"> </w:t><w:tab/><w:t>A</w:t><w:cr/><w:t>B</w:t></w:r>
      <w:r><w:rPr><w:rStyle w:val="EmphasisChar"/></w:rPr><w:t>CharStyle</w:t></w:r>
      <w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>2</w:t></w:r>
      <w:r><w:rPr><w:vertAlign w:val="subscript"/></w:rPr><w:t>n</w:t></w:r>
      <w:r><w:instrText>PAGE</w:instrText></w:r>
      <w:ins><w:r><w:t>Inserted</w:t></w:r></w:ins>
      <w:del><w:r><w:delText>Deleted</w:delText></w:r></w:del>
      <w:hyperlink r:id="rIdExt"><w:r><w:t>Visit</w:t></w:r></w:hyperlink>
    </w:p>
    <w:p>
      <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="10"/></w:numPr></w:pPr>
      <w:r><w:t>Symbol bullet</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="10"/></w:numPr></w:pPr>
      <w:r><w:t>Letter subitem</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="20"/></w:numPr></w:pPr>
      <w:r><w:t>Roman four</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr></w:pPr>
      <w:r><w:t>Suppressed list</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:pageBreakBefore/></w:pPr>
      <w:r><w:t>After PageBreakBefore</w:t></w:r>
    </w:p>
    <w:tbl>
      <w:tblGrid><w:gridCol w:w="2000"/><w:gridCol w:w="3000"/></w:tblGrid>
      <w:tr>
        <w:tc>
          <w:tcPr>
            <w:vMerge w:val="restart"/>
            <w:tcBorders>
              <w:top w:val="single" w:sz="8" w:color="333333"/>
              <w:left w:val="dashed" w:sz="4" w:color="666666"/>
            </w:tcBorders>
          </w:tcPr>
          <w:p><w:r><w:t>Merged Span</w:t></w:r></w:p>
        </w:tc>
        <w:tc>
          <w:p><w:r><w:t>Row 1 Col 2</w:t></w:r></w:p>
          <w:tbl>
            <w:tblGrid><w:gridCol w:w="1200"/></w:tblGrid>
            <w:tr><w:tc><w:p><w:r><w:t>Nested Cell</w:t></w:r></w:p></w:tc></w:tr>
          </w:tbl>
        </w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc>
        <w:tc><w:p><w:r><w:t>Row 2 Col 2</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
    <w:sectPr>
      <w:pgSz w:w="11906" w:h="16838"/>
      <w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/>
    </w:sectPr>
  </w:body>
</w:document>"""

    doc_rels_xml = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
  <Relationship Id="rIdNum" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>
  <Relationship Id="rIdExt" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://example.com" TargetMode="External"/>
</Relationships>"""

    docx_bytes = _build_custom_docx(
        document_xml,
        styles_xml=styles_xml,
        numbering_xml=numbering_xml,
        doc_rels_xml=doc_rels_xml,
    )
    doc_ir = docx_to_document_ir(docx_bytes)
    assert len(doc_ir.pages) == 2
    assert doc_ir.pages[0].width == pytest.approx(595.3, abs=0.2)
    assert doc_ir.pages[0].height == pytest.approx(841.9, abs=0.2)

    p1_paras = [b for b in doc_ir.pages[0].blocks if isinstance(b, Paragraph)]
    title_p = p1_paras[0]
    assert title_p.heading_level == HeadingLevel.H1
    assert title_p.runs[0].font_name == "Georgia"
    assert title_p.runs[0].font_size == pytest.approx(20.0, abs=0.1)
    assert title_p.runs[0].color == Color(0x12, 0x34, 0x56)

    mixed = p1_paras[1]
    assert "Deleted" not in mixed.text
    assert "PAGE" not in mixed.text
    assert "Inserted" in mixed.text
    assert "\t" in mixed.text
    assert "A\nB" in mixed.text

    run_map = {r.text: r for r in mixed.runs}
    assert run_map["Negated"].is_bold is False
    assert run_map["Negated"].is_italic is False
    assert run_map["Negated"].is_underline is False
    assert run_map["CharStyle"].color == Color(0xAA, 0x00, 0x00)
    assert run_map["2"].baseline_offset > 0.0
    assert run_map["n"].baseline_offset < 0.0
    assert run_map["Visit"].is_underline is True
    assert run_map["Visit"].color == Color(5, 99, 193)

    # Numbering resolution
    assert p1_paras[2].list_marker == "•"
    assert p1_paras[3].list_marker == "a)" and p1_paras[3].list_level == 1
    assert p1_paras[4].list_marker == "iv."
    assert p1_paras[5].list_marker is None

    # Page 2: pageBreakBefore + vMerge table + borders + nested table
    p2_paras = [b for b in doc_ir.pages[1].blocks if isinstance(b, Paragraph)]
    assert p2_paras[0].text == "After PageBreakBefore"
    p2_tables = [b for b in doc_ir.pages[1].blocks if isinstance(b, Table)]
    assert len(p2_tables) == 1
    tbl = p2_tables[0]
    assert len(tbl.rows) == 2
    assert tbl.rows[0].cells[0].row_span == 2
    assert tbl.rows[0].cells[0].borders["top"].style == "solid"
    assert tbl.rows[0].cells[0].borders["top"].width == pytest.approx(1.0, abs=0.05)
    assert tbl.rows[0].cells[0].borders["left"].style == "dashed"
    # Continuation cell in row 2 omitted
    assert len(tbl.rows[1].cells) == 1
    assert tbl.rows[1].cells[0].content[0].text == "Row 2 Col 2"  # type: ignore[union-attr]
    # Nested table preserved inside row 1 col 2
    nested = [b for b in tbl.rows[0].cells[1].content if isinstance(b, Table)]
    assert len(nested) == 1
    assert nested[0].rows[0].cells[0].content[0].text == "Nested Cell"  # type: ignore[union-attr]


def test_docx_input_variants_empty_and_errors(tmp_path: pathlib.Path) -> None:
    empty_doc = _build_custom_docx(
        '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>'
    )
    doc_path = tmp_path / "empty.docx"
    doc_path.write_bytes(empty_doc)

    # All accepted input types produce valid 1-page DocumentIR
    for src in (doc_path, str(doc_path), empty_doc, bytearray(empty_doc), memoryview(empty_doc), ByteReader(empty_doc)):
        ir = docx_to_document_ir(src)
        assert len(ir.pages) == 1

    # DocumentIR passthrough
    sample_ir = docx_to_document_ir(empty_doc)
    assert docx_to_document_ir(sample_ir) is sample_ir

    # Corrupted ZIP raises PackagingError
    with pytest.raises(PackagingError):
        docx_to_document_ir(b"not a zip archive")

    # ZIP missing word/document.xml raises PackagingError
    bad_zip = io.BytesIO()
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
    with pytest.raises(PackagingError, match="word/document.xml"):
        docx_to_document_ir(bad_zip.getvalue())

    # Invalid type raises TypeError
    with pytest.raises(TypeError, match="Unsupported source type"):
        docx_to_document_ir(12345)  # type: ignore[arg-type]


# ==============================================================================
# 3. End-to-End Universal Conversions & CLI Tests
# ==============================================================================


def test_docx_convert_to_all_major_targets(tmp_path: pathlib.Path) -> None:
    reset_default_registry()
    source_ir = _build_rich_document_ir()
    docx_bytes = DocxEmitter().emit(source_ir, mode=ConversionMode.FLOW)

    # Raw bytes auto-detection via ZIP sniffing (no source_format passed)
    html_flow = convert_bytes(docx_bytes, output_format="html").decode("utf-8")
    assert "Quarterly Strategy Report" in html_flow
    assert "<h1" in html_flow and "<table" in html_flow and "data:image/png;base64," in html_flow

    html_canvas = convert_bytes(docx_bytes, output_format="html", mode="canvas").decode("utf-8")
    assert "Quarterly Strategy Report" in html_canvas

    md_text = convert_bytes(docx_bytes, output_format="md").decode("utf-8")
    assert "# **Quarterly Strategy Report**" in md_text
    assert "| Metric" in md_text or "Revenue" in md_text
    assert "First bullet" in md_text

    txt_text = convert_bytes(docx_bytes, output_format="txt").decode("utf-8")
    assert "Quarterly Strategy Report" in txt_text
    assert "Revenue" in txt_text

    # Cross-format hub conversions
    assert convert_bytes(docx_bytes, output_format="odt").startswith(b"PK\x03\x04")
    assert convert_bytes(docx_bytes, output_format="pptx").startswith(b"PK\x03\x04")
    assert convert_bytes(docx_bytes, output_format="xlsx").startswith(b"PK\x03\x04")
    csv_text = convert_bytes(docx_bytes, output_format="csv").decode("utf-8")
    assert "Revenue" in csv_text and "$1.2M" in csv_text
    json_text = convert_bytes(docx_bytes, output_format="json").decode("utf-8")
    assert "Quarterly Strategy Report" in json_text

    # File-based convert() with .docx extension
    in_docx = tmp_path / "report.docx"
    in_docx.write_bytes(docx_bytes)
    out_md = tmp_path / "report.md"
    convert(in_docx, output_format="md", output_path=out_md)
    assert out_md.exists() and "# **Quarterly Strategy Report**" in out_md.read_text(encoding="utf-8")


def test_cli_docx_conversions_and_list_converters(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reset_default_registry()
    routes = list_converters(source_format="docx")
    assert len(routes) >= 14
    targets = {r.target_format for r in routes}
    assert {"html", "md", "txt", "odt", "pptx", "csv", "xlsx", "json"}.issubset(targets)

    rc_list = main(["--list-converters"])
    assert rc_list == 0
    out_list = capsys.readouterr().out
    assert "docx" in out_list

    docx_bytes = DocxEmitter().emit(_build_rich_document_ir(), mode=ConversionMode.FLOW)
    in_docx = tmp_path / "report.docx"
    in_docx.write_bytes(docx_bytes)

    out_html = tmp_path / "report.html"
    out_md = tmp_path / "report.md"
    out_txt = tmp_path / "report.txt"

    assert main([str(in_docx), "-f", "html", "-o", str(out_html)]) == 0
    assert main([str(in_docx), "-f", "md", "-o", str(out_md)]) == 0
    assert main([str(in_docx), "-f", "txt", "-o", str(out_txt)]) == 0

    assert "Quarterly Strategy Report" in out_html.read_text(encoding="utf-8")
    assert "# **Quarterly Strategy Report**" in out_md.read_text(encoding="utf-8")
    assert "Quarterly Strategy Report" in out_txt.read_text(encoding="utf-8")
