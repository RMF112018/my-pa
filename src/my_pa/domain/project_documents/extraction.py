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
  document; a document that would fit a later pass waits (`BudgetWaitError`).
  WP-PDI-20e (maximal capture): a per-document cap (`max_document_pages`,
  `max_passages`, `max_document_chars`) only paces -- it bounds what one pass
  reads of a document, the rest is read by later passes (`pages N-M: pending`,
  `units N+: pending`), and nothing is ever cut.
* **Staging** (`stage`): extracted units become passages shaped as the PDI-PUB
  CONTENT passages are (`locator` <= 300 chars, `text` <= 20,000 chars, unique
  locator, `extraction_method`, `coverage`), long units split at stable
  offsets (`content.split_passage`) with a `#n` locator suffix. Since
  WP-PDI-20e nothing is truncated: every unit read is staged whole.

Nothing here reads a file, runs a process or calls a model. Extracted text is
untrusted evidence: it is stored, never interpreted.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from my_pa.domain.project_documents.content import MAX_LOCATOR, MAX_TEXT, split_passage

if TYPE_CHECKING:
    from my_pa.domain.project_documents.containers import WalkPart

__all__ = [
    "APPLICATION_DATA",
    "ARCHIVE_ELEVATION",
    "ARCHIVE_LIMITS_EXCEEDED",
    "BINARY_UNRECOGNISED",
    "CHAIN_CHANGED",
    "CHILD_MARGIN_SECONDS",
    "CONTAINER_EXTRACTORS",
    "COUNTED_FAILURES",
    "COVERAGE_COMPLETE",
    "COVERAGE_METADATA_ONLY",
    "COVERAGE_PARTIAL",
    "COVERAGE_UNAVAILABLE",
    "DECRYPTED_SUFFIX",
    "ELEVATED_COMPRESSION_RATIO",
    "EXTRACTION_GAPS",
    "EXTRACTORS",
    "HELD_MEMORY",
    "HELD_PLAN",
    "HOLD_REASONS",
    "IMAGE_EXTRACTORS",
    "IMAGE_UNDECODABLE",
    "IMAGE_UNRENDERABLE",
    "INCOMPLETE_DOWNLOAD",
    "LEASE_SUSPECTED",
    "LEGACY_ENCRYPTED",
    "LEGACY_GAP_CODES",
    "LEGACY_GAP_PATTERN",
    "LEGACY_RESUMABLE",
    "LIMIT_CUT_CODES",
    "LIMIT_DEFERRALS",
    "LIMIT_ONLY_FAILURE_REASONS",
    "MACROS_NOT_EXECUTED",
    "MAX_FAILURES",
    "MAX_NESTING_DEPTH",
    "MAX_TILES",
    "MAX_UNIT_CHARS",
    "MEDIA_FORMAT",
    "MEMORY_FILESYSTEMS",
    "NESTING_DEPTH_EXCEEDED",
    "NOW_READ_PART_CODES",
    "NO_EXTRACTOR",
    "OCR_ENGINE_UNAVAILABLE",
    "OCR_FAILED",
    "OCR_IN_PROGRESS",
    "OCR_METHOD",
    "OCR_REGION_FAILED",
    "OCR_TILE_LIMIT",
    "OCR_TIME_LIMIT",
    "PAGED_EXTRACTORS",
    "PAGES_PENDING",
    "PAGE_CRASHED",
    "PAGE_PENDING_METHOD",
    "PAGE_RENDER_FAILED",
    "PAGE_TOO_LARGE",
    "PASSWORD_REQUIRED",
    "PENDING",
    "PROGRESS_LOCATOR",
    "PROGRESS_METHOD",
    "REROUTABLE_EXTRACTORS",
    "RETRIES_EXHAUSTED",
    "SETTLED",
    "SHORTCUT_FILE",
    "SOURCE_RETRY",
    "STOP_CAUSES",
    "TAKEOFF_PROJECT_FORMAT",
    "UNIT_SEGMENTATION",
    "UNSUPPORTED_ENCRYPTION",
    "AssemblyPlan",
    "BudgetWaitError",
    "Candidate",
    "CheckpointSource",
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
    "OcrWord",
    "PageCheckpoint",
    "PageProgress",
    "PassAllowance",
    "Region",
    "ResumableDocument",
    "ScratchUnavailableError",
    "StagedDocument",
    "StagedPassage",
    "StreamedStaging",
    "Tile",
    "TimedOcrEngine",
    "UndecodableError",
    "Unit",
    "UnitCollector",
    "assemble",
    "backoff",
    "checkpoint_of",
    "checkpoint_profile",
    "clean_text",
    "content_signature",
    "contiguous",
    "decode_text",
    "decrypted_method",
    "due",
    "elevated_archive_limits",
    "holds_legacy_ocr_failure",
    "interleave",
    "is_progress",
    "memory_file_cap",
    "merge_tiles",
    "ocr_cost",
    "ocr_fits_child",
    "ocr_may_start",
    "ocr_plan",
    "page_ranges",
    "partial_reason",
    "pending_gap_pages",
    "pending_of",
    "pending_pages",
    "pending_units_from",
    "placeholder_page",
    "placeholder_unit",
    "plan_assembly",
    "plan_tiles",
    "progress_checkpoint",
    "reduced_ocr_method",
    "resumable_counts",
    "schedule",
    "select_extractor",
    "settled_through",
    "split_progress",
    "stage",
    "stage_stream",
    "staged_gaps",
    "unit_page",
    "units_pending",
    "unsettled_pages",
    "words_text",
]

COVERAGE_COMPLETE: Final = "complete_for_profile"
COVERAGE_PARTIAL: Final = "partial"
COVERAGE_METADATA_ONLY: Final = "metadata_only"
COVERAGE_UNAVAILABLE: Final = "unavailable"

#: A retry waits `BACKOFF_BASE * 2**(n-1)`, at most `BACKOFF_CAP`.
BACKOFF_BASE: Final = timedelta(minutes=15)
BACKOFF_CAP: Final = timedelta(hours=24)
#: Lease expiries in a row after which a job is suspected of killing the pass
#: process: scheduled after every other due job of a pass (WP-PDI-20d corrective 3).
LEASE_SUSPECTED: Final = 2
#: Counted failures before a job is `failed` (`retries_exhausted`). A counted
#: failure is one of `COUNTED_FAILURES` (the extractor or the pass raised after
#: `start`; never a limit, `LIMIT_DEFERRALS`) or a
#: lease that expired while `extracting`; each defers the job with `backoff`, and
#: the `MAX_FAILURES`-th makes it `failed`. Deterministic refusals (`malformed`,
#: `unsupported_encryption`, ...) are `failed` or `unsupported` at once and never
#: retried. WP-PDI-22: a file that needs a password is never one of them
#: (`PASSWORD_REQUIRED`).
MAX_FAILURES: Final = 4
#: The deferral reasons that count towards `MAX_FAILURES`.
#: WP-PDI-20d: a limit (`extraction_timeout`, `resource_limit`) only defers, with
#: backoff: it never counts, so it can never make a job `failed` and drop its
#: checkpoints.
COUNTED_FAILURES: Final = frozenset({"extractor_error"})
#: The reason of a job made `failed` by its `MAX_FAILURES`-th counted failure.
RETRIES_EXHAUSTED: Final = "retries_exhausted"
#: WP-NIX-6: the deferral reasons that are limits under every rule since
#: WP-PDI-20d. A job `failed` (`retries_exhausted`) before that, on attempts
#: deferred only by these, would never have failed today: it is reopened once
#: (`due(..., limit_failure=True)`), its failure count cleared.
LIMIT_ONLY_FAILURE_REASONS: Final = frozenset(
    {"resource_limit", "extraction_timeout", "extraction_stalled"}
)
#: Deferrals caused by a limit: retried with backoff, never counted.
LIMIT_DEFERRALS: Final = frozenset(
    {
        "extraction_timeout",
        "extraction_stalled",
        "resource_limit",
        "lease_expired",
        # WP-PDI-20e: an archive past its safety bounds waits, never `failed`.
        "archive_limits_exceeded",
        # Corrective 2: the checkpoints changed under a streamed staging (a
        # concurrent drop): rolled back, read again at the next pass.
        "chain_changed",
    }
)
#: File systems whose bytes are memory, charged to the container's cgroup.
MEMORY_FILESYSTEMS: Final = frozenset({"tmpfs", "ramfs"})


def memory_file_cap(
    fstype: str | None, fs_bytes: int | None, cgroup_bytes: int | None, headroom: int
) -> int | None:
    """The largest file a scratch in memory can take a copy of, else `None`.

    On `tmpfs`/`ramfs` a copy is memory: at most the file system's size less
    `headroom` (the child's renders and result) and half the container's
    memory limit, never below 0. `None` (no cap) on a disk-backed scratch.
    """
    if fstype not in MEMORY_FILESYSTEMS:
        return None
    caps = [max(0, fs_bytes - headroom)] if fs_bytes is not None else []
    if cgroup_bytes is not None:
        caps.append(cgroup_bytes // 2)
    return min(caps) if caps else None


#: A streamed staging found the checkpoint chain changed under it (`LIMIT_DEFERRALS`).
CHAIN_CHANGED: Final = "chain_changed"
#: An OOXML package past its archive safety bounds (entries, bytes, part size,
#: compression ratio): a `LIMIT_DEFERRALS` deferral, never `failed`.
ARCHIVE_LIMITS_EXCEEDED: Final = "archive_limits_exceeded"
#: WP-PDI-20e corrective 1: a package past its bounds is retried once in an
#: elevated child with the bounds this many times larger
#: (`elevated_archive_limits`); the child's memory limit is the backstop.
ARCHIVE_ELEVATION: Final = 8
#: The compression ratio such a retry admits.
ELEVATED_COMPRESSION_RATIO: Final = 1000
#: A `bytes_changed` or `source_unavailable` deferral is retried after this.
SOURCE_RETRY: Final = timedelta(minutes=15)
#: WP-PDI-22: an encrypted file no configured password opens (or with no password
#: file configured). Never final, never counted: `deferred`, it waits for the
#: owner's password set to change (`due`, by the set's non-secret fingerprint),
#: then is tried again. A password is never recorded anywhere; only which set was
#: tried (`JobRow.password_set`).
PASSWORD_REQUIRED: Final = "password_required"  # noqa: S105 - a reason code, not a password
#: WP-PDI-22: an encryption no password can open here (a PDF security handler
#: pdfium does not implement, an Office "extensible" encryption, an AES zip
#: member): `unsupported`, final -- the only encrypted content that is.
UNSUPPORTED_ENCRYPTION: Final = "unsupported_encryption"
#: WP-PDI-22: the reason an encrypted file was settled `unsupported` under before
#: passwords were read. Migration 36fbb2ff93b7 reopens such jobs once, but a pass
#: of the old code between that migration and the new container settles them so
#: again; `due` therefore keeps reopening them (and the store's `claim` takes
#: them, back to `eligible` if released) -- no code writes it any more.
LEGACY_ENCRYPTED: Final = "encrypted"
#: WP-PDI-22: appended to the method of every unit read from a decrypted file
#: (`decrypted_method`): non-secret provenance, never which password opened it.
DECRYPTED_SUFFIX: Final = "_decrypted"


def decrypted_method(method: str) -> str:
    """The method of a unit read from a decrypted file (`DECRYPTED_SUFFIX`, once)."""
    return method if method.endswith(DECRYPTED_SUFFIX) else method + DECRYPTED_SUFFIX


_CONTROL: Final = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_SURROGATE: Final = re.compile("[\ud800-\udfff]")
_PLACEHOLDER: Final = re.compile(r"page ([1-9][0-9]{0,6})")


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
    #: No real parser for this format, or an encryption no password opens here
    #: (`unsupported_encryption`; WP-PDI-22: a file that needs a password waits,
    #: `deferred` `password_required`).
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
    # WP-NIX-6: v2 so every unread file takes today's reason once (a `.mov` that
    # an older pass left `unknown_format` is now `media_format`).
    "none": Extractor("none", "pdi-none-v2", "none"),
    # WP-PDI-25 (extended formats, `select_extractor(..., extended=True)` only):
    # each route a file newly takes is its own id and version, so switching the
    # extended formats on re-queues exactly the files whose route changed.
    "docm": Extractor("docm", "pdi-docm-v1", "ooxml_wordprocessing"),
    "xlsm": Extractor("xlsm", "pdi-xlsm-v1", "ooxml_spreadsheet_cached_values"),
    "pptm": Extractor("pptm", "pdi-pptm-v1", "ooxml_presentation"),
    "msg": Extractor("msg", "pdi-msg-v1", "outlook_message"),
    "xlsb": Extractor("xlsb", "pdi-xlsb-v1", "xlsb_cached_values"),
    "zip": Extractor("zip", "pdi-zip-v1", "zip_members"),
    "xer": Extractor("xer", "pdi-xer-v1", "p6_xer_tables"),
    "mpp": Extractor("mpp", "pdi-mpp-v1", "mpxj_project"),
    "markup": Extractor("markup", "pdi-markup-v1", "text_decode"),
    "html": Extractor("html", "pdi-html-v1", "html_text"),
    "sniff": Extractor("sniff", "pdi-sniff-v1", "text_decode"),
    "gif": Extractor("gif", "pdi-gif-v1", "ocr_tesseract"),
    # Part B: legacy binary Office converted to OOXML by headless LibreOffice.
    "doc": Extractor("doc", "pdi-doc-v1", "ooxml_wordprocessing_converted"),
    "xls": Extractor("xls", "pdi-xls-v1", "ooxml_spreadsheet_cached_values_converted"),
    "ppt": Extractor("ppt", "pdi-ppt-v1", "ooxml_presentation_converted"),
    # WP-NIX-6: HEIC/HEIF photos, decoded to PNG (libheif `heif-convert`) and OCR'd;
    # `.dat` read as text when it is text, else labelled `application_data`.
    "heif": Extractor("heif", "pdi-heif-v1", "ocr_tesseract"),
    "appdata": Extractor("appdata", "pdi-appdata-v1", "text_decode"),
}
#: The extractor of every file no real parser here reads.
NO_EXTRACTOR: Final = EXTRACTORS["none"]
#: The modality of an OCR'd page or image.
OCR_METHOD: Final = "ocr_tesseract"


def reduced_ocr_method(*, dpi: int | None = None, percent: int | None = None) -> str:
    """The method of a page recognised below its full resolution (WP-PDI-20e).

    `ocr_tesseract_at_NNdpi` for a PDF page rendered under `ocr_dpi` (one too
    large for `max_page_pixels`, or a reduced-scale plan, `pdf.page_plan`);
    `ocr_tesseract_at_NNpct` for an image scaled down to fit. Recorded per page,
    on its unit and staged passages, so the lower fidelity is visible.
    """
    if dpi is not None:
        return f"{OCR_METHOD}_at_{dpi}dpi"
    return f"{OCR_METHOD}_at_{percent}pct"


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


#: WP-PDI-25: the routes the extended formats add (`select_extractor(..., extended=True)`).
#: Add-ins (`.xlam`, `.ppam`), drawings and `.7z`/`.rar` stay unsupported.
_EXTENDED_BY_SUFFIX: Final[Mapping[str, str]] = {
    **dict.fromkeys((".docm", ".dotm"), "docm"),
    **dict.fromkeys((".xlsm", ".xltm"), "xlsm"),
    **dict.fromkeys((".pptm", ".potm", ".ppsm"), "pptm"),
    ".msg": "msg",
    ".xlsb": "xlsb",
    ".zip": "zip",
    ".xer": "xer",
    ".mpp": "mpp",
    **dict.fromkeys((".json", ".xml", ".url"), "markup"),
    **dict.fromkeys((".html", ".htm"), "html"),
    ".gif": "gif",
    **dict.fromkeys((".doc", ".dot"), "doc"),
    **dict.fromkeys((".xls", ".xlt"), "xls"),
    **dict.fromkeys((".ppt", ".pot"), "ppt"),
    # WP-NIX-6: iPhone photos; `.jfif`/`.jpe` are JPEG by another name; `.dat` is
    # an application's own data (Revit backup parts and the like) unless text.
    **dict.fromkeys((".heic", ".heif", ".hif"), "heif"),
    **dict.fromkeys((".jfif", ".jpe"), "image"),
    ".dat": "appdata",
}
#: WP-NIX-6: files that are not documents, labelled with a closed reason (with the
#: extended formats only), never read: owner 2026-12-23, video and audio are
#: labelled media, not transcribed.
MEDIA_FORMAT: Final = "media_format"
#: WP-NIX-6: OOXML parts that were gaps and are read now (charts, SmartArt, Excel
#: threaded comments, sheet text boxes). A `partial` job whose reason or gaps
#: name one is read once more (`due`); a part that still does not parse is
#: recorded `*_unreadable`, never one of these, so it is reopened only once.
NOW_READ_PART_CODES: Final = frozenset(
    {
        "chart_not_extracted",
        "smartart_not_extracted",
        "threaded_comments_not_extracted",
        "drawing_text_not_extracted",
    }
)
#: A `.dat` that is not text: an application's own data (Revit backup parts).
APPLICATION_DATA: Final = "application_data"
SHORTCUT_FILE: Final = "shortcut_file"
INCOMPLETE_DOWNLOAD: Final = "incomplete_download"
#: An On-Screen Takeoff project (`.osp`, a Cabinet archive of the tool's own data).
TAKEOFF_PROJECT_FORMAT: Final = "takeoff_project_format"
_LABELLED_SUFFIX: Final[Mapping[str, str]] = {
    **dict.fromkeys(
        (
            ".mov",
            ".mp4",
            ".m4v",
            ".avi",
            ".wmv",
            ".mkv",
            ".webm",
            ".mpg",
            ".mpeg",
            ".3gp",
            ".mts",
            ".mp3",
            ".m4a",
            ".wav",
            ".aac",
            ".wma",
            ".flac",
            ".ogg",
            ".aif",
            ".aiff",
        ),
        MEDIA_FORMAT,
    ),
    ".lnk": SHORTCUT_FILE,
    **dict.fromkeys((".crdownload", ".part", ".download"), INCOMPLETE_DOWNLOAD),
    ".osp": TAKEOFF_PROJECT_FORMAT,
}
#: WP-PDI-25: an unknown suffix whose bytes are not decodable text (`sniff`).
BINARY_UNRECOGNISED: Final = "binary_unrecognised"
#: WP-PDI-25: how deep containers (`.msg` attachments, `.zip` members) nest.
MAX_NESTING_DEPTH: Final = 3
#: WP-PDI-25: a container member nested deeper than `MAX_NESTING_DEPTH` (a gap).
NESTING_DEPTH_EXCEEDED: Final = "nesting_depth_exceeded"
#: WP-PDI-25: a macro-enabled package's VBA project, never executed (a gap).
MACROS_NOT_EXECUTED: Final = "macros_not_executed"


def _suffix(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return name[dot:].lower() if dot > 0 else ""


#: WP-NIX-6: the single-file extractors a file may be re-routed to by its bytes
#: when the one its name selects finds a different format inside.
REROUTABLE_EXTRACTORS: Final = frozenset({"pdf", "image", "gif", "heif"})
#: ISO base media `ftyp` brands of HEIF/HEIC images (anything else is media).
_HEIF_BRANDS: Final = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis"}
)
#: The pseudo-extractor `content_signature` names for audio or video bytes.
MEDIA_SIGNATURE: Final = "media"


def content_signature(head: bytes) -> str | None:
    """The extractor the first bytes of a file name, or `None` (WP-NIX-6).

    Read from the format's own magic only, so a `.pdf` that is a PNG, or a
    `.JPG` an iPhone wrote as HEIC, is read by the reader of what it is:
    `pdf`, `image` (PNG, JPEG, TIFF), `gif`, `heif`, or `media`
    (`MEDIA_SIGNATURE`: other ISO base media, RIFF AVI/WAVE, MP3, Matroska).
    Nothing else is guessed.
    """
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"II*\x00", b"MM\x00*")):
        return "image"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "heif" if head[8:12] in _HEIF_BRANDS else MEDIA_SIGNATURE
    if head.startswith(b"RIFF") and head[8:12] in (b"AVI ", b"WAVE"):
        return MEDIA_SIGNATURE
    if head.startswith((b"ID3", b"\x1aE\xdf\xa3")):
        return MEDIA_SIGNATURE
    return None


def select_extractor(path: str, *, extended: bool = False) -> tuple[Extractor, str | None]:
    """The extractor for `path` by its suffix, and the unsupported reason (or `None`).

    WP-PDI-25: `extended` (`MY_PA_PDI_EXTRACTION_EXTENDED_FORMATS_ENABLED`) adds
    the extended routes (`_EXTENDED_BY_SUFFIX`) and sends every suffix that was
    `unknown_format` to `sniff` (its bytes decide: text, or `binary_unrecognised`).
    Off, the routing is exactly the routing before WP-PDI-25. Never a folder or
    path rule: only the file name's suffix. WP-NIX-6 (extended only): media,
    shortcuts, partial downloads and takeoff projects are labelled, never read.
    """
    suffix = _suffix(path)
    chosen = _BY_SUFFIX.get(suffix)
    if chosen is not None:
        return EXTRACTORS[chosen], None
    if extended:
        label = _LABELLED_SUFFIX.get(suffix)
        if label is not None:
            return NO_EXTRACTOR, label
        routed = _EXTENDED_BY_SUFFIX.get(suffix)
        if routed is not None:
            return EXTRACTORS[routed], None
        if suffix not in _UNSUPPORTED_SUFFIX:
            return EXTRACTORS["sniff"], None
    return NO_EXTRACTOR, _UNSUPPORTED_SUFFIX.get(suffix, "unknown_format")


# --- units, results and limits ------------------------------------------------------


def route_rank(path: str, extractor_id: str) -> int:
    """How well a job of `extractor_id` stands for the file at `path` (lowest first).

    The same bytes can hold jobs of several extractors: a file the extended
    formats newly route keeps its old `none` job, and two files of the same
    bytes can differ in suffix. Readers show the job of the extractor the
    file's own name selects (`0`), then any other that reads it (`1`), and a
    `none` job only when there is no other (`2`).
    """
    if extractor_id == NO_EXTRACTOR.extractor_id:
        return 2
    return 0 if extractor_id == select_extractor(path, extended=True)[0].extractor_id else 1


@dataclass(frozen=True, slots=True)
class Unit:
    """One located unit of extracted text (a page, a paragraph run, a row block, a slide)."""

    locator: str
    text: str
    method: str
    #: Mean word confidence (0-100) when the unit was OCR'd and the engine gave one.
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class OcrWord:
    """One recognised word with its box in the image and its line (WP-PDI-20)."""

    text: str
    left: int
    top: int
    width: int
    height: int
    #: `(block, paragraph, line)`: the engine's reading-order line key.
    line: tuple[int, int, int]
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class OcrPage:
    """One recognised page: its text and the engine's mean word confidence."""

    text: str
    confidence: float | None
    #: The words with their boxes, when the engine reports them (Tesseract's TSV
    #: does): tiled OCR keeps each word once, by where its centre falls.
    words: tuple[OcrWord, ...] = ()


class OcrEngine(Protocol):
    """The OCR port (`infrastructure.document_extraction.tesseract.TesseractOcr`)."""

    @property
    def available(self) -> bool: ...

    @property
    def version(self) -> str | None: ...

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage: ...


class TimedOcrEngine(OcrEngine, Protocol):
    """An engine that bounds each recognition (WP-PDI-20d; `TesseractOcr`).

    `timeout` shortens one recognition's limit (a sub-tile's, `raster.sub_timeout`).
    It is passed only where recognitions are bounded (`ocr_seconds > 0`: in the
    extraction child, whose engine is `TesseractOcr`), so an in-process engine
    that bounds nothing need not accept it.
    """

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage: ...


#: The most characters one unit holds (WP-PDI-20e): a longer one (a text file's
#: single enormous line) is kept as consecutive units, `(part N)`, never cut. Fixed,
#: so a unit's ordinal never depends on a pacing setting; it also bounds what one
#: unit adds to a child's result past the pass's share (`isolated._result_bound`).
MAX_UNIT_CHARS: Final = 16 * 1024 * 1024
#: Pages (or a member) that need OCR while no engine is installed: due once it is.
OCR_ENGINE_UNAVAILABLE: Final = "ocr_engine_unavailable"
#: The reason of a `partial` result whose gaps name no code (WP-PDI-20e).
EXTRACTION_GAPS: Final = "extraction_gaps"
#: Reasons and gap codes a limit recorded before WP-PDI-20e, when a per-document
#: cap cut content (`page_limit`: pages past `max_document_pages` never read;
#: `document_limit`: passages or characters past the cap): such a job is reopened
#: once and read on to the end, the caps now only pacing it (`due`).
LIMIT_CUT_CODES: Final = frozenset({"page_limit", "document_limit"})


@dataclass(frozen=True, slots=True)
class ExtractionLimits:
    """Per-document bounds (`MY_PA_PDI_EXTRACTION_*`, and fixed parser bounds).

    WP-PDI-20e: `max_document_pages`, `max_passages` and `max_document_chars` are
    what one pass reads of one document (pacing), never how much of it is kept.
    """

    max_document_pages: int = 2000
    max_document_ocr_pages: int = 50
    max_passages: int = 5000
    max_passage_chars: int = MAX_TEXT
    max_document_chars: int = 2_000_000
    #: Below this many visible characters a PDF page is treated as having no text layer.
    min_page_text_chars: int = 16
    #: OCR rendering: DPI. A page (or image) of at most `max_ocr_pixels` is
    #: recognised whole; a larger one (WP-PDI-20) is rendered at `ocr_dpi` and
    #: recognised in overlapping tiles of at most `ocr_tile_pixels` each
    #: (`plan_tiles`), up to `max_page_pixels` in all. A larger image is a gap
    #: (`page_too_large`); a larger PDF page is rendered down to `max_page_pixels`.
    ocr_dpi: int = 200
    max_ocr_pixels: int = 40_000_000
    #: Covers an Arch-E sheet (36 x 48 in, about 69 MP at 200 dpi) with margin.
    max_page_pixels: int = 100_000_000
    ocr_tile_pixels: int = 16_000_000
    #: Pixels neighbouring tiles share (the overlap band, about 0.6 in at 200
    #: dpi). A word cut by one tile's edge is whole in its neighbour only when it
    #: reaches at most `ocr_tile_overlap // 2` pixels past their core boundary.
    ocr_tile_overlap: int = 128
    #: The time bounds of OCR in an extraction child (WP-PDI-20; set by the
    #: isolation adapter, `0` in process: unbounded). One recognition (a page or a
    #: tile) takes at most `ocr_seconds`; a recognition may start at most
    #: `ocr_window_seconds` after the child starts, or the child is killed. A page
    #: of `n` recognitions therefore starts only with `(n - 1) * ocr_seconds` to
    #: spare (`ocr_may_start`), and one that could never fit is a gap
    #: (`ocr_time_limit`, `ocr_fits_child`).
    ocr_seconds: int = 0
    ocr_window_seconds: int = 0
    #: Archive (OOXML) bounds: entries, decompressed bytes in all and per part, ratio.
    max_archive_entries: int = 10_000
    max_archive_bytes: int = 512 * 1024 * 1024
    max_part_bytes: int = 256 * 1024 * 1024
    max_compression_ratio: int = 200
    #: Text units are packed into passages of about this many characters, and of
    #: at most this many paragraphs, rows or lines (so empty units still flush).
    target_passage_chars: int = 4000
    max_block_units: int = 500
    #: WP-PDI-26: `1` adds a PDF's ruled vector schedules as one unit per row
    #: (`schedules`), `0` (the default) leaves PDF units as before. An int, as
    #: every limit crosses to the extraction child as one. Part of a PDF's
    #: `checkpoint_profile` only when on, so off changes no stored checkpoint.
    schedule_tables: int = 0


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
    #: Paged extraction of a page window (WP-PDI-20): the last page settled, every
    #: page from the window's first to here extracted or a settled gap (`None`
    #: when not windowed). Pages after it are not checkpointed.
    done_through: int | None = None
    #: What OCR recovery did (WP-PDI-20d, `raster.RasterText.events`): counts by
    #: name, such as `failed_ocr_timeout`, `split`, `region_lost`; the service
    #: adds them to its run counts as `ocr_<name>`.
    ocr_events: tuple[tuple[str, int], ...] = ()
    #: A page whose OCR was left unfinished (WP-PDI-20d): what was read of it and
    #: what is still to read, resumed by a later window (`PageProgress`). Its page
    #: is `done_through + 1`.
    progress: PageProgress | None = None
    #: A container's walk (WP-PDI-25): what became of each open item the call was
    #: given (`containers.WalkPart`); `None` when the container was not read.
    walk: tuple[WalkPart, ...] | None = None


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

    def grant_pages_upto(self, wanted: int) -> int:
        """Up to `wanted` pages of what is left, never waiting (resumable extraction)."""
        granted = max(0, min(wanted, self.pages - self.used_pages))
        self.used_pages += granted
        return granted

    def take_ocr(self, units: int) -> bool:
        """Spend `units` OCR units (a page's tiles) if they are all left."""
        if units > self.ocr_pages - self.used_ocr_pages:
            return False
        self.used_ocr_pages += units
        return True

    def spend_ocr(self, units: int) -> int:
        """Spend up to `units` OCR units, never waiting; the number spent (WP-PDI-20d)."""
        spent = max(0, min(units, self.ocr_pages - self.used_ocr_pages))
        self.used_ocr_pages += spent
        return spent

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
    """Collects one pass's share of an extractor's units (WP-PDI-20e: limits pace).

    Every non-empty unit is numbered in document order (its ordinal, from 1).
    Units before `start` were read by an earlier pass: they are skipped (parsed,
    not kept). From `start` units are kept until the pass's share is reached --
    `limits.max_passages` units or `limits.max_document_chars` characters, or
    the ordinal `end` -- and the next unit is not taken: `add` returns `False`,
    `more` is set, the extractor stops and a later pass resumes at that unit
    (`done_through + 1`). Nothing is cut: a unit is kept whole (one over
    `MAX_UNIT_CHARS` is kept as consecutive units, `(part N)`), and at least one
    unit is always kept, so every pass makes way. A paged extractor's window
    (`gate=False`) never stops inside a page: `add` keeps every unit, and the
    window asks `full` between pages, before reading the next.

    `pulse` (corrective 1) is called for every unit offered, skipped ones too:
    an extractor in a child passes its heartbeat (throttled there), so a long
    parse -- even of units an earlier pass already read -- is never taken for
    a stalled child.
    """

    def __init__(
        self,
        limits: ExtractionLimits,
        *,
        start: int = 1,
        end: int | None = None,
        gate: bool = True,
        pulse: Callable[[], None] | None = None,
    ) -> None:
        if start < 1 or (end is not None and end < start):
            raise ValueError("a unit window starts at 1 or later and ends at or after its start")
        self.limits = limits
        self.units: list[Unit] = []
        self.chars = 0
        self.more = False
        self.start = start
        self.end = end
        self.windowed = start > 1 or end is not None
        self.gate = gate
        self.pulse = pulse
        self._ordinal = 0
        self._locators: set[str] = set()

    @classmethod
    def of(
        cls,
        limits: ExtractionLimits,
        window: tuple[int, int] | None,
        pulse: Callable[[], None] | None = None,
    ) -> UnitCollector:
        """A collector of the unit `window` (`(first, last)` ordinals), or unwindowed."""
        if window is None:
            return cls(limits, pulse=pulse)
        return cls(limits, start=window[0], end=window[1], pulse=pulse)

    @property
    def full(self) -> bool:
        """The pass's share is taken (never before the first unit kept)."""
        return bool(self.units) and (
            len(self.units) >= self.limits.max_passages
            or self.chars >= self.limits.max_document_chars
            or (self.end is not None and self._ordinal >= self.end)
        )

    @property
    def done_through(self) -> int | None:
        """The ordinal of the last unit kept (`start - 1` if none); `None` unwindowed."""
        return self.start - 1 + len(self.units) if self.windowed else None

    def add(self, locator: str, text: str, method: str, confidence: float | None = None) -> bool:
        if self.pulse is not None:
            self.pulse()
        cleaned = clean_text(text)
        if not cleaned.strip():
            return True
        if locator in self._locators:
            raise ValueError("duplicate_locator")
        self._locators.add(locator)
        for number, at in enumerate(range(0, len(cleaned), MAX_UNIT_CHARS), start=1):
            name = locator if number == 1 else f"{locator} (part {number})"
            piece = cleaned[at : at + MAX_UNIT_CHARS]
            if self.gate and self.full:
                self.more = True
                return False
            self._ordinal += 1
            if self._ordinal < self.start:
                continue
            self.units.append(Unit(name, piece, method, confidence))
            self.chars += len(piece)
        return True


def elevated_archive_limits(limits: ExtractionLimits) -> ExtractionLimits:
    """`limits` with the archive bounds of an elevated retry (corrective 1).

    Entries, declared bytes and part size `ARCHIVE_ELEVATION` times larger and
    the compression ratio `ELEVATED_COMPRESSION_RATIO` (never lower than it
    was): a package still past these is held, deferred with a visible gap.
    """
    return replace(
        limits,
        max_archive_entries=limits.max_archive_entries * ARCHIVE_ELEVATION,
        max_archive_bytes=limits.max_archive_bytes * ARCHIVE_ELEVATION,
        max_part_bytes=limits.max_part_bytes * ARCHIVE_ELEVATION,
        max_compression_ratio=max(limits.max_compression_ratio, ELEVATED_COMPRESSION_RATIO),
    )


def partial_reason(gaps: Sequence[str], *, more: bool = False) -> str | None:
    """The closed reason of a partial result.

    `pages_pending` when units are left for a later pass (`more`, WP-PDI-20e),
    else its first gap's code, else `extraction_gaps` for gaps with no code
    (never `document_limit` any more: no limit cuts content, and that reason
    reopens a job, `due`).
    """
    if more:
        return PAGES_PENDING
    for gap in gaps:
        code = gap.rsplit(": ", 1)[-1].strip()
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            return code
    return EXTRACTION_GAPS if gaps else None


def clean_text(text: str) -> str:
    """Newlines normalized; NUL and other control characters (except tab, newline) removed.

    A lone UTF-16 surrogate, which no encoding can store, becomes U+FFFD (WP-PDI-25).
    """
    cleaned = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return _SURROGATE.sub("\ufffd", cleaned)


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


# --- tiled OCR of large rasters (WP-PDI-20) ---------------------------------------

#: The most tiles one page is cut into (a guard; `max_page_pixels` over
#: `ocr_tile_pixels` keeps real pages far below it).
MAX_TILES: Final = 256
#: An image over `max_page_pixels` before WP-PDI-20b (or one that could not be
#: tiled). No longer recorded: such an image is rendered scaled down to the cap,
#: and one that cannot be rendered is `image_unrenderable`. A `partial` job with
#: this reason is legacy-resumable (`LEGACY_RESUMABLE`).
PAGE_TOO_LARGE: Final = "page_too_large"
#: An image page WP-PDI-20b could not render for OCR (a layout its PDF wrapper
#: does not carry, such as alpha). No longer recorded: since WP-PDI-20c such a
#: layout is decoded by Pillow, and a page neither can decode is
#: `image_undecodable`. A `partial` job with this reason is legacy-resumable
#: (`LEGACY_RESUMABLE`), so each is tried once more.
IMAGE_UNRENDERABLE: Final = "image_unrenderable"
#: An image page that cannot be decoded for OCR (WP-PDI-20c): a layout neither the
#: PDF wrapper nor Pillow decodes, a decode over the render budget, a raster
#: pdfium refuses, or a degenerate size. Settled: the same bytes would fail the
#: same way again, so it must never join `LEGACY_RESUMABLE`.
IMAGE_UNDECODABLE: Final = "image_undecodable"
#: A page whose recognitions could never finish in one extraction child. No longer
#: recorded (WP-PDI-20d corrective: a limit only defers; such a page is read on
#: across children); a `partial` job holding it is legacy-resumable.
OCR_TIME_LIMIT: Final = "ocr_time_limit"
#: A page whose recognitions cost more than one document may spend in a pass. No
#: longer recorded (it is charged that most and paced); legacy-resumable.
OCR_TILE_LIMIT: Final = "ocr_tile_limit"
#: A page whose recognition failed before WP-PDI-20d: one failed tile discarded
#: the whole page. No longer recorded; a `partial` job with it is legacy-resumable
#: (`LEGACY_RESUMABLE`), so it is read once more by the sub-tile recovery.
OCR_FAILED: Final = "ocr_failed"
#: A page with a region no recognition could read even in sub-tiles (WP-PDI-20d,
#: `raster.recognize_raster`): every word read elsewhere on it is kept. Settled.
OCR_REGION_FAILED: Final = "ocr_region_failed"
#: A PDF page pdfium could not render or plan for OCR (WP-PDI-20d; recorded as
#: `ocr_failed` before). Settled: the same bytes render the same way.
PAGE_RENDER_FAILED: Final = "page_render_failed"


@dataclass(frozen=True, slots=True)
class Tile:
    """One tile of a page raster: the extent recognised and the core it owns.

    Both are half-open pixel rectangles of the page raster. Cores partition the
    page; an extent reaches `overlap // 2` pixels past each inner edge of its
    core, so neighbours share an `overlap` band. A word cut by one tile's edge is
    whole in the neighbour only if it reaches at most `overlap // 2` pixels past
    their core boundary; a longer word is cut in both. A word is kept by the one
    tile whose core holds the centre of its box (`merge_tiles`).
    """

    row: int
    column: int
    left: int
    top: int
    right: int
    bottom: int
    core_left: int
    core_top: int
    core_right: int
    core_bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def pixels(self) -> int:
        return self.width * self.height

    def owns(self, x: int, y: int) -> bool:
        return self.core_left <= x < self.core_right and self.core_top <= y < self.core_bottom


def _span(size: int, parts: int, half: int) -> int:
    """The widest extent of `parts` cores over `size` pixels, each grown by `half` inside."""
    core = -(-size // parts)
    return min(size, core + (2 * half if parts > 2 else half if parts == 2 else 0))


def plan_tiles(width: int, height: int, *, tile_pixels: int, overlap: int) -> tuple[Tile, ...]:
    """The tiles of a `width x height` raster, row by row, each within `tile_pixels`.

    The fewest tiles that fit, then the squarest; deterministic. `ValueError`
    when no grid of at most `MAX_TILES` fits (the caller's `page_too_large`).
    """
    if width < 1 or height < 1 or tile_pixels < 1:
        raise ValueError("raster_invalid")
    half = max(0, overlap // 2)
    best: tuple[int, int, int, int] | None = None
    for columns in range(1, min(width, MAX_TILES) + 1):
        if best is not None and columns > best[0]:
            break
        tile_width = _span(width, columns, half)
        room = tile_pixels // tile_width
        if room < 1:
            continue
        rows = next(
            (
                count
                for count in range(1, min(height, MAX_TILES // columns) + 1)
                if _span(height, count, half) <= room
            ),
            None,
        )
        if rows is None:
            continue
        key = (columns * rows, abs(tile_width - _span(height, rows, half)), columns, rows)
        if best is None or key < best:
            best = key
    if best is None:
        raise ValueError("tiles_exceed_limit")
    _total, _shape, columns, rows = best
    xs = [width * k // columns for k in range(columns + 1)]
    ys = [height * k // rows for k in range(rows + 1)]
    return tuple(
        Tile(
            row=row,
            column=column,
            left=max(0, xs[column] - half),
            top=max(0, ys[row] - half),
            right=min(width, xs[column + 1] + half),
            bottom=min(height, ys[row + 1] + half),
            core_left=xs[column],
            core_top=ys[row],
            core_right=xs[column + 1],
            core_bottom=ys[row + 1],
        )
        for row in range(rows)
        for column in range(columns)
    )


def ocr_plan(width: int, height: int, limits: ExtractionLimits) -> tuple[Tile, ...] | None:
    """How a `width x height` raster is recognised: `()` whole, its tiles, or `None` (a gap).

    At most `max_ocr_pixels`: whole, as before WP-PDI-20. Up to `max_page_pixels`:
    tiles of at most `min(ocr_tile_pixels, max_ocr_pixels)` each. Larger, or
    untileable: `None` (the caller renders a larger raster scaled down to
    `max_page_pixels` first, WP-PDI-20b).
    """
    if width < 1 or height < 1:
        return None
    pixels = width * height
    if pixels <= limits.max_ocr_pixels:
        return ()
    if pixels > limits.max_page_pixels:
        return None
    cap = min(limits.ocr_tile_pixels, limits.max_ocr_pixels)
    try:
        return plan_tiles(width, height, tile_pixels=cap, overlap=limits.ocr_tile_overlap)
    except ValueError:
        return None


def ocr_cost(tiles: Sequence[Tile], limits: ExtractionLimits) -> int:
    """The OCR allowance one page spends: one unit per recognition (each tile counts).

    A page costing more than `max_document_ocr_pages` never fits a document's
    share of a pass; the extractors make it an `ocr_tile_limit` gap.
    """
    return max(1, len(tiles))


def ocr_fits_child(recognitions: int, limits: ExtractionLimits) -> bool:
    """Whether a page of `recognitions` can ever finish in one extraction child."""
    if limits.ocr_window_seconds <= 0:
        return True
    return (recognitions - 1) * limits.ocr_seconds < limits.ocr_window_seconds


def ocr_may_start(
    now: float, deadline: float | None, remaining: int, limits: ExtractionLimits
) -> bool:
    """Whether the next of `remaining` recognitions of a page may start before `deadline`.

    Each recognition takes at most `ocr_seconds`, so the next one may start only
    if the ones after it still could before `deadline` (the last moment one may
    start). With `remaining == 1` this is the plain `now < deadline`.
    """
    if deadline is None:
        return True
    return now + (remaining - 1) * limits.ocr_seconds < deadline


def words_text(words: Sequence[OcrWord]) -> str:
    """Words as text: each line's words in order, a blank line between paragraphs."""
    lines: dict[tuple[int, int, int], list[str]] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word.text)
    paragraphs: list[str] = []
    previous: tuple[int, int] | None = None
    for key in sorted(lines):
        if previous is not None and key[:2] != previous:
            paragraphs.append("")
        paragraphs.append(" ".join(lines[key]))
        previous = key[:2]
    return "\n".join(paragraphs)


def merge_tiles(pieces: Sequence[tuple[Tile, OcrPage]]) -> OcrPage:
    """The tiles' text in reading order, the overlap band kept once (`Tile`).

    Tiles top to bottom, each row left to right; within a tile the engine's own
    reading order. A word is kept only by the tile whose core holds its centre
    (in page coordinates). A tile whose engine reported no word boxes
    contributes its text whole. The confidence is the mean over the kept words.
    """
    texts: list[str] = []
    confidences: list[float] = []
    kept_words: list[OcrWord] = []
    for index, (tile, page) in enumerate(
        sorted(pieces, key=lambda piece: (piece[0].row, piece[0].column))
    ):
        if not page.words:
            if page.text.strip():
                texts.append(page.text)
            if page.confidence is not None:
                confidences.append(page.confidence)
            continue
        kept = [
            word
            for word in page.words
            if tile.owns(
                tile.left + word.left + word.width // 2, tile.top + word.top + word.height // 2
            )
        ]
        for word in kept:
            if word.confidence is not None and word.confidence >= 0:
                confidences.append(word.confidence)
            kept_words.append(
                OcrWord(
                    word.text,
                    tile.left + word.left,
                    tile.top + word.top,
                    word.width,
                    word.height,
                    # Lines keyed by tile first: page reading order is tile order.
                    (index * 1_000_000 + word.line[0], word.line[1], word.line[2]),
                    word.confidence,
                )
            )
        text = words_text(kept)
        if text.strip():
            texts.append(text)
    mean = round(sum(confidences) / len(confidences), 2) if confidences else None
    return OcrPage(text="\n\n".join(texts), confidence=mean, words=tuple(kept_words))


# --- a page read in part (WP-PDI-20d) --------------------------------------------------

#: A region of a page's raster: its path (the planned tile's index, then each
#: sub-tile's index in its parent's grid, which orders regions in reading order),
#: and the tile itself, in page-raster pixels.
Region = tuple[tuple[int, ...], Tile]


@dataclass(frozen=True, slots=True)
class PageProgress:
    """One page's OCR so far: every region read, every region still to read, and lost.

    A page's regions are its planned tiles and, for a tile whose recognition
    failed, the sub-tiles it was split into (`raster`). A page left unfinished
    (out of pass time, child window or engine) keeps everything read, and a
    later window resumes it from `pending` (breadth first, in order): a page's
    reads are never thrown away and every attempt adds to them. `lost` are
    regions no recognition could read at the deepest split (settled). `reads`
    counts recognitions over every attempt, so progress is visibly monotonic.
    `stalled` names the pending region whose recognition never returned (the
    extraction child was stopped in it, B: its journal), and `cause` why:
    `ocr_stalled` (its heartbeats stopped) or `ocr_interrupted` (any other end:
    a resource limit, a crash, the ceiling). The resume splits that region
    instead of reading it whole again; at the deepest level it is never lost
    for an interruption, and for a stall only once it stalled before
    (`strikes`: regions that already failed once at the deepest level and wait
    to be read again by a later child). A progress with no region at all marks
    a page a child was stopped on outside any recognition: it is read fresh.

    WP-PDI-20d corrective 2: a page whose attempt ended in a way only a later
    attempt can fix is *held* (`held`, one of `HOLD_REASONS`): the document's
    other pages are read past it and it is retried on its own, not before
    `not_before`; `idle` counts its attempts in a row that read nothing more (the
    backoff), `crashes` the children that died on it outside any recognition (a
    second settles it alone as `page_render_failed`).

    Corrective 5: `elevate` marks a page a normal child ran out of memory on
    (`held_memory`): every later attempt on it runs alone in an elevated child.
    """

    page: int
    read: tuple[tuple[tuple[int, ...], Tile, OcrPage], ...] = ()
    pending: tuple[tuple[tuple[int, ...], Tile, int], ...] = ()
    lost: tuple[Region, ...] = ()
    reads: int = 0
    stalled: tuple[int, ...] | None = None
    cause: str | None = None
    strikes: tuple[tuple[int, ...], ...] = ()
    held: str | None = None
    idle: int = 0
    crashes: int = 0
    not_before: datetime | None = None
    elevate: bool = False

    @property
    def fresh(self) -> bool:
        """No region read, queued or lost: the page is read from the start."""
        return not (self.read or self.pending or self.lost)

    def to_json(self) -> dict[str, object]:
        """A JSON-ready form (the extraction child's result, the checkpoint row)."""
        return {
            "page": self.page,
            "read": [
                [list(path), _tile_json(tile), _page_json(page)] for path, tile, page in self.read
            ],
            "pending": [
                [list(path), _tile_json(tile), depth] for path, tile, depth in self.pending
            ],
            "lost": [[list(path), _tile_json(tile)] for path, tile in self.lost],
            "reads": self.reads,
            "stalled": None if self.stalled is None else list(self.stalled),
            "cause": self.cause,
            "strikes": [list(path) for path in self.strikes],
            "held": self.held,
            "idle": self.idle,
            "crashes": self.crashes,
            "not_before": None if self.not_before is None else self.not_before.isoformat(),
            "elevate": self.elevate,
        }

    @staticmethod
    def from_json(value: object) -> PageProgress:
        """The inverse of `to_json`; `ValueError` on anything malformed."""
        if not isinstance(value, dict):
            raise ValueError("progress")
        try:
            return PageProgress(
                page=_int(value["page"], 1),
                read=tuple(
                    (_path(path), _tile(tile), _page(page)) for path, tile, page in value["read"]
                ),
                pending=tuple(
                    (_path(path), _tile(tile), _int(depth, 0))
                    for path, tile, depth in value["pending"]
                ),
                lost=tuple((_path(path), _tile(tile)) for path, tile in value["lost"]),
                reads=_int(value["reads"], 0),
                # Absent in a row written before the journal (no region stalled).
                stalled=None if value.get("stalled") is None else _path(value["stalled"]),
                cause=_cause(value.get("cause")),
                strikes=tuple(_path(path) for path in value.get("strikes", ())),
                held=_held(value.get("held")),
                idle=_int(value.get("idle", 0), 0),
                crashes=_int(value.get("crashes", 0), 0),
                not_before=_instant(value.get("not_before")),
                elevate=_flag(value.get("elevate", False)),
            )
        except (KeyError, TypeError) as error:
            raise ValueError("progress") from error


#: Why a child stopped inside a recognition (`PageProgress.cause`).
STOP_CAUSES: Final = frozenset({"ocr_stalled", "ocr_interrupted"})


#: Why a page is held for a later attempt while the rest of its document is read
#: (`PageProgress.held`): a child interrupted in a recognition, regions held at
#: the deepest level, a child stopped outside any recognition, a child that died
#: on the page outside any recognition (`page_crashed`, settled on a repeat), a
#: child that ran out of memory on it (`held_memory`, WP-PDI-20d corrective 4:
#: a cgroup OOM kill, a `MemoryError`, or a crash that may have been a failed
#: allocation; held, never settled, listed as a `held_memory` gap).
PAGE_CRASHED: Final = "page_crashed"
HELD_MEMORY: Final = "held_memory"
#: Corrective 5: a page no OCR plan fits (no tile grid within `MAX_TILES`, even
#: at the engine's least legible resolution): held, never settled.
HELD_PLAN: Final = "held_plan"
HOLD_REASONS: Final = frozenset(
    {
        "ocr_interrupted",
        "ocr_regions_deferred",
        "work_stalled",
        PAGE_CRASHED,
        HELD_MEMORY,
        HELD_PLAN,
    }
)
#: The method of the placeholder unit that marks a held page in staged text.
PAGE_PENDING_METHOD: Final = "page_pending"


def _held(value: object) -> str | None:
    if value is None:
        return None
    if value not in HOLD_REASONS:
        raise ValueError("progress")
    return str(value)


def _instant(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("progress")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("progress")
    return parsed


def _cause(value: object) -> str | None:
    if value is None:
        return None
    if value not in STOP_CAUSES:
        raise ValueError("progress")
    return str(value)


def _flag(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("progress")
    return value


def _int(value: object, least: int) -> int:
    if type(value) is not int or value < least:
        raise ValueError("progress")
    return value


def _path(value: object) -> tuple[int, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError("progress")
    return tuple(_int(part, 0) for part in value)


def _tile_json(tile: Tile) -> list[int]:
    return [
        tile.row,
        tile.column,
        tile.left,
        tile.top,
        tile.right,
        tile.bottom,
        tile.core_left,
        tile.core_top,
        tile.core_right,
        tile.core_bottom,
    ]


def _tile(value: object) -> Tile:
    if not isinstance(value, list) or len(value) != 10:
        raise ValueError("progress")
    tile = Tile(*(_int(part, 0) for part in value))
    if not (
        tile.left <= tile.core_left < tile.core_right <= tile.right
        and tile.top <= tile.core_top < tile.core_bottom <= tile.bottom
    ):
        raise ValueError("progress")
    return tile


def _page_json(page: OcrPage) -> list[object]:
    return [
        page.text,
        page.confidence,
        [
            [w.text, w.left, w.top, w.width, w.height, list(w.line), w.confidence]
            for w in page.words
        ],
    ]


def _score(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("progress")
    return float(value)


def _page(value: object) -> OcrPage:
    if not isinstance(value, list) or len(value) != 3 or not isinstance(value[0], str):
        raise ValueError("progress")
    text, confidence, words = value
    if not isinstance(words, list):
        raise ValueError("progress")
    parsed = []
    for word in words:
        if not isinstance(word, list) or len(word) != 7 or not isinstance(word[0], str):
            raise ValueError("progress")
        label, left, top, width, height, line, score = word
        if not isinstance(line, list) or len(line) != 3:
            raise ValueError("progress")
        parsed.append(
            OcrWord(
                label,
                _int(left, -(2**31)),
                _int(top, -(2**31)),
                _int(width, 0),
                _int(height, 0),
                (_int(line[0], -(2**31)), _int(line[1], -(2**31)), _int(line[2], -(2**31))),
                _score(score),
            )
        )
    return OcrPage(text, _score(confidence), tuple(parsed))


#: The locator and method of a page-progress checkpoint's one unit (its JSON),
#: and its gap code: a row of the checkpoint table holding a page read in part.
PROGRESS_LOCATOR: Final = "ocr progress"
PROGRESS_METHOD: Final = "ocr_progress"
OCR_IN_PROGRESS: Final = "ocr_in_progress"


def progress_checkpoint(progress: PageProgress, total_pages: int) -> PageCheckpoint:
    """A page read in part, stored as a checkpoint row of its page (WP-PDI-20d).

    The checkpoint table already holds one row per resumed range, keyed by its
    first page; a page's progress row is keyed by that page, carries its
    `PageProgress` as one unit (`PROGRESS_LOCATOR`) and an `ocr_in_progress`
    gap, and is never resumed as settled (`split_progress`). The range that
    later settles the page starts at the same page and replaces it.
    """
    page = progress.page
    return PageCheckpoint(
        first_page=page,
        last_page=page,
        total_pages=total_pages,
        units=(
            Unit(
                PROGRESS_LOCATOR,
                json.dumps(progress.to_json(), separators=(",", ":")),
                PROGRESS_METHOD,
            ),
        ),
        inspected=0,
        ocr_pages=0,
        gaps=(f"pages {page}: {OCR_IN_PROGRESS}",),
    )


def is_progress(checkpoint: PageCheckpoint) -> bool:
    return len(checkpoint.units) == 1 and checkpoint.units[0].locator == PROGRESS_LOCATOR


def split_progress(
    checkpoints: Iterable[PageCheckpoint],
) -> tuple[list[PageCheckpoint], dict[int, PageProgress]]:
    """Settled checkpoints, and the pages read in part by page (unreadable ones dropped)."""
    settled: list[PageCheckpoint] = []
    partial: dict[int, PageProgress] = {}
    for checkpoint in checkpoints:
        if not is_progress(checkpoint):
            settled.append(checkpoint)
            continue
        try:
            progress = PageProgress.from_json(json.loads(checkpoint.units[0].text))
        except ValueError:
            continue
        if progress.page == checkpoint.first_page:
            partial[progress.page] = progress
    return settled, partial


#: A checkpoint gap code recorded before WP-PDI-20d (`OCR_FAILED`): such a
#: checkpoint's range is extracted again (once: its successor codes are settled).
#: Gap codes a checkpoint may hold from before WP-PDI-20d that are no longer
#: settled: the OCR gave up on the page (`ocr_failed`) or a limit made it a gap
#: (`ocr_time_limit`, `ocr_tile_limit`; pages now resume across children and
#: passes instead). Such a checkpoint's range is read again, once.
LEGACY_GAP_CODES: Final = frozenset({OCR_FAILED, OCR_TIME_LIMIT, OCR_TILE_LIMIT})
#: The same, as a regular expression over a checkpoint's gaps as JSON text (SQL).
LEGACY_GAP_PATTERN: Final = ": (" + "|".join(sorted(LEGACY_GAP_CODES)) + ')"'


def holds_legacy_ocr_failure(checkpoint: PageCheckpoint) -> bool:
    """Whether a checkpoint records a page by a code that is no longer settled."""
    return any(gap.rsplit(": ", 1)[-1] in LEGACY_GAP_CODES for gap in checkpoint.gaps)


# --- resumable page-range extraction (WP-PDI-20) -----------------------------------

#: The paged extractors: resumed from page-range checkpoints.
PAGED_EXTRACTORS: Final = frozenset({"pdf", "image", "gif", "heif"})
#: The extractors that OCR an image file (WP-PDI-25: `gif` is an image too).
IMAGE_EXTRACTORS: Final = frozenset({"image", "gif", "heif"})
#: The extractors that read a container's members through their own readers
#: (WP-PDI-25), resumed member by member (`containers`), never by unit ordinal.
CONTAINER_EXTRACTORS: Final = frozenset({"msg", "zip"})
#: The gap code of pages a later pass will extract (`pages N-M: pending`).
PENDING: Final = "pending"
#: The reason of a `partial` job with pages still pending (replaces `pass_deadline`).
PAGES_PENDING: Final = "pages_pending"
#: Reasons recorded before WP-PDI-20 for gaps that are now resumable: such a
#: `partial` job is due again once, and resumes (`due`). `page_too_large` joined
#: in WP-PDI-20b: images over `max_page_pixels` are now scaled down and OCR'd,
#: and the code is never recorded again (`IMAGE_UNRENDERABLE` replaced it), so a
#: job is due on it only until it is re-extracted. `image_unrenderable` joined in
#: WP-PDI-20c the same way: the layouts it was recorded for are now decoded by
#: Pillow, and its successor `IMAGE_UNDECODABLE` is settled. `ocr_failed` joined
#: in WP-PDI-20d: a failed tile is re-read in sub-tiles and what still fails is
#: the settled `OCR_REGION_FAILED` (`PAGE_RENDER_FAILED` for a PDF page pdfium
#: refuses), so each such job is read once more and never again.
LEGACY_RESUMABLE: Final = frozenset(
    {
        "pass_deadline",
        "image_too_large",
        "ocr_page_limit",
        PAGE_TOO_LARGE,
        IMAGE_UNRENDERABLE,
        OCR_FAILED,
        # WP-PDI-20d corrective: limit gaps are no longer settled (pages resume).
        OCR_TIME_LIMIT,
        OCR_TILE_LIMIT,
        # WP-PDI-20e: a per-document cap no longer cuts (it paces).
        *LIMIT_CUT_CODES,
    }
)
#: The digest revision of `checkpoint_profile` per paged extractor: raised when
#: the units it extracts under the same limits change, so its older checkpoints
#: are dropped. `image` is 2 since WP-PDI-20b (images over `max_page_pixels` are
#: scaled down, no longer a settled `page_too_large` gap), 3 since WP-PDI-20c (a
#: page the wrapper refused, an `image_unrenderable` gap, is decoded by Pillow; a
#: checkpoint still holding that legacy gap would otherwise be resumed as settled);
#: PDF units did not change, so a PDF's checkpoints are kept. WP-PDI-20d moves
#: neither: only checkpoints holding an `ocr_failed` page are read again
#: (`holds_legacy_ocr_failure`), so a PDF mid-resume keeps its other ranges.
_PROFILE_REVISIONS: Final = {"pdf": 1, "image": 3}
#: The extraction parameters a checkpoint's units depend on (`checkpoint_profile`).
_PROFILE_FIELDS: Final = (
    "min_page_text_chars",
    "ocr_dpi",
    "max_ocr_pixels",
    "max_page_pixels",
    "ocr_tile_pixels",
    "ocr_tile_overlap",
)
#: What the units of an extractor read in unit windows (WP-PDI-20e: `docx`, `xlsx`,
#: `pptx`, `text`, `eml`) depend on: how they are packed and the archive bounds.
#: Never a pacing setting, so a unit's ordinal is the same whatever a pass reads.
#: The unit segmentation of each extractor that reads unit windows (WP-PDI-20e
#: corrective 1): part of its `checkpoint_profile`, so any change to how an
#: extractor numbers or packs its units (lines per block, cells per block, the
#: order parts are read, `MAX_UNIT_CHARS`) -- bump it -- invalidates every unit
#: checkpoint stored under the old segmentation rather than resuming at an
#: ordinal that now names another unit.
UNIT_SEGMENTATION: Final = {
    "docx": 1,
    "xlsx": 1,
    "pptx": 1,
    "text": 1,
    "eml": 1,
    # WP-PDI-25.
    **dict.fromkeys(
        (
            "docm",
            "xlsm",
            "pptm",
            "msg",
            "xlsb",
            "zip",
            "xer",
            "mpp",
            "markup",
            "html",
            "sniff",
            "doc",
            "xls",
            "ppt",
            # WP-NIX-6. A new member also changes every container's profile
            # (`checkpoint_profile`), as it must: a zip's `.dat` and `.heic`
            # members are now read, so its later unit ordinals can move.
            "appdata",
        ),
        1,
    ),
}
_UNIT_PROFILE_FIELDS: Final = (
    "target_passage_chars",
    "max_block_units",
    "max_archive_entries",
    "max_archive_bytes",
    "max_part_bytes",
    "max_compression_ratio",
)
_GAP: Final = re.compile(r"^pages ([0-9][0-9, -]*): ([a-z][a-z0-9_]{0,63})$")
#: A unit kept in parts (`UnitCollector`, `MAX_UNIT_CHARS`): its locator's suffix.
_PART: Final = re.compile(r" \(part [0-9]+\)$")


@dataclass(frozen=True, slots=True)
class PageCheckpoint:
    """One settled page range of a paged document (`..._extraction_checkpoints`).

    Every page from `first_page` to `last_page` was extracted (its units) or is a
    settled gap (`ocr_region_failed`, `image_undecodable`, in `gaps`). Keyed, with the
    job, by its source (drive, path, local version) and `checkpoint_profile`: a
    checkpoint of another source version or profile is never resumed from.
    Units keep their `page N` (`image page N`) locators, so a later profile can
    add sheet labels per page without re-extracting.
    """

    first_page: int
    last_page: int
    total_pages: int
    units: tuple[Unit, ...]
    inspected: int
    ocr_pages: int
    gaps: tuple[str, ...] = ()
    #: The batch stopped at the per-document passage or character limit.
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class CheckpointSource:
    """What a checkpoint was extracted from: the observation and the profile digest.

    With the job key (project, SHA-256, extractor id and version) this is the
    checkpoint's key: a checkpoint is resumed from only while the job is read
    from the same drive, path (the item's mirror path) and local version (which
    a new source eTag replaces) under the same `checkpoint_profile`.
    """

    drive_id: str
    path: str
    version: str
    profile: str


def checkpoint_profile(limits: ExtractionLimits, extractor_id: str) -> str:
    """A digest of the parameters a checkpoint's units depend on, for one extractor.

    A unit extractor's also names its segmentation (`UNIT_SEGMENTATION`) and
    `MAX_UNIT_CHARS` (corrective 1): ordinals mean nothing across either.
    """
    fields = _PROFILE_FIELDS if extractor_id in PAGED_EXTRACTORS else _UNIT_PROFILE_FIELDS
    values = ",".join(f"{name}={getattr(limits, name)}" for name in fields)
    if extractor_id not in PAGED_EXTRACTORS:
        segmentation = UNIT_SEGMENTATION.get(extractor_id, 0)
        values += f",segmentation={segmentation},unit_chars={MAX_UNIT_CHARS}"
    if extractor_id in CONTAINER_EXTRACTORS:
        # WP-PDI-25: a container's units are its members' readers' units.
        paged = ",".join(f"{name}={getattr(limits, name)}" for name in _PROFILE_FIELDS)
        members = sorted({**UNIT_SEGMENTATION, **_PROFILE_REVISIONS}.items())
        values += f",{paged},members={members}"
    if extractor_id == "pdf" and limits.schedule_tables:
        # WP-PDI-26: schedule rows are units of their page; off, the digest is unchanged.
        values += ",schedule_tables=1"
    digest = hashlib.sha256(values.encode("ascii")).hexdigest()[:16]
    return f"cp{_PROFILE_REVISIONS.get(extractor_id, 1)}-{digest}"


def unit_page(locator: str) -> int:
    """The page of a paged unit's locator (`page 7`, `image page 7`, `image` is 1).

    A unit kept in parts (`page 7 (part 2)`, WP-PDI-20e) is its page's.
    """
    parts = _PART.sub("", locator).split()
    if len(parts) >= 2 and parts[-2] == "page" and parts[-1].isdigit():
        return int(parts[-1])
    return 1


def checkpoint_of(result: ExtractionResult, first_page: int) -> PageCheckpoint | None:
    """A windowed result's settled pages as a checkpoint, or `None` if none settled."""
    last = result.done_through
    if last is None or last < first_page or result.total_units is None:
        return None
    return PageCheckpoint(
        first_page=first_page,
        last_page=last,
        total_pages=result.total_units,
        units=tuple(u for u in result.units if first_page <= unit_page(u.locator) <= last),
        inspected=result.inspected_units or 0,
        ocr_pages=result.ocr_pages,
        gaps=result.gaps,
        # WP-PDI-20e: no window is cut by a limit any more (a stored one's units
        # were whole pages all the same; it is resumed past).
        truncated=False,
    )


def contiguous(
    checkpoints: Iterable[PageCheckpoint], holes: Iterable[int] = ()
) -> list[PageCheckpoint]:
    """The chain of checkpoints from page 1, each starting where the last one ended.

    The one definition of what is settled (`settled_through`, `assemble`). A
    checkpoint that overlaps the chain (a stale writer's) is not part of it; the
    next window starts after the chain and replaces nothing it holds.
    WP-PDI-20d corrective 2: a held page (`holes`, `PageProgress.held`) is
    stepped over, so the pages after it are part of the chain and settle on.
    """
    by_first: dict[int, PageCheckpoint] = {}
    for held in checkpoints:
        by_first.setdefault(held.first_page, held)
    skipped = frozenset(holes)
    chain: list[PageCheckpoint] = []
    reached = 0
    while True:
        checkpoint = by_first.get(reached + 1)
        if checkpoint is not None and checkpoint.last_page > reached:
            chain.append(checkpoint)
            reached = checkpoint.last_page
        elif reached + 1 in skipped:
            reached += 1
        else:
            return chain


def settled_through(checkpoints: Iterable[PageCheckpoint], holes: Iterable[int] = ()) -> int:
    """The frontier: the last page settled or held from page 1 (0 when none; `contiguous`)."""
    held = frozenset(holes)
    chain = contiguous(checkpoints, held)
    reached = chain[-1].last_page if chain else 0
    while reached + 1 in held:
        reached += 1
    return reached


def _pages_of(text: str) -> list[int]:
    pages: list[int] = []
    for part in text.split(","):
        bounds = part.strip().split("-")
        if len(bounds) == 1:
            pages.append(int(bounds[0]))
        else:
            pages.extend(range(int(bounds[0]), int(bounds[1]) + 1))
    return pages


def placeholder_page(locator: str, method: str) -> int | None:
    """The page a held page's placeholder stands for (`assemble`), else `None`."""
    if method != PAGE_PENDING_METHOD:
        return None
    found = _PLACEHOLDER.fullmatch(locator)
    return None if found is None else int(found.group(1))


def pending_gap_pages(gaps: Iterable[str]) -> set[int]:
    """The pages the gaps list as `pending`."""
    return set(_coded(gaps, {PENDING}))


#: A unit document's open-ended pending gap (`units N+: pending`, WP-PDI-20e).
_UNITS_PENDING: Final = re.compile(r"^units ([0-9]+)\+: pending$")


def units_pending(gaps: Iterable[str]) -> int:
    """The unit documents' `units N+: pending` gaps among `gaps` (0 or 1 for one job).

    The count of units still to read is unknown until a pass reaches the end,
    so such a gap counts as one pending item (corrective 1): never zero while
    a later pass still reads on.
    """
    return sum(1 for gap in gaps if _UNITS_PENDING.match(gap))


def pending_units_from(gaps: Iterable[str]) -> int | None:
    """The first unit ordinal a `units N+: pending` gap leaves to a later pass."""
    for gap in gaps:
        found = _UNITS_PENDING.match(gap)
        if found is not None:
            return int(found.group(1))
    return None


def pending_pages(gaps: Iterable[str]) -> int:
    """How many pages the gaps list as `pending` (a later pass extracts them).

    A unit document's `units N+: pending` counts as one (`units_pending`).
    """
    gaps = tuple(gaps)
    return _pages_coded(gaps, {PENDING}) + units_pending(gaps)


def unsettled_pages(gaps: Iterable[str]) -> int:
    """Pages a later pass still extracts: `pending`, or a pre-WP-PDI-20 resumable gap.

    A job kept on its more complete legacy passages (`kept_more_complete_passages`)
    still lists them by their legacy code (`pass_deadline`, ...). A unit
    document's `units N+: pending` counts as one (`units_pending`).
    """
    gaps = tuple(gaps)
    return _pages_coded(gaps, {PENDING, *LEGACY_RESUMABLE}) + units_pending(gaps)


def _pages_coded(gaps: Iterable[str], codes: set[str]) -> int:
    return len(_coded(gaps, codes))


def _coded(gaps: Iterable[str], codes: set[str]) -> list[int]:
    pages: list[int] = []
    for gap in gaps:
        found = _GAP.match(gap)
        if found is not None and found.group(2) in codes:
            pages.extend(_pages_of(found.group(1)))
    return pages


@dataclass(frozen=True, slots=True)
class ResumableDocument:
    """A paged job still being extracted over passes, for the status counts.

    Either it holds checkpoints (`ranges`, each `(first_page, last_page)` of a
    stored checkpoint, and the document's `total_pages`), whatever its status
    (`extracting` mid-resume, `partial`, `deferred` on the page budget), or it is
    `partial` with pages pending or a legacy-resumable reason (`LEGACY_RESUMABLE`).
    `gaps` are the job's recorded gaps; `held` the pages held for a later
    attempt (`PageProgress.held`), stepped over by the settled chain;
    `held_memory` those of them held for memory (`HELD_MEMORY`, corrective 4).
    """

    gaps: tuple[str, ...]
    ranges: tuple[tuple[int, int], ...] = ()
    total_pages: int | None = None
    held: tuple[int, ...] = ()
    held_memory: tuple[int, ...] = ()


def pending_of(document: ResumableDocument) -> int:
    """The pages a later pass still extracts from `document`.

    With checkpoints: every page after the contiguous settled chain
    (`settled_through`; WP-PDI-20e: `page_limit` pages too, read now). Without:
    the pages its gaps list as `pending` or by a legacy resumable code
    (`unsettled_pages`, `page_limit` and `document_limit` among them).
    """
    if document.total_pages is not None:
        # Known from any checkpoint row (a page read in part, a legacy range):
        # only settled ranges count (after a held page too, WP-PDI-20d corrective
        # 2); with none, every page is still to extract.
        total = document.total_pages
        chain = contiguous(
            (PageCheckpoint(first, last, total, (), 0, 0) for first, last in document.ranges),
            document.held,
        )
        settled = {
            page
            for checkpoint in chain
            for page in range(checkpoint.first_page, min(checkpoint.last_page, total) + 1)
        }
        # A unit document's checkpoints are ordinals, never pages: what is left
        # is its open `units N+: pending` gap (corrective 1).
        return max(0, total - len(settled)) + units_pending(document.gaps)
    # A container (WP-PDI-25) has no pages: its open rest, and its held places.
    return unsettled_pages(document.gaps) + len(document.held)


def resumable_counts(documents: Sequence[ResumableDocument]) -> dict[str, int]:
    """`resumable_documents` and `pending_pages` for the status of both CLIs.

    `held_memory_pages` (corrective 4): pages held because a child ran out of
    memory on them, every attempt (`HELD_MEMORY`): pending until the container
    can afford them, shown so they are never silently waiting.
    """
    return {
        "resumable_documents": len(documents),
        "pending_pages": sum(pending_of(document) for document in documents),
        "held_memory_pages": sum(len(set(document.held_memory)) for document in documents),
    }


@dataclass(frozen=True, slots=True)
class AssemblyPlan:
    """A paged document's result from its checkpoints' metadata (WP-PDI-20e corrective 2).

    `result` is `assemble`'s without its units; `ordered` the settled chain in
    page order and `waiting` the held pages a placeholder stands for. The units
    are read from the stored checkpoints one batch at a time and merged with
    the placeholders in page order (`interleave`), never held whole.
    """

    result: ExtractionResult
    ordered: tuple[PageCheckpoint, ...]
    waiting: tuple[int, ...]


def placeholder_unit(page: int) -> Unit:
    """A held page's placeholder in the staged text (`PAGE_PENDING_METHOD`)."""
    return Unit(f"page {page}", f"[page {page}: not yet extracted]", PAGE_PENDING_METHOD, None)


def interleave(checkpoints: Iterable[PageCheckpoint], waiting: Sequence[int]) -> Iterator[Unit]:
    """The chain's units with the held pages' placeholders, in page order (lazily).

    `checkpoints` is the chain in page order (each with its units); a held page
    is never inside a chain checkpoint, so each placeholder goes before the first
    checkpoint after it. The same order as sorting every unit by its page.
    """
    pending = sorted(waiting)
    at = 0
    for checkpoint in checkpoints:
        while at < len(pending) and pending[at] < checkpoint.first_page:
            yield placeholder_unit(pending[at])
            at += 1
        yield from sorted(checkpoint.units, key=lambda u: unit_page(u.locator))
    for page in pending[at:]:
        yield placeholder_unit(page)


def plan_assembly(
    checkpoints: Sequence[PageCheckpoint],
    *,
    total: int,
    stopped: str | None = None,
    holes: Iterable[int] = (),
    memory: Iterable[int] = (),
    plans: Iterable[int] = (),
) -> AssemblyPlan:
    """`assemble` from the checkpoints' metadata alone (their units are not read)."""
    held = frozenset(holes)
    ordered = contiguous(checkpoints, held)
    reached = settled_through(checkpoints, held)
    covered = {
        page
        for checkpoint in ordered
        for page in range(checkpoint.first_page, checkpoint.last_page + 1)
    }
    waiting = sorted(page for page in held if page <= reached and page not in covered)
    by_code: dict[str, list[int]] = {}
    for checkpoint in ordered:
        for gap in checkpoint.gaps:
            found = _GAP.match(gap)
            if found is not None:
                by_code.setdefault(found.group(2), []).extend(_pages_of(found.group(1)))
    gaps = [f"pages {page_ranges(pages)}: {code}" for code, pages in by_code.items()]
    if waiting:
        gaps.append(f"pages {page_ranges(waiting)}: {PENDING}")
        starved = sorted(set(waiting) & set(memory))
        if starved:
            gaps.append(f"pages {page_ranges(starved)}: {HELD_MEMORY}")
        unplanned = sorted(set(waiting) & set(plans))
        if unplanned:
            gaps.append(f"pages {page_ranges(unplanned)}: {HELD_PLAN}")
    pending = bool(waiting)
    reason: str | None = PAGES_PENDING if waiting else None
    if reached < total:
        code = stopped or PENDING
        gaps.append(f"pages {page_ranges(range(reached + 1, total + 1))}: {code}")
        pending = True
        reason = PAGES_PENDING if stopped is None else stopped
    partial = bool(gaps)
    result = ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason=reason or partial_reason(gaps),
        units=(),
        total_units=total,
        inspected_units=sum(c.inspected for c in ordered),
        gaps=tuple(gaps),
        pages=len(covered),
        ocr_pages=sum(c.ocr_pages for c in ordered),
        retry=pending,
        done_through=reached,
    )
    return AssemblyPlan(result, tuple(ordered), tuple(waiting))


def assemble(
    checkpoints: Sequence[PageCheckpoint],
    *,
    total: int,
    limits: ExtractionLimits,
    stopped: str | None = None,
    holes: Iterable[int] = (),
    memory: Iterable[int] = (),
    plans: Iterable[int] = (),
) -> ExtractionResult:
    """A paged document's result from its checkpoints (monotonic, WP-PDI-20).

    WP-PDI-20d corrective 2: a held page (`holes`) is stepped over; the pages
    settled after it are staged, the page itself is `pending` and marked in the
    text by a placeholder unit (`PAGE_PENDING_METHOD`), never joined across.
    Corrective 4: a held page also in `memory` (held because a child ran out of
    memory on it, `HELD_MEMORY`) is listed again as a `pages N: held_memory` gap,
    so why it waits is visible on the job and the version; one in `plans` (no
    OCR plan fits it, `HELD_PLAN`, corrective 5) as `pages N: held_plan`.

    Units are every contiguous checkpoint's, in page order; settled gaps are
    merged by code; the pages not yet settled are one `pages N-M: pending` gap
    (`partial`, `pages_pending`, retried) -- or, when `stopped` names a reason a
    later pass cannot fix by itself (`ocr_engine_unavailable`), that code.
    WP-PDI-20e: no limit makes a gap here any more -- the pages a pass's share
    left are `pending` like any other (no `page_limit`, no `document_limit`).
    With nothing pending the result is `staged` (`complete_for_profile`) or a
    settled `partial`.
    """
    del limits  # WP-PDI-20e: the caps pace the passes, they never shape the result
    plan = plan_assembly(
        checkpoints, total=total, stopped=stopped, holes=holes, memory=memory, plans=plans
    )
    return replace(plan.result, units=tuple(interleave(plan.ordered, plan.waiting)))


# --- staging ----------------------------------------------------------------------


#: The most gaps a staged document lists (the CONTENT contract's `MAX_GAPS`); past
#: it the last one says how many more there were.
MAX_STAGED_GAPS: Final = 1000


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


@dataclass(frozen=True, slots=True)
class StreamedStaging:
    """A document's passages staged as they are produced (WP-PDI-20e corrective 1).

    `passages` is consumed once, in order, by the store that writes them in
    bounded batches (`stage_stream`); the passage count and characters are
    counted as they are written, so the whole document is never held at once.
    """

    passages: Iterable[StagedPassage]
    coverage: str
    gaps: tuple[str, ...]
    truncated: bool = False


def _staged_passages(units: Iterable[Unit], limits: ExtractionLimits) -> Iterator[StagedPassage]:
    """Every unit's passages, in order (`stage`): nothing is truncated or dropped."""
    width = max(1, min(limits.max_passage_chars, MAX_TEXT))
    ordinal = 0
    seen: set[str] = set()
    for unit in units:
        text = clean_text(unit.text)
        if unit.method == PAGE_PENDING_METHOD and text:
            locator = _bounded_locator(unit.locator)
            if locator in seen:
                raise ValueError("duplicate_locator")
            seen.add(locator)
            ordinal += 1
            yield StagedPassage(
                ordinal=ordinal,
                locator=locator,
                text=text,
                extraction_method=unit.method,
                coverage=COVERAGE_PARTIAL,
                char_start=0,
                truncated=False,
                confidence=None,
            )
            continue
        spans = split_passage(text, width) if text else ()
        for part, (start, end) in enumerate(spans, start=1):
            piece = text[start:end]
            if not piece.strip():
                continue
            locator = _bounded_locator(unit.locator if part == 1 else f"{unit.locator} #{part}")
            if locator in seen:
                raise ValueError("duplicate_locator")
            seen.add(locator)
            ordinal += 1
            yield StagedPassage(
                ordinal=ordinal,
                locator=locator,
                text=piece,
                extraction_method=unit.method,
                coverage=COVERAGE_COMPLETE,
                char_start=start,
                truncated=False,
                confidence=unit.confidence,
            )


def staged_gaps(gaps: Iterable[str]) -> tuple[str, ...]:
    """`gaps` as staged: past `MAX_STAGED_GAPS` the last one says how many more."""
    listed = list(gaps)
    if len(listed) > MAX_STAGED_GAPS:
        dropped = len(listed) - (MAX_STAGED_GAPS - 1)
        listed = [*listed[: MAX_STAGED_GAPS - 1], f"gaps_truncated: {dropped} more"]
    return tuple(listed)


def stage(result: ExtractionResult, limits: ExtractionLimits) -> StagedDocument:
    """The passages of an extraction result, every unit whole (module docstring).

    WP-PDI-20e: nothing is truncated (`truncated` is always `False`): the
    per-document caps pace the passes that read the units, they never drop one
    here. A unit is split into passages of at most `max_passage_chars` (and
    the contract's `MAX_TEXT`); a gap list past `MAX_STAGED_GAPS` is listed to
    that many with a closing `gaps_truncated: N more` (visible, never silent).
    """
    passages = tuple(_staged_passages(result.units, limits))
    chars = sum(
        len(passage.text)
        for passage in passages
        if passage.extraction_method != PAGE_PENDING_METHOD
    )
    partial = result.status is JobStatus.PARTIAL or bool(result.gaps)
    coverage = COVERAGE_PARTIAL if partial else COVERAGE_COMPLETE
    return StagedDocument(passages, chars, False, coverage, staged_gaps(result.gaps))


def stage_stream(
    units: Iterable[Unit], gaps: Sequence[str], *, partial: bool, limits: ExtractionLimits
) -> StreamedStaging:
    """`stage`, streamed: `units` (any iterable, read once, lazily) become passages
    only as the store writes them (corrective 1: a document read over many passes is
    staged from its checkpoints in bounded batches, never materialised whole)."""
    coverage = COVERAGE_PARTIAL if partial or bool(gaps) else COVERAGE_COMPLETE
    return StreamedStaging(_staged_passages(units, limits), coverage, staged_gaps(gaps))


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
    #: The units inspected by the staged passages (monotonic for paged extraction).
    inspected_units: int | None = None
    #: Its recorded gaps (`due`: a legacy-resumable gap reopens a `partial` job).
    gaps: tuple[str, ...] = ()
    #: Its lease expiries in a row (`LEASE_SUSPECTED`).
    lease_expiries: int = 0
    #: WP-PDI-22: the fingerprint of the password set its last attempt tried (a
    #: `password_required` job is due again only when the set differs).
    password_set: str | None = None
    #: WP-NIX-6: `failed` (`retries_exhausted`) on limits alone (`due`).
    limit_failure: bool = False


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
    #: A streamed staging (`StreamedStaging`, WP-PDI-20e corrective 1) is
    #: consumed once, by the store, as it writes the passages.
    staged: StagedDocument | StreamedStaging | None
    bytes_read: int
    engine_version: str | None
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    #: WP-PDI-20e corrective 2: no staging (`staged` is `None`), but the attempt
    #: read on (a deferred restage): its gaps and unit counts are recorded on the
    #: job, the staged passages kept as they are.
    progress: bool = False
    #: WP-PDI-22: the fingerprint of the password set this attempt could use
    #: (`None`: none configured or usable). Never a password or a digest of one.
    password_set: str | None = None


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
    gaps: Iterable[str] = (),
    password_set: str | None = None,
    tried_password_set: str | None = None,
    limit_failure: bool = False,
) -> bool:
    """Whether a job may be picked now.

    A `partial` job is reopened once when its reason, or any of its gaps
    (WP-PDI-20d corrective 2), is legacy-resumable: a settled job whose chosen
    reason is another code may still list `ocr_time_limit` pages. WP-PDI-20e:
    so is one a cap cut (`LIMIT_CUT_CODES`), by its reason, a `pages N:
    page_limit` gap or the staging's own `document_limit: ...` gap.
    Corrective 1: a job `failed` on `archive_limits_exceeded` is reopened.
    WP-PDI-22: so is one `unsupported` on the legacy `encrypted` reason
    (`LEGACY_ENCRYPTED`), whatever settled it there after the migration. A
    `password_required` job waits on the owner's password set, not on time:
    due exactly when a usable set (`password_set`, its fingerprint now)
    differs from the one its last attempt tried (`tried_password_set`).
    WP-NIX-6: a job `failed` (`retries_exhausted`) whose attempts were all
    limits (`limit_failure`: `LIMIT_ONLY_FAILURE_REASONS`, which count no more)
    is reopened once.
    """
    if status in (JobStatus.ELIGIBLE, JobStatus.QUEUED):
        return True
    if status is JobStatus.DEFERRED and reason == PASSWORD_REQUIRED:
        return password_set is not None and password_set != tried_password_set
    if (
        status is JobStatus.PARTIAL
        and reason == PASSWORD_REQUIRED
        and password_set is not None
        and password_set != tried_password_set
    ):
        # WP-PDI-25: a container read but for a member that needs a password. Its
        # other held members, if any, wait on time (below) as before.
        return True
    if status is JobStatus.FAILED and reason == ARCHIVE_LIMITS_EXCEEDED:
        # Corrective 1: settled `failed` before an archive bound only deferred;
        # reopened (once: it is never `failed` for it again), so it is retried
        # elevated and, if still past the bounds, held visibly as `deferred`.
        return True
    if status is JobStatus.FAILED and reason == RETRIES_EXHAUSTED and limit_failure:
        # WP-NIX-6: failed on limits before WP-PDI-20d made a limit only defer.
        return True
    if status is JobStatus.UNSUPPORTED and reason == LEGACY_ENCRYPTED:
        # WP-PDI-22: settled before passwords were read (or by an old-code pass
        # racing the deploy); read now, so it stages or waits for a password.
        return True
    if status is JobStatus.PARTIAL and (
        reason in NOW_READ_PART_CODES
        or any(gap.rsplit(":", 1)[-1].strip() in NOW_READ_PART_CODES for gap in gaps)
    ):
        # WP-NIX-6: a part read now that its last attempt could only record.
        return True
    if status is JobStatus.PARTIAL and (
        reason in LEGACY_RESUMABLE
        or _coded(gaps, set(LEGACY_RESUMABLE))
        or any(gap.split(":", 1)[0].strip() in LIMIT_CUT_CODES for gap in gaps)
    ):
        # A gap recorded before resumable extraction (WP-PDI-20): resumed once, now.
        return True
    if status not in (JobStatus.DEFERRED, JobStatus.PARTIAL) or next_attempt_at is None:
        return False
    if reason == OCR_ENGINE_UNAVAILABLE:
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
    #: The job already holds staged passages (a resumable document, WP-PDI-20).
    has_content: bool = False
    #: The units its staged passages inspected (`JobRow.inspected_units`).
    inspected_units: int | None = None
    #: Its lease expiries in a row (`JobRow.lease_expiries`).
    lease_expiries: int = 0
    #: The attempt that staged its passages (`JobRow.staged_attempt`; WP-PDI-20e
    #: corrective 3: the paged restage cadence counts attempts from it).
    staged_attempt: int | None = None

    @property
    def library(self) -> tuple[str, str]:
        return (self.project_id, self.drive_id)

    @property
    def retry(self) -> bool:
        return self.status in (JobStatus.DEFERRED, JobStatus.PARTIAL)

    @property
    def tier(self) -> tuple[int, int, int, int, int]:
        """Documents with no content at all first (WP-PDI-20), then as before.

        A job whose lease ran out `LEASE_SUSPECTED` times in a row (it may kill
        the pass process) comes after every other (WP-PDI-20d corrective 3).
        """
        return (
            1 if self.lease_expiries >= LEASE_SUSPECTED else 0,
            1 if self.has_content else 0,
            0 if self.verified else 1,
            0 if self.fresh else 1,
            1 if self.retry else 0,
        )


def schedule(candidates: Sequence[Candidate], priority: Sequence[str] = ()) -> list[Candidate]:
    """Candidates in pick order: by tier, round-robin across libraries within a tier.

    Deterministic. A document with no staged content at all is served before any
    resumable one (`Candidate.tier`), so one large drawing set cannot starve the
    small documents behind it.

    WP-NIX-4: `priority` names roots (drive ids) in the owner's order. Within a
    tier, each named root is drained in that order before the others are served
    round-robin, so new and changed files (an earlier tier) still come first and
    the backlog follows the owner's order.
    """
    rank = {drive: index for index, drive in enumerate(priority)}
    tiers: dict[tuple[int, int, int, int, int], OrderedDict[tuple[str, str], list[Candidate]]] = {}
    for candidate in sorted(
        candidates, key=lambda c: (c.tier, c.library, c.seen_at, c.path, c.sha256)
    ):
        tiers.setdefault(candidate.tier, OrderedDict()).setdefault(candidate.library, []).append(
            candidate
        )
    ordered: list[Candidate] = []
    for tier in sorted(tiers):
        libraries = tiers[tier]
        named = sorted(
            (library for library in libraries if library[1] in rank),
            key=lambda library: (rank[library[1]], library),
        )
        for library in named:
            ordered.extend(libraries[library])
        queues = [queue for library, queue in libraries.items() if library[1] not in rank]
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
