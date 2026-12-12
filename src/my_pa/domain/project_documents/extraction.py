"""Native extraction and OCR of mirrored project documents, the pure half (WP-PDI-10).

PDI-PLAT-21 (with PLAT-08 and PLAT-20). The application
(`application.project_document_extraction`) reads stable mirrored bytes through
the files workspace store and persists; the extractors
(`infrastructure.document_extraction`) parse one captured file. Everything
that decides lives here:

* **Extractors and profiles** (`EXTRACTORS`, `select_extractor`). A file's
  extractor is chosen from its name; its bytes must then agree (the extractor
  checks the magic). Each extractor carries one profile version; a job is keyed
  by the exact SHA-256 of the stable bytes and that `(extractor_id,
  extractor_version)`, so the same bytes under the same profile are extracted
  once, whatever the path, the file's move or how many items bind to it, and a
  version bump re-queues only that extractor's documents. Formats with no real
  parser here are `unsupported` with a closed reason, never guessed at.
* **Job statuses** (`JobStatus`): `eligible -> queued -> extracting -> staged |
  partial | unsupported | deferred | failed`, with retry and backoff
  (`backoff`, `due`).
* **Scheduling** (`schedule`): verified current bindings first, then other
  stably hashed observations (private unbound staging); new or changed before
  backfill; due retries after fresh work in the same tier; round-robin across
  libraries within each tier.
* **Budgets** (`PassAllowance`): pages and OCR pages per pass, granted per
  document; a document that would fit a later pass waits (`BudgetWaitError`), a
  document over its own cap is extracted to the cap and reported `partial`.
* **Staging** (`stage`): extracted units become passages shaped as the PDI-PUB
  CONTENT passages are (`locator` <= 300 chars, `text` <= 20,000 chars, unique
  locator, `extraction_method`, `coverage`), long units split at stable
  offsets (`content.split_passage`) with a `#n` locator suffix, bounded by
  passages and characters per document, truncation and coverage explicit.

Nothing here reads a file, runs a process or calls a model. Extracted text is
untrusted evidence: it is stored, never interpreted.
"""

from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

from my_pa.domain.project_documents.content import MAX_LOCATOR, MAX_TEXT, split_passage

__all__ = [
    "CHILD_MARGIN_SECONDS",
    "COUNTED_FAILURES",
    "COVERAGE_COMPLETE",
    "COVERAGE_METADATA_ONLY",
    "COVERAGE_PARTIAL",
    "COVERAGE_UNAVAILABLE",
    "EXTRACTORS",
    "MAX_FAILURES",
    "NO_EXTRACTOR",
    "OCR_METHOD",
    "SETTLED",
    "SOURCE_RETRY",
    "BudgetWaitError",
    "Candidate",
    "ExtractionLimits",
    "ExtractionResult",
    "Extractor",
    "JobKey",
    "JobOutcome",
    "JobRow",
    "JobStatus",
    "NewJob",
    "ObservedFile",
    "OcrEngine",
    "OcrPage",
    "PassAllowance",
    "ScratchUnavailableError",
    "StagedDocument",
    "StagedPassage",
    "UndecodableError",
    "Unit",
    "UnitCollector",
    "backoff",
    "clean_text",
    "decode_text",
    "due",
    "page_ranges",
    "partial_reason",
    "schedule",
    "select_extractor",
    "stage",
]

COVERAGE_COMPLETE: Final = "complete_for_profile"
COVERAGE_PARTIAL: Final = "partial"
COVERAGE_METADATA_ONLY: Final = "metadata_only"
COVERAGE_UNAVAILABLE: Final = "unavailable"

#: A retry waits `BACKOFF_BASE * 2**(n-1)`, at most `BACKOFF_CAP`.
BACKOFF_BASE: Final = timedelta(minutes=15)
BACKOFF_CAP: Final = timedelta(hours=24)
#: Counted failures before a job is `failed` (`retries_exhausted`). A counted
#: failure is one of `COUNTED_FAILURES` (the document's child process timed out
#: or hit a resource limit, the extractor or the pass raised after `start`) or a
#: lease that expired while `extracting`; each defers the job with `backoff`, and
#: the `MAX_FAILURES`-th makes it `failed`. Deterministic refusals (`malformed`,
#: `encrypted`, ...) are `failed` or `unsupported` at once and never retried.
MAX_FAILURES: Final = 4
#: The deferral reasons that count towards `MAX_FAILURES`.
COUNTED_FAILURES: Final = frozenset(
    {"extraction_timeout", "resource_limit", "extractor_error", "lease_expired"}
)
#: A `bytes_changed` or `source_unavailable` deferral is retried after this.
SOURCE_RETRY: Final = timedelta(minutes=15)

_CONTROL: Final = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class JobStatus(StrEnum):
    """Where one extraction job is (module docstring)."""

    #: Recorded from a stable hashed observation; waiting for its turn.
    ELIGIBLE = "eligible"
    #: Picked for the running pass (holds a lease).
    QUEUED = "queued"
    #: Being read and extracted (holds a lease).
    EXTRACTING = "extracting"
    #: Every unit of the profile extracted (`complete_for_profile`).
    STAGED = "staged"
    #: Some units extracted, some not (limits, OCR unavailable, pages beyond a cap).
    PARTIAL = "partial"
    #: No real parser for this format, or the file refuses one (encrypted).
    UNSUPPORTED = "unsupported"
    #: Not extracted yet for a reason that may pass (bytes changed, OCR engine absent).
    DEFERRED = "deferred"
    #: Malformed for its format, or retries exhausted.
    FAILED = "failed"


#: Statuses whose work is done unless a retry time is set.
SETTLED: Final = frozenset(
    {JobStatus.STAGED, JobStatus.PARTIAL, JobStatus.UNSUPPORTED, JobStatus.FAILED}
)


@dataclass(frozen=True, slots=True)
class Extractor:
    """One extractor: its id, its profile version and the modality it records."""

    extractor_id: str
    version: str
    method: str


#: Every extractor and its profile version. Bump a version to re-extract exactly
#: that extractor's documents (and nothing else) on the next passes.
EXTRACTORS: Final[Mapping[str, Extractor]] = {
    "pdf": Extractor("pdf", "pdi-pdf-v1", "pdf_text_layer"),
    "docx": Extractor("docx", "pdi-docx-v1", "ooxml_wordprocessing"),
    "xlsx": Extractor("xlsx", "pdi-xlsx-v1", "ooxml_spreadsheet_cached_values"),
    "pptx": Extractor("pptx", "pdi-pptx-v1", "ooxml_presentation"),
    "text": Extractor("text", "pdi-text-v1", "text_decode"),
    "eml": Extractor("eml", "pdi-eml-v1", "rfc5322_plain_body"),
    "image": Extractor("image", "pdi-image-v1", "ocr_tesseract"),
    "none": Extractor("none", "pdi-none-v1", "none"),
}
#: The extractor of every file no real parser here reads.
NO_EXTRACTOR: Final = EXTRACTORS["none"]
#: The modality of an OCR'd page or image.
OCR_METHOD: Final = "ocr_tesseract"

_BY_SUFFIX: Final[Mapping[str, str]] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
    ".txt": "text",
    ".md": "text",
    ".csv": "text",
    ".eml": "eml",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".tif": "image",
    ".tiff": "image",
}
#: Formats recognised and deliberately not parsed, with the closed reason.
_UNSUPPORTED_SUFFIX: Final[Mapping[str, str]] = {
    **dict.fromkeys((".doc", ".xls", ".ppt", ".dot", ".xlt", ".pot"), "legacy_binary_format"),
    **dict.fromkeys(
        (".docm", ".dotm", ".xlsm", ".xltm", ".xlam", ".pptm", ".potm", ".ppsm", ".ppam"),
        "macro_enabled_format",
    ),
    ".xlsb": "binary_workbook_format",
    **dict.fromkeys(
        (".dwg", ".dxf", ".dwf", ".dwfx", ".rvt", ".rfa", ".nwd", ".nwc", ".ifc", ".skp"),
        "drawing_format",
    ),
    **dict.fromkeys((".zip", ".7z", ".rar"), "archive_format"),
    ".msg": "outlook_message_format",
}


def select_extractor(path: str) -> tuple[Extractor, str | None]:
    """The extractor for `path` by its suffix, and the unsupported reason (or `None`)."""
    name = path.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    suffix = name[dot:].lower() if dot > 0 else ""
    chosen = _BY_SUFFIX.get(suffix)
    if chosen is not None:
        return EXTRACTORS[chosen], None
    return NO_EXTRACTOR, _UNSUPPORTED_SUFFIX.get(suffix, "unknown_format")


# --- units, results and limits ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Unit:
    """One located unit of extracted text (a page, a paragraph run, a row block, a slide)."""

    locator: str
    text: str
    method: str
    #: Mean word confidence (0-100) when the unit was OCR'd and the engine gave one.
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class OcrPage:
    """One recognised page: its text and the engine's mean word confidence."""

    text: str
    confidence: float | None


class OcrEngine(Protocol):
    """The OCR port (`infrastructure.document_extraction.tesseract.TesseractOcr`)."""

    @property
    def available(self) -> bool: ...

    @property
    def version(self) -> str | None: ...

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage: ...


@dataclass(frozen=True, slots=True)
class ExtractionLimits:
    """Per-document bounds (`MY_PA_PDI_EXTRACTION_*`, and fixed parser bounds)."""

    max_document_pages: int = 2000
    max_document_ocr_pages: int = 50
    max_passages: int = 5000
    max_passage_chars: int = MAX_TEXT
    max_document_chars: int = 2_000_000
    #: Below this many visible characters a PDF page is treated as having no text layer.
    min_page_text_chars: int = 16
    #: OCR rendering: DPI, scaled down to stay within the pixel cap.
    ocr_dpi: int = 200
    max_ocr_pixels: int = 40_000_000
    #: Archive (OOXML) bounds: entries, decompressed bytes in all and per part, ratio.
    max_archive_entries: int = 10_000
    max_archive_bytes: int = 512 * 1024 * 1024
    max_part_bytes: int = 256 * 1024 * 1024
    max_compression_ratio: int = 200
    #: Text units are packed into passages of about this many characters, and of
    #: at most this many paragraphs, rows or lines (so empty units still flush).
    target_passage_chars: int = 4000
    max_block_units: int = 500


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """What one extractor made of one file (statuses: `JobStatus`)."""

    status: JobStatus
    reason: str | None = None
    units: tuple[Unit, ...] = ()
    total_units: int | None = None
    inspected_units: int | None = None
    gaps: tuple[str, ...] = ()
    pages: int = 0
    ocr_pages: int = 0
    #: Whether a `partial`/`deferred` result should be retried (OCR engine absent).
    retry: bool = False


#: Seconds a document's child keeps in hand beyond its last OCR page: the child
#: starts no OCR page after `document seconds - OCR timeout - this`, so a slow page
#: ends inside the wall clock (the rest is a retryable `pass_deadline` gap) and
#: the child is not killed with its recognised pages.
CHILD_MARGIN_SECONDS: Final = 2.0


class BudgetWaitError(Exception):
    """The document fits a later pass's page or OCR budget: leave it for then."""


class ScratchUnavailableError(Exception):
    """The private scratch cannot be made or is not private: the pass stops."""


@dataclass(slots=True)
class PassAllowance:
    """The pages and OCR pages left in one pass, granted a document at a time.

    A document's need is first capped at its own limit (the remainder is a gap,
    `partial`); a capped need larger than what is left waits for a later pass. The
    per-document caps never exceed the per-pass budgets, so nothing waits forever.
    """

    pages: int
    ocr_pages: int
    used_pages: int = 0
    used_ocr_pages: int = 0

    def grant_pages(self, wanted: int, cap: int) -> int:
        need = min(wanted, cap, self.pages)
        if need > self.pages - self.used_pages:
            raise BudgetWaitError
        self.used_pages += need
        return need

    def grant_ocr_pages(self, wanted: int, cap: int) -> int:
        need = min(wanted, cap, self.ocr_pages)
        if need > self.ocr_pages - self.used_ocr_pages:
            raise BudgetWaitError
        self.used_ocr_pages += need
        return need

    def refund_ocr_pages(self, unused: int) -> None:
        self.used_ocr_pages = max(0, self.used_ocr_pages - unused)

    def refund_pages(self, unused: int) -> None:
        self.used_pages = max(0, self.used_pages - unused)

    @property
    def pages_left(self) -> int:
        return max(0, self.pages - self.used_pages)

    @property
    def ocr_pages_left(self) -> int:
        return max(0, self.ocr_pages - self.used_ocr_pages)


class UnitCollector:
    """Collects an extractor's units, stopping once the document limits are reached.

    `add` returns `False` when no further unit would be staged (passage count or
    characters reached); the extractor then stops parsing and the document is
    `partial` (`truncated`).
    """

    def __init__(self, limits: ExtractionLimits) -> None:
        self.limits = limits
        self.units: list[Unit] = []
        self.chars = 0
        self.truncated = False
        self._locators: set[str] = set()

    @property
    def full(self) -> bool:
        return (
            len(self.units) >= self.limits.max_passages
            or self.chars >= self.limits.max_document_chars
        )

    def add(self, locator: str, text: str, method: str, confidence: float | None = None) -> bool:
        if self.full:
            self.truncated = True
            return False
        cleaned = clean_text(text)
        if not cleaned.strip():
            return True
        if locator in self._locators:
            raise ValueError("duplicate_locator")
        self._locators.add(locator)
        self.units.append(Unit(locator, cleaned, method, confidence))
        self.chars += len(cleaned)
        return True


def partial_reason(gaps: Sequence[str], *, truncated: bool) -> str | None:
    """The closed reason of a partial result: its first gap's code, else `document_limit`."""
    for gap in gaps:
        code = gap.rsplit(": ", 1)[-1].strip()
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            return code
    return "document_limit" if truncated or gaps else None


def clean_text(text: str) -> str:
    """Newlines normalized; NUL and other control characters (except tab, newline) removed."""
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def page_ranges(numbers: Iterable[int]) -> str:
    """`1-3, 7` from page numbers (for gap descriptions)."""
    ordered = sorted(set(numbers))
    parts: list[str] = []
    start = previous = None
    for number in ordered:
        if start is None:
            start = previous = number
        elif previous is not None and number == previous + 1:
            previous = number
        else:
            parts.append(f"{start}" if start == previous else f"{start}-{previous}")
            start = previous = number
    if start is not None:
        parts.append(f"{start}" if start == previous else f"{start}-{previous}")
    return ", ".join(parts)


# --- staging ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StagedPassage:
    """One staged passage, shaped as a PDI-PUB CONTENT passage (PLAT-08)."""

    ordinal: int
    locator: str
    text: str
    extraction_method: str
    coverage: str
    #: Offset of `text` in its unit (non-zero only for the 2nd.. part of a split unit).
    char_start: int
    truncated: bool
    confidence: float | None


@dataclass(frozen=True, slots=True)
class StagedDocument:
    passages: tuple[StagedPassage, ...]
    chars: int
    truncated: bool
    coverage: str
    gaps: tuple[str, ...]


def _bounded_locator(locator: str) -> str:
    if len(locator) <= MAX_LOCATOR:
        return locator
    digest = hashlib.sha256(locator.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"{locator[: MAX_LOCATOR - 14]}~{digest}"


def stage(result: ExtractionResult, limits: ExtractionLimits) -> StagedDocument:
    """The passages of an extraction result, bounded (module docstring)."""
    width = max(1, min(limits.max_passage_chars, MAX_TEXT))
    passages: list[StagedPassage] = []
    chars = 0
    truncated = False
    partial = result.status is JobStatus.PARTIAL or bool(result.gaps)
    seen: set[str] = set()
    for unit in result.units:
        text = clean_text(unit.text)
        spans = split_passage(text, width) if text else ()
        for part, (start, end) in enumerate(spans, start=1):
            if len(passages) >= limits.max_passages or chars >= limits.max_document_chars:
                truncated = True
                break
            piece = text[start:end]
            cut = False
            room = limits.max_document_chars - chars
            if len(piece) > room:
                piece, cut, truncated = piece[:room], True, True
            if not piece.strip():
                continue
            locator = _bounded_locator(unit.locator if part == 1 else f"{unit.locator} #{part}")
            if locator in seen:
                raise ValueError("duplicate_locator")
            seen.add(locator)
            passages.append(
                StagedPassage(
                    ordinal=len(passages) + 1,
                    locator=locator,
                    text=piece,
                    extraction_method=unit.method,
                    coverage=COVERAGE_PARTIAL if cut else COVERAGE_COMPLETE,
                    char_start=start,
                    truncated=cut,
                    confidence=unit.confidence,
                )
            )
            chars += len(piece)
        if truncated:
            break
    gaps = list(result.gaps)
    if truncated:
        gaps.append("document_limit: passages or characters beyond the per-document limit")
    coverage = COVERAGE_PARTIAL if (partial or truncated) else COVERAGE_COMPLETE
    return StagedDocument(tuple(passages), chars, truncated, coverage, tuple(gaps[:1000]))


# --- the queue records ------------------------------------------------------------

#: `(project_id, sha256, extractor_id, extractor_version)`.
type JobKey = tuple[str, str, str, str]


@dataclass(frozen=True, slots=True)
class ObservedFile:
    """One stably hashed observation of an enabled mirror root."""

    project_id: str
    drive_id: str
    workspace_id: str
    path: str
    version: str
    size: int
    sha256: str
    seen_at: datetime
    #: A `verified` binding names this exact path and local version.
    verified: bool
    #: First seen after the project's first extraction job (new or changed, not backfill).
    fresh: bool


@dataclass(frozen=True, slots=True)
class JobRow:
    key: JobKey
    size: int
    status: JobStatus
    reason: str | None
    next_attempt_at: datetime | None
    attempts: int
    failures: int
    #: Staged passages held now, and the attempt that staged them. A job retried
    #: after `partial` that then ends `deferred` or `failed` keeps its earlier
    #: passages (they are still the best text for those bytes); `status` reports
    #: them as `earlier_attempt_passages`.
    passages: int = 0
    staged_attempt: int | None = None


@dataclass(frozen=True, slots=True)
class NewJob:
    key: JobKey
    size: int
    status: JobStatus
    reason: str | None


@dataclass(frozen=True, slots=True)
class JobOutcome:
    """One finished attempt: the job's new state and, when staged, its passages."""

    status: JobStatus
    reason: str | None
    next_attempt_at: datetime | None
    failure: bool
    result: ExtractionResult | None
    staged: StagedDocument | None
    bytes_read: int
    engine_version: str | None
    started_at: datetime
    finished_at: datetime
    duration_ms: int


# --- retry ------------------------------------------------------------------------


def backoff(failures: int, now: datetime) -> datetime:
    """When the next attempt after `failures` counted failures may run."""
    exponent = max(0, min(failures - 1, 16))
    wait: timedelta = min(BACKOFF_BASE * int(2**exponent), BACKOFF_CAP)
    return now + wait


def due(
    status: JobStatus,
    next_attempt_at: datetime | None,
    reason: str | None,
    *,
    now: datetime,
    ocr_available: bool,
) -> bool:
    """Whether a job may be picked now."""
    if status in (JobStatus.ELIGIBLE, JobStatus.QUEUED):
        return True
    if status not in (JobStatus.DEFERRED, JobStatus.PARTIAL) or next_attempt_at is None:
        return False
    if reason == "ocr_engine_unavailable":
        # Waiting on the engine, not on time: due as soon as it is installed.
        return ocr_available
    return next_attempt_at <= now


# --- scheduling -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Candidate:
    """One due job with its best current observation (the one it will be read from)."""

    project_id: str
    sha256: str
    extractor_id: str
    extractor_version: str
    size: int
    status: JobStatus
    reason: str | None
    drive_id: str
    path: str
    version: str
    workspace_id: str
    #: The observation backs a `verified` binding at this exact local version.
    verified: bool
    #: The observation's version was first seen after the extraction backfill began.
    fresh: bool
    #: Its order in the library's queue (oldest first).
    seen_at: datetime
    failures: int = 0
    attempts: int = 0
    extra: Mapping[str, object] = field(default_factory=dict)

    @property
    def library(self) -> tuple[str, str]:
        return (self.project_id, self.drive_id)

    @property
    def retry(self) -> bool:
        return self.status in (JobStatus.DEFERRED, JobStatus.PARTIAL)

    @property
    def tier(self) -> tuple[int, int, int]:
        return (0 if self.verified else 1, 0 if self.fresh else 1, 1 if self.retry else 0)


def schedule(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Candidates in pick order: by tier, round-robin across libraries within a tier."""
    tiers: dict[tuple[int, int, int], OrderedDict[tuple[str, str], list[Candidate]]] = {}
    for candidate in sorted(
        candidates, key=lambda c: (c.tier, c.library, c.seen_at, c.path, c.sha256)
    ):
        tiers.setdefault(candidate.tier, OrderedDict()).setdefault(candidate.library, []).append(
            candidate
        )
    ordered: list[Candidate] = []
    for tier in sorted(tiers):
        queues = [list(queue) for queue in tiers[tier].values()]
        index = 0
        while any(queues):
            for queue in queues:
                if index < len(queue):
                    ordered.append(queue[index])
            index += 1
            queues = [queue for queue in queues if index < len(queue)]
    return ordered


# --- text decoding ----------------------------------------------------------------

_BOMS: Final = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


class UndecodableError(ValueError):
    """Bytes that are not text (a NUL without a UTF-16/32 byte-order mark)."""


def decode_text(data: bytes) -> tuple[str, str]:
    """`(text, encoding)`: a byte-order mark, else strict UTF-8, else Windows-1252, else Latin-1.

    Deterministic and standard-library only: the files this profile reads are
    plain text, CSV and Markdown written on Windows or macOS. A NUL byte without
    a UTF-16/32 mark means the file is not text.
    """
    for mark, encoding in _BOMS:
        if data.startswith(mark):
            try:
                text = data[len(mark) :].decode(encoding.replace("-sig", ""))
            except UnicodeDecodeError:
                raise UndecodableError("undecodable") from None
            return text, encoding
    if b"\x00" in data:
        raise UndecodableError("binary_content")
    for encoding in ("utf-8", "cp1252"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1"), "latin-1"
