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

WP-PDI-25: the extended formats (`select_extractor(..., extended=True)`) are
dispatched here too, so each runs in the same per-document child with the same
limits: macro-enabled OOXML, `.msg`, `.xlsb`, `.zip`, `.xer`, `.mpp` (MPXJ on
the image's JRE, `mpxj`), text-shaped files, sniffed files, `.gif`, and legacy
binary Office (LibreOffice, `office`). A container's members (`members`) are
read by `_inline`, through this same dispatch, to `MAX_NESTING_DEPTH`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO, Final

from my_pa.domain.project_documents.extraction import (
    IMAGE_EXTRACTORS,
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    PageProgress,
    PassAllowance,
    select_extractor,
)
from my_pa.infrastructure.document_extraction import (
    archive,
    images,
    markup,
    msg,
    ooxml,
    pdf,
    textfiles,
    xer,
    xlsb,
)
from my_pa.infrastructure.document_extraction.image_pillow import gif_to_png
from my_pa.infrastructure.document_extraction.legacy import LibreOffice, extract_legacy
from my_pa.infrastructure.document_extraction.members import (
    member_allowance,
    member_limits,
)
from my_pa.infrastructure.document_extraction.mpp import MpxjTool, extract_mpp
from my_pa.infrastructure.document_extraction.passwords import PasswordFile
from my_pa.infrastructure.document_extraction.scratch import (
    ProtectedScratch,
    ScratchUnavailableError,
)
from my_pa.infrastructure.document_extraction.tesseract import OcrResourceLimitError
from my_pa.infrastructure.document_extraction.tools import SubprocessRunner, tool_seconds

__all__ = ["NativeExtractors"]

_MACRO: Final = frozenset({"docm", "xlsm", "pptm"})
_LEGACY: Final = frozenset({"doc", "xls", "ppt"})
#: Characters of a member's name suffix kept on its scratch work file.
_SUFFIX_CHARS: Final = 16


class NativeExtractors:
    """PDF, OOXML, text, e-mail and image extraction over one OCR engine and scratch."""

    def __init__(
        self,
        *,
        ocr: OcrEngine,
        scratch: ProtectedScratch,
        elevated_render_bytes: int = 0,
        passwords: PasswordFile | None = None,
        mpxj: MpxjTool | None = None,
        office: LibreOffice | None = None,
    ) -> None:
        self._ocr = ocr
        #: WP-PDI-25: the converters (absent: their documents wait, `converter_unavailable`).
        self._mpxj = mpxj or MpxjTool(None, None, SubprocessRunner())
        self._office = office or LibreOffice(None, SubprocessRunner())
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
        if extractor_id in IMAGE_EXTRACTORS:
            return self._ocr.version
        return extended_engine_version(extractor_id, self._mpxj, self._office)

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
        depth: int = 0,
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
            if extractor_id in _MACRO:
                return ooxml.extract_macro_enabled(
                    path, extractor_id, limits, window, self._candidates
                )
            if extractor_id == "xlsb":
                return xlsb.extract_xlsb(path, limits, window, self._candidates)
            if extractor_id == "msg":
                return msg.extract_msg(path, limits, self._inline(limits, allowance), window, depth)
            if extractor_id == "zip":
                return archive.extract_zip(
                    path, limits, self._inline(limits, allowance), window, depth
                )
            if extractor_id == "xer":
                return xer.extract_xer(path, limits, window)
            if extractor_id == "markup":
                return markup.extract_markup(path, limits, window)
            if extractor_id == "html":
                return markup.extract_html(path, limits, window)
            if extractor_id == "sniff":
                return markup.extract_sniffed(path, limits, window)
            if extractor_id == "mpp":
                seconds = tool_seconds(hard_deadline)
                return extract_mpp(path, limits, self._mpxj, self._scratch, seconds, window)
            if extractor_id in _LEGACY:
                seconds = tool_seconds(hard_deadline)
                return extract_legacy(
                    path,
                    extractor_id,
                    limits,
                    self._office,
                    self._scratch,
                    seconds,
                    window,
                    self._candidates,
                )
            if extractor_id == "gif":
                with self._scratch.workfile(".png") as png:
                    if not gif_to_png(path, png):
                        return ExtractionResult(JobStatus.FAILED, "image_undecodable")
                    return images.extract_image(
                        png,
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

    def _inline(
        self, limits: ExtractionLimits, allowance: PassAllowance
    ) -> Callable[[str, Callable[[BinaryIO], None], int], ExtractionResult]:
        """Reads one container member through this dispatch (`members`)."""

        def inline(name: str, write: Callable[[BinaryIO], None], depth: int) -> ExtractionResult:
            extractor, unsupported = select_extractor(name, extended=True)
            if unsupported is not None:
                return ExtractionResult(JobStatus.UNSUPPORTED, unsupported)
            dot = name.rfind(".")
            suffix = name[dot:].lower() if dot > 0 else ""
            if not suffix[1:].isalnum() or len(suffix) > _SUFFIX_CHARS:
                suffix = ""
            own = member_allowance(limits)
            with self._scratch.workfile(suffix) as path:
                with path.open("wb") as handle:
                    write(handle)
                result = self.extract(
                    path, extractor.extractor_id, member_limits(limits), own, depth=depth
                )
            # What the member used is charged to the pass, never waiting.
            allowance.grant_pages_upto(own.used_pages)
            allowance.spend_ocr(own.used_ocr_pages)
            if result.status is JobStatus.DEFERRED and result.retry:
                return replace(result, retry=False)
            return result

        return inline


def extended_engine_version(extractor_id: str, mpxj: MpxjTool, office: LibreOffice) -> str | None:
    """WP-PDI-25: the library or tool versions an extended extractor's result depends on."""
    if extractor_id == "msg":
        return f"{msg.ENGINE_VERSION}; members per their own readers"
    if extractor_id == "xlsb":
        return xlsb.ENGINE_VERSION
    if extractor_id == "mpp":
        return mpxj.version
    if extractor_id in _LEGACY:
        return office.version
    if extractor_id == "zip":
        return "zipfile (stdlib); members per their own readers"
    return None
