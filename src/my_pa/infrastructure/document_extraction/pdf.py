"""PDF text-layer extraction and page OCR with pdfium (WP-PDI-10, PLAT-21).

`extract_pdf` opens one captured PDF with `pypdfium2` (never rendering forms,
never running JavaScript: pdfium is not given a form environment), refuses an
encrypted document (`unsupported`, `encrypted`: no password is tried or
bypassed), reads each page's text layer with a `page N` locator, and sends each
page with fewer than `min_page_text_chars` visible characters to OCR: the page
is rendered grayscale at `ocr_dpi`, scaled down to stay within
`max_ocr_pixels`, written as a PGM to private scratch and recognised by the OCR
port. Without an OCR engine those pages are gaps and the document is `partial`
(`ocr_engine_unavailable`, retried once an engine exists); pages beyond the
per-document caps are gaps (`page_limit`, `ocr_page_limit`).
"""

from __future__ import annotations

import math
import os
import time
from pathlib import Path
from typing import Any, Final

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    OCR_METHOD,
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    PassAllowance,
    UnitCollector,
    page_ranges,
    partial_reason,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError

__all__ = ["ENGINE_VERSION", "extract_pdf", "has_pdf_magic", "render_pgm"]

ENGINE_VERSION: Final = (
    f"pypdfium2 {pdfium.version.PYPDFIUM_INFO}; pdfium {pdfium.version.PDFIUM_INFO}"
)
_ENCRYPTED: Final = frozenset({pdfium_c.FPDF_ERR_PASSWORD, pdfium_c.FPDF_ERR_SECURITY})
_PRIMER: Final = b"%PDF-"
_METHOD: Final = EXTRACTORS["pdf"].method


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


def render_pgm(document: Any, index: int, limits: ExtractionLimits) -> bytes:  # noqa: ANN401
    """Page `index` as an 8-bit grayscale PGM within the DPI and pixel bounds."""
    page = document[index]
    try:
        width, height = (float(value) for value in page.get_size())
        if width <= 0 or height <= 0:
            raise ValueError("page_size_invalid")
        scale = limits.ocr_dpi / 72.0
        if width * height * scale * scale > limits.max_ocr_pixels:
            scale = math.sqrt(limits.max_ocr_pixels / (width * height))
        bitmap = page.render(
            scale=scale, grayscale=True, fill_color=(255, 255, 255, 255), draw_annots=True
        )
        try:
            columns, rows = int(bitmap.width), int(bitmap.height)
            stride, channels = int(bitmap.stride), int(bitmap.n_channels)
            if columns < 1 or rows < 1 or channels != 1 or stride < columns:
                raise ValueError("raster_invalid")
            buffer = bytes(bitmap.buffer)
            pixels = b"".join(buffer[row * stride : row * stride + columns] for row in range(rows))
        finally:
            bitmap.close()
    finally:
        page.close()
    return f"P5\n{columns} {rows}\n255\n".encode("ascii") + pixels


def extract_pdf(
    path: Path,
    limits: ExtractionLimits,
    allowance: PassAllowance,
    ocr: OcrEngine,
    scratch: ProtectedScratch,
    deadline: float | None = None,
) -> ExtractionResult:
    """One captured PDF (module docstring); `deadline` is the pass's, in `time.monotonic`."""
    if not has_pdf_magic(path):
        return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    _prime_last_error()
    try:
        document = pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError as error:
        if getattr(error, "err_code", None) in _ENCRYPTED:
            return ExtractionResult(JobStatus.UNSUPPORTED, "encrypted")
        return ExtractionResult(JobStatus.FAILED, "malformed")
    try:
        if int(pdfium_c.FPDF_GetSecurityHandlerRevision(document.raw)) != -1:
            return ExtractionResult(JobStatus.UNSUPPORTED, "encrypted")
        total = len(document)
        granted = allowance.grant_pages(total, limits.max_document_pages)
        collector = UnitCollector(limits)
        gaps: list[str] = []
        needs_ocr: list[int] = []
        inspected = 0
        for index in range(granted):
            text = _page_text(document, index)
            visible = sum(1 for char in text if not char.isspace())
            if visible >= limits.min_page_text_chars:
                inspected += 1
                if not collector.add(f"page {index + 1}", text, _METHOD):
                    break
            else:
                needs_ocr.append(index)
        if granted < total:
            gaps.append(f"pages {page_ranges(range(granted + 1, total + 1))}: page_limit")
        ocr_done, retry, reason = 0, False, None
        if needs_ocr and not collector.full:
            try:
                ocr_done, retry, reason = _ocr_pages(
                    document, needs_ocr, limits, allowance, ocr, scratch, collector, gaps, deadline
                )
            except BudgetWaitError:
                # The text pages are not spent: the whole document waits for a later pass.
                allowance.refund_pages(granted)
                raise
            inspected += ocr_done
        elif needs_ocr:
            gaps.append(f"pages {page_ranges(i + 1 for i in needs_ocr)}: document_limit")
    finally:
        document.close()
    partial = bool(gaps) or collector.truncated
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason=reason or partial_reason(gaps, truncated=collector.truncated),
        units=tuple(sorted(collector.units, key=lambda unit: int(unit.locator.split()[1]))),
        total_units=total,
        inspected_units=inspected,
        gaps=tuple(gaps),
        pages=granted,
        ocr_pages=ocr_done,
        retry=retry,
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
) -> tuple[int, bool, str | None]:
    """OCR the pages without a text layer; `(pages recognised, retry, reason)`."""
    numbers = [index + 1 for index in pages]
    if not ocr.available:
        gaps.append(f"pages {page_ranges(numbers)}: ocr_engine_unavailable")
        return 0, True, "ocr_engine_unavailable"
    granted = allowance.grant_ocr_pages(len(pages), limits.max_document_ocr_pages)
    if granted < len(pages):
        gaps.append(f"pages {page_ranges(numbers[granted:])}: ocr_page_limit")
    done = 0
    failed: list[int] = []
    late: list[int] = []
    for position, index in enumerate(pages[:granted]):
        if deadline is not None and time.monotonic() >= deadline:
            late = [page + 1 for page in pages[position:granted]]
            break
        try:
            image = render_pgm(document, index, limits)
        except (ValueError, pdfium.PdfiumError):
            failed.append(index + 1)
            continue
        with scratch.workfile(".pgm") as target:
            descriptor = os.open(target, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(image)
            try:
                result = ocr.recognize(target)
            except OcrFailedError:
                failed.append(index + 1)
                continue
        done += 1
        if not collector.add(f"page {index + 1}", result.text, OCR_METHOD, result.confidence):
            break
    allowance.refund_ocr_pages(granted - done - len(failed))
    if failed:
        gaps.append(f"pages {page_ranges(failed)}: ocr_failed")
    if late:
        # Out of pass time: the rest is a retryable gap, picked up by a later pass.
        gaps.append(f"pages {page_ranges(late)}: pass_deadline")
        return done, True, "pass_deadline"
    return done, False, None
