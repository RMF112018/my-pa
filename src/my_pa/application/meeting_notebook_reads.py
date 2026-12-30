"""Notebook reads: pull annotated notebooks, serve their ink pages, take transcriptions (WP-RMNT-1).

**The pull** (`NotebookReadsPull.run_due`, design T1) is a cycles-plane step,
off unless `MY_PA_NOTEBOOK_READS_ENABLED`. Each run it takes the notebooks
WP-RMNB delivered (`meeting_notebook_deliveries`, status `delivered`) whose
Meeting ended between 7 days and 15 minutes ago, least recently checked first,
and for each one, inside the run's wall-clock budget:

1. `stat`s it. A cloud document whose ID and `ModifiedClient` equal what the
   current read recorded (or, with no read, what this process last saw) is
   unchanged: nothing is downloaded.
2. `get`s the `.rmdoc` and computes the ink set (`domain.meeting.notebook_reads`).
   No ink: nothing is stored. The same ink set as the current read: only the
   cloud identity seen is recorded.
3. A new ink set: `geta` renders the annotations PDF; its page count must equal
   the document's (else `page_count_mismatch`, nothing stored); the document
   is `stat`ed again and must not have moved meanwhile (else
   `changed_during_pull`, retried next run). The ink pages are rendered to
   grayscale PNGs (long side 1600 px, capped), each with the typed text of its
   page of the document's own PDF, and stored as the next version's `pending`
   read; the previous read of that notebook becomes `stale` in the same
   transaction (whatever its status: a transcription of old ink is never
   appended over new ink).
4. The PNGs and the annotations PDF are copied, create-only, to the files
   workspace under `My PA/Notebooks/Annotated/{yyyy-mm-dd}/{name}/v{version}/`.
   A later run copies each new transcription there too
   (`transcription-{id}.json` and `.md`). The copy is best effort: a NAS
   failure never blocks a read, and nothing is ever overwritten.

The manual exports of 2026-12-04 and 2026-12-07 sit flat in the same date
folders (`<name>.annotated.pdf` and `manifest.json`); this step writes only
inside `<name>/v<version>/` and never reads or rewrites those files. The
database is the record; the manifest is superseded, not migrated.

Every rmapi call runs with min(its timeout, the time left in the run); the
first `timeout`, `unreachable` or `rate_limited` ends the run and opens a 5
minute circuit, as the delivery step does. Log lines carry closed codes and
counts only, plus, on an rmapi failure, its redacted excerpt (`detail`:
bounded, tokens, URLs, addresses and the call's own paths removed;
WP-RMNT-2b). A notebook never opened on the tablet is `notebook_unopened`:
quiet like `no_ink`, and not downloaded again until its cloud identity moves.

**The daily report's notebook** goes the same way (`daily_notebook_feedback`): it is
found in its own delivery ledger, by document id and PDF digest, over its whole
life; only pages with new ink are put before a client; and its transcription is
also kept as notes tied to the printed actions. Nothing is written into it.

**The capabilities** (design T2) are the three `*_payload` functions below:
`pending` lists pending reads; `pages` answers up to 4 ink pages, each with its
PNG (base64; the MCP transport turns each into an image content block), its
typed text and heading, inside a 4 MB cap per answer; `submit` stores a
`notebook_transcription_v1` document for the current version only, writer
from the token, idempotent by content.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from my_pa.application.daily_notebook_feedback import (
    RECENT_NOTEBOOKS,
    changed_pages,
    feedback_name,
    feedback_of,
    located,
)
from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.contracts.ports import (
    FileWorkspaceStore,
    NotebookDeliveryError,
    NotebookPullPort,
    RemoteDocument,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.notebook_reads import (
    MAX_CALL_PNG_BYTES,
    MAX_INK_PAGES,
    MAX_PAGES_PER_CALL,
    PAGES_SCHEMA,
    TRANSCRIPTION_SCHEMA,
    DueNotebook,
    EditionAtPath,
    NotebookFormatError,
    NotebookReadPage,
    NotebookReadRecord,
    NotebookReadStatus,
    NotebookTranscriptionRecord,
    PageImage,
    TranscriptionError,
    heading_of,
    ink_set,
    transcription_markdown,
    validate_transcription,
)
from my_pa.domain.reports.daily_feedback import ANCHORS_NAME, AnchorsError
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "ANNOTATED_FOLDER",
    "LOCAL_OPERATOR_CLIENT",
    "MAX_EXPORTS_PER_RUN",
    "MAX_NOTEBOOKS_PER_RUN",
    "MAX_TRANSCRIPTIONS_PER_READ",
    "NotebookPageRenderer",
    "NotebookReadSettings",
    "NotebookReadStore",
    "NotebookReadsPull",
    "PullOutcome",
    "PullReport",
    "pages_payload",
    "pending_payload",
    "submit_payload",
]

#: The files-workspace folder the page copies go under.
ANNOTATED_FOLDER: Final = "My PA/Notebooks/Annotated"
#: The writer recorded for a submit with no authenticated client (the local operator).
LOCAL_OPERATOR_CLIENT: Final = "local_operator"
#: The most notebooks one run considers, and the most reads one run copies to the NAS.
MAX_NOTEBOOKS_PER_RUN: Final = 200
MAX_EXPORTS_PER_RUN: Final = 10
#: The largest `.rmdoc` member the pull reads, the members it reads at most, and
#: the most bytes it decompresses from one archive in all.
_MAX_MEMBER_BYTES: Final = 100_000_000
_MAX_MEMBERS: Final = 5_000
_MAX_ARCHIVE_BYTES: Final = 300_000_000
#: The largest anchors or feedback file it reads back.
_MAX_JSON_BYTES: Final = 4_000_000
#: The most transcriptions one read keeps (a replay of the same content is free).
MAX_TRANSCRIPTIONS_PER_READ: Final = 20
#: Page-copy outcomes worth retrying on a later run (a full quota or a read-only
#: workspace can clear without touching the read); any other `nas_*` refusal is
#: permanent for that read (recorded, never retried; see the runbook to clear it).
_TRANSIENT_NAS_CODES: Final = frozenset(
    {"nas_unavailable", "nas_digest_mismatch", "nas_quota", "nas_workspace_read_only"}
)
CIRCUIT_OPEN: Final = timedelta(minutes=5)
CIRCUIT_REASONS: Final = frozenset({"timeout", "unreachable", "rate_limited"})
#: Outcomes that need no log line: nothing to read yet. `notebook_unopened`
#: (WP-RMNT-2b) is a delivered notebook never opened on the tablet (`domain`).
_QUIET: Final = frozenset({"unchanged", "no_ink", "notebook_unopened"})
_DEFAULT_PENDING_LIMIT: Final = 20
_MAX_PENDING_LIMIT: Final = 50

type Log = Callable[[Mapping[str, object]], None]


class NotebookReadStore(Protocol):
    """The slice of `persistence.meeting_notebook_reads.SqlNotebookReadStore` used here."""

    def due_notebooks(
        self, principal_id: str, *, ended_after: datetime, ended_before: datetime, limit: int
    ) -> tuple[DueNotebook, ...]: ...
    def due_reports(self, principal_id: str) -> tuple[DueNotebook, ...]: ...
    def report_pdf_sha256(self, principal_id: str, day: date) -> str | None: ...
    def read_before(
        self, principal_id: str, remote_path: str
    ) -> tuple[NotebookReadRecord, ...]: ...
    def meeting(self, principal_id: str, meeting_id: str) -> DueNotebook | None: ...
    def edition_at(self, principal_id: str, remote_path: str) -> EditionAtPath | None: ...
    def current_read(self, principal_id: str, remote_path: str) -> NotebookReadRecord | None: ...
    def latest_version(self, principal_id: str, remote_path: str) -> int: ...
    def own_page_ids(self, principal_id: str, remote_path: str) -> frozenset[str]: ...
    def insert_read(
        self,
        principal_id: str,
        record: NotebookReadRecord,
        read_pages: Sequence[NotebookReadPage],
    ) -> None: ...
    def touch_remote(
        self,
        principal_id: str,
        read_id: str,
        document_id: str,
        modified_client: str | None,
        at: datetime,
    ) -> None: ...
    def record_export_attempt(
        self, principal_id: str, read_id: str, at: datetime, *, refusal: str | None
    ) -> None: ...
    def transcription_count(self, principal_id: str, read_id: str) -> int: ...
    def set_nas_folder(
        self, principal_id: str, read_id: str, folder: str, at: datetime
    ) -> None: ...
    def mark_exported(
        self, principal_id: str, read_id: str, transcription_id: str, at: datetime
    ) -> None: ...
    def set_status(
        self,
        principal_id: str,
        read_id: str,
        status: NotebookReadStatus,
        at: datetime,
        *,
        expected: Sequence[NotebookReadStatus],
    ) -> bool: ...
    def unexported(self, principal_id: str, *, limit: int) -> tuple[NotebookReadRecord, ...]: ...
    def pending(
        self, principal_id: str, *, limit: int, after_read_id: str | None
    ) -> tuple[NotebookReadRecord, ...]: ...
    def read(self, principal_id: str, read_id: str) -> NotebookReadRecord | None: ...
    def read_for_update(self, principal_id: str, read_id: str) -> NotebookReadRecord | None: ...
    def pages(
        self, principal_id: str, read_id: str, numbers: Sequence[int]
    ) -> tuple[NotebookReadPage, ...]: ...
    def page_sizes(self, principal_id: str, read_id: str) -> dict[int, int]: ...
    def transcription_by_digest(
        self, principal_id: str, read_id: str, document_sha256: str
    ) -> NotebookTranscriptionRecord | None: ...
    def latest_transcription(
        self, principal_id: str, read_id: str
    ) -> NotebookTranscriptionRecord | None: ...
    def insert_transcription(
        self, principal_id: str, record: NotebookTranscriptionRecord, schema_version: str
    ) -> None: ...


type Sessions = Callable[[], AbstractContextManager[NotebookReadStore]]


class NotebookPageRenderer(Protocol):
    """`infrastructure.meeting_notebooks.pages.PdfiumNotebookPages`."""

    def page_count(self, pdf: bytes) -> int: ...
    def render_pages(self, pdf: bytes, positions: Sequence[int]) -> tuple[PageImage, ...]: ...
    def typed_text(self, pdf: bytes | None, pdf_index: int | None) -> str: ...
    def page_png(self, pdf: bytes, position: int, long_side: int) -> bytes: ...
    def compare_pages(
        self, before: bytes, after: bytes, printed: bool
    ) -> tuple[tuple[float, float], ...] | None: ...


@dataclass(frozen=True, slots=True)
class NotebookReadSettings:
    """`MY_PA_NOTEBOOK_READS_*`, validated by `bootstrap.settings`."""

    workspace_id: str
    timezone: str
    #: A Meeting is first pulled this long after its end ...
    after_end: timedelta = timedelta(minutes=15)
    #: ... and last pulled this long after it.
    window: timedelta = timedelta(days=7)
    #: One run's wall-clock budget (the delivery step's runs are not starved).
    run_budget: timedelta = timedelta(seconds=60)
    #: Where the daily report keeps each day's files; `None`: its notebooks are not read.
    days_root: str | None = None
    #: What the step pulls: each has its own switch (`MY_PA_NOTEBOOK_READS_ENABLED`,
    #: `MY_PA_REPORT_NOTEBOOK_READS_ENABLED`). The operator's `pull` asks neither.
    meetings: bool = True
    reports: bool = True


@dataclass(frozen=True, slots=True)
class PullOutcome:
    """One notebook: a closed code, and the read written when there was one."""

    remote_path: str
    code: str
    read_id: str | None = None
    version: int | None = None
    detail: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class PullReport:
    due: int
    counts: Mapping[str, int]


def _store_error_code(error: Exception) -> str:
    """A closed code for a log line: the delivery error's own, else `internal_error`."""
    if isinstance(error, NotebookDeliveryError):
        return error.code
    return "internal_error"


def _archive_members(archive: bytes) -> dict[str, bytes]:
    """The `.content`, `.pdf` and `.rm` members of one `.rmdoc`, bounded."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as opened:
            infos = opened.infolist()
            if len(infos) > _MAX_MEMBERS:
                raise NotebookFormatError("archive_too_large")
            members: dict[str, bytes] = {}
            total = 0
            for info in infos:
                name = info.filename
                if info.is_dir() or not name.endswith((".content", ".pdf", ".rm")):
                    continue
                total += info.file_size
                if info.file_size > _MAX_MEMBER_BYTES or total > _MAX_ARCHIVE_BYTES:
                    raise NotebookFormatError("archive_too_large")
                members[name] = opened.read(info)
            return members
    except (zipfile.BadZipFile, OSError, RuntimeError):
        raise NotebookFormatError("archive_unreadable") from None


def _same_identity(seen: RemoteDocument, document_id: str, modified: str | None) -> bool:
    return (
        seen.document_id == document_id
        and seen.modified_client is not None
        and seen.modified_client == modified
    )


class NotebookReadsPull:
    """The pull step and `notebook-reads pull` (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        unit_of_work: Callable[[], UnitOfWork],
        stores: Callable[[str], FileWorkspaceStore],
        pull: NotebookPullPort | None,
        renderer: NotebookPageRenderer,
        settings: NotebookReadSettings,
        clock: Callable[[], datetime],
        log: Log,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._unit_of_work = unit_of_work
        self._stores = stores
        self._pull = pull
        self._renderer = renderer
        self._settings = settings
        self._clock = clock
        self._log = log
        self._monotonic = monotonic
        self._circuit_open_until: float | None = None
        #: In memory: the cloud identity last seen per path, and when it was
        #: checked, so a notebook with no ink is not downloaded every run and
        #: the least recently checked notebooks go first.
        self._seen: dict[str, RemoteDocument] = {}
        self._checked: dict[str, float] = {}
        #: What was last logged of each daily notebook: an old one says a thing once.
        self._told: dict[str, str] = {}
        #: The paths whose last download was a never-opened notebook (WP-RMNT-2b).
        self._unopened: set[str] = set()

    # ---- the step -------------------------------------------------------------------

    def run_due(self, principal_id: str) -> PullReport:
        started = self._monotonic()
        if self._circuit_open_until is not None and started < self._circuit_open_until:
            return PullReport(due=0, counts={"circuit_open": 1})
        self._circuit_open_until = None
        deadline = started + self._settings.run_budget.total_seconds()
        now = self._clock()
        with self._sessions() as store:
            due = (
                store.due_notebooks(
                    principal_id,
                    ended_after=now - self._settings.window,
                    ended_before=now - self._settings.after_end,
                    limit=MAX_NOTEBOOKS_PER_RUN,
                )
                if self._settings.meetings
                else ()
            )
            reports = (
                store.due_reports(principal_id)
                if self._settings.reports and self._settings.days_root is not None
                else ()
            )

        def longest_ago(notebook: DueNotebook) -> float:
            return self._checked.get(notebook.remote_path, 0.0)

        # An older daily notebook is read as long as it exists, but never before today's.
        ordered = sorted((*due, *reports[:RECENT_NOTEBOOKS]), key=longest_ago)
        ordered += sorted(reports[RECENT_NOTEBOOKS:], key=longest_ago)[:RECENT_NOTEBOOKS]
        counts: dict[str, int] = {}
        if ordered and self._pull is None:
            return PullReport(due=len(ordered), counts={"puller_unconfigured": 1})
        for index, notebook in enumerate(ordered):
            if self._monotonic() >= deadline:
                counts["budget_exhausted"] = len(ordered) - index
                break
            outcome = self._guarded(principal_id, notebook, deadline)
            counts[outcome.code] = counts.get(outcome.code, 0) + 1
            if outcome.code in CIRCUIT_REASONS:
                self._circuit_open_until = self._monotonic() + CIRCUIT_OPEN.total_seconds()
                left = len(ordered) - index - 1
                if left:
                    counts["circuit_open"] = left
                break
        if self._monotonic() < deadline:
            for code, number in self.export(principal_id).items():
                counts[code] = counts.get(code, 0) + number
        return PullReport(due=len(ordered), counts=dict(sorted(counts.items())))

    def pull_now(self, principal_id: str, meeting_id: str, remote_path: str) -> PullOutcome:
        """`notebook-reads pull`: one notebook now, ignoring the window (operator CLI).

        For notebooks not in the delivery ledger (the manual 2026-12-04 pilot);
        the Meeting must be the Principal's. Every guard of the step still runs.
        """
        if self._pull is None:
            return PullOutcome(remote_path, "puller_unconfigured")
        with self._sessions() as store:
            meeting = store.meeting(principal_id, meeting_id)
            daily = {one.remote_path for one in store.due_reports(principal_id)}
        if remote_path in daily:
            return PullOutcome(remote_path, "not_a_meeting")
        if meeting is None:
            return PullOutcome(remote_path, "not_found")
        notebook = replace(meeting, remote_path=remote_path)
        deadline = self._monotonic() + self._settings.run_budget.total_seconds()
        outcome = self._guarded(principal_id, notebook, deadline, force=True)
        self.export(principal_id)
        return outcome

    def _guarded(
        self, principal_id: str, notebook: DueNotebook, deadline: float, *, force: bool = False
    ) -> PullOutcome:
        self._checked[notebook.remote_path] = self._monotonic()
        try:
            outcome = self._pull_one(principal_id, notebook, deadline, force=force)
        except NotebookDeliveryError as error:
            outcome = PullOutcome(notebook.remote_path, error.code, detail=error.redacted_excerpt)
        except NotebookFormatError as error:
            outcome = PullOutcome(notebook.remote_path, error.code)
        except Exception as error:
            outcome = PullOutcome(notebook.remote_path, _store_error_code(error))
        again = (
            notebook.operating_date is not None
            and outcome.code != "pulled"
            and self._told.get(notebook.remote_path) == outcome.code
        )
        self._told[notebook.remote_path] = outcome.code
        if outcome.code not in _QUIET and not again:
            self._log(
                {
                    "event": "notebook_reads.notebook",
                    "meeting_id": notebook.meeting_id,
                    **(
                        {"operating_date": notebook.operating_date.isoformat()}
                        if notebook.operating_date
                        else {}
                    ),
                    "outcome": outcome.code,
                    "version": outcome.version,
                    # rmapi's redacted excerpt (WP-RMNT-2b), only on an rmapi failure.
                    **({"detail": outcome.detail} if outcome.detail else {}),
                }
            )
        return outcome

    def _pull_one(
        self, principal_id: str, notebook: DueNotebook, deadline: float, *, force: bool
    ) -> PullOutcome:
        if self._pull is None:
            return PullOutcome(notebook.remote_path, "puller_unconfigured")
        path = notebook.remote_path
        left = deadline - self._monotonic()
        if left <= 0:
            return PullOutcome(path, "budget_exhausted")
        pull = self._pull.with_time_left(left)
        first = pull.stat(path)
        if first is None:
            return PullOutcome(path, "missing")
        daily = notebook.operating_date is not None
        if daily and first.document_id != notebook.document_id:
            # A document of that name that is not the one delivered: never read.
            return PullOutcome(path, "foreign_document")
        with self._sessions() as store:
            current = store.current_read(principal_id, path)
            own_pages = store.own_page_ids(principal_id, path)
            history = store.read_before(principal_id, path) if daily else ()
            edition = store.edition_at(principal_id, path)
        if edition is not None:
            # An immutable edition: only the very document that was confirmed is read.
            if edition.also_older:
                return PullOutcome(path, "path_in_both_ledgers")
            if edition.meeting_id != notebook.meeting_id:
                return PullOutcome(path, "edition_of_another_meeting")
            if edition.document_id is None or edition.document_id != first.document_id:
                return PullOutcome(path, "another_document")
        if not force:
            if current is not None and _same_identity(
                first, current.document_id, current.remote_modified_client
            ):
                return PullOutcome(path, "unchanged", current.read_id, current.version)
            seen = self._seen.get(path)
            if (
                current is None
                and seen is not None
                and _same_identity(first, seen.document_id, seen.modified_client)
            ):
                if path not in self._unopened:
                    return PullOutcome(path, "no_ink")
                if seen.version == first.version:
                    # Never opened, and not even the version moved.
                    return PullOutcome(path, "notebook_unopened")
        members = _archive_members(pull.download(path))
        # WP-RMNT-2: the summary pages my-pa put in front are not numbered, so
        # its own insert moves no inked position (`domain` module docstring).
        try:
            ink = ink_set(members, own_pages=own_pages)
        except NotebookFormatError as error:
            if error.code != "notebook_unopened":
                raise
            # Never opened on the tablet (WP-RMNT-2b): nothing to read yet, and
            # not downloaded again until the cloud identity moves.
            self._seen[path] = first
            self._unopened.add(path)
            return PullOutcome(path, "notebook_unopened")
        self._unopened.discard(path)
        base_pdf = members.get(ink.pdf_member) if ink.pdf_member else None
        if daily and hashlib.sha256(base_pdf or b"").hexdigest() != notebook.pdf_sha256:
            return PullOutcome(path, "foreign_document")
        if not ink.ink_pages and not history:
            self._seen[path] = first
            if daily and current is not None:
                self._wiped(principal_id, current)
            return PullOutcome(path, "no_ink")
        if len(ink.ink_pages) > MAX_INK_PAGES:
            return PullOutcome(path, "too_many_ink_pages")
        if current is not None and current.ink_set_sha256 == ink.sha256:
            # The digest covers each inked page's position, so equal digests
            # mean the same ink on the same pages (a page added after the last
            # inked one is not a change; the stored `page_count` stays that of
            # the rendered version). Record the identity
            # seen (a replaced document keeps its ink) so the next run is a stat.
            with self._sessions() as store:
                store.touch_remote(
                    principal_id,
                    current.read_id,
                    first.document_id,
                    first.modified_client,
                    self._clock(),
                )
            return PullOutcome(path, "unchanged", current.read_id, current.version)
        wanted = changed_pages(ink, history) if daily else ink.ink_pages
        if not wanted:
            # Pages came, went or moved; everything written on them has been read.
            if daily and current is not None and current.exported_transcription_id is None:
                self._wiped(principal_id, current)
                self._seen[path] = first
            elif current is not None:
                with self._sessions() as store:
                    store.touch_remote(
                        principal_id,
                        current.read_id,
                        first.document_id,
                        first.modified_client,
                        self._clock(),
                    )
            else:
                self._seen[path] = first
            return PullOutcome(path, "no_new_ink")
        annotations = pull.annotations(path)
        if self._renderer.page_count(annotations) != len(ink.pages):
            return PullOutcome(path, "page_count_mismatch")
        second = pull.stat(path)
        if second is None or not (
            second.document_id == first.document_id
            and second.modified_client == first.modified_client
            and second.version == first.version
        ):
            return PullOutcome(path, "changed_during_pull")
        # The annotations PDF has every page as the tablet shows it; a read's
        # page numbers are the user's (equal unless my-pa inserted pages).
        tablet = [ink.tablet_position(position) for position in wanted]
        images = self._renderer.render_pages(annotations, tablet)
        read_pages = []
        for position, image in zip(wanted, images, strict=True):
            typed = self._renderer.typed_text(base_pdf, ink.at(position).pdf_index)
            read_pages.append(
                NotebookReadPage(
                    number=position,
                    png=image.png,
                    png_sha256=image.sha256,
                    width=image.width,
                    height=image.height,
                    typed_text=typed,
                    heading=heading_of(typed),
                )
            )
        daily_pages = None
        if daily and base_pdf is not None:
            pdf = base_pdf
            daily_pages = located(
                ink,
                images,
                wanted,
                printed=lambda number, long_side: self._renderer.page_png(pdf, number, long_side),
                before=lambda page_id: self._last_image(principal_id, history, page_id),
                compare=self._renderer.compare_pages,
            )
        now = self._clock()
        name = path.rpartition("/")[2]
        with self._sessions() as store:
            version = store.latest_version(principal_id, path) + 1
            record = NotebookReadRecord(
                read_id=issue_identifier(IdKind.NOTEBOOK_READ),
                meeting_id=notebook.meeting_id,
                remote_path=path,
                notebook_name=name,
                version=version,
                status=NotebookReadStatus.PENDING,
                reason_code=None,
                ink_set_sha256=ink.sha256,
                ink_pages=wanted,
                page_count=len(ink.pages),
                document_id=first.document_id,
                remote_modified_client=first.modified_client,
                annotations_sha256=hashlib.sha256(annotations).hexdigest(),
                nas_folder=None,
                exported_transcription_id=None,
                created_at=now,
                updated_at=now,
                operating_date=notebook.operating_date,
                daily_pages=daily_pages,
            )
            store.insert_read(principal_id, record, read_pages)
        folder = self._folder(notebook.start_at, notebook.timezone_name, name, version)
        written = self._copy_pages(principal_id, folder, read_pages, name, annotations)
        if written == "nas_written":
            with self._sessions() as store:
                store.set_nas_folder(principal_id, record.read_id, folder, self._clock())
        return PullOutcome(path, "pulled", record.read_id, version)

    def _wiped(self, principal_id: str, read: NotebookReadRecord) -> None:
        """What this read holds was taken off the page before anybody used it: never use it."""
        with self._sessions() as store:
            store.set_status(
                principal_id,
                read.read_id,
                NotebookReadStatus.STALE,
                self._clock(),
                expected=(NotebookReadStatus.PENDING, NotebookReadStatus.TRANSCRIBED),
            )

    def _last_image(
        self, principal_id: str, history: Sequence[NotebookReadRecord], page_id: str
    ) -> bytes | None:
        """The image of a page as it was last read."""
        for read in history:
            for page in read.daily_pages or ():
                if page["page_id"] == page_id:
                    with self._sessions() as store:
                        stored = store.pages(principal_id, read.read_id, (page["page"],))
                    return stored[0].png if stored else None
        return None

    # ---- the NAS copy ---------------------------------------------------------------

    def _folder(self, start_at: datetime, timezone: str | None, name: str, version: int) -> str:
        try:
            zone = ZoneInfo(timezone or self._settings.timezone)
        except (KeyError, ValueError):
            zone = ZoneInfo(self._settings.timezone)
        day = start_at.astimezone(zone).date().isoformat()
        return f"{ANNOTATED_FOLDER}/{day}/{name}/v{version}"

    def _copy_pages(
        self,
        principal_id: str,
        folder: str,
        read_pages: Sequence[NotebookReadPage],
        name: str,
        annotations: bytes | None,
    ) -> str:
        files = [(f"{folder}/page-{page.number:02d}.png", page.png) for page in read_pages]
        if annotations is not None:
            files.append((f"{folder}/{name}.annotations.pdf", annotations))
        for path, data in files:
            code = self._write_once(principal_id, path, data)
            if code not in ("nas_written", "nas_unchanged"):
                return code
        return "nas_written"

    def export(self, principal_id: str) -> dict[str, int]:
        """Copy pages of reads that have none on the NAS, and each read's newest transcription."""
        counts: dict[str, int] = {}
        try:
            with self._sessions() as store:
                pending = store.unexported(principal_id, limit=MAX_EXPORTS_PER_RUN)
        except Exception:
            return {"export_failed": 1}
        for read in pending:
            code = self._export_one(principal_id, read)
            counts[code] = counts.get(code, 0) + 1
        return counts

    def _export_one(self, principal_id: str, read: NotebookReadRecord) -> str:
        """Copy the pages (unless refused for good), then the newest transcription.

        A failed page copy never holds back the transcription: its files have
        their own names in the same folder. A permanent refusal is recorded so
        the pages are not tried again; every attempt is stamped so the pass
        rotates through failing reads instead of retrying the same ones first.
        """
        refusal: str | None = None
        try:
            page_code, refusal = self._export_pages(principal_id, read)
            code = self._export_transcription(principal_id, read)
            return page_code if code == "exported" and page_code != "exported" else code
        finally:
            with self._sessions() as store:
                store.record_export_attempt(
                    principal_id, read.read_id, self._clock(), refusal=refusal
                )

    def _export_folder(self, read: NotebookReadRecord) -> str:
        if read.operating_date is not None:
            day = f"{ANNOTATED_FOLDER}/{read.operating_date.isoformat()}"
            return read.nas_folder or f"{day}/{read.notebook_name}/v{read.version}"
        return read.nas_folder or self._folder(
            read.meeting_start_at or read.created_at, None, read.notebook_name, read.version
        )

    def _export_pages(self, principal_id: str, read: NotebookReadRecord) -> tuple[str, str | None]:
        if read.nas_folder is not None or read.nas_refusal is not None:
            return "exported", None
        folder = self._export_folder(read)
        with self._sessions() as store:
            stored = store.pages(principal_id, read.read_id, read.ink_pages)
        code = self._copy_pages(principal_id, folder, stored, read.notebook_name, None)
        if code != "nas_written":
            return code, (None if code in _TRANSIENT_NAS_CODES else code)
        with self._sessions() as store:
            store.set_nas_folder(principal_id, read.read_id, folder, self._clock())
        return "exported", None

    def _export_transcription(self, principal_id: str, read: NotebookReadRecord) -> str:
        folder = self._export_folder(read)
        with self._sessions() as store:
            latest = store.latest_transcription(principal_id, read.read_id)
        if latest is None or latest.transcription_id == read.exported_transcription_id:
            return "exported"
        base = f"{folder}/transcription-{latest.transcription_id}"
        document = dict(latest.document)
        markdown = transcription_markdown(
            document,
            title=read.meeting_title or read.notebook_name,
            version=read.version,
            client=latest.client_id,
        )
        for path, data in (
            (
                f"{base}.json",
                json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False).encode(),
            ),
            (f"{base}.md", markdown.encode("utf-8")),
        ):
            code = self._write_once(principal_id, path, data)
            if code not in ("nas_written", "nas_unchanged"):
                return code
        if read.operating_date is not None:
            code = self._export_feedback(principal_id, read, read.operating_date, latest)
            if code not in ("nas_written", "nas_unchanged"):
                return code
        with self._sessions() as store:
            store.mark_exported(principal_id, read.read_id, latest.transcription_id, self._clock())
        return "exported"

    def _export_feedback(
        self,
        principal_id: str,
        read: NotebookReadRecord,
        day: date,
        transcription: NotebookTranscriptionRecord,
    ) -> str:
        """The daily notebook's notes, tied to the printed actions (`daily_notebook_feedback`)."""
        with self._sessions() as store:
            stored = store.pages(principal_id, read.read_id, read.ink_pages)
            history = store.read_before(principal_id, read.remote_path)
            delivered = store.report_pdf_sha256(principal_id, day)
        name = f"{self._settings.days_root}/{day.isoformat()}/{ANCHORS_NAME}"
        try:
            anchors = self._read_file(name)
            earlier = [
                data
                for before in history
                if before.exported_transcription_id is not None
                and before.version <= read.version
                and (
                    data := self._read_file(
                        f"{self._export_folder(before)}/"
                        f"{feedback_name(before.exported_transcription_id)}"
                    )
                )
                is not None
            ]
        except FilesRefusal:
            return "feedback_files_unavailable"  # written once: not without what stood there
        if anchors is None or delivered is None:
            return "feedback_without_anchors"
        try:
            said = feedback_of(
                read, transcription, stored, anchors=anchors, pdf_sha256=delivered, earlier=earlier
            )
        except AnchorsError:
            return "feedback_anchors_mismatch"
        path = f"{self._export_folder(read)}/{feedback_name(transcription.transcription_id)}"
        return self._write_once(principal_id, path, said)

    def _read_file(self, path: str) -> bytes | None:
        """One workspace file whole, or `None` when it is not there."""
        store = self._stores(self._settings.workspace_id)
        try:
            entry = store.stat(path)
            if entry.size is None or entry.size > _MAX_JSON_BYTES:
                return None
            reader = store.open_download(path, expected_version=entry.version)
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return None
            raise
        try:
            return b"".join(reader.read_range(0, entry.size))
        finally:
            reader.close()

    def _write_once(self, principal_id: str, path: str, data: bytes) -> str:
        """Create `path` with `data`; an existing equal file is fine; never overwrite."""
        del principal_id
        digest = hashlib.sha256(data).hexdigest()
        try:
            store = self._stores(self._settings.workspace_id)
            with self._unit_of_work() as unit:
                unit.file_workspace.lock_workspace(self._settings.workspace_id)
                try:
                    current = store.stat(path, include_sha256=True)
                except FilesRefusal as refusal:
                    if refusal.reason is not FilesReason.NOT_FOUND:
                        raise
                    current = None
                if current is not None:
                    return "nas_unchanged" if current.sha256 == digest else "nas_exists"
                try:
                    store.mkdir(path.rsplit("/", 1)[0], parents=True)
                except FilesRefusal as refusal:
                    if refusal.reason is not FilesReason.EXISTS:
                        raise
                upload_id = issue_identifier(IdKind.FILE_UPLOAD)
                store.begin_upload(upload_id)
                try:
                    store.append_upload(upload_id, 0, (data,), limit=len(data))
                    length, staged_digest, staged = store.upload_digest(upload_id)
                    if length != len(data) or staged_digest != digest:
                        return "nas_digest_mismatch"
                    store.publish_upload(
                        upload_id, path, length=length, sha256=digest, staged_version=staged
                    )
                finally:
                    store.discard_upload(upload_id)
            return "nas_written"
        except FilesRefusal as refusal:
            return f"nas_{refusal.reason.value}"
        except Exception:
            return "nas_unavailable"


# ---- the capabilities -----------------------------------------------------------------


def _read_summary(read: NotebookReadRecord) -> dict[str, object]:
    return {
        "read_id": read.read_id,
        "meeting_id": read.meeting_id,
        "meeting_title": read.meeting_title,
        "meeting_start_at": (
            None if read.meeting_start_at is None else read.meeting_start_at.isoformat()
        ),
        "notebook_name": read.notebook_name,
        "version": read.version,
        "ink_set_sha256": read.ink_set_sha256,
        "ink_pages": list(read.ink_pages),
        "page_count": read.page_count,
        "status": read.status.value,
        "pulled_at": read.created_at.isoformat(),
        **(
            {}
            if read.operating_date is None
            else {"daily_report": {"operating_date": read.operating_date.isoformat()}}
        ),
    }


def pending_payload(
    sessions: Sessions, principal_id: str, *, limit: int, cursor: str | None
) -> dict[str, object]:
    """`notebooks.transcription.pending`: the pending reads, oldest first."""
    if not 1 <= limit <= _MAX_PENDING_LIMIT:
        raise InvalidRequestError(SafeDetail.LIMIT)
    with sessions() as store:
        found = store.pending(principal_id, limit=limit + 1, after_read_id=cursor)
    page = found[:limit]
    return {
        "reads": [_read_summary(read) for read in page],
        "next_cursor": page[-1].read_id if len(found) > limit else None,
    }


def _current(read: NotebookReadRecord | None, version: int) -> NotebookReadRecord:
    if read is None:
        raise NotFoundError(SafeDetail.READ_ID)
    if read.status is NotebookReadStatus.STALE or read.version != version:
        raise ConflictError(SafeDetail.VERSION)
    return read


def pages_payload(
    sessions: Sessions,
    principal_id: str,
    *,
    read_id: str,
    version: int,
    pages: Sequence[int] | None,
) -> dict[str, object]:
    """`notebooks.transcription.pages`: up to 4 ink pages, each PNG within the answer cap."""
    with sessions() as store:
        read = _current(store.read(principal_id, read_id), version)
        requested = list(pages) if pages else list(read.ink_pages[:MAX_PAGES_PER_CALL])
        if len(requested) > MAX_PAGES_PER_CALL or len(set(requested)) != len(requested):
            raise InvalidRequestError(SafeDetail.PAGES)
        if any(number not in read.ink_pages for number in requested):
            raise InvalidRequestError(SafeDetail.PAGES, SafeDetail.NOT_INK_PAGE)
        requested.sort()
        sizes = store.page_sizes(principal_id, read_id)
        chosen: list[int] = []
        total = 0
        for number in requested:
            size = sizes.get(number, 0)
            if chosen and total + size > MAX_CALL_PNG_BYTES:
                break
            chosen.append(number)
            total += size
        stored = store.pages(principal_id, read_id, chosen)
    if [page.number for page in stored] != chosen:
        raise ConflictError(SafeDetail.PAGES)
    left = [number for number in requested if number not in chosen]
    if not left:
        after = [number for number in read.ink_pages if number > chosen[-1]]
        left = after[:MAX_PAGES_PER_CALL]
    return {
        "schema": PAGES_SCHEMA,
        **_read_summary(read),
        "pages": [
            {
                "page": page.number,
                "heading": page.heading,
                "typed_text": page.typed_text,
                "image": {
                    "media_type": "image/png",
                    "content_base64": base64.b64encode(page.png).decode("ascii"),
                    "sha256": page.png_sha256,
                    "byte_length": len(page.png),
                    "width": page.width,
                    "height": page.height,
                },
            }
            for page in stored
        ],
        "next_pages": left,
    }


def submit_payload(
    sessions: Sessions,
    principal_id: str,
    *,
    client_id: str,
    read_id: str,
    version: int,
    ink_set_sha256: str,
    transcription: Mapping[str, object],
    at: datetime,
) -> dict[str, object]:
    """`notebooks.transcription.submit`: store one transcription of the current version."""
    with sessions() as store:
        read = store.read_for_update(principal_id, read_id)
        if read is None:
            raise NotFoundError(SafeDetail.READ_ID)
        if read.version != version:
            raise ConflictError(SafeDetail.VERSION)
        if read.ink_set_sha256 != ink_set_sha256:
            raise ConflictError(SafeDetail.INK_SET_SHA256)
        try:
            valid = validate_transcription(transcription, ink_pages=read.ink_pages)
        except TranscriptionError as refusal:
            if refusal.code == "not_ink_page":
                raise InvalidRequestError(
                    SafeDetail.TRANSCRIPTION, SafeDetail.NOT_INK_PAGE
                ) from None
            if refusal.code == "too_large":
                raise InvalidRequestError(SafeDetail.TRANSCRIPTION, SafeDetail.TOO_LARGE) from None
            raise InvalidRequestError(SafeDetail.TRANSCRIPTION) from None
        # A replay is answered before staleness: a client retrying a submit that
        # landed before a newer version was pulled sees `replayed`, not a conflict.
        existing = store.transcription_by_digest(principal_id, read_id, valid.sha256)
        if existing is not None:
            return {
                "transcription_id": existing.transcription_id,
                "read_id": read_id,
                "version": read.version,
                "status": read.status.value,
                "entry_count": existing.entry_count,
                "document_sha256": existing.document_sha256,
                "replayed": True,
            }
        _current(read, version)
        if store.transcription_count(principal_id, read_id) >= MAX_TRANSCRIPTIONS_PER_READ:
            # Not `conflict`: that tells a client to list again, and a newer
            # listing would not lift this cap. Refused as a request, not retried.
            raise InvalidRequestError(SafeDetail.TRANSCRIPTION, SafeDetail.LIMIT)
        record = NotebookTranscriptionRecord(
            transcription_id=issue_identifier(IdKind.NOTEBOOK_TRANSCRIPTION),
            read_id=read_id,
            version=read.version,
            ink_set_sha256=read.ink_set_sha256,
            client_id=client_id[:200],
            document=valid.document,
            document_sha256=valid.sha256,
            entry_count=valid.entry_count,
            created_at=at,
        )
        store.insert_transcription(principal_id, record, TRANSCRIPTION_SCHEMA)
        store.set_status(
            principal_id,
            read_id,
            NotebookReadStatus.TRANSCRIBED,
            at,
            expected=(
                NotebookReadStatus.PENDING,
                NotebookReadStatus.TRANSCRIBED,
                NotebookReadStatus.APPENDED,
                NotebookReadStatus.FAILED,
            ),
        )
    return {
        "transcription_id": record.transcription_id,
        "read_id": read_id,
        "version": read.version,
        "status": NotebookReadStatus.TRANSCRIBED.value,
        "entry_count": valid.entry_count,
        "document_sha256": valid.sha256,
        "replayed": False,
    }
