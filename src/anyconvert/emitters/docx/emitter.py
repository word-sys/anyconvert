"""Pure-Python WordprocessingML (DOCX) emitter conforming to ISO/IEC 29500."""

from __future__ import annotations

import datetime
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union
import zipfile

from anyconvert.common.color import Color
from anyconvert.common.geometry import BoundingBox
from anyconvert.emitters.base import (
    BaseEmitter,
    ConversionMode,
    color_to_hex,
    pt_to_dxa,
    pt_to_emu,
    pt_to_half_pt,
    xml_escape,
)
from anyconvert.emitters.docx.drawing import (
    render_vector_block_flow,
    render_vector_run_canvas,
    svg_path_to_drawingml,
)
from anyconvert.emitters.docx.numbering import build_default_numbering_xml
from anyconvert.emitters.docx.styles import (
    build_default_styles_xml,
    build_font_table_xml,
    compute_run_tracking_adjustment,
)
from anyconvert.exceptions import SerializationError
from anyconvert.typography.bidi import detect_base_direction, has_rtl_chars
from anyconvert.typography.cjk import has_cjk_chars
from anyconvert.ir.model import (
    Alignment,
    BlockNode,
    DocumentIR,
    DocumentPage,
    HeadingLevel,
    ImageBlock,
    OutlineItem,
    PageHeaderFooter,
    Paragraph,
    Table,
    TableCell,
    TableRow,
    TextRun,
    VectorBlock,
)
from anyconvert.packaging.opc import (
    CT_CORE_PROPERTIES,
    CT_EXTENDED_PROPERTIES,
    CT_GIF,
    CT_JPEG,
    CT_PNG,
    CT_SVG,
    CT_TIFF,
    CT_WEBP,
    CT_WORDPROCESSING_DOCUMENT,
    CT_WORDPROCESSING_FONTTABLE,
    CT_WORDPROCESSING_FOOTER,
    CT_WORDPROCESSING_HEADER,
    CT_WORDPROCESSING_NUMBERING,
    CT_WORDPROCESSING_SETTINGS,
    CT_WORDPROCESSING_STYLES,
    OPCPackage,
    RT_CORE_PROPERTIES,
    RT_EXTENDED_PROPERTIES,
    RT_FONTTABLE,
    RT_FOOTER,
    RT_HEADER,
    RT_IMAGE,
    RT_NUMBERING,
    RT_OFFICE_DOCUMENT,
    RT_SETTINGS,
    RT_STYLES,
)
from anyconvert.pdf.filters.jpx import jpx_to_rgba
from anyconvert.utils.png import encode_rgba_png


_ALIGN_MAP: Dict[Alignment, str] = {
    Alignment.LEFT: "left",
    Alignment.CENTER: "center",
    Alignment.RIGHT: "right",
    Alignment.JUSTIFIED: "both",
}

_HEADING_STYLE_MAP: Dict[HeadingLevel, str] = {
    HeadingLevel.H1: "Heading1",
    HeadingLevel.H2: "Heading2",
    HeadingLevel.H3: "Heading3",
    HeadingLevel.H4: "Heading4",
    HeadingLevel.H5: "Heading5",
    HeadingLevel.H6: "Heading6",
}


def _flatten_outlines(outlines: Sequence[OutlineItem]) -> List[OutlineItem]:
    """Flatten hierarchical OutlineItem tree in pre-order traversal."""
    flat: List[OutlineItem] = []

    def _visit(items: Sequence[OutlineItem]) -> None:
        for item in items:
            flat.append(item)
            if item.children:
                _visit(item.children)

    _visit(outlines)
    return flat


class DocxEmitter(BaseEmitter):
    """Pure-Python DOCX (WordprocessingML) emitter supporting Flow and Canvas modes."""

    def emit(
        self,
        doc_ir: DocumentIR,
        mode: ConversionMode = ConversionMode.FLOW,
    ) -> bytes:
        """Serialize a DocumentIR structure into a valid DOCX ZIP container archive.

        Args:
            doc_ir: Validated DocumentIR instance.
            mode: ConversionMode.FLOW (reflowable) or ConversionMode.CANVAS (absolute positioning).

        Returns:
            Raw bytes of the emitted .docx file.
        """
        if not doc_ir.pages:
            raise SerializationError("Cannot emit DOCX from empty DocumentIR")

        pkg = OPCPackage()

        # 1. Package-level relationships
        pkg.add_package_relationship(RT_OFFICE_DOCUMENT, "word/document.xml")
        pkg.add_package_relationship(RT_CORE_PROPERTIES, "docProps/core.xml")
        pkg.add_package_relationship(RT_EXTENDED_PROPERTIES, "docProps/app.xml")

        # 2. Add static Word parts
        pkg.add_part(
            "word/styles.xml",
            build_default_styles_xml(),
            content_type=CT_WORDPROCESSING_STYLES,
        )
        pkg.add_part(
            "word/numbering.xml",
            build_default_numbering_xml(),
            content_type=CT_WORDPROCESSING_NUMBERING,
        )
        pkg.add_part(
            "word/settings.xml",
            self._build_settings_xml(),
            content_type=CT_WORDPROCESSING_SETTINGS,
        )

        # Track fonts used across document
        used_fonts: Set[str] = {"Calibri", "Arial"}
        image_counter = 1

        # 3. Document part relationships and content
        doc_rels: Dict[str, str] = {}  # target -> rel_id

        # Headers and footers
        header_rel_id: Optional[str] = None
        footer_rel_id: Optional[str] = None

        first_page = doc_ir.pages[0]
        if first_page.header and first_page.header.content:
            hdr_xml = self._build_header_footer_xml(first_page.header, is_footer=False, used_fonts=used_fonts)
            pkg.add_part("word/header1.xml", hdr_xml, content_type=CT_WORDPROCESSING_HEADER)
            header_rel_id = "rIdHdr"
            doc_rels["header1.xml"] = header_rel_id

        if first_page.footer and first_page.footer.content:
            ftr_xml = self._build_header_footer_xml(first_page.footer, is_footer=True, used_fonts=used_fonts)
            pkg.add_part("word/footer1.xml", ftr_xml, content_type=CT_WORDPROCESSING_FOOTER)
            footer_rel_id = "rIdFtr"
            doc_rels["footer1.xml"] = footer_rel_id

        # 4. Generate word/document.xml content
        body_xml_lines: List[str] = []

        # Index PDF outline/bookmark items by 1-based target page number
        outlines_by_page: Dict[int, List[OutlineItem]] = {}
        if doc_ir.outlines:
            for item in _flatten_outlines(doc_ir.outlines):
                if item.page_number is not None and item.title.strip():
                    outlines_by_page.setdefault(item.page_number, []).append(item)
        bookmark_counter = 1

        total_pages = len(doc_ir.pages)
        for page_idx, page in enumerate(doc_ir.pages):
            page_num = page.page_number if page.page_number > 0 else page_idx + 1
            pending_outlines = list(outlines_by_page.get(page_num, []))
            matched_para_overrides: Dict[int, Tuple[int, Tuple[int, str]]] = {}

            if pending_outlines:
                remaining_outlines: List[OutlineItem] = []
                used_para_indices: Set[int] = set()
                for item in pending_outlines:
                    norm_title = item.title.strip().lower()
                    matched_idx: Optional[int] = None
                    for b_idx, blk in enumerate(page.blocks):
                        if (
                            b_idx not in used_para_indices
                            and isinstance(blk, Paragraph)
                            and blk.text.strip().lower() == norm_title
                        ):
                            matched_idx = b_idx
                            break
                    if matched_idx is not None:
                        used_para_indices.add(matched_idx)
                        lvl = max(1, min(6, item.level))
                        bm_id = bookmark_counter
                        bookmark_counter += 1
                        bm_name = f"_bm_{bm_id}"
                        matched_para_overrides[matched_idx] = (lvl, (bm_id, bm_name))
                    else:
                        remaining_outlines.append(item)

                # Emit anchor heading paragraphs for outline items without a matching paragraph
                for item in remaining_outlines:
                    lvl = max(1, min(6, item.level))
                    bm_id = bookmark_counter
                    bookmark_counter += 1
                    bm_name = f"_bm_{bm_id}"
                    body_xml_lines.append(
                        self._render_outline_anchor_paragraph(
                            title=item.title,
                            level=lvl,
                            bookmark_id=bm_id,
                            bookmark_name=bm_name,
                        )
                    )

            if mode == ConversionMode.CANVAS:
                # Group vector blocks into a single zero-spacing paragraph with behindDoc="1" drawings
                vector_runs: List[str] = []
                shape_id = (page_idx + 1) * 1000
                for block in page.blocks:
                    if isinstance(block, VectorBlock) and block.svg_path:
                        shape_id += 1
                        vr = self._render_vector_run(block, page.width, page.height, shape_id)
                        if vr:
                            vector_runs.append(vr)
                if vector_runs:
                    body_xml_lines.append(
                        '    <w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="1" w:lineRule="exact"/></w:pPr>\n'
                        + "".join(vector_runs)
                        + "    </w:p>"
                    )
                for b_idx, block in enumerate(page.blocks):
                    if not isinstance(block, VectorBlock):
                        ov = matched_para_overrides.get(b_idx)
                        b_xml = self._render_block(
                            block=block,
                            pkg=pkg,
                            doc_rels=doc_rels,
                            used_fonts=used_fonts,
                            image_counter_ref=[image_counter],
                            mode=mode,
                            page_width=page.width,
                            page_blocks=page.blocks,
                            outline_level_override=ov[0] if ov else None,
                            bookmark=ov[1] if ov else None,
                        )
                        if b_xml:
                            body_xml_lines.append(b_xml)
                        image_counter = pkg_images_count(pkg) + 1
            else:
                # Page content blocks
                for b_idx, block in enumerate(page.blocks):
                    ov = matched_para_overrides.get(b_idx)
                    b_xml = self._render_block(
                        block=block,
                        pkg=pkg,
                        doc_rels=doc_rels,
                        used_fonts=used_fonts,
                        image_counter_ref=[image_counter],
                        mode=mode,
                        page_width=page.width,
                        page_blocks=page.blocks,
                        outline_level_override=ov[0] if ov else None,
                        bookmark=ov[1] if ov else None,
                    )
                    if b_xml:
                        body_xml_lines.append(b_xml)
                    image_counter = pkg_images_count(pkg) + 1

            # Insert page break between pages (except last)
            if page_idx < total_pages - 1:
                body_xml_lines.append(
                    '    <w:p><w:r><w:br w:type="page"/></w:r></w:p>'
                )

        # Section properties on last page (or overall document)
        pg_w = pt_to_dxa(first_page.width)
        pg_h = pt_to_dxa(first_page.height)
        if mode == ConversionMode.CANVAS:
            m_top = 0
            m_bottom = 0
            m_left = 0
            m_right = 0
        else:
            m_top = pt_to_dxa(first_page.margin_top)
            m_bottom = pt_to_dxa(first_page.margin_bottom)
            m_left = pt_to_dxa(first_page.margin_left)
            m_right = pt_to_dxa(first_page.margin_right)

        sect_lines = [
            "    <w:sectPr>",
        ]
        if header_rel_id:
            sect_lines.append(f'      <w:headerReference w:type="default" r:id="{header_rel_id}"/>')
        if footer_rel_id:
            sect_lines.append(f'      <w:footerReference w:type="default" r:id="{footer_rel_id}"/>')

        sect_lines.extend([
            f'      <w:pgSz w:w="{pg_w}" w:h="{pg_h}"/>',
            f'      <w:pgMar w:top="{m_top}" w:right="{m_right}" w:bottom="{m_bottom}" '
            f'w:left="{m_left}" w:header="720" w:footer="720" w:gutter="0"/>',
            "    </w:sectPr>",
        ])
        body_xml_lines.extend(sect_lines)

        document_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"\n'
            '            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"\n'
            '            xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"\n'
            '            xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"\n'
            '            xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"\n'
            '            xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"\n'
            '            xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">\n'
            "  <w:body>\n"
            + "\n".join(body_xml_lines)
            + "\n  </w:body>\n</w:document>"
        )

        doc_part = pkg.add_part(
            "word/document.xml",
            document_xml.encode("utf-8"),
            content_type=CT_WORDPROCESSING_DOCUMENT,
        )

        # Connect document relationships
        doc_part.add_relationship(RT_STYLES, "styles.xml")
        doc_part.add_relationship(RT_NUMBERING, "numbering.xml")
        doc_part.add_relationship(RT_SETTINGS, "settings.xml")

        if header_rel_id:
            doc_part.add_relationship(RT_HEADER, "header1.xml", rel_id=header_rel_id)
        if footer_rel_id:
            doc_part.add_relationship(RT_FOOTER, "footer1.xml", rel_id=footer_rel_id)

        # Add image relationships
        for target, rel_id in doc_rels.items():
            if target.startswith("media/"):
                doc_part.add_relationship(RT_IMAGE, target, rel_id=rel_id)

        # 5. Register metric-compatible fontTable.xml and relationship
        pkg.register_font_table(
            self._build_font_table_xml(used_fonts),
            document_part_name="word/document.xml",
            part_name="word/fontTable.xml",
        )

        # 6. Add docProps/core.xml & app.xml
        pkg.add_part(
            "docProps/core.xml",
            self._build_core_properties_xml(doc_ir.metadata),
            content_type=CT_CORE_PROPERTIES,
        )
        pkg.add_part(
            "docProps/app.xml",
            self._build_app_properties_xml(total_pages),
            content_type=CT_EXTENDED_PROPERTIES,
        )

        pkg.validate_relationships()
        return pkg.to_bytes()

    def _render_block(
        self,
        block: BlockNode,
        pkg: OPCPackage,
        doc_rels: Dict[str, str],
        used_fonts: Set[str],
        image_counter_ref: List[int],
        mode: ConversionMode,
        page_width: float = 612.0,
        page_blocks: Optional[Sequence[BlockNode]] = None,
        outline_level_override: Optional[int] = None,
        bookmark: Optional[Tuple[int, str]] = None,
    ) -> str:
        """Render a single BlockNode to WordprocessingML XML string."""
        if isinstance(block, Paragraph):
            return self._render_paragraph(
                block,
                used_fonts=used_fonts,
                mode=mode,
                page_width=page_width,
                page_blocks=page_blocks,
                outline_level_override=outline_level_override,
                bookmark=bookmark,
            )
        elif isinstance(block, Table):
            return self._render_table(block, used_fonts=used_fonts)
        elif isinstance(block, ImageBlock):
            return self._render_image(
                img=block,
                pkg=pkg,
                doc_rels=doc_rels,
                image_counter_ref=image_counter_ref,
                mode=mode,
            )
        elif isinstance(block, VectorBlock):
            shape_id = 5000 + image_counter_ref[0]
            image_counter_ref[0] += 1
            return render_vector_block_flow(block, shape_id, page_width)
        return ""

    def _render_outline_anchor_paragraph(
        self,
        title: str,
        level: int,
        bookmark_id: int,
        bookmark_name: str,
    ) -> str:
        """Emit a Word Navigation Pane heading bookmark anchor paragraph."""
        lvl = max(1, min(6, level))
        style_name = f"Heading{lvl}"
        esc_title = xml_escape(title)
        return (
            "    <w:p>\n"
            "      <w:pPr>\n"
            f'        <w:pStyle w:val="{style_name}"/>\n'
            f'        <w:outlineLvl w:val="{lvl - 1}"/>\n'
            "      </w:pPr>\n"
            f'      <w:bookmarkStart w:id="{bookmark_id}" w:name="{xml_escape(bookmark_name)}"/>\n'
            f'      <w:r><w:t xml:space="preserve">{esc_title}</w:t></w:r>\n'
            f'      <w:bookmarkEnd w:id="{bookmark_id}"/>\n'
            "    </w:p>"
        )

    def _render_paragraph(
        self,
        p: Paragraph,
        used_fonts: Set[str],
        mode: ConversionMode,
        page_width: float = 612.0,
        page_blocks: Optional[Sequence[BlockNode]] = None,
        outline_level_override: Optional[int] = None,
        bookmark: Optional[Tuple[int, str]] = None,
    ) -> str:
        """Render a DIR Paragraph to <w:p>."""
        p_pr_elements: List[str] = []

        effective_outline_lvl: Optional[int] = None
        if p.heading_level and p.heading_level in _HEADING_STYLE_MAP:
            style_name = _HEADING_STYLE_MAP[p.heading_level]
            p_pr_elements.append(f'      <w:pStyle w:val="{style_name}"/>')
            effective_outline_lvl = p.heading_level.value
        elif outline_level_override is not None:
            lvl = max(1, min(6, outline_level_override))
            p_pr_elements.append(f'      <w:pStyle w:val="Heading{lvl}"/>')
            effective_outline_lvl = lvl

        # 2. Canvas mode absolute frame placement (sequence #5)
        if mode == ConversionMode.CANVAS and p.bbox is not None:
            min_right = page_width - 36.0
            if page_blocks:
                for o in page_blocks:
                    if o is p or not hasattr(o, "bbox") or o.bbox is None:
                        continue
                    if not (o.bbox.y1 <= p.bbox.y0 or o.bbox.y0 >= p.bbox.y1):
                        if o.bbox.x0 >= p.bbox.x1 - 2.0:
                            min_right = min(min_right, o.bbox.x0 - 4.0)

            avail_w = max(p.bbox.width, min_right - p.bbox.x0)
            is_left = p.alignment == Alignment.LEFT or p.alignment is None
            calc_w = avail_w if is_left else min(avail_w, max(p.bbox.width + 12.0, p.bbox.width * 1.05))
            w_dxa = pt_to_dxa(calc_w)
            h_dxa = pt_to_dxa(p.bbox.height)
            x_dxa = pt_to_dxa(p.bbox.x0)
            y_dxa = pt_to_dxa(p.bbox.y0)
            p_pr_elements.append(
                f'      <w:framePr w:w="{w_dxa}" w:h="{h_dxa}" w:hRule="atLeast" '
                f'w:x="{x_dxa}" w:y="{y_dxa}" w:hAnchor="page" w:vAnchor="page" w:wrap="none"/>'
            )

        # 3. Lists & bullets (sequence #7)
        if p.list_marker:
            num_id = 1 if p.list_marker in ("•", "o", "▪", "-", "*", "–", "—") else 2
            ilvl = max(0, min(8, p.list_level))
            p_pr_elements.append(
                f'      <w:numPr><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>'
            )

        # 4. CJK Kinsoku Shori line-breaking flag (sequence #13)
        if has_cjk_chars(p.text):
            p_pr_elements.append("      <w:kinsoku/>")

        # 5. Bidirectional RTL paragraph flag (sequence #19)
        if detect_base_direction(p.text) == "R":
            p_pr_elements.append("      <w:bidi/>")

        # 5. Spacing (sequence #21)
        sp_before = pt_to_dxa(p.space_before)
        sp_after = pt_to_dxa(p.space_after)
        line_val = int(round(240 * p.line_spacing)) if p.line_spacing > 0 else 240
        if sp_before > 0 or sp_after > 0 or line_val != 240:
            p_pr_elements.append(
                f'      <w:spacing w:before="{sp_before}" w:after="{sp_after}" '
                f'w:line="{line_val}" w:lineRule="auto"/>'
            )

        # 5. Indentation (sequence #22)
        if mode != ConversionMode.CANVAS:
            ind_left = pt_to_dxa(p.indent_left)
            ind_right = pt_to_dxa(p.indent_right)
            ind_first = pt_to_dxa(p.indent_first_line)
            if ind_left > 0 or ind_right > 0 or ind_first != 0:
                ind_attrs: List[str] = []
                if ind_left > 0:
                    ind_attrs.append(f'w:left="{ind_left}"')
                if ind_right > 0:
                    ind_attrs.append(f'w:right="{ind_right}"')
                if ind_first > 0:
                    ind_attrs.append(f'w:firstLine="{ind_first}"')
                elif ind_first < 0:
                    ind_attrs.append(f'w:hanging="{-ind_first}"')
                p_pr_elements.append(f'      <w:ind {" ".join(ind_attrs)}/>')

        # 6. Alignment (sequence #26)
        jc_val = _ALIGN_MAP.get(p.alignment, "left")
        if jc_val != "left":
            p_pr_elements.append(f'      <w:jc w:val="{jc_val}"/>')

        # 7. Outline level (sequence #33) for Word Navigation Pane when bound to a bookmark
        if outline_level_override is not None and effective_outline_lvl is not None:
            p_pr_elements.append(f'      <w:outlineLvl w:val="{effective_outline_lvl - 1}"/>')

        is_heading = bool(effective_outline_lvl is not None)
        runs_xml: List[str] = []
        for run in p.runs:
            runs_xml.append(self._render_run(run, used_fonts=used_fonts, is_heading=is_heading))

        p_pr_str = ""
        if p_pr_elements:
            p_pr_str = "    <w:pPr>\n" + "\n".join(p_pr_elements) + "\n    </w:pPr>\n"

        if bookmark is not None:
            bm_id, bm_name = bookmark
            return (
                f"    <w:p>\n{p_pr_str}"
                f'      <w:bookmarkStart w:id="{bm_id}" w:name="{xml_escape(bm_name)}"/>\n'
                + "\n".join(runs_xml)
                + f'\n      <w:bookmarkEnd w:id="{bm_id}"/>\n    </w:p>'
            )

        return f"    <w:p>\n{p_pr_str}" + "\n".join(runs_xml) + "\n    </w:p>"

    def _render_run(
        self,
        run: TextRun,
        used_fonts: Set[str],
        is_heading: bool = False,
    ) -> str:
        """Render a TextRun to <w:r>."""
        r_pr_elements: List[str] = []

        font = run.font_name or "Calibri"
        used_fonts.add(font)
        run_has_rtl = has_rtl_chars(run.text)
        run_has_cjk = has_cjk_chars(run.text)
        ea_attr = f' w:eastAsia="{xml_escape(font)}"' if run_has_cjk else ""
        cs_attr = f' w:cs="{xml_escape(font)}"' if run_has_rtl else ""
        r_pr_elements.append(
            f'        <w:rFonts w:ascii="{xml_escape(font)}" w:hAnsi="{xml_escape(font)}"{ea_attr}{cs_attr}/>'
        )

        if run.is_bold:
            r_pr_elements.append("        <w:b/>")
        if run.is_italic:
            r_pr_elements.append("        <w:i/>")
        if run.is_underline:
            r_pr_elements.append('        <w:u w:val="single"/>')
        if run.is_strikethrough:
            r_pr_elements.append("        <w:strike/>")

        # Color: emit for non-black, or always emit if inside a heading to preserve exact color
        hex_c = color_to_hex(run.color)
        if hex_c != "000000" or is_heading:
            r_pr_elements.append(f'        <w:color w:val="{hex_c}"/>')

        # Character spacing & width scaling micro-adjustments for metric-compatible fallbacks
        spacing_dxa, width_scale_pct = compute_run_tracking_adjustment(run)
        if spacing_dxa != 0:
            r_pr_elements.append(f'        <w:spacing w:val="{spacing_dxa}"/>')
        if width_scale_pct is not None:
            r_pr_elements.append(f'        <w:w w:val="{width_scale_pct}"/>')

        # Font size (in half-points)
        sz_val = pt_to_half_pt(run.font_size)
        r_pr_elements.append(f'        <w:sz w:val="{sz_val}"/>')
        r_pr_elements.append(f'        <w:szCs w:val="{sz_val}"/>')
        if run_has_rtl:
            r_pr_elements.append("        <w:rtl/>")

        r_pr_str = ""
        if r_pr_elements:
            r_pr_str = "      <w:rPr>\n" + "\n".join(r_pr_elements) + "\n      </w:rPr>\n"

        escaped_txt = xml_escape(run.text)
        if "\n" in escaped_txt:
            parts = escaped_txt.split("\n")
            t_xml = "<w:br/>".join(f'<w:t xml:space="preserve">{p}</w:t>' for p in parts)
            return f"      <w:r>\n{r_pr_str}        {t_xml}\n      </w:r>"
        return f"      <w:r>\n{r_pr_str}        <w:t xml:space=\"preserve\">{escaped_txt}</w:t>\n      </w:r>"

    def _render_table(self, table: Table, used_fonts: Set[str]) -> str:
        """Render a DIR Table to <w:tbl>."""
        lines = [
            "    <w:tbl>",
            "      <w:tblPr>",
            '        <w:tblStyle w:val="TableGrid"/>',
            '        <w:tblW w:w="0" w:type="auto"/>',
            f'        <w:jc w:val="{_ALIGN_MAP.get(table.alignment, "center")}"/>',
            "      </w:tblPr>",
            "      <w:tblGrid>",
        ]

        for w in table.col_widths:
            lines.append(f'        <w:gridCol w:w="{pt_to_dxa(w)}"/>')
        lines.append("      </w:tblGrid>")

        for row in table.rows:
            lines.append("      <w:tr>")
            r_pr: List[str] = []
            if row.height > 0:
                r_pr.append(f'        <w:trHeight w:val="{pt_to_dxa(row.height)}" w:hRule="atLeast"/>')
            if row.is_header:
                r_pr.append("        <w:tblHeader/>")
            if r_pr:
                lines.append("        <w:trPr>\n" + "\n".join(r_pr) + "\n        </w:trPr>")

            for cell in row.cells:
                lines.append("        <w:tc>")
                tc_pr: List[str] = [
                    f'          <w:tcW w:w="{pt_to_dxa(cell.width)}" w:type="dxa"/>'
                ]
                if cell.col_span > 1:
                    tc_pr.append(f'          <w:gridSpan w:val="{cell.col_span}"/>')
                if cell.row_span > 1:
                    tc_pr.append('          <w:vMerge w:val="restart"/>')

                if cell.background_color is not None:
                    c_hex = color_to_hex(cell.background_color)
                    tc_pr.append(f'          <w:shd w:val="clear" w:color="auto" w:fill="{c_hex}"/>')

                lines.append("          <w:tcPr>\n" + "\n".join(tc_pr) + "\n          </w:tcPr>")

                if not cell.content:
                    lines.append("          <w:p/>")
                else:
                    for b in cell.content:
                        if isinstance(b, Paragraph):
                            lines.append(self._render_paragraph(b, used_fonts=used_fonts, mode=ConversionMode.FLOW))
                        elif isinstance(b, Table):
                            lines.append(self._render_table(b, used_fonts=used_fonts))

                lines.append("        </w:tc>")
            lines.append("      </w:tr>")

        lines.append("    </w:tbl>")
        return "\n".join(lines)

    def _render_image(
        self,
        img: ImageBlock,
        pkg: OPCPackage,
        doc_rels: Dict[str, str],
        image_counter_ref: List[int],
        mode: ConversionMode,
    ) -> str:
        """Embed raster image and render DrawingML element."""
        img_num = image_counter_ref[0]
        image_counter_ref[0] += 1

        ext = img.file_extension
        fmt = img.format.lower()
        img_bytes = img.image_bytes
        if fmt in ("jpeg", "jpg"):
            content_type = CT_JPEG
        elif fmt == "gif":
            content_type = CT_GIF
        elif fmt == "tiff":
            content_type = CT_TIFF
        elif fmt == "svg":
            content_type = CT_SVG
        elif fmt in ("jp2", "jpx"):
            content_type = CT_PNG
            ext = ".png"
            if not img_bytes.startswith(b"\x89PNG"):
                rgba_buf, _, w, h = jpx_to_rgba(img_bytes)
                img_bytes = encode_rgba_png(w, h, rgba_buf)
        elif fmt == "webp":
            content_type = CT_WEBP
        else:
            content_type = CT_PNG

        img_part_name = f"word/media/image{img_num}{ext}"
        rel_target = f"media/image{img_num}{ext}"

        pkg.add_part(img_part_name, img_bytes, content_type=content_type)

        rel_id = f"rIdImg{img_num}"
        doc_rels[rel_target] = rel_id

        cx_emu = pt_to_emu(img.bbox.width)
        cy_emu = pt_to_emu(img.bbox.height)
        alt_str = xml_escape(img.alt_text or f"Picture {img_num}")

        if mode == ConversionMode.CANVAS:
            x_emu = pt_to_emu(img.bbox.x0)
            y_emu = pt_to_emu(img.bbox.y0)
            drawing_xml = f"""    <w:p>
      <w:r>
        <w:drawing>
          <wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="251658240"
                     behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">
            <wp:simplePos x="0" y="0"/>
            <wp:positionH relativeFrom="page">
              <wp:posOffset>{x_emu}</wp:posOffset>
            </wp:positionH>
            <wp:positionV relativeFrom="page">
              <wp:posOffset>{y_emu}</wp:posOffset>
            </wp:positionV>
            <wp:extent cx="{cx_emu}" cy="{cy_emu}"/>
            <wp:effectExtent l="0" t="0" r="0" b="0"/>
            <wp:wrapNone/>
            <wp:docPr id="{img_num}" name="{alt_str}"/>
            <wp:cNvGraphicFramePr/>
            <a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
              <a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">
                <pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">
                  <pic:nvPicPr>
                    <pic:cNvPr id="{img_num}" name="{alt_str}"/>
                    <pic:cNvPicPr/>
                  </pic:nvPicPr>
                  <pic:blipFill>
                    <a:blip r:embed="{rel_id}"/>
                    <a:stretch><a:fillRect/></a:stretch>
                  </pic:blipFill>
                  <pic:spPr>
                    <a:xfrm>
                      <a:off x="0" y="0"/>
                      <a:ext cx="{cx_emu}" cy="{cy_emu}"/>
                    </a:xfrm>
                    <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
                  </pic:spPr>
                </pic:pic>
              </a:graphicData>
            </a:graphic>
          </wp:anchor>
        </w:drawing>
      </w:r>
    </w:p>"""
        else:
            drawing_xml = f"""    <w:p>
      <w:r>
        <w:drawing>
          <wp:inline distT="0" distB="0" distL="0" distR="0">
            <wp:extent cx="{cx_emu}" cy="{cy_emu}"/>
            <wp:effectExtent l="0" t="0" r="0" b="0"/>
            <wp:docPr id="{img_num}" name="{alt_str}"/>
            <wp:cNvGraphicFramePr/>
            <a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
              <a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">
                <pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">
                  <pic:nvPicPr>
                    <pic:cNvPr id="{img_num}" name="{alt_str}"/>
                    <pic:cNvPicPr/>
                  </pic:nvPicPr>
                  <pic:blipFill>
                    <a:blip r:embed="{rel_id}"/>
                    <a:stretch><a:fillRect/></a:stretch>
                  </pic:blipFill>
                  <pic:spPr>
                    <a:xfrm>
                      <a:off x="0" y="0"/>
                      <a:ext cx="{cx_emu}" cy="{cy_emu}"/>
                    </a:xfrm>
                    <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
                  </pic:spPr>
                </pic:pic>
              </a:graphicData>
            </a:graphic>
          </wp:inline>
        </w:drawing>
      </w:r>
    </w:p>"""

        return drawing_xml

    def _render_vector_run(
        self,
        vec: VectorBlock,
        page_width: float,
        page_height: float,
        shape_id: int,
    ) -> str:
        """Render a VectorBlock to a DrawingML run (<w:r><w:drawing>...)."""
        return render_vector_run_canvas(vec, shape_id, page_width, page_height)

    def _build_header_footer_xml(
        self,
        hf: PageHeaderFooter,
        is_footer: bool,
        used_fonts: Set[str],
    ) -> bytes:
        """Generate word/header1.xml or word/footer1.xml content."""
        root_tag = "w:ftr" if is_footer else "w:hdr"
        style_id = "Footer" if is_footer else "Header"

        p_lines: List[str] = []
        for p in hf.content:
            p_lines.append(
                f'  <w:p>\n    <w:pPr><w:pStyle w:val="{style_id}"/></w:pPr>\n'
                + "\n".join(self._render_run(r, used_fonts) for r in p.runs)
                + "\n  </w:p>"
            )

        if not p_lines:
            p_lines.append(f'  <w:p><w:pPr><w:pStyle w:val="{style_id}"/></w:pPr></w:p>')

        xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<{root_tag} xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"\n'
            '       xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
            + "\n".join(p_lines)
            + f"\n</{root_tag}>"
        )
        return xml.encode("utf-8")

    @staticmethod
    def _build_settings_xml() -> bytes:
        """Generate word/settings.xml content."""
        xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:settings xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:defaultTabStop w:val="720"/>
  <w:characterSpacingControl w:val="doNotCompress"/>
  <w:compat>
    <w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="15"/>
  </w:compat>
</w:settings>"""
        return xml.strip().encode("utf-8")

    @staticmethod
    def _build_font_table_xml(fonts: Set[str]) -> bytes:
        """Generate word/fontTable.xml with metric-compatible <w:altName> fallbacks."""
        return build_font_table_xml(fonts)

    @staticmethod
    def _build_core_properties_xml(metadata: Dict[str, str]) -> bytes:
        """Generate docProps/core.xml content."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = xml_escape(metadata.get("Title", ""))
        author = xml_escape(metadata.get("Author", "anyconvert"))
        subject = xml_escape(metadata.get("Subject", ""))

        xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
                   xmlns:dc="http://purl.org/dc/elements/1.1/"
                   xmlns:dcterms="http://purl.org/dc/terms/"
                   xmlns:dcmitype="http://purl.org/dc/dcmitype/"
                   xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:title>{title}</dc:title>
  <dc:creator>{author}</dc:creator>
  <dc:subject>{subject}</dc:subject>
  <cp:lastModifiedBy>{author}</cp:lastModifiedBy>
  <dcterms:created xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:created>
  <dcterms:modified xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:modified>
</cp:coreProperties>"""
        return xml.strip().encode("utf-8")

    @staticmethod
    def _build_app_properties_xml(total_pages: int) -> bytes:
        """Generate docProps/app.xml content."""
        xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
            xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>anyconvert</Application>
  <DocSecurity>0</DocSecurity>
  <ScaleCrop>false</ScaleCrop>
  <Pages>{total_pages}</Pages>
  <Words>0</Words>
  <Characters>0</Characters>
  <Company></Company>
  <Lines>0</Lines>
  <Paragraphs>0</Paragraphs>
  <TotalTime>1</TotalTime>
  <AppVersion>16.0000</AppVersion>
</Properties>"""
        return xml.strip().encode("utf-8")


def pkg_images_count(pkg: OPCPackage) -> int:
    """Count how many media images are currently registered in package."""
    return sum(1 for name in pkg.parts if name.startswith("word/media/"))


def _svg_path_to_drawingml(svg_path: str, scale: float = 100.0) -> str:
    """Convert an SVG path with M, L, C, Z commands to DrawingML path markup."""
    return svg_path_to_drawingml(svg_path, scale=scale)


__all__ = ["DocxEmitter"]
