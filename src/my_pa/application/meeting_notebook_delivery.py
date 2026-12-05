"""Meeting notebooks: which Meetings get one, when, and the delivery ledger (WP-RMNB N2-N6).

`MeetingNotebookDelivery.run_due` is the cycles-plane step: every tick it reads
the Meetings starting in `(now, now + lead]` that are not cancelled, and for
each one decides, builds, checks, copies to the NAS and uploads:

* **Skip** (operator answer Q2): a Meeting with no attendee other than RMF gets
  no notebook, whatever its prep. "RMF" is the owner's address set
  (`self_from_sent_lane_v3`, WP-SELFADDR). An attendee with no email cannot be
  shown to be RMF and counts as someone else; with no owner address known at
  all, every attendee counts as someone else (fail towards delivering).
* **Standup** (N4 as amended by Q3): the Meeting of the configured standup
  series. Its Field Notes are read from the files workspace at
  `My PA/Standup/Field Notes/{yyyymmdd}-tbr-standup-field-notes.pdf`. Present:
  the prep pages go before them (`standup_combined`), unless their first page
  already is a prep page (skipped `already_prepended`: never prepend twice).
  Missing: nothing until 30 minutes before the start, then the prep pages alone
  with the "Field notes not yet published" marker (`standup_prep_only`); when
  the Field Notes arrive before the start, the combined notebook replaces it.
* **Ledger** (`meeting_notebook_deliveries`): one row per (Meeting, prep
  version, kind). A delivered row whose bytes equal the build is the end of it:
  **the same bytes are never uploaded twice**. A newer prep version is a new row
  and replaces the notebook in place (same name). A failed upload is retried
  with backoff (1, 2, 4, 8, then every 15 minutes) until the Meeting starts;
  the last failure before the start writes one `meeting_notebooks.gave_up`
  line (the operator's notice; there is no other notification path). After the
  start a Meeting is no longer due, so nothing changes.
* **Checks before upload** (N5): a failed check blocks the upload and the row
  is `failed` with reason `check`; the same bytes are not rebuilt into a
  second attempt.
* **Never over ink** (operator correction, 2026-12-05): `put --force`
  recreates the cloud document and deletes any handwriting on it. Before every
  upload the uploader is asked `has_ink`; when the notebook there has ink it
  is kept, the row is `skipped` with reason `has_ink`, the new build goes to
  the NAS copy only, and one `meeting_notebooks.has_ink` line is the
  operator's notice. A failure to tell is an upload failure (retried), never
  a replace.
* **NAS copy** (N3): every built notebook is also written through the files
  workspace store to `My PA/Notebooks/{TBR Meetings|TBR Standup}/<name>.pdf`,
  before the upload, so a cloud failure never loses a notebook. A NAS failure
  is counted and never blocks the upload.

Log lines carry closed codes, counts and Meeting ids only: never a title, an
attendee, prep text or tool output.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from my_pa.contracts.ports import (
    FileWorkspaceStore,
    NotebookDeliveryError,
    NotebookDeliveryKind,
    NotebookDeliveryPort,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
    NotebookMeetingInput,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.addresses import address_match_key
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.notebook import (
    PAGE_HEIGHT,
    PAGE_WIDTH,
    FieldNotesInfo,
    Font,
    Measure,
    NotebookLayout,
    NotebookMeeting,
    build_regular_notebook,
    build_standup_prep,
)
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "FIELD_NOTES_PREFIX",
    "MAX_MEETINGS_PER_RUN",
    "NAS_MEETINGS_FOLDER",
    "NAS_STANDUP_FOLDER",
    "NAS_VERSION_CAUSE",
    "STANDUP_FIELD_NOTES_GRACE",
    "BuiltNotebook",
    "FieldNotes",
    "MeetingNotebookDelivery",
    "NotebookOutcome",
    "NotebookPdfPort",
    "NotebookRunReport",
    "NotebookSettings",
    "backoff",
    "field_notes_path",
    "has_other_attendee",
]

NAS_MEETINGS_FOLDER: Final = "My PA/Notebooks/TBR Meetings"
NAS_STANDUP_FOLDER: Final = "My PA/Notebooks/TBR Standup"
FIELD_NOTES_PREFIX: Final = "My PA/Standup/Field Notes"
NAS_VERSION_CAUSE: Final = "meeting_notebooks.nas_copy"
#: N4: the prep pages alone go out only from 30 minutes before the start.
STANDUP_FIELD_NOTES_GRACE: Final = timedelta(minutes=30)
#: The most Meetings one tick handles (a bound, not a quota: the window is an hour).
MAX_MEETINGS_PER_RUN: Final = 20
#: The largest Field Notes PDF read (the bot's PDFs are a few hundred kilobytes).
MAX_FIELD_NOTES_BYTES: Final = 50_000_000
_BACKOFF_CAP: Final = timedelta(minutes=15)


def backoff(attempts: int) -> timedelta:
    """The wait after the `attempts`-th failure: 1, 2, 4, 8, then 15 minutes."""
    return min(timedelta(minutes=2 ** max(attempts - 1, 0)), _BACKOFF_CAP)


def field_notes_path(meeting: NotebookMeetingInput) -> str:
    """`My PA/Standup/Field Notes/{yyyymmdd}-tbr-standup-field-notes.pdf`, local date."""
    local = meeting.start_at.astimezone(ZoneInfo(meeting.timezone_name))
    return f"{FIELD_NOTES_PREFIX}/{local:%Y%m%d}-tbr-standup-field-notes.pdf"


def has_other_attendee(meeting: NotebookMeetingInput, self_addresses: tuple[str, ...]) -> bool:
    """Operator answer Q2: at least one attendee who is not RMF (module docstring)."""
    own = {address_match_key(address) for address in self_addresses}
    return any(
        email is None or address_match_key(email) not in own for email in meeting.attendee_emails
    )


@dataclass(frozen=True, slots=True)
class FieldNotes:
    """The Field Notes as the merge needs them: their bytes and what the renderer read."""

    data: bytes = field(repr=False)
    info: FieldNotesInfo

    @property
    def page_count(self) -> int:
        return self.info.page_count

    @property
    def already_prepended(self) -> bool:
        return self.info.already_prepended


class NotebookPdfPort(Protocol):
    """The rendering adapter (`infrastructure.meeting_notebooks.render.NotebookPdf`)."""

    def measure(self, text: str, font: Font, size: float) -> float: ...

    def field_notes_info(self, data: bytes) -> FieldNotesInfo: ...

    def render(
        self, layout: NotebookLayout, *, page_size: tuple[float, float] | None = None
    ) -> bytes: ...

    def merge(self, prep_pdf: bytes, field_notes: bytes) -> bytes: ...

    def check(
        self,
        layout: NotebookLayout,
        native: bytes,
        final: bytes,
        *,
        expected_pages: int,
        page_size: tuple[float, float],
        regular: bool,
    ) -> tuple[str, ...]: ...


@dataclass(frozen=True, slots=True)
class NotebookSettings:
    """WP-RMNB N6, validated by `bootstrap.settings` before this is built."""

    lead: timedelta
    remote_folder: str
    standup_folder: str
    standup_series_id: str | None
    workspace_id: str


@dataclass(frozen=True, slots=True)
class BuiltNotebook:
    """A built, checked notebook: what would be uploaded and where."""

    kind: NotebookDeliveryKind
    layout: NotebookLayout
    pdf: bytes = field(repr=False)
    page_count: int
    sha256: str
    failures: tuple[str, ...]
    folder: str
    nas_path: str


@dataclass(frozen=True, slots=True)
class NotebookOutcome:
    """What happened to one Meeting: a closed code, and the ledger key when one was written."""

    meeting_id: str
    code: str
    kind: NotebookDeliveryKind | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class NotebookRunReport:
    """One tick: how many Meetings were due, and counts by outcome code."""

    due: int
    counts: Mapping[str, int]


type Log = Callable[[Mapping[str, object]], None]


class MeetingNotebookDelivery:
    """The notebook step, `notebooks deliver` and `notebooks preview` (module docstring)."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        stores: Callable[[str], FileWorkspaceStore],
        pdf: NotebookPdfPort,
        delivery: NotebookDeliveryPort | None,
        settings: NotebookSettings,
        clock: Callable[[], datetime],
        log: Log,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._stores = stores
        self._pdf = pdf
        self._delivery = delivery
        self._settings = settings
        self._clock = clock
        self._log = log

    # ---- the step -------------------------------------------------------------------

    def run_due(self, principal_id: str) -> NotebookRunReport:
        """One tick over the due Meetings; one Meeting's failure never stops the others."""
        now = self._clock()
        with self._unit_of_work() as unit:
            due = unit.meeting_notebooks.due_meetings(
                principal_id,
                after=now,
                until=now + self._settings.lead,
                limit=MAX_MEETINGS_PER_RUN,
            )
            own = unit.meeting_notebooks.self_addresses(principal_id) if due else ()
        counts: dict[str, int] = {}
        for meeting in due:
            try:
                code = self._process(principal_id, meeting, own, now=now, operator=False).code
            except Exception:
                code = "internal_error"
                self._log(
                    {
                        "event": "meeting_notebooks.meeting_failed",
                        "meeting_id": meeting.meeting_id,
                        "reason": "internal_error",
                    }
                )
            counts[code] = counts.get(code, 0) + 1
        return NotebookRunReport(due=len(due), counts=dict(sorted(counts.items())))

    # ---- the operator CLI -----------------------------------------------------------

    def deliver_now(self, principal_id: str, meeting_id: str) -> NotebookOutcome:
        """`notebooks deliver`: build and upload now, ignoring the window and the backoff.

        The skip rules and the same-bytes rule still hold.
        """
        with self._unit_of_work() as unit:
            meeting = unit.meeting_notebooks.meeting_input(principal_id, meeting_id)
            own = unit.meeting_notebooks.self_addresses(principal_id)
        if meeting is None:
            return NotebookOutcome(meeting_id=meeting_id, code="not_found")
        return self._process(principal_id, meeting, own, now=self._clock(), operator=True)

    def preview(self, principal_id: str, meeting_id: str) -> BuiltNotebook | None:
        """`notebooks preview`: the notebook as it would be built now; nothing written."""
        with self._unit_of_work() as unit:
            meeting = unit.meeting_notebooks.meeting_input(principal_id, meeting_id)
        if meeting is None:
            return None
        notes = self._field_notes(meeting) if self._is_standup(meeting) else None
        if notes is not None and notes.already_prepended:
            notes = None
        return self.build(meeting, notes, standup=self._is_standup(meeting))

    # ---- building --------------------------------------------------------------------

    def _is_standup(self, meeting: NotebookMeetingInput) -> bool:
        series = self._settings.standup_series_id
        return series is not None and meeting.meeting_series_id == series

    def build(
        self, meeting: NotebookMeetingInput, notes: FieldNotes | None, *, standup: bool
    ) -> BuiltNotebook:
        """Lay out, render and check one notebook (pure apart from the renderer)."""
        subject = NotebookMeeting(
            meeting_id=meeting.meeting_id,
            title=meeting.title,
            start_at=meeting.start_at,
            end_at=meeting.end_at,
            timezone_name=meeting.timezone_name,
        )
        measure: Measure = self._pdf.measure
        native_size = (PAGE_WIDTH, PAGE_HEIGHT)
        if not standup:
            layout = build_regular_notebook(subject, meeting.prep_markdown, measure)
            pdf = self._pdf.render(layout)
            failures = self._pdf.check(
                layout,
                pdf,
                pdf,
                expected_pages=4 + layout.detail_pages,
                page_size=native_size,
                regular=True,
            )
            return BuiltNotebook(
                kind=NotebookDeliveryKind.REGULAR,
                layout=layout,
                pdf=pdf,
                page_count=len(layout.pages),
                sha256=hashlib.sha256(pdf).hexdigest(),
                failures=failures,
                folder=self._settings.remote_folder,
                nas_path=f"{NAS_MEETINGS_FOLDER}/{layout.name}.pdf",
            )
        originals = 0 if notes is None else notes.page_count
        layout = build_standup_prep(
            subject, meeting.prep_markdown, measure, original_pages=originals
        )
        native = self._pdf.render(layout)
        if notes is None:
            final, size, kind = native, native_size, NotebookDeliveryKind.STANDUP_PREP_ONLY
        else:
            size = (notes.info.width, notes.info.height)
            scaled = (
                native
                if _same_size(size, native_size)
                else self._pdf.render(layout, page_size=size)
            )
            final = self._pdf.merge(scaled, notes.data)
            kind = NotebookDeliveryKind.STANDUP_COMBINED
        expected = len(layout.pages) + originals
        failures = self._pdf.check(
            layout,
            native,
            final,
            expected_pages=expected,
            page_size=size,
            regular=False,
        )
        return BuiltNotebook(
            kind=kind,
            layout=layout,
            pdf=final,
            page_count=expected,
            sha256=hashlib.sha256(final).hexdigest(),
            failures=failures,
            folder=self._settings.standup_folder,
            nas_path=f"{NAS_STANDUP_FOLDER}/{layout.name}.pdf",
        )

    # ---- the per-Meeting decision -----------------------------------------------------

    def _process(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        own: tuple[str, ...],
        *,
        now: datetime,
        operator: bool,
    ) -> NotebookOutcome:
        standup = self._is_standup(meeting)
        regular_kind = (
            NotebookDeliveryKind.STANDUP_COMBINED if standup else NotebookDeliveryKind.REGULAR
        )
        if not has_other_attendee(meeting, own):
            return self._skip(principal_id, meeting, regular_kind, "self_only", now)
        notes: FieldNotes | None = None
        if standup:
            notes = self._field_notes(meeting)
            if notes is not None and notes.already_prepended:
                return self._skip(
                    principal_id,
                    meeting,
                    NotebookDeliveryKind.STANDUP_COMBINED,
                    "already_prepended",
                    now,
                )
            if notes is None:
                with self._unit_of_work() as unit:
                    combined = unit.meeting_notebooks.read_delivery(
                        principal_id,
                        meeting.meeting_id,
                        meeting.prep_version_number,
                        NotebookDeliveryKind.STANDUP_COMBINED,
                    )
                if combined is not None and combined.status is NotebookDeliveryStatus.DELIVERED:
                    # The combined notebook is out; Field Notes vanishing later never
                    # replaces it with the prep pages alone.
                    return NotebookOutcome(
                        meeting.meeting_id, "unchanged", NotebookDeliveryKind.STANDUP_COMBINED
                    )
                if not operator and now < meeting.start_at - STANDUP_FIELD_NOTES_GRACE:
                    return NotebookOutcome(meeting.meeting_id, "waiting_field_notes")
        built = self.build(meeting, notes, standup=standup)
        with self._unit_of_work() as unit:
            row = unit.meeting_notebooks.read_delivery(
                principal_id, meeting.meeting_id, meeting.prep_version_number, built.kind
            )
            latest = (
                unit.meeting_notebooks.latest_delivery(principal_id, meeting.meeting_id, built.kind)
                if row is None
                else None
            )
        if (
            latest is not None
            and latest.status is NotebookDeliveryStatus.DELIVERED
            and latest.pdf_sha256 == built.sha256
        ):
            # A newer prep version that builds the same bytes (its changes were all in
            # dropped sections or tags): record it as delivered there, upload nothing.
            self._save(
                principal_id,
                meeting,
                built,
                None,
                now=now,
                status=NotebookDeliveryStatus.DELIVERED,
                reason=None,
                attempts=0,
                next_attempt_at=None,
                remote_path=latest.remote_path,
                delivered_at=latest.delivered_at,
            )
            return NotebookOutcome(meeting.meeting_id, "unchanged", built.kind)
        if row is not None and row.pdf_sha256 == built.sha256:
            if row.status is NotebookDeliveryStatus.DELIVERED:
                return NotebookOutcome(meeting.meeting_id, "unchanged", built.kind)
            if row.status is NotebookDeliveryStatus.SKIPPED and row.reason_code == "has_ink":
                return NotebookOutcome(meeting.meeting_id, "skipped_has_ink", built.kind, "has_ink")
            if row.status is NotebookDeliveryStatus.FAILED and row.reason_code == "check":
                return NotebookOutcome(meeting.meeting_id, "failed_check", built.kind, "check")
            if (
                not operator
                and row.status is NotebookDeliveryStatus.FAILED
                and (row.next_attempt_at is None or now < row.next_attempt_at)
            ):
                return NotebookOutcome(meeting.meeting_id, "backoff", built.kind)
        attempts = 0 if row is None or row.pdf_sha256 != built.sha256 else row.attempts
        if built.failures:
            self._save(
                principal_id,
                meeting,
                built,
                row,
                now=now,
                status=NotebookDeliveryStatus.FAILED,
                reason="check",
                attempts=attempts,
                next_attempt_at=None,
            )
            self._log(
                {
                    "event": "meeting_notebooks.check_failed",
                    "meeting_id": meeting.meeting_id,
                    "checks": list(built.failures),
                }
            )
            return NotebookOutcome(meeting.meeting_id, "failed_check", built.kind, "check")
        nas = self._write_nas(principal_id, built)
        if nas != "nas_written" and nas != "nas_unchanged":
            self._log(
                {
                    "event": "meeting_notebooks.nas_copy",
                    "meeting_id": meeting.meeting_id,
                    "outcome": nas,
                }
            )
        if self._delivery is None:
            reason = "uploader_unconfigured"
            remote: str | None = None
        else:
            target = f"{built.folder}/{built.layout.name}"
            try:
                # `put --force` recreates the document and deletes its handwriting:
                # never replace a notebook that has ink on it.
                if self._delivery.has_ink(target):
                    return self._keep_inked(principal_id, meeting, built, row, target, nas, now)
                remote = self._delivery.put(built.folder, built.layout.name, built.pdf)
                reason = ""
            except NotebookDeliveryError as error:
                remote, reason = None, error.code
        if remote is not None:
            self._save(
                principal_id,
                meeting,
                built,
                row,
                now=now,
                status=NotebookDeliveryStatus.DELIVERED,
                reason=None,
                attempts=attempts + 1,
                next_attempt_at=None,
                remote_path=remote,
                delivered_at=self._clock(),
            )
            self._log(
                {
                    "event": "meeting_notebooks.delivered",
                    "meeting_id": meeting.meeting_id,
                    "kind": built.kind.value,
                    "pages": built.page_count,
                    "bytes": len(built.pdf),
                    "sha256": built.sha256,
                    "nas": nas,
                }
            )
            return NotebookOutcome(meeting.meeting_id, "delivered", built.kind)
        attempts += 1
        retry_at: datetime | None = now + backoff(attempts)
        if retry_at is not None and retry_at >= meeting.start_at:
            retry_at = None
        self._save(
            principal_id,
            meeting,
            built,
            row,
            now=now,
            status=NotebookDeliveryStatus.FAILED,
            reason=reason,
            attempts=attempts,
            next_attempt_at=retry_at,
        )
        self._log(
            {
                "event": "meeting_notebooks.gave_up"
                if retry_at is None
                else "meeting_notebooks.upload_failed",
                "meeting_id": meeting.meeting_id,
                "kind": built.kind.value,
                "reason": reason,
                "attempts": attempts,
            }
        )
        return NotebookOutcome(meeting.meeting_id, "failed", built.kind, reason)

    # ---- ledger writes ----------------------------------------------------------------

    def _keep_inked(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        built: BuiltNotebook,
        row: NotebookDeliveryRecord | None,
        target: str,
        nas: str,
        now: datetime,
    ) -> NotebookOutcome:
        """The cloud notebook has handwriting: keep it, the NAS copy has the new build."""
        self._save(
            principal_id,
            meeting,
            built,
            row,
            now=now,
            status=NotebookDeliveryStatus.SKIPPED,
            reason="has_ink",
            attempts=0 if row is None else row.attempts,
            next_attempt_at=None,
            remote_path=target,
        )
        self._log(
            {
                "event": "meeting_notebooks.has_ink",
                "meeting_id": meeting.meeting_id,
                "kind": built.kind.value,
                "nas": nas,
            }
        )
        return NotebookOutcome(meeting.meeting_id, "skipped_has_ink", built.kind, "has_ink")

    def _skip(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        kind: NotebookDeliveryKind,
        reason: str,
        now: datetime,
    ) -> NotebookOutcome:
        """Record a skip once (a repeated tick leaves the row alone); a delivery is never undone."""
        with self._unit_of_work() as unit:
            ledger = unit.meeting_notebooks
            row = ledger.read_delivery(
                principal_id, meeting.meeting_id, meeting.prep_version_number, kind
            )
            if row is None or (
                row.status is not NotebookDeliveryStatus.DELIVERED and row.reason_code != reason
            ):
                ledger.save_delivery(
                    principal_id,
                    NotebookDeliveryRecord(
                        meeting_id=meeting.meeting_id,
                        prep_version_number=meeting.prep_version_number,
                        kind=kind,
                        status=NotebookDeliveryStatus.SKIPPED,
                        reason_code=reason,
                        pdf_sha256=None,
                        page_count=None,
                        remote_path=None,
                        attempts=0 if row is None else row.attempts,
                        next_attempt_at=None,
                        delivered_at=None,
                        created_at=now if row is None else row.created_at,
                        updated_at=now if row is None else max(now, row.created_at),
                    ),
                )
        return NotebookOutcome(meeting.meeting_id, f"skipped_{reason}", kind, reason)

    def _save(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        built: BuiltNotebook,
        row: NotebookDeliveryRecord | None,
        *,
        now: datetime,
        status: NotebookDeliveryStatus,
        reason: str | None,
        attempts: int,
        next_attempt_at: datetime | None,
        remote_path: str | None = None,
        delivered_at: datetime | None = None,
    ) -> None:
        created = now if row is None else row.created_at
        record = NotebookDeliveryRecord(
            meeting_id=meeting.meeting_id,
            prep_version_number=meeting.prep_version_number,
            kind=built.kind,
            status=status,
            reason_code=reason,
            pdf_sha256=built.sha256,
            page_count=built.page_count,
            remote_path=remote_path,
            attempts=attempts,
            next_attempt_at=next_attempt_at,
            delivered_at=delivered_at,
            created_at=created,
            updated_at=max(now, created),
        )
        if status is NotebookDeliveryStatus.DELIVERED and delivered_at is not None:
            record = replace(record, updated_at=max(delivered_at, created))
        with self._unit_of_work() as unit:
            unit.meeting_notebooks.save_delivery(principal_id, record)

    # ---- the files workspace ------------------------------------------------------------

    def _field_notes(self, meeting: NotebookMeetingInput) -> FieldNotes | None:
        """The day's Field Notes, or `None` when absent or unreadable (logged by code)."""
        path = field_notes_path(meeting)
        try:
            store = self._stores(self._settings.workspace_id)
            entry = store.stat(path)
            if entry.size is None or entry.size > MAX_FIELD_NOTES_BYTES:
                raise FilesRefusal("path", FilesReason.TOO_LARGE)
            reader = store.open_download(path, expected_version=entry.version)
            try:
                data = b"".join(reader.read_range(0, entry.size))
            finally:
                reader.close()
        except FilesRefusal as refusal:
            if refusal.reason is not FilesReason.NOT_FOUND:
                self._log(
                    {
                        "event": "meeting_notebooks.field_notes",
                        "meeting_id": meeting.meeting_id,
                        "outcome": refusal.reason.value,
                    }
                )
            return None
        except Exception:
            self._log(
                {
                    "event": "meeting_notebooks.field_notes",
                    "meeting_id": meeting.meeting_id,
                    "outcome": "unavailable",
                }
            )
            return None
        try:
            info = self._pdf.field_notes_info(data)
        except Exception:
            self._log(
                {
                    "event": "meeting_notebooks.field_notes",
                    "meeting_id": meeting.meeting_id,
                    "outcome": "unreadable_pdf",
                }
            )
            return None
        return FieldNotes(data=data, info=info)

    def _write_nas(self, principal_id: str, built: BuiltNotebook) -> str:
        """The NAS copy (N3); a closed outcome code, never raises."""
        workspace = self._settings.workspace_id
        path = built.nas_path
        try:
            store = self._stores(workspace)
            with self._unit_of_work() as unit:
                rows = unit.file_workspace
                rows.lock_workspace(workspace)
                try:
                    current = store.stat(path, include_sha256=True)
                except FilesRefusal as refusal:
                    if refusal.reason is not FilesReason.NOT_FOUND:
                        raise
                    current = None
                if current is not None and current.sha256 == built.sha256:
                    return "nas_unchanged"
                if current is None:
                    try:
                        store.mkdir(path.rsplit("/", 1)[0], parents=True)
                    except FilesRefusal as refusal:
                        if refusal.reason is not FilesReason.EXISTS:
                            raise
                upload_id = issue_identifier(IdKind.FILE_UPLOAD)
                store.begin_upload(upload_id)
                try:
                    store.append_upload(upload_id, 0, (built.pdf,), limit=len(built.pdf))
                    length, digest, staged = store.upload_digest(upload_id)
                    if length != len(built.pdf) or digest != built.sha256:
                        return "nas_digest_mismatch"
                    if current is None:
                        store.publish_upload(
                            upload_id, path, length=length, sha256=digest, staged_version=staged
                        )
                    else:
                        version_id = issue_identifier(IdKind.FILE_VERSION)
                        published = store.publish_upload(
                            upload_id,
                            path,
                            length=length,
                            sha256=digest,
                            expected_version=current.version,
                            preimage_version_id=version_id,
                            staged_version=staged,
                        )
                        rows.record_version(
                            version_id=published.preimage_version_id or version_id,
                            principal_id=principal_id,
                            workspace_id=workspace,
                            path=current.path,
                            version=current.version,
                            size=0 if current.size is None else current.size,
                            sha256=current.sha256,
                            cause=NAS_VERSION_CAUSE,
                            captured_at=self._clock(),
                        )
                finally:
                    store.discard_upload(upload_id)
            return "nas_written"
        except FilesRefusal as refusal:
            return f"nas_{refusal.reason.value}"
        except Exception:
            return "nas_unavailable"


def _same_size(first: tuple[float, float], second: tuple[float, float]) -> bool:
    return abs(first[0] - second[0]) <= 0.01 and abs(first[1] - second[1]) <= 0.01
