"""Whole-page and tiled OCR of one grayscale raster (WP-PDI-20, PLAT-21).

`render_gray` renders one pdfium page to packed 8-bit grayscale pixels;
`recognize_raster` recognises a raster whole or tile by tile
(`domain...extraction.plan_tiles`): each tile is cut from the raster, written as
a PGM to private scratch, recognised by the OCR port and removed, and the tiles'
words are merged in reading order with the overlap band kept once
(`merge_tiles`).

WP-PDI-20d: a tile (or a whole raster) whose recognition fails with a timeout,
an engine error or oversized output (`RECOVERABLE`) no longer fails the page.
Once the page's planned tiles are read, each failed one is read again as a
`SPLIT x SPLIT` grid of sub-tiles (the same overlap band and core ownership as
`plan_tiles`), and a sub-tile that fails too as a `SUB_SPLIT x SUB_SPLIT` grid,
to `MAX_DEPTH` levels and cores of at least `MIN_SIDE` pixels a side. A
sub-tile's timeout is in proportion to its area, at least `1/TIMEOUT_FLOOR_SHARE`
of the OCR timeout (`sub_timeout`). The page's recovery runs for at most
`RECOVERY_TIMEOUTS` OCR timeouts of wall clock, and never longer than the
child's window leaves after the page's planned tiles (`page_recovery`), so it is
always over before the child's kill timer. A region still unread then is lost:
the page keeps every word read elsewhere and the caller records a settled
`ocr_region_failed` gap. `RasterText.lost_pixels` is the area lost and
`RasterText.events` counts what happened (`failed_ocr_timeout`, `split`,
`subtile_read`, `region_lost`, ...).

Recovery begins only before the pass deadline and when its whole budget fits
the child's window; otherwise the page is unfinished (`PageUnfinishedError`)
and a later pass reads it again, first in its child, where it fits. Once begun
it is not cut by the pass deadline (the pass overruns by at most one OCR timeout
plus the budget): a page that reaches recovery always settles, so no page is
resumed for ever. Sub-tiles are charged to the pass's OCR allowance by area (one
unit per `ocr_tile_pixels` read), which they never wait on.
"""

from __future__ import annotations

import math
import os
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, cast

from my_pa.domain.project_documents.extraction import (
    ExtractionLimits,
    OcrEngine,
    OcrPage,
    Tile,
    TimedOcrEngine,
    merge_tiles,
    ocr_may_start,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError

__all__ = [
    "MAX_DEPTH",
    "MIN_SIDE",
    "RECOVERABLE",
    "RECOVERY_TIMEOUTS",
    "SPLIT",
    "PageRecovery",
    "PageUnfinishedError",
    "RasterText",
    "page_recovery",
    "pgm",
    "recognition_gate",
    "recognize_raster",
    "render_gray",
    "sub_timeout",
]

#: Failures a smaller region may not repeat: the engine ran out of time, crashed
#: on the content, or wrote more than the port reads. (`ocr_engine_unavailable`
#: is not: no region would do better.)
RECOVERABLE: Final = frozenset({"ocr_timeout", "ocr_engine_error", "ocr_output_too_large"})
#: A failed tile is read again as a SPLIT x SPLIT grid: a 16 MP tile becomes
#: sixteen of about 1 MP. A failed sub-tile is read as 2 x 2.
SPLIT: Final = 4
SUB_SPLIT: Final = 2
#: Levels of splitting below the failed tile.
MAX_DEPTH: Final = 2
#: No sub-tile core narrower or shorter than this (a line or two of text at 300 dpi).
MIN_SIDE: Final = 256
#: The most sub-tile recognitions one page runs (16 + 16 x 4 would be 80).
MAX_RECOVERY_RECOGNITIONS: Final = 32
#: A page's recovery runs at most this many OCR timeouts of wall clock.
RECOVERY_TIMEOUTS: Final = 2
#: A sub-tile's timeout: `TIMEOUT_SLACK` times the failed tile's per-pixel
#: allowance, at least `1/TIMEOUT_FLOOR_SHARE` of the OCR timeout (engine start-up
#: and dense regions dominate small tiles), at most the OCR timeout.
TIMEOUT_SLACK: Final = 2
TIMEOUT_FLOOR_SHARE: Final = 3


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


def _recognize(
    image: bytes, ocr: OcrEngine, scratch: ProtectedScratch, timeout: float | None = None
) -> OcrPage:
    with scratch.workfile(".pgm") as target:
        descriptor = os.open(target, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(image)
        if timeout is None:
            return ocr.recognize(target)
        # Only bounded (`ocr_seconds > 0`), i.e. in the child, whose engine is timed.
        return cast("TimedOcrEngine", ocr).recognize(target, timeout=timeout)


@dataclass(frozen=True, slots=True)
class RasterText:
    """A raster's text, the area of the regions no recognition could read, and events."""

    page: OcrPage
    lost_pixels: int = 0
    events: tuple[tuple[str, int], ...] = ()


@dataclass(slots=True)
class PageRecovery:
    """One page's recovery bounds and what it spent (`page_recovery`)."""

    #: The OCR timeout (`ocr_seconds`); 0 in process (no timeouts, no clock budget).
    timeout: float
    #: Seconds of wall clock the page's recovery may run, from its first sub-tile.
    budget: float
    clock: Callable[[], float]
    #: The pass deadline and the child's last OCR start (`recognition_gate`).
    deadline: float | None = None
    hard_deadline: float | None = None
    #: Spends OCR allowance units, returning those spent (it never waits: the
    #: budget bounds the time).
    charge: Callable[[int], int] | None = None
    unit_pixels: int = 16_000_000
    began: float | None = None
    recognitions: int = 0
    charged: int = 0
    units: int = 0
    #: Units the allowance actually gave (`charge`): what an unfinished page refunds.
    spent_units: int = 0
    events: Counter[str] = field(default_factory=Counter)

    def begin(self) -> None:
        """Start the page's recovery, or leave the page to a later pass (module docstring)."""
        if self.began is not None:
            return
        now = self.clock()
        if self.deadline is not None and now >= self.deadline:
            self.events["recovery_deferred"] += 1
            raise PageUnfinishedError
        if (
            self.hard_deadline is not None
            and self.budget > 0
            and now + self.budget > self.hard_deadline + self.timeout
        ):
            self.events["recovery_deferred"] += 1
            raise PageUnfinishedError
        self.began = now

    def left(self) -> float:
        if self.began is None:
            return self.budget
        return self.budget - (self.clock() - self.began)

    def spend(self, pixels: int) -> None:
        """Charge `pixels` more read in sub-tiles: one unit per `unit_pixels` begun."""
        self.charged += pixels
        needed = -(-self.charged // self.unit_pixels) - self.units
        if needed > 0:
            self.units += needed
            if self.charge is not None:
                self.spent_units += self.charge(needed)


def page_recovery(
    limits: ExtractionLimits,
    recognitions: int,
    clock: Callable[[], float],
    *,
    deadline: float | None = None,
    hard_deadline: float | None = None,
    charge: Callable[[int], int] | None = None,
) -> PageRecovery:
    """The recovery a page of `recognitions` planned recognitions may run.

    In a child (`ocr_seconds > 0`): `RECOVERY_TIMEOUTS` OCR timeouts, at most
    what the child's window (`ocr_window_seconds`) leaves after the page's
    planned recognitions each took the whole timeout -- deterministic from the
    plan, so a page reads the same regions whenever it runs. In process: bounded
    by `MAX_RECOVERY_RECOGNITIONS` and depth only.
    """
    unit = max(1, min(limits.ocr_tile_pixels, limits.max_ocr_pixels))
    seconds = float(limits.ocr_seconds)
    if seconds <= 0:
        return PageRecovery(0.0, math.inf, clock, deadline, hard_deadline, charge, unit)
    budget = RECOVERY_TIMEOUTS * seconds
    if limits.ocr_window_seconds > 0:
        budget = min(budget, limits.ocr_window_seconds - recognitions * seconds)
    return PageRecovery(seconds, max(0.0, budget), clock, deadline, hard_deadline, charge, unit)


def sub_timeout(timeout: float, pixels: int, failed_pixels: int) -> float | None:
    """A sub-tile's OCR timeout: in proportion to its share of the failed tile (module doc)."""
    if timeout <= 0:
        return None
    share = TIMEOUT_SLACK * timeout * pixels / max(1, failed_pixels)
    return min(timeout, max(timeout / TIMEOUT_FLOOR_SHARE, share))


def _whole(columns: int, rows: int) -> Tile:
    return Tile(0, 0, 0, 0, columns, rows, 0, 0, columns, rows)


def _split(core: Tile, parts: int, half: int, columns: int, rows: int) -> list[Tile]:
    """`core` cut into at most `parts x parts` sub-cores of at least `MIN_SIDE`, grown by `half`."""
    across = max(1, min(parts, (core.core_right - core.core_left) // MIN_SIDE))
    down = max(1, min(parts, (core.core_bottom - core.core_top) // MIN_SIDE))
    if across * down == 1:
        return []
    width = core.core_right - core.core_left
    height = core.core_bottom - core.core_top
    xs = [core.core_left + width * k // across for k in range(across + 1)]
    ys = [core.core_top + height * k // down for k in range(down + 1)]
    return [
        Tile(
            row=row,
            column=column,
            left=max(0, xs[column] - half),
            top=max(0, ys[row] - half),
            right=min(columns, xs[column + 1] + half),
            bottom=min(rows, ys[row + 1] + half),
            core_left=xs[column],
            core_top=ys[row],
            core_right=xs[column + 1],
            core_bottom=ys[row + 1],
        )
        for row in range(down)
        for column in range(across)
    ]


def _core_pixels(tile: Tile) -> int:
    return (tile.core_right - tile.core_left) * (tile.core_bottom - tile.core_top)


def _attempt(
    columns: int,
    pixels: bytes,
    tile: Tile,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    timeout: float | None,
) -> OcrPage:
    if tile.width == columns and tile.height * columns == len(pixels):
        image = pgm(columns, tile.height, pixels)  # the whole raster: no copy of a crop
    else:
        image = pgm(tile.width, tile.height, _crop(columns, pixels, tile))
    return _recognize(image, ocr, scratch, timeout)


class _Region:
    """Re-reads one failed tile (or whole raster) as sub-tiles (module docstring)."""

    def __init__(
        self,
        columns: int,
        rows: int,
        pixels: bytes,
        ocr: OcrEngine,
        scratch: ProtectedScratch,
        recovery: PageRecovery,
        half: int,
        failed: Tile,
    ) -> None:
        self.columns, self.rows, self.pixels = columns, rows, pixels
        self.ocr, self.scratch, self.recovery, self.half = ocr, scratch, recovery, half
        self.failed_pixels = _core_pixels(failed)
        self.pieces: list[tuple[Tile, OcrPage]] = []
        self.lost = 0

    def read(self, tile: Tile, depth: int) -> None:
        parts = SPLIT if depth == 1 else SUB_SPLIT
        subs = _split(tile, parts, self.half, self.columns, self.rows) if depth <= MAX_DEPTH else []
        if not subs:
            self._lose(tile, "lost_depth")
            return
        self.recovery.events["split"] += 1
        for sub in subs:
            self._one(sub, depth)

    def _lose(self, tile: Tile, why: str) -> None:
        self.lost += _core_pixels(tile)
        self.recovery.events[why] += 1
        self.recovery.events["region_lost"] += 1

    def _one(self, sub: Tile, depth: int) -> None:
        recovery, events = self.recovery, self.recovery.events
        timeout = sub_timeout(recovery.timeout, _core_pixels(sub), self.failed_pixels)
        if recovery.recognitions >= MAX_RECOVERY_RECOGNITIONS:
            self._lose(sub, "lost_count")
            return
        if timeout is not None and timeout > recovery.left():
            self._lose(sub, "lost_budget")
            return
        recovery.recognitions += 1
        recovery.spend(sub.pixels)
        try:
            page = _attempt(self.columns, self.pixels, sub, self.ocr, self.scratch, timeout)
        except OcrFailedError as error:
            events[f"failed_{error.code}"] += 1
            if error.code not in RECOVERABLE:
                raise  # the engine is gone: no region would do better
            self.read(sub, depth + 1)
            return
        events["subtile_read"] += 1
        self.pieces.append((sub, page))

    def text(self, origin: Tile) -> OcrPage | None:
        """The sub-tiles' words merged, in `origin`'s coordinates, or `None` if none was read."""
        if not self.pieces:
            return None
        lefts = sorted({tile.core_left for tile, _ in self.pieces})
        tops = sorted({tile.core_top for tile, _ in self.pieces})
        merged = merge_tiles(
            [
                (
                    replace(
                        tile, row=tops.index(tile.core_top), column=lefts.index(tile.core_left)
                    ),
                    page,
                )
                for tile, page in self.pieces
            ]
        )
        # In the failed tile's coordinates, as its own recognition would have been,
        # and its lines' blocks renumbered from 0 (`merge_tiles` keys them by tile
        # again, so they must stay below its stride).
        rank = {block: n for n, block in enumerate(sorted({w.line[0] for w in merged.words}))}
        words = tuple(
            replace(
                word,
                left=word.left - origin.left,
                top=word.top - origin.top,
                line=(rank[word.line[0]], word.line[1], word.line[2]),
            )
            for word in merged.words
        )
        return OcrPage(merged.text, merged.confidence, words)


def recognize_raster(
    columns: int,
    rows: int,
    pixels: bytes,
    tiles: Sequence[Tile],
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    may_start: Callable[[int], bool] | None = None,
    *,
    recovery: PageRecovery | None = None,
    overlap: int = 0,
    whole_failed: str | None = None,
) -> RasterText:
    """The raster's text: whole when `tiles` is empty, else tile by tile, merged.

    `may_start(remaining)` is asked before each planned recognition, with the
    number of this page's planned recognitions still to run; `False` raises
    `PageUnfinishedError`. Without `recovery` a failed recognition raises
    `OcrFailedError`, as before WP-PDI-20d; with it a `RECOVERABLE` failure is
    re-read in sub-tiles once the planned tiles are read (module docstring), and
    any other (`ocr_engine_unavailable`) still raises. `whole_failed` is the code
    of a whole-file recognition that already failed (`images`): the raster goes
    straight to recovery.
    """
    planned = list(tiles) or [_whole(columns, rows)]
    for tile in planned:
        if tile.right > columns or tile.bottom > rows:
            raise ValueError("tile_outside_raster")
    events: Counter[str] = recovery.events if recovery is not None else Counter()
    pieces: list[tuple[Tile, OcrPage]] = []
    failed: list[Tile] = []
    for index, tile in enumerate(planned):
        if whole_failed is not None and not tiles:
            if recovery is None:
                raise ValueError("whole_failed_needs_recovery")
            events[f"failed_{whole_failed}"] += 1
            failed.append(tile)
            continue
        if may_start is not None and not may_start(len(planned) - index):
            raise PageUnfinishedError
        try:
            pieces.append((tile, _attempt(columns, pixels, tile, ocr, scratch, None)))
        except OcrFailedError as error:
            if recovery is None:
                raise
            events[f"failed_{error.code}"] += 1
            if error.code not in RECOVERABLE:
                raise
            failed.append(tile)
    lost = 0
    if failed and recovery is not None:
        recovery.begin()
        for tile in failed:
            region = _Region(columns, rows, pixels, ocr, scratch, recovery, overlap // 2, tile)
            region.read(tile, 1)
            lost += region.lost
            text = region.text(tile)
            if text is not None:
                pieces.append((tile, text))
            if not region.lost:
                events["region_recovered"] += 1
    if lost:
        events["region_lost_pixels"] += lost
        events["page_pixels"] += columns * rows
    if not pieces:
        page = OcrPage("", None)
    elif not tiles:
        page = pieces[0][1]  # the whole raster, read at once or in sub-tiles
    else:
        page = merge_tiles(pieces)
    return RasterText(page, lost, tuple(sorted(events.items())))
