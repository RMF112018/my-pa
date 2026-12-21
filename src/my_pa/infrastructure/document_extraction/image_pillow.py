"""A large image page the PDF wrapper cannot carry, decoded by Pillow (WP-PDI-20c).

`image_raster` wraps only the layouts a PDF image XObject draws as they are.
Common scans fall outside them: RGB with an alpha or extra sample (production
2026-12-16: 59 MP RGB-plus-extra-sample LZW TIFFs in 14-row strips), CCITT
Group 3, tiled TIFFs, 16-bit samples, CMYK. Such a page is decoded here instead,
as 8-bit grayscale at the planned size, for the same tiled OCR
(`raster.recognize_raster`):

* the file is opened by the one Pillow plugin its magic bytes named (`kind`:
  TIFF, PNG or JPEG; no other plugin is ever probed) and the page (TIFF frame)
  lazily; its mode, size and strip or tile layout are read before any pixel is
  decoded, and the decode is refused (`PillowRefusal("cost")`) when
  `pillow_cost` exceeds the caller's budget -- the same budget the wrapper path
  uses (`image_raster.MAX_RENDER_BYTES`);
* Pillow's own decompression-bomb guard is set for each call from the same
  budget (`bomb_limit`: the most pixels the cheapest page could decode within
  it), its warning an error, and restored afterwards; Pillow checks it when it
  opens the file and (13) again when it loads a TIFF frame, so a frame no budget
  could decode is refused even before its mode is known;
* the TIFF Orientation tag (274) is ignored, as the wrapper path ignores it: the
  raster is decoded in stored order at its header size. Pillow would otherwise
  transpose a TIFF on load (and, from 11, report a 5-8 orientation's swapped
  size at open), at the cost of a full copy; the tag is dropped before the load;
* alpha is composited on white (Pillow unpremultiplies associated alpha as it
  decodes; an unspecified extra sample is dropped), 16-bit samples keep their
  high byte (inverted for `WhiteIsZero`, which Pillow leaves as stored),
  everything else converts to `L`;
* a page over `max_page_pixels` is shrunk with a box filter (an area average,
  so one-pixel lines of a bilevel drawing survive as gray, as in the pdfium
  path), after the decoded page is released. libtiff and zlib have no reduced
  decode (and the wrapper carries every JPEG Pillow could draft), so a page is
  decoded and costed at full size.

Anything Pillow cannot open, seek to or decode -- whatever it raises, except
`MemoryError` -- is `PillowRefusal("layout")`.
"""

from __future__ import annotations

import sys
import threading
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal

from PIL import Image

__all__ = [
    "GIF_MAX_PIXELS",
    "PillowRefusal",
    "bomb_limit",
    "decode_buffer",
    "gif_to_png",
    "pillow_cost",
    "pillow_gray",
]

#: Bytes a pixel of each Pillow mode holds once decoded (Pillow keeps 3-band
#: images in 4 bytes and a bilevel `1` image in one byte a pixel).
_MODE_BYTES: Final = {
    "1": 1,
    "L": 1,
    "P": 1,
    "LA": 2,
    "I;16": 2,
    "I;16L": 2,
    "I;16B": 2,
    "I;16N": 2,
    "RGB": 4,
    "RGBA": 4,
    "RGBX": 4,
    "CMYK": 4,
}
_ALPHA: Final = frozenset({"LA", "RGBA"})
#: 16-bit modes, and the raw mode that reads each sample's high byte.
_SIXTEEN: Final = {
    "I;16": "L;16",
    "I;16L": "L;16",
    "I;16B": "L;16B",
    "I;16N": "L;16" if sys.byteorder == "little" else "L;16B",
}
#: Bytes a source pixel the conversion adds while the decoded page is held: the
#: `L` image; with alpha also the alpha band and the white sheet it is pasted on;
#: with 16 bits the copy of its raw bytes and the inverted `L` (`WhiteIsZero`).
_TO_GRAY: Final = 1
_ALPHA_BANDS: Final = 2
_RAW16: Final = 3
#: The shrunk `L` raster, its bytes copy and the tile crops, per output pixel.
_OUTPUT: Final = 4
_WHITE: Final = 255
#: Bytes a pixel of the cheapest page costs (`L` or `1` and its `L` copy).
_CHEAPEST: Final = 2
_BOMBS: Final = (Image.DecompressionBombError, Image.DecompressionBombWarning)
#: The one Pillow plugin each `images.image_pages` kind may be opened by.
_FORMATS: Final = {"tiff": "TIFF", "png": "PNG", "jpeg": "JPEG"}
_ORIENTATION: Final = 274
#: Orientations Pillow 11+ reports with width and height swapped at open.
_SWAPPED: Final = frozenset({5, 6, 7, 8})
_WHITE_IS_ZERO: Final = 0
_INVERT: Final = [255 - value for value in range(256)]
#: `Image.MAX_IMAGE_PIXELS` and the warning filters are process-wide.
_LOCK: Final = threading.Lock()


class PillowRefusal(Exception):  # noqa: N818 - a refusal, not a programming error
    """The page is not decoded: `layout` (Pillow cannot) or `cost` (over budget)."""

    def __init__(self, reason: Literal["layout", "cost"]) -> None:
        super().__init__(reason)
        self.reason: Literal["layout", "cost"] = reason


def pillow_cost(
    mode: str, pixels: int, output_pixels: int, data_bytes: int = 0, buffer_bytes: int = 0
) -> int | None:
    """The estimated working set of decoding `pixels` of `mode` to `output_pixels` of `L`.

    The decoded page and its conversion (held together), the compressed data
    (`data_bytes`, the file's size: the decoder may buffer it), the decoder's
    buffer (`buffer_bytes`: libtiff decodes one whole strip or tile at the
    source's bits a pixel, `decode_buffer`) and the output. The shrink runs
    after the decoded page is released and needs less. `None` for a mode this
    module does not convert (a `layout` refusal).
    """
    per_pixel = _MODE_BYTES.get(mode)
    if per_pixel is None:
        return None
    extra = _TO_GRAY
    if mode in _ALPHA:
        extra += _ALPHA_BANDS
    if mode in _SIXTEEN:
        extra += _RAW16
    return pixels * (per_pixel + extra) + data_bytes + buffer_bytes + _OUTPUT * output_pixels


def decode_buffer(tags: Mapping[int, object], width: int, height: int) -> int:
    """Bytes of one TIFF strip or tile at the source's bits a pixel (libtiff's buffer)."""
    samples = _number(tags.get(277), 1)
    bits = tags.get(258, (1,))
    depths = [int(b) for b in bits] if isinstance(bits, tuple) else [_number(bits, 1)]
    per_pixel = sum(depths) if len(depths) == samples else depths[0] * samples
    if 322 in tags and 323 in tags:
        return -(-_number(tags[322], 1) * _number(tags[323], 1) * per_pixel // 8)
    rows = min(_number(tags.get(278), height), height)
    return rows * -(-width * per_pixel // 8)


def _number(value: object, default: int) -> int:
    if isinstance(value, tuple) and value:
        value = value[0]
    return value if isinstance(value, int) and value > 0 else default


def bomb_limit(budget: int) -> int:
    """Pillow's decompression-bomb limit for one call: the most pixels `budget` could decode.

    The cheapest page (bilevel or gray, `pillow_cost`) needs two bytes a pixel,
    so no frame over `budget // 2` pixels can fit. Pillow checks it when it opens
    (and seeks) a frame, before decoding: over it, a warning (an error here); over
    twice it, an error. Either is a `cost` refusal.
    """
    return max(1, budget // _CHEAPEST)


def _gray(image: Image.Image, white_is_zero: bool) -> Image.Image:
    """`image` as `L`: alpha composited on white, 16 bits to their high byte."""
    mode = image.mode
    if mode in _SIXTEEN:
        # The high byte of each sample (the raw bytes, then their `L` view).
        high = Image.frombytes("L", image.size, image.tobytes(), "raw", _SIXTEEN[mode])
        return high.point(_INVERT) if white_is_zero else high
    if mode in _ALPHA:
        alpha = image.getchannel("A")
        gray = image.convert("L")
        sheet = Image.new("L", image.size, _WHITE)
        sheet.paste(gray, mask=alpha)
        return sheet
    # A copy even of `L` (costed as `_TO_GRAY`), so the decoded page can be closed.
    return image.copy() if mode == "L" else image.convert("L")


def pillow_gray(
    path: Path,
    kind: str,
    frame: int,
    expected: tuple[int, int],
    output: tuple[int, int],
    budget: int,
) -> tuple[int, int, bytes]:
    """`(columns, rows, pixels)`: frame `frame` of `path` as 8-bit gray at `output` size.

    `kind` is the format `images.image_pages` read from the magic bytes, and
    `expected` the size its headers declared; a frame of any other size is
    refused. Raises `PillowRefusal`.
    """
    plugin = _FORMATS.get(kind)
    if plugin is None:
        raise PillowRefusal("layout")
    with _LOCK:
        previous = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = bomb_limit(budget)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                gray = _decode(path, plugin, frame, expected, output, budget)
        finally:
            Image.MAX_IMAGE_PIXELS = previous
    # The decoded page is released; only its `L` copy is shrunk.
    if gray.size != output:
        gray = gray.resize(output, Image.Resampling.BOX)
    return output[0], output[1], gray.tobytes()


def _decode(
    path: Path,
    plugin: str,
    frame: int,
    expected: tuple[int, int],
    output: tuple[int, int],
    budget: int,
) -> Image.Image:
    try:
        # Our handle, so it is closed however Pillow fails (a bomb warning raised
        # after the file was opened included).
        with path.open("rb") as handle:
            image = Image.open(handle, formats=[plugin])
            try:
                image.seek(frame)
                tags: Mapping[int, object] = {}
                if plugin == "TIFF":
                    tags = _stored_order(image, expected)
                if image.size != expected:
                    raise PillowRefusal("layout")
                cost = pillow_cost(
                    image.mode,
                    expected[0] * expected[1],
                    output[0] * output[1],
                    path.stat().st_size,
                    decode_buffer(tags, *expected) if tags else 0,
                )
                if cost is None:
                    raise PillowRefusal("layout")
                if cost > budget:
                    raise PillowRefusal("cost")
                image.load()
                return _gray(image, tags.get(262) == _WHITE_IS_ZERO)
            finally:
                # Frees the decoded page; the result is a copy.
                image.close()
    except (PillowRefusal, MemoryError):
        raise
    except _BOMBS:
        raise PillowRefusal("cost") from None
    except Exception:  # a malformed file raises anything: KeyError, struct.error, ...
        raise PillowRefusal("layout") from None


def _stored_order(image: Image.Image, expected: tuple[int, int]) -> Mapping[int, object]:
    """The frame's TIFF tags; its Orientation is dropped so Pillow decodes in stored order.

    Pillow transposes a TIFF at the end of `load` by the Orientation in
    `getexif()` (`ImageOps.exif_transpose`), which is removed here; from 11 it
    also reports a 5-8 orientation's swapped size at open, which is set back to
    the stored size (Pillow's own transpose sets the same attribute).
    """
    tags: dict[int, object] = getattr(image, "tag_v2", {})
    orientation = tags.get(_ORIENTATION, 1)
    image.getexif().pop(_ORIENTATION, None)
    if orientation in _SWAPPED and image.size == (expected[1], expected[0]):
        image._size = expected  # see the docstring
    return tags


#: WP-PDI-25: the largest GIF frame converted for OCR (pixels).
GIF_MAX_PIXELS: Final = 100_000_000


def gif_to_png(source: Path, target: Path, max_pixels: int = GIF_MAX_PIXELS) -> bool:
    """WP-PDI-25: a GIF's first frame written to `target` as an 8-bit gray PNG.

    `False` when `source` is not a GIF, its frame is over `max_pixels` (checked
    from the header before any decode, and by Pillow's bomb limit) or it does not
    decode. Only the first frame of an animation is read. An error of the system
    (a full disk) is raised: it says nothing of the image (Pillow's own errors
    carry no `errno`).
    """
    with source.open("rb") as handle:
        head = handle.read(10)
    if head[:6] not in (b"GIF87a", b"GIF89a") or len(head) < 10:
        return False
    width, height = int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
    if width < 1 or height < 1 or width * height > max_pixels:
        return False
    previous = Image.MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            Image.MAX_IMAGE_PIXELS = max_pixels
            with Image.open(source) as image:
                if image.format != "GIF":
                    return False
                image.seek(0)
                frame = image.convert("RGBA")
                gray = _gray(frame, white_is_zero=False)
                gray.save(target, format="PNG")
                return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Warning) as error:
        if isinstance(error, OSError) and error.errno is not None:
            raise
        return False
    finally:
        Image.MAX_IMAGE_PIXELS = previous
