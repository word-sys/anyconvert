# Changelog

All notable changes to this project will be documented in this file.

## [0.1.17] - 2026-12-26

### Added
- **Universal Bidirectional Converter Registry & Dispatcher (`anyconvert.converters`)**: Added unified hub-and-spoke and direct converter registry (`ConverterRegistry`, `ConverterRoute`, `ConversionOptions`, `detect_source_format`, `normalize_format`, `build_default_registry`, `get_default_registry`, `reset_default_registry`) with `--list-converters` and `--from`/`--source-format` CLI flags and `list_converters()` Python API.
- **Markdown-to-Document Converter (`md_to_ir.py`)**: Pure-Python CommonMark + GFM parser (`markdown_to_document_ir`, `parse_inline_markdown`) supporting YAML frontmatter, ATX/Setext headings, inline styling/links/escapes, fenced code, blockquotes, lists/task checklists, GFM pipe tables, local/Data URI images, and spatial pagination into all 15 target formats.
- **DOCX-to-Document Converter (`docx_to_ir.py`)**: Pure-Python WordprocessingML parser (`docx_to_document_ir`) extracting core metadata, style inheritance (`word/styles.xml`), numbering definitions (`word/numbering.xml`), sections/headers/footers, paragraphs/runs/hyperlinks/drawings, tracked changes, page breaks, and tables (with `gridSpan`, `vMerge` consolidation, shading, borders, and nested tables).
- **HTML5-to-Document Converter (`html_to_ir.py`)**: Pure-Python `html.parser` DOM parser (`html_to_document_ir`) with BOM/meta charset decoding, implicit tag auto-closing, metadata extraction, semantic headings/lists/tables/blockquotes/pre/dl/hr, inline CSS overrides, Base64/SVG Data URIs, local images, inline SVG serialization, and `HTMLEmitter` round-trip support.
- **Image-to-Document & Image-to-PDF 1.4 Converter (`image_to_ir.py`)**: Pure-Python image header probing (PNG, JPEG, WebP, BMP, GIF, TIFF, SVG), uncompressed BMP-to-PNG transcoding (8/24/32-bit), natural folder sorting, multi-image CLI input (`extra_inputs`), adaptive/fixed page sizing, and direct multi-page PDF 1.4 generation (`images_to_pdf`, `document_ir_images_to_pdf`) with `/DCTDecode`, `/FlateDecode` (including `/SMask` alpha), and `/JPXDecode`.
- **Advanced Multilingual Typography & Font Subsystems (`anyconvert.typography`)**: Added pure-Python UAX #9 bidirectional reordering (`bidi.py`), Arabic cursive joining and Presentation Forms shaping/unshaping (`shaping.py`), CJK classification and Kinsoku Shori line breaking (`cjk.py`), OpenType `GSUB`/`GPOS`/`kern`/`post` parsing in `sfnt.py`, and cross-platform metric-compatible font fallback tables (`word/fontTable.xml` and ODF `<office:font-face-decls>`) with character tracking/width micro-adjustments.

### Changed
- **Zero-Copy `memoryview` Overhaul in `ByteReader` & `PDFLexer`**: Backed `ByteReader` with read-only 1D `memoryview`s, added 256-byte `PDF_WS_TABLE`/`PDF_DELIM_TABLE`/`PDF_STOP_TABLE` lookup tables, eliminated buffer copies in `match()`/`find()`/`rfind()`/`sub_reader()` (with bounded 64 KiB chunked fallback for external views), added zero-copy literal string, hex string, name cache, numeric, and `scan_stream_bounds()` fast paths in `PDFLexer`, and updated `PDFParser`, `ContentInterpreter`, and `SecurityHandler` to consume `memoryview` cleanly.
- **CLI & API Format Expansion**: Added `pdf` to `SUPPORTED_FORMATS` and CLI `-f/--format` choices, plus multi-file positional `extra_inputs` for combining multiple images or screenshot folders into a single document.

---

## [0.1.16] - 2026-12-20

### Added
- **Dynamic Slide Dimensions & Vertical / Portrait Support (PPTX & ODP)**: Added `anyconvert.emitters.pptx.slides` (`SlideDimensions`, `SlideTransform`, `compute_slide_dimensions`, `compute_slide_transform`) and ODP layout specs (`OdpSlideLayoutSpec`, `build_odp_slide_layouts`, `build_odp_page_layout_xml`, `build_odp_master_page_xml`) preserving portrait, landscape (4:3, 16:9, 16:10), square, and custom aspect ratios with PowerPoint `[1 in, 56 in]` EMU bounds clamping and per-dimension ODP master pages.
- **ODF Centimeter Coordinate Primitives & Presentation Overhaul Test Suite**: Added `PT_TO_CM`, `pt_to_cm` (`anyconvert.emitters.base`), `format_odf_cm`, and `svg_path_to_odf_viewbox` (`anyconvert.emitters.odp.content`), plus comprehensive regression suite `tests/test_presentation_overhaul.py` covering vertical/horizontal/custom/mixed slides, vector geometry, multi-image embedding (PNG, JPEG, GIF, TIFF, SVG, WebP, JP2), headers/footers, spanned tables, and end-to-end PDF-to-PPTX/ODP conversion.

### Fixed
- **PPTX Master Slide & Blank Layout Synthesis**: Generated clean placeholder-free `slideMaster1.xml`, blank `slideLayout1.xml` (`type="blank" preserve="1" showMasterSp="0"`), `<p:defaultTextStyle>`, `presProps.xml`, `viewProps.xml`, and `tableStyles.xml`, fixed DrawingML paragraph alignment values (`l`/`r` instead of `left`/`right`), zeroed text box insets, and added `OPCPackage.validate_relationships()`.
- **PPTX Vector Artwork, Pen Annotations & 4-Layer Z-Order**: Upgraded `anyconvert.emitters.pptx.shapes` with full SVG path parsing (`M`/`m`, `L`/`l`, `H`/`h`, `V`/`v`, `C`/`c`, `Q`/`q`, `Z`/`z`, compact syntax, implicit polylines), `<a:quadBezTo>`, strict ISO/IEC 29500-1 `CT_LineProperties` child order, arrow endings, and 4-layer z-order rendering (background vectors, images, text/tables, foreground pen strokes/underlines/highlighters).
- **ODP Multi-Page Coordinate Alignment & LibreOffice Impress Compatibility**: Standardized all ODP slide layouts, frames, paragraph margins, images, tables, column widths, and vector strokes to ODF centimeters (`cm`), normalized `<draw:path>` to integer `svg:viewBox` coordinates, added `<office:font-face-decls>` in both `content.xml` and `styles.xml`, explicit `#ffffff` `dp1` background and `Dash1` stroke-dash definitions, deterministic shape names, `<text:line-break/>` handling, JP2/JPX PNG transcoding, and 4-layer z-order rendering.
- **Strict Type Annotation (`mypy --strict`)**: Added explicit type annotation for `empty_dict` in `tests/test_ir_builder_validator.py`.

---

## [0.1.15] - 2026-11-24

### Changed
- **License Migration to Apache-2.0**: Relicensed `anyconvert` from `GPL-3.0-or-later` to **Apache License, Version 2.0 (`Apache-2.0`)**, updating `LICENSE`, `pyproject.toml` trove classifiers, `anyconvert.__license__`, and `README.md`.

---

## [0.1.14] - 2026-11-24

### Added
- **DocumentIR JSON AST Engine (`-f json`)**: Added pure-Python RFC 8259 JSON AST serializer, deserializer, and strict schema validator (`anyconvert.ir.serializer`, `JsonEmitter`) encoding full document trees (page geometry, margins, headers/footers, bounding boxes, fonts, RGBA + hex colors, styled runs, nested tables, vector paths, and Base64-encoded images with `include_images=False` option for lightweight AI/RAG pipelines). Exposed `DocumentIR.to_json()`, `to_dict()`, `DocumentIR.from_json()`, and `DocumentIR.from_dict()` convenience methods alongside `-f json` in CLI and Python API.
- **High-Precision Table Extraction & RFC 4180 CSV Emitter (`-f csv`)**: Added `CsvEmitter` and `extract_tables_from_ir()` (`anyconvert.emitters.csv`) with 2D occupancy-grid `col_span`/`row_span` normalization, automatic multi-page continuous table merging with repeated-header deduplication, multi-table indexing, nested cell flattening, and strict RFC 4180 CRLF quoting (with configurable delimiter and optional UTF-8 BOM).
- **Zero-Dependency XLSX Spreadsheet Generator (`-f xlsx`)**: Added pure-Python ISO/IEC 29500-2 SpreadsheetML packager (`anyconvert.packaging.xlsx.XLSXPackage`) and emitter (`anyconvert.emitters.xlsx.XlsxEmitter`) generating native Excel and LibreOffice Calc `.xlsx` workbooks with multi-sheet table export, deduplicated `xl/sharedStrings.xml`, IEEE-754 numeric cell typing (preserving leading-zero string codes), auto-computed `<cols>` column widths, header/data cell styling, and validated non-overlapping `<mergeCells><mergeCell ref="..."/></mergeCells>` ranges.
- **Flexible Table Extraction Flags (`--table-index`, `--export-tables-only`)**: Added `--table-index INDEX` and `--export-tables-only` to CLI and Python API (`convert()`, `convert_bytes()`) supporting targeted table extraction and table-only filtering across CSV, XLSX, JSON AST, Markdown, HTML, and document emitters.

### Changed
- **CLI & API Format Expansion**: Registered `json`, `csv`, and `xlsx` across `SUPPORTED_FORMATS`, `_get_emitter()`, and CLI `-f/--format` choices (15 supported target formats total).

---

## [0.1.13] - 2026-11-22

### Added
- **RTF 1.9.1 Rich Text Format Emitter (`-f rtf`)**: Added pure-Python RTF 1.9.1 generator (`RtfEmitter`) with complete header tables (`\fonttbl`, `\colortbl`, `\stylesheet`, `\info`), full Unicode & multi-script ANSI codepage fallback encoding (`\uN\'xx` with automatic Windows codepage detection for Turkish `cp1254`, Cyrillic `cp1251`, Greek `cp1253`, Central European `cp1250`, Arabic, Hebrew, and CJK), styled paragraph and run formatting (`\s0`–`\s10`, margins, indents, alignment, lists), 2D occupancy-tracked RTF tables (`\trowd`, `\cellx`, `col_span` merged widths, `row_span` `\clvmgf`/`\clvmrg`, borders, and cell shading), and inline hex-encoded PNG/JPEG picture embedding (`\pict\pngblip` / `\pict\jpegblip`) with pure-Python header dimension parsing.
- **Typst Academic Document Emitter (`-f typst`)**: Added native `.typ` emitter (`TypstEmitter`) generating clean, `typst compile`-ready documents with `#set document(...)`, `#set page(...)`, `#set text(...)`, `#set par(...)`, headings (`=`–`======`), idiomatic inline formatting (`*bold*`, `_italic_`, `` `code` ``, `#underline`, `#strike`, `#link`), grouped lists and fenced raw code blocks, occupancy-tracked native `#table(...)` (`columns`, auto-detected `align`, `table.header(...)`, `table.cell(colspan/rowspan/fill)`), and project-relative image extraction via `--extract-images`.
- **LaTeX Academic Document Emitter (`-f latex`)**: Added native `.tex` emitter (`LatexEmitter`) generating compilable LaTeX documents with modal base font sizing (`\documentclass[10pt|11pt|12pt]{article}`), UTF-8/T1 encoding, `\usepackage{geometry}`, `\usepackage{graphicx}`, `\usepackage{booktabs}`, `\usepackage{xcolor}`, `\usepackage[hidelinks]{hyperref}`, conditional loading of `amsmath,amssymb`, `multirow`, `colortbl`, `ulem`, and `fancyhdr`, balanced nested `itemize`/`enumerate` lists, `verbatim` code blocks, publication-quality `booktabs` tables, and figure extraction via `--extract-images`.
- **Mathematical Formula & Symbol Heuristics**: Added dedicated math extraction modules (`emitters/latex/math.py` and `emitters/typst/math.py`) detecting superscript/subscript baseline shifts (both explicit `baseline_offset` and geometric bounding-box displacement), decoding legacy `Symbol`, `CMSY`, `CMMI`, `CMEX`, and `MSBM` math fonts alongside Unicode Greek and math operators, and emitting clean inline LaTeX (`$x^2$`, `$\alpha + \beta \le \gamma$`, `$\mathcal{L}$`, `$\mathbb{R}$`) and Typst (`$x^2$`, `$alpha + beta <= gamma$`, `$cal(L)$`, `$RR$`) formulas while preserving prose ordinals and footnotes.

### Changed
- **CLI & API Academic & Rich-Text Integration**: Registered `rtf`, `typst` (default `.typ`, alias `typ`), and `latex` (default `.tex`, alias `tex`) across `SUPPORTED_FORMATS`, Python API (`convert`, `convert_bytes`), and CLI (`-f rtf`, `-f typst`, `-f latex`), and extended `--extract-images [DIR]` relative asset linking to Typst and LaTeX alongside Markdown.

---

## [0.1.12] - 2026-11-19

### Added
- **EPUB 3.3 E-Book Generation Engine (`-f epub`)**: Added zero-dependency W3C EPUB 3.3 digital book emitter (`EpubEmitter`) with OCF 3.3 ZIP container packaging (`mimetype` uncompressed at byte offset 0, `META-INF/container.xml`, `OEBPS/` directory structure), OPF 3.0 `content.opf` with Dublin Core metadata and UTC `dcterms:modified`, hierarchical H1–H3 `nav.xhtml` plus legacy DAISY `toc.ncx` fallback for Kindle/Kobo, automatic chapter splitting at `H1` or page boundaries, embedded typography, packaged images, and inline SVG support.
- **Markdown / GFM Emitter (`-f md`)**: Dedicated Markdown generation engine supporting CommonMark and GitHub Flavored Markdown dialects, ATX headings (`#`–`######`), inline rich text styling, 2D GFM table matrix formatting (`col_span`/`row_span` normalization, multi-line `<br>` escaping, automatic `:---` / `:---:` / `---:` alignment detection), fenced code blocks with language hints and backtick fence escaping, and extended GFM task lists (Unicode ballot boxes, checkmarks, radio buttons).
- **YAML Frontmatter & PDF Date Normalization**: Added pure-Python YAML frontmatter generator (`title`, `author`, `description`, `keywords`, `date`, `lastmod`, `creator`, `producer`) ready for Hugo, Jekyll, Docusaurus, and VitePress, alongside ISO 8601 PDF date parsing (`parse_pdf_date()`).
- **Image Asset Extraction Mode (`--extract-images [DIR]`)**: Added CLI option and Python API `extract_images` parameter to write embedded JPEG, PNG, and WebP assets to disk and link them cleanly in Markdown (`![alt](images/img_1.jpeg)`).
- **Unicode Box-Drawing Plaintext Canvas (`-f txt -m canvas`)**: Upgraded the 2D character grid emitter with directional junction-merging Unicode box-drawing characters (`┌─┐│└─┘┬┴├┤┼`) for table borders, `col_span` cells, image frames, and vector SVG paths (with optional ASCII fallback).

### Changed
- **CLI & API Format Expansion**: Added `md` and `epub` to supported formats in CLI (`-f md`, `-f epub`) and Python API (`output_format="md"`, `output_format="epub"`), and refactored `TxtFlowEmitter` to subclass `MarkdownEmitter(include_frontmatter=False)`.

### Fixed
- **PDF `/Info` Metadata Extraction**: Enhanced `PDFDocument.get_metadata()` to dereference indirect `/Info` string references (`PDFIndirectRef`), decrypt encrypted metadata strings, strip null bytes, and normalize `CreationDate`/`ModDate` values.

---

## [0.1.11] - 2026-10-29

### Added
- **HTML5 Emitter Module**: Added zero-dependency HTML5 document conversion engine supporting both reflowable semantic documents (`--mode flow`) and pixel-accurate fixed visual canvas layouts (`--mode canvas`).
- **Semantic HTML5 Flow Mode**: Automatic extraction and rendering of semantic HTML5 tags (`<article>`, `<header>`, `<footer>`, `<h1>`–`<h6>`, `<ul class="flow-list">`, `<ol class="flow-list">`, and `<table class="pure-table">`).
- **Pixel-Accurate HTML5 Canvas Mode**: Coordinate-positioned absolute layout engine (`position: absolute; left: ...pt; top: ...pt;`) with layered SVG vector rendering, font styling, tracking, and affine matrix transforms.
- **Single-File Self-Contained HTML Packaging**: Inlining of all raster assets as Base64 Data URIs (`data:{mime};base64,...`), embedded vector paths, metadata meta tags, and zero-telemetry offline Content-Security-Policy (`<meta http-equiv="Content-Security-Policy">`).
- **Standalone SVG Page Exporter**: Implemented native SVG vector exporter (`-f svg`) generating standalone scalable `.svg` pages with vector curves, embedded images, text runs, and table outlines.
- **WebP Image Format Support**: Native detection, decoding, and embedding of RIFF/WebP images across target containers.

### Changed
- **Unified Emitter Test Suite Consolidation**: Streamlined and merged fragmented test suites into cohesive emitter test modules (`test_emitters_html.py`, `test_emitters_docx_pptx.py`, `test_emitters_odt_odp.py`, `test_image_filters.py`).
- **CLI & API Integration**: Added `html` and `svg` to top-level format targets in CLI (`-f html`, `-f svg`) and Python API (`output_format="html"`, `output_format="svg"`).

### Fixed
- **Native PowerPoint Vector Graphics & Shapes (DrawingML)**: Resolved README Known Issue #2 by mapping `VectorBlock` paths to PowerPoint DrawingML custom shapes (`<p:sp><p:spPr><a:custGeom>`). Hand-drawn pen markups, lines, arrows, and shapes now display accurately in PPTX presentations.
- **Native Word & ODF Vector Graphics Translation**: Implemented native DrawingML `<wps:wsp>` shapes for DOCX and native `<draw:path svg:d="..." draw:style-name="...">` for LibreOffice Writer (ODT) and Impress (ODP).
- **PDF Vector Path Parser Overhaul**: Decomposed cubic Bézier curves (`c`, `v`, `y`), subpath moves, rectangles, and closepath operators with full stroke/fill color, line join, line cap, and dash pattern preservation.

---

## [0.1.10] - 2026-10-28

### Added
- **JPXDecode (JPEG 2000) Stream Parser**: Codestream detection, header extraction, JP2 container wrapping, and pass-through transcode support.
- **JBIG2 Decompression Engine**: Support for generic region decoding, MMR arithmetic decoding, and multi-page stream parsing.
- **CCITTFaxDecode Support**: Pure-Python ITU-T Group 3 (1D/2D) and Group 4 (2D) decompression for bi-level raster scans.
- **PDF Typography & ToUnicode CMap Engine**: CIDFont width extraction, dynamic `/Differences` re-encoding, and Type 1/CFF font interpretation.
