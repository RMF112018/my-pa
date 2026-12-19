"""The native extractors as one port the extraction service calls (WP-PDI-10).

`NativeExtractors.extract` dispatches one captured file to its extractor by id
(`domain.project_documents.extraction.EXTRACTORS`). Every parser here is
bounded by `ExtractionLimits`; any unexpected parser error is `deferred`
(`extractor_error`, or `resource_limit` for memory or recursion) with no
exception text kept, since a parser message can quote document content. The
first is a counted failure (`COUNTED_FAILURES`): retried with backoff, then
`failed`; a limit only defers, never counted (`LIMIT_DEFERRALS`,
WP-PDI-20d). `BudgetWaitError` passes through: the document waits for a later
pass. In production this runs inside the per-document child process
(`isolated.IsolatedExtractors`).

WP-PDI-22: `passwords` (the owner's `passwords.PasswordFile`) is read only when
a PDF or OOXML package turns out to be encrypted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from my_pa.domain.project_documents.extraction import (
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    PageProgress,
    PassAllowance,
)
from my_pa.infrastructure.document_extraction import images, ooxml, pdf, textfiles
from my_pa.infrastructure.document_extraction.passwords import PasswordFile
from my_pa.infrastructure.document_extraction.scratch import (
    ProtectedScratch,
    ScratchUnavailableError,
)
from my_pa.infrastructure.document_extraction.tesseract import OcrResourceLimitError

__all__ = ["NativeExtractors"]


class NativeExtractors:
    """PDF, OOXML, text, e-mail and image extraction over one OCR engine and scratch."""

    def __init__(
        self,
        *,
        ocr: OcrEngine,
        scratch: ProtectedScratch,
        elevated_render_bytes: int = 0,
        passwords: PasswordFile | None = None,
    ) -> None:
        self._ocr = ocr
        self._scratch = scratch
        #: An elevated extraction's image decode budget (`0`: none; corrective 5).
        self._elevated_render = elevated_render_bytes
        self._passwords = passwords

    def _candidates(self) -> Sequence[str]:
        """The owner's candidate passwords (WP-PDI-22), read now; `()` without a file."""
        return () if self._passwords is None else self._passwords.candidates()

    @property
    def ocr_available(self) -> bool:
        return self._ocr.available

    def engine_versions(self) -> Mapping[str, str | None]:
        return {"pdf": pdf.ENGINE_VERSION, "ocr": self._ocr.version}

    def engine_version(self, extractor_id: str) -> str | None:
        """The library/tool versions a job's result depends on (recorded, not keyed)."""
        if extractor_id == "pdf":
            ocr = self._ocr.version
            return pdf.ENGINE_VERSION + (f"; {ocr}" if ocr else "")
        if extractor_id == "image":
            return self._ocr.version
        return None

    def extract(
        self,
        path: Path,
        extractor_id: str,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        deadline: float | None = None,
        window: tuple[int, int] | None = None,
        hard_deadline: float | None = None,
        *,
        progress: PageProgress | None = None,
        elevated: bool = False,
    ) -> ExtractionResult:
        """One file; `window` (paged extractors) extracts only those pages, resumably.

        For the other extractors (WP-PDI-20e) `window` is the unit ordinals a
        pass reads (`UnitCollector`): the units before it are skipped, the pass
        stops at its share, a later one resumes after it.

        `progress` (WP-PDI-20d) is the window's first page as a previous window
        left it unfinished: resumed from there, never read again from the start.

        `hard_deadline` (an extraction child's) is the last moment any single
        recognition may start; a page's tiles are gated against it one by one.
        """
        try:
            if extractor_id == "pdf":
                return pdf.extract_pdf(
                    path,
                    limits,
                    allowance,
                    self._ocr,
                    self._scratch,
                    deadline,
                    window,
                    hard_deadline,
                    progress,
                    self._candidates,
                )
            if extractor_id == "docx":
                return ooxml.extract_docx(path, limits, window, self._candidates)
            if extractor_id == "xlsx":
                return ooxml.extract_xlsx(path, limits, window, self._candidates)
            if extractor_id == "pptx":
                return ooxml.extract_pptx(path, limits, window, self._candidates)
            if extractor_id == "text":
                return textfiles.extract_text(path, limits, window)
            if extractor_id == "eml":
                return textfiles.extract_eml(path, limits, window)
            if extractor_id == "image":
                return images.extract_image(
                    path,
                    limits,
                    allowance,
                    self._ocr,
                    deadline,
                    self._scratch,
                    window,
                    hard_deadline,
                    progress,
                    render_bytes=self._elevated_render if elevated else None,
                )
        except (BudgetWaitError, ScratchUnavailableError):
            raise
        except (MemoryError, RecursionError, OcrResourceLimitError):
            return ExtractionResult(JobStatus.DEFERRED, "resource_limit")
        except Exception:
            return ExtractionResult(JobStatus.DEFERRED, "extractor_error")
        return ExtractionResult(JobStatus.UNSUPPORTED, "unknown_format")
