"""Tests for Step 75: benchmarking suite and automated regression tracker."""

from __future__ import annotations

import json
import pathlib

import pytest

from anyconvert.pdf.document import PDFDocument
import benchmarks.run_benchmarks as bench_mod
from benchmarks.run_benchmarks import (
    DEFAULT_BASELINE_PATH,
    BenchmarkReport,
    BenchmarkResult,
    build_synthetic_benchmark_pdf,
    compare_with_baseline,
    format_regression_summary,
    main,
    run_benchmark_suite,
)


def test_build_synthetic_benchmark_pdf() -> None:
    pdf_bytes = build_synthetic_benchmark_pdf(12, include_tables=True, include_images=True)
    assert pdf_bytes.startswith(b"%PDF-1.4")
    with PDFDocument(pdf_bytes) as doc:
        assert doc.page_count == 12


def test_run_benchmark_suite_quick_and_real_pdf(tmp_path: pathlib.Path) -> None:
    real_pdf = tmp_path / "sample_real.pdf"
    real_pdf.write_bytes(build_synthetic_benchmark_pdf(4, include_tables=True, include_images=False))

    report = run_benchmark_suite(quick=True, jobs=2, pdf_paths=[real_pdf], target_format="txt")
    assert report.schema_version == "1.0"
    assert len(report.results) >= 11

    names = {r.name for r in report.results}
    assert "lexer_zero_copy_stream" in names
    assert "convert_docx_seq" in names
    assert "convert_docx_parallel" in names
    assert "real_pdf::sample_real::txt" in names

    for res in report.results:
        assert res.elapsed_sec > 0.0
        assert res.throughput_mb_s > 0.0
        assert res.pages_per_sec > 0.0
        assert res.peak_memory_mb >= 0.0

    # JSON round-trip & plain-text table formatting
    restored = BenchmarkReport.from_dict(report.to_dict())
    assert restored.anyconvert_version == report.anyconvert_version
    assert len(restored.results) == len(report.results)
    table = report.format_table()
    assert "MB/s" in table and "Pages/s" in table and "Peak MB" in table


def test_compare_with_baseline_statuses() -> None:
    base_res = BenchmarkResult("case_a", "conversion", 10, 1000, 1000, 1.0, 10.0, 100.0, 4.0)
    curr_pass = BenchmarkResult("case_a", "conversion", 10, 1000, 1000, 1.0, 9.5, 95.0, 4.1)
    curr_imp = BenchmarkResult("case_a", "conversion", 10, 1000, 1000, 0.5, 15.0, 150.0, 2.0)
    curr_reg = BenchmarkResult("case_a", "conversion", 10, 1000, 1000, 2.0, 5.0, 50.0, 8.0)

    def _wrap(res: BenchmarkResult) -> BenchmarkReport:
        return BenchmarkReport("1.0", "0.1.17", "3.13", "Linux", 4, "2026-12-27T00:00:00Z", [res])

    pass_findings = compare_with_baseline(_wrap(curr_pass), _wrap(base_res))
    assert all(f.status == "PASS" for f in pass_findings)

    imp_findings = compare_with_baseline(_wrap(curr_imp), _wrap(base_res))
    assert all(f.status == "IMPROVED" for f in imp_findings)

    reg_findings = compare_with_baseline(_wrap(curr_reg), _wrap(base_res))
    assert all(f.status == "REGRESSION" for f in reg_findings)
    summary = format_regression_summary(reg_findings)
    assert "[REGRESSION]" in summary and "Regressions: 3" in summary

    # Tiny memory fluctuation below min_memory_delta_mb does NOT trigger regression
    tiny_base = BenchmarkResult("tiny", "lexer", 1, 100, 100, 0.1, 10.0, 100.0, 0.05)
    tiny_curr = BenchmarkResult("tiny", "lexer", 1, 100, 100, 0.1, 10.0, 100.0, 0.10)
    tiny_findings = compare_with_baseline(_wrap(tiny_curr), _wrap(tiny_base), min_memory_delta_mb=0.25)
    mem_finding = next(f for f in tiny_findings if f.metric == "peak_memory_mb")
    assert mem_finding.status == "PASS"


def test_cli_save_baseline_and_regression_check(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir()
    (pdf_dir / "doc1.pdf").write_bytes(build_synthetic_benchmark_pdf(2, include_tables=False))
    base_file = tmp_path / "baseline.json"
    out_file = tmp_path / "report.json"

    # Measure once using real synthetic execution with --pdf-dir
    cached_report = run_benchmark_suite(
        quick=True,
        jobs=2,
        pdf_paths=[pdf_dir / "doc1.pdf"],
        target_format="docx",
    )
    monkeypatch.setattr(bench_mod, "run_benchmark_suite", lambda **_kw: cached_report)

    # Save baseline
    rc_save = main(["--quick", "--pdf-dir", str(pdf_dir), "--save-baseline", str(base_file), "-o", str(out_file)])
    assert rc_save == 0
    assert base_file.is_file() and out_file.is_file()
    _ = capsys.readouterr()

    # Check against same baseline -> passes
    rc_pass = main(["--quick", "--pdf-dir", str(pdf_dir), "--baseline", str(base_file), "--check-regression"])
    assert rc_pass == 0
    assert "Baseline Comparison" in capsys.readouterr().out

    # Inflate baseline throughput massively to force regression exit code 1
    data = json.loads(base_file.read_text(encoding="utf-8"))
    for item in data["results"]:
        item["throughput_mb_s"] = 10000.0
    base_file.write_text(json.dumps(data), encoding="utf-8")

    rc_fail = main(["--quick", "--baseline", str(base_file), "--check-regression", "--json"])
    assert rc_fail == 1
    parsed_stdout = json.loads(capsys.readouterr().out)
    assert parsed_stdout["schema_version"] == "1.0"


def test_committed_baseline_json_exists_and_is_valid() -> None:
    assert DEFAULT_BASELINE_PATH.is_file()
    report = BenchmarkReport.from_dict(json.loads(DEFAULT_BASELINE_PATH.read_text(encoding="utf-8")))
    assert report.schema_version == "1.0"
    names = {r.name for r in report.results}
    for expected in (
        "lexer_zero_copy_stream",
        "lazy_open_500p",
        "lru_stream_200p",
        "convert_docx_seq",
        "convert_docx_parallel",
        "convert_multi_format_docx",
        "convert_multi_format_html",
        "convert_multi_format_md",
        "convert_multi_format_pptx",
        "convert_multi_format_json",
    ):
        assert expected in names
