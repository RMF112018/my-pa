"""Whole-page and tiled OCR of one grayscale raster (WP-PDI-20, PLAT-21).

`render_gray` renders one pdfium page to packed 8-bit grayscale pixels;
`recognize_raster` recognises a raster whole or tile by tile
(`domain...extraction.plan_tiles`): each tile is cut from the raster, written as
a PGM to private scratch, recognised by the OCR port and removed, and the tiles'
words are merged in reading order with the overlap band kept once
(`merge_tiles`). One tile that fails fails the page (`OcrFailedError`): a page
is never published with a hole in it.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from typing import Any

from my_pa.domain.project_documents.extraction import (
    ExtractionLimits,
    OcrEngine,
    OcrPage,
    Tile,
    merge_tiles,
    ocr_may_start,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

__all__ = ["PageUnfinishedError", "pgm", "recognition_gate", "recognize_raster", "render_gray"]


class PageUnfinishedError(Exception):
    """A page's next recognition may not start (`may_start`): the page is not settled.

    Raised before any recognition that could not finish in time; the window stops
    there and keeps the pages it settled, and a later pass recognises this one.
    """


def recognition_gate(
    deadline: float | None,
    hard_deadline: float | None,
    limits: ExtractionLimits,
    clock: Callable[[], float],
) -> Callable[[int], bool] | None:
    """The gate asked before each recognition of a page (`recognize_raster`'s `may_start`).

    A recognition starts only before the pass `deadline` (so a pass overruns it
    by at most one OCR timeout), and only while all of the page's remaining ones
    could still start before the child's `hard_deadline` (`ocr_may_start`).
    """
    if deadline is None and hard_deadline is None:
        return None

    def may_start(remaining: int) -> bool:
        now = clock()
        if deadline is not None and now >= deadline:
            return False
        return ocr_may_start(now, hard_deadline, remaining, limits)

    return may_start


def render_gray(
    page: Any,  # noqa: ANN401 - a pdfium page
    scale: float,
    *,
    limit_image_cache: bool = False,
) -> tuple[int, int, bytes]:
    """`(columns, rows, pixels)`: the page at `scale` as packed 8-bit grayscale, row by row.

    Image smoothing stays on (pdfium averages when it shrinks an image).
    `limit_image_cache` lets pdfium release each image once it is drawn
    (`FPDF_RENDER_LIMITEDIMAGECACHE`), bounding a scaled-down render's memory.
    """
    bitmap = page.render(
        scale=scale,
        grayscale=True,
        fill_color=(255, 255, 255, 255),
        draw_annots=True,
        limit_image_cache=limit_image_cache,
    )
    try:
        columns, rows = int(bitmap.width), int(bitmap.height)
        stride, channels = int(bitmap.stride), int(bitmap.n_channels)
        if columns < 1 or rows < 1 or channels != 1 or stride < columns:
            raise ValueError("raster_invalid")
        buffer = bytes(bitmap.buffer)
    finally:
        bitmap.close()
    if stride == columns:
        return columns, rows, buffer[: columns * rows]
    return (
        columns,
        rows,
        b"".join(buffer[row * stride : row * stride + columns] for row in range(rows)),
    )


def pgm(columns: int, rows: int, pixels: bytes) -> bytes:
    """An 8-bit grayscale PGM (`P5`)."""
    return f"P5\n{columns} {rows}\n255\n".encode("ascii") + pixels


def _crop(columns: int, pixels: bytes, tile: Tile) -> bytes:
    return b"".join(
        pixels[row * columns + tile.left : row * columns + tile.right]
        for row in range(tile.top, tile.bottom)
    )


def _recognize(image: bytes, ocr: OcrEngine, scratch: ProtectedScratch) -> OcrPage:
    with scratch.workfile(".pgm") as target:
        descriptor = os.open(target, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(image)
        return ocr.recognize(target)


def recognize_raster(
    columns: int,
    rows: int,
    pixels: bytes,
    tiles: Sequence[Tile],
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    may_start: Callable[[int], bool] | None = None,
) -> OcrPage:
    """The raster's text: whole when `tiles` is empty, else tile by tile, merged.

    `may_start(remaining)` is asked before each recognition, with the number of
    recognitions of this page still to run; `False` raises `PageUnfinishedError`.
    """
    if not tiles:
        if may_start is not None and not may_start(1):
            raise PageUnfinishedError
        return _recognize(pgm(columns, rows, pixels), ocr, scratch)
    pieces: list[tuple[Tile, OcrPage]] = []
    for index, tile in enumerate(tiles):
        if tile.right > columns or tile.bottom > rows:
            raise ValueError("tile_outside_raster")
        if may_start is not None and not may_start(len(tiles) - index):
            raise PageUnfinishedError
        image = pgm(tile.width, tile.height, _crop(columns, pixels, tile))
        pieces.append((tile, _recognize(image, ocr, scratch)))
    return merge_tiles(pieces)
