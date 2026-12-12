"""The native extractors as one port the extraction service calls (WP-PDI-10).

`NativeExtractors.extract` dispatches one captured file to its extractor by id
(`domain.project_documents.extraction.EXTRACTORS`). Every parser here is
bounded by `ExtractionLimits`; any unexpected parser error is `failed`
(`extractor_error`) with no exception text kept, since a parser message can
quote document content. `BudgetWaitError` passes through: the document waits
for a later pass.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from my_pa.domain.project_documents.extraction import (
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    PassAllowance,
)
from my_pa.infrastructure.document_extraction import images, ooxml, pdf, textfiles
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

__all__ = ["NativeExtractors"]


class NativeExtractors:
    """PDF, OOXML, text, e-mail and image extraction over one OCR engine and scratch."""

    def __init__(self, *, ocr: OcrEngine, scratch: ProtectedScratch) -> None:
        self._ocr = ocr
        self._scratch = scratch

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
    ) -> ExtractionResult:
        try:
            if extractor_id == "pdf":
                return pdf.extract_pdf(path, limits, allowance, self._ocr, self._scratch)
            if extractor_id == "docx":
                return ooxml.extract_docx(path, limits)
            if extractor_id == "xlsx":
                return ooxml.extract_xlsx(path, limits)
            if extractor_id == "pptx":
                return ooxml.extract_pptx(path, limits)
            if extractor_id == "text":
                return textfiles.extract_text(path, limits)
            if extractor_id == "eml":
                return textfiles.extract_eml(path, limits)
            if extractor_id == "image":
                return images.extract_image(path, limits, allowance, self._ocr)
        except BudgetWaitError:
            raise
        except (MemoryError, RecursionError):
            return ExtractionResult(JobStatus.FAILED, "resource_limit")
        except Exception:
            return ExtractionResult(JobStatus.FAILED, "extractor_error")
        return ExtractionResult(JobStatus.UNSUPPORTED, "unknown_format")
