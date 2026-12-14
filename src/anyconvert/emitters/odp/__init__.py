"""ODP (OASIS OpenDocument Presentation) emitter conforming to ISO/IEC 26300."""

from __future__ import annotations

from anyconvert.emitters.odp.content import (
    ODP_VIEWBOX_SCALE,
    OdpSlideLayoutSpec,
    build_odp_master_page_xml,
    build_odp_page_layout_xml,
    build_odp_slide_layouts,
    compute_odp_page_orientation,
    format_odf_cm,
    render_vector_path_odp,
    svg_path_to_odf_viewbox,
)
from anyconvert.emitters.odp.emitter import OdpEmitter

__all__ = [
    "ODP_VIEWBOX_SCALE",
    "OdpEmitter",
    "OdpSlideLayoutSpec",
    "build_odp_master_page_xml",
    "build_odp_page_layout_xml",
    "build_odp_slide_layouts",
    "compute_odp_page_orientation",
    "format_odf_cm",
    "render_vector_path_odp",
    "svg_path_to_odf_viewbox",
]
