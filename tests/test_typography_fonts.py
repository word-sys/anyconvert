"""Tests for metric-compatible font fallback mapping, AltName tables, and tracking adjustments."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from typing import List

from anyconvert.api import ConversionMode, convert_bytes
from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.emitters.docx import (
    DocxEmitter,
    METRIC_FONT_FALLBACKS,
    build_font_table_xml,
    build_odf_font_face_decls_xml,
    compute_run_tracking_adjustment,
    estimate_fallback_text_width_pt,
    resolve_font_fallback,
)
from anyconvert.emitters.odt import OdtEmitter
from anyconvert.ir.model import BlockNode, DocumentIR, DocumentPage, Paragraph, TextRun
from anyconvert.packaging.odf import ODFPackage
from anyconvert.packaging.opc import (
    CT_WORDPROCESSING_DOCUMENT,
    CT_WORDPROCESSING_FONTTABLE,
    OPCPackage,
    RT_FONTTABLE,
    RT_OFFICE_DOCUMENT,
)

_NS_W = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_NS_ODF = {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
    "svg": "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0",
    "fo": "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0",
}


def _build_aptos_calibri_pdf() -> bytes:
    """Create a synthetic PDF declaring /BaseFont /Aptos and /BaseFont /Calibri."""
    stream = (
        b"BT /F1 12 Tf 72 700 Td (Aptos heading text) Tj ET\n"
        b"BT /F2 11 Tf 72 670 Td (Calibri body paragraph) Tj ET\n"
    )
    objs: List[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << "
            b"/F1 << /Type /Font /Subtype /Type1 /BaseFont /Aptos >> "
            b"/F2 << /Type /Font /Subtype /Type1 /BaseFont /Calibri >> "
            b">> >> >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"endstream\nendobj\n"
        ),
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets: List[int] = [0]
    for obj in objs:
        offsets.append(out.tell())
        out.write(obj)
    xref_pos = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f\r\n".encode("ascii"))
    for off in offsets[1:]:
        out.write(f"{off:010d} 00000 n\r\n".encode("ascii"))
    trailer = f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    out.write(trailer.encode("ascii"))
    return out.getvalue()


def test_metric_compatible_font_fallback_resolution() -> None:
    assert "aptos" in METRIC_FONT_FALLBACKS
    assert "calibri" in METRIC_FONT_FALLBACKS
    assert "cambria" in METRIC_FONT_FALLBACKS
    assert "arial" in METRIC_FONT_FALLBACKS

    aptos = resolve_font_fallback("Aptos")
    assert aptos.alt_name == "Liberation Sans"
    assert "Inter" in aptos.odf_fallbacks
    assert aptos.family == "swiss"
    assert aptos.pitch == "variable"

    calibri = resolve_font_fallback("ABCDEF+Calibri-Bold")
    assert calibri.alt_name == "Carlito"
    assert calibri.canonical_name == "Calibri"

    cambria = resolve_font_fallback("Cambria-Italic")
    assert cambria.alt_name == "Caladea"
    assert cambria.family == "roman"

    arial = resolve_font_fallback("ArialMT")
    assert arial.alt_name == "Liberation Sans"

    courier = resolve_font_fallback("CourierNewPSMT")
    assert courier.alt_name == "Liberation Mono"
    assert courier.family == "modern"
    assert courier.pitch == "fixed"

    consolas = resolve_font_fallback("Aptos Mono")
    assert consolas.alt_name == "Liberation Mono"
    assert consolas.pitch == "fixed"

    symbol = resolve_font_fallback("Symbol")
    assert symbol.charset == "02"
    assert symbol.family == "auto"

    # Unknown font heuristics
    assert resolve_font_fallback("CustomCodeMono").pitch == "fixed"
    assert resolve_font_fallback("CustomSerifDisplay").family == "roman"
    assert resolve_font_fallback("TotallyUnknownBrand").family == "swiss"

    # Width estimator covers empty, bold, wide, narrow, and CJK characters
    assert estimate_fallback_text_width_pt("", 12.0, aptos) == 0.0
    w_reg = estimate_fallback_text_width_pt("MWil 中文", 12.0, aptos, is_bold=False)
    w_bold = estimate_fallback_text_width_pt("MWil 中文", 12.0, aptos, is_bold=True)
    assert w_bold > w_reg > 0.0


def test_opc_register_font_table_and_docx_font_table_xsd_order() -> None:
    # Direct OPCPackage.register_font_table() verification
    pkg = OPCPackage()
    pkg.add_package_relationship(RT_OFFICE_DOCUMENT, "word/document.xml")
    doc_part = pkg.add_part("word/document.xml", b"<w:document/>", content_type=CT_WORDPROCESSING_DOCUMENT)
    ft_part = pkg.register_font_table(build_font_table_xml(["Aptos", "Carlito", "Symbol"]))
    assert ft_part.content_type == CT_WORDPROCESSING_FONTTABLE
    assert any(r.rel_type == RT_FONTTABLE and r.target == "fontTable.xml" for r in doc_part.relationships.values())
    pkg.validate_relationships()

    # Full DocxEmitter fontTable.xml verification
    fonts = ["Aptos", "Calibri", "Cambria", "Arial", "Courier New", "Liberation Sans"]
    blocks: List[BlockNode] = [
        Paragraph(runs=[TextRun(f"Sample {f}", f, 12.0, Color.black())])
        for f in fonts
    ]
    docx_bytes = DocxEmitter().emit(DocumentIR(pages=[DocumentPage(1, 612.0, 792.0, blocks=blocks)]))
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        ft_xml = zf.read("word/fontTable.xml").decode("utf-8")
    root = ET.fromstring(ft_xml)

    expected_alt = {
        "Aptos": "Liberation Sans",
        "Calibri": "Carlito",
        "Cambria": "Caladea",
        "Arial": "Liberation Sans",
        "Courier New": "Liberation Mono",
    }
    valid_order = ["altName", "panose1", "charset", "family", "pitch"]
    font_map = {el.attrib[f"{{{_NS_W['w']}}}name"]: el for el in root.findall("w:font", _NS_W)}

    for name, expected in expected_alt.items():
        el = font_map[name]
        tags = [c.tag.split("}")[-1] for c in list(el)]
        assert tags == valid_order
        alt_el = el.find("w:altName", _NS_W)
        assert alt_el is not None
        assert alt_el.attrib[f"{{{_NS_W['w']}}}val"] == expected

    # Liberation Sans matches its own alt_name so <w:altName> is omitted
    lib_sans_el = font_map["Liberation Sans"]
    assert lib_sans_el.find("w:altName", _NS_W) is None
    assert [c.tag.split("}")[-1] for c in list(lib_sans_el)] == ["panose1", "charset", "family", "pitch"]

    # Empty font list falls back to declaring Calibri
    default_ft = build_font_table_xml([])
    assert b'w:name="Calibri"' in default_ft


def test_docx_tracking_and_width_scale_micro_adjustments() -> None:
    # 1. Neutral run (no bbox, no tracking) emits neither <w:spacing> nor <w:w>
    neutral_run = TextRun("Hello World", "Calibri", 11.0, Color.black())
    assert compute_run_tracking_adjustment(neutral_run) == (0, None)

    # 2. Explicit tracking emits positive <w:spacing>
    tracked_run = TextRun("Tracked", "Calibri", 11.0, Color.black(), tracking=1.5)
    sp_dxa, w_pct = compute_run_tracking_adjustment(tracked_run)
    assert sp_dxa == 30
    assert w_pct is None

    # 3. Tight PDF bbox triggers negative <w:spacing> and horizontal <w:w> scaling in [85, 99]
    tight_run = TextRun(
        "Wide Aptos Fallback Line",
        "Aptos",
        12.0,
        Color(20, 40, 80),
        bbox=BoundingBox(72.0, 72.0, 190.0, 86.0),  # narrower than estimated fallback width
    )
    tight_sp, tight_w = compute_run_tracking_adjustment(tight_run)
    assert tight_sp < 0
    assert tight_w is not None and 85 <= tight_w <= 99

    doc = DocumentIR(
        pages=[
            DocumentPage(
                1,
                612.0,
                792.0,
                blocks=[Paragraph(runs=[neutral_run, tracked_run, tight_run])],
            )
        ]
    )
    docx_bytes = DocxEmitter().emit(doc)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")
    root = ET.fromstring(doc_xml)

    rprs = root.findall(".//w:rPr", _NS_W)
    assert len(rprs) == 3

    # Neutral run has no spacing or w
    neutral_tags = [c.tag.split("}")[-1] for c in list(rprs[0])]
    assert "spacing" not in neutral_tags
    assert "w" not in neutral_tags

    # Tracked run has spacing=30 before sz
    tracked_tags = [c.tag.split("}")[-1] for c in list(rprs[1])]
    assert tracked_tags.index("spacing") < tracked_tags.index("sz")

    # Tight run has color -> spacing -> w -> sz in strict CT_RPr order
    tight_tags = [c.tag.split("}")[-1] for c in list(rprs[2])]
    assert tight_tags.index("color") < tight_tags.index("spacing") < tight_tags.index("w") < tight_tags.index("sz")


def test_odt_font_face_decls_fallbacks_and_letter_spacing() -> None:
    assert build_odf_font_face_decls_xml([]) == ""

    tight_aptos = TextRun(
        "Tight Aptos Text Bound",
        "Aptos",
        12.0,
        Color.black(),
        bbox=BoundingBox(72.0, 72.0, 170.0, 86.0),
    )
    blocks: List[BlockNode] = [
        Paragraph(runs=[tight_aptos]),
        Paragraph(runs=[TextRun("Calibri text", "Calibri", 11.0, Color.black())]),
        Paragraph(runs=[TextRun("Cambria text", "Cambria", 11.0, Color.black())]),
        Paragraph(runs=[TextRun("Courier text", "Courier New", 10.0, Color.black())]),
    ]
    odt_bytes = OdtEmitter().emit(DocumentIR(pages=[DocumentPage(1, 612.0, 792.0, blocks=blocks)]))
    pkg = ODFPackage.parse(odt_bytes)

    content_xml = pkg.get_part("content.xml").content.decode("utf-8")
    styles_xml = pkg.get_part("styles.xml").content.decode("utf-8")

    # Both content.xml and styles.xml declare metric-compatible fallback chains
    for xml_str in (content_xml, styles_xml):
        root = ET.fromstring(xml_str)
        faces = {
            el.attrib[f"{{{_NS_ODF['style']}}}name"]: el
            for el in root.findall(".//office:font-face-decls/style:font-face", _NS_ODF)
        }
        assert "Aptos" in faces
        assert "Liberation Sans" in faces["Aptos"].attrib[f"{{{_NS_ODF['svg']}}}font-family"]
        assert "Inter" in faces["Aptos"].attrib[f"{{{_NS_ODF['svg']}}}font-family"]
        assert "Carlito" in faces["Calibri"].attrib[f"{{{_NS_ODF['svg']}}}font-family"]
        assert "Caladea" in faces["Cambria"].attrib[f"{{{_NS_ODF['svg']}}}font-family"]
        assert faces["Courier New"].attrib[f"{{{_NS_ODF['style']}}}font-pitch"] == "fixed"
        assert faces["Courier New"].attrib[f"{{{_NS_ODF['style']}}}font-family-generic"] == "modern"

    # Tight Aptos run receives negative fo:letter-spacing in content.xml
    assert 'fo:letter-spacing="-' in content_xml


def test_end_to_end_aptos_calibri_pdf_to_docx_and_odt() -> None:
    pdf_bytes = _build_aptos_calibri_pdf()

    # DOCX
    docx_bytes = convert_bytes(pdf_bytes, output_format="docx", mode=ConversionMode.FLOW)
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        ft_xml = zf.read("word/fontTable.xml").decode("utf-8")
    ft_root = ET.fromstring(ft_xml)
    font_alts = {}
    for el in ft_root.findall("w:font", _NS_W):
        name = el.attrib[f"{{{_NS_W['w']}}}name"]
        alt_el = el.find("w:altName", _NS_W)
        font_alts[name] = alt_el.attrib[f"{{{_NS_W['w']}}}val"] if alt_el is not None else None
    assert font_alts["Aptos"] == "Liberation Sans"
    assert font_alts["Calibri"] == "Carlito"

    # ODT
    odt_bytes = convert_bytes(pdf_bytes, output_format="odt", mode=ConversionMode.FLOW)
    pkg = ODFPackage.parse(odt_bytes)
    content_xml = pkg.get_part("content.xml").content.decode("utf-8")
    styles_xml = pkg.get_part("styles.xml").content.decode("utf-8")
    for xml_str in (content_xml, styles_xml):
        assert "Aptos" in xml_str and "Liberation Sans" in xml_str and "Inter" in xml_str
        assert "Calibri" in xml_str and "Carlito" in xml_str
