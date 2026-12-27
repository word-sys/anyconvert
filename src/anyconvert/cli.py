"""Command Line Interface (CLI) entrypoint for anyconvert."""

from __future__ import annotations

import argparse
import pathlib
import sys
from typing import Optional, Sequence, Union


def create_parser() -> argparse.ArgumentParser:
    """Create and configure the command-line argument parser.

    Returns:
        argparse.ArgumentParser: Configured argument parser instance.
    """
    from anyconvert import __version__

    parser = argparse.ArgumentParser(
        prog="anyconvert",
        description=(
            "anyconvert: Pure-Python enterprise-grade document conversion engine.\n"
            "Converts PDF documents into DOCX, PPTX, ODT, ODP, TXT, SVG, HTML, Markdown, EPUB, RTF, Typst, LaTeX, JSON AST, CSV, and XLSX."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument(
        "input",
        nargs="?",
        help="Path to the input document file (or folder of images) to convert.",
    )
    parser.add_argument(
        "extra_inputs",
        nargs="*",
        help="Additional input image files when combining multiple images into one document.",
    )
    parser.add_argument(
        "--from",
        "--source-format",
        dest="source_format",
        default=None,
        help="Explicit source format override (auto-detected from input extension or content by default).",
    )
    parser.add_argument(
        "-f",
        "--format",
        choices=["docx", "pptx", "odt", "odp", "txt", "svg", "html", "md", "epub", "rtf", "typst", "latex", "json", "csv", "xlsx", "pdf"],
        default="docx",
        help="Target document format.",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Path to save the converted output file. Defaults to input base name with target extension.",
    )
    parser.add_argument(
        "-m",
        "--mode",
        choices=["flow", "canvas"],
        default="flow",
        help="Conversion layout mode: 'flow' (semantic reflowable) or 'canvas' (fixed absolute coordinates).",
    )
    parser.add_argument(
        "-p",
        "--password",
        default="",
        help="Decryption password if the PDF is password-protected.",
    )
    parser.add_argument(
        "--extract-images",
        nargs="?",
        const="",
        default=None,
        metavar="DIR",
        help="Extract embedded images to DIR (defaults to 'images/' next to output) and link in Markdown, Typst, and LaTeX.",
    )
    parser.add_argument(
        "--table-index",
        type=int,
        default=None,
        metavar="INDEX",
        help="Extract only the N-th detected table (0-based index).",
    )
    parser.add_argument(
        "--export-tables-only",
        action="store_true",
        help="Export only detected tables (omit non-table prose or fallback text sheets).",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=1,
        metavar="N",
        help="Number of parallel worker processes for PDFs over 20 pages (0 = auto CPU count).",
    )
    parser.add_argument(
        "--list-converters",
        action="store_true",
        help="List all registered source-to-target converter pipelines and exit.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose diagnostic output.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Show program version and exit.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI execution entrypoint.

    Args:
        argv: Optional list of command-line arguments. If None, uses sys.argv[1:].

    Returns:
        int: Exit status code (0 for success, non-zero for error).
    """
    parser = create_parser()
    args = parser.parse_args(argv)

    if args.list_converters:
        from anyconvert.converters import get_default_registry

        sys.stdout.write(get_default_registry().format_converters_table() + "\n")
        return 0

    # Recover cleanly if user writes `--extract-images input.pdf` without flag argument
    if not args.input and isinstance(args.extract_images, str) and args.extract_images:
        candidate = pathlib.Path(args.extract_images)
        if candidate.is_file() or candidate.is_dir():
            args.input = args.extract_images
            args.extract_images = ""

    if args.jobs < 0:
        sys.stderr.write(f"Error: --jobs must be >= 0, got {args.jobs}.\n")
        return 1

    raw_inputs = ([args.input] if args.input else []) + list(args.extra_inputs or [])
    if not raw_inputs:
        parser.print_help(sys.stderr)
        return 1

    input_paths: list[pathlib.Path] = []
    for raw_item in raw_inputs:
        p = pathlib.Path(raw_item)
        if not p.exists():
            sys.stderr.write(f"Error: Input file '{raw_item}' not found.\n")
            return 1
        input_paths.append(p)

    first_path = input_paths[0]
    convert_input: Union[pathlib.Path, list[pathlib.Path]] = (
        first_path if len(input_paths) == 1 else input_paths
    )

    # Determine output path
    ext_map = {"typst": "typ", "latex": "tex"}
    fmt_lower = args.format.lower()
    if args.output:
        output_path = pathlib.Path(args.output)
    else:
        out_ext = ext_map.get(fmt_lower, fmt_lower)
        if len(input_paths) == 1 and first_path.is_dir():
            output_path = first_path.parent / f"{first_path.name}.{out_ext}"
        else:
            output_path = first_path.with_suffix(f".{out_ext}")

    extract_images_arg: Optional[Union[bool, str]] = None
    if args.extract_images is not None:
        extract_images_arg = True if args.extract_images == "" else args.extract_images

    if args.verbose:
        in_desc = ", ".join(str(p) for p in input_paths)
        sys.stderr.write(
            f"[anyconvert] Input: {in_desc}, Output: {output_path}, "
            f"Format: {args.format}, Mode: {args.mode}"
            + (f", ExtractImages: {args.extract_images or 'images'}" if extract_images_arg else "")
            + (f", TableIndex: {args.table_index}" if args.table_index is not None else "")
            + (", ExportTablesOnly: True" if args.export_tables_only else "")
            + (f", Jobs: {args.jobs}" if args.jobs != 1 else "")
            + "\n"
        )

    try:
        from anyconvert.api import convert
        from anyconvert.exceptions import AnyConvertError

        res_bytes = convert(
            input_path=convert_input,
            output_format=args.format,
            output_path=output_path,
            mode=args.mode,
            password=args.password,
            extract_images=extract_images_arg,
            table_index=args.table_index,
            export_tables_only=args.export_tables_only,
            source_format=args.source_format,
            jobs=args.jobs,
        )

        if args.verbose:
            sys.stderr.write(
                f"[anyconvert] Successfully converted {len(res_bytes)} bytes to '{output_path}'.\n"
            )
        return 0

    except AnyConvertError as err:
        sys.stderr.write(f"Conversion error: {err}\n")
        return 1
    except Exception as err:
        sys.stderr.write(f"Error: {err}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
