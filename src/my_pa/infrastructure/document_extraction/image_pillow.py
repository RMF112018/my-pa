"""A large image page the PDF wrapper cannot carry, decoded by Pillow (WP-PDI-20c).

`image_raster` wraps only the layouts a PDF image XObject draws as they are.
Common scans fall outside them: RGB with an alpha or extra sample (production
2026-12-16: 59 MP RGBA LZW TIFFs in 14-row strips), CCITT Group 3, tiled TIFFs,
16-bit samples, CMYK. Such a page is decoded here instead, as 8-bit grayscale
at the planned size, for the same tiled OCR (`raster.recognize_raster`):

* the page (TIFF frame) is opened lazily; its mode and size are read before any
  pixel is decoded, and the decode is refused (`PillowRefusal("cost")`) when
  `pillow_cost` exceeds the caller's budget -- the same budget the wrapper
  path uses (`image_raster.MAX_RENDER_BYTES`);
* Pillow's own decompression-bomb guard is set for each call from the same
  budget (`bomb_limit`: the most pixels the cheapest page could decode within
  it), its warning an error, and restored afterwards; it is checked when a frame
  is opened, so a frame no budget could decode is refused even before its mode
  is known;
* alpha is composited on white (Pillow unpremultiplies associated alpha as it
  decodes; an unspecified extra sample is dropped), 16-bit samples are scaled
  to 8 bits, everything else converts to `L`;
* a page over `max_page_pixels` is shrunk with a box filter (an area average,
  so one-pixel lines of a bilevel drawing survive as gray, as in the pdfium
  path), after the decoded page is released. libtiff and zlib have no reduced
  decode (and the wrapper carries every JPEG Pillow could draft), so a page is
  decoded and costed at full size.

Anything Pillow cannot open, seek to or decode is `PillowRefusal("layout")`.
"""

from __future__ import annotations

import sys
import threading
import warnings
from pathlib import Path
from typing import Final, Literal

from PIL import Image

__all__ = ["PillowRefusal", "bomb_limit", "pillow_cost", "pillow_gray"]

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
#: with 16 bits the copy of its raw bytes.
_TO_GRAY: Final = 1
_ALPHA_BANDS: Final = 2
_RAW16: Final = 2
#: The shrunk `L` raster, its bytes copy and the tile crops, per output pixel.
_OUTPUT: Final = 4
_WHITE: Final = 255
#: Bytes a pixel of the cheapest page costs (`L` or `1` and its `L` copy).
_CHEAPEST: Final = 2
_BOMBS: Final = (Image.DecompressionBombError, Image.DecompressionBombWarning)
#: `Image.MAX_IMAGE_PIXELS` and the warning filters are process-wide.
_LOCK: Final = threading.Lock()


class PillowRefusal(Exception):  # noqa: N818 - a refusal, not a programming error
    """The page is not decoded: `layout` (Pillow cannot) or `cost` (over budget)."""

    def __init__(self, reason: Literal["layout", "cost"]) -> None:
        super().__init__(reason)
        self.reason: Literal["layout", "cost"] = reason


def pillow_cost(mode: str, pixels: int, output_pixels: int, data_bytes: int = 0) -> int | None:
    """The estimated working set of decoding `pixels` of `mode` to `output_pixels` of `L`.

    The decoded page and its conversion (held together), the compressed data
    (`data_bytes`, the file's size: the decoder may buffer it) and the output.
    The shrink runs after the decoded page is released and needs less. `None`
    for a mode this module does not convert (a `layout` refusal).
    """
    per_pixel = _MODE_BYTES.get(mode)
    if per_pixel is None:
        return None
    extra = _TO_GRAY
    if mode in _ALPHA:
        extra += _ALPHA_BANDS
    if mode in _SIXTEEN:
        extra += _RAW16
    return pixels * (per_pixel + extra) + data_bytes + _OUTPUT * output_pixels


def bomb_limit(budget: int) -> int:
    """Pillow's decompression-bomb limit for one call: the most pixels `budget` could decode.

    The cheapest page (bilevel or gray, `pillow_cost`) needs two bytes a pixel,
    so no frame over `budget // 2` pixels can fit. Pillow checks it when it opens
    (and seeks) a frame, before decoding: over it, a warning (an error here); over
    twice it, an error. Either is a `cost` refusal.
    """
    return max(1, budget // _CHEAPEST)


def _gray(image: Image.Image) -> Image.Image:
    """`image` as `L`: alpha composited on white, 16 bits scaled to 8."""
    mode = image.mode
    if mode in _SIXTEEN:
        # The high byte of each sample (the raw bytes, then their `L` view).
        return Image.frombytes("L", image.size, image.tobytes(), "raw", _SIXTEEN[mode])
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
    frame: int,
    expected: tuple[int, int],
    output: tuple[int, int],
    budget: int,
) -> tuple[int, int, bytes]:
    """`(columns, rows, pixels)`: frame `frame` of `path` as 8-bit gray at `output` size.

    `expected` is the size the headers declared (`images.image_pages`); a frame
    of any other size is refused. Raises `PillowRefusal`.
    """
    with _LOCK:
        previous = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = bomb_limit(budget)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                gray = _decode(path, frame, expected, output, budget)
        finally:
            Image.MAX_IMAGE_PIXELS = previous
    # The decoded page is released; only its `L` copy is shrunk.
    if gray.size != output:
        gray = gray.resize(output, Image.Resampling.BOX)
    return output[0], output[1], gray.tobytes()


def _decode(
    path: Path, frame: int, expected: tuple[int, int], output: tuple[int, int], budget: int
) -> Image.Image:
    try:
        image = Image.open(path)
    except _BOMBS:
        raise PillowRefusal("cost") from None
    except (OSError, ValueError, EOFError, SyntaxError):
        raise PillowRefusal("layout") from None
    try:
        image.seek(frame)
        if image.size != expected:
            raise PillowRefusal("layout")
        cost = pillow_cost(
            image.mode, expected[0] * expected[1], output[0] * output[1], path.stat().st_size
        )
        if cost is None:
            raise PillowRefusal("layout")
        if cost > budget:
            raise PillowRefusal("cost")
        image.load()
        return _gray(image)
    except PillowRefusal:
        raise
    except _BOMBS:
        raise PillowRefusal("cost") from None
    except (OSError, ValueError, EOFError, SyntaxError):
        raise PillowRefusal("layout") from None
    finally:
        # Frees the decoded page and closes the file; the result is a copy.
        image.close()
