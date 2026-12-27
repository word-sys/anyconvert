"""Tests for Step 72: lazy stream decompression and demand-driven object evaluation."""

from __future__ import annotations

import struct
import time
import zlib

import pytest

from anyconvert.pdf.document import PDFDocument
from anyconvert.pdf.graphics.image import PDFImage
from anyconvert.pdf.parser import PDFIndirectRef, PDFName, PDFStream, PDFString
from anyconvert.pdf.xref import XRefResolver


def _assemble_pdf(objects: dict[int, bytes], trailer_extra: bytes = b"") -> bytes:
    """Assemble a valid classic-xref PDF 1.4 from {obj_id: body_bytes}."""
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    max_id = max(objects.keys())
    offsets: dict[int, int] = {}
    for oid in range(1, max_id + 1):
        if oid in objects:
            offsets[oid] = len(out)
            out.extend(f"{oid} 0 obj\n".encode("ascii"))
            out.extend(objects[oid])
            out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {max_id + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for oid in range(1, max_id + 1):
        if oid in offsets:
            out.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))
        else:
            out.extend(b"0000000000 65535 f \n")

    out.extend(
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R ".encode("ascii")
        + trailer_extra
        + f">>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _build_500_page_flat_pdf(num_pages: int = 500) -> bytes:
    """Build a 500-page PDF with FlateDecode content streams and Image XObjects on every page."""
    objects: dict[int, bytes] = {}
    next_id = 3
    page_ids: list[int] = []
    img_raw = zlib.compress(bytes([10, 120, 220]) * (4 * 4))

    for i in range(num_pages):
        content_raw = zlib.compress(
            f"BT /F1 12 Tf 72 720 Td (Page {i + 1}) Tj ET".encode("ascii")
        )
        c_id = next_id
        img_id = next_id + 1
        p_id = next_id + 2
        next_id += 3

        objects[c_id] = (
            f"<< /Length {len(content_raw)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + content_raw
            + b"\nendstream"
        )
        objects[img_id] = (
            f"<< /Type /XObject /Subtype /Image /Width 4 /Height 4 "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
            f"/Length {len(img_raw)} >>\nstream\n".encode("ascii")
            + img_raw
            + b"\nendstream"
        )
        objects[p_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /XObject << /Im0 {img_id} 0 R >> >> "
            f"/Contents {c_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(p_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {num_pages} >>".encode("ascii")
    return _assemble_pdf(objects)


def _build_500_page_balanced_pdf(groups: int = 50, per_group: int = 10) -> bytes:
    """Build a 500-page balanced multi-level /Pages tree with inherited attributes."""
    objects: dict[int, bytes] = {}
    next_id = 3
    group_ids: list[int] = []

    for g in range(groups):
        g_id = next_id
        next_id += 1
        group_ids.append(g_id)
        leaf_ids: list[int] = []
        for j in range(per_group):
            idx = g * per_group + j
            p_id = next_id
            c_id = next_id + 1
            next_id += 2
            c_raw = zlib.compress(f"BT (Balanced {idx}) Tj ET".encode("ascii"))
            objects[c_id] = (
                f"<< /Length {len(c_raw)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
                + c_raw
                + b"\nendstream"
            )
            objects[p_id] = f"<< /Type /Page /Parent {g_id} 0 R /Contents {c_id} 0 R >>".encode("ascii")
            leaf_ids.append(p_id)

        kids_str = " ".join(f"{lid} 0 R" for lid in leaf_ids)
        rot = 90 if g == 25 else 0
        objects[g_id] = (
            f"<< /Type /Pages /Parent 2 0 R /Count {per_group} /Rotate {rot} "
            f"/Kids [{kids_str}] >>"
        ).encode("ascii")

    top_kids = " ".join(f"{gid} 0 R" for gid in group_ids)
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[2] = (
        f"<< /Type /Pages /MediaBox [0 0 595 842] /Count {groups * per_group} "
        f"/Kids [{top_kids}] >>"
    ).encode("ascii")
    return _assemble_pdf(objects)


# ==============================================================================
# 1. PDFStream Lazy Decompression Lifecycle
# ==============================================================================


def test_pdf_stream_lazy_decode_and_indirect_filter() -> None:
    payload = b"Hello Lazy Stream Payload!" * 20
    compressed = zlib.compress(payload)
    pdf_bytes = _assemble_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Kids [] /Count 0 >>",
            3: b"/FlateDecode",
            4: (
                f"<< /Length {len(compressed)} /Filter 3 0 R >>\nstream\n".encode("ascii")
                + compressed
                + b"\nendstream"
            ),
        }
    )

    resolver = XRefResolver(pdf_bytes)
    stm = resolver.resolve_object(4)
    assert isinstance(stm, PDFStream)
    assert stm.raw_length == len(compressed)
    assert stm.is_decoded is False
    assert stm.decode_count == 0
    assert stm.get_raw_view().readonly is True

    # Default cache=False decompresses on demand without retaining bytes
    out1 = stm.decode(resolver=resolver)
    assert out1 == payload
    assert stm.decode_count == 1
    assert stm.is_decoded is False

    # cache=True retains decoded bytes and skips redundant decompression
    out2 = stm.decode(resolver=resolver, cache=True)
    assert out2 == payload
    assert stm.decode_count == 2
    assert stm.is_decoded is True

    out3 = stm.decode(resolver=resolver, cache=True)
    assert out3 is out2
    assert stm.decode_count == 2

    stm.release_decoded_cache()
    assert stm.is_decoded is False


# ==============================================================================
# 2. 500-Page PDF Instant Opening & Demand-Driven Access
# ==============================================================================


def test_500_page_flat_pdf_instant_open_and_lazy_streams() -> None:
    pdf_bytes = _build_500_page_flat_pdf(500)

    t0 = time.perf_counter()
    doc = PDFDocument(pdf_bytes)
    count = doc.page_count
    elapsed = time.perf_counter() - t0

    assert count == 500
    assert elapsed < 0.5, f"Expected instant open (<0.5s), took {elapsed:.3f}s"
    # Opening + reading page_count touches only /Root and /Pages (zero /Page or stream objects)
    assert len(doc.resolver._object_cache) <= 5

    # Demand-driven access to a single middle page
    page_250 = doc.get_page(250)
    assert len(doc.resolver._object_cache) <= 10

    # Getting lazy stream handles must NOT decompress payloads
    c_streams = doc.get_page_content_streams(page_250)
    assert len(c_streams) == 1
    c_stm = c_streams[0][0]
    assert c_stm.decode_count == 0 and c_stm.is_decoded is False

    img_streams = doc.get_page_image_streams(page_250)
    assert "Im0" in img_streams
    img_stm = img_streams["Im0"]
    assert img_stm.decode_count == 0 and img_stm.is_decoded is False

    # Reading page content bytes decompresses ONLY the content stream
    content = doc.get_page_content_bytes(page_250)
    assert b"Page 251" in content
    assert c_stm.decode_count == 1 and c_stm.is_decoded is False
    assert img_stm.decode_count == 0 and img_stm.is_decoded is False

    # Decoding the image XObject decompresses ONLY that image stream
    img = PDFImage.from_stream(img_stm, resolver=doc.resolver)
    assert img.width == 4 and img.height == 4
    assert img_stm.decode_count == 1 and img_stm.is_decoded is False

    # iter_pages yields strictly the requested slice lazily
    sliced = list(doc.iter_pages(248, 251))
    assert [idx for idx, _ in sliced] == [248, 249, 250]

    # Bounds checks
    with pytest.raises(IndexError):
        doc.get_page(-1)
    with pytest.raises(IndexError):
        doc.get_page(500)


def test_500_page_balanced_tree_lazy_inheritance() -> None:
    pdf_bytes = _build_500_page_balanced_pdf(groups=50, per_group=10)
    doc = PDFDocument(pdf_bytes)
    assert doc.page_count == 500
    assert len(doc.resolver._object_cache) <= 5

    # Page 250 sits in group 25 (rotation 90, inherited MediaBox [0 0 595 842])
    p250 = doc.get_page(250)
    assert doc.get_page_box(p250) == (0.0, 0.0, 595.0, 842.0)
    assert doc.get_page_rotation(p250) == 90
    assert b"Balanced 250" in doc.get_page_content_bytes(p250)
    # Even after reading page 250, only a tiny fraction of the 1052 objects are cached
    assert len(doc.resolver._object_cache) < 60

    # Page 0 and page 499 inherit rotation 0
    assert doc.get_page_rotation(doc.get_page(0)) == 0
    assert doc.get_page_rotation(doc.get_page(499)) == 0


def test_missing_pages_count_falls_back_gracefully() -> None:
    pdf_bytes = _assemble_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Kids [3 0 R 4 0 R] >>",  # /Count omitted
            3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
            4: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
        }
    )
    doc = PDFDocument(pdf_bytes)
    assert doc.page_count == 2
    assert doc.get_page(0).get("Type") == PDFName("Page")
    assert doc.get_page(1).get("Type") == PDFName("Page")


# ==============================================================================
# 3. Demand-Driven /ObjStm Evaluation
# ==============================================================================


def test_obj_stm_parses_only_requested_object() -> None:
    # Build an /ObjStm containing 50 PDFString objects (IDs 10..59)
    n_objs = 50
    header_parts: list[bytes] = []
    body_parts: list[bytes] = []
    rel_offset = 0
    for i in range(n_objs):
        oid = 10 + i
        item_bytes = f"(Item_{oid})".encode("ascii")
        header_parts.append(f"{oid} {rel_offset} ".encode("ascii"))
        body_parts.append(item_bytes + b" ")
        rel_offset += len(item_bytes) + 1

    header_bytes = b"".join(header_parts)
    stm_plain = header_bytes + b"".join(body_parts)
    stm_comp = zlib.compress(stm_plain)

    # Build a classic XRef stream (Type 1 for catalog/pages/xref/objstm, Type 2 for 10..59)
    obj1 = b"<< /Type /Catalog /Pages 2 0 R >>"
    obj2 = b"<< /Type /Pages /Kids [] /Count 0 >>"
    obj3 = (
        f"<< /Type /ObjStm /N {n_objs} /First {len(header_bytes)} "
        f"/Filter /FlateDecode /Length {len(stm_comp)} >>\nstream\n".encode("ascii")
        + stm_comp
        + b"\nendstream"
    )

    out = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    for oid, body in ((1, obj1), (2, obj2), (3, obj3)):
        offsets[oid] = len(out)
        out.extend(f"{oid} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_offset = len(out)
    offsets[4] = xref_offset

    # XRef stream entries for IDs 0..59 (/W [1 4 2])
    xref_rows = bytearray()
    xref_rows.extend(struct.pack(">BIH", 0, 0, 65535))  # 0: free
    for oid in (1, 2, 3, 4):
        xref_rows.extend(struct.pack(">BIH", 1, offsets[oid], 0))
    for oid in range(5, 10):
        xref_rows.extend(struct.pack(">BIH", 0, 0, 0))
    for i in range(n_objs):
        xref_rows.extend(struct.pack(">BIH", 2, 3, i))

    xref_comp = zlib.compress(bytes(xref_rows))
    out.extend(
        f"4 0 obj\n<< /Type /XRef /Size 60 /W [1 4 2] /Root 1 0 R "
        f"/Filter /FlateDecode /Length {len(xref_comp)} >>\nstream\n".encode("ascii")
        + xref_comp
        + b"\nendstream\nendobj\n"
    )
    out.extend(f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii"))

    resolver = XRefResolver(bytes(out))
    val = resolver.resolve_object(35)
    assert isinstance(val, PDFString)
    assert val.as_text() == "Item_35"

    # Only /ObjStm 3 and the single requested object 35 should be materialized in _object_cache
    assert set(resolver._object_cache.keys()) == {3, 35}
    assert isinstance(resolver.dereference(PDFIndirectRef(42, 0)), PDFString)
    assert set(resolver._object_cache.keys()) == {3, 35, 42}
