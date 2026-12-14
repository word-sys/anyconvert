"""ODF content generation and vector path translation for ODP (OpenDocument Presentation).

Adheres to OASIS OpenDocument v1.2 / v1.3 Part 1 §10.3 (Vector Graphics) and §20 (Style Properties):
- Converts PDF point coordinates to exact ODF centimeter coordinates (cm) across slide
  layouts, master pages, text frames, images, tables, and vector geometry.
- Maps VectorBlock SVG paths (M/m, L/l, H/h, V/v, C/c, Q/q, Z/z) into ODF <draw:path>
  elements with normalized integer svg:viewBox user coordinates per OASIS ODF 1.3 §19.575.
- Generates automatic graphic styles preserving stroke colors, stroke width, alpha opacity,
  line caps, line joins, dash patterns, and fill colors.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.emitters.base import PT_TO_CM, pt_to_cm, xml_escape
from anyconvert.emitters.pptx.shapes import (
    compute_path_bounds,
    is_foreground_annotation,
    parse_svg_path_commands,
)
from anyconvert.ir.model import DocumentPage, VectorBlock

# Integer user-unit resolution per PDF point for ODF svg:viewBox (1/100th pt)
ODP_VIEWBOX_SCALE: int = 100


def format_odf_cm(pt: float, *, clamp_min: Optional[float] = None) -> str:
    """Format a PDF point value as an ODF centimeter attribute string (e.g., '25.400cm')."""
    if clamp_min is not None:
        pt = max(clamp_min, pt)
    cm = pt_to_cm(pt)
    if abs(cm) < 0.0005:
        cm = 0.0
    return f"{cm:.3f}cm"


@dataclass(frozen=True, slots=True)
class OdpSlideLayoutSpec:
    """Page layout and master-page specification for an ODP slide dimension."""

    layout_name: str
    master_name: str
    width_pt: float
    height_pt: float
    orientation: str  # 'portrait' or 'landscape'

    @property
    def width_cm(self) -> float:
        """Slide width in ODF centimeters."""
        return pt_to_cm(self.width_pt)

    @property
    def height_cm(self) -> float:
        """Slide height in ODF centimeters."""
        return pt_to_cm(self.height_pt)


def compute_odp_page_orientation(width_pt: float, height_pt: float) -> str:
    """Return OASIS ODF style:print-orientation ('portrait' or 'landscape')."""
    return "portrait" if height_pt > width_pt + 1.0 else "landscape"


def build_odp_slide_layouts(
    pages: Sequence[DocumentPage],
) -> Tuple[List[OdpSlideLayoutSpec], List[str]]:
    """Build deduplicated ODP page-layout/master-page specs and per-page master names.

    Each distinct (width, height) pair across the document receives its own
    <style:page-layout> and <style:master-page> so portrait, landscape, square,
    and mixed-orientation slides render with exact aspect ratios in LibreOffice Impress.
    """
    layouts: List[OdpSlideLayoutSpec] = []
    seen: Dict[Tuple[float, float], str] = {}
    page_masters: List[str] = []

    for page in pages:
        w = max(1.0, round(float(page.width), 2))
        h = max(1.0, round(float(page.height), 2))
        key = (w, h)
        if key not in seen:
            idx = len(layouts) + 1
            layout_name = f"PM{idx}"
            master_name = "Default" if idx == 1 else f"MasterPage{idx}"
            orientation = compute_odp_page_orientation(w, h)
            layouts.append(
                OdpSlideLayoutSpec(
                    layout_name=layout_name,
                    master_name=master_name,
                    width_pt=w,
                    height_pt=h,
                    orientation=orientation,
                )
            )
            seen[key] = master_name
        page_masters.append(seen[key])

    return layouts, page_masters


def build_odp_page_layout_xml(spec: OdpSlideLayoutSpec) -> str:
    """Generate an ODF <style:page-layout> element with centimeter dimensions."""
    return (
        f'    <style:page-layout style:name="{spec.layout_name}">\n'
        f'      <style:page-layout-properties fo:page-width="{format_odf_cm(spec.width_pt)}" '
        f'fo:page-height="{format_odf_cm(spec.height_pt)}"\n'
        f'                                    style:print-orientation="{spec.orientation}"\n'
        f'                                    style:num-format="1"\n'
        f'                                    fo:margin-top="0cm" fo:margin-bottom="0cm"\n'
        f'                                    fo:margin-left="0cm" fo:margin-right="0cm"/>\n'
        f'    </style:page-layout>'
    )


def build_odp_master_page_xml(
    spec: OdpSlideLayoutSpec,
    page_style_name: str = "dp1",
) -> str:
    """Generate an ODF <style:master-page> referencing its page layout and background style."""
    return (
        f'    <style:master-page style:name="{spec.master_name}" '
        f'style:page-layout-name="{spec.layout_name}" '
        f'draw:style-name="{page_style_name}"/>'
    )


def _color_to_odf(color: Color) -> str:
    """Format Color instance as 6-digit hex code with leading hash."""
    return f"#{color.r:02x}{color.g:02x}{color.b:02x}"


def _odf_linecap(line_cap: int) -> str:
    """Map PDF line cap integer to ODF/SVG stroke-linecap string."""
    if line_cap == 1:
        return "round"
    if line_cap == 2:
        return "square"
    return "butt"


def _odf_linejoin(line_join: int) -> str:
    """Map PDF line join integer to ODF/SVG stroke-linejoin string."""
    if line_join == 1:
        return "round"
    if line_join == 2:
        return "bevel"
    return "miter"


def svg_path_to_odf_viewbox(
    svg_path: str,
    bbox: BoundingBox,
    *,
    stroke_width: float = 0.0,
    slide_width: float = 720.0,
    slide_height: float = 540.0,
) -> Optional[Tuple[float, float, float, float, int, int, str]]:
    """Normalize SVG path commands into ODF integer viewBox user coordinates.

    Returns:
        Tuple of (x_pt, y_pt, width_pt, height_pt, viewbox_w, viewbox_h, normalized_d)
        or None if the path has no drawable commands.
    """
    commands = parse_svg_path_commands(svg_path)
    if not commands:
        return None

    path_bounds = compute_path_bounds(commands)
    sw = max(0.5, stroke_width)

    if bbox.width > 0.0 or bbox.height > 0.0:
        vx0 = bbox.x0
        vy0 = bbox.y0
        vw = max(sw, bbox.width)
        vh = max(sw, bbox.height)
    elif path_bounds is not None:
        vx0 = path_bounds.x0
        vy0 = path_bounds.y0
        vw = max(sw, path_bounds.width)
        vh = max(sw, path_bounds.height)
    else:
        vx0 = 0.0
        vy0 = 0.0
        vw = max(1.0, slide_width)
        vh = max(1.0, slide_height)

    def _sx(x: float) -> int:
        return int(round((x - vx0) * ODP_VIEWBOX_SCALE))

    def _sy(y: float) -> int:
        return int(round((y - vy0) * ODP_VIEWBOX_SCALE))

    d_parts: List[str] = []
    for cmd, args in commands:
        if cmd == "M":
            d_parts.append(f"M {_sx(args[0])} {_sy(args[1])}")
        elif cmd == "L":
            d_parts.append(f"L {_sx(args[0])} {_sy(args[1])}")
        elif cmd == "C":
            d_parts.append(
                f"C {_sx(args[0])} {_sy(args[1])} "
                f"{_sx(args[2])} {_sy(args[3])} "
                f"{_sx(args[4])} {_sy(args[5])}"
            )
        elif cmd == "Q":
            d_parts.append(
                f"Q {_sx(args[0])} {_sy(args[1])} {_sx(args[2])} {_sy(args[3])}"
            )
        elif cmd == "Z":
            d_parts.append("Z")

    if not d_parts:
        return None

    vb_w = max(1, int(round(vw * ODP_VIEWBOX_SCALE)))
    vb_h = max(1, int(round(vh * ODP_VIEWBOX_SCALE)))
    return vx0, vy0, vw, vh, vb_w, vb_h, " ".join(d_parts)


def render_vector_path_odp(
    vec: VectorBlock,
    auto_styles: List[str],
    shape_id: int,
    slide_width: float = 720.0,
    slide_height: float = 540.0,
) -> str:
    """Render a VectorBlock into an ODF <draw:path> element for ODP slides.

    Args:
        vec: VectorBlock instance containing SVG path and style attributes.
        auto_styles: Accumulator list for automatic style definitions.
        shape_id: Unique integer identifier for the shape on the slide.
        slide_width: Slide width in points.
        slide_height: Slide height in points.

    Returns:
        ODF <draw:path> XML fragment, or '' if the vector has no visible path or paint.
    """
    if not vec.svg_path:
        return ""

    has_fill = vec.fill_color is not None
    has_stroke = vec.stroke_color is not None and vec.stroke_width > 0.0
    if not has_fill and not has_stroke:
        return ""

    normalized = svg_path_to_odf_viewbox(
        vec.svg_path,
        vec.bbox,
        stroke_width=vec.stroke_width,
        slide_width=slide_width,
        slide_height=slide_height,
    )
    if normalized is None:
        return ""

    vx0, vy0, vw, vh, vb_w, vb_h, norm_d = normalized

    v_style_name = f"V{len(auto_styles) + 1}"
    props: List[str] = []

    # Stroke properties
    if has_stroke and vec.stroke_color is not None:
        stroke_hex = _color_to_odf(vec.stroke_color)
        if vec.dash_array:
            props.append('draw:stroke="dash"')
            props.append('draw:stroke-dash="Dash1"')
        else:
            props.append('draw:stroke="solid"')
        props.append(f'svg:stroke-color="{stroke_hex}"')
        props.append(f'svg:stroke-width="{format_odf_cm(vec.stroke_width)}"')
        props.append(f'svg:stroke-linecap="{_odf_linecap(vec.line_cap)}"')
        props.append(f'svg:stroke-linejoin="{_odf_linejoin(vec.line_join)}"')
        if vec.line_join == 0:
            props.append(f'svg:stroke-miterlimit="{vec.miter_limit:.1f}"')

        comb_stroke_alpha = vec.stroke_color.a * vec.stroke_alpha
        if comb_stroke_alpha < 1.0:
            props.append(f'svg:stroke-opacity="{comb_stroke_alpha:.2f}"')
    else:
        props.append('draw:stroke="none"')

    # Fill properties
    if has_fill and vec.fill_color is not None:
        fill_hex = _color_to_odf(vec.fill_color)
        props.append('draw:fill="solid"')
        props.append(f'draw:fill-color="{fill_hex}"')
        comb_fill_alpha = vec.fill_color.a * vec.fill_alpha
        if comb_fill_alpha < 1.0:
            pct = max(0, min(100, int(round(comb_fill_alpha * 100.0))))
            props.append(f'draw:opacity="{pct}%"')
    else:
        props.append('draw:fill="none"')

    auto_styles.append(
        f'  <style:style style:name="{v_style_name}" style:family="graphic">\n'
        f'    <style:graphic-properties {" ".join(props)}/>\n'
        f'  </style:style>'
    )

    escaped_d = xml_escape(norm_d)
    return (
        f'        <draw:path draw:id="Vector_{shape_id}" draw:style-name="{v_style_name}" '
        f'svg:d="{escaped_d}" '
        f'svg:x="{format_odf_cm(vx0)}" svg:y="{format_odf_cm(vy0)}" '
        f'svg:width="{format_odf_cm(vw)}" svg:height="{format_odf_cm(vh)}" '
        f'svg:viewBox="0 0 {vb_w} {vb_h}"/>'
    )


__all__ = [
    "ODP_VIEWBOX_SCALE",
    "PT_TO_CM",
    "OdpSlideLayoutSpec",
    "build_odp_master_page_xml",
    "build_odp_page_layout_xml",
    "build_odp_slide_layouts",
    "compute_odp_page_orientation",
    "format_odf_cm",
    "is_foreground_annotation",
    "render_vector_path_odp",
    "svg_path_to_odf_viewbox",
]
