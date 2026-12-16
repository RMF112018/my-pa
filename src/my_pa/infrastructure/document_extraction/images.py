"""Image OCR: PNG, JPEG and (multi-page) TIFF through the OCR port (WP-PDI-10).

The format is read from the magic bytes and each page's pixel size from its
header (PNG `IHDR`, JPEG `SOFn`, TIFF IFD chain, bounded and loop-checked)
with the standard library only; nothing is decoded here. An image page over
`max_ocr_pixels` is a gap (`image_too_large`), never down-sampled by guess.
Locators: `image` for a single image, `image page N` for a TIFF page.
"""

from __future__ import annotations

import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Final

from my_pa.domain.project_documents.extraction import (
    OCR_METHOD,
    OCR_TILE_LIMIT,
    OCR_TIME_LIMIT,
    PAGE_TOO_LARGE,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    OcrPage,
    PassAllowance,
    Tile,
    UnitCollector,
    ocr_cost,
    ocr_fits_child,
    ocr_may_start,
    ocr_plan,
    page_ranges,
    partial_reason,
)
from my_pa.infrastructure.document_extraction.image_raster import image_pdf, render_image
from my_pa.infrastructure.document_extraction.raster import PageUnfinishedError, recognize_raster
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError

__all__ = ["extract_image", "image_pages"]

MAX_TIFF_PAGES: Final = 2048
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
    while offset and len(pages) < MAX_TIFF_PAGES:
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


class _TooLargeError(ValueError):
    """The page cannot be recognised at its size (`page_too_large`)."""


def _recognize(
    path: Path,
    kind: str,
    number: int,
    size: tuple[int, int],
    tiles: tuple[Tile, ...],
    ocr: OcrEngine,
    scratch: ProtectedScratch | None,
    may_start: Callable[[int], bool] | None = None,
) -> OcrPage:
    """Page `number` (1-based): the file itself when whole, else wrapped, rendered, tiled."""
    if not tiles:
        if may_start is not None and not may_start(1):
            raise PageUnfinishedError
        return ocr.recognize(path, page=number - 1 if kind == "tiff" else None)
    wrapped = image_pdf(path, kind, number - 1)
    if wrapped is None or scratch is None:
        raise _TooLargeError
    try:
        columns, rows, pixels = render_image(wrapped, *size)
    except ValueError:
        raise _TooLargeError from None
    if (columns, rows) != size:
        raise _TooLargeError
    return recognize_raster(columns, rows, pixels, tiles, ocr, scratch, may_start)


def extract_image(
    path: Path,
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    deadline: float | None = None,
    scratch: ProtectedScratch | None = None,
    window: tuple[int, int] | None = None,
    hard_deadline: float | None = None,
) -> ExtractionResult:
    """One captured image, OCR'd page by page (module docstring)."""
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
            path, kind, pages, window, limits, allowance, ocr, deadline, scratch, hard_deadline
        )
    plans = [ocr_plan(width, height, limits) for width, height in pages]
    costs = [1 if plan is None else ocr_cost(plan, limits) for plan in plans]
    units = allowance.grant_ocr_pages(sum(costs), limits.max_document_ocr_pages)
    granted, spent = 0, 0
    while granted < len(pages) and spent + costs[granted] <= units:
        spent += costs[granted]
        granted += 1
    collector = UnitCollector(limits)
    gaps: list[str] = []
    if granted < len(pages):
        gaps.append(f"pages {page_ranges(range(granted + 1, len(pages) + 1))}: ocr_page_limit")
    large: list[int] = []
    failed: list[int] = []
    late: list[int] = []
    done = used = 0
    for number, size in enumerate(pages[:granted], start=1):
        if deadline is not None and time.monotonic() >= deadline:
            late = list(range(number, granted + 1))
            break
        plan = plans[number - 1]
        if plan is None:
            large.append(number)
            continue
        used += costs[number - 1]
        try:
            result = _recognize(path, kind, number, size, plan, ocr, scratch)
        except _TooLargeError:
            large.append(number)
            continue
        except OcrFailedError:
            failed.append(number)
            continue
        done += 1
        locator = f"image page {number}" if kind == "tiff" else "image"
        if not collector.add(locator, result.text, OCR_METHOD, result.confidence):
            break
    allowance.refund_ocr_pages(units - used)
    if large:
        gaps.append(f"pages {page_ranges(large)}: {PAGE_TOO_LARGE}")
    if failed:
        gaps.append(f"pages {page_ranges(failed)}: ocr_failed")
    if late:
        gaps.append(f"pages {page_ranges(late)}: pass_deadline")
    partial = bool(gaps) or collector.truncated
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason="pass_deadline" if late else partial_reason(gaps, truncated=collector.truncated),
        retry=bool(late),
        units=tuple(collector.units),
        total_units=len(pages),
        inspected_units=done,
        gaps=tuple(gaps),
        ocr_pages=done,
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
) -> ExtractionResult:
    """Pages `window` in order, stopping where a later pass must go on (as for a PDF).

    Only settled pages are counted, and a page's recognitions are gated and
    bounded as `pdf._extract_window` describes.
    """
    total = len(pages)
    first = max(1, window[0])
    last = min(window[1], total)
    collector = UnitCollector(limits)
    large: list[int] = []
    failed: list[int] = []
    slow: list[int] = []
    costly: list[int] = []
    done = first - 1
    recognised = 0
    may_start = (
        None
        if hard_deadline is None
        else lambda remaining: ocr_may_start(time.monotonic(), hard_deadline, remaining, limits)
    )
    for number in range(first, last + 1):
        size = pages[number - 1]
        plan = ocr_plan(*size, limits)
        if plan is None:
            large.append(number)
            done = number
            continue
        cost = ocr_cost(plan, limits)
        if cost > limits.max_document_ocr_pages:
            costly.append(number)
            done = number
            continue
        if not ocr_fits_child(cost, limits):
            slow.append(number)
            done = number
            continue
        if deadline is not None and time.monotonic() >= deadline:
            break
        if not allowance.take_ocr(cost):
            break
        try:
            result = _recognize(path, kind, number, size, plan, ocr, scratch, may_start)
        except PageUnfinishedError:
            allowance.refund_ocr_pages(cost)
            break
        except _TooLargeError:
            large.append(number)
            done = number
            continue
        except OcrFailedError:
            failed.append(number)
            done = number
            continue
        locator = f"image page {number}" if kind == "tiff" else "image"
        if not collector.add(locator, result.text, OCR_METHOD, result.confidence):
            break
        recognised += 1
        done = number
    gaps = [
        f"pages {page_ranges(numbers)}: {code}"
        for numbers, code in (
            (large, PAGE_TOO_LARGE),
            (failed, "ocr_failed"),
            (slow, OCR_TIME_LIMIT),
            (costly, OCR_TILE_LIMIT),
        )
        if numbers
    ]
    partial = bool(gaps) or collector.truncated or done < last
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason="document_limit" if collector.truncated else partial_reason(gaps, truncated=False),
        units=tuple(collector.units),
        total_units=total,
        inspected_units=recognised,
        gaps=tuple(gaps),
        ocr_pages=recognised,
        done_through=done,
    )
