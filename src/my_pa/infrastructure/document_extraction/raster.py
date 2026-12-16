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
from collections.abc import Sequence
from typing import Any

from my_pa.domain.project_documents.extraction import OcrEngine, OcrPage, Tile, merge_tiles
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

__all__ = ["pgm", "recognize_raster", "render_gray"]


def render_gray(page: Any, scale: float) -> tuple[int, int, bytes]:  # noqa: ANN401 - a pdfium page
    """`(columns, rows, pixels)`: the page at `scale` as packed 8-bit grayscale, row by row."""
    bitmap = page.render(
        scale=scale, grayscale=True, fill_color=(255, 255, 255, 255), draw_annots=True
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
) -> OcrPage:
    """The raster's text: whole when `tiles` is empty, else tile by tile, merged."""
    if not tiles:
        return _recognize(pgm(columns, rows, pixels), ocr, scratch)
    pieces: list[tuple[Tile, OcrPage]] = []
    for tile in tiles:
        if tile.right > columns or tile.bottom > rows:
            raise ValueError("tile_outside_raster")
        image = pgm(tile.width, tile.height, _crop(columns, pixels, tile))
        pieces.append((tile, _recognize(image, ocr, scratch)))
    return merge_tiles(pieces)
