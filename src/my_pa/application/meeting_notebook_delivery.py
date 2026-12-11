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
  version, kind). Every row carries `input_sha256`, a digest of everything the
  notebook is built from (`input_digest`). When it equals the row's (or, for a
  new prep version, the last delivered one's), the tick does nothing at all:
  no build, no NAS write, no rmapi call (review round 1, finding 2). A build
  whose bytes equal the delivered ones is recorded, not uploaded. A failed
  upload is retried with backoff (1, 2, 4, 8, then every 15 minutes); a backoff
  that would pass the start retries at max(now + 1 min, start - 2 min) instead
  (finding 5), and the last failure before the start writes one
  `meeting_notebooks.gave_up` line. Anything unexpected is a recorded
  `internal_error` failure with the same backoff (finding 6). After the start a
  Meeting is no longer due, so nothing changes.
* **Checks before upload** (N5): a failed check blocks the upload and the row
  is `failed` with reason `check`; the same inputs are not rebuilt.
* **Never replace what we did not leave** (operator correction 2026-12-05;
  finding 4): `put --force` recreates the cloud document and deletes any
  handwriting on it. A first delivery (rmapi says no document there) goes up to
  the start. A replace needs all of: outside `replace_cutoff` (15 minutes)
  before the start; the cloud document's `ID`, `Version` and `ModifiedClient`
  equal to those recorded by `stat` right after our own last upload to that path for that
  Meeting (anything else, including no record, is `skipped` with reason
  `modified_remote`); and `has_ink` false (else `has_ink`). A held notebook's
  new build goes to the NAS copy only, with one log line.
* **Crash-safe upload** (finding 6): the row is written `uploading` before
  `put`. A tick that finds it waits; once it is ten minutes old it is treated
  as unknown and goes through the replace guard above, so an upload that did
  land is never blindly re-put over.
* **Bounded** (finding 3): a tick stops starting Meetings once its wall-clock
  budget (90 s) is spent, and every rmapi call runs with min(its timeout, the
  time left) (round 3, N3); a Meeting the budget cuts short before its upload
  is simply retried next tick. Only the identity read after a put may run one
  call past the budget. The first `timeout`, `unreachable` or `rate_limited`
  (the cloud throttling rmapi, WP-RMNT-2b) opens the circuit: the rest of the
  tick and every tick for five minutes call nothing (in memory; a restart
  closes it).
* **NAS copy** (N3): every built notebook is also written through the files
  workspace store to `My PA/Notebooks/{TBR Meetings|TBR Standup}/<name>.pdf`,
  before the upload, so a cloud failure never loses a notebook. A NAS failure
  is counted and never blocks the upload.

Log lines carry closed codes, counts and Meeting ids only: never a title, an
attendee, prep text or tool output.
"""

from __future__ import annotations

import hashlib
import time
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
    RemoteDocument,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.addresses import address_match_key
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.notebook import (
    LAYOUT_VERSION,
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
    "input_digest",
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
#: Finding 5: a backoff past the start retries at max(now + 1 min, start - 2 min).
RETRY_FLOOR: Final = timedelta(minutes=1)
RETRY_BEFORE_START: Final = timedelta(minutes=2)
#: Finding 6: an `uploading` row older than this is a crashed upload, verified by stat.
UPLOAD_STALE: Final = timedelta(minutes=10)
#: Finding 3: a timeout or an unreachable cloud opens the circuit for five minutes;
#: so does a throttled one (`rate_limited`, WP-RMNT-2b).
CIRCUIT_OPEN: Final = timedelta(minutes=5)
CIRCUIT_REASONS: Final = frozenset({"timeout", "unreachable", "rate_limited"})


class _Keep:
    """`_save`'s default: keep the row's recorded cloud identity."""


_KEEP: Final = _Keep()


def backoff(attempts: int) -> timedelta:
    """The wait after the `attempts`-th failure: 1, 2, 4, 8, then 15 minutes."""
    return min(timedelta(minutes=2 ** max(attempts - 1, 0)), _BACKOFF_CAP)


def input_digest(
    meeting: NotebookMeetingInput,
    kind: NotebookDeliveryKind,
    folder: str,
    field_notes: bytes | None,
) -> str:
    """sha256 over everything a notebook is built from (review round 1, finding 2).

    The builder version, the kind and target folder, the Meeting fields the
    builder reads, the prep body and the Field Notes' digest. Equal digests mean
    an equal notebook, so a tick whose inputs match the last delivery does
    nothing at all; the prep version number is not an input (a new version with
    the same text is the same notebook).
    """
    digest = hashlib.sha256()
    parts = (
        LAYOUT_VERSION,
        kind.value,
        folder,
        meeting.meeting_id,
        meeting.title,
        meeting.start_at.isoformat(),
        "" if meeting.end_at is None else meeting.end_at.isoformat(),
        meeting.timezone_name,
        "\x00none" if meeting.prep_markdown is None else meeting.prep_markdown,
        "" if field_notes is None else hashlib.sha256(field_notes).hexdigest(),
    )
    for part in parts:
        data = part.encode("utf-8", "surrogatepass")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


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
    #: Finding 3: one tick's wall-clock budget; the rest wait for the next tick.
    tick_budget: timedelta = timedelta(seconds=90)
    #: Finding 4: no replace of a delivered notebook this close to the start.
    replace_cutoff: timedelta = timedelta(minutes=15)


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

    @property
    def target(self) -> str:
        """The cloud path: the folder and the document name."""
        return f"{self.folder}/{self.layout.name}"


@dataclass(frozen=True, slots=True)
class NotebookOutcome:
    """What happened to one Meeting: a closed code, and the ledger key when one was written."""

    meeting_id: str
    code: str
    kind: NotebookDeliveryKind | None = None
    reason: str | None = None
    #: rmapi's bounded, redacted excerpt for a failed upload: the operator CLI prints
    #: it; no log line carries it.
    detail: str | None = field(default=None, repr=False)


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
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._stores = stores
        self._pdf = pdf
        self._delivery = delivery
        self._settings = settings
        self._clock = clock
        self._log = log
        self._monotonic = monotonic
        #: The circuit breaker (finding 3): in memory, so a restart closes it.
        self._circuit_open_until: float | None = None

    # ---- the step -------------------------------------------------------------------

    def run_due(self, principal_id: str) -> NotebookRunReport:
        """One tick over the due Meetings, inside the tick budget (module docstring).

        One Meeting's failure never stops the others, except that a `timeout`,
        `unreachable` or `rate_limited` opens the circuit: the rest of this tick and every tick for
        the next five minutes call nothing.
        """
        started = self._monotonic()
        if self._circuit_open_until is not None and started < self._circuit_open_until:
            return NotebookRunReport(due=0, counts={"circuit_open": 1})
        self._circuit_open_until = None
        deadline = started + self._settings.tick_budget.total_seconds()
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
        for index, meeting in enumerate(due):
            if self._monotonic() >= deadline:
                counts["budget_exhausted"] = len(due) - index
                self._log({"event": "meeting_notebooks.budget_exhausted", "left": len(due) - index})
                break
            try:
                outcome = self._process(
                    principal_id, meeting, own, now=self._clock(), operator=False, deadline=deadline
                )
            except Exception:
                outcome = NotebookOutcome(meeting.meeting_id, "internal_error")
                self._log(
                    {
                        "event": "meeting_notebooks.meeting_failed",
                        "meeting_id": meeting.meeting_id,
                        "reason": "internal_error",
                    }
                )
            counts[outcome.code] = counts.get(outcome.code, 0) + 1
            if outcome.reason in CIRCUIT_REASONS:
                self._circuit_open_until = self._monotonic() + CIRCUIT_OPEN.total_seconds()
                left = len(due) - index - 1
                if left:
                    counts["circuit_open"] = left
                self._log(
                    {
                        "event": "meeting_notebooks.circuit_open",
                        "reason": outcome.reason,
                        "left": left,
                    }
                )
                break
        return NotebookRunReport(due=len(due), counts=dict(sorted(counts.items())))

    # ---- the operator CLI -----------------------------------------------------------

    def deliver_now(
        self, principal_id: str, meeting_id: str, *, recheck: bool = False
    ) -> NotebookOutcome:
        """`notebooks deliver`: build and upload now, ignoring the window and the backoff.

        The skip rules and the same-inputs rule still hold. `recheck` (round 3,
        N2) bypasses only the same-inputs shortcut, so the cloud is asked again:
        a notebook deleted on the tablet is a first delivery, and an untouched
        one is replaced outside the cutoff. The cutoff, the identity check and
        `has_ink` all still run.
        """
        with self._unit_of_work() as unit:
            meeting = unit.meeting_notebooks.meeting_input(principal_id, meeting_id)
            own = unit.meeting_notebooks.self_addresses(principal_id)
        if meeting is None:
            return NotebookOutcome(meeting_id=meeting_id, code="not_found")
        return self._process(
            principal_id, meeting, own, now=self._clock(), operator=True, recheck=recheck
        )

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
        deadline: float | None = None,
        recheck: bool = False,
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
                    combined = unit.meeting_notebooks.latest_delivery(
                        principal_id, meeting.meeting_id, NotebookDeliveryKind.STANDUP_COMBINED
                    )
                if combined is not None and combined.status is NotebookDeliveryStatus.DELIVERED:
                    # The combined notebook is out (any prep version); Field Notes
                    # vanishing later never replaces it with the prep pages alone.
                    return NotebookOutcome(
                        meeting.meeting_id, "unchanged", NotebookDeliveryKind.STANDUP_COMBINED
                    )
                if not operator and now < meeting.start_at - STANDUP_FIELD_NOTES_GRACE:
                    return NotebookOutcome(meeting.meeting_id, "waiting_field_notes")
        if not standup:
            kind, folder = NotebookDeliveryKind.REGULAR, self._settings.remote_folder
        elif notes is None:
            kind, folder = NotebookDeliveryKind.STANDUP_PREP_ONLY, self._settings.standup_folder
        else:
            kind, folder = NotebookDeliveryKind.STANDUP_COMBINED, self._settings.standup_folder
        digest = input_digest(meeting, kind, folder, None if notes is None else notes.data)
        with self._unit_of_work() as unit:
            ledger = unit.meeting_notebooks
            row = ledger.read_delivery(
                principal_id, meeting.meeting_id, meeting.prep_version_number, kind
            )
            latest = ledger.latest_delivery(principal_id, meeting.meeting_id, kind)
        settled = self._settled(
            principal_id,
            meeting,
            kind,
            digest,
            row,
            latest,
            now=now,
            operator=operator,
            recheck=recheck,
        )
        if settled is not None:
            return settled
        built = self.build(meeting, notes, standup=standup)
        attempts = 0 if row is None or row.input_sha256 != digest else row.attempts
        if (
            not recheck
            and row is None
            and latest is not None
            and latest.status is NotebookDeliveryStatus.DELIVERED
            and latest.pdf_sha256 == built.sha256
        ):
            # A newer prep version that builds the same bytes (its changes were all in
            # dropped sections or tags): record it as delivered there, upload nothing.
            self._save(
                principal_id,
                meeting,
                built,
                latest,
                digest,
                now=now,
                status=NotebookDeliveryStatus.DELIVERED,
                reason=None,
                attempts=0,
                next_attempt_at=None,
                delivered_at=latest.delivered_at,
                created_at=now,
            )
            return NotebookOutcome(meeting.meeting_id, "unchanged", built.kind)
        if built.failures:
            self._save(
                principal_id,
                meeting,
                built,
                row,
                digest,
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
        try:
            return self._upload(
                principal_id,
                meeting,
                built,
                digest,
                row,
                nas,
                attempts,
                now=now,
                deadline=deadline,
            )
        except NotebookDeliveryError as error:
            reason, detail = error.code, error.redacted_excerpt
        except Exception:
            # Finding 6: anything else (a zip the reader cannot open, a ledger blip
            # after the put) is a recorded failure with a backoff, never a hot loop.
            reason, detail = "internal_error", None
        with self._unit_of_work() as unit:
            current = unit.meeting_notebooks.read_delivery(
                principal_id, meeting.meeting_id, meeting.prep_version_number, built.kind
            )
        if reason == "budget_exhausted" and (
            current is None or current.status is not NotebookDeliveryStatus.UPLOADING
        ):
            # Round 3, N3: the tick ran out before anything was sent; this Meeting is
            # simply tried again next tick (no failure, no backoff). Once `uploading`
            # was written, the cut-short put is a recorded failure like any other.
            return NotebookOutcome(meeting.meeting_id, "budget_exhausted", built.kind)
        outcome = self._failed(
            principal_id, meeting, built, digest, current or row, attempts, reason, now=now
        )
        return replace(outcome, detail=detail)

    def _settled(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        kind: NotebookDeliveryKind,
        digest: str,
        row: NotebookDeliveryRecord | None,
        latest: NotebookDeliveryRecord | None,
        *,
        now: datetime,
        operator: bool,
        recheck: bool = False,
    ) -> NotebookOutcome | None:
        """The outcome when these inputs need nothing done: no build, NAS write or rmapi call.

        With `recheck` only a fresh `uploading` row (an upload in flight) settles.
        """
        if recheck:
            if (
                row is not None
                and row.status is NotebookDeliveryStatus.UPLOADING
                and now - row.updated_at < UPLOAD_STALE
            ):
                return NotebookOutcome(meeting.meeting_id, "uploading", kind)
            return None
        if row is not None and row.input_sha256 == digest:
            status, reason = row.status, row.reason_code
            if status is NotebookDeliveryStatus.DELIVERED:
                return NotebookOutcome(meeting.meeting_id, "unchanged", kind)
            if status is NotebookDeliveryStatus.SKIPPED and reason is not None:
                return NotebookOutcome(meeting.meeting_id, f"skipped_{reason}", kind, reason)
            if status is NotebookDeliveryStatus.FAILED and reason == "check":
                return NotebookOutcome(meeting.meeting_id, "failed_check", kind, "check")
            if (
                not operator
                and status is NotebookDeliveryStatus.FAILED
                and (row.next_attempt_at is None or now < row.next_attempt_at)
            ):
                return NotebookOutcome(meeting.meeting_id, "backoff", kind)
            if status is NotebookDeliveryStatus.UPLOADING and now - row.updated_at < UPLOAD_STALE:
                # Another run is (or was, moments ago) uploading: wait for it. A stale
                # row falls through to the replace guard, which stats the document
                # and never blindly re-puts over an upload that landed.
                return NotebookOutcome(meeting.meeting_id, "uploading", kind)
        if (
            row is None
            and latest is not None
            and latest.status is NotebookDeliveryStatus.DELIVERED
            and latest.input_sha256 == digest
        ):
            with self._unit_of_work() as unit:
                unit.meeting_notebooks.save_delivery(
                    principal_id,
                    replace(
                        latest,
                        prep_version_number=meeting.prep_version_number,
                        attempts=0,
                        created_at=now,
                        updated_at=now,
                    ),
                )
            return NotebookOutcome(meeting.meeting_id, "unchanged", kind)
        return None

    def _upload(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        built: BuiltNotebook,
        digest: str,
        row: NotebookDeliveryRecord | None,
        nas: str,
        attempts: int,
        *,
        now: datetime,
        deadline: float | None,
    ) -> NotebookOutcome:
        """Guard, mark `uploading`, put, record the cloud identity (module docstring).

        Every call before the identity read is capped at the time left in the
        tick (round 3, N3). The identity read after a put is not: losing it
        would hold that notebook for good, so it may cost one call past the
        budget.
        """
        unbounded = self._delivery
        if unbounded is None:
            raise NotebookDeliveryError("uploader_unconfigured")
        delivery = (
            unbounded
            if deadline is None
            else unbounded.with_time_left(deadline - self._monotonic())
        )
        target = built.target
        current = delivery.stat(target)
        if current is not None:
            # A replace. `put --force` recreates the document, deleting any ink.
            if now >= meeting.start_at - self._settings.replace_cutoff:
                return self._hold(
                    principal_id, meeting, built, digest, row, "replace_cutoff", nas, now
                )
            with self._unit_of_work() as unit:
                ours = unit.meeting_notebooks.last_upload(principal_id, meeting.meeting_id, target)
            if (
                ours is None
                or ours.remote_id != current.document_id
                or ours.remote_version != current.version
                # The tablet's edits move ModifiedClient, not Version (which the real
                # cloud keeps at 0): without a recorded one, nothing proves "untouched".
                or ours.remote_modified_client is None
                or ours.remote_modified_client != current.modified_client
            ):
                return self._hold(
                    principal_id, meeting, built, digest, row, "modified_remote", nas, now
                )
            if delivery.has_ink(target):
                return self._hold(principal_id, meeting, built, digest, row, "has_ink", nas, now)
        if deadline is not None and self._monotonic() >= deadline:
            return NotebookOutcome(meeting.meeting_id, "budget_exhausted", built.kind)
        self._save(
            principal_id,
            meeting,
            built,
            row,
            digest,
            now=now,
            status=NotebookDeliveryStatus.UPLOADING,
            reason="uploading",
            attempts=attempts,
            next_attempt_at=None,
            remote_path=target,
            remote=current,
        )
        remote = delivery.put(built.folder, built.layout.name, built.pdf)
        try:
            identity = unbounded.stat(remote)
        except NotebookDeliveryError:
            identity = None
        if identity is None:
            # Delivered, but its identity is unknown: a later replace is refused
            # (no record to match), which is the safe side.
            self._log(
                {"event": "meeting_notebooks.identity_unknown", "meeting_id": meeting.meeting_id}
            )
        delivered_at = self._clock()
        self._save(
            principal_id,
            meeting,
            built,
            row,
            digest,
            now=now,
            status=NotebookDeliveryStatus.DELIVERED,
            reason=None,
            attempts=attempts + 1,
            next_attempt_at=None,
            remote_path=remote,
            remote=identity,
            delivered_at=delivered_at,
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

    def _failed(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        built: BuiltNotebook,
        digest: str,
        row: NotebookDeliveryRecord | None,
        attempts: int,
        reason: str,
        *,
        now: datetime,
    ) -> NotebookOutcome:
        """A failed attempt: retried with backoff, and up to the start (finding 5)."""
        attempts += 1
        retry_at = now + backoff(attempts)
        if retry_at >= meeting.start_at:
            retry_at = max(now + RETRY_FLOOR, meeting.start_at - RETRY_BEFORE_START)
        gave_up = retry_at >= meeting.start_at
        self._save(
            principal_id,
            meeting,
            built,
            row,
            digest,
            now=now,
            status=NotebookDeliveryStatus.FAILED,
            reason=reason,
            attempts=attempts,
            next_attempt_at=retry_at,
        )
        self._log(
            {
                "event": "meeting_notebooks.gave_up"
                if gave_up
                else "meeting_notebooks.upload_failed",
                "meeting_id": meeting.meeting_id,
                "kind": built.kind.value,
                "reason": reason,
                "attempts": attempts,
            }
        )
        return NotebookOutcome(meeting.meeting_id, "failed", built.kind, reason)

    # ---- ledger writes ----------------------------------------------------------------

    def _hold(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        built: BuiltNotebook,
        digest: str,
        row: NotebookDeliveryRecord | None,
        reason: str,
        nas: str,
        now: datetime,
    ) -> NotebookOutcome:
        """Keep the cloud notebook as it is; the NAS copy has the new build.

        `has_ink`: it carries handwriting. `modified_remote`: it is not the
        document of our last upload (someone touched it, or we never made it).
        `replace_cutoff`: the Meeting is too close. One log line each.
        """
        self._save(
            principal_id,
            meeting,
            built,
            row,
            digest,
            now=now,
            status=NotebookDeliveryStatus.SKIPPED,
            reason=reason,
            attempts=0 if row is None else row.attempts,
            next_attempt_at=None,
            remote_path=built.target,
        )
        self._log(
            {
                "event": f"meeting_notebooks.{reason}",
                "meeting_id": meeting.meeting_id,
                "kind": built.kind.value,
                "nas": nas,
            }
        )
        return NotebookOutcome(meeting.meeting_id, f"skipped_{reason}", built.kind, reason)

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
        digest: str,
        *,
        now: datetime,
        status: NotebookDeliveryStatus,
        reason: str | None,
        attempts: int,
        next_attempt_at: datetime | None,
        remote_path: str | None = None,
        remote: RemoteDocument | _Keep | None = _KEEP,
        delivered_at: datetime | None = None,
        created_at: datetime | None = None,
    ) -> None:
        """Write the row; the cloud identity of `row` is kept unless `remote` is given."""
        if isinstance(remote, _Keep):
            remote_id = None if row is None else row.remote_id
            remote_version = None if row is None else row.remote_version
            remote_modified = None if row is None else row.remote_modified_client
            if remote_path is None and row is not None and remote_id is not None:
                remote_path = row.remote_path
        else:
            remote_id = None if remote is None else remote.document_id
            remote_version = None if remote is None else remote.version
            remote_modified = None if remote is None else remote.modified_client
        created = created_at or (now if row is None else row.created_at)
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
            input_sha256=digest,
            remote_id=remote_id,
            remote_version=remote_version,
            remote_modified_client=remote_modified,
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
