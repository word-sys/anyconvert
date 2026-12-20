"""Comprehensive visual alignment & regression tests for PPTX and ODP emitters (Phase 12)."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile

import pytest

from anyconvert.api import convert_bytes
from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.emitters.base import ConversionMode, pt_to_cm, pt_to_emu
from anyconvert.emitters.odp import (
    OdpEmitter,
    build_odp_master_page_xml,
    build_odp_page_layout_xml,
    build_odp_slide_layouts,
    compute_odp_page_orientation,
    format_odf_cm,
    render_vector_path_odp,
    svg_path_to_odf_viewbox,
)
from anyconvert.emitters.pptx import (
    PPTX_MAX_SLIDE_EMU,
    PPTX_MIN_SLIDE_EMU,
    PptxEmitter,
    SlideTransform,
    classify_slide_orientation,
    classify_vector_block,
    compute_slide_dimensions,
    compute_slide_transform,
    infer_sld_sz_type,
    is_foreground_annotation,
    parse_svg_path_commands,
    render_vector_shape,
    svg_path_to_pptx_drawingml,
    transform_svg_path,
)
from anyconvert.emitters.pptx.shapes import compute_path_bounds
from anyconvert.exceptions import SerializationError
from anyconvert.ir.model import (
    Alignment,
    BlockNode,
    Border,
    DocumentIR,
    DocumentPage,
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
    MEDIA_TYPE_IMAGE_GIF,
    MEDIA_TYPE_IMAGE_JPEG,
    MEDIA_TYPE_IMAGE_PNG,
    MEDIA_TYPE_IMAGE_SVG,
    MEDIA_TYPE_IMAGE_TIFF,
    MEDIA_TYPE_IMAGE_WEBP,
    MIMETYPE_ODP,
    MIMETYPE_PART_NAME,
    ODFPackage,
)
from anyconvert.packaging.opc import OPCPackage
from anyconvert.utils.png import encode_gray_png, encode_rgb_png
from tests.test_api_cli_e2e import build_synthetic_multipage_pdf
from tests.test_jpx import _build_synthetic_jp2_file

_NS_P = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main"}
_NS_A = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
_NS_R = {"r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
_NS_PPTX = {**_NS_P, **_NS_A, **_NS_R}

_NS_ODF = {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
    "fo": "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0",
    "svg": "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0",
    "xlink": "http://www.w3.org/1999/xlink",
    "presentation": "urn:oasis:names:tc:opendocument:xmlns:presentation:1.0",
}

# Minimal valid magic headers for heterogeneous multi-image tests
_JPEG_SAMPLE = b"\xFF\xD8\xFF\xE0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xFF\xD9"
_GIF_SAMPLE = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xFF\xFF\xFF\x2C\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x44\x01\x00;"
_TIFF_SAMPLE = b"II*\x00\x08\x00\x00\x00\x00\x00\x00\x00\x00\x00"
_SVG_SAMPLE = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'
_WEBP_SAMPLE = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x00\x30\x01\x00\x9d\x01\x2a\x02\x00\x02\x00\x02\x00\x34\x25"


def _assert_all_xml_parts_well_formed(archive_bytes: bytes) -> list[str]:
    """Verify every XML part in a ZIP archive parses cleanly with ElementTree."""
    names: list[str] = []
    with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as zf:
        for name in zf.namelist():
            names.append(name)
            if name.endswith(".xml") or name.endswith(".rels"):
                ET.fromstring(zf.read(name))
    return names


# ==============================================================================
# Slide Dimensions, Orientation & Transform Regression Tests (PPTX & ODP)
# ==============================================================================


@pytest.mark.parametrize(
    ("width_pt", "height_pt", "expected_orient", "expected_type"),
    [
        (595.28, 841.89, "portrait", "custom"),      # A4 portrait
        (612.0, 792.0, "portrait", "custom"),        # US Letter portrait
        (360.0, 800.0, "portrait", "custom"),        # Vertical mobile deck
        (720.0, 540.0, "landscape", "screen4x3"),    # Standard 4:3
        (960.0, 540.0, "landscape", "screen16x9"),   # Widescreen 16:9 (13.333 in)
        (720.0, 405.0, "landscape", "screen16x9"),   # Widescreen 16:9 (10 in)
        (720.0, 450.0, "landscape", "screen16x10"),  # Widescreen 16:10
        (600.0, 600.0, "square", "custom"),          # Square slide
        (1440.0, 360.0, "landscape", "custom"),      # Custom ultra-wide banner
    ],
)
def test_slide_dimensions_orientations_pptx_and_odp(
    width_pt: float,
    height_pt: float,
    expected_orient: str,
    expected_type: str,
) -> None:
    """Verify vertical, horizontal, square, and custom dimensions match PDF exactly."""
    page = DocumentPage(
        page_number=1,
        width=width_pt,
        height=height_pt,
        blocks=[
            Paragraph(
                runs=[TextRun("Slide Title", "Helvetica", 18.0, Color.black())],
                bbox=BoundingBox(20.0, 20.0, max(40.0, width_pt - 20.0), 60.0),
            )
        ],
    )
    doc = DocumentIR(pages=[page])

    # PPTX verification
    dims = compute_slide_dimensions([page])
    assert dims.orientation == expected_orient
    assert dims.sld_sz_type == expected_type
    assert dims.width_emu == pt_to_emu(width_pt)
    assert dims.height_emu == pt_to_emu(height_pt)
    assert dims.aspect_ratio == pytest.approx(width_pt / height_pt, rel=1e-4)

    pptx_bytes = PptxEmitter().emit(doc)
    _assert_all_xml_parts_well_formed(pptx_bytes)
    pkg_pptx = OPCPackage.parse(pptx_bytes)
    pres_root = ET.fromstring(pkg_pptx.get_part("ppt/presentation.xml").content)
    sld_sz = pres_root.find("p:sldSz", _NS_PPTX)
    assert sld_sz is not None
    assert int(sld_sz.attrib["cx"]) == pt_to_emu(width_pt)
    assert int(sld_sz.attrib["cy"]) == pt_to_emu(height_pt)
    assert sld_sz.attrib["type"] == expected_type

    # ODP verification
    odp_orient = "portrait" if expected_orient == "portrait" else "landscape"
    assert compute_odp_page_orientation(width_pt, height_pt) == odp_orient
    layouts, masters = build_odp_slide_layouts([page])
    assert len(layouts) == 1
    assert masters == ["Default"]
    assert layouts[0].width_cm == pytest.approx(pt_to_cm(width_pt), rel=1e-3)
    assert layouts[0].height_cm == pytest.approx(pt_to_cm(height_pt), rel=1e-3)

    odp_bytes = OdpEmitter().emit(doc)
    _assert_all_xml_parts_well_formed(odp_bytes)
    pkg_odp = ODFPackage.parse(odp_bytes)
    styles_root = ET.fromstring(pkg_odp.get_part("styles.xml").content)
    pl_props = styles_root.find(".//style:page-layout-properties", _NS_ODF)
    assert pl_props is not None
    assert pl_props.attrib[f"{{{_NS_ODF['fo']}}}page-width"] == format_odf_cm(width_pt)
    assert pl_props.attrib[f"{{{_NS_ODF['fo']}}}page-height"] == format_odf_cm(height_pt)
    assert pl_props.attrib[f"{{{_NS_ODF['style']}}}print-orientation"] == odp_orient


def test_pptx_slide_dimension_clamping_and_empty_defaults() -> None:
    """Verify PPTX clamps extreme slide sizes to [1 in, 56 in] and handles empty pages list."""
    default_dims = compute_slide_dimensions([])
    assert default_dims.width_pt == 720.0
    assert default_dims.height_pt == 540.0
    assert default_dims.sld_sz_type == "screen4x3"
    assert classify_slide_orientation(500.0, 500.0) == "square"
    assert infer_sld_sz_type(500.0, 500.0, "square") == "custom"

    # Tiny page below 1 inch (72 pt) scales up preserving aspect ratio
    tiny_page = DocumentPage(page_number=1, width=36.0, height=54.0, blocks=[])
    tiny_dims = compute_slide_dimensions([tiny_page])
    assert tiny_dims.width_emu == PPTX_MIN_SLIDE_EMU
    assert tiny_dims.height_pt == pytest.approx(108.0, rel=1e-4)
    assert tiny_dims.orientation == "portrait"

    # Giant page above 56 inches (4032 pt) scales down preserving aspect ratio
    giant_page = DocumentPage(page_number=1, width=5000.0, height=2500.0, blocks=[])
    giant_dims = compute_slide_dimensions([giant_page])
    assert giant_dims.width_emu == PPTX_MAX_SLIDE_EMU
    assert giant_dims.height_pt == pytest.approx(2016.0, rel=1e-4)
    assert giant_dims.orientation == "landscape"

    # Extreme aspect ratio where uniform scale-up exceeds max bound
    ribbon_page = DocumentPage(page_number=1, width=10.0, height=1000.0, blocks=[])
    ribbon_dims = compute_slide_dimensions([ribbon_page])
    assert ribbon_dims.width_emu >= PPTX_MIN_SLIDE_EMU
    assert ribbon_dims.height_emu <= PPTX_MAX_SLIDE_EMU

    # Empty DocumentIR raises SerializationError for both emitters
    empty_doc = DocumentIR(pages=[])
    with pytest.raises(SerializationError):
        PptxEmitter().emit(empty_doc)
    with pytest.raises(SerializationError):
        OdpEmitter().emit(empty_doc)


def test_mixed_orientation_deck_transform_and_master_pages() -> None:
    """Verify mixed portrait/landscape decks preserve geometry in both PPTX and ODP."""
    p1 = DocumentPage(
        page_number=1,
        width=612.0,
        height=792.0,
        blocks=[
            Paragraph(
                runs=[TextRun("Portrait Cover", "Calibri", 22.0, Color(10, 20, 60), is_bold=True)],
                bbox=BoundingBox(72.0, 72.0, 540.0, 120.0),
                alignment=Alignment.CENTER,
            )
        ],
    )
    p2 = DocumentPage(
        page_number=2,
        width=960.0,
        height=540.0,
        blocks=[
            VectorBlock(
                svg_path="M 100 100 L 400 100 L 400 300 Z",
                bbox=BoundingBox(100.0, 100.0, 400.0, 300.0),
                fill_color=Color(30, 120, 200, 1.0),
                stroke_color=Color(10, 40, 90, 1.0),
                stroke_width=2.0,
            ),
            Paragraph(
                runs=[TextRun("Wide Slide Content", "Arial", 16.0, Color.black())],
                bbox=BoundingBox(100.0, 340.0, 860.0, 390.0),
            ),
        ],
    )
    p3 = DocumentPage(
        page_number=3,
        width=612.0,
        height=792.0,
        blocks=[
            Paragraph(
                runs=[TextRun("Back to Portrait", "Calibri", 18.0, Color.black())],
                bbox=BoundingBox(72.0, 72.0, 540.0, 110.0),
            )
        ],
    )
    doc = DocumentIR(pages=[p1, p2, p3], metadata={"Title": "Mixed Deck", "Author": "anyconvert"})

    # PPTX uses first page dimensions with aspect-preserving SlideTransform for p2
    dims = compute_slide_dimensions(doc.pages)
    tf1 = compute_slide_transform(p1, dims)
    tf2 = compute_slide_transform(p2, dims)
    assert tf1.is_identity
    assert not tf2.is_identity
    assert tf2.scale == pytest.approx(612.0 / 960.0, rel=1e-4)
    assert tf2.offset_x_pt == pytest.approx(0.0, abs=1e-4)
    assert tf2.offset_y_pt == pytest.approx((792.0 - 540.0 * tf2.scale) * 0.5, rel=1e-4)

    pptx_bytes = PptxEmitter().emit(doc)
    pkg_pptx = OPCPackage.parse(pptx_bytes)
    slide2_root = ET.fromstring(pkg_pptx.get_part("ppt/slides/slide2.xml").content)
    off = slide2_root.find(".//p:sp/p:spPr/a:xfrm/a:off", _NS_PPTX)
    assert off is not None
    expected_vec_bbox = tf2.map_bbox(BoundingBox(100.0, 100.0, 400.0, 300.0))
    assert int(off.attrib["x"]) == pt_to_emu(expected_vec_bbox.x0)
    assert int(off.attrib["y"]) == pt_to_emu(expected_vec_bbox.y0)

    # Verify placeholder-free master and blank layout
    master_xml = pkg_pptx.get_part("ppt/slideMasters/slideMaster1.xml").content.decode("utf-8")
    layout_xml = pkg_pptx.get_part("ppt/slideLayouts/slideLayout1.xml").content.decode("utf-8")
    assert "<p:ph " not in master_xml
    assert "<p:ph " not in layout_xml
    assert 'type="blank" preserve="1" showMasterSp="0"' in layout_xml

    # ODP creates two distinct master pages (Default for p1/p3, MasterPage2 for p2)
    odp_bytes = OdpEmitter().emit(doc)
    pkg_odp = ODFPackage.parse(odp_bytes)
    assert pkg_odp.mimetype == MIMETYPE_ODP
    styles_root = ET.fromstring(pkg_odp.get_part("styles.xml").content)
    content_root = ET.fromstring(pkg_odp.get_part("content.xml").content)

    masters = styles_root.findall(".//style:master-page", _NS_ODF)
    assert len(masters) == 2
    pages = content_root.findall(".//draw:page", _NS_ODF)
    assert [el.attrib[f"{{{_NS_ODF['draw']}}}master-page-name"] for el in pages] == [
        "Default",
        "MasterPage2",
        "Default",
    ]


# ==============================================================================
# Vector Artwork, SVG Path Coverage & Z-Order Regression Tests
# ==============================================================================


def test_vector_path_commands_classification_and_edge_cases() -> None:
    """Verify full SVG path parsing, bounds fallback, classification, and arrow endings."""
    compact_path = "M10,20l15,0h10v15c0,5-5,10-10,10q-5,0-5-5z"
    cmds = parse_svg_path_commands(compact_path)
    assert [op for op, _ in cmds] == ["M", "L", "L", "L", "C", "Q", "Z"]

    # Implicit polyline continuation after relative m, plus invalid/empty path guards
    poly_cmds = parse_svg_path_commands("m 5 5 10 0 0 10 Z")
    assert [op for op, _ in poly_cmds] == ["M", "L", "L", "Z"]
    assert parse_svg_path_commands("") == []
    assert parse_svg_path_commands("10 20 30") == []
    assert compute_path_bounds([]) is None
    assert transform_svg_path("   ", scale=2.0) == "   "
    assert svg_path_to_pptx_drawingml("") == ""
    assert svg_path_to_odf_viewbox("", BoundingBox(0, 0, 10, 10)) is None

    # Classification checks across all 5 categories
    highlighter = VectorBlock(
        svg_path="M 10 10 H 100 V 24 H 10 Z",
        bbox=BoundingBox(10, 10, 100, 24),
        fill_color=Color(255, 255, 0, 1.0),
        fill_alpha=0.35,
    )
    underline = VectorBlock(
        svg_path="M 20 50 L 120 50",
        bbox=BoundingBox(20, 50, 120, 50.5),
        stroke_color=Color(200, 0, 0, 1.0),
        stroke_width=1.0,
    )
    diagonal = VectorBlock(
        svg_path="M 10 10 L 80 90",
        bbox=BoundingBox(10, 10, 80, 90),
        stroke_color=Color(0, 0, 255, 1.0),
        stroke_width=2.0,
    )
    pen_curve = VectorBlock(
        svg_path="M 0 0 C 10 20 30 20 40 0 Q 50 -10 60 0",
        bbox=BoundingBox(0, -10, 60, 20),
        stroke_color=Color(0, 128, 0, 1.0),
        stroke_width=2.0,
        line_cap=2,
        line_join=1,
        dash_array=[3.0],
    )
    closed_box = VectorBlock(
        svg_path="M 0 0 L 50 0 L 50 50 L 0 50 Z",
        bbox=BoundingBox(0, 0, 50, 50),
        fill_color=Color(20, 40, 80, 1.0),
        stroke_color=Color(0, 0, 0, 1.0),
        stroke_width=1.0,
        line_cap=1,
        line_join=2,
    )

    assert classify_vector_block(highlighter) == "highlighter"
    assert classify_vector_block(underline) == "underline"
    assert classify_vector_block(diagonal) == "line"
    assert classify_vector_block(pen_curve) == "pen_stroke"
    assert classify_vector_block(closed_box) == "closed_shape"
    assert is_foreground_annotation(highlighter)
    assert is_foreground_annotation(underline)
    assert is_foreground_annotation(diagonal)
    assert is_foreground_annotation(pen_curve)
    assert not is_foreground_annotation(closed_box)

    # Invisible vector returns "" in both renderers
    invisible = VectorBlock(svg_path="M 0 0 L 20 20", bbox=BoundingBox(0, 0, 20, 20))
    assert render_vector_shape(invisible, shape_id=2) == ""
    odp_styles: list[str] = []
    assert render_vector_path_odp(invisible, odp_styles, shape_id=2) == ""
    assert odp_styles == []

    # Empty or commandless SVG paths return "" in both renderers
    empty_path_vec = VectorBlock(
        svg_path="",
        bbox=BoundingBox(0, 0, 20, 20),
        stroke_color=Color(0, 0, 0, 1.0),
        stroke_width=1.0,
    )
    bad_path_vec = VectorBlock(
        svg_path="10 20",
        bbox=BoundingBox(0, 0, 20, 20),
        stroke_color=Color(0, 0, 0, 1.0),
        stroke_width=1.0,
    )
    assert render_vector_shape(empty_path_vec, shape_id=3) == ""
    assert render_vector_shape(bad_path_vec, shape_id=3) == ""
    assert render_vector_path_odp(empty_path_vec, odp_styles, shape_id=3) == ""
    assert render_vector_path_odp(bad_path_vec, odp_styles, shape_id=3) == ""
    assert odp_styles == []

    # Truncated SVG commands stop parsing cleanly without raising
    assert parse_svg_path_commands("M 10") == []
    assert parse_svg_path_commands("M 0 0 L 10") == [("M", (0.0, 0.0))]
    assert parse_svg_path_commands("M 0 0 H") == [("M", (0.0, 0.0))]
    assert parse_svg_path_commands("M 0 0 V") == [("M", (0.0, 0.0))]
    assert parse_svg_path_commands("M 0 0 C 1 2 3") == [("M", (0.0, 0.0))]
    assert parse_svg_path_commands("M 0 0 Q 1 2") == [("M", (0.0, 0.0))]
    assert parse_svg_path_commands("M 0 0 X 5") == [("M", (0.0, 0.0))]

    # Zero-size bbox falls back to path bounds; degenerate bbox+point falls back to slide dimensions
    zero_bbox_vec = VectorBlock(
        svg_path="M 20 30 Q 50 10 80 30",
        bbox=BoundingBox(0.0, 0.0, 0.0, 0.0),
        stroke_color=Color(0, 0, 0, 1.0),
        stroke_width=2.0,
        stroke_alpha=0.5,
        dash_array=[5.0],
        line_join=0,
        miter_limit=8.0,
    )
    pptx_sp = render_vector_shape(
        zero_bbox_vec,
        shape_id=5,
        head_end="oval",
        tail_end="triangle",
        shape_name="ArrowCurve",
    )
    assert 'name="ArrowCurve"' in pptx_sp
    assert "<a:quadBezTo>" in pptx_sp
    assert '<a:headEnd type="oval"' in pptx_sp
    assert '<a:tailEnd type="triangle"' in pptx_sp
    assert "<a:custDash>" in pptx_sp

    odp_sp = render_vector_path_odp(zero_bbox_vec, odp_styles, shape_id=5)
    assert 'draw:stroke="dash" draw:stroke-dash="Dash1"' in odp_styles[0]
    assert 'svg:stroke-opacity="0.50"' in odp_styles[0]
    assert 'svg:stroke-miterlimit="8.0"' in odp_styles[0]
    assert 'Q ' in odp_sp
    assert f'svg:x="{format_odf_cm(20.0)}"' in odp_sp

    # Degenerate zero-bounds vector falls back to slide width/height in both ODP and PPTX
    fallback_res = svg_path_to_odf_viewbox("Z", BoundingBox(0, 0, 0, 0), slide_width=720.0, slide_height=540.0)
    assert fallback_res is not None
    assert fallback_res[2] == 720.0
    assert fallback_res[3] == 540.0
    z_only_vec = VectorBlock(
        svg_path="Z",
        bbox=BoundingBox(0, 0, 0, 0),
        stroke_color=Color(0, 0, 0, 1.0),
        stroke_width=1.0,
    )
    z_pptx = render_vector_shape(z_only_vec, shape_id=9, slide_width=720.0, slide_height=540.0)
    assert f'cx="{pt_to_emu(720.0)}" cy="{pt_to_emu(540.0)}"' in z_pptx

    # Render closed_box and pen_curve for cap/join coverage in both PPTX & ODP
    assert 'cap="rnd"' in render_vector_shape(closed_box, shape_id=6)
    assert "<a:bevel/>" in render_vector_shape(closed_box, shape_id=6)
    assert 'cap="sq"' in render_vector_shape(pen_curve, shape_id=7)
    assert "<a:round/>" in render_vector_shape(pen_curve, shape_id=7)
    render_vector_path_odp(closed_box, odp_styles, shape_id=6)
    render_vector_path_odp(pen_curve, odp_styles, shape_id=7)
    assert 'svg:stroke-linejoin="bevel"' in odp_styles[1]
    assert 'svg:stroke-linecap="square"' in odp_styles[2]
    assert 'svg:stroke-linejoin="round"' in odp_styles[2]

    # Verify helper XML builder formatting
    layout_xml = build_odp_page_layout_xml(build_odp_slide_layouts([DocumentPage(1, 720.0, 540.0)])[0][0])
    master_xml = build_odp_master_page_xml(build_odp_slide_layouts([DocumentPage(1, 720.0, 540.0)])[0][0])
    assert 'fo:page-width="25.400cm"' in layout_xml
    assert 'draw:style-name="dp1"' in master_xml


# ==============================================================================
# Multi-Image Slide & Table/Header/Footer Regression Tests (PPTX & ODP)
# ==============================================================================


def test_multi_image_heterogeneous_slides_pptx_and_odp() -> None:
    """Verify multi-image slides embed PNG, JPEG, GIF, TIFF, SVG, WebP, and JP2 cleanly."""
    png_rgb = encode_rgb_png(2, 2, b"\xFF\x00\x00\x00\xFF\x00\x00\x00\xFF\xFF\xFF\xFF")
    png_gray = encode_gray_png(2, 2, b"\x11\x44\x88\xCC")
    jp2_bytes = _build_synthetic_jp2_file(width=16, height=12)

    slide1_blocks: list[BlockNode] = [
        ImageBlock(image_bytes=png_rgb, format="png", bbox=BoundingBox(20, 20, 120, 100), alt_text="PNG"),
        ImageBlock(image_bytes=_JPEG_SAMPLE, format="jpeg", bbox=BoundingBox(140, 20, 240, 100), alt_text="JPEG"),
        ImageBlock(image_bytes=_GIF_SAMPLE, format="gif", bbox=BoundingBox(260, 20, 360, 100), alt_text="GIF"),
        ImageBlock(image_bytes=_TIFF_SAMPLE, format="tiff", bbox=BoundingBox(380, 20, 480, 100), alt_text="TIFF"),
    ]
    slide2_blocks: list[BlockNode] = [
        ImageBlock(image_bytes=_SVG_SAMPLE, format="svg", bbox=BoundingBox(20, 20, 120, 100), alt_text="SVG"),
        ImageBlock(image_bytes=_WEBP_SAMPLE, format="webp", bbox=BoundingBox(140, 20, 240, 100), alt_text="WEBP"),
        ImageBlock(image_bytes=jp2_bytes, format="jp2", bbox=BoundingBox(260, 20, 360, 100), alt_text="JP2"),
        ImageBlock(image_bytes=png_gray, format="png", bbox=BoundingBox(380, 20, 480, 100), alt_text="PNG2"),
    ]

    doc = DocumentIR(
        pages=[
            DocumentPage(page_number=1, width=720.0, height=540.0, blocks=slide1_blocks),
            DocumentPage(page_number=2, width=720.0, height=540.0, blocks=slide2_blocks),
        ]
    )

    # PPTX multi-image verification
    pptx_bytes = PptxEmitter().emit(doc)
    _assert_all_xml_parts_well_formed(pptx_bytes)
    pkg_pptx = OPCPackage.parse(pptx_bytes)
    expected_pptx_media = [
        "ppt/media/image1.png",
        "ppt/media/image2.jpeg",
        "ppt/media/image3.gif",
        "ppt/media/image4.tiff",
        "ppt/media/image5.svg",
        "ppt/media/image6.webp",
        "ppt/media/image7.png",  # JP2 transcoded to PNG
        "ppt/media/image8.png",
    ]
    for part_path in expected_pptx_media:
        assert pkg_pptx.has_part(part_path), f"Missing PPTX media part: {part_path}"
    assert pkg_pptx.get_part("ppt/media/image7.png").content.startswith(b"\x89PNG")

    s1_root = ET.fromstring(pkg_pptx.get_part("ppt/slides/slide1.xml").content)
    s2_root = ET.fromstring(pkg_pptx.get_part("ppt/slides/slide2.xml").content)
    assert len(s1_root.findall(".//p:pic", _NS_PPTX)) == 4
    assert len(s2_root.findall(".//p:pic", _NS_PPTX)) == 4

    # ODP multi-image verification
    odp_bytes = OdpEmitter().emit(doc)
    _assert_all_xml_parts_well_formed(odp_bytes)
    pkg_odp = ODFPackage.parse(odp_bytes)
    with zipfile.ZipFile(io.BytesIO(odp_bytes), "r") as zf:
        assert zf.filelist[0].filename == MIMETYPE_PART_NAME
        assert zf.filelist[0].compress_type == zipfile.ZIP_STORED
        assert zf.filelist[0].header_offset == 0

    expected_odp_media = {
        "Pictures/image1.png": MEDIA_TYPE_IMAGE_PNG,
        "Pictures/image2.jpeg": MEDIA_TYPE_IMAGE_JPEG,
        "Pictures/image3.gif": MEDIA_TYPE_IMAGE_GIF,
        "Pictures/image4.tiff": MEDIA_TYPE_IMAGE_TIFF,
        "Pictures/image5.svg": MEDIA_TYPE_IMAGE_SVG,
        "Pictures/image6.webp": MEDIA_TYPE_IMAGE_WEBP,
        "Pictures/image7.png": MEDIA_TYPE_IMAGE_PNG,  # JP2 transcoded to PNG
        "Pictures/image8.png": MEDIA_TYPE_IMAGE_PNG,
    }
    for part_path, mime in expected_odp_media.items():
        assert pkg_odp.has_part(part_path), f"Missing ODP media part: {part_path}"
        assert pkg_odp.get_part(part_path).media_type == mime
    assert pkg_odp.get_part("Pictures/image7.png").content.startswith(b"\x89PNG")


def test_full_slide_content_headers_footers_tables_and_zorder() -> None:
    """Verify rich slide content (alignments, empty runs, headers/footers, spanned tables, z-order)."""
    png_data = encode_gray_png(2, 2, b"\x00\xFF\x00\xFF")
    header_p = Paragraph(
        runs=[TextRun("Deck Header", "Helvetica", 10.0, Color(100, 100, 100))],
        bbox=BoundingBox(36, 12, 684, 30),
        alignment=Alignment.RIGHT,
    )
    footer_p = Paragraph(
        runs=[TextRun("Confidential", "Helvetica", 9.0, Color(120, 120, 120))],
        bbox=BoundingBox(36, 510, 684, 528),
        alignment=Alignment.LEFT,
    )
    empty_p = Paragraph(runs=[], bbox=BoundingBox(36, 40, 200, 56))
    styled_p = Paragraph(
        runs=[
            TextRun(
                "BoldItalicStrike\nSecondLine",
                "Liberation Sans",
                14.0,
                Color(20, 40, 80),
                is_bold=True,
                is_italic=True,
                is_underline=True,
                is_strikethrough=True,
            )
        ],
        bbox=BoundingBox(36, 60, 400, 100),
        alignment=Alignment.JUSTIFIED,
    )
    tbl = Table(
        rows=[
            TableRow(
                cells=[
                    TableCell(
                        content=[Paragraph(runs=[TextRun("Merged", "Liberation Sans", 11.0, Color.black())])],
                        col_span=2,
                        background_color=Color(230, 235, 245, 1.0),
                        borders={"top": Border(), "bottom": Border()},
                    ),
                ],
                height=24.0,
                is_header=True,
            ),
            TableRow(
                cells=[
                    TableCell(
                        content=[],
                        row_span=2,
                    ),
                    TableCell(
                        content=[Paragraph(runs=[TextRun("Val", "Liberation Sans", 11.0, Color.black())])],
                    ),
                ],
                height=20.0,
            ),
            TableRow(
                cells=[
                    TableCell(content=[Paragraph(runs=[TextRun("Val2", "Liberation Sans", 11.0, Color.black())])]),
                ],
                height=0.0,
            ),
        ],
        col_widths=[120.0, 140.0],
        bbox=BoundingBox(36, 120, 296, 200),
    )
    bg_card = VectorBlock(
        svg_path="M 20 50 L 600 50 L 600 300 L 20 300 Z",
        bbox=BoundingBox(20, 50, 600, 300),
        fill_color=Color(245, 248, 255, 1.0),
        stroke_color=Color(180, 195, 220, 1.0),
        stroke_width=1.0,
    )
    fg_pen = VectorBlock(
        svg_path="M 40 70 Q 120 40 200 70",
        bbox=BoundingBox(40, 40, 200, 70),
        stroke_color=Color(220, 30, 30, 1.0),
        stroke_width=2.5,
    )
    img = ImageBlock(
        png_bytes=png_data,
        bbox=BoundingBox(420, 120, 580, 260),
        alt_text="Diagram",
    )

    # Deliberately scramble input order to prove 4-layer z-order sorting
    page = DocumentPage(
        page_number=1,
        width=720.0,
        height=540.0,
        header=PageHeaderFooter(content=[header_p]),
        footer=PageHeaderFooter(content=[footer_p]),
        blocks=[fg_pen, tbl, styled_p, empty_p, img, bg_card],
    )
    doc = DocumentIR(pages=[page])

    # PPTX checks
    pptx_bytes = PptxEmitter().emit(doc)
    pkg_pptx = OPCPackage.parse(pptx_bytes)
    s1_xml = pkg_pptx.get_part("ppt/slides/slide1.xml").content.decode("utf-8")
    assert 'algn="just"' in s1_xml
    assert 'algn="r"' in s1_xml
    assert 'b="1" i="1" u="sng" strike="sngStrike"' in s1_xml
    assert 'gridSpan="2"' in s1_xml
    assert 'rowSpan="2"' in s1_xml
    assert "Deck Header" in s1_xml
    assert "Confidential" in s1_xml

    s1_root = ET.fromstring(s1_xml)
    sp_tree = s1_root.find(".//p:spTree", _NS_PPTX)
    assert sp_tree is not None
    child_tags = [el.tag.split("}")[-1] for el in list(sp_tree)[2:]]
    # bg_card (sp), img (pic), header (sp), tbl (graphicFrame), styled_p (sp), empty_p (sp), footer (sp), fg_pen (sp)
    assert child_tags[0] == "sp"
    assert child_tags[1] == "pic"
    assert "graphicFrame" in child_tags[2:-1]
    assert child_tags[-1] == "sp"

    # ODP checks
    odp_bytes = OdpEmitter().emit(doc)
    pkg_odp = ODFPackage.parse(odp_bytes)
    c_xml = pkg_odp.get_part("content.xml").content.decode("utf-8")
    s_xml = pkg_odp.get_part("styles.xml").content.decode("utf-8")
    assert 'style:name="Liberation Sans"' in s_xml
    assert 'style:name="Liberation Sans"' in c_xml
    assert "<text:line-break/>" in c_xml
    assert 'table:number-columns-spanned="2"' in c_xml
    assert "<table:covered-table-cell/>" in c_xml
    assert 'table:number-rows-spanned="2"' in c_xml
    assert "Deck Header" in c_xml
    assert "Confidential" in c_xml
    assert 'fo:text-align="justify"' in c_xml


def test_end_to_end_pdf_to_pptx_and_odp_api() -> None:
    """Verify end-to-end synthetic multi-page PDF conversion via convert_bytes to PPTX and ODP."""
    pdf_bytes = build_synthetic_multipage_pdf()

    for mode in (ConversionMode.FLOW, ConversionMode.CANVAS):
        pptx_bytes = convert_bytes(pdf_bytes, output_format="pptx", mode=mode)
        odp_bytes = convert_bytes(pdf_bytes, output_format="odp", mode=mode)

        pptx_names = _assert_all_xml_parts_well_formed(pptx_bytes)
        odp_names = _assert_all_xml_parts_well_formed(odp_bytes)

        assert "ppt/presentation.xml" in pptx_names
        assert "ppt/slideMasters/slideMaster1.xml" in pptx_names
        assert "ppt/slideLayouts/slideLayout1.xml" in pptx_names
        assert "content.xml" in odp_names
        assert "styles.xml" in odp_names
        assert MIMETYPE_PART_NAME in odp_names
