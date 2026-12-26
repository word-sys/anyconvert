"""Comprehensive tests for HTML5-to-DocumentIR parsing and universal HTML conversions."""

from __future__ import annotations

import base64
import pathlib

import pytest

from anyconvert.api import convert, convert_bytes, docx_to_document_ir, html_to_document_ir, list_converters
from anyconvert.cli import main
from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.common.reader import ByteReader
from anyconvert.converters import reset_default_registry
from anyconvert.emitters.base import ConversionMode
from anyconvert.emitters.html import HTMLEmitter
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
    VectorBlock,
)
from anyconvert.utils.png import encode_rgba_png


def _make_sample_png(width: int = 12, height: int = 8) -> bytes:
    rgba = bytes([40, 140, 220, 255]) * (width * height)
    return encode_rgba_png(width, height, rgba)


def _make_minimal_jpeg(width: int = 16, height: int = 10) -> bytes:
    sof0_payload = bytes([8, (height >> 8) & 0xFF, height & 0xFF, (width >> 8) & 0xFF, width & 0xFF, 1, 1, 0x11, 0])
    sof0_len = len(sof0_payload) + 2
    return b"\xFF\xD8\xFF\xC0" + sof0_len.to_bytes(2, "big") + sof0_payload + b"\xFF\xD9"


# ==============================================================================
# 1. Rich HTML5 DOM & Semantic Parsing Tests
# ==============================================================================


def test_html_metadata_headings_inline_styles_and_hidden_skips(tmp_path: pathlib.Path) -> None:
    png_bytes = _make_sample_png(12, 8)
    jpeg_bytes = _make_minimal_jpeg(20, 12)
    local_img = tmp_path / "logo.png"
    local_img.write_bytes(png_bytes)

    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    jpeg_b64 = base64.b64encode(jpeg_bytes).decode("ascii")

    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Annual Web Report</title>
  <meta name="author" content="Engineering Team">
  <meta name="description" content="HTML5 Conversion Summary">
  <meta name="keywords" content="html, docx, odt">
  <meta name="date" content="2026-12-26">
  <style>body {{ font-size: 12px; }}</style>
  <script>var ignored = true;</script>
</head>
<body>
  <noscript>Enable JS</noscript>
  <p style="display: none">Hidden Display</p>
  <div hidden>Hidden Attr</div>
  <h1>Heading One</h1>
  <h2>Heading Two</h2>
  <h3>Heading Three</h3>
  <h4>Heading Four</h4>
  <h5>Heading Five</h5>
  <h6>Heading Six</h6>
  <p style="text-align: center">
    Plain <strong>bold</strong> <b>btag</b> <em>italic</em> <i>itag</i>
    <u>under</u> <s>strike</s> <del>deleted</del> <code>x = 1</code>
    <a href="https://example.com">Link</a>
    <sup>2</sup><sub>n</sub>
    <q>Quote</q>
    <span style="color: #cc0000; font-family: 'Georgia', serif; font-size: 14pt">Styled</span>
    <font color="blue" face="Verdana" size="4">Legacy</font>
    &amp; &mdash; &#169; A&nbsp;B<br>Next line
  </p>
  <p>Implicit one<p>Implicit two
  <pre><code>def f():\n    return 42</code></pre>
  <blockquote>
    Outer quote
    <blockquote>Inner quote</blockquote>
  </blockquote>
  <dl>
    <dt>Term</dt>
    <dd>Definition</dd>
  </dl>
  <hr>
  <img src="data:image/png;base64,{png_b64}" alt="PNG Data URI" width="48" height="32">
  <img src="data:image/jpeg;base64,{jpeg_b64}" alt="JPEG Data URI">
  <img src="logo.png" alt="Local PNG">
  <img src="https://example.com/unreachable.png" alt="Remote">
  <svg width="100" height="40" viewbox="0 0 100 40" aria-label="Inline Vector">
    <rect x="0" y="0" width="100" height="40" fill="#123456" strokewidth="2"/>
  </svg>
  <!-- pagebreak -->
  <p>After comment break</p>
  <p style="page-break-before: always">After CSS break</p>
</body>
</html>"""

    doc_ir = html_to_document_ir(html, base_dir=tmp_path)

    # Metadata
    assert doc_ir.metadata["Title"] == "Annual Web Report"
    assert doc_ir.metadata["Author"] == "Engineering Team"
    assert doc_ir.metadata["Subject"] == "HTML5 Conversion Summary"
    assert doc_ir.metadata["Keywords"] == "html, docx, odt"
    assert doc_ir.metadata["CreationDate"] == "2026-12-26"

    # Pages (comment break + CSS page-break-before)
    assert len(doc_ir.pages) == 3

    p1_blocks = doc_ir.pages[0].blocks
    p1_paras = [b for b in p1_blocks if isinstance(b, Paragraph)]
    p1_vectors = [b for b in p1_blocks if isinstance(b, VectorBlock)]
    p1_images = [b for b in p1_blocks if isinstance(b, ImageBlock)]

    # Hidden/script/style/noscript omitted
    full_text = "\n".join(p.text for p in p1_paras)
    assert "ignored" not in full_text
    assert "Enable JS" not in full_text
    assert "Hidden Display" not in full_text
    assert "Hidden Attr" not in full_text

    # Headings H1-H6
    assert [p.heading_level for p in p1_paras[:6]] == [
        HeadingLevel.H1,
        HeadingLevel.H2,
        HeadingLevel.H3,
        HeadingLevel.H4,
        HeadingLevel.H5,
        HeadingLevel.H6,
    ]

    # Rich inline styling
    rich_p = p1_paras[6]
    assert rich_p.alignment == Alignment.CENTER
    run_map = {r.text.strip(): r for r in rich_p.runs if r.text.strip()}
    assert run_map["bold"].is_bold is True
    assert run_map["btag"].is_bold is True
    assert run_map["italic"].is_italic is True
    assert run_map["itag"].is_italic is True
    assert run_map["under"].is_underline is True
    assert run_map["strike"].is_strikethrough is True
    assert run_map["deleted"].is_strikethrough is True
    assert run_map["x = 1"].font_name == "Courier New"
    assert run_map["Link"].is_underline is True and run_map["Link"].color == Color(5, 99, 193)
    assert run_map["2"].baseline_offset > 0.0
    assert run_map["n"].baseline_offset < 0.0
    assert run_map["Styled"].color == Color(0xCC, 0x00, 0x00)
    assert run_map["Styled"].font_name == "Georgia"
    assert run_map["Styled"].font_size == pytest.approx(14.0, abs=0.1)
    assert run_map["Legacy"].color == Color(0, 0, 255)
    assert run_map["Legacy"].font_name == "Verdana"
    assert "&" in rich_p.text and "\u2014" in rich_p.text and "\u00a9" in rich_p.text
    assert "A\u00a0B\nNext line" in rich_p.text
    assert "\u201cQuote\u201d" in rich_p.text

    # Implicit unclosed <p>
    assert "Implicit one" in full_text and "Implicit two" in full_text

    # Preformatted code
    pre_p = next(p for p in p1_paras if "return 42" in p.text)
    assert pre_p.runs[0].font_name == "Courier New"
    assert "    return 42" in pre_p.text

    # Blockquotes (nested indent)
    outer_q = next(p for p in p1_paras if p.text == "Outer quote")
    inner_q = next(p for p in p1_paras if p.text == "Inner quote")
    assert outer_q.indent_left == pytest.approx(24.0)
    assert inner_q.indent_left == pytest.approx(48.0)
    assert outer_q.runs[0].is_italic is True

    # Definition list
    dt_p = next(p for p in p1_paras if p.text == "Term")
    dd_p = next(p for p in p1_paras if p.text == "Definition")
    assert dt_p.runs[0].is_bold is True
    assert dd_p.indent_left == pytest.approx(24.0)

    # Horizontal rule
    assert len(p1_vectors) == 1

    # Images: PNG data URI, JPEG data URI, local PNG, inline SVG (remote ignored)
    assert len(p1_images) == 4
    assert p1_images[0].format == "png" and p1_images[0].alt_text == "PNG Data URI"
    assert p1_images[1].format == "jpeg" and p1_images[1].alt_text == "JPEG Data URI"
    assert p1_images[2].format == "png" and p1_images[2].alt_text == "Local PNG"
    assert p1_images[3].format == "svg" and p1_images[3].alt_text == "Inline Vector"
    svg_txt = p1_images[3].image_bytes.decode("utf-8")
    assert 'xmlns="http://www.w3.org/2000/svg"' in svg_txt
    assert 'viewBox="0 0 100 40"' in svg_txt
    assert 'strokeWidth="2"' in svg_txt

    # Explicit page breaks
    assert doc_ir.pages[1].blocks[0].text == "After comment break"  # type: ignore[union-attr]
    assert doc_ir.pages[2].blocks[0].text == "After CSS break"  # type: ignore[union-attr]


def test_html_lists_and_complex_tables() -> None:
    html = """<!DOCTYPE html>
<html>
<body>
  <ul>
    <li>Bullet A
    <li>Bullet B
      <ol type="a" start="2">
        <li>Sub B</li>
        <li value="5">Sub E</li>
      </ol>
    </li>
  </ul>
  <ol type="I" start="4">
    <li>Roman IV</li>
  </ol>
  <table border="1">
    <caption>Sales Summary</caption>
    <colgroup><col style="width: 120pt"><col style="width: 100pt"><col style="width: 100pt"></colgroup>
    <thead>
      <tr><th>Region</th><th colspan="2">Figures</th></tr>
    </thead>
    <tbody>
      <tr>
        <td rowspan="2" bgcolor="#e6f2ff">North</td>
        <td style="text-align: right; background-color: rgb(255, 250, 240)">100</td>
        <td>
          <table><tr><td>Nested</td></tr></table>
        </td>
      </tr>
      <tr>
        <td>200</td>
        <td>300</td>
      </tr>
    </tbody>
    <tfoot>
      <tr><td colspan="3">Total: 600</td></tr>
    </tfoot>
  </table>
</body>
</html>"""

    doc_ir = html_to_document_ir(html)
    paras = [b for b in doc_ir.pages[0].blocks if isinstance(b, Paragraph)]
    tables = [b for b in doc_ir.pages[0].blocks if isinstance(b, Table)]

    # Lists
    list_paras = [p for p in paras if p.list_marker is not None]
    assert [(p.list_marker, p.list_level, p.text) for p in list_paras] == [
        ("\u2022", 0, "Bullet A"),
        ("\u2022", 0, "Bullet B"),
        ("b.", 1, "Sub B"),
        ("e.", 1, "Sub E"),
        ("IV.", 0, "Roman IV"),
    ]

    # Caption + table
    assert any(p.text == "Sales Summary" and p.alignment == Alignment.CENTER for p in paras)
    assert len(tables) == 1
    tbl = tables[0]
    assert len(tbl.rows) == 4
    assert tbl.rows[0].is_header is True
    assert tbl.rows[0].cells[1].col_span == 2
    assert tbl.rows[1].cells[0].row_span == 2
    assert tbl.rows[1].cells[0].background_color == Color(0xE6, 0xF2, 0xFF)
    assert tbl.rows[1].cells[1].background_color == Color(255, 250, 240)
    assert tbl.rows[1].cells[1].content[0].alignment == Alignment.RIGHT  # type: ignore[union-attr]
    assert tbl.rows[1].cells[0].borders["top"].style == "solid"
    assert tbl.col_widths == [
        pytest.approx(120.0, abs=0.5),
        pytest.approx(100.0, abs=0.5),
        pytest.approx(100.0, abs=0.5),
    ]
    nested = [b for b in tbl.rows[1].cells[2].content if isinstance(b, Table)]
    assert len(nested) == 1
    assert nested[0].rows[0].cells[0].content[0].text == "Nested"  # type: ignore[union-attr]
    assert tbl.rows[3].cells[0].col_span == 3


# ==============================================================================
# 2. Round-Trip with HTMLEmitter
# ==============================================================================


def test_html_emitter_roundtrip_multipage_headers_footers() -> None:
    png_bytes = _make_sample_png(10, 10)
    header = PageHeaderFooter(content=[Paragraph(runs=[TextRun("Header Note", "Calibri", 9.0, Color.black())])], is_footer=False)
    footer = PageHeaderFooter(content=[Paragraph(runs=[TextRun("Footer Note", "Calibri", 9.0, Color.black())])], is_footer=True)

    p1_blocks: list[BlockNode] = [
        Paragraph(runs=[TextRun("Page One Title", "Calibri", 20.0, Color.black(), is_bold=True)], heading_level=HeadingLevel.H1),
        Paragraph(runs=[TextRun("Item A", "Calibri", 11.0, Color.black())], list_marker="\u2022"),
        Table(
            rows=[
                TableRow(is_header=True, cells=[TableCell(content=[Paragraph(runs=[TextRun("Key", "Calibri", 11.0, Color.black(), is_bold=True)])])]),
                TableRow(cells=[TableCell(content=[Paragraph(runs=[TextRun("Val", "Calibri", 11.0, Color.black())])])]),
            ],
            col_widths=[120.0],
        ),
        ImageBlock(image_bytes=png_bytes, bbox=BoundingBox(72.0, 200.0, 120.0, 248.0), alt_text="Icon", format="png"),
    ]
    p2_blocks: list[BlockNode] = [
        Paragraph(runs=[TextRun("Page Two Heading", "Calibri", 16.0, Color.black(), is_bold=True)], heading_level=HeadingLevel.H2),
    ]

    src_ir = DocumentIR(
        pages=[
            DocumentPage(1, 612.0, 792.0, blocks=p1_blocks, header=header, footer=footer),
            DocumentPage(2, 612.0, 792.0, blocks=p2_blocks, header=header, footer=footer),
        ],
        metadata={"Title": "Roundtrip Doc", "Author": "QA"},
    )

    html_bytes = HTMLEmitter().emit(src_ir, mode=ConversionMode.FLOW)
    parsed = html_to_document_ir(html_bytes)

    assert len(parsed.pages) == 2
    assert parsed.metadata["Title"] == "Roundtrip Doc"
    assert parsed.metadata["Author"] == "QA"
    assert parsed.pages[0].header is not None and "Header Note" in parsed.pages[0].header.content[0].text
    assert parsed.pages[0].footer is not None and "Footer Note" in parsed.pages[0].footer.content[0].text
    assert parsed.pages[1].header is not None and "Header Note" in parsed.pages[1].header.content[0].text
    p1_h1 = next(b for b in parsed.pages[0].blocks if isinstance(b, Paragraph) and b.heading_level == HeadingLevel.H1)
    assert p1_h1.text == "Page One Title"
    assert any(isinstance(b, Table) for b in parsed.pages[0].blocks)
    assert any(isinstance(b, ImageBlock) and b.alt_text == "Icon" for b in parsed.pages[0].blocks)
    p2_h2 = next(b for b in parsed.pages[1].blocks if isinstance(b, Paragraph) and b.heading_level == HeadingLevel.H2)
    assert p2_h2.text == "Page Two Heading"


# ==============================================================================
# 3. Input Variants, Encodings & Edge Cases
# ==============================================================================


def test_html_input_variants_encoding_and_errors(tmp_path: pathlib.Path) -> None:
    sample_html = "<!DOCTYPE html><html><body><h1>Hello</h1></body></html>"
    sample_bytes = sample_html.encode("utf-8")
    html_path = tmp_path / "page.htm"
    html_path.write_bytes(sample_bytes)

    for src in (html_path, str(html_path), sample_html, sample_bytes, bytearray(sample_bytes), memoryview(sample_bytes), ByteReader(sample_bytes)):
        ir = html_to_document_ir(src)
        assert len(ir.pages) == 1
        assert ir.pages[0].blocks[0].text == "Hello"  # type: ignore[union-attr]

    # DocumentIR passthrough
    sample_ir = html_to_document_ir(sample_html)
    assert html_to_document_ir(sample_ir) is sample_ir

    # ISO-8859-1 meta charset decoding
    latin_bytes = b'<meta charset="iso-8859-1"><p>Caf\xe9</p>'
    latin_ir = html_to_document_ir(latin_bytes)
    assert latin_ir.pages[0].blocks[0].text == "Caf\xe9"  # type: ignore[union-attr]

    # Empty HTML yields a valid 1-page DocumentIR
    empty_ir = html_to_document_ir("")
    assert len(empty_ir.pages) == 1

    # Invalid source type raises TypeError
    with pytest.raises(TypeError, match="Unsupported HTML source type"):
        html_to_document_ir(12345)  # type: ignore[arg-type]


# ==============================================================================
# 4. End-to-End Universal Conversions & CLI Tests
# ==============================================================================


def test_html_convert_to_docx_odt_md_and_all_targets(tmp_path: pathlib.Path) -> None:
    reset_default_registry()
    png_b64 = base64.b64encode(_make_sample_png(12, 8)).decode("ascii")
    html = f"""<!DOCTYPE html>
<html>
<head><title>Project Plan</title><meta name="author" content="Word-Sys"></head>
<body>
  <h1>Project Plan</h1>
  <p>This report summarizes <strong>Q4 results</strong> and <em>key milestones</em>.</p>
  <ul>
    <li>Launch beta</li>
    <li>Gather feedback</li>
  </ul>
  <table>
    <thead><tr><th>Metric</th><th>Value</th></tr></thead>
    <tbody><tr><td>Users</td><td>1500</td></tr></tbody>
  </table>
  <img src="data:image/png;base64,{png_b64}" alt="Badge">
</body>
</html>"""
    html_bytes = html.encode("utf-8")

    # HTML -> DOCX (auto-detected from bytes) verified by parsing emitted DOCX back
    docx_bytes = convert_bytes(html_bytes, output_format="docx")
    assert docx_bytes.startswith(b"PK\x03\x04")
    round_docx = docx_to_document_ir(docx_bytes)
    assert round_docx.metadata["Title"] == "Project Plan"
    assert round_docx.metadata["Author"] == "Word-Sys"
    docx_text = "\n".join(b.text for b in round_docx.pages[0].blocks if isinstance(b, Paragraph))
    assert "Project Plan" in docx_text
    assert "Q4 results" in docx_text
    assert any(isinstance(b, Table) for b in round_docx.pages[0].blocks)
    assert any(isinstance(b, ImageBlock) for b in round_docx.pages[0].blocks)

    # Other major target formats
    assert convert_bytes(html_bytes, output_format="odt").startswith(b"PK\x03\x04")
    assert convert_bytes(html_bytes, output_format="pptx").startswith(b"PK\x03\x04")
    assert convert_bytes(html_bytes, output_format="xlsx").startswith(b"PK\x03\x04")

    md_text = convert_bytes(html_bytes, output_format="md").decode("utf-8")
    assert "# **Project Plan**" in md_text
    assert "Users" in md_text

    txt_text = convert_bytes(html_bytes, output_format="txt").decode("utf-8")
    assert "Project Plan" in txt_text

    csv_text = convert_bytes(html_bytes, output_format="csv").decode("utf-8")
    assert "Users" in csv_text and "1500" in csv_text

    json_text = convert_bytes(html_bytes, output_format="json").decode("utf-8")
    assert "Project Plan" in json_text

    # File-based conversion (.html -> .docx)
    in_html = tmp_path / "page.html"
    in_html.write_bytes(html_bytes)
    out_docx = tmp_path / "page.docx"
    convert(in_html, output_format="docx", output_path=out_docx)
    assert out_docx.exists() and out_docx.read_bytes().startswith(b"PK\x03\x04")


def test_cli_html_conversions_and_list_converters(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reset_default_registry()
    routes = list_converters(source_format="html")
    assert len(routes) >= 14
    targets = {r.target_format for r in routes}
    assert {"docx", "odt", "md", "txt", "pptx", "csv", "xlsx", "json"}.issubset(targets)

    assert main(["--list-converters"]) == 0
    out_list = capsys.readouterr().out
    assert "html" in out_list

    in_html = tmp_path / "page.html"
    in_html.write_text(
        "<!DOCTYPE html><html><body><h1>CLI Page</h1><p>Hello world.</p></body></html>",
        encoding="utf-8",
    )
    out_docx = tmp_path / "page.docx"
    out_odt = tmp_path / "page.odt"
    out_md = tmp_path / "page.md"

    assert main([str(in_html), "-f", "docx", "-o", str(out_docx)]) == 0
    assert main([str(in_html), "-f", "odt", "-o", str(out_odt)]) == 0
    assert main([str(in_html), "-f", "md", "-o", str(out_md)]) == 0

    assert out_docx.read_bytes().startswith(b"PK\x03\x04")
    assert out_odt.read_bytes().startswith(b"PK\x03\x04")
    assert "# **CLI Page**" in out_md.read_text(encoding="utf-8")
