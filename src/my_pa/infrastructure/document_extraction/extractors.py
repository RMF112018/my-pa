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
read by `walk.Walk`, through this same dispatch, to `MAX_NESTING_DEPTH`.

WP-NIX-6: `heif` photos are converted to PNG by the conversion service
(`heif-png`) and OCR'd as any image. A single-file extractor that finds another
format inside (`content_type_mismatch`: a `.pdf` that is a PNG, a `.JPG` written
as HEIC) hands the file once to the reader its first bytes name
(`content_signature`, `REROUTABLE_EXTRACTORS`); audio or video bytes are
labelled `media_format`. The job keeps its own extractor id.
"""

from __future__ import annotations

import contextlib
import errno
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.containers import WalkItem
from my_pa.domain.project_documents.extraction import (
    APPLICATION_DATA,
    BINARY_UNRECOGNISED,
    CONTAINER_EXTRACTORS,
    IMAGE_EXTRACTORS,
    MEDIA_FORMAT,
    MEDIA_SIGNATURE,
    REROUTABLE_EXTRACTORS,
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrEngine,
    PageProgress,
    PassAllowance,
    content_signature,
)
from my_pa.infrastructure.document_extraction import (
    images,
    markup,
    msg,
    ooxml,
    pdf,
    textfiles,
    xer,
    xlsb,
)
from my_pa.infrastructure.document_extraction.convert import (
    Converter,
    NoConverter,
    conversion_seconds,
)
from my_pa.infrastructure.document_extraction.image_pillow import gif_to_png
from my_pa.infrastructure.document_extraction.legacy import extract_legacy
from my_pa.infrastructure.document_extraction.mpp import conversion_problem, extract_mpp
from my_pa.infrastructure.document_extraction.passwords import PasswordFile
from my_pa.infrastructure.document_extraction.scratch import (
    ProtectedScratch,
    ScratchUnavailableError,
)
from my_pa.infrastructure.document_extraction.tesseract import OcrResourceLimitError
from my_pa.infrastructure.document_extraction.walk import Journal, Walk, flat, read_container

__all__ = ["NativeExtractors"]

_MACRO: Final = frozenset({"docm", "xlsm", "pptm"})
_LEGACY: Final = frozenset({"doc", "xls", "ppt"})
#: A write the machine has no room for: a limit, never the document's fault.
_NO_ROOM: Final = frozenset({errno.EFBIG, errno.ENOSPC, errno.EDQUOT, errno.ENOMEM})
#: WP-NIX-6: the bytes `content_signature` reads.
_SIGNATURE_BYTES: Final = 16
_MISMATCH: Final = "content_type_mismatch"


class NativeExtractors:
    """PDF, OOXML, text, e-mail and image extraction over one OCR engine and scratch."""

    def __init__(
        self,
        *,
        ocr: OcrEngine,
        scratch: ProtectedScratch,
        elevated_render_bytes: int = 0,
        passwords: PasswordFile | None = None,
        converter: Converter | None = None,
    ) -> None:
        self._ocr = ocr
        #: WP-PDI-25: the conversion service (none: its documents wait, `converter_unavailable`).
        self._converter = converter or NoConverter()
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
        return extended_engine_version(extractor_id, self._converter)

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
        walk: Sequence[WalkItem] | None = None,
        journal: Journal | None = None,
    ) -> ExtractionResult:
        """One file; `window` (paged extractors) extracts only those pages, resumably.

        For the other extractors (WP-PDI-20e) `window` is the unit ordinals a
        pass reads (`UnitCollector`): the units before it are skipped, the pass
        stops at its share, a later one resumes after it.

        `progress` (WP-PDI-20d) is the window's first page as a previous window
        left it unfinished: resumed from there, never read again from the start.

        A container (`.msg`, `.zip`, WP-PDI-25) has no window: `walk` names its open
        items to read (`None`: the whole of it) and `journal` records each settled
        step (`walk.Walk`); what became of them is the result's `walk`.

        `hard_deadline` (an extraction child's) is the last moment any single
        recognition may start; a page's tiles are gated against it one by one.

        WP-NIX-6: a single-file extractor's `content_type_mismatch` is read once
        more by the reader the file's own first bytes name (module docstring).
        """

        def read(chosen: str) -> ExtractionResult:
            return self._dispatch(
                chosen,
                path,
                limits,
                allowance,
                deadline,
                window,
                hard_deadline,
                progress=progress,
                elevated=elevated,
                walk=walk,
                journal=journal,
            )

        result = read(extractor_id)
        if result.status is not JobStatus.FAILED or result.reason != _MISMATCH:
            return result
        if extractor_id not in REROUTABLE_EXTRACTORS:
            return result
        try:
            with path.open("rb") as handle:
                found = content_signature(handle.read(_SIGNATURE_BYTES))
        except OSError:
            return result
        if found == MEDIA_SIGNATURE:
            return ExtractionResult(JobStatus.UNSUPPORTED, MEDIA_FORMAT)
        if found is None or found == extractor_id or found not in REROUTABLE_EXTRACTORS:
            return result
        return read(found)

    def _dispatch(
        self,
        extractor_id: str,
        path: Path,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        deadline: float | None,
        window: tuple[int, int] | None,
        hard_deadline: float | None,
        *,
        progress: PageProgress | None,
        elevated: bool,
        walk: Sequence[WalkItem] | None,
        journal: Journal | None,
    ) -> ExtractionResult:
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
            if extractor_id in CONTAINER_EXTRACTORS:
                return self._container(
                    path,
                    extractor_id,
                    limits,
                    allowance,
                    deadline,
                    hard_deadline,
                    elevated=elevated,
                    walk=walk,
                    journal=journal,
                )
            if extractor_id == "xer":
                return xer.extract_xer(path, limits, window)
            if extractor_id == "markup":
                return markup.extract_markup(path, limits, window)
            if extractor_id == "html":
                return markup.extract_html(path, limits, window)
            if extractor_id == "sniff":
                return markup.extract_sniffed(path, limits, window)
            if extractor_id == "appdata":
                read = markup.extract_sniffed(path, limits, window)
                if read.status is JobStatus.UNSUPPORTED and read.reason == BINARY_UNRECOGNISED:
                    return replace(read, reason=APPLICATION_DATA)
                return read
            if extractor_id == "mpp":
                seconds = conversion_seconds(hard_deadline)
                return extract_mpp(path, limits, self._converter, self._scratch, seconds, window)
            if extractor_id in _LEGACY:
                seconds = conversion_seconds(hard_deadline)
                return extract_legacy(
                    path,
                    extractor_id,
                    limits,
                    self._converter,
                    self._scratch,
                    seconds,
                    window,
                    self._candidates,
                )
            if extractor_id == "heif":
                seconds = conversion_seconds(hard_deadline)
                with self._scratch.workfile(".png") as png:
                    outcome = self._converter.convert("heif-png", path, png, seconds=seconds)
                    problem = conversion_problem(outcome)
                    if problem is not None:
                        return problem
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
        except OSError as error:
            reason = "resource_limit" if error.errno in _NO_ROOM else "extractor_error"
            return ExtractionResult(JobStatus.DEFERRED, reason)
        except Exception:
            return ExtractionResult(JobStatus.DEFERRED, "extractor_error")
        return ExtractionResult(JobStatus.UNSUPPORTED, "unknown_format")

    def _container(
        self,
        path: Path,
        extractor_id: str,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        deadline: float | None,
        hard_deadline: float | None,
        *,
        elevated: bool,
        walk: Sequence[WalkItem] | None,
        journal: Journal | None,
    ) -> ExtractionResult:
        """A container's open items, each member read by `extract` itself (`walk.Walk`)."""
        root = read_container(path, extractor_id, limits)
        if isinstance(root, ExtractionResult):
            return root

        def read(
            path: Path,
            extractor_id: str,
            limits: ExtractionLimits,
            window: tuple[int, int],
            progress: PageProgress | None,
        ) -> ExtractionResult:
            return self.extract(
                path,
                extractor_id,
                limits,
                allowance,
                deadline,
                window,
                hard_deadline,
                progress=progress,
                elevated=elevated,
            )

        reader = Walk(
            read,
            limits,
            allowance,
            self._scratch,
            # The pass's end, or the child's own last moment, whichever is first.
            deadline=min((d for d in (deadline, hard_deadline) if d is not None), default=None),
            elevated=elevated,
            journal=journal,
        )
        with contextlib.closing(root):
            parts = reader.run(root, (WalkItem(),) if walk is None else walk)
        return replace(
            flat(parts),
            pages=reader.pages,
            ocr_pages=reader.ocr_pages,
            ocr_events=_summed(reader.events),
        )


def _summed(events: Sequence[tuple[str, int]]) -> tuple[tuple[str, int], ...]:
    total: Counter[str] = Counter()
    for name, count in events:
        total[name] += count
    return tuple(sorted(total.items()))


def extended_engine_version(extractor_id: str, converter: Converter) -> str | None:
    """WP-PDI-25: the library or tool versions an extended extractor's result depends on."""
    if extractor_id == "msg":
        return f"{msg.ENGINE_VERSION}; members per their own readers"
    if extractor_id == "xlsb":
        return xlsb.ENGINE_VERSION
    if extractor_id == "mpp":
        return converter.versions().get("mpxj")
    if extractor_id in _LEGACY:
        return converter.versions().get("libreoffice")
    if extractor_id == "zip":
        return "zipfile (stdlib); members per their own readers"
    return None
