"""WordprocessingML styles.xml, metric-compatible font fallback mapping, and font tables.

Adheres to ISO/IEC 29500-1 (ECMA-376) §17.8 (Fonts) and OASIS ODF 1.3 §16.21
(Font Face Declarations) with cross-platform metric-compatible substitutes for
Linux, macOS, and Windows viewers.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Dict, Iterable, List, Optional, Tuple
import unicodedata

from anyconvert.emitters.base import pt_to_dxa, xml_escape
from anyconvert.ir.model import TextRun

_SUBSET_PREFIX_RE = re.compile(r"^[A-Za-z0-9]{6}\+")
_STYLE_SUFFIX_RE = re.compile(
    r"[-,\s]+(Regular|Bold|Italic|Oblique|Book|Medium|Light|Semibold|Black|Heavy|MT|PS)+$",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class FontFallbackSpec:
    """Cross-platform metric-compatible font fallback metadata."""

    canonical_name: str
    alt_name: str
    odf_fallbacks: Tuple[str, ...]
    family: str                  # 'swiss', 'roman', 'modern', 'decorative', 'script', 'auto'
    pitch: str                   # 'variable' or 'fixed'
    charset: str                 # Hex charset byte (e.g. '00' ANSI, '02' Symbol)
    panose1: str                 # 20-hex-digit PANOSE-1 descriptor
    avg_char_width_ratio: float  # Approximate average advance / font_size for original font
    fallback_width_ratio: float  # Approximate average advance / font_size for fallback font


METRIC_FONT_FALLBACKS: Dict[str, FontFallbackSpec] = {
    "aptos": FontFallbackSpec(
        canonical_name="Aptos",
        alt_name="Liberation Sans",
        odf_fallbacks=("Liberation Sans", "Inter", "Carlito", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020F0502020204030204",
        avg_char_width_ratio=0.50,
        fallback_width_ratio=0.52,
    ),
    "calibri": FontFallbackSpec(
        canonical_name="Calibri",
        alt_name="Carlito",
        odf_fallbacks=("Carlito", "Liberation Sans", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020F0502020204030204",
        avg_char_width_ratio=0.48,
        fallback_width_ratio=0.48,
    ),
    "cambria": FontFallbackSpec(
        canonical_name="Cambria",
        alt_name="Caladea",
        odf_fallbacks=("Caladea", "Liberation Serif", "serif"),
        family="roman",
        pitch="variable",
        charset="00",
        panose1="02040503050406030204",
        avg_char_width_ratio=0.50,
        fallback_width_ratio=0.50,
    ),
    "arial": FontFallbackSpec(
        canonical_name="Arial",
        alt_name="Liberation Sans",
        odf_fallbacks=("Liberation Sans", "Arimo", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020B0604020202020204",
        avg_char_width_ratio=0.52,
        fallback_width_ratio=0.52,
    ),
    "helvetica": FontFallbackSpec(
        canonical_name="Helvetica",
        alt_name="Liberation Sans",
        odf_fallbacks=("Liberation Sans", "Nimbus Sans", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020B0604020202020204",
        avg_char_width_ratio=0.52,
        fallback_width_ratio=0.52,
    ),
    "times new roman": FontFallbackSpec(
        canonical_name="Times New Roman",
        alt_name="Liberation Serif",
        odf_fallbacks=("Liberation Serif", "Tinos", "serif"),
        family="roman",
        pitch="variable",
        charset="00",
        panose1="02020603050405020304",
        avg_char_width_ratio=0.46,
        fallback_width_ratio=0.46,
    ),
    "times": FontFallbackSpec(
        canonical_name="Times",
        alt_name="Liberation Serif",
        odf_fallbacks=("Liberation Serif", "Tinos", "serif"),
        family="roman",
        pitch="variable",
        charset="00",
        panose1="02020603050405020304",
        avg_char_width_ratio=0.46,
        fallback_width_ratio=0.46,
    ),
    "courier new": FontFallbackSpec(
        canonical_name="Courier New",
        alt_name="Liberation Mono",
        odf_fallbacks=("Liberation Mono", "Cousine", "monospace"),
        family="modern",
        pitch="fixed",
        charset="00",
        panose1="02070309020205020404",
        avg_char_width_ratio=0.60,
        fallback_width_ratio=0.60,
    ),
    "courier": FontFallbackSpec(
        canonical_name="Courier",
        alt_name="Liberation Mono",
        odf_fallbacks=("Liberation Mono", "Cousine", "monospace"),
        family="modern",
        pitch="fixed",
        charset="00",
        panose1="02070309020205020404",
        avg_char_width_ratio=0.60,
        fallback_width_ratio=0.60,
    ),
    "consolas": FontFallbackSpec(
        canonical_name="Consolas",
        alt_name="Liberation Mono",
        odf_fallbacks=("Liberation Mono", "DejaVu Sans Mono", "monospace"),
        family="modern",
        pitch="fixed",
        charset="00",
        panose1="020B0609020204030204",
        avg_char_width_ratio=0.55,
        fallback_width_ratio=0.60,
    ),
    "georgia": FontFallbackSpec(
        canonical_name="Georgia",
        alt_name="Gelasio",
        odf_fallbacks=("Gelasio", "Liberation Serif", "serif"),
        family="roman",
        pitch="variable",
        charset="00",
        panose1="02040502050405020303",
        avg_char_width_ratio=0.52,
        fallback_width_ratio=0.52,
    ),
    "verdana": FontFallbackSpec(
        canonical_name="Verdana",
        alt_name="DejaVu Sans",
        odf_fallbacks=("DejaVu Sans", "Liberation Sans", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020B0604030504040204",
        avg_char_width_ratio=0.57,
        fallback_width_ratio=0.59,
    ),
    "tahoma": FontFallbackSpec(
        canonical_name="Tahoma",
        alt_name="DejaVu Sans",
        odf_fallbacks=("DejaVu Sans", "Liberation Sans", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020B0604030504040204",
        avg_char_width_ratio=0.53,
        fallback_width_ratio=0.56,
    ),
    "segoe ui": FontFallbackSpec(
        canonical_name="Segoe UI",
        alt_name="Liberation Sans",
        odf_fallbacks=("Liberation Sans", "Noto Sans", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020B0502040204020203",
        avg_char_width_ratio=0.49,
        fallback_width_ratio=0.52,
    ),
    "trebuchet ms": FontFallbackSpec(
        canonical_name="Trebuchet MS",
        alt_name="Carlito",
        odf_fallbacks=("Carlito", "Liberation Sans", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020B0603020202020204",
        avg_char_width_ratio=0.50,
        fallback_width_ratio=0.50,
    ),
    "garamond": FontFallbackSpec(
        canonical_name="Garamond",
        alt_name="EB Garamond",
        odf_fallbacks=("EB Garamond", "Liberation Serif", "serif"),
        family="roman",
        pitch="variable",
        charset="00",
        panose1="02020404030301010803",
        avg_char_width_ratio=0.43,
        fallback_width_ratio=0.45,
    ),
    "palatino": FontFallbackSpec(
        canonical_name="Palatino",
        alt_name="TeX Gyre Pagella",
        odf_fallbacks=("TeX Gyre Pagella", "Liberation Serif", "serif"),
        family="roman",
        pitch="variable",
        charset="00",
        panose1="02040502050505030304",
        avg_char_width_ratio=0.50,
        fallback_width_ratio=0.50,
    ),
    "symbol": FontFallbackSpec(
        canonical_name="Symbol",
        alt_name="OpenSymbol",
        odf_fallbacks=("OpenSymbol", "DejaVu Sans", "sans-serif"),
        family="auto",
        pitch="variable",
        charset="02",
        panose1="05050102010706020507",
        avg_char_width_ratio=0.55,
        fallback_width_ratio=0.55,
    ),
}

_FONT_ALIASES: Dict[str, str] = {
    "aptos display": "aptos",
    "aptos narrow": "aptos",
    "aptos mono": "consolas",
    "aptos serif": "cambria",
    "calibri light": "calibri",
    "times-roman": "times new roman",
    "timesnewroman": "times new roman",
    "timesnewromanpsmt": "times new roman",
    "arialmt": "arial",
    "couriernew": "courier new",
    "couriernewpsmt": "courier new",
    "helvetica neue": "helvetica",
    "helveticaneue": "helvetica",
}

_MONO_KEYWORDS = ("mono", "courier", "consolas", "menlo", "monaco", "code", "fixed", "terminal")
_SERIF_KEYWORDS = ("serif", "times", "cambria", "georgia", "garamond", "palatino", "mincho", "song", "roman")
_NARROW_CHARS = frozenset("ilI1.,:;'|![]()`")
_WIDE_CHARS = frozenset("MW@%#&")
_ODF_GENERIC_FAMILY_MAP: Dict[str, str] = {
    "swiss": "swiss",
    "roman": "roman",
    "modern": "modern",
    "decorative": "decorative",
    "script": "script",
    "auto": "system",
}


def _normalize_lookup_name(font_name: str) -> str:
    """Strip PDF subset prefixes and style suffixes into a lowercase lookup key."""
    cleaned = _SUBSET_PREFIX_RE.sub("", font_name or "").strip().lstrip("/")
    cleaned = _STYLE_SUFFIX_RE.sub("", cleaned).strip()
    return " ".join(cleaned.lower().split())


def resolve_font_fallback(font_name: str) -> FontFallbackSpec:
    """Resolve a font name to its metric-compatible cross-platform FontFallbackSpec."""
    key = _normalize_lookup_name(font_name)
    if key in METRIC_FONT_FALLBACKS:
        return METRIC_FONT_FALLBACKS[key]

    alias_target = _FONT_ALIASES.get(key)
    if alias_target is not None:
        return METRIC_FONT_FALLBACKS[alias_target]

    # Heuristic fallback for unknown font families
    if any(k in key for k in _MONO_KEYWORDS):
        return FontFallbackSpec(
            canonical_name=font_name or "Courier New",
            alt_name="Liberation Mono",
            odf_fallbacks=("Liberation Mono", "DejaVu Sans Mono", "monospace"),
            family="modern",
            pitch="fixed",
            charset="00",
            panose1="02070309020205020404",
            avg_char_width_ratio=0.60,
            fallback_width_ratio=0.60,
        )
    if any(k in key for k in _SERIF_KEYWORDS):
        return FontFallbackSpec(
            canonical_name=font_name or "Times New Roman",
            alt_name="Liberation Serif",
            odf_fallbacks=("Liberation Serif", "DejaVu Serif", "serif"),
            family="roman",
            pitch="variable",
            charset="00",
            panose1="02020603050405020304",
            avg_char_width_ratio=0.47,
            fallback_width_ratio=0.47,
        )
    return FontFallbackSpec(
        canonical_name=font_name or "Calibri",
        alt_name="Liberation Sans",
        odf_fallbacks=("Liberation Sans", "DejaVu Sans", "sans-serif"),
        family="swiss",
        pitch="variable",
        charset="00",
        panose1="020B0604020202020204",
        avg_char_width_ratio=0.51,
        fallback_width_ratio=0.52,
    )


def estimate_fallback_text_width_pt(
    text: str,
    font_size: float,
    spec: FontFallbackSpec,
    *,
    is_bold: bool = False,
) -> float:
    """Estimate rendered line width in points using the fallback font's width ratio."""
    if not text or font_size <= 0.0:
        return 0.0

    base = spec.fallback_width_ratio * font_size
    total = 0.0
    for ch in text:
        if ch.isspace() or ch in _NARROW_CHARS:
            total += base * 0.55
        elif ch in _WIDE_CHARS:
            total += base * 1.20
        elif unicodedata.east_asian_width(ch) in ("W", "F"):
            total += font_size * 1.00
        elif ch.isupper():
            total += base * 1.15
        else:
            total += base

    if is_bold and spec.pitch != "fixed":
        total *= 1.05
    return total


def compute_run_tracking_adjustment(
    run: TextRun,
    spec: Optional[FontFallbackSpec] = None,
) -> Tuple[int, Optional[int]]:
    """Compute OOXML character spacing (twips/dxa) and horizontal width scaling (%).

    Returns:
        (spacing_dxa, width_scale_pct) where spacing_dxa is 0 when no adjustment
        is needed and width_scale_pct is in [85, 99] when tightening overflowing text.
    """
    spacing_dxa = pt_to_dxa(run.tracking) if abs(run.tracking) >= 0.05 else 0
    width_scale_pct: Optional[int] = None

    if run.bbox is not None and run.bbox.width > 0.0 and len(run.text.strip()) >= 2:
        eff_spec = spec if spec is not None else resolve_font_fallback(run.font_name)
        est_w = estimate_fallback_text_width_pt(
            run.text, run.font_size, eff_spec, is_bold=run.is_bold
        )
        if est_w > run.bbox.width * 1.02:
            raw_pct = int(round((run.bbox.width / est_w) * 100.0))
            width_scale_pct = max(85, min(99, raw_pct))
            excess_pt = est_w - run.bbox.width
            tighten_dxa = -max(1, min(16, int(round((excess_pt * 20.0) / max(1, len(run.text) * 2)))))
            spacing_dxa += tighten_dxa

    return spacing_dxa, width_scale_pct


def build_font_table_xml(fonts: Iterable[str]) -> bytes:
    """Generate ISO/IEC 29500-1 compliant word/fontTable.xml with metric fallback descriptors.

    Child element order inside <w:font> follows CT_Font:
    altName -> panose1 -> charset -> family -> pitch.
    """
    unique_fonts = sorted({f for f in fonts if f}) or ["Calibri"]
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<w:fonts xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">',
    ]
    for font_name in unique_fonts:
        spec = resolve_font_fallback(font_name)
        escaped_name = xml_escape(font_name)
        lines.append(f'  <w:font w:name="{escaped_name}">')
        if spec.alt_name.lower() != font_name.strip().lower():
            lines.append(f'    <w:altName w:val="{xml_escape(spec.alt_name)}"/>')
        lines.append(f'    <w:panose1 w:val="{spec.panose1}"/>')
        lines.append(f'    <w:charset w:val="{spec.charset}"/>')
        lines.append(f'    <w:family w:val="{spec.family}"/>')
        lines.append(f'    <w:pitch w:val="{spec.pitch}"/>')
        lines.append("  </w:font>")
    lines.append("</w:fonts>")
    return "\n".join(lines).encode("utf-8")


def _quote_css_font(name: str) -> str:
    if " " in name and not (name.startswith("'") or name.startswith('"')):
        return f"'{name}'"
    return name


def build_odf_font_face_decls_xml(fonts: Iterable[str], indent: str = "  ") -> str:
    """Generate OASIS ODF <office:font-face-decls> with metric-compatible fallback chains."""
    unique_fonts = sorted({f for f in fonts if f})
    if not unique_fonts:
        return ""

    lines: List[str] = [f"{indent}<office:font-face-decls>"]
    for font_name in unique_fonts:
        spec = resolve_font_fallback(font_name)
        chain: List[str] = [font_name]
        seen_lower = {font_name.strip().lower()}
        for fb in spec.odf_fallbacks:
            fb_low = fb.strip().lower()
            if fb_low not in seen_lower:
                chain.append(fb)
                seen_lower.add(fb_low)
        svg_family = xml_escape(", ".join(_quote_css_font(n) for n in chain))
        generic = _ODF_GENERIC_FAMILY_MAP.get(spec.family, "system")
        lines.append(
            f'{indent}  <style:font-face style:name="{xml_escape(font_name)}" '
            f'svg:font-family="{svg_family}" '
            f'style:font-family-generic="{generic}" '
            f'style:font-pitch="{spec.pitch}"/>'
        )
    lines.append(f"{indent}</office:font-face-decls>")
    return "\n".join(lines)


def build_default_styles_xml() -> bytes:
    """Generate default WordprocessingML word/styles.xml content."""
    xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Calibri" w:cs="Calibri"/>
        <w:sz w:val="22"/>
        <w:szCs w:val="22"/>
        <w:lang w:val="en-US" w:eastAsia="en-US" w:bidi="ar-SA"/>
      </w:rPr>
    </w:rPrDefault>
    <w:pPrDefault>
      <w:pPr>
        <w:spacing w:line="276" w:lineRule="auto"/>
      </w:pPr>
    </w:pPrDefault>
  </w:docDefaults>

  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:qFormat/>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="240" w:after="120"/>
      <w:outlineLvl w:val="0"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:sz w:val="48"/>
      <w:szCs w:val="48"/>
      <w:color w:val="auto"/>
    </w:rPr>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="200" w:after="100"/>
      <w:outlineLvl w:val="1"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:sz w:val="36"/>
      <w:szCs w:val="36"/>
      <w:color w:val="auto"/>
    </w:rPr>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="160" w:after="80"/>
      <w:outlineLvl w:val="2"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:sz w:val="28"/>
      <w:szCs w:val="28"/>
      <w:color w:val="auto"/>
    </w:rPr>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Heading4">
    <w:name w:val="heading 4"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="120" w:after="60"/>
      <w:outlineLvl w:val="3"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:sz w:val="24"/>
      <w:szCs w:val="24"/>
      <w:color w:val="auto"/>
    </w:rPr>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Heading5">
    <w:name w:val="heading 5"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="100" w:after="50"/>
      <w:outlineLvl w:val="4"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:sz w:val="22"/>
      <w:szCs w:val="22"/>
      <w:color w:val="auto"/>
    </w:rPr>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Heading6">
    <w:name w:val="heading 6"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="80" w:after="40"/>
      <w:outlineLvl w:val="5"/>
    </w:pPr>
    <w:rPr>
      <w:i/>
      <w:sz w:val="20"/>
      <w:szCs w:val="20"/>
      <w:color w:val="auto"/>
    </w:rPr>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Header">
    <w:name w:val="header"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:tabs>
        <w:tab w:val="center" w:pos="4680"/>
        <w:tab w:val="right" w:pos="9360"/>
      </w:tabs>
    </w:pPr>
    <w:rPr>
      <w:sz w:val="18"/>
      <w:szCs w:val="18"/>
      <w:color w:val="7F7F7F"/>
    </w:rPr>
  </w:style>

  <w:style w:type="paragraph" w:styleId="Footer">
    <w:name w:val="footer"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:tabs>
        <w:tab w:val="center" w:pos="4680"/>
        <w:tab w:val="right" w:pos="9360"/>
      </w:tabs>
    </w:pPr>
    <w:rPr>
      <w:sz w:val="18"/>
      <w:szCs w:val="18"/>
      <w:color w:val="7F7F7F"/>
    </w:rPr>
  </w:style>

  <w:style w:type="table" w:default="1" w:styleId="TableGrid">
    <w:name w:val="Table Grid"/>
    <w:qFormat/>
    <w:tblPr>
      <w:tblBorders>
        <w:top w:val="single" w:sz="4" w:space="0" w:color="auto"/>
        <w:left w:val="single" w:sz="4" w:space="0" w:color="auto"/>
        <w:bottom w:val="single" w:sz="4" w:space="0" w:color="auto"/>
        <w:right w:val="single" w:sz="4" w:space="0" w:color="auto"/>
        <w:insideH w:val="single" w:sz="4" w:space="0" w:color="auto"/>
        <w:insideV w:val="single" w:sz="4" w:space="0" w:color="auto"/>
      </w:tblBorders>
    </w:tblPr>
  </w:style>
</w:styles>"""
    return xml.strip().encode("utf-8")


__all__ = [
    "FontFallbackSpec",
    "METRIC_FONT_FALLBACKS",
    "resolve_font_fallback",
    "estimate_fallback_text_width_pt",
    "compute_run_tracking_adjustment",
    "build_font_table_xml",
    "build_odf_font_face_decls_xml",
    "build_default_styles_xml",
]
