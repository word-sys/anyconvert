"""DOCX (WordprocessingML) emitter conforming to ISO/IEC 29500."""

from __future__ import annotations

from anyconvert.emitters.docx.drawing import (
    render_vector_block_flow,
    render_vector_run_canvas,
    svg_path_to_drawingml,
)
from anyconvert.emitters.docx.emitter import DocxEmitter
from anyconvert.emitters.docx.styles import (
    METRIC_FONT_FALLBACKS,
    FontFallbackSpec,
    build_font_table_xml,
    build_odf_font_face_decls_xml,
    compute_run_tracking_adjustment,
    estimate_fallback_text_width_pt,
    resolve_font_fallback,
)

__all__ = [
    "DocxEmitter",
    "FontFallbackSpec",
    "METRIC_FONT_FALLBACKS",
    "build_font_table_xml",
    "build_odf_font_face_decls_xml",
    "compute_run_tracking_adjustment",
    "estimate_fallback_text_width_pt",
    "render_vector_block_flow",
    "render_vector_run_canvas",
    "resolve_font_fallback",
    "svg_path_to_drawingml",
]
