"""A large standalone image as a grayscale raster, for tiled OCR (WP-PDI-20).

Nothing here decodes pixels in Python. One image page is wrapped, compressed
data untouched, as the image XObject(s) of a minimal one-page PDF built in
memory, and pdfium (already the PDF renderer, `pypdfium2`) decodes and renders
it to 8-bit grayscale at exactly the image's pixel size:

* **PNG**, not interlaced, grayscale, RGB or palette (no alpha), any bit depth:
  the concatenated `IDAT` stream under `FlateDecode` with the PNG predictors
  (`/Predictor 15`), as PDF writers embed PNGs;
* **JPEG**: the file under `DCTDecode` (1, 3 or 4 components);
* **TIFF** (strips, chunky): every strip its own XObject placed at its rows,
  under its own filter -- none, CCITT Group 4 (`CCITTFaxDecode`, `K -1`), LZW,
  Deflate (with horizontal differencing, `/Predictor 2`), PackBits
  (`RunLengthDecode`) or one self-contained JPEG per strip -- for bilevel,
  grayscale (`WhiteIsZero` inverted by `/Decode`), RGB and palette images.

Any other layout (tiled TIFF, planar, Group 3, old-style JPEG, alpha, a fill
order other than 1) is `None` (`wrap_outcome`: `layout`): never guessed. Since
WP-PDI-20c the caller then decodes the page with Pillow (`image_pillow`) when its
cost fits; one neither can decode is a gap (`image_undecodable`). Every read is
bounded by the file's own size.

`render_image` renders at the image's own size or, for an image over
`max_page_pixels` (WP-PDI-20b), straight at a reduced `scale`: pdfium shrinks the
image while it draws it (with image smoothing on, an area average, so the thin
lines of a bilevel scan stay visible as gray), and only the reduced raster is
ever allocated as a bitmap. pdfium's image cache is limited for these renders
(`FPDF_RENDER_LIMITEDIMAGECACHE`), so a TIFF's strips are decoded and released
one by one; the one image XObject that must be decoded whole bounds the memory a
render needs. `render_cost` estimates a render's whole working set -- that
decode, the wrapper's copies of the compressed data and the output raster --
and `wrap_image` refuses (`None`) before it reads any image data when the
estimate exceeds the caller's budget (`MAX_RENDER_BYTES`; `wrap_outcome`: `cost`),
so an image too large for the extraction child is a settled gap, never an
out-of-memory kill.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final, Literal

import pypdfium2 as pdfium  # type: ignore[import-untyped]

from my_pa.infrastructure.document_extraction.raster import render_gray

__all__ = [
    "MAX_RENDER_BYTES",
    "WrappedImage",
    "image_pdf",
    "render_cost",
    "render_image",
    "wrap_image",
    "wrap_outcome",
]

#: The most strips (image XObjects) one wrapped TIFF page may have.
MAX_STRIPS: Final = 65_536
#: PDF user space is bounded (14,400 units by default in readers): the page is
#: drawn this many pixels per unit, a power of two so the size stays exact.
_MAX_UNITS: Final = 14_400
_SOF: Final = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
#: The most one image render may need, as `render_cost` estimates it: half of
#: the default 2 GiB extraction child (`isolated.ChildLimits`, `RLIMIT_AS`). The
#: other half is the margin for what the estimate does not see: the interpreter
#: and libraries (about 35 MiB resident, more address space), allocator slack,
#: and address space reserved but not resident, which `RLIMIT_AS` counts too.
#: Measured resident peaks stay at or below the estimate (WP-PDI-20b tests).
MAX_RENDER_BYTES: Final = 1024 * 1024 * 1024
#: Bytes a render holds per source pixel while pdfium decodes and draws one
#: image XObject of at most 8 bits a sample (pdfium 153.0.7999, macOS, single-
#: strip images of 64-280 MP, WP-PDI-20b): bilevel about 0.85, 8-bit gray about
#: 2.9, RGB/JPEG 4.85-5.5 (higher at scale 1 and at smaller sizes), rounded up.
#: 16-bit samples double the gray and colour figures (bytes a sample; 16-bit
#: gray measured about 4.85); a palette is decoded to RGB (colour); the wrapper
#: refuses alpha, so it is never costed.
_BILEVEL_COST: Final = 1
_GRAY_COST: Final = 3
_COLOR_COST: Final = 6
#: The wrapper's copies of the compressed image data: the strips read, the
#: joined PDF objects, the document bytes and pdfium's own copy (measured 4.4x
#: on a 343 MB uncompressed RGB TIFF), rounded up.
_WRAP_COST: Final = 5
#: The output raster: pdfium's bitmap, its copy out, and the tile crops (about
#: 3 bytes per output pixel measured at 100 MP), with a margin.
_OUTPUT_COST: Final = 4


@dataclass(frozen=True, slots=True)
class WrappedImage:
    """One image page wrapped as a one-page PDF (`document`).

    `decode_bytes` estimates the memory pdfium needs to decode its largest
    image XObject (a TIFF strip, or the whole PNG or JPEG) while rendering.
    """

    document: bytes
    decode_bytes: int
    #: The compressed image data wrapped (the strips, `IDAT` or JPEG bytes).
    data_bytes: int = 0


class _TooCostlyError(ValueError):
    """The render would need more than the caller's budget (`render_cost`)."""


def _cost(width: int, rows: int, components: int, depth: int) -> int:
    """`decode_bytes` of one XObject: bilevel, other gray, or colour (palette included).

    Scaled by bytes a sample: a 16-bit sample costs twice an 8-bit one.
    """
    if components == 1 and depth == 1:
        return width * rows * _BILEVEL_COST
    per_pixel = _GRAY_COST if components == 1 else _COLOR_COST
    return width * rows * per_pixel * max(1, (depth + 7) // 8)


def render_cost(decode_bytes: int, data_bytes: int, output_pixels: int) -> int:
    """The estimated working set of one image render (compared to `MAX_RENDER_BYTES`)."""
    return decode_bytes + _WRAP_COST * data_bytes + _OUTPUT_COST * output_pixels


def _within(budget: int | None, decode_bytes: int, data_bytes: int) -> None:
    """Refuse before any image data is read when decode and wrapper exceed `budget`."""
    if budget is not None and render_cost(decode_bytes, data_bytes, 0) > budget:
        raise _TooCostlyError


_TYPE_SIZE: Final = {1: 1, 2: 1, 3: 2, 4: 4, 6: 1, 7: 1, 8: 2, 9: 4}


class _UnsupportedError(ValueError):
    pass


def _name(value: str) -> bytes:
    return value.encode("ascii")


def _pdf(width: int, height: int, images: list[tuple[bytes, bytes, int, int]]) -> bytes:
    """One page of `width x height` pixels drawing each `(dictionary, data, top, rows)`."""
    units = 4
    while max(width, height) / units > _MAX_UNITS:
        units *= 2
    page_w, page_h = width / units, height / units
    content = b"".join(
        b"q %r 0 0 %r 0 %r cm /Im%d Do Q\n"
        % (page_w, rows / units, (height - top - rows) / units, number)
        for number, (_d, _b, top, rows) in enumerate(images)
    )
    xobjects = b" ".join(b"/Im%d %d 0 R" % (n, 5 + n) for n in range(len(images)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %r %r] /Resources << /XObject << %s >> >> "
        b"/Contents 4 0 R >>" % (page_w, page_h, xobjects),
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
    ]
    for dictionary, data, _top, _rows in images:
        objects.append(
            b"<< /Type /XObject /Subtype /Image %s /Length %d >>\nstream\n%s\nendstream"
            % (dictionary, len(data), data)
        )
    out = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def _hex(data: bytes) -> bytes:
    return b"<" + data.hex().encode("ascii") + b">"


# --- PNG --------------------------------------------------------------------------------


def _png(handle: BinaryIO, size: int, budget: int | None) -> WrappedImage:
    handle.seek(8)
    header: tuple[int, ...] | None = None
    palette = b""
    chunks: list[tuple[int, int]] = []  # IDAT (offset, length): read once costed
    while handle.tell() < size:
        head = handle.read(8)
        if len(head) < 8:
            break
        length, kind = struct.unpack(">I4s", head)
        if length > size:
            raise _UnsupportedError
        if kind == b"IDAT":
            chunks.append((handle.tell(), length))
            handle.seek(length + 4, 1)
            continue
        body = handle.read(length)
        handle.seek(4, 1)
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body[:13])
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IEND":
            break
    if header is None or not chunks:
        raise _UnsupportedError
    width, height, depth, color, _compression, _filter, interlace = header
    colors = {0: 1, 2: 3, 3: 1}.get(color)
    if interlace != 0 or colors is None or depth not in (1, 2, 4, 8, 16):
        raise _UnsupportedError
    decode_bytes = _cost(width, height, 3 if color == 3 else colors, depth)
    data_bytes = sum(length for _offset, length in chunks)
    if data_bytes > size:
        raise _UnsupportedError
    _within(budget, decode_bytes, data_bytes)
    data = bytearray()
    for offset, length in chunks:
        handle.seek(offset)
        data += handle.read(length)
    if color == 3:
        if not palette or len(palette) % 3:
            raise _UnsupportedError
        space = b"[/Indexed /DeviceRGB %d %s]" % (len(palette) // 3 - 1, _hex(palette))
    else:
        space = b"/DeviceGray" if color == 0 else b"/DeviceRGB"
    dictionary = (
        b"/Width %d /Height %d /BitsPerComponent %d /ColorSpace %s /Filter /FlateDecode "
        b"/DecodeParms << /Predictor 15 /Colors %d /BitsPerComponent %d /Columns %d >>"
        % (width, height, depth, space, colors, depth, width)
    )
    return WrappedImage(
        _pdf(width, height, [(dictionary, bytes(data), 0, height)]), decode_bytes, data_bytes
    )


# --- JPEG -------------------------------------------------------------------------------


def _jpeg(handle: BinaryIO, size: int, budget: int | None) -> WrappedImage:
    handle.seek(2)
    for _ in range(10_000):
        marker = handle.read(2)
        if len(marker) < 2 or marker[0] != 0xFF:
            raise _UnsupportedError
        kind = marker[1]
        if kind == 0xFF:
            handle.seek(-1, 1)
            continue
        if kind in (0x01, *range(0xD0, 0xD8)):
            continue
        (length,) = struct.unpack(">H", handle.read(2))
        if kind in _SOF:
            frame = handle.read(6)
            height, width = struct.unpack(">HH", frame[1:5])
            components = frame[5]
            break
        if length < 2:
            raise _UnsupportedError
        handle.seek(length - 2, 1)
    else:
        raise _UnsupportedError
    space = {1: b"/DeviceGray", 3: b"/DeviceRGB", 4: b"/DeviceCMYK /Decode [1 0 1 0 1 0 1 0]"}
    if components not in space or width < 1 or height < 1:
        raise _UnsupportedError
    decode_bytes = _cost(width, height, components, 8)
    _within(budget, decode_bytes, size)
    handle.seek(0)
    data = handle.read(size)
    dictionary = b"/Width %d /Height %d /BitsPerComponent 8 /ColorSpace %s /Filter /DCTDecode" % (
        width,
        height,
        space[components],
    )
    return WrappedImage(_pdf(width, height, [(dictionary, data, 0, height)]), decode_bytes, size)


# --- TIFF -------------------------------------------------------------------------------


def _ifd(handle: BinaryIO, order: str, offset: int, size: int) -> tuple[dict[int, list[int]], int]:
    """One IFD's numeric tags (value lists) and the next IFD's offset."""
    handle.seek(offset)
    (count,) = struct.unpack(f"{order}H", handle.read(2))
    tags: dict[int, list[int]] = {}
    for _ in range(count):
        entry = handle.read(12)
        if len(entry) < 12:
            raise _UnsupportedError
        tag, kind, number = struct.unpack(f"{order}HHI", entry[:8])
        width = _TYPE_SIZE.get(kind)
        if width is None or number > size:
            continue
        code = {1: "B", 2: "B", 3: "H", 4: "I", 6: "b", 7: "B", 8: "h", 9: "i"}[kind]
        if width * number <= 4:
            raw = entry[8 : 8 + width * number]
        else:
            (pointer,) = struct.unpack(f"{order}I", entry[8:12])
            if pointer + width * number > size:
                raise _UnsupportedError
            here = handle.tell()
            handle.seek(pointer)
            raw = handle.read(width * number)
            handle.seek(here)
        tags[tag] = list(struct.unpack(f"{order}{number}{code}", raw))
    (following,) = struct.unpack(f"{order}I", handle.read(4) or b"\0\0\0\0")
    return tags, following


def _first(tags: dict[int, list[int]], tag: int, default: int) -> int:
    values = tags.get(tag)
    return values[0] if values else default


def _tiff(handle: BinaryIO, size: int, order: str, page: int, budget: int | None) -> WrappedImage:
    handle.seek(4)
    (offset,) = struct.unpack(f"{order}I", handle.read(4))
    seen: set[int] = set()
    for _ in range(page):
        if not offset or offset in seen:
            raise _UnsupportedError
        seen.add(offset)
        _tags, offset = _ifd(handle, order, offset, size)
    if not offset:
        raise _UnsupportedError
    tags, _next = _ifd(handle, order, offset, size)
    width, height = _first(tags, 256, 0), _first(tags, 257, 0)
    compression = _first(tags, 259, 1)
    photometric = _first(tags, 262, 1)
    samples = _first(tags, 277, 1)
    depths = tags.get(258, [1])
    depth = depths[0]
    rows_per_strip = min(_first(tags, 278, height), height) or height
    offsets, counts = tags.get(273, []), tags.get(279, [])
    if (
        width < 1
        or height < 1
        or 322 in tags
        or _first(tags, 284, 1) != 1
        or _first(tags, 266, 1) != 1
        or any(value != depth for value in depths)
        or not offsets
        or len(offsets) != len(counts)
        or len(offsets) > MAX_STRIPS
        or len(offsets) * rows_per_strip < height
    ):
        raise _UnsupportedError
    if photometric in (0, 1) and samples == 1:
        space = b"/DeviceGray"
    elif photometric == 2 and samples == 3:
        space = b"/DeviceRGB"
    elif photometric == 3 and samples == 1 and 320 in tags:
        levels = 1 << depth
        colormap = tags[320]
        if len(colormap) != 3 * levels:
            raise _UnsupportedError
        lookup = bytes(
            colormap[channel * levels + index] >> 8
            for index in range(levels)
            for channel in range(3)
        )
        space = b"[/Indexed /DeviceRGB %d %s]" % (levels - 1, _hex(lookup))
    else:
        raise _UnsupportedError
    invert = photometric == 0
    predictor = _first(tags, 317, 1)
    used = -(-height // rows_per_strip)
    components = 3 if photometric == 3 else samples
    decode_bytes = _cost(width, min(rows_per_strip, height), components, depth)
    data_bytes = sum(counts[:used])
    _within(budget, decode_bytes, data_bytes)
    images: list[tuple[bytes, bytes, int, int]] = []
    for number, (start, length) in enumerate(zip(offsets, counts, strict=True)):
        top = number * rows_per_strip
        if top >= height:
            break
        rows = min(rows_per_strip, height - top)
        if start + length > size:
            raise _UnsupportedError
        handle.seek(start)
        data = handle.read(length)
        base = b"/Width %d /Height %d /ColorSpace %s" % (width, rows, space)
        decode = b" /Decode [1 0]" if invert else b""
        parms = b""
        if predictor == 2:
            parms = b" /DecodeParms << /Predictor 2 /Colors %d /BitsPerComponent %d" % (
                samples,
                depth,
            ) + (b" /Columns %d >>" % width)
        elif predictor != 1:
            raise _UnsupportedError
        if compression == 4 and depth == 1 and samples == 1:
            black = b" /BlackIs1 true" if photometric == 1 else b""
            dictionary = (
                base + b" /BitsPerComponent 1 /Filter /CCITTFaxDecode /DecodeParms << /K -1 "
                b"/Columns %d /Rows %d%s >>" % (width, rows, black)
            )
        elif compression == 1:
            dictionary = base + b" /BitsPerComponent %d%s" % (depth, decode)
        elif compression == 5:
            dictionary = base + b" /BitsPerComponent %d /Filter /LZWDecode%s%s" % (
                depth,
                parms,
                decode,
            )
        elif compression in (8, 32946):
            dictionary = base + b" /BitsPerComponent %d /Filter /FlateDecode%s%s" % (
                depth,
                parms,
                decode,
            )
        elif compression == 32773:
            dictionary = base + b" /BitsPerComponent %d /Filter /RunLengthDecode%s" % (
                depth,
                decode,
            )
        elif compression == 7 and 347 not in tags and depth == 8:
            dictionary = base + b" /BitsPerComponent 8 /Filter /DCTDecode%s" % decode
        else:
            raise _UnsupportedError
        images.append((dictionary, data, top, rows))
    return WrappedImage(_pdf(width, height, images), decode_bytes, data_bytes)


def image_pdf(path: Path, kind: str, page: int) -> bytes | None:
    """Page `page` (0-based; TIFF only) of the image as a one-page PDF, or `None`."""
    wrapped = wrap_image(path, kind, page)
    return None if wrapped is None else wrapped.document


def wrap_image(
    path: Path, kind: str, page: int, *, budget: int | None = None
) -> WrappedImage | None:
    """Page `page` (0-based; TIFF only) wrapped (`image_pdf`) with its cost estimate.

    `None` also when its decode and wrapper copies (`render_cost` without the
    output) would exceed `budget`: refused before any image data is read.
    """
    wrapped = wrap_outcome(path, kind, page, budget=budget)
    return wrapped if isinstance(wrapped, WrappedImage) else None


def wrap_outcome(
    path: Path, kind: str, page: int, *, budget: int | None = None
) -> WrappedImage | Literal["layout", "cost"]:
    """`wrap_image`, or why it refused: `cost` (over `budget`) or `layout` (anything else).

    `layout` is a page the wrapper does not carry (alpha or extra samples, CCITT
    Group 3, tiles, 16-bit or CMYK TIFF samples, ...) or cannot parse; a decoder
    other than pdfium may still read it (`image_pillow`, WP-PDI-20c).
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            head = handle.read(8)
            if kind == "png":
                return _png(handle, size, budget)
            if kind == "jpeg":
                return _jpeg(handle, size, budget)
            if kind == "tiff":
                order = "<" if head.startswith(b"II") else ">"
                return _tiff(handle, size, order, page, budget)
    except _TooCostlyError:
        return "cost"
    except (_UnsupportedError, struct.error, OSError, KeyError, IndexError):
        return "layout"
    return "layout"


def render_image(
    document_bytes: bytes, width: int, height: int, *, scale: float = 1.0
) -> tuple[int, int, bytes]:
    """The wrapped image rendered at `scale` times its pixel size, packed 8-bit grayscale.

    At `scale` 1 the raster is exactly `width x height`; below it pdfium rounds.
    Raises `ValueError` when pdfium cannot open or render it.
    """
    if not 0.0 < scale <= 1.0:
        raise ValueError("scale_invalid")
    units = 4
    while max(width, height) / units > _MAX_UNITS:
        units *= 2
    try:
        return _render(document_bytes, units * scale, limited=scale < 1.0)
    except pdfium.PdfiumError as error:
        raise ValueError(str(error)) from None


def _render(document_bytes: bytes, units: float, *, limited: bool) -> tuple[int, int, bytes]:
    document = pdfium.PdfDocument(document_bytes)
    try:
        page = document[0]
        try:
            return render_gray(page, units, limit_image_cache=limited)
        finally:
            page.close()
    finally:
        document.close()
