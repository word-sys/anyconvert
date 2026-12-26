"""Comprehensive tests for standalone image-to-DocumentIR, PDF, DOCX, and PPTX converters."""

from __future__ import annotations

import io
import pathlib
import struct
import zipfile

import pytest

from anyconvert.api import (
    convert,
    convert_bytes,
    docx_to_document_ir,
    images_to_document_ir,
    images_to_pdf,
    list_converters,
    pdf_to_document_ir,
)
from anyconvert.cli import main
from anyconvert.common.reader import ByteReader
from anyconvert.converters import (
    collect_image_files,
    reset_default_registry,
)
from anyconvert.converters.image_to_ir import (
    bmp_to_png,
    parse_bmp_dimensions,
    parse_gif_dimensions,
    parse_jpeg_info,
    parse_png_dimensions,
    parse_tiff_dimensions,
)
from anyconvert.exceptions import SerializationError
from anyconvert.ir.model import ImageBlock
from anyconvert.pdf.document import PDFDocument
from anyconvert.utils.png import (
    COLOR_TYPE_INDEXED,
    encode_gray_png,
    encode_png,
    encode_rgb_png,
    encode_rgba_png,
)
from anyconvert.utils.webp import create_minimal_webp


def _make_rgb_png(w: int = 16, h: int = 12) -> bytes:
    return encode_rgb_png(w, h, bytes([20, 120, 210]) * (w * h))


def _make_rgba_png(w: int = 16, h: int = 12) -> bytes:
    return encode_rgba_png(w, h, bytes([220, 40, 40, 180]) * (w * h))


def _make_gray_png(w: int = 16, h: int = 12) -> bytes:
    return encode_gray_png(w, h, bytes([128]) * (w * h))


def _make_indexed_png(w: int = 8, h: int = 6) -> bytes:
    palette = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255])
    indices = bytes([i % 3 for i in range(w * h)])
    return encode_png(w, h, indices, color_type=COLOR_TYPE_INDEXED, bit_depth=8, palette=palette)


def _make_minimal_jpeg(w: int = 24, h: int = 18, components: int = 3) -> bytes:
    comp_bytes = b"".join(bytes([i + 1, 0x11, 0]) for i in range(components))
    sof0_payload = struct.pack(">BHHB", 8, h, w, components) + comp_bytes
    return b"\xFF\xD8\xFF\xC0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload + b"\xFF\xD9"


def _make_bmp_24(w: int = 10, h: int = 8) -> bytes:
    row_stride = ((w * 24 + 31) // 32) * 4
    pixel_data = bytearray(row_stride * h)
    for y in range(h):
        for x in range(w):
            off = y * row_stride + x * 3
            pixel_data[off] = 200  # B
            pixel_data[off + 1] = 100  # G
            pixel_data[off + 2] = 50  # R
    file_size = 54 + len(pixel_data)
    fh = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    ih = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(pixel_data), 2835, 2835, 0, 0)
    return fh + ih + bytes(pixel_data)


def _make_bmp_32(w: int = 8, h: int = 6, *, top_down: bool = True, zero_alpha: bool = True) -> bytes:
    row_stride = w * 4
    pixel_data = bytearray(row_stride * h)
    alpha = 0 if zero_alpha else 200
    for y in range(h):
        for x in range(w):
            off = y * row_stride + x * 4
            pixel_data[off] = 10
            pixel_data[off + 1] = 180
            pixel_data[off + 2] = 40
            pixel_data[off + 3] = alpha
    signed_h = -h if top_down else h
    fh = struct.pack("<2sIHHI", b"BM", 54 + len(pixel_data), 0, 0, 54)
    ih = struct.pack("<IiiHHIIiiII", 40, w, signed_h, 1, 32, 0, len(pixel_data), 2835, 2835, 0, 0)
    return fh + ih + bytes(pixel_data)


def _make_bmp_8(w: int = 6, h: int = 4) -> bytes:
    num_colors = 4
    palette = bytes([
        0, 0, 255, 0,
        0, 255, 0, 0,
        255, 0, 0, 0,
        255, 255, 255, 0,
    ])
    row_stride = ((w * 8 + 31) // 32) * 4
    pixels = bytearray(row_stride * h)
    for y in range(h):
        for x in range(w):
            pixels[y * row_stride + x] = (x + y) % num_colors
    offset = 14 + 40 + len(palette)
    fh = struct.pack("<2sIHHI", b"BM", offset + len(pixels), 0, 0, offset)
    ih = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 8, 0, len(pixels), 2835, 2835, num_colors, 0)
    return fh + ih + palette + bytes(pixels)


def _make_minimal_gif(w: int = 32, h: int = 24) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00\x00\x00;"


def _make_minimal_tiff(w: int = 40, h: int = 30) -> bytes:
    header = b"II*\x00" + struct.pack("<I", 8)
    entries = (
        struct.pack("<HHII", 256, 4, 1, w)
        + struct.pack("<HHII", 257, 4, 1, h)
    )
    return header + struct.pack("<H", 2) + entries + struct.pack("<I", 0)


# ==============================================================================
# 1. Header Probing & Pure-Python BMP Transcoder Tests
# ==============================================================================


def test_image_dimension_probing_and_bmp_transcoding() -> None:
    assert parse_png_dimensions(_make_rgb_png(16, 12)) == (16, 12)
    assert parse_jpeg_info(_make_minimal_jpeg(24, 18, 3)) == (24, 18, 3)
    assert parse_jpeg_info(_make_minimal_jpeg(12, 10, 1)) == (12, 10, 1)
    assert parse_bmp_dimensions(_make_bmp_24(10, 8)) == (10, 8)
    assert parse_bmp_dimensions(_make_bmp_32(8, 6, top_down=True)) == (8, 6)
    assert parse_gif_dimensions(_make_minimal_gif(32, 24)) == (32, 24)
    assert parse_tiff_dimensions(_make_minimal_tiff(40, 30)) == (40, 30)

    # BMP 24-bit, 32-bit (top-down, zero alpha -> opaque), and 8-bit paletted transcode cleanly to PNG
    for bmp_bytes, expected_dims in (
        (_make_bmp_24(10, 8), (10, 8)),
        (_make_bmp_32(8, 6, top_down=True, zero_alpha=True), (8, 6)),
        (_make_bmp_8(6, 4), (6, 4)),
    ):
        res = bmp_to_png(bmp_bytes)
        assert res is not None
        png_bytes, pw, ph = res
        assert (pw, ph) == expected_dims
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert parse_png_dimensions(png_bytes) == expected_dims


# ==============================================================================
# 2. Multi-Image, Natural Folder Sorting & Page Geometry Tests
# ==============================================================================


def test_images_to_ir_sequence_folder_and_sizing(tmp_path: pathlib.Path) -> None:
    # Single input variants
    rgb_png = _make_rgb_png(128, 72)
    for src in (rgb_png, bytearray(rgb_png), memoryview(rgb_png), ByteReader(rgb_png)):
        ir = images_to_document_ir(src)
        assert len(ir.pages) == 1
        assert isinstance(ir.pages[0].blocks[0], ImageBlock)

    # DocumentIR passthrough
    sample_ir = images_to_document_ir(rgb_png)
    assert images_to_document_ir(sample_ir) is sample_ir

    # Adaptive full-bleed sizing preserves exact 16:9 (1280x720 at 96 dpi -> 960x540 pt)
    ir_16_9 = images_to_document_ir(_make_rgb_png(1280, 720), dpi=96.0)
    assert ir_16_9.pages[0].width == pytest.approx(960.0, abs=0.5)
    assert ir_16_9.pages[0].height == pytest.approx(540.0, abs=0.5)

    # Fixed page size fits and centers image preserving aspect ratio
    ir_fixed = images_to_document_ir(_make_rgb_png(200, 100), page_width=612.0, page_height=792.0, margin=36.0)
    p = ir_fixed.pages[0]
    img = p.blocks[0]
    assert isinstance(img, ImageBlock)
    assert p.width == 612.0 and p.height == 792.0
    assert img.bbox.width == pytest.approx(540.0, abs=0.5)
    assert img.bbox.height == pytest.approx(270.0, abs=0.5)

    # Mixed sequence: PNG + JPEG + WebP + BMP (BMP auto-normalized to PNG)
    p_png = tmp_path / "scan1.png"
    p_jpg = tmp_path / "scan2.jpg"
    p_webp = tmp_path / "scan3.webp"
    p_bmp = tmp_path / "scan4.bmp"
    p_png.write_bytes(_make_rgb_png(20, 15))
    p_jpg.write_bytes(_make_minimal_jpeg(24, 18))
    p_webp.write_bytes(create_minimal_webp(32, 24, format_type="lossless"))
    p_bmp.write_bytes(_make_bmp_24(16, 12))

    mixed_ir = images_to_document_ir([p_png, p_jpg, p_webp, p_bmp])
    assert len(mixed_ir.pages) == 4
    fmts = [pg.blocks[0].format for pg in mixed_ir.pages]  # type: ignore[union-attr]
    assert fmts == ["png", "jpeg", "webp", "png"]

    # Folder natural numeric sorting (shot1, shot2, shot10) ignoring non-images
    shots = tmp_path / "screenshots"
    shots.mkdir()
    (shots / "shot10.png").write_bytes(_make_rgb_png(320, 180))
    (shots / "shot2.png").write_bytes(_make_rgb_png(320, 180))
    (shots / "shot1.png").write_bytes(_make_rgb_png(320, 180))
    (shots / "README.txt").write_text("ignore me", encoding="utf-8")

    found = collect_image_files(shots)
    assert [f.name for f in found] == ["shot1.png", "shot2.png", "shot10.png"]
    folder_ir = images_to_document_ir(shots)
    assert folder_ir.metadata["Title"] == "screenshots"
    assert [pg.blocks[0].alt_text for pg in folder_ir.pages] == ["shot1", "shot2", "shot10"]  # type: ignore[union-attr]

    # Error handling
    with pytest.raises(SerializationError):
        images_to_document_ir([])
    empty_dir = tmp_path / "empty_imgs"
    empty_dir.mkdir()
    with pytest.raises(SerializationError):
        images_to_document_ir(empty_dir)
    with pytest.raises(SerializationError):
        images_to_document_ir(b"not an image")


# ==============================================================================
# 3. Images -> PDF 1.4 Verification Tests
# ==============================================================================


def test_images_to_pdf_multipage_and_pdfdocument_roundtrip() -> None:
    reset_default_registry()
    sources = [
        _make_rgb_png(40, 30),
        _make_rgba_png(32, 24),
        _make_gray_png(28, 20),
        _make_indexed_png(16, 12),
        _make_minimal_jpeg(50, 35),
        _make_bmp_24(24, 18),
        create_minimal_webp(36, 28, format_type="extended", has_alpha=True),
    ]
    pdf_bytes = images_to_pdf(
        sources,
        page_width=612.0,
        page_height=792.0,
        title="Scanned Packet",
    )

    assert pdf_bytes.startswith(b"%PDF-1.4")
    assert b"%%EOF" in pdf_bytes
    assert b"/SMask" in pdf_bytes
    assert b"/DCTDecode" in pdf_bytes
    assert b"/FlateDecode" in pdf_bytes

    # Verify generated PDF parses cleanly with our own PDFDocument parser
    doc = PDFDocument(ByteReader(pdf_bytes))
    assert doc.page_count == 7
    assert doc.get_metadata().get("Title") == "Scanned Packet"

    # Also verify pdf_to_document_ir succeeds on the generated PDF
    parsed_ir = pdf_to_document_ir(pdf_bytes)
    assert len(parsed_ir.pages) == 7

    # Direct raw-bytes auto-detection via convert_bytes
    for img_bytes in (
        _make_rgb_png(16, 12),
        _make_minimal_jpeg(16, 12),
        create_minimal_webp(16, 12, format_type="lossless"),
        _make_bmp_24(16, 12),
    ):
        out_pdf = convert_bytes(img_bytes, output_format="pdf")
        assert out_pdf.startswith(b"%PDF-1.4")


# ==============================================================================
# 4. Images -> DOCX, PPTX, ODT, ODP & CLI Tests
# ==============================================================================


def test_images_to_docx_pptx_and_cli(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reset_default_registry()

    # Check registry routes (and ensure PDF stays at 15 routes)
    assert len(list_converters(source_format="pdf")) == 15
    for fmt in ("png", "jpeg", "webp", "bmp", "images"):
        routes = {r.target_format for r in list_converters(source_format=fmt)}
        assert {"pdf", "docx", "pptx", "odt", "odp", "html"}.issubset(routes)

    assert main(["--list-converters"]) == 0
    listing = capsys.readouterr().out
    assert "images" in listing
    assert "pdf*" in listing

    # CLI: anyconvert scan1.png scan2.png -f docx -o scans.docx
    scan1 = tmp_path / "scan1.png"
    scan2 = tmp_path / "scan2.png"
    scan1.write_bytes(_make_rgb_png(200, 150))
    scan2.write_bytes(_make_minimal_jpeg(240, 180))
    scans_docx = tmp_path / "scans.docx"
    scans_pdf = tmp_path / "scans.pdf"

    assert main([str(scan1), str(scan2), "-f", "docx", "-o", str(scans_docx)]) == 0
    assert main([str(scan1), str(scan2), "-f", "pdf", "-o", str(scans_pdf)]) == 0
    assert scans_docx.read_bytes().startswith(b"PK\x03\x04")
    assert scans_pdf.read_bytes().startswith(b"%PDF-1.4")

    parsed_docx = docx_to_document_ir(scans_docx)
    assert len(parsed_docx.pages) == 2
    assert all(isinstance(pg.blocks[0], ImageBlock) for pg in parsed_docx.pages)

    # CLI: folder of 16:9 screenshots -> PPTX deck
    shots_dir = tmp_path / "slides_imgs"
    shots_dir.mkdir()
    (shots_dir / "s1.png").write_bytes(_make_rgb_png(1280, 720))
    (shots_dir / "s2.jpg").write_bytes(_make_minimal_jpeg(1280, 720))
    (shots_dir / "s3.bmp").write_bytes(_make_bmp_24(160, 90))
    deck_pptx = tmp_path / "deck.pptx"

    assert main([str(shots_dir), "-f", "pptx", "-o", str(deck_pptx)]) == 0
    pptx_bytes = deck_pptx.read_bytes()
    with zipfile.ZipFile(io.BytesIO(pptx_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "ppt/slides/slide1.xml" in names
        assert "ppt/slides/slide2.xml" in names
        assert "ppt/slides/slide3.xml" in names
        pres_xml = zf.read("ppt/presentation.xml").decode("utf-8")
        assert 'type="screen16x9"' in pres_xml

    # Cross-format ODT / ODP / HTML conversions
    assert convert([scan1, scan2], output_format="odt").startswith(b"PK\x03\x04")
    assert convert([scan1, scan2], output_format="odp").startswith(b"PK\x03\x04")
    html_out = convert(scan1, output_format="html").decode("utf-8")
    assert "data:image/png;base64," in html_out
