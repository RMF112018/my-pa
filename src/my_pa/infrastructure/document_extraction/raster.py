"""Whole-page and tiled OCR of one grayscale raster (WP-PDI-20, PLAT-21).

`render_gray` renders one pdfium page to packed 8-bit grayscale pixels;
`recognize_raster` recognises a raster whole or tile by tile
(`domain...extraction.plan_tiles`): each tile is cut from the raster, written as
a PGM to private scratch, recognised by the OCR port and removed, and the tiles'
words are merged in reading order with the overlap band kept once
(`merge_tiles`).

WP-PDI-20d. A failed recognition no longer fails its page, and no read is ever
thrown away (operator policy, 2026-12-17: completeness before speed; limits
pace work, they never drop it).

- *Split and retry, breadth first.* A region (a planned tile, or the whole
  raster) whose recognition fails with a timeout, an engine error or oversized
  output (`RECOVERABLE`) is split into a `SPLIT x SPLIT` grid of sub-tiles, the
  same overlap band and core ownership as `plan_tiles`; a failing sub-tile into
  `SUB_SPLIT x SUB_SPLIT`, down to `MAX_DEPTH` levels and cores of at least
  `MIN_SIDE` pixels. Regions are read in one queue, level by level: every
  planned tile, then every sub-tile of every failed one, then the next level,
  so one dense spot cannot starve its clean neighbours.
- *Defer, never drop.* Before each recognition the gate (`recognition_gate`)
  is asked: past the pass deadline or the child's window the page is left
  unfinished (`PageUnfinishedError`) carrying its `PageProgress` -- every
  region read, every region still queued -- and a later window resumes it from
  there. Every attempt that starts adds at least one read, so a page always
  settles in the end. The engine going away mid-page defers it the same way.
- *Lost only when unreadable.* At the deepest level (or when it cannot be
  split further) a region is lost only for a failure the same content would
  repeat: oversized output at once (`SETTLE_AT_ONCE`), a stall or an engine
  crash only when the same region already failed so in an earlier child
  (`SETTLE_ON_REPEAT`, `PageProgress.strikes`). A timeout (the command line's,
  or the library's ceiling) or an interruption of the child (a resource limit,
  a crash, its ceiling: `ocr_interrupted`) is never settled: the region is
  held, the rest of the page read, and the page deferred
  (`ocr_regions_deferred`) for a later pass to read it again with the engine's
  own full timeout. A lost region leaves the page's other words and a settled
  `ocr_region_failed` gap; the lost area is counted (`region_lost_pixels`
  against `page_pixels`).
- A sub-tile's timeout is in proportion to its area, at least a third of the
  OCR timeout (`sub_timeout`). Sub-tiles are charged to the pass's OCR
  allowance by area (one unit per `ocr_tile_pixels` read), never waited on.

`RasterText.events` counts what happened (`failed_ocr_timeout`, `split`,
`subtile_read`, `region_lost`, `deferred`, ...).
"""

from __future__ import annotations

import os
from collections import Counter, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, cast

from my_pa.domain.project_documents.extraction import (
    ExtractionLimits,
    OcrEngine,
    OcrPage,
    PageProgress,
    Tile,
    TimedOcrEngine,
    merge_tiles,
    ocr_may_start,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError

__all__ = [
    "HELD_DEPTH",
    "INTERRUPTED",
    "MAX_DEPTH",
    "MIN_SIDE",
    "RECOVERABLE",
    "REGIONS_DEFERRED",
    "SETTLE_AT_ONCE",
    "SETTLE_ON_REPEAT",
    "SPLIT",
    "STALLED",
    "SUB_SPLIT",
    "PageRecovery",
    "PageUnfinishedError",
    "RasterText",
    "page_recovery",
    "pgm",
    "recognition_gate",
    "recognize_raster",
    "render_gray",
    "sub_timeout",
    "whole_tile",
]

#: Failures a smaller region may not repeat: the engine ran out of time (its
#: ceiling), stopped advancing (`ocr_stalled`, the progress monitor, or a child
#: stopped mid-recognition: `heartbeat`), crashed on the content, or wrote more
#: than the port reads. (`ocr_engine_unavailable` is not: no region would do
#: better; the page is deferred until it is back.)
RECOVERABLE: Final = frozenset(
    {
        "ocr_timeout",
        "ocr_stalled",
        "ocr_engine_error",
        "ocr_output_too_large",
        # WP-PDI-20d corrective 2: the command-line engine killed by a signal.
        "ocr_interrupted",
    }
)
#: The code of a region whose recognition never returned (`PageProgress.stalled`).
STALLED: Final = "ocr_stalled"
#: A child ended inside a recognition other than by a heartbeat stall.
INTERRUPTED: Final = "ocr_interrupted"
#: At the deepest level: failures settled as lost at once, or on a repeat in a
#: later child; every other failure (a timeout, an interruption) is deferred.
SETTLE_AT_ONCE: Final = frozenset({"ocr_output_too_large"})
SETTLE_ON_REPEAT: Final = frozenset({STALLED, "ocr_engine_error"})
#: The reason a page is left with only held regions to read again.
REGIONS_DEFERRED: Final = "ocr_regions_deferred"
#: A failed planned tile is read again as a SPLIT x SPLIT grid: a 15 MP tile
#: becomes sixteen of about 1 MP. A failed sub-tile is read as 2 x 2.
SPLIT: Final = 4
SUB_SPLIT: Final = 2
#: Levels of splitting below a planned tile.
MAX_DEPTH: Final = 2
#: The depth recorded for a held region (`PageProgress.pending`): never split again.
HELD_DEPTH: Final = MAX_DEPTH + 1
#: No sub-tile core narrower or shorter than this (a line or two of text at 300 dpi).
MIN_SIDE: Final = 256
#: A sub-tile's timeout: `TIMEOUT_SLACK` times its planned tile's per-pixel
#: allowance, at least `1/TIMEOUT_FLOOR_SHARE` of the OCR timeout (engine start-up
#: and dense regions dominate small tiles), at most the OCR timeout.
TIMEOUT_SLACK: Final = 2
TIMEOUT_FLOOR_SHARE: Final = 3


class PageUnfinishedError(Exception):
    """A page's next recognition may not start: the page is not settled, nothing is lost.

    `progress` is what the page has read so far and what is still queued (`None`
    when nothing was read yet); `reason` is `ocr_engine_unavailable` when the
    engine went away, `ocr_regions_deferred` when only held regions are left
    (`SETTLE_ON_REPEAT`), else `None` (out of pass time or child window). The window
    stops there, keeps the pages it settled, and a later window resumes this one.
    """

    def __init__(self, progress: PageProgress | None = None, reason: str | None = None) -> None:
        super().__init__(reason or "page_unfinished")
        self.progress = progress
        self.reason = reason


def recognition_gate(
    deadline: float | None,
    hard_deadline: float | None,
    limits: ExtractionLimits,
    clock: Callable[[], float],
) -> Callable[[int], bool] | None:
    """The gate asked before each recognition of a page (`recognize_raster`'s `may_start`).

    A recognition starts only before the pass `deadline` (so a pass overruns it
    by at most one OCR timeout) and while `remaining` recognitions could still
    start before the child's `hard_deadline` (`ocr_may_start`; `recognize_raster`
    asks for one at a time, since a page now resumes where it stopped).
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
    """A raster's text, the area no recognition could read, and what happened."""

    page: OcrPage
    lost_pixels: int = 0
    events: tuple[tuple[str, int], ...] = ()


@dataclass(slots=True)
class PageRecovery:
    """One page attempt's OCR bounds and what it spent (`page_recovery`)."""

    #: The OCR timeout (`ocr_seconds`); 0 in process (no timeouts).
    timeout: float
    #: Spends OCR allowance units, returning those spent (never waits).
    charge: Callable[[int], int] | None = None
    unit_pixels: int = 16_000_000
    charged: int = 0
    units: int = 0
    #: Units the allowance actually gave (`charge`).
    spent_units: int = 0
    events: Counter[str] = field(default_factory=Counter)

    def spend(self, pixels: int) -> None:
        """Charge `pixels` more read in sub-tiles: one unit per `unit_pixels` begun."""
        self.charged += pixels
        needed = -(-self.charged // self.unit_pixels) - self.units
        if needed > 0:
            self.units += needed
            if self.charge is not None:
                self.spent_units += self.charge(needed)


def page_recovery(
    limits: ExtractionLimits, charge: Callable[[int], int] | None = None
) -> PageRecovery:
    """A page attempt's recovery: the OCR timeout and the allowance its sub-tiles spend."""
    unit = max(1, min(limits.ocr_tile_pixels, limits.max_ocr_pixels))
    return PageRecovery(float(max(0, limits.ocr_seconds)), charge, unit)


def sub_timeout(timeout: float, pixels: int, planned_pixels: int) -> float | None:
    """A sub-tile's OCR timeout: in proportion to its share of its planned tile."""
    if timeout <= 0:
        return None
    share = TIMEOUT_SLACK * timeout * pixels / max(1, planned_pixels)
    return min(timeout, max(timeout / TIMEOUT_FLOOR_SHARE, share))


def _whole(columns: int, rows: int) -> Tile:
    return Tile(0, 0, 0, 0, columns, rows, 0, 0, columns, rows)


def _split(core: Tile, parts: int, half: int, columns: int, rows: int) -> list[Tile]:
    """`core` cut into at most `parts x parts` sub-cores of at least `MIN_SIDE`, grown by `half`."""
    width = core.core_right - core.core_left
    height = core.core_bottom - core.core_top
    across = max(1, min(parts, width // MIN_SIDE))
    down = max(1, min(parts, height // MIN_SIDE))
    if across * down == 1:
        return []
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


def whole_tile(columns: int, rows: int) -> Tile:
    """The one region of a raster read at once (a page or image not tiled)."""
    return Tile(0, 0, 0, 0, columns, rows, 0, 0, columns, rows)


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


def _merged(read: Sequence[tuple[tuple[int, ...], Tile, OcrPage]], whole: bool) -> OcrPage:
    """Every region's words in reading order: planned tile by tile, sub-tiles in grid order."""
    if not read:
        return OcrPage("", None)
    if whole and len(read) == 1 and read[0][0] == (0,):
        return read[0][2]  # the whole raster, read at once: the engine's own text
    ordered = sorted(read, key=lambda piece: piece[0])
    return merge_tiles(
        [
            (replace(tile, row=index, column=0), page)
            for index, (_, tile, page) in enumerate(ordered)
        ]
    )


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
    progress: PageProgress | None = None,
    page: int = 1,
) -> RasterText:
    """The raster's text: whole when `tiles` is empty, else tile by tile, merged.

    `may_start(1)` is asked before each recognition; `False` raises
    `PageUnfinishedError` with the page's `PageProgress`. Without `recovery` a
    failed recognition raises `OcrFailedError`, as before WP-PDI-20d; with it a
    `RECOVERABLE` failure is split and its sub-tiles queued (module docstring),
    and `ocr_engine_unavailable` defers the page. `whole_failed` is the code of a
    whole-file recognition that already failed (`images`); `progress` resumes a
    page a previous attempt left unfinished (its `pending` regions, in order).
    """
    planned = list(tiles) or [_whole(columns, rows)]
    for tile in planned:
        if tile.right > columns or tile.bottom > rows:
            raise ValueError("tile_outside_raster")
    events: Counter[str] = recovery.events if recovery is not None else Counter()
    read: list[tuple[tuple[int, ...], Tile, OcrPage]] = []
    lost: list[tuple[tuple[int, ...], Tile]] = []
    queue: deque[tuple[tuple[int, ...], Tile, int]] = deque()
    reads = 0
    held: list[tuple[tuple[int, ...], Tile, int]] = []
    strikes: set[tuple[int, ...]] = set()
    if progress is not None and progress.fresh:
        if progress.page != page:
            raise ValueError("progress_of_another_page")
        events["restarted"] += 1
        reads = progress.reads
        progress = None  # a page a child was stopped on outside a recognition
    if progress is not None:
        if progress.page != page:
            raise ValueError("progress_of_another_page")
        for _, tile, _ in (*progress.read, *progress.pending):
            if tile.right > columns or tile.bottom > rows:
                raise ValueError("tile_outside_raster")
        read.extend(progress.read)
        lost.extend(progress.lost)
        queue.extend(progress.pending)
        reads = progress.reads
        strikes.update(progress.strikes)
        events["resumed"] += 1
    else:
        queue.extend(((index,), tile, 0) for index, tile in enumerate(planned))
    half = overlap // 2

    def state(stalled: tuple[int, ...] | None = None, extra: int = 0) -> PageProgress:
        return PageProgress(
            page,
            tuple(read),
            (*queue, *held),
            tuple(lost),
            reads + extra,
            stalled,
            None,
            tuple(sorted(strikes)),
        )

    def fail(path: tuple[int, ...], tile: Tile, depth: int, code: str) -> None:
        events[f"failed_{code}"] += 1
        parts = SPLIT if depth == 0 else SUB_SPLIT
        subs = _split(tile, parts, half, columns, rows) if depth < MAX_DEPTH else []
        if subs:
            events["split"] += 1
            queue.extend(((*path, index), sub, depth + 1) for index, sub in enumerate(subs))
            return
        if code in SETTLE_AT_ONCE or (code in SETTLE_ON_REPEAT and path in strikes):
            lost.append((path, tile))
            events["region_lost"] += 1
            events["lost_depth" if depth >= MAX_DEPTH else "lost_size"] += 1
            return
        # Not (yet) shown unreadable: held for a later child, never lost.
        if code in SETTLE_ON_REPEAT:
            strikes.add(path)
        held.append((path, tile, HELD_DEPTH))
        events["region_held"] += 1

    if whole_failed is not None and progress is None:
        if recovery is None or tiles:
            raise ValueError("whole_failed_needs_recovery")
        path, tile, depth = queue.popleft()
        reads += 1
        fail(path, tile, depth, whole_failed)
    if progress is not None and progress.stalled is not None:
        # The child was stopped in this region (its journal): split, never re-read
        # whole; it was counted as read when journalled.
        if not queue or queue[0][0] != progress.stalled:
            raise ValueError("stalled_region_not_next")
        path, tile, depth = queue.popleft()
        fail(path, tile, depth, progress.cause or STALLED)
    while queue:
        path, tile, depth = queue[0]
        if may_start is not None and not may_start(1):
            events["deferred"] += 1
            raise PageUnfinishedError(state())
        timeout = None
        # A held region is read again with the engine's own full timeout.
        if depth and recovery is not None and depth != HELD_DEPTH:
            timeout = sub_timeout(
                recovery.timeout, _core_pixels(tile), _core_pixels(planned[path[0]])
            )
            recovery.spend(tile.pixels)
        heartbeat.before(state(path, 1))
        try:
            found = _attempt(columns, pixels, tile, ocr, scratch, timeout)
        except OcrFailedError as error:
            heartbeat.after()
            if recovery is None:
                raise
            if error.code not in RECOVERABLE:
                events[f"failed_{error.code}"] += 1
                events["deferred"] += 1
                raise PageUnfinishedError(state(), error.code) from None
            queue.popleft()
            reads += 1
            fail(path, tile, depth, error.code)
            continue
        heartbeat.after()
        queue.popleft()
        reads += 1
        read.append((path, tile, found))
        if depth:
            events["subtile_read"] += 1
    if held:
        events["deferred"] += 1
        raise PageUnfinishedError(state(), REGIONS_DEFERRED)
    lost_pixels = sum(_core_pixels(tile) for _, tile in lost)
    if lost_pixels:
        events["region_lost_pixels"] += lost_pixels
        events["page_pixels"] += columns * rows
    return RasterText(_merged(read, not tiles), lost_pixels, tuple(sorted(events.items())))
