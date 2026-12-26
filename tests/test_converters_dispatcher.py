"""Tests for the universal converter registry, format auto-detection, and CLI --list-converters."""

from __future__ import annotations

import io
import pathlib
import zipfile

import pytest

from anyconvert.api import convert, convert_bytes, list_converters
from anyconvert.cli import main
from anyconvert.common.color import Color
from anyconvert.common.reader import ByteReader
from anyconvert.converters import (
    ConversionOptions,
    ConverterRegistry,
    build_default_registry,
    detect_source_format,
    get_default_registry,
    normalize_format,
    reset_default_registry,
)
from anyconvert.emitters.base import BaseEmitter, ConversionMode
from anyconvert.exceptions import SerializationError, UnsupportedFormatError
from anyconvert.ir.model import (
    DocumentIR,
    DocumentPage,
    Paragraph,
    Table,
    TableCell,
    TableRow,
    TextRun,
)
from tests.test_api_cli_e2e import build_synthetic_multipage_pdf


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, payload in entries.items():
            zf.writestr(name, payload)
    return buf.getvalue()


class _EchoEmitter(BaseEmitter):
    def emit(self, doc_ir: DocumentIR, mode: ConversionMode = ConversionMode.FLOW) -> bytes:
        parts = [
            b.text
            for page in doc_ir.pages
            for b in page.blocks
            if isinstance(b, Paragraph)
        ]
        return f"IR[{mode.value}]:{'|'.join(parts)}".encode("utf-8")


# ==============================================================================
# 1. Normalization & Auto-Detection Tests
# ==============================================================================


def test_normalize_format_and_aliases() -> None:
    assert normalize_format(".PDF") == "pdf"
    assert normalize_format(" markdown ") == "md"
    assert normalize_format(".mdown") == "md"
    assert normalize_format("HTM") == "html"
    assert normalize_format(".typ") == "typst"
    assert normalize_format(".tex") == "latex"
    assert normalize_format("text") == "txt"
    assert normalize_format(".jpg") == "jpeg"
    assert normalize_format("tif") == "tiff"
    assert normalize_format("jpx") == "jp2"
    assert normalize_format("DocumentIR") == "ir"


def test_detect_source_format_signatures(tmp_path: pathlib.Path) -> None:
    # Explicit hint always wins
    assert detect_source_format(b"anything", hint="markdown") == "md"

    # In-memory DocumentIR
    sample_ir = DocumentIR(
        pages=[DocumentPage(1, 612.0, 792.0, blocks=[Paragraph(runs=[TextRun("Hi", "Arial", 12.0, Color.black())])])]
    )
    assert detect_source_format(sample_ir) == "ir"

    # File extension takes precedence over content
    md_path = tmp_path / "notes.markdown"
    md_path.write_text("# Title", encoding="utf-8")
    assert detect_source_format(md_path) == "md"

    # Extensionless file falls back to sniffing bytes
    no_ext = tmp_path / "mystery_doc"
    no_ext.write_bytes(sample_ir.to_json().encode("utf-8"))
    assert detect_source_format(no_ext) == "json"

    # Magic bytes and markup sniffing
    assert detect_source_format(b"%PDF-1.7\n") == "pdf"
    assert detect_source_format(sample_ir.to_json().encode("utf-8")) == "json"
    assert detect_source_format(b"\x89PNG\r\n\x1a\nxxxx") == "png"
    assert detect_source_format(b"\xFF\xD8\xFF\xE0xxxx") == "jpeg"
    assert detect_source_format(b"RIFF\x10\x00\x00\x00WEBPVP8 ") == "webp"
    assert detect_source_format(b"BM\x00\x00") == "bmp"
    assert detect_source_format(b"GIF89a") == "gif"
    assert detect_source_format(b"II*\x00\x08\x00\x00\x00") == "tiff"
    assert detect_source_format(b"\x00\x00\x00\x0cjP  ") == "jp2"
    assert detect_source_format(b"<!DOCTYPE html><html></html>") == "html"
    assert detect_source_format(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>') == "svg"
    assert detect_source_format(b'<?xml version="1.0"?><svg></svg>') == "svg"

    # ZIP-backed container sniffing
    assert detect_source_format(_make_zip_bytes({"word/document.xml": b"<w:document/>"})) == "docx"
    assert detect_source_format(_make_zip_bytes({"ppt/presentation.xml": b"<p:presentation/>"})) == "pptx"
    assert detect_source_format(_make_zip_bytes({"xl/workbook.xml": b"<workbook/>"})) == "xlsx"
    assert detect_source_format(_make_zip_bytes({"mimetype": b"application/vnd.oasis.opendocument.text"})) == "odt"
    assert detect_source_format(_make_zip_bytes({"mimetype": b"application/vnd.oasis.opendocument.presentation"})) == "odp"
    assert detect_source_format(_make_zip_bytes({"mimetype": b"application/epub+zip"})) == "epub"
    assert detect_source_format(_make_zip_bytes({"random.txt": b"x"})) == "pdf"  # fallback default

    # ByteReader sniffing
    assert detect_source_format(ByteReader(b"%PDF-1.5\n%%EOF")) == "pdf"

    # Unknown raw bytes fall back to default ('pdf')
    assert detect_source_format(b"plain unknown bytes", default="pdf") == "pdf"

    # Invalid source type raises TypeError
    with pytest.raises(TypeError, match="Unsupported source type"):
        detect_source_format(12345)  # type: ignore[arg-type]


# ==============================================================================
# 2. Custom ConverterRegistry Tests
# ==============================================================================


def test_custom_registry_ir_and_direct_precedence() -> None:
    reg = ConverterRegistry()

    def read_note(src: object, _opts: ConversionOptions) -> DocumentIR:
        assert isinstance(src, (bytes, bytearray))
        text = src.decode("utf-8")
        return DocumentIR(
            pages=[DocumentPage(1, 612.0, 792.0, blocks=[Paragraph(runs=[TextRun(text, "Arial", 12.0, Color.black())])])]
        )

    reg.register_reader("note", read_note, description="Simple note")
    reg.register_emitter("echo", lambda _o: _EchoEmitter(), description="Echo output")

    assert reg.source_formats() == ["note"]
    assert reg.target_formats() == ["echo"]
    assert reg.can_read("note") is True
    assert reg.can_read("unknown") is False
    assert reg.can_emit("echo") is True
    assert reg.can_emit("unknown") is False
    assert reg.supports("note", "echo") is True
    assert reg.supports("note", "missing") is False

    # IR hub-and-spoke dispatch
    out_ir = reg.convert(b"hello", "echo", source_format="note")
    assert out_ir == b"IR[flow]:hello"
    parsed_ir = reg.read_to_ir(b"hello", source_format="note")
    assert parsed_ir.pages[0].blocks[0].text == "hello"  # type: ignore[union-attr]

    # Direct converter overrides IR route for the same pair
    reg.register_direct("note", "echo", lambda s, _o: b"DIRECT:" + bytes(s), description="Fast path")  # type: ignore[arg-type]
    assert reg.convert(b"hello", "echo", source_format="note") == b"DIRECT:hello"

    routes = reg.list_routes(source_format="note", target_format="echo")
    assert len(routes) == 1
    assert routes[0].kind == "direct"
    assert "* direct converter pipeline" in reg.format_converters_table()

    # Unregister direct falls back cleanly to IR route
    assert reg.unregister_direct("note", "echo") is True
    assert reg.unregister_direct("note", "echo") is False
    assert reg.convert(b"hello", "echo", source_format="note") == b"IR[flow]:hello"

    # Error handling for unsupported source/target
    with pytest.raises(UnsupportedFormatError):
        reg.convert(b"hello", "nonexistent", source_format="note")
    with pytest.raises(UnsupportedFormatError):
        reg.convert(b"hello", "echo", source_format="nonexistent")
    with pytest.raises(UnsupportedFormatError):
        reg.read_to_ir(b"hello", source_format="nonexistent")


# ==============================================================================
# 3. Default Registry & Multi-Format Round-Trip Tests
# ==============================================================================


def test_default_registry_routes_and_json_roundtrip(tmp_path: pathlib.Path) -> None:
    reset_default_registry()
    reg = get_default_registry()
    assert reg is get_default_registry()
    assert "pdf" in reg.source_formats()
    assert "json" in reg.source_formats()
    assert "ir" in reg.source_formats()
    for target in ("docx", "pptx", "odt", "odp", "txt", "svg", "html", "md", "epub", "rtf", "typst", "latex", "json", "csv", "xlsx"):
        assert reg.can_emit(target), f"Missing built-in emitter: {target}"

    routes = list_converters(source_format="pdf")
    assert len(routes) == 15
    assert build_default_registry().supports("json", "docx") is True

    # Convert PDF -> JSON AST -> Markdown & DOCX via universal convert() / convert_bytes()
    pdf_bytes = build_synthetic_multipage_pdf()
    json_bytes = convert_bytes(pdf_bytes, output_format="json")
    md_from_json = convert_bytes(json_bytes, output_format="md").decode("utf-8")
    assert "Annual Corporate Report 2026" in md_from_json

    json_file = tmp_path / "ast.json"
    json_file.write_bytes(json_bytes)
    docx_file = tmp_path / "from_ast.docx"
    docx_bytes = convert(json_file, output_format="docx", output_path=docx_file)
    assert docx_file.exists() and docx_file.read_bytes() == docx_bytes
    assert docx_bytes.startswith(b"PK\x03\x04")

    # In-memory DocumentIR -> TXT through 'ir' reader
    doc_ir = DocumentIR.from_json(json_bytes)
    txt_bytes = convert(doc_ir, output_format="txt")
    assert b"Annual Corporate Report 2026" in txt_bytes

    # Table-only filtering through dispatcher
    table_doc = DocumentIR(
        pages=[
            DocumentPage(
                1,
                612.0,
                792.0,
                blocks=[
                    Paragraph(runs=[TextRun("Narrative", "Arial", 11.0, Color.black())]),
                    Table(
                        rows=[TableRow(cells=[TableCell(content=[Paragraph(runs=[TextRun("Cell1", "Arial", 11.0, Color.black())])])])],
                        col_widths=[100.0],
                    ),
                ],
            )
        ]
    )
    filtered_md = convert(table_doc, output_format="md", export_tables_only=True).decode("utf-8")
    assert "Cell1" in filtered_md
    assert "Narrative" not in filtered_md

    with pytest.raises(SerializationError):
        convert(doc_ir, output_format="md", table_index=99)


# ==============================================================================
# 4. CLI --list-converters & --from Tests
# ==============================================================================


def test_cli_list_converters_and_source_format(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = main(["--list-converters"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "Registered Converters" in captured.out
    assert "pdf" in captured.out
    assert "json" in captured.out
    assert "docx" in captured.out
    assert "xlsx" in captured.out
    assert "Total routes:" in captured.out

    # Convert JSON AST file to Markdown via CLI (auto-detected & explicit --from)
    pdf_bytes = build_synthetic_multipage_pdf()
    json_bytes = convert_bytes(pdf_bytes, output_format="json")
    ast_file = tmp_path / "doc.json"
    ast_file.write_bytes(json_bytes)
    out_md = tmp_path / "doc.md"

    rc_conv = main([str(ast_file), "--from", "json", "-f", "md", "-o", str(out_md)])
    assert rc_conv == 0
    assert out_md.exists()
    assert "Annual Corporate Report 2026" in out_md.read_text(encoding="utf-8")
