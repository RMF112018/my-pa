"""Image OCR: PNG, JPEG and (multi-page) TIFF through the OCR port (WP-PDI-10).

The format is read from the magic bytes and each page's pixel size from its
header (PNG `IHDR`, JPEG `SOFn`, TIFF IFD chain, bounded and loop-checked)
with the standard library only; nothing is decoded here. A page up to
`max_ocr_pixels` is recognised from the file itself; a larger one is wrapped
and rendered by pdfium (`image_raster`) and recognised in tiles (WP-PDI-20).

WP-PDI-20b. A page over `max_page_pixels` is no longer a gap: as a PDF page
is, it is rendered scaled down to just under the cap, aspect ratio kept
(`image_scale`). pdfium renders the wrapped image straight at the reduced size,
so the full-size raster never exists in memory, and with its image smoothing
(area averaging when it shrinks an image) a one-pixel line of a bilevel drawing
scan survives as a gray line instead of vanishing between samples, as it would
under nearest-neighbour sampling. A page whose render would need more than
`image_raster.MAX_RENDER_BYTES` (`render_cost`: the decode of its largest image
XObject, the wrapper's copies of its data and the output raster) is refused
before its data is read.

WP-PDI-20c. A page in a layout the wrapper does not carry (alpha or extra
samples, CCITT Group 3, tiles, 16-bit, CMYK, ...) is decoded by Pillow instead
(`image_pillow`), when its estimated decode (`pillow_cost`) fits the same
budget, and tiled as any other. Only a page neither can decode (a layout Pillow
refuses too, a raster pdfium refuses, a cost over the budget, a degenerate size
or one that cannot be fitted under the cap) is a gap, `image_undecodable`, which
replaced `image_unrenderable` (now legacy-resumable, so every page recorded with
it is tried once more by this revision).

WP-PDI-20d corrective 5: a limit never settles a page of a window. A page over
the decode budget (the wrapper's or Pillow's `cost`) is held (`held_memory`)
and decoded again in an elevated child with the budget lifted (`render_bytes`:
`MY_PA_PDI_EXTRACTION_ELEVATED_RENDER_MB`, `0` for none, the cgroup bounding
it); only a decode error that is not about the budget is settled
`image_undecodable` (WP-PDI-20e: a page over an elevated cap set above `0` is
held again, `image_over_budget_elevated_held`, never settled). A page no OCR
plan fits is held (`held_plan`).
Locators: `image` for a single image, `image page N` for a TIFF page.
"""

from __future__ import annotations

import math
import struct
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Final

from my_pa.domain.project_documents.extraction import (
    HELD_MEMORY,
    HELD_PLAN,
    IMAGE_UNDECODABLE,
    OCR_METHOD,
    OCR_REGION_FAILED,
    PAGES_PENDING,
    PENDING,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    PageProgress,
    PassAllowance,
    Tile,
    UnitCollector,
    ocr_cost,
    ocr_plan,
    page_ranges,
    partial_reason,
    reduced_ocr_method,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.image_pillow import PillowRefusal, pillow_gray
from my_pa.infrastructure.document_extraction.image_raster import (
    MAX_RENDER_BYTES,
    render_cost,
    render_image,
    wrap_outcome,
)
from my_pa.infrastructure.document_extraction.raster import (
    RECOVERABLE,
    PageRecovery,
    PageUnfinishedError,
    RasterText,
    page_recovery,
    recognition_gate,
    recognize_raster,
    whole_tile,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError

__all__ = ["extract_image", "image_pages", "image_plan", "image_scale"]

_SOF: Final = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}


class _NotAnImageError(ValueError):
    pass


def _png(handle: BinaryIO) -> list[tuple[int, int]]:
    handle.seek(8)
    header = handle.read(25)
    if len(header) < 25 or header[4:8] != b"IHDR":
        raise _NotAnImageError
    width, height = struct.unpack(">II", header[8:16])
    return [(width, height)]


def _jpeg(handle: BinaryIO) -> list[tuple[int, int]]:
    handle.seek(2)
    for _ in range(10_000):
        marker = handle.read(2)
        if len(marker) < 2 or marker[0] != 0xFF:
            raise _NotAnImageError
        kind = marker[1]
        if kind == 0xFF:
            handle.seek(-1, 1)
            continue
        if kind in (0x01, *range(0xD0, 0xD8)):
            continue
        length_bytes = handle.read(2)
        if len(length_bytes) < 2:
            raise _NotAnImageError
        (length,) = struct.unpack(">H", length_bytes)
        if kind in _SOF:
            data = handle.read(5)
            if len(data) < 5:
                raise _NotAnImageError
            height, width = struct.unpack(">HH", data[1:5])
            return [(width, height)]
        if length < 2:
            raise _NotAnImageError
        handle.seek(length - 2, 1)
    raise _NotAnImageError


def _tiff(handle: BinaryIO, order: str) -> list[tuple[int, int]]:
    handle.seek(4)
    (offset,) = struct.unpack(f"{order}I", handle.read(4))
    pages: list[tuple[int, int]] = []
    visited: set[int] = set()
    # Every page (WP-PDI-20e: no page count cap; a TIFF of more pages than a pass
    # reads is paced in windows). The walk ends at the last directory, and a
    # directory seen twice (a loop) refuses the file.
    while offset:
        if offset in visited:
            raise _NotAnImageError
        visited.add(offset)
        handle.seek(offset)
        count_bytes = handle.read(2)
        if len(count_bytes) < 2:
            raise _NotAnImageError
        (count,) = struct.unpack(f"{order}H", count_bytes)
        width = height = 0
        for _ in range(count):
            entry = handle.read(12)
            if len(entry) < 12:
                raise _NotAnImageError
            tag, kind = struct.unpack(f"{order}HH", entry[:4])
            if tag in (256, 257):
                value = (
                    struct.unpack(f"{order}H", entry[8:10])[0]
                    if kind == 3
                    else struct.unpack(f"{order}I", entry[8:12])[0]
                )
                if tag == 256:
                    width = value
                else:
                    height = value
        pages.append((width, height))
        next_bytes = handle.read(4)
        if len(next_bytes) < 4:
            break
        (offset,) = struct.unpack(f"{order}I", next_bytes)
    if not pages:
        raise _NotAnImageError
    return pages


def image_pages(path: Path) -> tuple[str, list[tuple[int, int]]] | None:
    """`(format, [(width, height) per page])`, or `None` when not a PNG, JPEG or TIFF."""
    try:
        with path.open("rb") as handle:
            head = handle.read(8)
            if head.startswith(b"\x89PNG\r\n\x1a\n"):
                return "png", _png(handle)
            if head.startswith(b"\xff\xd8\xff"):
                return "jpeg", _jpeg(handle)
            if head.startswith(b"II*\x00"):
                return "tiff", _tiff(handle, "<")
            if head.startswith(b"MM\x00*"):
                return "tiff", _tiff(handle, ">")
    except (_NotAnImageError, struct.error, OSError):
        return None
    return None


class _UndecodableError(ValueError):
    """The page cannot be decoded for recognition (`image_undecodable`)."""


class _OverBudgetError(_UndecodableError):
    """The page's decode would exceed the budget: held, then retried elevated (corrective 5)."""


class _UnplannedError(_UndecodableError):
    """No OCR plan fits the decoded raster: held (`held_plan`, corrective 5)."""


#: An elevated decode's budget when none is set (`render_bytes == 0`): the cgroup
#: bounds it.
NO_RENDER_CAP: Final = 1 << 50


def _budget(render_bytes: int | None) -> int:
    if render_bytes is None:
        return MAX_RENDER_BYTES
    return render_bytes or NO_RENDER_CAP


def image_scale(width: int, height: int, limits: ExtractionLimits) -> float | None:
    """The factor a `width x height` image is rendered at: 1, just under `max_page_pixels`,
    or `None` when no factor tried fits it (`image_undecodable`).

    The same fit as a PDF page's (`pdf.page_plan`): both sides scaled by one
    factor, so the aspect ratio is kept, with a 0.1% margin for rounding,
    narrowed further (bounded) until the rounded-up raster fits.
    """
    pixels = width * height
    if pixels <= limits.max_page_pixels:
        return 1.0
    scale = math.sqrt(limits.max_page_pixels / pixels) * 0.999
    for _ in range(64):
        columns, rows = _scaled(width, height, scale)
        if columns * rows <= limits.max_page_pixels:
            return scale
        scale *= 0.99
    return None


def image_plan(
    width: int, height: int, limits: ExtractionLimits
) -> tuple[float, tuple[Tile, ...]] | None:
    """`(scale, tiles)` for OCR of one image page, or `None` (`image_undecodable`).

    `scale` is `image_scale`; the tiles are planned on the scaled raster
    (`ocr_plan`), `()` meaning whole. At scale 1 with no tiles the file itself
    is recognised; otherwise the page is rendered.
    """
    if width < 1 or height < 1:
        return None
    scale = image_scale(width, height, limits)
    if scale is None:
        return None
    columns, rows = _scaled(width, height, scale)
    tiles = ocr_plan(columns, rows, limits)
    return None if tiles is None else (scale, tiles)


def _scaled(width: int, height: int, scale: float) -> tuple[int, int]:
    if scale == 1.0:
        return width, height
    return max(1, math.ceil(width * scale)), max(1, math.ceil(height * scale))


def _recognize(
    path: Path,
    kind: str,
    number: int,
    size: tuple[int, int],
    plan: tuple[float, tuple[Tile, ...]],
    limits: ExtractionLimits,
    ocr: OcrEngine,
    scratch: ProtectedScratch | None,
    may_start: Callable[[int], bool] | None = None,
    recovery: PageRecovery | None = None,
    progress: PageProgress | None = None,
    *,
    budget: int | None = None,
) -> RasterText:
    """Page `number` (1-based): the file itself when whole, else wrapped, rendered, tiled.

    `budget` bounds the decode (`render_cost`, `pillow_cost`): a page over it is
    `_OverBudgetError`; a raster no OCR plan fits, `_UnplannedError`.

    A whole file whose recognition fails recoverably is decoded and re-read in
    sub-tiles (`raster.recognize_raster`, WP-PDI-20d) when a scratch is there;
    `progress` resumes a page left unfinished (the file itself is not read again).
    """
    scale, tiles = plan
    whole_failed: str | None = None
    if scale == 1.0 and not tiles and (progress is None or progress.fresh):
        if may_start is not None and not may_start(1):
            raise PageUnfinishedError
        # Journalled as the page's one region (`heartbeat`): a child stopped in it
        # resumes the page in sub-tiles from a decoded raster.
        whole = ((0,), whole_tile(*size), 0)
        heartbeat.before(PageProgress(number, (), (whole,), (), 1, (0,)))
        try:
            page = ocr.recognize(path, page=number - 1 if kind == "tiff" else None)
        except OcrFailedError as error:
            heartbeat.after()
            if recovery is None:
                raise
            if error.code not in RECOVERABLE:
                recovery.events[f"failed_{error.code}"] += 1
                raise PageUnfinishedError(None, error.code) from None
            if scratch is None:
                raise
            whole_failed = error.code
        else:
            heartbeat.after()
            return RasterText(page)
    if scratch is None:
        raise _UndecodableError
    # The output raster's share of the budget first; the wrapper refuses before
    # it reads any data when the decode and its copies would not fit the rest.
    target = _scaled(*size, scale)
    output = render_cost(0, 0, math.prod(target))
    heartbeat.beat()  # a decode beats before and after (`heartbeat.WORK`)
    if budget is None:
        budget = MAX_RENDER_BYTES
    wrapped = wrap_outcome(path, kind, number - 1, budget=budget - output)
    if wrapped == "cost":
        raise _OverBudgetError
    if wrapped == "layout":
        # A layout pdfium is not handed (alpha, Group 3, tiles, 16-bit, CMYK):
        # Pillow decodes it when its own estimate fits the same budget.
        try:
            columns, rows, pixels = pillow_gray(
                path, kind, number - 1 if kind == "tiff" else 0, size, target, budget
            )
        except PillowRefusal as refusal:
            if refusal.reason == "cost":
                raise _OverBudgetError from None
            raise _UndecodableError from None
    else:
        try:
            columns, rows, pixels = render_image(wrapped.document, *size, scale=scale)
        except ValueError:
            raise _UndecodableError from None
    heartbeat.beat()
    heartbeat.measure()  # the decode's peak, journalled (corrective 4)
    if scale == 1.0:
        if (columns, rows) != size:
            raise _UndecodableError
    else:
        # Scaled: pdfium rounds the raster's size; re-planned on it (same grid in practice).
        replanned = ocr_plan(columns, rows, limits)
        if replanned is None:
            raise _UnplannedError
        tiles = replanned
    return recognize_raster(
        columns,
        rows,
        pixels,
        tiles,
        ocr,
        scratch,
        may_start,
        recovery=recovery,
        overlap=limits.ocr_tile_overlap,
        whole_failed=whole_failed,
        progress=progress,
        page=number,
    )


def _recovery(limits: ExtractionLimits, allowance: PassAllowance) -> PageRecovery:
    """A page attempt's sub-tile recovery (`raster.page_recovery`), charged to `allowance`."""
    return page_recovery(limits, allowance.spend_ocr)


def extract_image(
    path: Path,
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    deadline: float | None = None,
    scratch: ProtectedScratch | None = None,
    window: tuple[int, int] | None = None,
    hard_deadline: float | None = None,
    progress: PageProgress | None = None,
    *,
    render_bytes: int | None = None,
) -> ExtractionResult:
    """One captured image, OCR'd page by page (module docstring).

    `render_bytes`: an elevated extraction's decode budget (`0`: none); `None`
    is the normal budget, over which a window's page is held (corrective 5).
    """
    found = image_pages(path)
    if found is None:
        return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    kind, pages = found
    if not ocr.available:
        return ExtractionResult(
            JobStatus.DEFERRED, "ocr_engine_unavailable", total_units=len(pages), retry=True
        )
    if window is not None:
        return _extract_window(
            path,
            kind,
            pages,
            window,
            limits,
            allowance,
            ocr,
            deadline,
            scratch,
            hard_deadline,
            progress,
            render_bytes,
        )
    plans = [image_plan(width, height, limits) for width, height in pages]
    costs = [1 if plan is None else ocr_cost(plan[1], limits) for plan in plans]
    units = allowance.grant_ocr_pages(sum(costs), limits.max_document_ocr_pages)
    granted, spent = 0, 0
    while granted < len(pages) and spent + costs[granted] <= units:
        spent += costs[granted]
        granted += 1
    collector = UnitCollector(limits)
    gaps: list[str] = []
    if granted < len(pages):
        # WP-PDI-20e: `pending`, never a limit gap (the service reads in windows).
        gaps.append(f"pages {page_ranges(range(granted + 1, len(pages) + 1))}: {PENDING}")
    undecodable: list[int] = []
    failed: list[int] = []
    late: list[int] = []
    absent: list[int] = []
    events: Counter[str] = Counter()
    done = used = 0
    for number, size in enumerate(pages[:granted], start=1):
        if deadline is not None and time.monotonic() >= deadline:
            late = list(range(number, granted + 1))
            break
        plan = plans[number - 1]
        if plan is None:
            undecodable.append(number)
            continue
        used += costs[number - 1]
        recovery = _recovery(limits, allowance)
        try:
            read = _recognize(path, kind, number, size, plan, limits, ocr, scratch, None, recovery)
        except _UndecodableError:
            undecodable.append(number)
            continue
        except (OcrFailedError, PageUnfinishedError):
            # The engine went away (`ocr_engine_unavailable`): retried once it is back.
            # (In process nothing else leaves a page unfinished: no gate is asked.)
            absent = list(range(number, granted + 1))
            used -= costs[number - 1]
            break
        finally:
            events.update(recovery.events)
        if not read.page.text.strip() and read.lost_pixels:
            failed.append(number)
            continue
        locator = f"image page {number}" if kind == "tiff" else "image"
        if not collector.add(locator, read.page.text, OCR_METHOD, read.page.confidence):
            break
        done += 1
        if read.lost_pixels:
            failed.append(number)
    allowance.refund_ocr_pages(units - used)
    if undecodable:
        gaps.append(f"pages {page_ranges(undecodable)}: {IMAGE_UNDECODABLE}")
    if failed:
        gaps.append(f"pages {page_ranges(failed)}: {OCR_REGION_FAILED}")
    if late:
        gaps.append(f"pages {page_ranges(late)}: pass_deadline")
    if absent:
        gaps.append(f"pages {page_ranges(absent)}: ocr_engine_unavailable")
    paced = collector.more or granted < len(pages)
    partial = bool(gaps) or paced
    retried = (
        "pass_deadline"
        if late
        else "ocr_engine_unavailable"
        if absent
        else PAGES_PENDING
        if paced
        else None
    )
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason=retried or partial_reason(gaps),
        retry=retried is not None,
        units=tuple(collector.units),
        total_units=len(pages),
        inspected_units=done,
        gaps=tuple(gaps),
        ocr_pages=done,
        ocr_events=tuple(sorted(events.items())),
    )


def _extract_window(
    path: Path,
    kind: str,
    pages: list[tuple[int, int]],
    window: tuple[int, int],
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    deadline: float | None,
    scratch: ProtectedScratch | None,
    hard_deadline: float | None = None,
    progress: PageProgress | None = None,
    render_bytes: int | None = None,
) -> ExtractionResult:
    """Pages `window` in order, stopping where a later pass must go on (as for a PDF).

    Corrective 5: a page over the normal decode budget, or one no OCR plan fits,
    stops the window as a hold (`held_memory`, `held_plan`), never a gap; in an
    elevated extraction a page over its cap (`render_bytes` > 0) is held too
    (WP-PDI-20e), and only one over no cap at all (`0`) is `image_undecodable`.

    Only settled pages are counted, and a page's recognitions are gated and
    bounded as `pdf._extract_window` describes; a page left unfinished is
    returned as `progress` and resumed from it (`raster`).
    """
    total = len(pages)
    heartbeat.total(total, allowance)
    first = max(1, window[0])
    last = min(window[1], total)
    collector = UnitCollector(limits, gate=False)  # pages never cut (WP-PDI-20e)
    undecodable: list[int] = []
    failed: list[int] = []
    done = first - 1
    recognised = 0
    stopped: str | None = None
    unfinished_page: PageProgress | None = None
    events: Counter[str] = Counter()
    may_start = recognition_gate(deadline, hard_deadline, limits, lambda: time.monotonic())
    for number in range(first, last + 1):
        if collector.full:
            break  # the pass's share is read (WP-PDI-20e): a later pass reads on
        heartbeat.stage(number)
        size = pages[number - 1]
        plan = image_plan(*size, limits)
        if plan is None:
            if size[0] < 1 or size[1] < 1:
                undecodable.append(number)  # a degenerate size: no budget makes it readable
                done = number
                continue
            events["image_plan_held"] += 1
            stopped, unfinished_page = HELD_PLAN, PageProgress(page=number)
            break
        # WP-PDI-20d corrective: never a limit gap (`pdf._extract_window`).
        cost = min(ocr_cost(plan[1], limits), max(1, limits.max_document_ocr_pages))
        if deadline is not None and time.monotonic() >= deadline:
            break
        resumed = progress if progress is not None and progress.page == number else None
        charge = 1 if resumed is not None and not resumed.fresh else cost
        if not allowance.take_ocr(charge):
            break
        recovery = _recovery(limits, allowance)
        try:
            read = _recognize(
                path,
                kind,
                number,
                size,
                plan,
                limits,
                ocr,
                scratch,
                may_start,
                recovery,
                resumed,
                budget=_budget(render_bytes),
            )
        except PageUnfinishedError as unfinished:
            left = unfinished.progress or resumed
            if left is None or left.reads == (resumed.reads if resumed is not None else 0):
                allowance.refund_ocr_pages(charge)  # nothing read in this attempt
            unfinished_page = left
            stopped = unfinished.reason
            break
        except _OverBudgetError:
            if render_bytes == 0:
                # No cap at all (`NO_RENDER_CAP`, 2**50 bytes): no real image costs
                # that, so this is what the file claims, not a budget: undecodable.
                events["image_over_budget_elevated_settled"] += 1
                undecodable.append(number)
                done = number
                continue
            allowance.refund_ocr_pages(charge)
            if render_bytes is not None:
                # Over an operator's elevated cap (`ELEVATED_RENDER_MB` > 0,
                # WP-PDI-20e): held for memory, never settled; it waits (backoff)
                # for the cap to be raised.
                events["image_over_budget_elevated_held"] += 1
            else:
                events["image_over_budget_held"] += 1
            stopped, unfinished_page = HELD_MEMORY, resumed or PageProgress(page=number)
            break
        except _UnplannedError:
            allowance.refund_ocr_pages(charge)
            events["image_plan_held"] += 1
            stopped, unfinished_page = HELD_PLAN, resumed or PageProgress(page=number)
            break
        except _UndecodableError:
            undecodable.append(number)
            done = number
            continue
        finally:
            events.update(recovery.events)
        if not read.page.text.strip() and read.lost_pixels:
            failed.append(number)
            done = number
            continue
        locator = f"image page {number}" if kind == "tiff" else "image"
        method = OCR_METHOD
        if plan[0] < 1.0:
            method = reduced_ocr_method(percent=max(1, math.floor(plan[0] * 100)))
            events["page_ocr_reduced_scale"] += 1
        collector.add(locator, read.page.text, method, read.page.confidence)
        if read.lost_pixels:
            failed.append(number)
        recognised += 1
        done = number
    gaps = [
        f"pages {page_ranges(numbers)}: {code}"
        for numbers, code in (
            (undecodable, IMAGE_UNDECODABLE),
            (failed, OCR_REGION_FAILED),
        )
        if numbers
    ]
    partial = bool(gaps) or done < last or stopped is not None
    reason = stopped
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason=reason or partial_reason(gaps),
        units=tuple(collector.units),
        total_units=total,
        inspected_units=recognised,
        gaps=tuple(gaps),
        ocr_pages=recognised,
        retry=stopped is not None,
        done_through=done,
        ocr_events=tuple(sorted(events.items())),
        progress=unfinished_page,
    )
