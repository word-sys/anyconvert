"""Pure-Python OASIS OpenDocument Presentation (ODP) emitter conforming to ISO/IEC 26300."""

from __future__ import annotations

import datetime
from typing import Dict, List, Optional, Set, Tuple

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.emitters.base import (
    BaseEmitter,
    ConversionMode,
    color_to_hex,
    xml_escape,
)
from anyconvert.emitters.odp.content import (
    OdpSlideLayoutSpec,
    build_odp_master_page_xml,
    build_odp_page_layout_xml,
    build_odp_slide_layouts,
    format_odf_cm,
    is_foreground_annotation,
    render_vector_path_odp,
)
from anyconvert.exceptions import SerializationError
from anyconvert.ir.model import (
    Alignment,
    BlockNode,
    DocumentIR,
    ImageBlock,
    Paragraph,
    Table,
    TextRun,
    VectorBlock,
)
from anyconvert.packaging.odf import (
    MEDIA_TYPE_IMAGE_GIF,
    MEDIA_TYPE_IMAGE_JPEG,
    MEDIA_TYPE_IMAGE_PNG,
    MEDIA_TYPE_IMAGE_SVG,
    MEDIA_TYPE_IMAGE_TIFF,
    MEDIA_TYPE_IMAGE_WEBP,
    MEDIA_TYPE_TEXT_XML,
    MIMETYPE_ODP,
    ODFPackage,
)
from anyconvert.pdf.filters.jpx import jpx_to_rgba
from anyconvert.utils.png import encode_rgba_png

_ALIGN_MAP: Dict[Alignment, str] = {
    Alignment.LEFT: "left",
    Alignment.CENTER: "center",
    Alignment.RIGHT: "right",
    Alignment.JUSTIFIED: "justify",
}


def _color_to_odf(color: Color) -> str:
    """Format Color as an ODF #RRGGBB hex string."""
    return f"#{color_to_hex(color)}"


def _build_font_face_decls_xml(used_fonts: Optional[Set[str]] = None) -> str:
    """Build OASIS ODF <office:font-face-decls> block for declared font families."""
    fonts = sorted(used_fonts) if used_fonts else ["Helvetica"]
    entries = [
        f'    <style:font-face style:name="{xml_escape(font)}" svg:font-family="{xml_escape(font)}"/>'
        for font in fonts
    ]
    return "\n".join(
        [
            "  <office:font-face-decls>",
            *entries,
            "  </office:font-face-decls>",
        ]
    )


class OdpEmitter(BaseEmitter):
    """Pure-Python ODP (OpenDocument Presentation) emitter mapping pages to slides."""

    def emit(
        self,
        doc_ir: DocumentIR,
        mode: ConversionMode = ConversionMode.FLOW,
    ) -> bytes:
        """Serialize a DocumentIR structure into an ISO/IEC 26300 compliant ODP package.

        Args:
            doc_ir: Validated DocumentIR instance.
            mode: ConversionMode (shapes are positioned by spatial geometry).

        Returns:
            Raw bytes of the emitted .odp ZIP archive.
        """
        if not doc_ir.pages:
            raise SerializationError("Cannot emit ODP from empty DocumentIR")

        pkg = ODFPackage(mimetype=MIMETYPE_ODP)

        layouts, page_master_names = build_odp_slide_layouts(doc_ir.pages)
        used_fonts: Set[str] = set()

        # 1. Build content.xml with presentation slides
        content_xml = self._build_content_xml(
            doc_ir=doc_ir,
            pkg=pkg,
            page_master_names=page_master_names,
            used_fonts=used_fonts,
        )
        pkg.add_part("content.xml", content_xml, media_type=MEDIA_TYPE_TEXT_XML)

        # 2. Build styles.xml (dynamic slide dimensions, orientations, master pages, font decls)
        styles_xml = self._build_styles_xml(layouts=layouts, used_fonts=used_fonts)
        pkg.add_part("styles.xml", styles_xml, media_type=MEDIA_TYPE_TEXT_XML)

        # 3. Build meta.xml
        meta_xml = self._build_meta_xml(metadata=doc_ir.metadata)
        pkg.add_part("meta.xml", meta_xml, media_type=MEDIA_TYPE_TEXT_XML)

        return pkg.to_bytes()

    def _build_content_xml(
        self,
        doc_ir: DocumentIR,
        pkg: ODFPackage,
        page_master_names: Optional[List[str]] = None,
        used_fonts: Optional[Set[str]] = None,
    ) -> bytes:
        """Generate content.xml with automatic styles and z-ordered presentation slides."""
        auto_styles: List[str] = []
        slide_elements: List[str] = []
        font_set = used_fonts if used_fonts is not None else set()

        # Default drawing page style and tight-bounded graphic style
        auto_styles.append(
            '  <style:style style:name="dp1" style:family="drawing-page">\n'
            '    <style:drawing-page-properties presentation:background-visible="true" '
            'presentation:background-objects-visible="true" '
            'presentation:display-footer="false" '
            'presentation:display-page-number="false" '
            'presentation:display-date-time="false"/>\n'
            '  </style:style>'
        )
        auto_styles.append(
            '  <style:style style:name="gr1" style:family="graphic">\n'
            '    <style:graphic-properties draw:fill="none" draw:stroke="none" '
            'fo:padding-top="0cm" fo:padding-bottom="0cm" '
            'fo:padding-left="0cm" fo:padding-right="0cm"/>\n'
            '  </style:style>'
        )

        p_style_map: Dict[Tuple[str, str, str], str] = {}
        t_style_map: Dict[Tuple[str, float, str, bool, bool, bool, bool], str] = {}
        col_style_map: Dict[float, str] = {}
        cell_style_map: Dict[Tuple[Optional[str], str], str] = {}
        image_counter = [1]

        for page_idx, page in enumerate(doc_ir.pages):
            page_num = page_idx + 1
            shapes_xml: List[str] = []
            shape_counter = [1]

            def _next_shape_id() -> int:
                sid = shape_counter[0]
                shape_counter[0] += 1
                return sid

            bg_vectors: List[VectorBlock] = []
            fg_vectors: List[VectorBlock] = []
            images: List[ImageBlock] = []
            content_blocks: List[BlockNode] = []

            for block in page.blocks:
                if isinstance(block, VectorBlock):
                    if is_foreground_annotation(block):
                        fg_vectors.append(block)
                    else:
                        bg_vectors.append(block)
                elif isinstance(block, ImageBlock):
                    images.append(block)
                else:
                    content_blocks.append(block)

            # Layer 1: Background / filled vector artwork
            for vec in bg_vectors:
                v_xml = self._render_vector_shape(
                    vec=vec,
                    auto_styles=auto_styles,
                    shape_id=shape_counter[0],
                    slide_width=page.width,
                    slide_height=page.height,
                )
                if v_xml:
                    shapes_xml.append(v_xml)
                    shape_counter[0] += 1

            # Layer 2: Raster and SVG images
            for img in images:
                shapes_xml.append(
                    self._render_image_shape(
                        img=img,
                        pkg=pkg,
                        image_counter=image_counter,
                    )
                )

            # Layer 3: Header, body paragraphs/tables, and footer text shapes
            if page.header:
                for p in page.header.content:
                    shapes_xml.append(
                        self._render_paragraph_shape(
                            p=p,
                            auto_styles=auto_styles,
                            p_style_map=p_style_map,
                            t_style_map=t_style_map,
                            used_fonts=font_set,
                            page_num=page_num,
                            shape_idx=_next_shape_id(),
                        )
                    )

            for block in content_blocks:
                if isinstance(block, Paragraph):
                    shapes_xml.append(
                        self._render_paragraph_shape(
                            p=block,
                            auto_styles=auto_styles,
                            p_style_map=p_style_map,
                            t_style_map=t_style_map,
                            used_fonts=font_set,
                            page_num=page_num,
                            shape_idx=_next_shape_id(),
                        )
                    )
                elif isinstance(block, Table):
                    shapes_xml.append(
                        self._render_table_shape(
                            table=block,
                            auto_styles=auto_styles,
                            p_style_map=p_style_map,
                            t_style_map=t_style_map,
                            col_style_map=col_style_map,
                            cell_style_map=cell_style_map,
                            used_fonts=font_set,
                            page_num=page_num,
                            shape_idx=_next_shape_id(),
                        )
                    )

            if page.footer:
                for p in page.footer.content:
                    shapes_xml.append(
                        self._render_paragraph_shape(
                            p=p,
                            auto_styles=auto_styles,
                            p_style_map=p_style_map,
                            t_style_map=t_style_map,
                            used_fonts=font_set,
                            page_num=page_num,
                            shape_idx=_next_shape_id(),
                        )
                    )

            # Layer 4: Foreground pen strokes, underlines, and translucent highlighters
            for vec in fg_vectors:
                v_xml = self._render_vector_shape(
                    vec=vec,
                    auto_styles=auto_styles,
                    shape_id=shape_counter[0],
                    slide_width=page.width,
                    slide_height=page.height,
                )
                if v_xml:
                    shapes_xml.append(v_xml)
                    shape_counter[0] += 1

            master_name = (
                page_master_names[page_idx]
                if page_master_names and page_idx < len(page_master_names)
                else "Default"
            )
            slide_elements.append(
                f'      <draw:page draw:name="page{page_num}" draw:style-name="dp1" draw:master-page-name="{master_name}">\n'
                + "\n".join(shapes_xml)
                + "\n      </draw:page>"
            )

        font_decls_xml = _build_font_face_decls_xml(font_set)
        xml_lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"',
            '                         xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"',
            '                         xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"',
            '                         xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"',
            '                         xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"',
            '                         xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"',
            '                         xmlns:xlink="http://www.w3.org/1999/xlink"',
            '                         xmlns:dc="http://purl.org/dc/elements/1.1/"',
            '                         xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0"',
            '                         xmlns:number="urn:oasis:names:tc:opendocument:xmlns:datastyle:1.0"',
            '                         xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"',
            '                         xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"',
            '                         office:version="1.3">',
            font_decls_xml,
            '  <office:automatic-styles>',
            "\n".join(auto_styles),
            '  </office:automatic-styles>',
            '  <office:body>',
            '    <office:presentation>',
            "\n".join(slide_elements),
            '    </office:presentation>',
            '  </office:body>',
            '</office:document-content>',
        ]
        return "\n".join(xml_lines).encode("utf-8")

    def _render_paragraph_shape(
        self,
        p: Paragraph,
        auto_styles: List[str],
        p_style_map: Dict[Tuple[str, str, str], str],
        t_style_map: Dict[Tuple[str, float, str, bool, bool, bool, bool], str],
        used_fonts: Optional[Set[str]] = None,
        page_num: int = 1,
        shape_idx: int = 1,
    ) -> str:
        """Render a Paragraph into a positioned text box frame in ODF centimeters."""
        bbox = p.bbox or BoundingBox(72, 72, 400, 100)
        x_cm = format_odf_cm(bbox.x0)
        y_cm = format_odf_cm(bbox.y0)
        w_cm = format_odf_cm(bbox.width, clamp_min=0.5)
        h_cm = format_odf_cm(bbox.height, clamp_min=0.5)

        align_str = _ALIGN_MAP.get(p.alignment, "left")
        sp_before = format_odf_cm(p.space_before, clamp_min=0.0)
        sp_after = format_odf_cm(p.space_after, clamp_min=0.0)

        style_key = (align_str, sp_before, sp_after)
        if style_key not in p_style_map:
            p_style_name = f"P{len(p_style_map) + 1}"
            p_style_map[style_key] = p_style_name
            auto_styles.append(
                f'  <style:style style:name="{p_style_name}" style:family="paragraph">\n'
                f'    <style:paragraph-properties fo:text-align="{align_str}" '
                f'fo:margin-top="{sp_before}" fo:margin-bottom="{sp_after}"/>\n'
                f'  </style:style>'
            )
        else:
            p_style_name = p_style_map[style_key]

        runs_xml: List[str] = []
        for r in p.runs:
            runs_xml.append(self._render_run(r, auto_styles, t_style_map, used_fonts=used_fonts))

        content_str = "".join(runs_xml)
        tb_id = f"TextBox_{page_num}_{shape_idx}"

        return f"""        <draw:frame draw:name="{tb_id}" draw:style-name="gr1" svg:x="{x_cm}" svg:y="{y_cm}" svg:width="{w_cm}" svg:height="{h_cm}">
          <draw:text-box>
            <text:p text:style-name="{p_style_name}">{content_str}</text:p>
          </draw:text-box>
        </draw:frame>"""

    def _render_run(
        self,
        run: TextRun,
        auto_styles: List[str],
        t_style_map: Dict[Tuple[str, float, str, bool, bool, bool, bool], str],
        used_fonts: Optional[Set[str]] = None,
    ) -> str:
        """Render a TextRun to <text:span>, preserving inline line breaks."""
        font = run.font_name or "Helvetica"
        if used_fonts is not None:
            used_fonts.add(font)

        hex_c = _color_to_odf(run.color)
        t_key = (
            font,
            round(run.font_size, 1),
            hex_c,
            run.is_bold,
            run.is_italic,
            run.is_underline,
            run.is_strikethrough,
        )

        if t_key not in t_style_map:
            t_style_name = f"T{len(t_style_map) + 1}"
            t_style_map[t_key] = t_style_name

            escaped_font = xml_escape(font)
            props = [
                f'style:font-name="{escaped_font}"',
                f'fo:font-family="{escaped_font}"',
                f'fo:font-size="{run.font_size:.1f}pt"',
                f'fo:color="{hex_c}"',
            ]
            if run.is_bold:
                props.append('fo:font-weight="bold"')
            if run.is_italic:
                props.append('fo:font-style="italic"')
            if run.is_underline:
                props.append('style:text-underline-style="solid"')
            if run.is_strikethrough:
                props.append('style:text-line-through-style="solid"')

            auto_styles.append(
                f'  <style:style style:name="{t_style_name}" style:family="text">\n'
                f'    <style:text-properties {" ".join(props)}/>\n'
                f'  </style:style>'
            )
        else:
            t_style_name = t_style_map[t_key]

        escaped_txt = xml_escape(run.text)
        if "\n" in escaped_txt:
            span_inner = "<text:line-break/>".join(escaped_txt.split("\n"))
            return f'<text:span text:style-name="{t_style_name}">{span_inner}</text:span>'
        return f'<text:span text:style-name="{t_style_name}">{escaped_txt}</text:span>'

    def _render_image_shape(
        self,
        img: ImageBlock,
        pkg: ODFPackage,
        image_counter: List[int],
    ) -> str:
        """Embed raster or SVG image and render Presentation picture frame in ODF cm."""
        idx = image_counter[0]
        image_counter[0] += 1

        ext = img.file_extension
        fmt = img.format.lower()
        img_bytes = img.image_bytes
        if fmt in ("jpeg", "jpg"):
            media_type = MEDIA_TYPE_IMAGE_JPEG
        elif fmt == "gif":
            media_type = MEDIA_TYPE_IMAGE_GIF
        elif fmt == "tiff":
            media_type = MEDIA_TYPE_IMAGE_TIFF
        elif fmt == "svg":
            media_type = MEDIA_TYPE_IMAGE_SVG
        elif fmt in ("jp2", "jpx"):
            media_type = MEDIA_TYPE_IMAGE_PNG
            ext = ".png"
            if not img_bytes.startswith(b"\x89PNG"):
                rgba_buf, _, w, h = jpx_to_rgba(img_bytes)
                img_bytes = encode_rgba_png(w, h, rgba_buf)
        elif fmt == "webp":
            media_type = MEDIA_TYPE_IMAGE_WEBP
        else:
            media_type = MEDIA_TYPE_IMAGE_PNG

        part_name = f"Pictures/image{idx}{ext}"
        pkg.add_part(part_name, img_bytes, media_type=media_type)

        alt_text = xml_escape(img.alt_text or f"Picture_{idx}")
        x_cm = format_odf_cm(img.bbox.x0)
        y_cm = format_odf_cm(img.bbox.y0)
        w_cm = format_odf_cm(img.bbox.width, clamp_min=0.0)
        h_cm = format_odf_cm(img.bbox.height, clamp_min=0.0)

        return f"""        <draw:frame draw:name="{alt_text}" draw:style-name="gr1" svg:x="{x_cm}" svg:y="{y_cm}" svg:width="{w_cm}" svg:height="{h_cm}">
          <draw:image xlink:href="{part_name}" xlink:type="simple" xlink:show="embed" xlink:actuate="onLoad"/>
        </draw:frame>"""

    def _render_vector_shape(
        self,
        vec: VectorBlock,
        auto_styles: List[str],
        shape_id: int,
        slide_width: float,
        slide_height: float,
    ) -> str:
        """Render a VectorBlock to ODF Presentation <draw:path>."""
        return render_vector_path_odp(
            vec=vec,
            auto_styles=auto_styles,
            shape_id=shape_id,
            slide_width=slide_width,
            slide_height=slide_height,
        )

    def _render_table_shape(
        self,
        table: Table,
        auto_styles: List[str],
        p_style_map: Dict[Tuple[str, str, str], str],
        t_style_map: Dict[Tuple[str, float, str, bool, bool, bool, bool], str],
        col_style_map: Dict[float, str],
        cell_style_map: Dict[Tuple[Optional[str], str], str],
        used_fonts: Optional[Set[str]] = None,
        page_num: int = 1,
        shape_idx: int = 1,
    ) -> str:
        """Render a Table into a positioned frame with ODF centimeter coordinates."""
        bbox = table.bbox or BoundingBox(72, 100, 450, 200)
        x_cm = format_odf_cm(bbox.x0)
        y_cm = format_odf_cm(bbox.y0)
        w_cm = format_odf_cm(bbox.width, clamp_min=0.5)
        h_cm = format_odf_cm(bbox.height, clamp_min=0.5)

        tbl_name = f"Table_{page_num}_{shape_idx}"
        lines = [
            f'        <draw:frame draw:name="{tbl_name}" draw:style-name="gr1" svg:x="{x_cm}" svg:y="{y_cm}" svg:width="{w_cm}" svg:height="{h_cm}">',
            f'          <table:table table:name="{tbl_name}">',
        ]

        for w in table.col_widths:
            w_rounded = round(w, 2)
            if w_rounded not in col_style_map:
                col_sname = f"Col_{len(col_style_map) + 1}"
                col_style_map[w_rounded] = col_sname
                col_w_cm = format_odf_cm(w_rounded, clamp_min=0.5)
                auto_styles.append(
                    f'  <style:style style:name="{col_sname}" style:family="table-column">\n'
                    f'    <style:table-column-properties style:column-width="{col_w_cm}"/>\n'
                    f'  </style:style>'
                )
            else:
                col_sname = col_style_map[w_rounded]

            lines.append(f'            <table:table-column table:style-name="{col_sname}"/>')

        for row in table.rows:
            lines.append('            <table:table-row>')
            for cell in row.cells:
                bg_hex = _color_to_odf(cell.background_color) if cell.background_color else None
                border_str = "0.5pt solid #000000" if cell.borders else "none"

                cell_key = (bg_hex, border_str)
                if cell_key not in cell_style_map:
                    cell_sname = f"Cell_{len(cell_style_map) + 1}"
                    cell_style_map[cell_key] = cell_sname
                    c_props = [f'fo:border="{border_str}"']
                    if bg_hex:
                        c_props.append(f'fo:background-color="{bg_hex}"')
                    auto_styles.append(
                        f'  <style:style style:name="{cell_sname}" style:family="table-cell">\n'
                        f'    <style:table-cell-properties {" ".join(c_props)}/>\n'
                        f'  </style:style>'
                    )
                else:
                    cell_sname = cell_style_map[cell_key]

                span_attrs: List[str] = []
                if cell.col_span > 1:
                    span_attrs.append(f'table:number-columns-spanned="{cell.col_span}"')
                if cell.row_span > 1:
                    span_attrs.append(f'table:number-rows-spanned="{cell.row_span}"')
                span_str = (" " + " ".join(span_attrs)) if span_attrs else ""

                lines.append(f'              <table:table-cell office:value-type="string" table:style-name="{cell_sname}"{span_str}>')

                if not cell.content:
                    lines.append('                <text:p/>')
                else:
                    for b in cell.content:
                        if isinstance(b, Paragraph):
                            runs_str = "".join(
                                self._render_run(r, auto_styles, t_style_map, used_fonts=used_fonts)
                                for r in b.runs
                            )
                            lines.append(f'                <text:p>{runs_str}</text:p>')

                lines.append('              </table:table-cell>')
                if cell.col_span > 1:
                    for _ in range(cell.col_span - 1):
                        lines.append('              <table:covered-table-cell/>')

            lines.append('            </table:table-row>')

        lines.extend([
            '          </table:table>',
            '        </draw:frame>',
        ])
        return "\n".join(lines)

    def _build_styles_xml(
        self,
        layouts: List[OdpSlideLayoutSpec],
        used_fonts: Optional[Set[str]] = None,
    ) -> bytes:
        """Generate styles.xml declaring font faces, dash styles, page layouts, and master pages."""
        font_decls_xml = _build_font_face_decls_xml(used_fonts)
        page_layouts_xml = "\n".join(build_odp_page_layout_xml(spec) for spec in layouts)
        master_pages_xml = "\n".join(build_odp_master_page_xml(spec) for spec in layouts)

        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
                        xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
                        xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
                        xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
                        xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
                        xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
                        xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"
                        office:version="1.3">
{font_decls_xml}
  <office:styles>
    <draw:stroke-dash draw:name="Dash1" draw:style="rect" draw:dots1="1" draw:dots1-length="0.140cm" draw:distance="0.070cm"/>
    <style:default-style style:family="graphic">
      <style:graphic-properties draw:stroke="none" draw:fill="none"/>
    </style:default-style>
    <style:style style:name="Standard" style:family="paragraph"/>
  </office:styles>
  <office:automatic-styles>
{page_layouts_xml}
    <style:style style:name="dp1" style:family="drawing-page">
      <style:drawing-page-properties draw:fill="solid" draw:fill-color="#ffffff" presentation:background-visible="true" presentation:background-objects-visible="true"/>
    </style:style>
  </office:automatic-styles>
  <office:master-styles>
{master_pages_xml}
  </office:master-styles>
</office:document-styles>"""
        return xml.strip().encode("utf-8")

    @staticmethod
    def _build_meta_xml(metadata: Dict[str, str]) -> bytes:
        """Generate meta.xml containing presentation metadata."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = xml_escape(metadata.get("Title", ""))
        author = xml_escape(metadata.get("Author", "anyconvert"))
        subject = xml_escape(metadata.get("Subject", ""))

        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-meta xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
                      xmlns:dc="http://purl.org/dc/elements/1.1/"
                      xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0"
                      office:version="1.3">
  <office:meta>
    <meta:generator>anyconvert</meta:generator>
    <dc:title>{title}</dc:title>
    <dc:creator>{author}</dc:creator>
    <dc:subject>{subject}</dc:subject>
    <dc:date>{now_iso}</dc:date>
  </office:meta>
</office:document-meta>"""
        return xml.strip().encode("utf-8")


__all__ = ["OdpEmitter"]
