"""Tests for Step 74: bounded dual-limit LRU caches in XRefResolver and PDFDocument."""

from __future__ import annotations

import struct
import tracemalloc
import zlib

import pytest

from anyconvert.pdf.document import PDFDocument
from anyconvert.pdf.parser import PDFString
from anyconvert.pdf.xref import XRefResolver
from tests.test_lazy_loading import _assemble_pdf, _build_500_page_flat_pdf


def test_lru_object_eviction_order_and_reread() -> None:
    # Build 5 independent PDF string objects (IDs 3..7) with backslash escape so value is bytes
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [] /Count 0 >>",
    }
    for idx in range(5):
        objects[3 + idx] = f"(Obj\\_{idx})".encode("ascii")

    pdf_bytes = _assemble_pdf(objects)
    resolver = XRefResolver(pdf_bytes, max_cache_objects=4)

    # Load 4 objects -> cache full, 0 evictions
    for oid in (3, 4, 5, 6):
        obj = resolver.resolve_object(oid)
        assert isinstance(obj, PDFString) and obj.as_text() == f"Obj_{oid - 3}"

    assert resolver.cache_stats.object_count == 4
    assert resolver.cache_stats.object_evictions == 0

    # Promote object 3 to MRU; object 4 becomes true LRU
    hit_3 = resolver.resolve_object(3)
    assert isinstance(hit_3, PDFString) and hit_3.as_text() == "Obj_0"
    assert resolver.cache_stats.object_hits == 1

    # Load object 7 -> evicts object 4 (not object 3)
    obj_7 = resolver.resolve_object(7)
    assert isinstance(obj_7, PDFString) and obj_7.as_text() == "Obj_4"
    assert set(resolver._object_cache.keys()) == {3, 5, 6, 7}
    assert resolver.cache_stats.object_evictions == 1

    # Re-resolving evicted object 4 transparently re-parses from file
    reloaded_4 = resolver.resolve_object(4)
    assert isinstance(reloaded_4, PDFString) and reloaded_4.as_text() == "Obj_1"
    assert len(resolver._object_cache) == 4


def test_byte_budget_oversized_disabled_and_validation() -> None:
    # Negative limits rejected
    with pytest.raises(ValueError, match="max_cache_objects"):
        XRefResolver(b"", max_cache_objects=-1)
    with pytest.raises(ValueError, match="max_cache_bytes"):
        XRefResolver(b"", max_cache_bytes=-1)
    with pytest.raises(ValueError, match="max_obj_stm_cache"):
        XRefResolver(b"", max_obj_stm_cache=-1)
    with pytest.raises(ValueError, match="max_obj_stm_bytes"):
        XRefResolver(b"", max_obj_stm_bytes=-1)

    # Build PDF with small escaped strings and one oversized escaped string
    small_a = b"(a\\n" + b"A" * 200 + b")"
    small_b = b"(b\\n" + b"B" * 200 + b")"
    small_c = b"(c\\n" + b"C" * 200 + b")"
    huge = b"(h\\n" + b"H" * 4000 + b")"
    pdf_bytes = _assemble_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Kids [] /Count 0 >>",
            3: small_a,
            4: small_b,
            5: small_c,
            6: huge,
        }
    )

    # Budget allows ~2 small objects (each ~266 bytes) and rejects the ~4066-byte object
    resolver = XRefResolver(pdf_bytes, max_cache_objects=100, max_cache_bytes=600)
    assert isinstance(resolver.resolve_object(3), PDFString)
    assert isinstance(resolver.resolve_object(4), PDFString)
    assert isinstance(resolver.resolve_object(5), PDFString)
    assert resolver.cache_stats.object_bytes <= 600
    assert resolver.cache_stats.object_evictions >= 1

    before_keys = set(resolver._object_cache.keys())
    huge_obj = resolver.resolve_object(6)
    assert isinstance(huge_obj, PDFString) and len(huge_obj.as_bytes()) == 4002
    # Oversized single object must NOT wipe existing working set
    assert set(resolver._object_cache.keys()) == before_keys

    # Disabled cache (max_cache_objects=0)
    uncached = XRefResolver(pdf_bytes, max_cache_objects=0)
    assert isinstance(uncached.resolve_object(3), PDFString)
    assert uncached.cache_stats.object_count == 0
    assert uncached.cache_stats.object_bytes == 0


def test_obj_stm_lru_eviction_and_transparent_reload() -> None:
    # Build 6 separate compressed /ObjStm streams (IDs 10..15), each holding 2 objects
    objects: list[tuple[int, bytes]] = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Kids [] /Count 0 >>"),
    ]
    xref_entries: list[tuple[int, int, int, int]] = []  # (oid, type, f1, f2)
    target_ids: list[int] = []

    next_inner_id = 100
    for s_idx in range(6):
        stm_id = 10 + s_idx
        inner_id = next_inner_id
        next_inner_id += 1
        target_ids.append(inner_id)
        payload_str = f"(Stream{s_idx}\\nItem{inner_id})".encode("ascii")
        header = f"{inner_id} 0 ".encode("ascii")
        comp = zlib.compress(header + payload_str)
        body = (
            f"<< /Type /ObjStm /N 1 /First {len(header)} "
            f"/Filter /FlateDecode /Length {len(comp)} >>\nstream\n".encode("ascii")
            + comp
            + b"\nendstream"
        )
        objects.append((stm_id, body))
        xref_entries.append((inner_id, 2, stm_id, 0))

    out = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    for oid, body in objects:
        offsets[oid] = len(out)
        out.extend(f"{oid} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_id = 200
    xref_offset = len(out)
    offsets[xref_id] = xref_offset

    max_id = xref_id
    entry_map: dict[int, tuple[int, int, int]] = {0: (0, 0, 65535)}
    for oid, off in offsets.items():
        entry_map[oid] = (1, off, 0)
    for oid, t, f1, f2 in xref_entries:
        entry_map[oid] = (t, f1, f2)

    xref_rows = bytearray()
    for oid in range(max_id + 1):
        t, f1, f2 = entry_map.get(oid, (0, 0, 0))
        xref_rows.extend(struct.pack(">BIH", t, f1, f2))

    xref_comp = zlib.compress(bytes(xref_rows))
    out.extend(
        f"{xref_id} 0 obj\n<< /Type /XRef /Size {max_id + 1} /W [1 4 2] /Root 1 0 R "
        f"/Filter /FlateDecode /Length {len(xref_comp)} >>\nstream\n".encode("ascii")
        + xref_comp
        + b"\nendstream\nendobj\n"
    )
    out.extend(f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii"))

    resolver = XRefResolver(bytes(out), max_obj_stm_cache=2, max_cache_objects=4)
    for s_idx, inner_id in enumerate(target_ids):
        val = resolver.resolve_object(inner_id)
        assert isinstance(val, PDFString)
        assert f"Stream{s_idx}" in val.as_text()
        assert resolver.cache_stats.obj_stm_count <= 2

    assert resolver.cache_stats.obj_stm_evictions >= 4

    # Re-resolve object from the very first evicted /ObjStm
    reloaded = resolver.resolve_object(target_ids[0])
    assert isinstance(reloaded, PDFString)
    assert "Stream0" in reloaded.as_text()


def test_500_page_streaming_stays_bounded() -> None:
    pdf_bytes = _build_500_page_flat_pdf(500)

    tracemalloc.start()
    try:
        with PDFDocument(pdf_bytes, max_cache_objects=64, max_page_cache=32) as doc:
            assert doc.page_count == 500
            for idx, page in doc.iter_pages():
                content = doc.get_page_content_bytes(page)
                assert f"Page {idx + 1}".encode("ascii") in content
                assert len(doc.resolver._object_cache) <= 64
                assert len(doc._page_dicts) <= 32

            stats = doc.resolver.cache_stats
            assert stats.object_count <= 64
            assert stats.object_evictions > 500

        # close() releases all caches and resets counters
        after = doc.resolver.cache_stats
        assert after.object_count == 0
        assert after.object_bytes == 0
        assert after.obj_stm_count == 0
        assert after.obj_stm_bytes == 0
        assert len(doc._page_dicts) == 0

        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 8 * 1024 * 1024, f"Expected <8 MiB peak during 500-page stream, got {peak} bytes"
