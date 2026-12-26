"""Pure-Python Image-to-DocumentIR and multi-page Image-to-PDF 1.4 converter.

Converts standalone image files (PNG, JPEG, WebP, BMP, GIF, TIFF, SVG, JP2),
sequences of images, or folders of screenshots into validated ``DocumentIR``
hierarchies (enabling DOCX, PPTX, ODT, ODP, HTML, EPUB, etc.) or directly into
standards-compliant multi-page PDF 1.4 documents with zero external dependencies.
"""

from __future__ import annotations

import pathlib
import re
import struct
from typing import Dict, List, Optional, Sequence, Tuple, Union, cast
import zlib

from anyconvert.common.geometry import BoundingBox
from anyconvert.common.reader import ByteReader
from anyconvert.exceptions import SerializationError
from anyconvert.ir.model import (
    DocumentIR,
    DocumentPage,
    ImageBlock,
    detect_image_format,
)
from anyconvert.ir.validator import validate_document_ir
from anyconvert.utils.png import (
    COLOR_TYPE_GRAY,
    COLOR_TYPE_GRAY_ALPHA,
    COLOR_TYPE_INDEXED,
    COLOR_TYPE_RGB,
    COLOR_TYPE_RGBA,
    PNG_SIGNATURE,
    encode_rgb_png,
    encode_rgba_png,
    parse_png,
)
from anyconvert.utils.webp import parse_webp_info, webp_to_rgba

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".bmp",
        ".gif",
        ".tif",
        ".tiff",
        ".svg",
        ".jp2",
        ".jpx",
    }
)

IMAGE_FORMATS: Tuple[str, ...] = ("png", "jpeg", "webp", "bmp", "gif", "tiff", "jp2")

_MAX_ADAPTIVE_PAGE_PT = 1440.0
_MIN_PAGE_PT = 72.0
_DEFAULT_FIXED_WIDTH_PT = 612.0
_DEFAULT_FIXED_HEIGHT_PT = 792.0
_DEFAULT_FIXED_MARGIN_PT = 36.0

_NATURAL_TOKEN_RE = re.compile(r"(\d+)")
_SVG_DIM_RE = re.compile(
    r"""\b(width|height)\s*=\s*["']\s*([0-9.]+)\s*(px|pt|in|cm|mm)?\s*["']""",
    re.IGNORECASE,
)
_SVG_VIEWBOX_RE = re.compile(
    r"""\bviewBox\s*=\s*["']\s*[-+0-9.]+\s*[, ]\s*[-+0-9.]+\s*[, ]\s*([0-9.]+)\s*[, ]\s*([0-9.]+)\s*["']""",
    re.IGNORECASE,
)

SingleImageSource = Union[str, pathlib.Path, bytes, bytearray, memoryview, ByteReader]
ImageInput = Union[SingleImageSource, Sequence[SingleImageSource], DocumentIR]


# ==============================================================================
# Image Header Parsers & Dimension Probing
# ==============================================================================


def parse_png_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Read (width, height) directly from a PNG IHDR chunk."""
    if not data.startswith(PNG_SIGNATURE) or len(data) < 24:
        return None
    if data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack_from(">II", data, 16)
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def _extract_png_plte(data: bytes) -> Optional[bytes]:
    """Extract the raw RGB palette bytes from a PNG PLTE chunk if present."""
    if not data.startswith(PNG_SIGNATURE):
        return None
    pos = len(PNG_SIGNATURE)
    length = len(data)
    while pos + 8 <= length:
        chunk_len = struct.unpack_from(">I", data, pos)[0]
        chunk_type = data[pos + 4 : pos + 8]
        pos += 8
        if pos + chunk_len + 4 > length:
            return None
        if chunk_type == b"PLTE":
            return data[pos : pos + chunk_len]
        if chunk_type == b"IEND":
            return None
        pos += chunk_len + 4
    return None


def parse_jpeg_info(data: bytes) -> Optional[Tuple[int, int, int]]:
    """Extract (width, height, num_components) from a JPEG SOF0-SOF3 marker."""
    if not data.startswith(b"\xFF\xD8"):
        return None
    pos = 2
    n = len(data)
    while pos < n - 1:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3) and seg_len >= 8:
            height, width, components = struct.unpack_from(">HHB", data, pos + 3)
            if width > 0 and height > 0 and components > 0:
                return int(width), int(height), int(components)
            return None
        pos += seg_len
    return None


def parse_bmp_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Read (width, height) from a Windows/OS2 BMP DIB header."""
    if len(data) < 26 or not data.startswith(b"BM"):
        return None
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size == 12 and len(data) >= 22:
        width, height = struct.unpack_from("<HH", data, 18)
        if width > 0 and height > 0:
            return int(width), int(height)
        return None
    if dib_size >= 40 and len(data) >= 26:
        raw_w, raw_h = struct.unpack_from("<ii", data, 18)
        width = abs(raw_w)
        height = abs(raw_h)
        if width > 0 and height > 0:
            return int(width), int(height)
    return None


def bmp_to_png(data: bytes) -> Optional[Tuple[bytes, int, int]]:
    """Decode an uncompressed BI_RGB BMP (8-bit indexed, 24-bit BGR, or 32-bit BGRA) to PNG.

    Returns ``(png_bytes, width, height)`` or ``None`` if the BMP variant is unsupported.
    """
    if len(data) < 54 or not data.startswith(b"BM"):
        return None
    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size < 40 or 14 + dib_size > len(data):
        return None

    raw_w, raw_h, planes, bpp, compression = struct.unpack_from("<iiHHI", data, 18)
    if planes != 1 or compression != 0:
        return None
    width = raw_w
    top_down = raw_h < 0
    height = abs(raw_h)
    if width <= 0 or height <= 0:
        return None
    if bpp not in (8, 24, 32):
        return None

    row_stride = ((width * bpp + 31) // 32) * 4
    if pixel_offset + row_stride * height > len(data):
        return None

    if bpp == 24:
        rgb = bytearray(width * height * 3)
        for dst_y in range(height):
            src_y = dst_y if top_down else (height - 1 - dst_y)
            src_row = pixel_offset + src_y * row_stride
            dst_row = dst_y * width * 3
            for x in range(width):
                s = src_row + x * 3
                d = dst_row + x * 3
                rgb[d] = data[s + 2]
                rgb[d + 1] = data[s + 1]
                rgb[d + 2] = data[s]
        return encode_rgb_png(width, height, bytes(rgb)), width, height

    if bpp == 32:
        rgba = bytearray(width * height * 4)
        any_nonzero_alpha = False
        for dst_y in range(height):
            src_y = dst_y if top_down else (height - 1 - dst_y)
            src_row = pixel_offset + src_y * row_stride
            dst_row = dst_y * width * 4
            for x in range(width):
                s = src_row + x * 4
                d = dst_row + x * 4
                alpha = data[s + 3]
                if alpha != 0:
                    any_nonzero_alpha = True
                rgba[d] = data[s + 2]
                rgba[d + 1] = data[s + 1]
                rgba[d + 2] = data[s]
                rgba[d + 3] = alpha
        if not any_nonzero_alpha:
            for d in range(3, len(rgba), 4):
                rgba[d] = 255
        return encode_rgba_png(width, height, bytes(rgba)), width, height

    # 8-bit paletted BMP
    clr_used = struct.unpack_from("<I", data, 46)[0] if dib_size >= 40 else 0
    num_colors = clr_used if clr_used > 0 else 256
    palette_offset = 14 + dib_size
    if palette_offset + num_colors * 4 > len(data):
        return None
    palette: List[Tuple[int, int, int]] = []
    for idx in range(num_colors):
        p = palette_offset + idx * 4
        palette.append((data[p + 2], data[p + 1], data[p]))

    rgb = bytearray(width * height * 3)
    for dst_y in range(height):
        src_y = dst_y if top_down else (height - 1 - dst_y)
        src_row = pixel_offset + src_y * row_stride
        dst_row = dst_y * width * 3
        for x in range(width):
            pal_idx = data[src_row + x]
            r, g, b = palette[pal_idx] if pal_idx < len(palette) else (0, 0, 0)
            d = dst_row + x * 3
            rgb[d] = r
            rgb[d + 1] = g
            rgb[d + 2] = b
    return encode_rgb_png(width, height, bytes(rgb)), width, height


def parse_gif_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Read (width, height) from a GIF87a/GIF89a logical screen descriptor."""
    if len(data) < 10 or not (data.startswith(b"GIF87a") or data.startswith(b"GIF89a")):
        return None
    width, height = struct.unpack_from("<HH", data, 6)
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def parse_tiff_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Read ImageWidth (256) and ImageLength (257) from a TIFF IFD0 header."""
    if len(data) < 8:
        return None
    if data[:4] == b"II*\x00":
        endian = "<"
    elif data[:4] == b"MM\x00*":
        endian = ">"
    else:
        return None

    ifd_offset = struct.unpack_from(f"{endian}I", data, 4)[0]
    if ifd_offset + 2 > len(data):
        return None
    entry_count = struct.unpack_from(f"{endian}H", data, ifd_offset)[0]
    pos = ifd_offset + 2

    width = 0
    height = 0
    for _ in range(entry_count):
        if pos + 12 > len(data):
            break
        tag, field_type, count = struct.unpack_from(f"{endian}HHI", data, pos)
        if tag in (256, 257) and count >= 1:
            if field_type == 3:  # SHORT (16-bit)
                val = struct.unpack_from(f"{endian}H", data, pos + 8)[0]
            elif field_type == 4:  # LONG (32-bit)
                val = struct.unpack_from(f"{endian}I", data, pos + 8)[0]
            else:
                val = 0
            if tag == 256:
                width = int(val)
            elif tag == 257:
                height = int(val)
        pos += 12

    if width > 0 and height > 0:
        return width, height
    return None


def parse_svg_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Extract approximate integer (width, height) from an SVG header."""
    sample = data[:4096].decode("utf-8", errors="ignore")
    dims: Dict[str, float] = {}
    for match in _SVG_DIM_RE.finditer(sample):
        name = match.group(1).lower()
        if name in dims:
            continue
        val = float(match.group(2))
        unit = (match.group(3) or "px").lower()
        if unit == "pt":
            val *= 96.0 / 72.0
        elif unit == "in":
            val *= 96.0
        elif unit == "cm":
            val *= 96.0 / 2.54
        elif unit == "mm":
            val *= 96.0 / 25.4
        if val > 0.0:
            dims[name] = val
    if "width" in dims and "height" in dims:
        return max(1, int(round(dims["width"]))), max(1, int(round(dims["height"])))
    vb = _SVG_VIEWBOX_RE.search(sample)
    if vb:
        vb_w = float(vb.group(1))
        vb_h = float(vb.group(2))
        if vb_w > 0.0 and vb_h > 0.0:
            return max(1, int(round(vb_w))), max(1, int(round(vb_h)))
    return None


def probe_image_dimensions(data: bytes, fmt: str) -> Optional[Tuple[int, int]]:
    """Dispatch dimension probing across supported image formats."""
    low = fmt.lower()
    if low == "png":
        return parse_png_dimensions(data)
    if low in ("jpeg", "jpg"):
        info = parse_jpeg_info(data)
        return (info[0], info[1]) if info is not None else None
    if low == "webp":
        w_info = parse_webp_info(data)
        return (w_info.width, w_info.height) if w_info is not None else None
    if low == "bmp":
        return parse_bmp_dimensions(data)
    if low == "gif":
        return parse_gif_dimensions(data)
    if low in ("tiff", "tif"):
        return parse_tiff_dimensions(data)
    if low == "svg":
        return parse_svg_dimensions(data)
    return None


# ==============================================================================
# Directory Scanning & Natural Sorting
# ==============================================================================


def _natural_sort_key(path: pathlib.Path) -> Tuple[Tuple[int, Union[int, str]], ...]:
    tokens = _NATURAL_TOKEN_RE.split(path.name.lower())
    key: List[Tuple[int, Union[int, str]]] = []
    for tok in tokens:
        if not tok:
            continue
        if tok.isdigit():
            key.append((0, int(tok)))
        else:
            key.append((1, tok))
    return tuple(key)


def collect_image_files(
    directory: Union[str, pathlib.Path],
    *,
    recursive: bool = False,
) -> List[pathlib.Path]:
    """Return naturally sorted supported image files inside a directory.

    Raises:
        SerializationError: If the path is missing, not a directory, or has no supported images.
    """
    dir_path = pathlib.Path(directory)
    if not dir_path.exists():
        raise SerializationError(f"Image directory not found: {dir_path}")
    if not dir_path.is_dir():
        raise SerializationError(f"Path is not a directory: {dir_path}")

    iterator = dir_path.rglob("*") if recursive else dir_path.iterdir()
    files = [
        p
        for p in iterator
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    ]
    files.sort(key=_natural_sort_key)
    if not files:
        raise SerializationError(f"No supported image files found in directory: {dir_path}")
    return files


# ==============================================================================
# Image(s) -> DocumentIR Builder
# ==============================================================================


def _expand_image_sources(
    sources: Union[SingleImageSource, Sequence[SingleImageSource]],
    *,
    recursive: bool,
) -> Tuple[List[Tuple[bytes, str]], Optional[str]]:
    items: List[SingleImageSource]
    if isinstance(sources, (str, pathlib.Path, ByteReader, bytes, bytearray, memoryview)):
        items = [sources]
    elif isinstance(sources, Sequence):
        items = list(cast(Sequence[SingleImageSource], sources))
    else:
        raise TypeError(f"Unsupported image source type: {type(sources).__name__}")

    if not items:
        raise SerializationError("No image inputs provided")

    loaded: List[Tuple[bytes, str]] = []
    inferred_title: Optional[str] = None

    for idx, item in enumerate(items, start=1):
        if isinstance(item, (str, pathlib.Path)):
            path = pathlib.Path(item)
            if path.is_dir():
                if inferred_title is None:
                    inferred_title = path.name
                for img_file in collect_image_files(path, recursive=recursive):
                    loaded.append((img_file.read_bytes(), img_file.stem))
            elif path.is_file():
                if inferred_title is None:
                    inferred_title = path.stem
                loaded.append((path.read_bytes(), path.stem))
            else:
                raise SerializationError(f"Image input path not found: {path}")
        elif isinstance(item, ByteReader):
            loaded.append((bytes(item.slice(0, item.length)), f"Image {idx}"))
        elif isinstance(item, (bytes, bytearray, memoryview)):
            loaded.append((bytes(item), f"Image {idx}"))
        else:
            raise TypeError(f"Unsupported image source element type: {type(item).__name__}")

    if not loaded:
        raise SerializationError("No image inputs provided")
    return loaded, inferred_title


def _compute_page_geometry(
    pixel_w: Optional[int],
    pixel_h: Optional[int],
    *,
    page_width: Optional[float],
    page_height: Optional[float],
    margin: Optional[float],
    dpi: float,
) -> Tuple[float, float, float, BoundingBox]:
    eff_dpi = max(1.0, dpi)
    nat_w = max(1.0, float(pixel_w if pixel_w and pixel_w > 0 else 612) * 72.0 / eff_dpi)
    nat_h = max(1.0, float(pixel_h if pixel_h and pixel_h > 0 else 792) * 72.0 / eff_dpi)

    if page_width is None and page_height is None:
        # Adaptive full-bleed mode matching each image's exact aspect ratio
        eff_margin = max(0.0, margin) if margin is not None else 0.0
        img_w = nat_w
        img_h = nat_h
        max_dim = max(img_w, img_h)
        if max_dim > _MAX_ADAPTIVE_PAGE_PT:
            scale = _MAX_ADAPTIVE_PAGE_PT / max_dim
            img_w *= scale
            img_h *= scale

        pw_pt = max(_MIN_PAGE_PT, img_w + eff_margin * 2.0)
        ph_pt = max(_MIN_PAGE_PT, img_h + eff_margin * 2.0)
        if eff_margin * 2.0 >= min(pw_pt, ph_pt):
            eff_margin = min(pw_pt, ph_pt) * 0.4

        x0 = (pw_pt - img_w) * 0.5
        y0 = (ph_pt - img_h) * 0.5
        return pw_pt, ph_pt, eff_margin, BoundingBox(x0, y0, x0 + img_w, y0 + img_h)

    # Fixed page size mode: fit image inside content area preserving aspect ratio
    pw_pt = max(_MIN_PAGE_PT, page_width if page_width is not None else _DEFAULT_FIXED_WIDTH_PT)
    ph_pt = max(_MIN_PAGE_PT, page_height if page_height is not None else _DEFAULT_FIXED_HEIGHT_PT)
    eff_margin = max(0.0, margin if margin is not None else _DEFAULT_FIXED_MARGIN_PT)
    if eff_margin * 2.0 >= min(pw_pt, ph_pt):
        eff_margin = min(pw_pt, ph_pt) * 0.4

    avail_w = max(1.0, pw_pt - eff_margin * 2.0)
    avail_h = max(1.0, ph_pt - eff_margin * 2.0)
    scale = min(avail_w / nat_w, avail_h / nat_h)
    img_w = max(1.0, nat_w * scale)
    img_h = max(1.0, nat_h * scale)
    x0 = eff_margin + (avail_w - img_w) * 0.5
    y0 = eff_margin + (avail_h - img_h) * 0.5
    return pw_pt, ph_pt, eff_margin, BoundingBox(x0, y0, x0 + img_w, y0 + img_h)


def images_to_document_ir(
    sources: ImageInput,
    *,
    page_width: Optional[float] = None,
    page_height: Optional[float] = None,
    margin: Optional[float] = None,
    dpi: float = 96.0,
    normalize_bmp: bool = True,
    recursive: bool = False,
    title: Optional[str] = None,
) -> DocumentIR:
    """Convert one or more images (or a folder of images) into a validated DocumentIR.

    Each image occupies its own page/slide in natural sorted order.
    """
    if isinstance(sources, DocumentIR):
        return sources

    loaded_items, inferred_title = _expand_image_sources(sources, recursive=recursive)
    pages: List[DocumentPage] = []

    for idx, (raw_bytes, label) in enumerate(loaded_items, start=1):
        fmt = detect_image_format(raw_bytes)
        if fmt == "unknown":
            raise SerializationError(f"Unsupported or unrecognized image payload for '{label}'")

        pw: Optional[int] = None
        ph: Optional[int] = None
        final_bytes = raw_bytes
        final_fmt = fmt

        if fmt == "bmp" and normalize_bmp:
            transcoded = bmp_to_png(raw_bytes)
            if transcoded is not None:
                final_bytes, pw, ph = transcoded
                final_fmt = "png"

        if pw is None or ph is None:
            dims = probe_image_dimensions(final_bytes, final_fmt)
            if dims is not None:
                pw, ph = dims

        pw_pt, ph_pt, eff_margin, bbox = _compute_page_geometry(
            pw,
            ph,
            page_width=page_width,
            page_height=page_height,
            margin=margin,
            dpi=dpi,
        )

        img_block = ImageBlock(
            image_bytes=final_bytes,
            bbox=bbox,
            alt_text=label,
            format=final_fmt,
            pixel_width=pw,
            pixel_height=ph,
        )
        pages.append(
            DocumentPage(
                page_number=idx,
                width=pw_pt,
                height=ph_pt,
                margin_top=eff_margin,
                margin_bottom=eff_margin,
                margin_left=eff_margin,
                margin_right=eff_margin,
                blocks=[img_block],
            )
        )

    metadata: Dict[str, str] = {}
    eff_title = title if title is not None else inferred_title
    if eff_title:
        metadata["Title"] = eff_title

    doc_ir = DocumentIR(pages=pages, metadata=metadata)
    validate_document_ir(doc_ir)
    return doc_ir


image_to_document_ir = images_to_document_ir


# ==============================================================================
# Pure-Python Multi-Page Image-to-PDF 1.4 Writer
# ==============================================================================


def _pdf_escape_string(text: str) -> bytes:
    cleaned = text.encode("latin-1", errors="replace")
    escaped = cleaned.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return b"(" + escaped + b")"


def _downsample_16_to_8(data: bytes) -> bytes:
    return data[0::2]


def _unpack_indexed_png_to_rgb(
    width: int,
    height: int,
    bit_depth: int,
    unfiltered: bytes,
    palette: bytes,
) -> bytes:
    row_bytes = (width * bit_depth + 7) // 8
    mask = (1 << bit_depth) - 1
    pal_count = len(palette) // 3
    rgb = bytearray(width * height * 3)
    out = 0
    for y in range(height):
        row_off = y * row_bytes
        for x in range(width):
            if bit_depth == 8:
                pal_idx = unfiltered[row_off + x]
            else:
                bit_pos = x * bit_depth
                byte_val = unfiltered[row_off + (bit_pos >> 3)]
                shift = 8 - bit_depth - (bit_pos & 7)
                pal_idx = (byte_val >> shift) & mask
            if pal_idx < pal_count:
                p = pal_idx * 3
                rgb[out] = palette[p]
                rgb[out + 1] = palette[p + 1]
                rgb[out + 2] = palette[p + 2]
            out += 3
    return bytes(rgb)


def _prepare_pdf_png(
    data: bytes,
) -> Tuple[int, int, str, int, str, bytes, Optional[bytes]]:
    width, height, color_type, bit_depth, pixels = parse_png(data)

    if color_type == COLOR_TYPE_GRAY:
        if bit_depth == 16:
            pixels = _downsample_16_to_8(pixels)
            bit_depth = 8
        return (
            width,
            height,
            "/DeviceGray",
            bit_depth,
            "/FlateDecode",
            zlib.compress(pixels, level=6),
            None,
        )

    if color_type == COLOR_TYPE_RGB:
        if bit_depth == 16:
            pixels = _downsample_16_to_8(pixels)
            bit_depth = 8
        return (
            width,
            height,
            "/DeviceRGB",
            bit_depth,
            "/FlateDecode",
            zlib.compress(pixels, level=6),
            None,
        )

    if color_type == COLOR_TYPE_INDEXED:
        plte = _extract_png_plte(data)
        if not plte or len(plte) < 3:
            raise SerializationError("Indexed PNG missing PLTE palette chunk")
        rgb = _unpack_indexed_png_to_rgb(width, height, bit_depth, pixels, plte)
        return (
            width,
            height,
            "/DeviceRGB",
            8,
            "/FlateDecode",
            zlib.compress(rgb, level=6),
            None,
        )

    if color_type == COLOR_TYPE_GRAY_ALPHA:
        if bit_depth == 16:
            pixels = _downsample_16_to_8(pixels)
        gray = pixels[0::2]
        alpha = pixels[1::2]
        return (
            width,
            height,
            "/DeviceGray",
            8,
            "/FlateDecode",
            zlib.compress(gray, level=6),
            zlib.compress(alpha, level=6),
        )

    if color_type == COLOR_TYPE_RGBA:
        if bit_depth == 16:
            pixels = _downsample_16_to_8(pixels)
        num_px = width * height
        rgb_buf = bytearray(num_px * 3)
        alpha_buf = bytearray(num_px)
        for i in range(num_px):
            s = i * 4
            d = i * 3
            rgb_buf[d] = pixels[s]
            rgb_buf[d + 1] = pixels[s + 1]
            rgb_buf[d + 2] = pixels[s + 2]
            alpha_buf[i] = pixels[s + 3]
        return (
            width,
            height,
            "/DeviceRGB",
            8,
            "/FlateDecode",
            zlib.compress(bytes(rgb_buf), level=6),
            zlib.compress(bytes(alpha_buf), level=6),
        )

    raise SerializationError(f"Unsupported PNG color type for PDF embedding: {color_type}")


def _prepare_pdf_image(
    img: ImageBlock,
) -> Tuple[int, int, str, int, str, bytes, Optional[bytes]]:
    fmt = img.format.lower()
    data = img.image_bytes

    if fmt in ("jpeg", "jpg"):
        info = parse_jpeg_info(data)
        if info is None:
            raise SerializationError("Invalid or unsupported JPEG image for PDF export")
        w, h, comps = info
        if comps == 1:
            cs = "/DeviceGray"
        elif comps == 4:
            cs = "/DeviceCMYK"
        else:
            cs = "/DeviceRGB"
        return w, h, cs, 8, "/DCTDecode", data, None

    if fmt == "png":
        return _prepare_pdf_png(data)

    if fmt == "bmp":
        transcoded = bmp_to_png(data)
        if transcoded is None:
            raise SerializationError("Unsupported BMP variant for PDF export")
        png_bytes, _, _ = transcoded
        return _prepare_pdf_png(png_bytes)

    if fmt == "webp":
        rgba, has_alpha, w, h = webp_to_rgba(data)
        num_px = w * h
        rgb = bytearray(num_px * 3)
        alpha = bytearray(num_px) if has_alpha else None
        for i in range(num_px):
            s = i * 4
            d = i * 3
            rgb[d] = rgba[s]
            rgb[d + 1] = rgba[s + 1]
            rgb[d + 2] = rgba[s + 2]
            if alpha is not None:
                alpha[i] = rgba[s + 3]
        alpha_stream = zlib.compress(bytes(alpha), level=6) if alpha is not None else None
        return (
            w,
            h,
            "/DeviceRGB",
            8,
            "/FlateDecode",
            zlib.compress(bytes(rgb), level=6),
            alpha_stream,
        )

    if fmt in ("jp2", "jpx"):
        w = img.pixel_width if img.pixel_width and img.pixel_width > 0 else max(1, int(round(img.bbox.width)))
        h = img.pixel_height if img.pixel_height and img.pixel_height > 0 else max(1, int(round(img.bbox.height)))
        return w, h, "/DeviceRGB", 8, "/JPXDecode", data, None

    raise SerializationError(f"Unsupported image format for PDF export: '{fmt}'")


def document_ir_images_to_pdf(doc_ir: DocumentIR) -> bytes:
    """Serialize a DocumentIR containing ImageBlocks into a valid PDF 1.4 byte stream."""
    if not doc_ir.pages:
        raise SerializationError("Cannot emit PDF from empty DocumentIR")

    objects: Dict[int, bytes] = {}
    next_id = 3  # 1 = Catalog, 2 = Pages

    def _alloc() -> int:
        nonlocal next_id
        oid = next_id
        next_id += 1
        return oid

    page_ids: List[int] = []

    for page in doc_ir.pages:
        xobj_entries: List[str] = []
        cmd_lines: List[str] = []
        img_idx = 0

        for block in page.blocks:
            if not isinstance(block, ImageBlock):
                continue
            w, h, cs, bpc, flt, stream_data, alpha_data = _prepare_pdf_image(block)

            smask_ref = ""
            if alpha_data is not None:
                smask_id = _alloc()
                smask_dict = (
                    f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
                    f"/ColorSpace /DeviceGray /BitsPerComponent 8 "
                    f"/Filter /FlateDecode /Length {len(alpha_data)} >>"
                ).encode("ascii")
                objects[smask_id] = smask_dict + b"\nstream\n" + alpha_data + b"\nendstream"
                smask_ref = f" /SMask {smask_id} 0 R"

            img_id = _alloc()
            img_dict = (
                f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
                f"/ColorSpace {cs} /BitsPerComponent {bpc}{smask_ref} "
                f"/Filter {flt} /Length {len(stream_data)} >>"
            ).encode("ascii")
            objects[img_id] = img_dict + b"\nstream\n" + stream_data + b"\nendstream"

            name = f"Im{img_idx}"
            img_idx += 1
            xobj_entries.append(f"/{name} {img_id} 0 R")

            draw_w = max(1.0, block.bbox.width)
            draw_h = max(1.0, block.bbox.height)
            x_pdf = block.bbox.x0
            y_pdf = page.height - block.bbox.y1
            cmd_lines.append(
                f"q\n{draw_w:.3f} 0 0 {draw_h:.3f} {x_pdf:.3f} {y_pdf:.3f} cm\n/{name} Do\nQ"
            )

        content_bytes = ("\n".join(cmd_lines) + "\n").encode("ascii")
        content_id = _alloc()
        objects[content_id] = (
            f"<< /Length {len(content_bytes)} >>\nstream\n".encode("ascii")
            + content_bytes
            + b"endstream"
        )

        xobj_dict = " ".join(xobj_entries)
        page_id = _alloc()
        page_ids.append(page_id)
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R "
            f"/MediaBox [0 0 {page.width:.3f} {page.height:.3f}] "
            f"/Resources << /ProcSet [/PDF /ImageC /ImageB /ImageI] /XObject << {xobj_dict} >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[2] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>".encode("ascii")

    info_parts: List[bytes] = [b"/Producer (anyconvert)"]
    title_val = doc_ir.metadata.get("Title", "").strip()
    if title_val:
        info_parts.append(b"/Title " + _pdf_escape_string(title_val))
    info_id = _alloc()
    objects[info_id] = b"<< " + b" ".join(info_parts) + b" >>"

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: Dict[int, int] = {}
    max_id = next_id - 1
    for oid in range(1, max_id + 1):
        offsets[oid] = len(out)
        out.extend(f"{oid} 0 obj\n".encode("ascii"))
        out.extend(objects[oid])
        out.extend(b"\nendobj\n")

    xref_offset = len(out)
    out.extend(f"xref\n0 {max_id + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for oid in range(1, max_id + 1):
        out.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))

    trailer = (
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R /Info {info_id} 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode("ascii")
    out.extend(trailer)
    return bytes(out)


def images_to_pdf(
    sources: ImageInput,
    *,
    page_width: Optional[float] = None,
    page_height: Optional[float] = None,
    margin: Optional[float] = None,
    dpi: float = 96.0,
    recursive: bool = False,
    title: Optional[str] = None,
) -> bytes:
    """Convert one or more images (or a folder of images) directly into a PDF 1.4 document."""
    doc_ir = images_to_document_ir(
        sources,
        page_width=page_width,
        page_height=page_height,
        margin=margin,
        dpi=dpi,
        normalize_bmp=True,
        recursive=recursive,
        title=title,
    )
    return document_ir_images_to_pdf(doc_ir)


__all__ = [
    "IMAGE_EXTENSIONS",
    "IMAGE_FORMATS",
    "SingleImageSource",
    "ImageInput",
    "parse_png_dimensions",
    "parse_jpeg_info",
    "parse_bmp_dimensions",
    "bmp_to_png",
    "parse_gif_dimensions",
    "parse_tiff_dimensions",
    "parse_svg_dimensions",
    "probe_image_dimensions",
    "collect_image_files",
    "images_to_document_ir",
    "image_to_document_ir",
    "document_ir_images_to_pdf",
    "images_to_pdf",
]
