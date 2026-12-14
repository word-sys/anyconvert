"""Native DrawingML vector graphics & pen annotation translation for PPTX (PresentationML).

Adheres to ISO/IEC 29500-1 §19.3 (PresentationML Shapes) and §20.1 (DrawingML):
- Parses complete SVG path commands (M/m, L/l, H/h, V/v, C/c, Q/q, Z/z and implicit
  polylines) into PowerPoint shape tree <p:sp> elements with <a:custGeom>.
- Preserves fill colors, stroke colors, stroke width, alpha transparency, line caps,
  line joins, miter limits, dash patterns, and arrow line endings in strict XSD order.
- Coherently applies SlideTransform scaling/offset to both path geometry and bounding
  boxes for mixed-orientation decks, and classifies foreground pen/highlighter markups.
"""

from __future__ import annotations

import re
from typing import List, Optional, Sequence, Tuple

from anyconvert.common.geometry import BoundingBox
from anyconvert.emitters.base import (
    color_to_hex,
    pt_to_emu,
    xml_escape,
)
from anyconvert.emitters.pptx.slides import SlideTransform
from anyconvert.ir.model import VectorBlock

# Tokenizes SVG command letters and signed/scientific floats even without whitespace
_SVG_TOKEN_RE = re.compile(
    r"[MmLlHhVvCcQqZz]|[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"
)

_VALID_LINE_ENDS = frozenset({"none", "triangle", "stealth", "diamond", "oval", "arrow"})

PathCommand = Tuple[str, Tuple[float, ...]]


def parse_svg_path_commands(svg_path: str) -> List[PathCommand]:
    """Parse an SVG path string into normalized absolute commands ('M', 'L', 'C', 'Q', 'Z').

    Supports M/m (with implicit subsequent L/l continuations), L/l, H/h, V/v, C/c,
    Q/q, and Z/z, with or without intervening whitespace or commas.
    """
    if not svg_path:
        return []

    tokens = _SVG_TOKEN_RE.findall(svg_path)
    commands: List[PathCommand] = []
    idx = 0
    n = len(tokens)
    cmd = ""
    cx, cy = 0.0, 0.0
    sx, sy = 0.0, 0.0

    def _next_float() -> Optional[float]:
        nonlocal idx
        if idx >= n or tokens[idx].isalpha():
            return None
        try:
            val = float(tokens[idx])
        except ValueError:
            idx += 1
            return None
        idx += 1
        return val

    while idx < n:
        tok = tokens[idx]
        if tok.isalpha():
            cmd = tok
            idx += 1
            if cmd in ("Z", "z"):
                commands.append(("Z", ()))
                cx, cy = sx, sy
            continue

        if not cmd:
            idx += 1
            continue

        is_rel = cmd.islower()
        upper = cmd.upper()

        if upper == "M":
            x = _next_float()
            y = _next_float()
            if x is None or y is None:
                break
            if is_rel:
                x += cx
                y += cy
            commands.append(("M", (x, y)))
            cx, cy = x, y
            sx, sy = x, y
            # Per SVG spec, subsequent coordinate pairs after M/m are implicit L/l
            cmd = "l" if is_rel else "L"
        elif upper == "L":
            x = _next_float()
            y = _next_float()
            if x is None or y is None:
                break
            if is_rel:
                x += cx
                y += cy
            commands.append(("L", (x, y)))
            cx, cy = x, y
        elif upper == "H":
            x = _next_float()
            if x is None:
                break
            if is_rel:
                x += cx
            commands.append(("L", (x, cy)))
            cx = x
        elif upper == "V":
            y = _next_float()
            if y is None:
                break
            if is_rel:
                y += cy
            commands.append(("L", (cx, y)))
            cy = y
        elif upper == "C":
            vals = [_next_float() for _ in range(6)]
            if any(v is None for v in vals):
                break
            x1, y1, x2, y2, x3, y3 = (
                vals[0] or 0.0,
                vals[1] or 0.0,
                vals[2] or 0.0,
                vals[3] or 0.0,
                vals[4] or 0.0,
                vals[5] or 0.0,
            )
            if is_rel:
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
                x3 += cx
                y3 += cy
            commands.append(("C", (x1, y1, x2, y2, x3, y3)))
            cx, cy = x3, y3
        elif upper == "Q":
            vals = [_next_float() for _ in range(4)]
            if any(v is None for v in vals):
                break
            x1, y1, x2, y2 = (
                vals[0] or 0.0,
                vals[1] or 0.0,
                vals[2] or 0.0,
                vals[3] or 0.0,
            )
            if is_rel:
                x1 += cx
                y1 += cy
                x2 += cx
                y2 += cy
            commands.append(("Q", (x1, y1, x2, y2)))
            cx, cy = x2, y2
        else:
            idx += 1

    return commands


def compute_path_bounds(commands: Sequence[PathCommand]) -> Optional[BoundingBox]:
    """Compute a tight BoundingBox covering all control and anchor points of parsed commands."""
    xs: List[float] = []
    ys: List[float] = []
    for _, coords in commands:
        for i in range(0, len(coords) - 1, 2):
            xs.append(coords[i])
            ys.append(coords[i + 1])
    if not xs or not ys:
        return None
    return BoundingBox(min(xs), min(ys), max(xs), max(ys))


def transform_svg_path(
    svg_path: str,
    scale: float = 1.0,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
) -> str:
    """Apply uniform scale and translation offset to all coordinates in an SVG path."""
    commands = parse_svg_path_commands(svg_path)
    if not commands:
        return svg_path

    out: List[str] = []
    for op, coords in commands:
        if op == "Z":
            out.append("Z")
            continue
        mapped: List[str] = []
        for i in range(0, len(coords) - 1, 2):
            mx = coords[i] * scale + offset_x
            my = coords[i + 1] * scale + offset_y
            mapped.append(f"{mx:.2f} {my:.2f}")
        out.append(f"{op} {' '.join(mapped)}")
    return " ".join(out)


def svg_path_to_pptx_drawingml(
    svg_path: str,
    scale: float = 100.0,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    commands: Optional[Sequence[PathCommand]] = None,
) -> str:
    """Convert an SVG path into DrawingML path elements (<a:moveTo>, <a:lnTo>, <a:cubicBezTo>, <a:quadBezTo>, <a:close/>)."""
    parsed = commands if commands is not None else parse_svg_path_commands(svg_path)
    if not parsed:
        return ""

    dml_cmds: List[str] = []
    for op, coords in parsed:
        if op == "M":
            x = int(round((coords[0] - origin_x) * scale))
            y = int(round((coords[1] - origin_y) * scale))
            dml_cmds.append(f'<a:moveTo><a:pt x="{x}" y="{y}"/></a:moveTo>')
        elif op == "L":
            x = int(round((coords[0] - origin_x) * scale))
            y = int(round((coords[1] - origin_y) * scale))
            dml_cmds.append(f'<a:lnTo><a:pt x="{x}" y="{y}"/></a:lnTo>')
        elif op == "C":
            x1 = int(round((coords[0] - origin_x) * scale))
            y1 = int(round((coords[1] - origin_y) * scale))
            x2 = int(round((coords[2] - origin_x) * scale))
            y2 = int(round((coords[3] - origin_y) * scale))
            x3 = int(round((coords[4] - origin_x) * scale))
            y3 = int(round((coords[5] - origin_y) * scale))
            dml_cmds.append(
                "<a:cubicBezTo>"
                f'<a:pt x="{x1}" y="{y1}"/>'
                f'<a:pt x="{x2}" y="{y2}"/>'
                f'<a:pt x="{x3}" y="{y3}"/>'
                "</a:cubicBezTo>"
            )
        elif op == "Q":
            x1 = int(round((coords[0] - origin_x) * scale))
            y1 = int(round((coords[1] - origin_y) * scale))
            x2 = int(round((coords[2] - origin_x) * scale))
            y2 = int(round((coords[3] - origin_y) * scale))
            dml_cmds.append(
                "<a:quadBezTo>"
                f'<a:pt x="{x1}" y="{y1}"/>'
                f'<a:pt x="{x2}" y="{y2}"/>'
                "</a:quadBezTo>"
            )
        elif op == "Z":
            dml_cmds.append("<a:close/>")

    return "".join(dml_cmds)


def classify_vector_block(vec: VectorBlock) -> str:
    """Classify a VectorBlock into 'highlighter', 'underline', 'pen_stroke', 'line', or 'closed_shape'."""
    has_fill = vec.fill_color is not None
    has_stroke = vec.stroke_color is not None and vec.stroke_width > 0.0

    if has_fill and vec.fill_color is not None:
        comb_fill_alpha = vec.fill_color.a * vec.fill_alpha
        if comb_fill_alpha < 0.85 and not has_stroke:
            return "highlighter"
        return "closed_shape"

    if has_stroke:
        cmds = parse_svg_path_commands(vec.svg_path)
        has_close = any(op == "Z" for op, _ in cmds)
        if has_close:
            return "closed_shape"
        non_move = [op for op, _ in cmds if op != "M"]
        if len(non_move) == 1 and non_move[0] == "L":
            if vec.bbox.height <= max(2.0, vec.stroke_width * 1.5) and vec.bbox.width >= 8.0:
                return "underline"
            return "line"
        return "pen_stroke"

    return "closed_shape"


def is_foreground_annotation(vec: VectorBlock) -> bool:
    """Return True if a VectorBlock should render above slide text/images (pen ink, underlines, highlighters)."""
    kind = classify_vector_block(vec)
    return kind in ("pen_stroke", "line", "underline", "highlighter")


def _clamp_alpha(alpha_ratio: float) -> int:
    """Convert normalized [0.0, 1.0] alpha to OOXML 1/1000th-percent integer [0, 100000]."""
    return max(0, min(100000, int(round(alpha_ratio * 100000.0))))


def _build_fill_xml(vec: VectorBlock) -> str:
    """Synthesize DrawingML fill XML (<a:solidFill> or <a:noFill/>)."""
    if vec.fill_color is None:
        return "<a:noFill/>"

    f_hex = color_to_hex(vec.fill_color)
    comb_alpha = vec.fill_color.a * vec.fill_alpha
    if comb_alpha < 1.0:
        alpha = _clamp_alpha(comb_alpha)
        return f'<a:solidFill><a:srgbClr val="{f_hex}"><a:alpha val="{alpha}"/></a:srgbClr></a:solidFill>'
    return f'<a:solidFill><a:srgbClr val="{f_hex}"/></a:solidFill>'


def _build_stroke_xml(
    vec: VectorBlock,
    *,
    stroke_scale: float = 1.0,
    head_end: Optional[str] = None,
    tail_end: Optional[str] = None,
) -> str:
    """Synthesize ISO/IEC 29500-1 XSD-ordered DrawingML stroke XML (<a:ln>).

    Strict CT_LineProperties child order: fill -> custDash -> join -> headEnd -> tailEnd.
    """
    if vec.stroke_color is None or vec.stroke_width <= 0:
        return "<a:ln><a:noFill/></a:ln>"

    s_hex = color_to_hex(vec.stroke_color)
    scaled_w_pt = max(0.25, vec.stroke_width * stroke_scale)
    w_emu = pt_to_emu(scaled_w_pt)

    # Line cap: 0=butt/flat, 1=round, 2=projecting square
    cap_map = {0: "flat", 1: "rnd", 2: "sq"}
    cap_attr = cap_map.get(vec.line_cap, "flat")

    # Fill
    comb_alpha = vec.stroke_color.a * vec.stroke_alpha
    if comb_alpha < 1.0:
        alpha = _clamp_alpha(comb_alpha)
        color_xml = f'<a:solidFill><a:srgbClr val="{s_hex}"><a:alpha val="{alpha}"/></a:srgbClr></a:solidFill>'
    else:
        color_xml = f'<a:solidFill><a:srgbClr val="{s_hex}"/></a:solidFill>'

    # Custom dash pattern (must precede line join in CT_LineProperties)
    dash_xml = ""
    if vec.dash_array:
        arr = [max(0.0, float(v)) for v in vec.dash_array]
        if len(arr) % 2 == 1:
            arr = arr * 2
        lw = max(0.1, vec.stroke_width)
        d_parts: List[str] = ["<a:custDash>"]
        for i in range(0, len(arr), 2):
            d_val = max(1, int(round((arr[i] / lw) * 100000)))
            sp_val = max(1, int(round((arr[i + 1] / lw) * 100000)))
            d_parts.append(f'<a:ds d="{d_val}" sp="{sp_val}"/>')
        d_parts.append("</a:custDash>")
        dash_xml = "".join(d_parts)

    # Line join: 0=miter, 1=round, 2=bevel
    if vec.line_join == 1:
        join_xml = "<a:round/>"
    elif vec.line_join == 2:
        join_xml = "<a:bevel/>"
    else:
        miter_lim = max(100000, int(round(vec.miter_limit * 100000)))
        join_xml = f'<a:miter lim="{miter_lim}"/>'

    # Optional arrow line endings (headEnd / tailEnd follow join in CT_LineProperties)
    end_xml = ""
    if head_end and head_end in _VALID_LINE_ENDS and head_end != "none":
        end_xml += f'<a:headEnd type="{head_end}" w="med" len="med"/>'
    if tail_end and tail_end in _VALID_LINE_ENDS and tail_end != "none":
        end_xml += f'<a:tailEnd type="{tail_end}" w="med" len="med"/>'

    return f'<a:ln w="{w_emu}" cap="{cap_attr}" cmpd="s">{color_xml}{dash_xml}{join_xml}{end_xml}</a:ln>'


def render_vector_shape(
    vec: VectorBlock,
    shape_id: int,
    slide_width: float = 720.0,
    slide_height: float = 540.0,
    *,
    transform: Optional[SlideTransform] = None,
    head_end: Optional[str] = None,
    tail_end: Optional[str] = None,
    shape_name: Optional[str] = None,
) -> str:
    """Render a VectorBlock into a PresentationML shape tree element (<p:sp>).

    Args:
        vec: Intermediate representation VectorBlock.
        shape_id: Unique numerical identifier for the shape in the slide tree.
        slide_width: Presentation slide width in points.
        slide_height: Presentation slide height in points.
        transform: Optional aspect-preserving SlideTransform for mixed-orientation decks.
        head_end: Optional DrawingML start arrow ending ('triangle', 'stealth', 'arrow', 'oval').
        tail_end: Optional DrawingML end arrow ending ('triangle', 'stealth', 'arrow', 'oval').
        shape_name: Optional custom shape name (defaults to 'Vector_{shape_id}').

    Returns:
        PresentationML <p:sp> XML string, or '' if the vector has no visible path or paint.
    """
    if not vec.svg_path:
        return ""

    has_fill = vec.fill_color is not None
    has_stroke_paint = vec.stroke_color is not None and vec.stroke_width > 0.0
    if not has_fill and not has_stroke_paint:
        return ""

    xform = transform if transform is not None else SlideTransform()
    path_str = (
        vec.svg_path
        if xform.is_identity
        else transform_svg_path(
            vec.svg_path,
            scale=xform.scale,
            offset_x=xform.offset_x_pt,
            offset_y=xform.offset_y_pt,
        )
    )

    commands = parse_svg_path_commands(path_str)
    if not commands:
        return ""

    mapped_bbox = xform.map_bbox(vec.bbox)
    path_bounds = compute_path_bounds(commands)

    if mapped_bbox.width > 0.0 or mapped_bbox.height > 0.0:
        origin_x = mapped_bbox.x0
        origin_y = mapped_bbox.y0
        w_pt = max(mapped_bbox.width, 1.0)
        h_pt = max(mapped_bbox.height, 1.0)
    elif path_bounds is not None:
        origin_x = path_bounds.x0
        origin_y = path_bounds.y0
        w_pt = max(path_bounds.width, 1.0)
        h_pt = max(path_bounds.height, 1.0)
    else:
        origin_x = 0.0
        origin_y = 0.0
        w_pt = max(slide_width, 1.0)
        h_pt = max(slide_height, 1.0)

    scale = 100.0
    dml_path = svg_path_to_pptx_drawingml(
        path_str,
        scale=scale,
        origin_x=origin_x,
        origin_y=origin_y,
        commands=commands,
    )
    if not dml_path:
        return ""

    w_units = max(1, int(round(w_pt * scale)))
    h_units = max(1, int(round(h_pt * scale)))
    cx_emu = pt_to_emu(w_pt)
    cy_emu = pt_to_emu(h_pt)
    off_x_emu = pt_to_emu(origin_x)
    off_y_emu = pt_to_emu(origin_y)

    fill_xml = _build_fill_xml(vec)
    ln_xml = _build_stroke_xml(
        vec,
        stroke_scale=xform.scale,
        head_end=head_end,
        tail_end=tail_end,
    )
    fill_mode = "norm" if has_fill else "none"
    has_stroke = "1" if has_stroke_paint else "0"
    name_attr = xml_escape(shape_name or f"Vector_{shape_id}")

    return f"""      <p:sp>
        <p:nvSpPr>
          <p:cNvPr id="{shape_id}" name="{name_attr}"/>
          <p:cNvSpPr/>
          <p:nvPr/>
        </p:nvSpPr>
        <p:spPr>
          <a:xfrm>
            <a:off x="{off_x_emu}" y="{off_y_emu}"/>
            <a:ext cx="{cx_emu}" cy="{cy_emu}"/>
          </a:xfrm>
          <a:custGeom>
            <a:avLst/><a:gdLst/><a:ahLst/><a:cxnLst/>
            <a:rect l="0" t="0" r="{w_units}" b="{h_units}"/>
            <a:pathLst>
              <a:path w="{w_units}" h="{h_units}" fill="{fill_mode}" stroke="{has_stroke}">
                {dml_path}
              </a:path>
            </a:pathLst>
          </a:custGeom>
          {fill_xml}
          {ln_xml}
        </p:spPr>
        <p:txBody>
          <a:bodyPr rtlCol="0"/>
          <a:lstStyle/>
          <a:p><a:endParaRPr/></a:p>
        </p:txBody>
      </p:sp>"""


__all__ = [
    "PathCommand",
    "classify_vector_block",
    "compute_path_bounds",
    "is_foreground_annotation",
    "parse_svg_path_commands",
    "render_vector_shape",
    "svg_path_to_pptx_drawingml",
    "transform_svg_path",
]
