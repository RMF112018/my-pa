"""Page images and typed context for the notebook reads (WP-RMNT-1 T1, T2).

pdfium only, confined to this subtree like the rest of the notebook renderer:

* `render_pages` rasterizes chosen pages of rmapi's annotations PDF (the
  document with its handwriting drawn) to grayscale PNGs whose long side is
  1600 px, falling back to 1280 and 1024 when a page would exceed the
  per-page byte cap. The PNG encoding is this module's own (stdlib `zlib`,
  deterministic), so Pillow is not imported.
* `compare_pages` says where two images of one page differ (`page_png` makes the image of
  the page as printed): the daily report's notebook ties ink to the row it stands on.
* `typed_text` extracts the text of one page of the document's own PDF (the
  typed notebook my-pa built), the context a client reads the handwriting
  against. A page without a PDF page (inserted on the tablet) has none.
"""

from __future__ import annotations

import hashlib
import zlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Final

import pypdfium2 as pdfium  # type: ignore[import-untyped]

from my_pa.domain.meeting.notebook import PAGE_HEIGHT
from my_pa.domain.meeting.notebook_reads import (
    MAX_PAGE_PNG_BYTES,
    MAX_TYPED_TEXT,
    PAGE_LONG_SIDES,
    PageImage,
)
from my_pa.domain.reports.daily_feedback import ink_bands

__all__ = [
    "PageImageError",
    "PdfiumNotebookPages",
    "compare_pages",
    "grayscale_png",
    "page_count",
    "page_png",
    "render_pages",
    "typed_text",
]

_PNG_MAGIC: Final = b"\x89PNG\r\n\x1a\n"


class PageImageError(ValueError):
    """A page could not be rendered within the bounds; `code` is closed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@contextmanager
def _document(data: bytes) -> Iterator[Any]:
    try:
        document = pdfium.PdfDocument(data)
    except pdfium.PdfiumError:
        raise PageImageError("pdf_unreadable") from None
    try:
        yield document
    finally:
        document.close()


def page_count(pdf: bytes) -> int:
    with _document(pdf) as document:
        return len(document)


def grayscale_png(pixels: bytes, width: int, height: int) -> bytes:
    """Packed 8-bit grayscale pixels as a deterministic non-interlaced PNG."""
    if width < 1 or height < 1 or len(pixels) != width * height:
        raise PageImageError("raster_invalid")

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return len(data).to_bytes(4, "big") + tag + data + crc.to_bytes(4, "big")

    header = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 0, 0, 0, 0])
    raw = b"".join(b"\x00" + pixels[row * width : (row + 1) * width] for row in range(height))
    return (
        _PNG_MAGIC
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _gray_pixels(bitmap: Any) -> tuple[bytes, int, int]:  # noqa: ANN401 - a pdfium bitmap
    width, height = int(bitmap.width), int(bitmap.height)
    stride, channels = int(bitmap.stride), int(bitmap.n_channels)
    if width < 1 or height < 1 or channels < 1 or stride < width * channels:
        raise PageImageError("raster_invalid")
    buffer = bytes(bitmap.buffer)
    row_bytes = width * channels
    packed = b"".join(buffer[row * stride : row * stride + row_bytes] for row in range(height))
    if channels == 1:
        return packed, width, height
    gray = bytearray(width * height)
    for index in range(width * height):
        base = index * channels
        gray[index] = (77 * packed[base + 2] + 150 * packed[base + 1] + 29 * packed[base]) >> 8
    return bytes(gray), width, height


def _render(page: Any, long_side: int) -> tuple[bytes, int, int]:  # noqa: ANN401
    page_width, page_height = page.get_size()
    longest = max(float(page_width), float(page_height))
    if longest <= 0:
        raise PageImageError("raster_invalid")
    bitmap = page.render(
        scale=long_side / longest,
        grayscale=True,
        fill_color=(255, 255, 255, 255),
        draw_annots=True,
    )
    try:
        pixels, width, height = _gray_pixels(bitmap)
    finally:
        bitmap.close()
    return grayscale_png(pixels, width, height), width, height


def render_pages(pdf: bytes, positions: Sequence[int]) -> tuple[PageImage, ...]:
    """The 1-based `positions` of `pdf` as bounded grayscale PNGs (module docstring)."""
    images: list[PageImage] = []
    with _document(pdf) as document:
        total = len(document)
        for position in positions:
            if not 1 <= position <= total:
                raise PageImageError("page_missing")
            page = document[position - 1]
            try:
                for long_side in PAGE_LONG_SIDES:
                    png, width, height = _render(page, long_side)
                    if len(png) <= MAX_PAGE_PNG_BYTES:
                        break
                else:
                    raise PageImageError("page_too_large")
            finally:
                page.close()
            images.append(
                PageImage(
                    position=position,
                    png=png,
                    sha256=hashlib.sha256(png).hexdigest(),
                    width=width,
                    height=height,
                )
            )
    return tuple(images)


def page_png(pdf: bytes, position: int, long_side: int) -> bytes:
    """One page at exactly this size, to compare with another image of it."""
    with _document(pdf) as document:
        if not 1 <= position <= len(document):
            raise PageImageError("page_missing")
        page = document[position - 1]
        try:
            return _render(page, long_side)[0]
        finally:
            page.close()


def _pixels(png: bytes) -> tuple[bytes, int, int]:
    """The pixels of a PNG that `grayscale_png` made."""
    width, height = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
    size = int.from_bytes(png[33:37], "big")
    raw = zlib.decompress(png[41 : 41 + size])
    if len(raw) != (width + 1) * height:
        raise PageImageError("raster_invalid")
    lines = (raw[row * (width + 1) + 1 : (row + 1) * (width + 1)] for row in range(height))
    return b"".join(lines), width, height


#: The share of a page, from its top and its bottom, that holds the running header and the
#: footer. Handwriting changes one of them; an image that is not in register changes both.
_HEADER: Final = 0.075
_FOOTER: Final = 0.035


def compare_pages(
    before: bytes, after: bytes, printed: bool
) -> tuple[tuple[float, float], ...] | None:
    """Where `after` has other marks than `before`, in points; `None`: it cannot be told."""
    first, width, height = _pixels(before)
    second, other_width, other_height = _pixels(after)
    if (width, height) != (other_width, other_height):
        return None
    bands = ink_bands(first, second, width=width, height=height, page_height=PAGE_HEIGHT)
    if printed:
        header = any(top > PAGE_HEIGHT * (1 - _HEADER) for top, _ in bands)
        footer = any(bottom < PAGE_HEIGHT * _FOOTER for _, bottom in bands)
        if header and footer:
            return None
    return bands


def typed_text(pdf: bytes | None, pdf_index: int | None) -> str:
    """The typed text of page `pdf_index` (0-based) of `pdf`, bounded; empty when none."""
    if pdf is None or pdf_index is None:
        return ""
    with _document(pdf) as document:
        if not 0 <= pdf_index < len(document):
            return ""
        page = document[pdf_index]
        try:
            textpage = page.get_textpage()
            try:
                text = str(textpage.get_text_range())
            finally:
                textpage.close()
        finally:
            page.close()
    cleaned = "".join(
        char
        for char in text.replace("\r\n", "\n").replace("\r", "\n")
        if char in "\n\t" or (ord(char) >= 32 and ord(char) != 127)
    )
    return cleaned[:MAX_TYPED_TEXT]


class PdfiumNotebookPages:
    """The functions above as the application's page renderer port."""

    def page_count(self, pdf: bytes) -> int:
        return page_count(pdf)

    def render_pages(self, pdf: bytes, positions: Sequence[int]) -> tuple[PageImage, ...]:
        return render_pages(pdf, positions)

    def page_png(self, pdf: bytes, position: int, long_side: int) -> bytes:
        return page_png(pdf, position, long_side)

    def compare_pages(
        self, before: bytes, after: bytes, printed: bool
    ) -> tuple[tuple[float, float], ...] | None:
        return compare_pages(before, after, printed)

    def typed_text(self, pdf: bytes | None, pdf_index: int | None) -> str:
        return typed_text(pdf, pdf_index)
