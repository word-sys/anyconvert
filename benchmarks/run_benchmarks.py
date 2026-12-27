"""Automated benchmarking suite and performance regression tracker for anyconvert.

Measures MB/s throughput, pages/sec, and peak traced memory across synthetic
stress workloads (zero-copy lexer, lazy 500-page open, bounded LRU streaming,
sequential vs. parallel conversion, multi-format emission) and optional
real-world PDF files, with JSON baseline storage and regression detection.

Usage:
    python benchmarks/run_benchmarks.py
    python benchmarks/run_benchmarks.py --save-baseline benchmarks/baseline.json
    python benchmarks/run_benchmarks.py --baseline benchmarks/baseline.json --check-regression
    python benchmarks/run_benchmarks.py --pdf /path/to/doc.pdf --pdf-dir /path/to/pdfs -f docx
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime
import gc
import json
import os
import pathlib
import platform
import sys
import time
import tracemalloc
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TypeVar
import zlib

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path and _SRC_DIR.is_dir():
    sys.path.insert(0, str(_SRC_DIR))

import anyconvert  # noqa: E402
from anyconvert.api import convert_bytes  # noqa: E402
from anyconvert.common.reader import ByteReader  # noqa: E402
from anyconvert.pdf.document import PDFDocument  # noqa: E402
from anyconvert.pdf.lexer import PDFLexer, TokenType  # noqa: E402

SCHEMA_VERSION = "1.0"
DEFAULT_BASELINE_PATH = pathlib.Path(__file__).resolve().parent / "baseline.json"
_MULTI_FORMATS: Tuple[str, ...] = ("docx", "html", "md", "pptx", "json")

T = TypeVar("T")


# ==============================================================================
# Data Models
# ==============================================================================


@dataclass(frozen=True, slots=True)
class BenchmarkResult:
    """Measured throughput, page rate, and memory metrics for one scenario."""

    name: str
    category: str
    pages: int
    input_bytes: int
    output_bytes: int
    elapsed_sec: float
    throughput_mb_s: float
    pages_per_sec: float
    peak_memory_mb: float
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize this result to a JSON-compatible dictionary."""
        return {
            "name": self.name,
            "category": self.category,
            "pages": self.pages,
            "input_bytes": self.input_bytes,
            "output_bytes": self.output_bytes,
            "elapsed_sec": round(self.elapsed_sec, 6),
            "throughput_mb_s": round(self.throughput_mb_s, 4),
            "pages_per_sec": round(self.pages_per_sec, 3),
            "peak_memory_mb": round(self.peak_memory_mb, 4),
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> BenchmarkResult:
        """Deserialize a BenchmarkResult from a parsed JSON dictionary."""
        raw_extra = data.get("extra", {})
        return cls(
            name=str(data["name"]),
            category=str(data["category"]),
            pages=int(data["pages"]),
            input_bytes=int(data["input_bytes"]),
            output_bytes=int(data["output_bytes"]),
            elapsed_sec=float(data["elapsed_sec"]),
            throughput_mb_s=float(data["throughput_mb_s"]),
            pages_per_sec=float(data["pages_per_sec"]),
            peak_memory_mb=float(data["peak_memory_mb"]),
            extra=dict(raw_extra) if isinstance(raw_extra, dict) else {},
        )


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    """Complete benchmark run report with environment metadata and results."""

    schema_version: str
    anyconvert_version: str
    python_version: str
    platform: str
    cpu_count: int
    timestamp_utc: str
    results: List[BenchmarkResult]

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the full report to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "anyconvert_version": self.anyconvert_version,
            "python_version": self.python_version,
            "platform": self.platform,
            "cpu_count": self.cpu_count,
            "timestamp_utc": self.timestamp_utc,
            "results": [r.to_dict() for r in self.results],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> BenchmarkReport:
        """Deserialize a BenchmarkReport from a parsed JSON dictionary."""
        raw_results = data.get("results", [])
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            anyconvert_version=str(data.get("anyconvert_version", "")),
            python_version=str(data.get("python_version", "")),
            platform=str(data.get("platform", "")),
            cpu_count=int(data.get("cpu_count", 1)),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            results=[BenchmarkResult.from_dict(item) for item in raw_results],
        )

    def format_table(self) -> str:
        """Render an aligned plain-text summary table of benchmark metrics."""
        lines: List[str] = [
            (
                f"anyconvert {self.anyconvert_version} Benchmark Report "
                f"(Python {self.python_version}, {self.platform}, {self.cpu_count} CPUs)"
            ),
            f"Timestamp (UTC): {self.timestamp_utc}",
            "",
            (
                f"{'Benchmark':<30} {'Pages':>6} {'Input KB':>10} "
                f"{'Time ms':>9} {'MB/s':>9} {'Pages/s':>10} {'Peak MB':>9}"
            ),
            "-" * 89,
        ]
        for r in self.results:
            input_kb = r.input_bytes / 1024.0
            time_ms = r.elapsed_sec * 1000.0
            lines.append(
                f"{r.name:<30} {r.pages:>6d} {input_kb:>10.1f} "
                f"{time_ms:>9.2f} {r.throughput_mb_s:>9.2f} "
                f"{r.pages_per_sec:>10.2f} {r.peak_memory_mb:>9.3f}"
            )
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class RegressionFinding:
    """Comparison outcome for a single benchmark metric against a baseline."""

    name: str
    metric: str
    baseline_value: float
    current_value: float
    delta_pct: float
    status: str  # 'PASS', 'IMPROVED', or 'REGRESSION'


# ==============================================================================
# Synthetic PDF Corpus Generator
# ==============================================================================


def build_synthetic_benchmark_pdf(
    num_pages: int,
    *,
    include_tables: bool = True,
    include_images: bool = False,
    lines_per_page: int = 16,
) -> bytes:
    """Generate a valid PDF 1.4 document for repeatable benchmarking."""
    objects: Dict[int, bytes] = {}
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    next_id = 4
    img_id: Optional[int] = None
    if include_images:
        img_id = next_id
        next_id += 1
        img_w, img_h = 32, 24
        pixels = bytearray(img_w * img_h * 3)
        for y in range(img_h):
            for x in range(img_w):
                off = (y * img_w + x) * 3
                pixels[off] = (x * 8) & 0xFF
                pixels[off + 1] = (y * 10) & 0xFF
                pixels[off + 2] = 180
        img_comp = zlib.compress(bytes(pixels), level=6)
        objects[img_id] = (
            f"<< /Type /XObject /Subtype /Image /Width {img_w} /Height {img_h} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
            f"/Length {len(img_comp)} >>\nstream\n".encode("ascii")
            + img_comp
            + b"\nendstream"
        )

    page_ids: List[int] = []
    for idx in range(num_pages):
        p_num = idx + 1
        cmds: List[str] = [
            "BT /F1 10 Tf 72 760 Td (anyconvert Benchmark Header) Tj ET",
            f"BT /F1 14 Tf 72 710 Td (Section {p_num}: Performance Summary) Tj ET",
        ]
        y_pos = 682
        for line_idx in range(lines_per_page):
            cmds.append(
                f"BT /F1 10 Tf 72 {y_pos} Td "
                f"(Page {p_num} line {line_idx + 1}: Deterministic benchmark payload text for parsing.) Tj ET"
            )
            y_pos -= 16

        if include_tables:
            # Simple 3-column vector grid table
            table_top = 390
            row_h = 22
            n_rows = 4
            col_xs = (72, 232, 392, 540)
            cmds.append("0.5 w 0 0 0 RG")
            for r in range(n_rows + 1):
                ry = table_top - r * row_h
                cmds.append(f"{col_xs[0]} {ry} m {col_xs[-1]} {ry} l S")
            for cx in col_xs:
                cmds.append(f"{cx} {table_top} m {cx} {table_top - n_rows * row_h} l S")
            for r in range(n_rows):
                ty = table_top - r * row_h - 15
                cmds.append(
                    f"BT /F1 9 Tf 80 {ty} Td (Metric {r + 1}) Tj ET"
                )
                cmds.append(
                    f"BT /F1 9 Tf 240 {ty} Td ({(p_num * 10) + r}) Tj ET"
                )
                cmds.append(
                    f"BT /F1 9 Tf 400 {ty} Td (OK) Tj ET"
                )

        if img_id is not None:
            cmds.append("q 120 0 0 90 72 180 cm /Im0 Do Q")

        cmds.append("BT /F1 9 Tf 72 40 Td (Benchmark Confidential Footer) Tj ET")
        cmds.append(f"BT /F1 9 Tf 500 40 Td ({p_num}) Tj ET")

        stream_raw = ("\n".join(cmds) + "\n").encode("ascii")
        stream_comp = zlib.compress(stream_raw, level=6)
        c_id = next_id
        p_id = next_id + 1
        next_id += 2

        objects[c_id] = (
            f"<< /Length {len(stream_comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + stream_comp
            + b"\nendstream"
        )
        res_xobj = f" /XObject << /Im0 {img_id} 0 R >>" if img_id is not None else ""
        objects[p_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >>{res_xobj} >> "
            f"/Contents {c_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(p_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    max_id = max(objects.keys())
    offsets: Dict[int, int] = {}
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


def _build_lexer_stream_payload(target_bytes: int) -> bytes:
    chunk = (
        b"q 1 0 0 1 72 720 cm BT /F1 12 Tf "
        b"(Zero-copy memoryview lexer benchmark payload text!) Tj "
        b"[(Hello ) -120 (World) 40 <486578>] TJ ET Q\n"
    )
    repeats = max(1, (target_bytes + len(chunk) - 1) // len(chunk))
    return chunk * repeats


# ==============================================================================
# Measurement Harness & Built-In Suite
# ==============================================================================


def _measure(
    name: str,
    category: str,
    *,
    pages: int,
    input_bytes: int,
    fn: Callable[[], Tuple[int, Dict[str, Any]]],
) -> BenchmarkResult:
    gc.collect()
    tracemalloc.start()
    start = time.perf_counter()
    try:
        output_bytes, extra = fn()
        elapsed = max(time.perf_counter() - start, 1e-9)
        _current, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    mb = input_bytes / (1024.0 * 1024.0)
    throughput = mb / elapsed if input_bytes > 0 else 0.0
    pps = pages / elapsed if pages > 0 else 0.0
    peak_mb = peak_bytes / (1024.0 * 1024.0)
    return BenchmarkResult(
        name=name,
        category=category,
        pages=pages,
        input_bytes=input_bytes,
        output_bytes=output_bytes,
        elapsed_sec=elapsed,
        throughput_mb_s=throughput,
        pages_per_sec=pps,
        peak_memory_mb=peak_mb,
        extra=extra,
    )


def run_benchmark_suite(
    *,
    quick: bool = False,
    jobs: Optional[int] = None,
    pdf_paths: Sequence[pathlib.Path] = (),
    target_format: str = "docx",
) -> BenchmarkReport:
    """Execute synthetic and optional real-world PDF benchmarks."""
    cpu_count = max(1, os.cpu_count() or 1)
    eff_jobs = min(4, cpu_count) if jobs is None else max(1, jobs)

    lexer_target = 256 * 1024 if quick else 1024 * 1024
    lazy_pages = 100 if quick else 500
    lru_pages = 60 if quick else 200
    conv_pages = 22 if quick else 40
    multi_pages = 6 if quick else 20

    results: List[BenchmarkResult] = []

    # 1. Zero-copy lexer stream throughput
    lex_payload = _build_lexer_stream_payload(lexer_target)

    def _bench_lexer() -> Tuple[int, Dict[str, Any]]:
        lexer = PDFLexer(ByteReader(lex_payload))
        count = 0
        while True:
            tok = lexer.next_token()
            if tok.type == TokenType.EOF:
                break
            count += 1
        return count, {"tokens": count}

    results.append(
        _measure(
            "lexer_zero_copy_stream",
            "lexer",
            pages=1,
            input_bytes=len(lex_payload),
            fn=_bench_lexer,
        )
    )

    # 2. Instant lazy PDFDocument open + single middle page access
    lazy_pdf = build_synthetic_benchmark_pdf(lazy_pages, include_tables=False, include_images=True, lines_per_page=8)

    def _bench_lazy_open() -> Tuple[int, Dict[str, Any]]:
        with PDFDocument(lazy_pdf) as doc:
            total = doc.page_count
            _ = doc.get_page(total // 2)
            cached = doc.resolver.cache_stats.object_count
        return total, {"cached_objects": cached}

    results.append(
        _measure(
            "lazy_open_500p" if not quick else "lazy_open_100p",
            "document",
            pages=lazy_pages,
            input_bytes=len(lazy_pdf),
            fn=_bench_lazy_open,
        )
    )

    # 3. Bounded LRU streaming across all pages
    lru_pdf = build_synthetic_benchmark_pdf(lru_pages, include_tables=False, include_images=False, lines_per_page=10)

    def _bench_lru_stream() -> Tuple[int, Dict[str, Any]]:
        total_bytes = 0
        evictions = 0
        with PDFDocument(lru_pdf, max_cache_objects=64, max_page_cache=32) as doc:
            for _idx, page in doc.iter_pages():
                total_bytes += len(doc.get_page_content_bytes(page))
            evictions = doc.resolver.cache_stats.object_evictions
        return total_bytes, {"evictions": evictions}

    results.append(
        _measure(
            "lru_stream_200p" if not quick else "lru_stream_60p",
            "document",
            pages=lru_pages,
            input_bytes=len(lru_pdf),
            fn=_bench_lru_stream,
        )
    )

    # 4 & 5. End-to-end DOCX conversion: sequential vs. parallel
    conv_pdf = build_synthetic_benchmark_pdf(conv_pages, include_tables=True, include_images=False, lines_per_page=14)

    def _bench_docx_seq() -> Tuple[int, Dict[str, Any]]:
        out = convert_bytes(conv_pdf, output_format="docx", jobs=1)
        return len(out), {"jobs": 1}

    results.append(
        _measure(
            "convert_docx_seq",
            "conversion",
            pages=conv_pages,
            input_bytes=len(conv_pdf),
            fn=_bench_docx_seq,
        )
    )

    def _bench_docx_par() -> Tuple[int, Dict[str, Any]]:
        out = convert_bytes(conv_pdf, output_format="docx", jobs=eff_jobs)
        return len(out), {"jobs": eff_jobs}

    results.append(
        _measure(
            "convert_docx_parallel",
            "conversion",
            pages=conv_pages,
            input_bytes=len(conv_pdf),
            fn=_bench_docx_par,
        )
    )

    # 6. Multi-format conversion suite on rich PDF (tables + images)
    multi_pdf = build_synthetic_benchmark_pdf(multi_pages, include_tables=True, include_images=True, lines_per_page=12)
    for fmt in _MULTI_FORMATS:
        def _bench_fmt(target_fmt: str = fmt) -> Tuple[int, Dict[str, Any]]:
            out = convert_bytes(multi_pdf, output_format=target_fmt, jobs=1)
            return len(out), {"format": target_fmt}

        results.append(
            _measure(
                f"convert_multi_format_{fmt}",
                "conversion",
                pages=multi_pages,
                input_bytes=len(multi_pdf),
                fn=_bench_fmt,
            )
        )

    # 7. Optional real-world PDF inputs
    for pdf_path in pdf_paths:
        raw = pdf_path.read_bytes()
        with PDFDocument(raw) as probe_doc:
            num_pages = probe_doc.page_count

        def _bench_real(pdf_data: bytes = raw) -> Tuple[int, Dict[str, Any]]:
            out = convert_bytes(pdf_data, output_format=target_format, jobs=eff_jobs)
            return len(out), {"format": target_format, "jobs": eff_jobs, "path": pdf_path.name}

        results.append(
            _measure(
                f"real_pdf::{pdf_path.stem}::{target_format}",
                "real_pdf",
                pages=num_pages,
                input_bytes=len(raw),
                fn=_bench_real,
            )
        )

    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return BenchmarkReport(
        schema_version=SCHEMA_VERSION,
        anyconvert_version=anyconvert.__version__,
        python_version=platform.python_version(),
        platform=f"{platform.system()}-{platform.machine()}",
        cpu_count=cpu_count,
        timestamp_utc=now_utc,
        results=results,
    )


# ==============================================================================
# Regression Tracking
# ==============================================================================


def compare_with_baseline(
    current: BenchmarkReport,
    baseline: BenchmarkReport,
    *,
    max_slowdown_pct: float = 35.0,
    max_memory_increase_pct: float = 35.0,
    min_memory_delta_mb: float = 0.25,
) -> List[RegressionFinding]:
    """Compare current metrics against a baseline report and flag regressions."""
    base_map: Dict[str, BenchmarkResult] = {r.name: r for r in baseline.results}
    findings: List[RegressionFinding] = []

    for curr in current.results:
        base = base_map.get(curr.name)
        if base is None:
            continue

        for metric in ("throughput_mb_s", "pages_per_sec"):
            b_val = float(getattr(base, metric))
            c_val = float(getattr(curr, metric))
            if b_val <= 0.0:
                continue
            delta_pct = ((c_val - b_val) / b_val) * 100.0
            if delta_pct < -max_slowdown_pct:
                status = "REGRESSION"
            elif delta_pct > 10.0:
                status = "IMPROVED"
            else:
                status = "PASS"
            findings.append(
                RegressionFinding(
                    name=curr.name,
                    metric=metric,
                    baseline_value=b_val,
                    current_value=c_val,
                    delta_pct=delta_pct,
                    status=status,
                )
            )

        b_mem = base.peak_memory_mb
        c_mem = curr.peak_memory_mb
        if b_mem > 0.0:
            mem_delta_mb = c_mem - b_mem
            mem_delta_pct = (mem_delta_mb / b_mem) * 100.0
            if mem_delta_pct > max_memory_increase_pct and mem_delta_mb >= min_memory_delta_mb:
                status = "REGRESSION"
            elif mem_delta_pct < -10.0 and (-mem_delta_mb) >= min_memory_delta_mb:
                status = "IMPROVED"
            else:
                status = "PASS"
            findings.append(
                RegressionFinding(
                    name=curr.name,
                    metric="peak_memory_mb",
                    baseline_value=b_mem,
                    current_value=c_mem,
                    delta_pct=mem_delta_pct,
                    status=status,
                )
            )

    return findings


def format_regression_summary(findings: Sequence[RegressionFinding]) -> str:
    """Render a plain-text summary of regression comparison findings."""
    if not findings:
        return "No matching baseline entries found."
    regressions = [f for f in findings if f.status == "REGRESSION"]
    improved = [f for f in findings if f.status == "IMPROVED"]
    lines: List[str] = [
        "Baseline Comparison",
        "===================",
        f"Checks: {len(findings)} | Improved: {len(improved)} | Regressions: {len(regressions)}",
    ]
    for f in findings:
        if f.status != "PASS":
            lines.append(
                f"  [{f.status}] {f.name} ({f.metric}): "
                f"{f.baseline_value:.3f} -> {f.current_value:.3f} ({f.delta_pct:+.1f}%)"
            )
    return "\n".join(lines)


# ==============================================================================
# CLI Entrypoint
# ==============================================================================


def create_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for benchmarks/run_benchmarks.py."""
    parser = argparse.ArgumentParser(
        prog="run_benchmarks",
        description="Automated benchmark suite and regression tracker for anyconvert.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run scaled-down fast benchmark profile.",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        help="Worker count for parallel conversion benchmarks (default: min(4, cpu_count)).",
    )
    parser.add_argument(
        "--pdf",
        nargs="+",
        default=[],
        metavar="PATH",
        help="One or more real-world PDF files to benchmark.",
    )
    parser.add_argument(
        "--pdf-dir",
        default=None,
        metavar="DIR",
        help="Directory of real-world .pdf files to benchmark.",
    )
    parser.add_argument(
        "-f",
        "--format",
        default="docx",
        help="Target output format for real-world PDF benchmarks.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        metavar="PATH",
        help="Write benchmark report JSON to PATH.",
    )
    parser.add_argument(
        "--save-baseline",
        nargs="?",
        const=str(DEFAULT_BASELINE_PATH),
        default=None,
        metavar="PATH",
        help="Save benchmark report as baseline JSON (defaults to benchmarks/baseline.json).",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="PATH",
        help="Compare results against baseline JSON file.",
    )
    parser.add_argument(
        "--check-regression",
        action="store_true",
        help="Exit non-zero if any regression exceeds threshold against baseline.",
    )
    parser.add_argument(
        "--max-slowdown",
        type=float,
        default=35.0,
        metavar="PCT",
        help="Maximum allowed throughput / pages-per-sec slowdown percentage.",
    )
    parser.add_argument(
        "--max-mem-increase",
        type=float,
        default=35.0,
        metavar="PCT",
        help="Maximum allowed peak memory increase percentage.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON report to stdout instead of formatted table.",
    )
    return parser


def _collect_pdf_paths(args: argparse.Namespace) -> List[pathlib.Path]:
    paths: List[pathlib.Path] = []
    for raw in args.pdf:
        p = pathlib.Path(raw)
        if not p.is_file():
            raise FileNotFoundError(f"PDF file not found: {p}")
        paths.append(p)
    if args.pdf_dir is not None:
        d = pathlib.Path(args.pdf_dir)
        if not d.is_dir():
            raise FileNotFoundError(f"PDF directory not found: {d}")
        for entry in sorted(d.iterdir()):
            if entry.is_file() and entry.suffix.lower() == ".pdf":
                paths.append(entry)
    return paths


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for the benchmark suite."""
    parser = create_parser()
    args = parser.parse_args(argv)

    try:
        pdf_paths = _collect_pdf_paths(args)
    except FileNotFoundError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    report = run_benchmark_suite(
        quick=args.quick,
        jobs=args.jobs,
        pdf_paths=pdf_paths,
        target_format=args.format,
    )

    if args.output:
        out_path = pathlib.Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")

    if args.save_baseline is not None:
        base_path = pathlib.Path(args.save_baseline)
        base_path.parent.mkdir(parents=True, exist_ok=True)
        base_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")

    if args.json:
        sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    else:
        sys.stdout.write(report.format_table() + "\n")

    baseline_arg = args.baseline
    if baseline_arg is None and args.check_regression and DEFAULT_BASELINE_PATH.is_file():
        baseline_arg = str(DEFAULT_BASELINE_PATH)

    if baseline_arg is not None:
        b_path = pathlib.Path(baseline_arg)
        if not b_path.is_file():
            sys.stderr.write(f"Error: Baseline file not found: {b_path}\n")
            return 1
        baseline_report = BenchmarkReport.from_dict(json.loads(b_path.read_text(encoding="utf-8")))
        findings = compare_with_baseline(
            report,
            baseline_report,
            max_slowdown_pct=args.max_slowdown,
            max_memory_increase_pct=args.max_mem_increase,
        )
        if not args.json:
            sys.stdout.write("\n" + format_regression_summary(findings) + "\n")
        if args.check_regression and any(f.status == "REGRESSION" for f in findings):
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
