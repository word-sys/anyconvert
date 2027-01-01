"""Tests for CommonMark + GFM Markdown-to-DocumentIR parser and MD -> DOCX/ODT/HTML/PPTX conversions."""

from __future__ import annotations

import base64
import io
import pathlib
import xml.etree.ElementTree as ET
import zipfile

import pytest

from anyconvert.api import convert, convert_bytes
from anyconvert.cli import main
from anyconvert.converters import (
    get_default_registry,
    markdown_to_document_ir,
    parse_inline_markdown,
    reset_default_registry,
)
from anyconvert.ir.model import (
    Alignment,
    HeadingLevel,
    ImageBlock,
    Paragraph,
    Table,
    VectorBlock,
)
from anyconvert.packaging.odf import ODFPackage
from anyconvert.packaging.opc import OPCPackage
from anyconvert.utils.png import encode_rgb_png


def test_parse_inline_markdown_styles_links_and_escapes() -> None:
    runs = parse_inline_markdown(
        r"Plain **bold** *italic* ***both*** ~~strike~~ `code` [link](https://example.com) "
        r"<https://auto.example> \*lit\* a<br/>b foo_bar_baz"
    )
    texts = "".join(r.text for r in runs)
    assert "Plain " in texts
    assert "bold" in texts
    assert "italic" in texts
    assert "both" in texts
    assert "strike" in texts
    assert "code" in texts
    assert "link" in texts
    assert "*lit*" in texts
    assert "a\nb" in texts
    assert "foo_bar_baz" in texts

    assert any(r.text == "bold" and r.is_bold and not r.is_italic for r in runs)
    assert any(r.text == "italic" and r.is_italic and not r.is_bold for r in runs)
    assert any(r.text == "both" and r.is_bold and r.is_italic for r in runs)
    assert any(r.text == "strike" and r.is_strikethrough for r in runs)
    assert any(r.text == "code" and r.font_name == "Courier New" for r in runs)
    assert any(r.text == "link" and r.is_underline for r in runs)
    assert any(r.text == "https://auto.example" and r.is_underline for r in runs)


@pytest.mark.parametrize("marker", ["```", "~~~"])
def test_closing_fence_allows_trailing_whitespace(marker: str) -> None:
    """Only a matching fence indented by at most three spaces ends the code block."""
    source = f"{marker}text\nsample\n    {marker}\n{marker}more\n   {marker}{marker[0]} \t\n# Next"
    blocks = markdown_to_document_ir(source).pages[0].blocks

    assert len(blocks) == 2
    code, heading = blocks
    assert isinstance(code, Paragraph)
    assert code.text == f"sample\n    {marker}\n{marker}more"
    assert isinstance(heading, Paragraph)
    assert heading.heading_level == HeadingLevel.H1
    assert heading.text == "Next"


def test_whitespace_after_fence_does_not_hide_following_paragraph() -> None:
    """A tab after a closing marker must not absorb the following prose."""
    blocks = markdown_to_document_ir("~~~\nexample\n~~~\t\nAfter").pages[0].blocks
    assert [block.text for block in blocks if isinstance(block, Paragraph)] == ["example", "After"]


def test_markdown_blocks_frontmatter_tables_lists_and_images(tmp_path: pathlib.Path) -> None:
    png_bytes = encode_rgb_png(4, 3, b"\xFF\x00\x00" * 12)
    img_file = tmp_path / "local.png"
    img_file.write_bytes(png_bytes)
    b64_png = base64.b64encode(png_bytes).decode("ascii")

    md = f"""---
title: "Markdown Spec"
author: 'anyconvert'
description: Bidirectional conversion demo
keywords: [markdown, docx, odt]
date: 2026-12-26
---

# Heading One

Setext Title
===

Subheading
---

### Heading Three

Paragraph with **bold**, *italic*, ~~removed~~, and `inline()`.

> First quoted line
> continues here.

>> Nested quote.

- Bullet one
  - Nested bullet
1. Ordered one
- [ ] Todo task
- [x] Done task

```python
def greet(name: str) -> str:
    return f"hi {{name}}"
```

| Item | AlignC | AlignR |
| :--- | :---: | ---: |
| Alpha \\| A | Center<br/>Line | 42 |
| Beta | **BoldCell** | 99 |

![Local Logo](local.png)

![Data URI](data:image/png;base64,{b64_png})

![Remote Photo](https://example.com/photo.png)

---

<!-- pagebreak -->

Page two paragraph.
"""
    md_file = tmp_path / "notes.md"
    md_file.write_text(md, encoding="utf-8")

    doc_ir = markdown_to_document_ir(md_file)
    assert doc_ir.metadata["Title"] == "Markdown Spec"
    assert doc_ir.metadata["Author"] == "anyconvert"
    assert doc_ir.metadata["Subject"] == "Bidirectional conversion demo"
    assert doc_ir.metadata["Keywords"] == "markdown, docx, odt"
    # Content auto-paginates and <!-- pagebreak --> starts a distinct final page
    assert len(doc_ir.pages) >= 2

    p1_blocks = [b for page in doc_ir.pages[:-1] for b in page.blocks]
    headings = [b for b in p1_blocks if isinstance(b, Paragraph) and b.heading_level is not None]
    assert [h.heading_level for h in headings] == [
        HeadingLevel.H1,
        HeadingLevel.H1,
        HeadingLevel.H2,
        HeadingLevel.H3,
    ]

    # Lists & task checklists
    list_paras = [b for b in p1_blocks if isinstance(b, Paragraph) and b.list_marker is not None]
    markers = [p.list_marker for p in list_paras]
    assert "\u2022" in markers
    assert "1." in markers
    assert "\u2610" in markers
    assert "\u2611" in markers
    assert any(p.list_level == 1 for p in list_paras)

    # Code block preserved verbatim
    assert any(
        isinstance(b, Paragraph) and "def greet(name: str)" in b.text
        for b in p1_blocks
    )

    # GFM table with alignments and escaped pipe
    tables = [b for b in p1_blocks if isinstance(b, Table)]
    assert len(tables) == 1
    tbl = tables[0]
    assert len(tbl.rows) == 3
    assert tbl.rows[0].is_header is True
    cell_a = tbl.rows[1].cells[0].content[0]
    cell_c = tbl.rows[1].cells[1].content[0]
    cell_r = tbl.rows[1].cells[2].content[0]
    assert isinstance(cell_a, Paragraph) and "Alpha | A" in cell_a.text
    assert isinstance(cell_c, Paragraph) and cell_c.alignment == Alignment.CENTER
    assert isinstance(cell_r, Paragraph) and cell_r.alignment == Alignment.RIGHT

    # Local + Data URI images become ImageBlocks; remote URL becomes fallback Paragraph
    images = [b for b in p1_blocks if isinstance(b, ImageBlock)]
    assert len(images) == 2
    assert images[0].format == "png" and images[0].pixel_width == 4 and images[0].pixel_height == 3
    assert images[1].alt_text == "Data URI"
    assert any(
        isinstance(b, Paragraph) and "[Image: Remote Photo]" in b.text
        for b in p1_blocks
    )

    # Horizontal rule rendered as VectorBlock when split_pages_on_hr=False
    assert any(isinstance(b, VectorBlock) for b in p1_blocks)

    # Final page (after <!-- pagebreak -->) has trailing paragraph
    assert any(
        isinstance(b, Paragraph) and "Page two paragraph." in b.text
        for b in doc_ir.pages[-1].blocks
    )

    # split_pages_on_hr=True splits on '---'
    hr_split_ir = markdown_to_document_ir("# One\n\n---\n\n# Two", split_pages_on_hr=True)
    assert len(hr_split_ir.pages) == 2

    # Empty Markdown produces a valid 1-page DocumentIR
    empty_ir = markdown_to_document_ir("")
    assert len(empty_ir.pages) == 1


def test_markdown_to_docx_odt_html_pptx_csv_xlsx_and_cli(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reset_default_registry()
    png_bytes = encode_rgb_png(2, 2, b"\x00\x80\xFF" * 4)
    (tmp_path / "pic.png").write_bytes(png_bytes)

    md_content = (
        "---\n"
        "title: Quarterly Notes\n"
        "author: Team\n"
        "---\n\n"
        "# Quarterly Update\n\n"
        "Highlights with **strong**, *emphasis*, ~~old~~, and `code`.\n\n"
        "| Metric | Value |\n"
        "| :--- | ---: |\n"
        "| Revenue | 120 |\n"
        "| Margin | 34 |\n\n"
        "![Chart](pic.png)\n"
    )
    md_file = tmp_path / "notes.md"
    md_file.write_text(md_content, encoding="utf-8")

    # 1. MD -> DOCX
    docx_bytes = convert(md_file, output_format="docx")
    pkg_docx = OPCPackage.parse(docx_bytes)
    doc_xml = pkg_docx.get_part("word/document.xml").content.decode("utf-8")
    core_xml = pkg_docx.get_part("docProps/core.xml").content.decode("utf-8")
    ET.fromstring(doc_xml)
    assert "Quarterly Update" in doc_xml
    assert "Heading1" in doc_xml
    assert "<w:b/>" in doc_xml
    assert "<w:i/>" in doc_xml
    assert "<w:strike/>" in doc_xml
    assert "<w:tbl>" in doc_xml
    assert pkg_docx.has_part("word/media/image1.png")
    assert "Quarterly Notes" in core_xml

    # 2. MD -> ODT
    odt_bytes = convert(md_file, output_format="odt")
    pkg_odt = ODFPackage.parse(odt_bytes)
    odt_xml = pkg_odt.get_part("content.xml").content.decode("utf-8")
    ET.fromstring(odt_xml)
    assert "<text:h" in odt_xml
    assert "Quarterly Update" in odt_xml
    assert "<table:table" in odt_xml
    assert pkg_odt.has_part("Pictures/image1.png")

    # 3. MD -> HTML
    html_out = convert(md_file, output_format="html").decode("utf-8")
    assert "<h1" in html_out
    assert "<strong>strong</strong>" in html_out
    assert "<em>emphasis</em>" in html_out
    assert "<s>old</s>" in html_out
    assert "<code>code</code>" in html_out
    assert '<table class="pure-table">' in html_out
    assert "data:image/png;base64," in html_out

    # 4. MD -> PPTX
    pptx_bytes = convert(md_file, output_format="pptx")
    with zipfile.ZipFile(io.BytesIO(pptx_bytes)) as zf:
        for name in zf.namelist():
            if name.endswith(".xml") or name.endswith(".rels"):
                ET.fromstring(zf.read(name))
        s1_xml = zf.read("ppt/slides/slide1.xml").decode("utf-8")
        assert "Quarterly Update" in s1_xml
        assert "<a:tbl>" in s1_xml
        assert "ppt/media/image1.png" in zf.namelist()

    # 5. MD -> CSV & XLSX (table extraction)
    csv_out = convert(md_file, output_format="csv").decode("utf-8")
    assert "Metric,Value" in csv_out
    assert "Revenue,120" in csv_out
    xlsx_bytes = convert(md_file, output_format="xlsx")
    assert xlsx_bytes.startswith(b"PK\x03\x04")

    # 6. Raw Markdown bytes via convert_bytes with explicit source_format='md'
    raw_docx = convert_bytes(b"# Hello\n\nWorld", output_format="docx", source_format="md")
    assert raw_docx.startswith(b"PK\x03\x04")

    # 7. CLI conversion & --list-converters
    out_docx = tmp_path / "notes.docx"
    assert main([str(md_file), "-f", "docx", "-o", str(out_docx)]) == 0
    assert out_docx.exists() and out_docx.stat().st_size > 500

    assert main(["--list-converters"]) == 0
    out_table = capsys.readouterr().out
    assert "md" in get_default_registry().source_formats()
    assert "md     ->" in out_table
