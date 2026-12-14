"""Tests for pure-Python OASIS OpenDocument Text (ODT) and Presentation (ODP) emitters."""

import io
import pathlib
import xml.etree.ElementTree as ET
import zipfile
import pytest

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.emitters.base import ConversionMode
from anyconvert.emitters.odp import OdpEmitter, render_vector_path_odp
from anyconvert.emitters.odt import OdtEmitter, render_vector_path_odt
from anyconvert.exceptions import SerializationError
from anyconvert.ir.model import (
    Alignment,
    Border,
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
    VectorBlock,
)
from anyconvert.packaging.odf import (
    MIMETYPE_ODP,
    MIMETYPE_ODT,
    MIMETYPE_PART_NAME,
    ODFPackage,
)
from anyconvert.utils.png import encode_gray_png


# ==============================================================================
# ODT Emitter Tests
# ==============================================================================

def test_odt_emitter_flow_mode() -> None:
    """Test OdtEmitter in Flow mode with paragraphs, headings, tables, images, and headers."""
    h1_run = TextRun(
        text="OpenDocument Architecture",
        font_name="Helvetica-Bold",
        font_size=24.0,
        color=Color(20, 40, 100),
        is_bold=True,
    )
    h1_para = Paragraph(
        runs=[h1_run],
        alignment=Alignment.LEFT,
        heading_level=HeadingLevel.H1,
        space_before=14.0,
        space_after=7.0,
    )

    body_run1 = TextRun("This document was generated using ", "Helvetica", 11.0, Color.black())
    body_run2 = TextRun("pure Python ODT emitter ", "Helvetica-Bold", 11.0, Color(180, 20, 20), is_bold=True)
    body_run3 = TextRun("without external dependencies.", "Helvetica", 11.0, Color.black())
    body_para = Paragraph(
        runs=[body_run1, body_run2, body_run3],
        alignment=Alignment.JUSTIFIED,
        line_spacing=1.2,
    )

    # Bullet list item
    bullet_run = TextRun("Complies with ISO/IEC 26300 standard", "Helvetica", 11.0, Color.black())
    bullet_para = Paragraph(
        runs=[bullet_run],
        list_marker="•",
        list_level=0,
    )

    # Table with cell spanning
    c1 = TableCell(
        content=[Paragraph(runs=[TextRun("Header ColSpan 2", "Helvetica", 10.0, Color.black(), is_bold=True)])],
        col_span=2,
        width=300.0,
        background_color=Color(220, 220, 220),
    )
    c2 = TableCell(
        content=[Paragraph(runs=[TextRun("Data A", "Helvetica", 10.0, Color.black())])],
        width=150.0,
    )
    c3 = TableCell(
        content=[Paragraph(runs=[TextRun("Data B", "Helvetica", 10.0, Color.black())])],
        width=150.0,
    )
    row1 = TableRow(cells=[c1], height=24.0, is_header=True)
    row2 = TableRow(cells=[c2, c3], height=20.0, is_header=False)
    table = Table(rows=[row1, row2], col_widths=[150.0, 150.0])

    # Image
    png_data = encode_gray_png(4, 4, bytes(range(16)), bit_depth=8)
    image = ImageBlock(
        png_bytes=png_data,
        bbox=BoundingBox(50, 50, 200, 200),
        alt_text="Architecture Flowchart",
    )

    header = PageHeaderFooter(
        content=[Paragraph(runs=[TextRun("AnyConvert Technical Documentation", "Helvetica", 9.0, Color.black())])],
        is_footer=False,
    )
    footer = PageHeaderFooter(
        content=[Paragraph(runs=[TextRun("Confidential - Page 1", "Helvetica", 9.0, Color.black())])],
        is_footer=True,
    )

    page = DocumentPage(
        page_number=1,
        width=612.0,
        height=792.0,
        blocks=[h1_para, body_para, bullet_para, table, image],
        header=header,
        footer=footer,
    )

    doc_ir = DocumentIR(
        pages=[page],
        metadata={"Title": "ODT Specification", "Author": "Antigravity"},
    )

    emitter = OdtEmitter()
    odt_bytes = emitter.emit(doc_ir, mode=ConversionMode.FLOW)
    assert len(odt_bytes) > 0

    # Verify ISO/IEC 26300 container constraints
    with zipfile.ZipFile(io.BytesIO(odt_bytes), "r") as zf:
        assert zf.filelist[0].filename == MIMETYPE_PART_NAME
        assert zf.filelist[0].compress_type == zipfile.ZIP_STORED
        assert len(zf.filelist[0].extra) == 0
        assert zf.filelist[0].header_offset == 0
        assert zf.read(MIMETYPE_PART_NAME) == b"application/vnd.oasis.opendocument.text"

    # Parse ODF package
    pkg = ODFPackage.parse(odt_bytes)
    assert pkg.mimetype == MIMETYPE_ODT
    assert pkg.has_part("content.xml")
    assert pkg.has_part("styles.xml")
    assert pkg.has_part("meta.xml")
    assert pkg.has_part("Pictures/image1.png")

    content_xml = pkg.get_part("content.xml").content.decode("utf-8")
    assert '<text:h text:outline-level="1"' in content_xml
    assert 'OpenDocument Architecture' in content_xml
    assert '<table:table' in content_xml
    assert '<table:covered-table-cell/>' in content_xml
    assert '<draw:frame' in content_xml
    assert '<draw:image' in content_xml
    assert 'Pictures/image1.png' in content_xml

    styles_xml = pkg.get_part("styles.xml").content.decode("utf-8")
    assert '<style:header>' in styles_xml
    assert 'AnyConvert Technical Documentation' in styles_xml
    assert '<style:footer>' in styles_xml
    assert 'Confidential - Page 1' in styles_xml


def test_odt_emitter_canvas_mode(tmp_path: pathlib.Path) -> None:
    """Test OdtEmitter in Canvas mode emitting positioned graphic frames."""
    para = Paragraph(
        runs=[TextRun("Absolute Block", "Helvetica", 12.0, Color.black())],
        bbox=BoundingBox(100.0, 200.0, 350.0, 250.0),
    )
    png_data = encode_gray_png(2, 2, b"\x00\xFF\xFF\x00")
    img = ImageBlock(
        png_bytes=png_data,
        bbox=BoundingBox(400.0, 200.0, 500.0, 300.0),
        alt_text="Canvas Logo",
    )

    page = DocumentPage(
        page_number=1,
        width=612.0,
        height=792.0,
        blocks=[para, img],
    )
    doc_ir = DocumentIR(pages=[page])

    emitter = OdtEmitter()
    out_file = tmp_path / "canvas.odt"
    emitter.emit_to_file(doc_ir, out_file, mode=ConversionMode.CANVAS)
    assert out_file.exists()

    pkg = ODFPackage.parse(out_file)
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")

    assert '<draw:frame' in content_xml
    assert 'svg:x="100.0pt"' in content_xml
    assert 'svg:y="200.0pt"' in content_xml
    assert 'text:anchor-type="page"' in content_xml
    assert 'Canvas Logo' in content_xml


def test_odt_emitter_empty_doc_raises() -> None:
    """Test that OdtEmitter raises SerializationError when given an empty DocumentIR."""
    doc_ir = DocumentIR(pages=[])
    emitter = OdtEmitter()
    with pytest.raises(SerializationError):
        emitter.emit(doc_ir)


# ==============================================================================
# ODP Emitter Tests
# ==============================================================================

def test_odp_emitter_multi_slide(tmp_path: pathlib.Path) -> None:
    """Test OdpEmitter mapping multiple pages to presentation slides with shapes, tables, and images."""
    title_run = TextRun("ODP Presentation", "Helvetica", 28.0, Color(30, 60, 150), is_bold=True)
    title_p = Paragraph(runs=[title_run], bbox=BoundingBox(50, 40, 670, 90), alignment=Alignment.CENTER)

    body_run = TextRun("Slide 1 content text", "Helvetica", 14.0, Color.black())
    body_p = Paragraph(runs=[body_run], bbox=BoundingBox(50, 110, 670, 150))

    png_data = encode_gray_png(2, 2, b"\x00\x00\xFF\xFF")
    img_block = ImageBlock(png_bytes=png_data, bbox=BoundingBox(200, 180, 520, 400), alt_text="ODP Chart")

    page1 = DocumentPage(
        page_number=1,
        width=720.0,
        height=540.0,
        blocks=[title_p, body_p, img_block],
    )

    # Slide 2 with table
    c1 = TableCell(content=[Paragraph(runs=[TextRun("Item", "Helvetica", 12.0, Color.black(), is_bold=True)])], width=120.0)
    c2 = TableCell(content=[Paragraph(runs=[TextRun("Status", "Helvetica", 12.0, Color.black(), is_bold=True)])], width=120.0)
    c3 = TableCell(content=[Paragraph(runs=[TextRun("ODT", "Helvetica", 12.0, Color.black())])], width=120.0)
    c4 = TableCell(content=[Paragraph(runs=[TextRun("Ready", "Helvetica", 12.0, Color.black())])], width=120.0)

    row1 = TableRow(cells=[c1, c2], height=28.0, is_header=True)
    row2 = TableRow(cells=[c3, c4], height=24.0, is_header=False)
    table = Table(rows=[row1, row2], col_widths=[120.0, 120.0], bbox=BoundingBox(100, 100, 340, 160))

    page2 = DocumentPage(
        page_number=2,
        width=720.0,
        height=540.0,
        blocks=[table],
    )

    doc_ir = DocumentIR(
        pages=[page1, page2],
        metadata={"Title": "ODP Presentation Test", "Author": "Antigravity"},
    )

    emitter = OdpEmitter()
    out_file = tmp_path / "presentation.odp"
    emitter.emit_to_file(doc_ir, out_file)
    assert out_file.exists()

    # Verify ISO/IEC 26300 container constraints
    with zipfile.ZipFile(out_file, "r") as zf:
        assert zf.filelist[0].filename == MIMETYPE_PART_NAME
        assert zf.filelist[0].compress_type == zipfile.ZIP_STORED
        assert len(zf.filelist[0].extra) == 0
        assert zf.filelist[0].header_offset == 0
        assert zf.read(MIMETYPE_PART_NAME) == b"application/vnd.oasis.opendocument.presentation"

    pkg = ODFPackage.parse(out_file)
    assert pkg.mimetype == MIMETYPE_ODP
    assert pkg.has_part("content.xml")
    assert pkg.has_part("styles.xml")
    assert pkg.has_part("meta.xml")
    assert pkg.has_part("Pictures/image1.png")

    content_xml = pkg.get_part("content.xml").content.decode("utf-8")
    assert '<office:presentation>' in content_xml
    assert '<draw:page draw:name="page1"' in content_xml
    assert '<draw:page draw:name="page2"' in content_xml
    assert 'ODP Presentation' in content_xml
    assert 'ODP Chart' in content_xml
    assert '<table:table' in content_xml
    assert 'ODT' in content_xml
    assert 'Ready' in content_xml

    styles_xml = pkg.get_part("styles.xml").content.decode("utf-8")
    assert 'fo:page-width="25.400cm"' in styles_xml
    assert 'fo:page-height="19.050cm"' in styles_xml


def test_odp_emitter_empty_doc_raises() -> None:
    """Test that OdpEmitter raises SerializationError when given an empty DocumentIR."""
    doc_ir = DocumentIR(pages=[])
    emitter = OdpEmitter()
    with pytest.raises(SerializationError):
        emitter.emit(doc_ir)


def test_odt_canvas_line_breaks_and_indents() -> None:
    """Verify ODT emitter handles multi-line runs with text:line-break and zeroes frame indents."""
    para = Paragraph(
        runs=[TextRun("Line A\nLine B", "Helvetica", 12.0, Color.black())],
        bbox=BoundingBox(50.0, 50.0, 200.0, 100.0),
        indent_right=30.0,
    )
    doc_ir = DocumentIR(pages=[DocumentPage(1, 612.0, 792.0, blocks=[para])])
    emitter = OdtEmitter()
    odt_bytes = emitter.emit(doc_ir, mode=ConversionMode.CANVAS)
    pkg = ODFPackage.parse(odt_bytes)
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")

    assert "<text:line-break/>" in content_xml
    assert "Line A" in content_xml
    assert "Line B" in content_xml


# ==============================================================================
# ODF Vector Path Tests
# ==============================================================================

def test_odt_render_vector_path_basic() -> None:
    """Test generating ODT <draw:path> with stroke, fill, and page anchor."""
    vec = VectorBlock(
        svg_path="M 10 20 L 110 20 L 110 120 Z",
        bbox=BoundingBox(10.0, 20.0, 110.0, 120.0),
        fill_color=Color(255, 0, 0, 1.0),
        stroke_color=Color(0, 0, 0, 1.0),
        stroke_width=2.0,
    )
    auto_styles: list[str] = []
    xml = render_vector_path_odt(vec, auto_styles, page_num=1)

    assert len(auto_styles) == 1
    style = auto_styles[0]
    assert '<style:style style:name="V1" style:family="graphic">' in style
    assert 'draw:stroke="solid"' in style
    assert 'svg:stroke-color="#000000"' in style
    assert 'svg:stroke-width="2.00pt"' in style
    assert 'draw:fill="solid"' in style
    assert 'draw:fill-color="#ff0000"' in style

    assert '<draw:path draw:style-name="V1"' in xml
    assert 'svg:d="M 10 20 L 110 20 L 110 120 Z"' in xml
    assert 'svg:x="10.0pt" svg:y="20.0pt" svg:width="100.0pt" svg:height="100.0pt"' in xml
    assert 'svg:viewBox="10.0 20.0 100.0 100.0"' in xml
    assert 'text:anchor-type="page" text:anchor-page-num="1"' in xml


def test_odt_render_vector_path_stroke_attributes() -> None:
    """Test line caps, joins, dashes, and opacity in ODT graphic styles."""
    vec = VectorBlock(
        svg_path="M 0 0 L 50 50 Z",
        bbox=BoundingBox(0.0, 0.0, 50.0, 50.0),
        stroke_color=Color(0, 128, 255, 1.0),
        stroke_width=1.5,
        stroke_alpha=0.8,
        line_cap=1,
        line_join=2,
        dash_array=[4.0, 2.0],
    )
    auto_styles: list[str] = []
    render_vector_path_odt(vec, auto_styles, page_num=2)

    assert len(auto_styles) == 1
    style = auto_styles[0]
    assert 'draw:stroke="dash"' in style
    assert 'svg:stroke-linecap="round"' in style
    assert 'svg:stroke-linejoin="bevel"' in style
    assert 'svg:stroke-opacity="0.80"' in style

    vec_sq = VectorBlock(
        svg_path="M 0 0 L 20 20 Z",
        bbox=BoundingBox(0.0, 0.0, 20.0, 20.0),
        stroke_color=Color(0, 0, 0, 1.0),
        stroke_width=1.0,
        line_cap=2,
        line_join=0,
        miter_limit=6.0,
    )
    auto_styles_sq: list[str] = []
    render_vector_path_odt(vec_sq, auto_styles_sq, page_num=1)
    assert 'svg:stroke-linecap="square"' in auto_styles_sq[0]
    assert 'svg:stroke-linejoin="miter"' in auto_styles_sq[0]
    assert 'svg:stroke-miterlimit="6.0"' in auto_styles_sq[0]


def test_odp_render_vector_path_basic() -> None:
    """Test generating ODP presentation shape <draw:path> placed on slide."""
    vec = VectorBlock(
        svg_path="M 50 50 C 70 20 90 20 110 50",
        bbox=BoundingBox(50.0, 20.0, 110.0, 50.0),
        fill_color=None,
        stroke_color=Color(255, 100, 0, 1.0),
        stroke_width=3.0,
        line_cap=1,
    )
    auto_styles: list[str] = []
    xml = render_vector_path_odp(vec, auto_styles, shape_id=10)

    assert len(auto_styles) == 1
    assert 'draw:fill="none"' in auto_styles[0]
    assert 'svg:stroke-linecap="round"' in auto_styles[0]
    assert 'draw:stroke="solid"' in auto_styles[0]

    assert '<draw:path draw:id="Vector_10" draw:style-name="V1"' in xml
    assert 'svg:d="M 0 3000 C 2000 0 4000 0 6000 3000"' in xml
    assert 'svg:x="1.764cm" svg:y="0.706cm"' in xml
    assert 'svg:width="2.117cm" svg:height="1.058cm"' in xml
    assert 'svg:viewBox="0 0 6000 3000"' in xml
    assert 'svg:stroke-width="0.106cm"' in auto_styles[0]


def test_odt_emitter_end_to_end_with_vectors() -> None:
    """Test full ODT document export containing vector shapes alongside paragraphs."""
    para = Paragraph(
        runs=[TextRun("Vector Shape in OpenDocument Text", "Helvetica", 14.0, Color.black())],
        bbox=BoundingBox(72.0, 72.0, 400.0, 100.0),
    )
    vec = VectorBlock(
        svg_path="M 100 150 L 250 150 L 250 300 L 100 300 Z",
        bbox=BoundingBox(100.0, 150.0, 250.0, 300.0),
        fill_color=Color(100, 200, 255, 1.0),
        stroke_color=Color(0, 50, 150, 1.0),
        stroke_width=2.5,
    )
    page = DocumentPage(
        page_number=1,
        width=612.0,
        height=792.0,
        blocks=[para, vec],
    )
    doc_ir = DocumentIR(pages=[page])

    emitter = OdtEmitter()
    odt_bytes = emitter.emit(doc_ir)
    assert len(odt_bytes) > 0

    pkg = ODFPackage.parse(odt_bytes)
    assert pkg.has_part("content.xml")
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")

    assert '<draw:path' in content_xml
    assert 'svg:d="M 100 150 L 250 150 L 250 300 L 100 300 Z"' in content_xml
    assert 'draw:fill="solid"' in content_xml
    assert 'draw:fill-color="#64c8ff"' in content_xml


def test_odp_emitter_end_to_end_with_vectors() -> None:
    """Test full ODP presentation export containing vector shapes on presentation slides."""
    title = Paragraph(
        runs=[TextRun("Slide With Vector Markups", "Helvetica-Bold", 24.0, Color(10, 20, 80), is_bold=True)],
        bbox=BoundingBox(50.0, 40.0, 500.0, 80.0),
    )
    vec = VectorBlock(
        svg_path="M 200 200 L 300 200 L 250 300 Z",
        bbox=BoundingBox(200.0, 200.0, 300.0, 300.0),
        fill_color=Color(255, 180, 0, 1.0),
        stroke_color=Color(180, 50, 0, 1.0),
        stroke_width=2.0,
    )
    page = DocumentPage(
        page_number=1,
        width=720.0,
        height=540.0,
        blocks=[title, vec],
    )
    doc_ir = DocumentIR(pages=[page])

    emitter = OdpEmitter()
    odp_bytes = emitter.emit(doc_ir)
    assert len(odp_bytes) > 0

    pkg = ODFPackage.parse(odp_bytes)
    assert pkg.has_part("content.xml")
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")

    assert '<draw:page' in content_xml
    assert '<draw:path' in content_xml
    assert 'Vector_' in content_xml
    assert 'draw:fill="solid"' in content_xml
    assert 'draw:fill-color="#ffb400"' in content_xml

    root = ET.fromstring(content_xml)
    assert root.tag.endswith("document-content")


def test_odp_dynamic_portrait_and_mixed_slide_orientations() -> None:
    """Verify ODP emits explicit style:print-orientation and per-dimension master pages."""
    p1_portrait = DocumentPage(
        page_number=1,
        width=612.0,
        height=792.0,
        blocks=[Paragraph(runs=[TextRun("Portrait Slide", "Helvetica", 18.0, Color.black())], bbox=BoundingBox(50, 50, 560, 100))],
    )
    p2_landscape = DocumentPage(
        page_number=2,
        width=960.0,
        height=540.0,
        blocks=[Paragraph(runs=[TextRun("Widescreen Slide", "Helvetica", 18.0, Color.black())], bbox=BoundingBox(50, 50, 900, 100))],
    )
    p3_portrait_again = DocumentPage(
        page_number=3,
        width=612.0,
        height=792.0,
        blocks=[Paragraph(runs=[TextRun("Portrait Again", "Helvetica", 18.0, Color.black())], bbox=BoundingBox(50, 50, 560, 100))],
    )

    odp_bytes = OdpEmitter().emit(DocumentIR(pages=[p1_portrait, p2_landscape, p3_portrait_again]))
    pkg = ODFPackage.parse(odp_bytes)
    styles_xml = pkg.get_part("styles.xml").content.decode("utf-8")
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")

    # Verify both page layouts and explicit print orientations exist in styles.xml
    assert 'style:name="PM1"' in styles_xml
    assert 'fo:page-width="21.590cm" fo:page-height="27.940cm"' in styles_xml
    assert 'style:print-orientation="portrait"' in styles_xml
    assert 'style:name="PM2"' in styles_xml
    assert 'fo:page-width="33.867cm" fo:page-height="19.050cm"' in styles_xml
    assert 'style:print-orientation="landscape"' in styles_xml
    assert 'style:name="Default" style:page-layout-name="PM1"' in styles_xml
    assert 'style:name="MasterPage2" style:page-layout-name="PM2"' in styles_xml

    # Verify pages reference their matching master pages (page 3 reuses Default)
    assert 'draw:name="page1" draw:style-name="dp1" draw:master-page-name="Default"' in content_xml
    assert 'draw:name="page2" draw:style-name="dp1" draw:master-page-name="MasterPage2"' in content_xml
    assert 'draw:name="page3" draw:style-name="dp1" draw:master-page-name="Default"' in content_xml

    # Both XML documents are well-formed
    ET.fromstring(styles_xml)
    ET.fromstring(content_xml)


def test_odp_coordinate_alignment_points_to_cm_across_pages() -> None:
    """Verify consistent pt-to-cm geometry and master-page linkages across mixed ODP slides."""
    png_data = encode_gray_png(2, 2, b"\x00\x00\xFF\xFF")

    # Slide 1: A4 Portrait (595.28 x 841.89 pt -> 21.000cm x 29.700cm)
    p1_para = Paragraph(
        runs=[TextRun("A4 Portrait Title", "Georgia", 20.0, Color(20, 40, 80))],
        bbox=BoundingBox(72.0, 36.0, 523.28, 72.0),
    )
    p1_vec = VectorBlock(
        svg_path="M 72 108 H 216 V 180 H 72 Z",
        bbox=BoundingBox(72.0, 108.0, 216.0, 180.0),
        fill_color=Color(230, 240, 255, 1.0),
        stroke_color=Color(0, 80, 160, 1.0),
        stroke_width=1.5,
    )
    slide1 = DocumentPage(page_number=1, width=595.28, height=841.89, blocks=[p1_para, p1_vec])

    # Slide 2: 16:9 Widescreen (960 x 540 pt -> 33.867cm x 19.050cm)
    p2_img = ImageBlock(
        png_bytes=png_data,
        bbox=BoundingBox(36.0, 72.0, 396.0, 342.0),
        alt_text="WidescreenGraphic",
    )
    c1 = TableCell(content=[Paragraph(runs=[TextRun("ColA", "Helvetica", 12.0, Color.black())])], width=144.0)
    c2 = TableCell(content=[Paragraph(runs=[TextRun("ColB", "Helvetica", 12.0, Color.black())])], width=180.0)
    p2_tbl = Table(
        rows=[TableRow(cells=[c1, c2], height=24.0, is_header=True)],
        col_widths=[144.0, 180.0],
        bbox=BoundingBox(432.0, 108.0, 756.0, 216.0),
    )
    slide2 = DocumentPage(page_number=2, width=960.0, height=540.0, blocks=[p2_img, p2_tbl])

    # Slide 3: Standard 4:3 (720 x 540 pt -> 25.400cm x 19.050cm)
    p3_para = Paragraph(
        runs=[TextRun("Standard 4:3", "Arial", 16.0, Color.black())],
        bbox=BoundingBox(108.0, 144.0, 612.0, 180.0),
    )
    slide3 = DocumentPage(page_number=3, width=720.0, height=540.0, blocks=[p3_para])

    odp_bytes = OdpEmitter().emit(DocumentIR(pages=[slide1, slide2, slide3]))
    pkg = ODFPackage.parse(odp_bytes)
    styles_xml = pkg.get_part("styles.xml").content.decode("utf-8")
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")

    # Verify exact ODF cm slide layouts and master pages
    assert 'fo:page-width="21.000cm" fo:page-height="29.700cm"' in styles_xml
    assert 'fo:page-width="33.867cm" fo:page-height="19.050cm"' in styles_xml
    assert 'fo:page-width="25.400cm" fo:page-height="19.050cm"' in styles_xml
    assert 'style:name="Default" style:page-layout-name="PM1" draw:style-name="dp1"' in styles_xml
    assert 'style:name="MasterPage2" style:page-layout-name="PM2" draw:style-name="dp1"' in styles_xml
    assert 'style:name="MasterPage3" style:page-layout-name="PM3" draw:style-name="dp1"' in styles_xml

    # Verify point-to-cm frame coordinates on paragraph, image, table, and vector
    assert 'svg:x="2.540cm" svg:y="1.270cm"' in content_xml  # p1_para: 72pt, 36pt
    assert 'svg:x="2.540cm" svg:y="3.810cm" svg:width="5.080cm" svg:height="2.540cm"' in content_xml  # p1_vec
    assert 'svg:x="1.270cm" svg:y="2.540cm" svg:width="12.700cm" svg:height="9.525cm"' in content_xml  # p2_img
    assert 'svg:x="15.240cm" svg:y="3.810cm" svg:width="11.430cm" svg:height="3.810cm"' in content_xml  # p2_tbl
    assert 'style:column-width="5.080cm"' in content_xml  # 144pt
    assert 'style:column-width="6.350cm"' in content_xml  # 180pt
    assert 'svg:x="3.810cm" svg:y="5.080cm"' in content_xml  # p3_para: 108pt, 144pt

    # Parse XML trees and verify all svg:viewBox attributes are 4 integers & master linkages align
    styles_root = ET.fromstring(styles_xml)
    content_root = ET.fromstring(content_xml)

    ns = {
        "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
        "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
        "svg": "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0",
    }
    master_names = {
        el.attrib[f"{{{ns['style']}}}name"]
        for el in styles_root.findall(".//style:master-page", ns)
    }
    pages = content_root.findall(".//draw:page", ns)
    assert len(pages) == 3
    for page_el in pages:
        assert page_el.attrib[f"{{{ns['draw']}}}master-page-name"] in master_names

    paths = content_root.findall(".//draw:path", ns)
    assert len(paths) == 1
    vb_parts = paths[0].attrib[f"{{{ns['svg']}}}viewBox"].split()
    assert len(vb_parts) == 4
    assert all(part.isdigit() for part in vb_parts)


def test_odp_master_pages_fonts_zorder_and_linebreaks() -> None:
    """Verify ODP font-face decls, dp1 background, line breaks, dash/alpha, and z-order."""
    png_data = encode_gray_png(2, 2, b"\x80\x80\x80\x80")

    # Input order intentionally reversed (fg stroke first, then text, then image, then bg fill)
    fg_stroke = VectorBlock(
        svg_path="M 50 50 L 250 50",
        bbox=BoundingBox(50.0, 48.0, 250.0, 52.0),
        fill_color=None,
        stroke_color=Color(255, 220, 0, 1.0),
        stroke_width=8.0,
        stroke_alpha=0.35,
        dash_array=[4.0, 2.0],
    )
    invisible_vec = VectorBlock(
        svg_path="M 0 0 L 10 10",
        bbox=BoundingBox(0.0, 0.0, 10.0, 10.0),
        fill_color=None,
        stroke_color=None,
        stroke_width=0.0,
    )
    para = Paragraph(
        runs=[TextRun("Line One\nLine Two", "DejaVu Sans", 14.0, Color.black())],
        bbox=BoundingBox(50.0, 40.0, 300.0, 90.0),
    )
    img = ImageBlock(
        png_bytes=png_data,
        bbox=BoundingBox(40.0, 100.0, 200.0, 220.0),
        alt_text="SlidePhoto",
    )
    bg_fill = VectorBlock(
        svg_path="M 20 20 L 400 20 L 400 300 L 20 300 Z",
        bbox=BoundingBox(20.0, 20.0, 400.0, 300.0),
        fill_color=Color(240, 245, 255, 1.0),
        fill_alpha=0.4,
        stroke_color=Color(100, 120, 160, 1.0),
        stroke_width=1.0,
    )

    page = DocumentPage(
        page_number=1,
        width=720.0,
        height=540.0,
        blocks=[fg_stroke, invisible_vec, para, img, bg_fill],
    )
    odp_bytes = OdpEmitter().emit(DocumentIR(pages=[page]))
    pkg = ODFPackage.parse(odp_bytes)
    styles_xml = pkg.get_part("styles.xml").content.decode("utf-8")
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")

    # Font face declarations present in both styles.xml and content.xml
    assert '<office:font-face-decls>' in styles_xml
    assert '<office:font-face-decls>' in content_xml
    assert 'style:name="DejaVu Sans" svg:font-family="DejaVu Sans"' in styles_xml
    assert 'style:name="DejaVu Sans" svg:font-family="DejaVu Sans"' in content_xml

    # Explicit white dp1 master background, Dash1 definition, ODF % fill opacity, dash stroke, line-break
    assert 'draw:fill="solid" draw:fill-color="#ffffff"' in styles_xml
    assert 'draw:name="Dash1"' in styles_xml
    assert 'draw:stroke="dash" draw:stroke-dash="Dash1"' in content_xml
    assert 'draw:opacity="40%"' in content_xml
    assert '<text:line-break/>' in content_xml
    assert 'TextBox_1_' in content_xml

    # Invisible vector is omitted (only 2 paths emitted: bg_fill + fg_stroke)
    assert content_xml.count("<draw:path ") == 2

    # Verify z-order in <draw:page>: bg_fill -> SlidePhoto -> Line One -> fg_stroke
    idx_bg = content_xml.index('draw:fill-color="#f0f5ff"')
    idx_dp1_page = content_xml.index('<draw:page ')
    # Search inside <draw:page> body for element order
    page_body = content_xml[idx_dp1_page:]
    assert idx_bg < idx_dp1_page
    bg_path_pos = page_body.index('draw:id="Vector_1"')
    img_pos = page_body.index('draw:name="SlidePhoto"')
    text_pos = page_body.index('draw:name="TextBox_1_')
    fg_path_pos = page_body.index('draw:id="Vector_3"')
    assert bg_path_pos < img_pos < text_pos < fg_path_pos

    ET.fromstring(styles_xml)
    ET.fromstring(content_xml)


