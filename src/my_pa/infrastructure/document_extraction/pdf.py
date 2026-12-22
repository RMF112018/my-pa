"""PDF text-layer extraction and page OCR with pdfium (WP-PDI-10, PLAT-21).

`extract_pdf` opens one captured PDF with `pypdfium2` (never rendering forms,
never running JavaScript: pdfium is not given a form environment), reads each
page's text layer with a `page N` locator, and sends each
page with fewer than `min_page_text_chars` visible characters to OCR: the page
is rendered grayscale at `ocr_dpi`, scaled down to stay within
`max_ocr_pixels`, written as a PGM to private scratch and recognised by the OCR
port. Without an OCR engine those pages are gaps and the document is `partial`
(`ocr_engine_unavailable`, retried once an engine exists); pages beyond the
per-document caps are gaps (`page_limit`, `ocr_page_limit`).

WP-PDI-20. A page over `max_ocr_pixels` at `ocr_dpi` is no longer scaled down to
fit: it is rendered at `ocr_dpi` (or, above `max_page_pixels`, scaled down to
that) and recognised in overlapping tiles (`raster.recognize_raster`), each
tile one unit of the OCR allowance (`ocr_cost`). Given a page `window`, the
extractor works the window's pages strictly in order and reports the last one
settled (`done_through`): it never waits on the pass budget (it takes what is
left) and stops, rather than recording a gap, at the pass deadline, at the end
of the OCR allowance, or (`ocr_engine_unavailable`) at a page that needs an
absent engine. Only settled gaps (`ocr_region_failed`, `page_render_failed`,
...) are reported for a window; the application checkpoints the settled range
and resumes after it.

WP-PDI-20d. A page whose recognition (whole or a tile) fails is re-read in
sub-tiles (`raster` module docstring); a region that still fails leaves the
rest of the page's text kept and a settled `ocr_region_failed` gap, and a page
pdfium cannot render or plan a settled `page_render_failed` gap. Neither is
`ocr_failed` any more. What recovery did is reported in `ocr_events`.

WP-PDI-20d corrective 5: a page no tile grid fits (`plan_tiles` already tries
strips along the long axis: one column, or one row, of up to `MAX_TILES`; an
extreme aspect ratio can need more) is planned again at a reduced scale, down
to `MIN_LEGIBLE_DPI` (`page_plan_reduced_scale`); a page no plan fits even then
is held (`held_plan`, a visible gap), never settled.

WP-PDI-22. An encrypted PDF is opened as pdfium opens it: with the empty user
password first (a PDF restricted only by an owner password is readable as is),
then with each of the owner's candidate passwords; pdfium decrypts in memory,
so no plain copy is written. Every unit of a document that was encrypted
carries `..._decrypted` as its method (`decrypted_method`). With no candidate
that opens it the document is `deferred` (`password_required`), never final; a
security handler pdfium does not implement is `unsupported`
(`unsupported_encryption`). No password is logged or kept beyond the open.

WP-PDI-26. With `limits.schedule_tables` on, a text-layer page's ruled vector
schedules (`schedules`) follow its page unit, one unit per schedule row
(`schedule K row R page N`, method `SCHEDULE_METHOD`); the page unit is
unchanged. A page the schedule reader cannot assess keeps its text
(`schedule_page_failed` in `ocr_events`). OCR'd pages get no schedule units.
"""

from __future__ import annotations

import math
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    HELD_PLAN,
    OCR_METHOD,
    OCR_REGION_FAILED,
    PAGE_RENDER_FAILED,
    PAGES_PENDING,
    PASSWORD_REQUIRED,
    PENDING,
    UNSUPPORTED_ENCRYPTION,
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    PageProgress,
    PassAllowance,
    Tile,
    UnitCollector,
    decrypted_method,
    ocr_cost,
    ocr_plan,
    page_ranges,
    partial_reason,
    pending_pages,
    reduced_ocr_method,
    unit_page,
)
from my_pa.infrastructure.document_extraction import heartbeat, schedules
from my_pa.infrastructure.document_extraction.raster import (
    PageRecovery,
    PageUnfinishedError,
    RasterText,
    page_recovery,
    pgm,
    recognition_gate,
    recognize_raster,
    render_gray,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError

__all__ = [
    "ENGINE_VERSION",
    "MIN_LEGIBLE_DPI",
    "extract_pdf",
    "has_pdf_magic",
    "page_plan",
    "render_pgm",
]

ENGINE_VERSION: Final = (
    f"pypdfium2 {pdfium.version.PYPDFIUM_INFO}; pdfium {pdfium.version.PDFIUM_INFO}"
)
#: The owner's candidate passwords, read only when a PDF needs one (WP-PDI-22).
Passwords = Callable[[], Sequence[str]]
_PRIMER: Final = b"%PDF-"
_METHOD: Final = EXTRACTORS["pdf"].method
#: Tesseract's least credible resolution (`kMinCredibleResolution`, 70 dpi): a page
#: is never planned for OCR below it (corrective 5).
MIN_LEGIBLE_DPI: Final = 70
#: Each step of a reduced-scale plan (corrective 5).
_REDUCE_STEP: Final = 0.9


def has_pdf_magic(path: Path) -> bool:
    with path.open("rb") as handle:
        head = handle.read(1024)
    return 0 <= head.find(b"%PDF-") < 1024


def _prime_last_error() -> None:
    """Reset pdfium's process-global last error (see `infrastructure/schedule/pdf.py`)."""
    try:
        primer = pdfium.PdfDocument(_PRIMER)
    except pdfium.PdfiumError:
        return
    primer.close()


def _schedule_units(
    document: Any,  # noqa: ANN401 - a pdfium document
    index: int,
    events: Counter[str],
) -> list[tuple[str, str]]:
    """Page `index`'s schedule rows as `(locator, text)` (WP-PDI-26); `[]` if unreadable."""
    page = document[index]
    try:
        textpage = page.get_textpage()
        try:
            found = schedules.page_schedules(page.raw, textpage.raw, events)
        finally:
            textpage.close()
    except (ValueError, ArithmeticError, IndexError, pdfium.PdfiumError):
        events["schedule_page_failed"] += 1
        return []
    finally:
        page.close()
    return schedules.schedule_units(index + 1, found)


def _page_text(document: Any, index: int) -> str:  # noqa: ANN401 - a pdfium document
    page = document[index]
    try:
        textpage = page.get_textpage()
        try:
            return str(textpage.get_text_range())
        finally:
            textpage.close()
    finally:
        page.close()


class _UnplannedError(ValueError):
    """No OCR plan fits the page, even at `MIN_LEGIBLE_DPI`: held (`held_plan`)."""


def page_plan(
    document: Any,  # noqa: ANN401 - a pdfium document
    index: int,
    limits: ExtractionLimits,
    events: Counter[str] | None = None,
) -> tuple[float, tuple[Tile, ...]]:
    """`(scale, tiles)` for OCR of page `index`: `()` tiles means whole (`ocr_plan`).

    At `ocr_dpi` when the page fits `max_page_pixels`, else scaled down to it (a
    PDF page is never refused for its size). Corrective 5: when no grid fits
    (`ocr_plan` is `None`), the scale is reduced step by step, never below
    `MIN_LEGIBLE_DPI` (`page_plan_reduced_scale` in `events`); then
    `_UnplannedError` (the page is held, never settled).
    """
    page = document[index]
    try:
        width, height = (float(value) for value in page.get_size())
    finally:
        page.close()
    if width <= 0 or height <= 0:
        raise ValueError("page_size_invalid")
    scale = limits.ocr_dpi / 72.0
    if width * height * scale * scale > limits.max_page_pixels:
        scale = math.sqrt(limits.max_page_pixels / (width * height)) * 0.999
    floor = MIN_LEGIBLE_DPI / 72.0
    while True:
        columns, rows = math.ceil(width * scale), math.ceil(height * scale)
        tiles = ocr_plan(columns, rows, limits)
        if tiles is not None:
            return scale, tiles
        if scale <= floor:
            raise _UnplannedError
        scale = max(floor, scale * _REDUCE_STEP)
        if events is not None:
            events["page_plan_reduced_scale"] += 1


def render_pgm(document: Any, index: int, limits: ExtractionLimits) -> bytes:  # noqa: ANN401
    """Page `index` as an 8-bit grayscale PGM within `max_ocr_pixels` (whole-page OCR)."""
    page = document[index]
    try:
        width, height = (float(value) for value in page.get_size())
        if width <= 0 or height <= 0:
            raise ValueError("page_size_invalid")
        scale = limits.ocr_dpi / 72.0
        if width * height * scale * scale > limits.max_ocr_pixels:
            scale = math.sqrt(limits.max_ocr_pixels / (width * height))
        heartbeat.beat()
        columns, rows, pixels = render_gray(page, scale)
    finally:
        page.close()
        heartbeat.beat()
    heartbeat.measure()  # the render's peak, journalled (corrective 4)
    return pgm(columns, rows, pixels)


def _recognize_page(
    document: Any,  # noqa: ANN401 - a pdfium document
    index: int,
    scale: float,
    tiles: tuple[Tile, ...],
    limits: ExtractionLimits,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    may_start: Callable[[int], bool] | None = None,
    recovery: PageRecovery | None = None,
    progress: PageProgress | None = None,
) -> RasterText:
    """Page `index` rendered and recognised; `_RenderError` when pdfium cannot render or plan.

    Only the render and its plan raise `_RenderError` (a settled
    `page_render_failed`); a failure of the recognition is never counted as one.
    """
    page = document[index]
    heartbeat.beat()  # a render beats before and after (`heartbeat.WORK`)
    try:
        columns, rows, pixels = render_gray(page, scale)
    except (ValueError, pdfium.PdfiumError):
        raise _RenderError from None
    finally:
        page.close()
        heartbeat.beat()
    heartbeat.measure()  # the render's peak, journalled (corrective 4)
    if tiles:
        # Re-planned on the rendered size (pdfium rounds); same grid in practice.
        planned = ocr_plan(columns, rows, limits)
        if planned is None:
            raise _UnplannedError  # held, never settled (corrective 5)
        tiles = planned or tiles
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
        progress=progress,
        page=index + 1,
    )


class _RenderError(Exception):
    """pdfium could not render a page, or its render could not be planned for OCR."""


def _progress_of(progress: PageProgress | None, number: int) -> PageProgress:
    """The page's progress so far when it is the one resumed, else a fresh page."""
    return progress if progress is not None and progress.page == number else PageProgress(number)


def _recovery(limits: ExtractionLimits, allowance: PassAllowance) -> PageRecovery:
    """A page attempt's sub-tile recovery (`raster.page_recovery`), charged to `allowance`."""
    return page_recovery(limits, allowance.spend_ocr)


def extract_pdf(
    path: Path,
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    deadline: float | None = None,
    window: tuple[int, int] | None = None,
    hard_deadline: float | None = None,
    progress: PageProgress | None = None,
    passwords: Passwords | None = None,
) -> ExtractionResult:
    """One captured PDF (module docstring); `deadline` is the pass's, in `time.monotonic`.

    `window` (1-based, inclusive) extracts only those pages, resumably;
    `hard_deadline` is the last moment any recognition may start (the child's
    wall clock less one OCR timeout), checked before every tile. `passwords`
    (WP-PDI-22) are the owner's candidates, read only if the PDF needs one.
    """
    if not has_pdf_magic(path):
        return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    document = _open(path, passwords)
    if isinstance(document, ExtractionResult):
        return document
    try:
        decrypted = int(pdfium_c.FPDF_GetSecurityHandlerRevision(document.raw)) != -1
        result = _extract(
            document, limits, allowance, ocr, scratch, deadline, window, hard_deadline, progress
        )
        if decrypted:
            units = tuple(replace(u, method=decrypted_method(u.method)) for u in result.units)
            result = replace(result, units=units)
        return result
    finally:
        # In a child, closed only after its result is written (`heartbeat.release`):
        # an abort in `FPDF_CloseDocument` must not strike the last page read.
        heartbeat.release(document.close)


def _open(path: Path, passwords: Passwords | None) -> Any | ExtractionResult:  # noqa: ANN401
    """The opened document (WP-PDI-22: through a password when it needs one), or why not.

    pdfium tries the empty user password itself. A wrong password is only the
    next candidate's turn: nothing of it is logged or kept.
    """
    _prime_last_error()
    try:
        return pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError as error:
        code = getattr(error, "err_code", None)
    if code == pdfium_c.FPDF_ERR_SECURITY:
        return ExtractionResult(JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION)
    if code != pdfium_c.FPDF_ERR_PASSWORD:
        return ExtractionResult(JobStatus.FAILED, "malformed")
    for candidate in passwords() if passwords is not None else ():
        heartbeat.beat()  # a key derivation per candidate (`encrypted`)
        _prime_last_error()
        try:
            return pdfium.PdfDocument(str(path), password=candidate)
        except pdfium.PdfiumError as error:
            if getattr(error, "err_code", None) != pdfium_c.FPDF_ERR_PASSWORD:
                return ExtractionResult(JobStatus.FAILED, "malformed")
    return ExtractionResult(JobStatus.DEFERRED, PASSWORD_REQUIRED)


def _extract(
    document: Any,  # noqa: ANN401 - a pdfium document
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    deadline: float | None,
    window: tuple[int, int] | None,
    hard_deadline: float | None,
    progress: PageProgress | None,
) -> ExtractionResult:
    if window is not None:
        return _extract_window(
            document, window, limits, allowance, ocr, scratch, deadline, hard_deadline, progress
        )
    return _extract_whole(document, limits, allowance, ocr, scratch, deadline)


def _visible(text: str) -> int:
    return sum(1 for char in text if not char.isspace())


def _extract_whole(
    document: Any,  # noqa: ANN401 - a pdfium document
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    deadline: float | None,
) -> ExtractionResult:
    """The whole document in one call, gaps for what is not done (before WP-PDI-20)."""
    total = len(document)
    granted = allowance.grant_pages(total, limits.max_document_pages)
    collector = UnitCollector(limits)
    # WP-PDI-20e: what this call does not read is `pending` (never a limit gap).
    # The service never reads a PDF whole (always in windows, `_extract_window`).
    gaps: list[str] = []
    needs_ocr: list[int] = []
    inspected = 0
    events: Counter[str] = Counter()
    for index in range(granted):
        text = _page_text(document, index)
        if _visible(text) >= limits.min_page_text_chars:
            inspected += 1
            if not collector.add(f"page {index + 1}", text, _METHOD):
                break
            if limits.schedule_tables and not all(
                collector.add(locator, row, schedules.SCHEDULE_METHOD)
                for locator, row in _schedule_units(document, index, events)
            ):
                break
        else:
            needs_ocr.append(index)
    if granted < total:
        gaps.append(f"pages {page_ranges(range(granted + 1, total + 1))}: {PENDING}")
    ocr_done, retry, reason = 0, False, None
    if needs_ocr and not collector.full:
        try:
            ocr_done, retry, reason = _ocr_pages(
                document,
                needs_ocr,
                limits,
                allowance,
                ocr,
                scratch,
                collector,
                gaps,
                deadline,
                events,
            )
        except BudgetWaitError:
            # The text pages are not spent: the whole document waits for a later pass.
            allowance.refund_pages(granted)
            raise
        inspected += ocr_done
    elif needs_ocr:
        gaps.append(f"pages {page_ranges(i + 1 for i in needs_ocr)}: {PENDING}")
        collector.more = True
    if collector.more or pending_pages(gaps):
        retry, reason = True, reason or PAGES_PENDING
    partial = bool(gaps) or collector.more
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason=reason or partial_reason(gaps, more=collector.more),
        units=tuple(sorted(collector.units, key=lambda unit: unit_page(unit.locator))),
        total_units=total,
        inspected_units=inspected,
        gaps=tuple(gaps),
        pages=granted,
        ocr_pages=ocr_done,
        retry=retry,
        ocr_events=tuple(sorted(events.items())),
    )


def _ocr_pages(
    document: Any,  # noqa: ANN401 - a pdfium document
    pages: list[int],
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    collector: UnitCollector,
    gaps: list[str],
    deadline: float | None = None,
    events: Counter[str] | None = None,
) -> tuple[int, bool, str | None]:
    """OCR the pages without a text layer; `(pages recognised, retry, reason)`.

    The OCR allowance is granted in units (`ocr_cost`: one per tile).
    """
    numbers = [index + 1 for index in pages]
    if not ocr.available:
        gaps.append(f"pages {page_ranges(numbers)}: ocr_engine_unavailable")
        return 0, True, "ocr_engine_unavailable"
    plans: list[tuple[float, tuple[Tile, ...]] | None] = []
    for index in pages:
        try:
            plans.append(page_plan(document, index, limits))
        except (ValueError, pdfium.PdfiumError):
            plans.append(None)
    costs = [1 if plan is None else ocr_cost(plan[1], limits) for plan in plans]
    units = allowance.grant_ocr_pages(sum(costs), limits.max_document_ocr_pages)
    count, spent = 0, 0
    while count < len(pages) and spent + costs[count] <= units:
        spent += costs[count]
        count += 1
    if count < len(pages):
        gaps.append(f"pages {page_ranges(numbers[count:])}: {PENDING}")  # WP-PDI-20e
    done = 0
    used = 0
    unrendered: list[int] = []
    failed: list[int] = []
    late: list[int] = []
    absent: list[int] = []
    counts: Counter[str] = Counter() if events is None else events
    for position, index in enumerate(pages[:count]):
        if deadline is not None and time.monotonic() >= deadline:
            late = [page + 1 for page in pages[position:count]]
            break
        plan = plans[position]
        used += costs[position]
        if plan is None:
            unrendered.append(index + 1)
            continue
        recovery = _recovery(limits, allowance)
        try:
            read = _recognize_page(document, index, *plan, limits, ocr, scratch, None, recovery)
        except (_RenderError, _UnplannedError):  # whole-document reads (no window) only
            unrendered.append(index + 1)
            continue
        except (OcrFailedError, PageUnfinishedError):
            # The engine went away (`ocr_engine_unavailable`), or regions are held
            # for a retry (`ocr_regions_deferred`): the page is read again later.
            absent = [page + 1 for page in pages[position:count]]
            used -= costs[position]
            break
        finally:
            counts.update(recovery.events)
        if not read.page.text.strip() and read.lost_pixels:
            failed.append(index + 1)
            continue
        if not collector.add(f"page {index + 1}", read.page.text, OCR_METHOD, read.page.confidence):
            break
        done += 1
        if read.lost_pixels:
            failed.append(index + 1)
    allowance.refund_ocr_pages(units - used)
    if unrendered:
        gaps.append(f"pages {page_ranges(unrendered)}: {PAGE_RENDER_FAILED}")
    if failed:
        gaps.append(f"pages {page_ranges(sorted(failed))}: {OCR_REGION_FAILED}")
    if late:
        # Out of pass time: the rest is a retryable gap, picked up by a later pass.
        gaps.append(f"pages {page_ranges(late)}: pass_deadline")
        return done, True, "pass_deadline"
    if absent:
        gaps.append(f"pages {page_ranges(absent)}: ocr_engine_unavailable")
        return done, True, "ocr_engine_unavailable"
    return done, False, None


def _extract_window(
    document: Any,  # noqa: ANN401 - a pdfium document
    window: tuple[int, int],
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    deadline: float | None,
    hard_deadline: float | None = None,
    progress: PageProgress | None = None,
) -> ExtractionResult:
    """Pages `window` in order, stopping (never a gap) where a later pass must go on.

    Only settled pages are counted: a page recognised but refused by the
    document limits is neither inspected nor an OCR page of this window. A page
    starts before the pass `deadline` (as any OCR page), and each of its
    recognitions only before it too (`recognition_gate`: a pass overruns by at
    most one OCR timeout) and while all those left could still start before the
    child's `hard_deadline` (`ocr_may_start`), so a slow tile stops the window
    before the pass runs long or the child is killed; its settled pages are kept.
    WP-PDI-20d corrective: no page is a limit gap any more. A page of more
    recognitions than one child can run is read across children (its progress
    resumed); one costing more OCR than a document may spend in a pass is
    charged that most (`max_document_ocr_pages`) and paced by the gate.
    """
    total = len(document)
    heartbeat.total(total, allowance)
    first = max(1, window[0])
    # WP-PDI-20e: the window is the pass's share (the service bounds it by
    # `max_document_pages`); no page past a cap is left unread.
    last = min(window[1], total)
    granted = allowance.grant_pages_upto(max(0, last - first + 1))
    last = first + granted - 1
    collector = UnitCollector(limits, gate=False)
    unrendered: list[int] = []
    failed: list[int] = []
    events: Counter[str] = Counter()
    inspected = ocr_done = 0
    done = first - 1
    stopped: str | None = None
    unfinished_page: PageProgress | None = None
    for number in range(first, last + 1):
        if collector.full:
            break  # the pass's share is read (WP-PDI-20e): a later pass reads on
        index = number - 1
        heartbeat.stage(number)
        text = _page_text(document, index)
        heartbeat.beat()
        if _visible(text) >= limits.min_page_text_chars:
            collector.add(f"page {number}", text, _METHOD)
            if limits.schedule_tables:
                for locator, row in _schedule_units(document, index, events):
                    collector.add(locator, row, schedules.SCHEDULE_METHOD)
            inspected += 1
            done = number
            continue
        if not ocr.available:
            stopped = "ocr_engine_unavailable"
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            plan = page_plan(document, index, limits, events)
        except _UnplannedError:
            events["page_plan_held"] += 1
            stopped, unfinished_page = HELD_PLAN, _progress_of(progress, number)
            break
        except (ValueError, pdfium.PdfiumError):
            unrendered.append(number)
            done = number
            continue
        cost = min(ocr_cost(plan[1], limits), max(1, limits.max_document_ocr_pages))
        resumed = progress if progress is not None and progress.page == number else None
        charge = 1 if resumed is not None and not resumed.fresh else cost
        if not allowance.take_ocr(charge):
            break
        recovery = _recovery(limits, allowance)
        try:
            read = _recognize_page(
                document,
                index,
                *plan,
                limits,
                ocr,
                scratch,
                recognition_gate(deadline, hard_deadline, limits, lambda: time.monotonic()),
                recovery,
                resumed,
            )
        except PageUnfinishedError as unfinished:
            left = unfinished.progress or resumed
            if left is None or left.reads == (resumed.reads if resumed is not None else 0):
                allowance.refund_ocr_pages(charge)  # nothing read in this attempt
            unfinished_page = left
            stopped = unfinished.reason
            break
        except _UnplannedError:
            allowance.refund_ocr_pages(charge)
            events["page_plan_held"] += 1
            stopped, unfinished_page = HELD_PLAN, _progress_of(progress, number)
            break
        except _RenderError:
            unrendered.append(number)
            done = number
            continue
        finally:
            events.update(recovery.events)
        if not read.page.text.strip() and read.lost_pixels:
            failed.append(number)
            done = number
            continue
        dpi = round(plan[0] * 72)
        method = OCR_METHOD if dpi >= limits.ocr_dpi else reduced_ocr_method(dpi=dpi)
        if method != OCR_METHOD:
            events["page_ocr_reduced_dpi"] += 1
        collector.add(f"page {number}", read.page.text, method, read.page.confidence)
        if read.lost_pixels:
            failed.append(number)
        ocr_done += 1
        inspected += 1
        done = number
    heartbeat.done()  # no page is blamed for a death from here (teardown, result write)
    # Pages granted but not settled are read again by the pass that settles them.
    allowance.refund_pages(last - done)
    gaps = tuple(
        f"pages {page_ranges(pages)}: {code}"
        for pages, code in (
            (unrendered, PAGE_RENDER_FAILED),
            (failed, OCR_REGION_FAILED),
        )
        if pages
    )
    partial = bool(gaps) or done < last or stopped is not None
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason=stopped or partial_reason(gaps),
        units=tuple(collector.units),
        total_units=total,
        inspected_units=inspected,
        gaps=gaps,
        pages=done - first + 1,
        ocr_pages=ocr_done,
        retry=stopped is not None,
        done_through=done,
        ocr_events=tuple(sorted(events.items())),
        progress=unfinished_page,
    )
