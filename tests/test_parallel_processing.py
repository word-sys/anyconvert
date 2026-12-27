"""Tests for Step 73: multi-core parallel page processing and CLI -j/--jobs flag."""

from __future__ import annotations

import multiprocessing
import pathlib
from typing import Any
import zlib

import pytest

from anyconvert.api import (
    PARALLEL_PAGE_THRESHOLD,
    _resolve_jobs,
    convert,
    convert_bytes,
    docx_to_document_ir,
    pdf_to_document_ir,
)
from anyconvert.cli import create_parser, main
from anyconvert.common.reader import ByteReader
from anyconvert.emitters.base import ConversionMode
from anyconvert.ir.model import Paragraph


def _build_multipage_report_pdf(num_pages: int) -> bytes:
    """Build a synthetic PDF with repeating headers, footers, page numbers, body text, and an image."""
    objects: dict[int, bytes] = {}
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    img_raw = zlib.compress(bytes([40, 130, 210]) * (4 * 4))
    objects[4] = (
        f"<< /Type /XObject /Subtype /Image /Width 4 /Height 4 "
        f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
        f"/Length {len(img_raw)} >>\nstream\n".encode("ascii")
        + img_raw
        + b"\nendstream"
    )

    page_ids: list[int] = []
    next_id = 5
    for idx in range(num_pages):
        p_num = idx + 1
        stream_txt = (
            "BT /F1 10 Tf 72 760 Td (Quarterly Report Header) Tj ET\n"
            f"BT /F1 12 Tf 72 640 Td (Body content for page {p_num}) Tj ET\n"
            "BT /F1 9 Tf 72 40 Td (Confidential Footer) Tj ET\n"
            f"BT /F1 9 Tf 500 40 Td ({p_num}) Tj ET\n"
            "q 40 0 0 30 72 520 cm /Im0 Do Q\n"
        ).encode("ascii")
        comp = zlib.compress(stream_txt)
        c_id = next_id
        p_id = next_id + 1
        next_id += 2

        objects[c_id] = (
            f"<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + comp
            + b"\nendstream"
        )
        objects[p_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> /XObject << /Im0 4 0 R >> >> "
            f"/Contents {c_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(p_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    max_id = max(objects.keys())
    offsets: dict[int, int] = {}
    for oid in range(1, max_id + 1):
        offsets[oid] = len(out)
        out.extend(f"{oid} 0 obj\n".encode("ascii"))
        out.extend(objects[oid])
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {max_id + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for oid in range(1, max_id + 1):
        out.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))

    out.extend(
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_resolve_jobs_validation() -> None:
    assert _resolve_jobs(1) == 1
    assert _resolve_jobs(4) == 4
    assert _resolve_jobs(0) >= 1
    assert PARALLEL_PAGE_THRESHOLD == 20

    with pytest.raises(ValueError, match="jobs must be >= 0"):
        _resolve_jobs(-1)
    with pytest.raises(TypeError, match="jobs must be an int"):
        _resolve_jobs(True)


def test_small_pdf_stays_sequential(monkeypatch: pytest.MonkeyPatch) -> None:
    small_pdf = _build_multipage_report_pdf(10)
    pool_called = False
    real_pool = multiprocessing.Pool

    def _spy_pool(*args: Any, **kwargs: Any) -> Any:
        nonlocal pool_called
        pool_called = True
        return real_pool(*args, **kwargs)

    monkeypatch.setattr(multiprocessing, "Pool", _spy_pool)
    doc_ir = pdf_to_document_ir(small_pdf, jobs=4)
    assert len(doc_ir.pages) == 10
    assert pool_called is False


def test_parallel_pdf_parity_flow_and_canvas(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    large_pdf_bytes = _build_multipage_report_pdf(28)
    pdf_path = tmp_path / "large.pdf"
    pdf_path.write_bytes(large_pdf_bytes)

    pool_calls = 0
    real_pool = multiprocessing.Pool

    def _spy_pool(*args: Any, **kwargs: Any) -> Any:
        nonlocal pool_calls
        pool_calls += 1
        return real_pool(*args, **kwargs)

    monkeypatch.setattr(multiprocessing, "Pool", _spy_pool)

    for mode in (ConversionMode.FLOW, ConversionMode.CANVAS):
        seq_ir = pdf_to_document_ir(large_pdf_bytes, mode=mode, jobs=1)
        par_bytes_ir = pdf_to_document_ir(large_pdf_bytes, mode=mode, jobs=2)
        par_path_ir = pdf_to_document_ir(pdf_path, mode=mode, jobs=4)
        par_reader_ir = pdf_to_document_ir(ByteReader(large_pdf_bytes), mode=mode, jobs=2)

        assert par_bytes_ir.to_dict() == seq_ir.to_dict()
        assert par_path_ir.to_dict() == seq_ir.to_dict()
        assert par_reader_ir.to_dict() == seq_ir.to_dict()

    assert pool_calls == 6

    # Confirm repeating header/footer detection remained intact across parallel chunks
    sample_page = par_path_ir.pages[14]
    assert sample_page.header is not None
    assert "Quarterly Report Header" in sample_page.header.content[0].text
    assert sample_page.footer is not None
    assert "Confidential Footer" in sample_page.footer.content[0].text


def test_parallel_permission_error_falls_back_to_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    large_pdf_bytes = _build_multipage_report_pdf(24)
    seq_ir = pdf_to_document_ir(large_pdf_bytes, jobs=1)

    def _denied_pool(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("Semaphores disabled in sandbox")

    monkeypatch.setattr(multiprocessing, "Pool", _denied_pool)
    fallback_ir = pdf_to_document_ir(large_pdf_bytes, jobs=4)
    assert fallback_ir.to_dict() == seq_ir.to_dict()


def test_api_and_cli_jobs_flag(tmp_path: pathlib.Path) -> None:
    parser = create_parser()
    assert parser.parse_args(["large.pdf"]).jobs == 1
    assert parser.parse_args(["large.pdf", "-j", "8"]).jobs == 8
    assert parser.parse_args(["large.pdf", "--jobs", "0"]).jobs == 0

    large_pdf_bytes = _build_multipage_report_pdf(24)
    pdf_path = tmp_path / "large.pdf"
    pdf_path.write_bytes(large_pdf_bytes)

    # API convert / convert_bytes with jobs
    txt_bytes = convert_bytes(large_pdf_bytes, output_format="txt", jobs=2)
    assert b"Body content for page 1" in txt_bytes
    assert b"Body content for page 24" in txt_bytes

    out_docx_api = tmp_path / "api_out.docx"
    convert(pdf_path, output_format="docx", output_path=out_docx_api, jobs=2)
    assert out_docx_api.exists()

    # CLI -j 4 -> docx and --jobs 0 -> txt
    out_docx = tmp_path / "cli_out.docx"
    out_txt = tmp_path / "cli_out.txt"
    assert main([str(pdf_path), "-f", "docx", "-j", "4", "-o", str(out_docx)]) == 0
    assert main([str(pdf_path), "-f", "txt", "--jobs", "0", "-o", str(out_txt)]) == 0

    parsed_docx = docx_to_document_ir(out_docx)
    docx_text = "\n".join(
        blk.text
        for pg in parsed_docx.pages
        for blk in pg.blocks
        if isinstance(blk, Paragraph)
    )
    assert "Body content for page 1" in docx_text
    assert "Body content for page 24" in docx_text
    assert "Body content for page 24" in out_txt.read_text(encoding="utf-8")

    # Negative --jobs rejected by CLI
    assert main([str(pdf_path), "-j", "-1"]) == 1
