"""Meeting notebooks: which Meetings get one, when, and the delivery ledger (WP-RMNB N2-N6).

`MeetingNotebookDelivery.run_due` is the cycles-plane step: every tick it reads
the Meetings starting in `(now, now + lead]` that are not cancelled, and for
each one decides, builds, checks, copies to the NAS and uploads:

* **Skip** (operator answer Q2): a Meeting with no attendee other than RMF gets
  no notebook, whatever its prep. "RMF" is the owner's address set
  (`self_from_sent_lane_v3`, WP-SELFADDR). An attendee with no email cannot be
  shown to be RMF and counts as someone else; with no owner address known at
  all, every attendee counts as someone else (fail towards delivering).
* **One format** (MPI-DDEP R02, owner decision 2026-12-26): every new notebook is
  the ordinary one, a standup's too. Nothing here reads, waits for or merges
  Field Notes.
* **Legacy standup notebooks** stay the primary of their Meeting: when the
  ledger shows that one was delivered (`legacy_primary`) or may have been
  (`legacy_unresolved`), for any prep version, the Meeting gets no ordinary
  notebook and its rows are left alone (`_legacy_standup`).
* **Immutable editions** (MPI-DDEP D3): a Meeting for which one was, or may have been, sent
  is left alone (`edition_owned`), in the scheduled step and in `deliver`. This is asked
  again in the transaction that stores `uploading`, under the lock that the edition step
  takes too.
* **A standup notebook is kept** (owner decision 2026-12-27, `keep_series_id`): once
  the ordinary notebook of a Meeting of that series is delivered, or may have been,
  nothing replaces it and the Meeting gets no second one, whatever changes: prep,
  citations, layout, title or start (`standup_kept`). It is never uploaded with
  `--force`. An upload in doubt (cut short, or failed after it began) is settled by
  asking the cloud for the path it went to, never by sending again: a document there
  is kept, no clear answer changes nothing (`standup_unresolved`), and only the
  cloud's own "does not exist" lets the first delivery be made. Nothing is written
  for a kept notebook: no ledger row and no NAS copy. `held` is what the status
  output shows.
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
  workspace store to `My PA/Notebooks/TBR Meetings/<name>.pdf`,
  before the upload, so a cloud failure never loses a notebook. A NAS failure
  is counted and never blocks the upload.
* **Layout codes** (MPI-NCS 1.0): a prep whose brief carries `<!-- notebook:... -->`
  codes is laid out by `domain.meeting.notebook_enriched`, from the exact brief its
  prep run sent. One that cannot be laid out faithfully goes out in the standard layout
  instead, without its codes, and one `meeting_notebooks.layout_fallback` line says why
  (owner, 2026-12-28). There are two exceptions, which get no notebook in either layout and a
  `meeting_notebooks.layout_held` line: a body that is not the brief its prep run sent
  (`brief_is_not_the_one_sent`), and a standard layout that fails too. Only this step falls
  back: an immutable edition is held instead.

Log lines carry closed codes, counts and Meeting ids only: never a title, an
attendee, prep text or tool output.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.application.citations import KIND_READS, resolve_citations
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
from my_pa.domain.common.citation import find_old_tags, with_current_words
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.addresses import address_match_key
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.notebook import (
    LAYOUT_VERSION,
    PAGE_HEIGHT,
    PAGE_WIDTH,
    Font,
    Measure,
    NotebookLayout,
    NotebookMeeting,
    build_regular_notebook,
    is_weekend,
)
from my_pa.domain.meeting.notebook_enriched import (
    CODES_VERSION,
    NOT_THE_BRIEF_SENT,
    ContentHoldError,
    build_coded_notebook,
    build_uncoded_notebook,
    has_codes,
    own_text,
)
from my_pa.domain.meeting.prep_roster import Ownership
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "MAX_MEETINGS_PER_RUN",
    "NAS_MEETINGS_FOLDER",
    "NAS_VERSION_CAUSE",
    "BuiltNotebook",
    "MeetingNotebookDelivery",
    "NotebookOutcome",
    "NotebookPdfPort",
    "NotebookRunReport",
    "NotebookSettings",
    "backoff",
    "has_other_attendee",
    "input_digest",
    "reached_no_cloud",
]

NAS_MEETINGS_FOLDER: Final = "My PA/Notebooks/TBR Meetings"
NAS_VERSION_CAUSE: Final = "meeting_notebooks.nas_copy"
#: The most Meetings one tick handles (a bound, not a quota: the window is an hour).
MAX_MEETINGS_PER_RUN: Final = 20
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


class _EditionOwnedError(Exception):
    """An immutable edition of the Meeting was sent since this run looked."""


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
) -> str:
    """sha256 over everything a notebook is built from (review round 1, finding 2).

    The builder version, the kind and target folder, the Meeting fields the
    builder reads and the prep body. Equal digests mean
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
        # Was the Field Notes digest: empty, so delivered notebooks keep their digest.
        CODES_VERSION if has_codes(meeting.prep_markdown) else "",
    )
    for part in parts:
        data = part.encode("utf-8", "surrogatepass")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def has_other_attendee(meeting: NotebookMeetingInput, self_addresses: tuple[str, ...]) -> bool:
    """Operator answer Q2: at least one attendee who is not RMF (module docstring)."""
    own = {address_match_key(address) for address in self_addresses}
    return any(
        email is None or address_match_key(email) not in own for email in meeting.attendee_emails
    )


def possibly_delivered(row: NotebookDeliveryRecord) -> bool:
    """Whether an ordinary notebook's row says that a document may exist for it.

    For a standup that is kept, a failure keeps the path once its upload had begun.
    """
    return (
        row.status in (NotebookDeliveryStatus.DELIVERED, NotebookDeliveryStatus.UPLOADING)
        or row.remote_path is not None
        or row.remote_id is not None
    )


def reached_no_cloud(row: NotebookDeliveryRecord) -> bool:
    """Whether a ledger row proves that its notebook was never sent.

    Only a row still as first written can: saving a row replaces the one before
    it, so a rewritten `check` or `self_only` may hide an earlier attempt. Any
    other reason (a timeout, a crash, a hold) means a document may exist.
    """
    return (
        row.remote_path is None
        and row.remote_id is None
        and row.created_at == row.updated_at
        and (row.status, row.reason_code)
        in {
            (NotebookDeliveryStatus.SKIPPED, "self_only"),
            (NotebookDeliveryStatus.FAILED, "check"),
            (NotebookDeliveryStatus.FAILED, "uploader_unconfigured"),
        }
    )


class NotebookPdfPort(Protocol):
    """The rendering adapter (`infrastructure.meeting_notebooks.render.NotebookPdf`)."""

    def measure(self, text: str, font: Font, size: float) -> float: ...

    def render(
        self, layout: NotebookLayout, *, page_size: tuple[float, float] | None = None
    ) -> bytes: ...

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
    workspace_id: str
    #: Finding 3: one tick's wall-clock budget; the rest wait for the next tick.
    tick_budget: timedelta = timedelta(seconds=90)
    #: Finding 4: no replace of a delivered notebook this close to the start.
    replace_cutoff: timedelta = timedelta(minutes=15)
    #: The MeetingSeries whose delivered notebooks are never replaced; empty: none.
    keep_series_id: str = ""
    #: What the edition step has now (MPI-DDEP), asked for each Meeting: a check can end while
    #: this process runs. This step sends nothing for it, so a Meeting has one writer from its
    #: first notebook on. Without any, only a Meeting that has an edition is left to that step.
    edition_owner: Callable[[], Ownership] = Ownership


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
    #: Why a coded brief is in the standard layout; `None` for every other notebook.
    fallback: str | None = None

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
        #: Held Meetings already logged by this process.
        self._held_logged: set[str] = set()
        #: Standups whose notebook in doubt this process has found in the cloud.
        self._found: set[str] = set()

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
        if is_weekend(now):
            return NotebookRunReport(due=0, counts={})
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
        `has_ink` all still run. A standup that is kept is never replaced here
        either: `recheck` only makes a new first delivery when the cloud says
        that no earlier notebook of it is there.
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
        return self.build(meeting, principal_id=principal_id)

    # ---- building --------------------------------------------------------------------

    def build(
        self, meeting: NotebookMeetingInput, *, principal_id: str | None = None
    ) -> BuiltNotebook:
        """Lay out, render and check one notebook (pure apart from the renderer).

        A brief whose layout codes cannot be followed is built in the standard layout, and
        `fallback` says why. Raises `ContentHoldError` only for a body that is not the one its
        prep run sent.
        """
        subject = NotebookMeeting(
            meeting_id=meeting.meeting_id,
            title=meeting.title,
            start_at=meeting.start_at,
            end_at=meeting.end_at,
            timezone_name=meeting.timezone_name,
        )
        measure: Measure = self._pdf.measure
        body, sent = meeting.prep_markdown, meeting.prep_brief_sha256
        if body is not None and principal_id is not None and (old := find_old_tags(body)):
            # Its digest is proved first: from here on the words are no longer those sent.
            body = own_text(body, sent) if has_codes(body) else body
            body, sent = with_current_words(body, self._said_now(principal_id, old)), None
        if body is None or not has_codes(body):
            return self._rendered(build_regular_notebook(subject, body, measure))
        try:
            built = self._rendered(build_coded_notebook(subject, body, measure, brief_sha256=sent))
            if not built.failures:
                return built
            reason = "layout_check"
        except ContentHoldError as held:
            if held.code == NOT_THE_BRIEF_SENT:
                raise
            reason = held.code
        except Exception:
            reason = "layout_error"
        layout = build_uncoded_notebook(subject, body, measure, brief_sha256=sent)
        return replace(self._rendered(layout), fallback=reason)

    def _said_now(self, principal_id: str, record_ids: Sequence[str]) -> Mapping[str, str | None]:
        """How the owner's own records are cited today; without an answer the tag says it."""
        try:
            with self._unit_of_work() as unit:
                return resolve_citations(
                    unit.citations,
                    principal_id,
                    record_ids,
                    served=frozenset(KIND_READS.values()),
                    grants=None,
                    remote=False,
                )
        except Exception as error:  # a citation never keeps a notebook back
            self._log(
                {"event": "meeting_notebooks.citations_failed", "error": type(error).__name__}
            )
            return {}

    def _rendered(self, layout: NotebookLayout) -> BuiltNotebook:
        pdf = self._pdf.render(layout)
        failures = self._pdf.check(
            layout,
            pdf,
            pdf,
            expected_pages=4 + layout.detail_pages,
            page_size=(PAGE_WIDTH, PAGE_HEIGHT),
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
        kind = NotebookDeliveryKind.REGULAR
        legacy = self._legacy_standup(principal_id, meeting)
        if legacy is not None:
            return legacy
        if self._settings.edition_owner().has(
            meeting.meeting_id, meeting.meeting_series_id
        ) or self._has_edition(principal_id, meeting.meeting_id):
            return NotebookOutcome(meeting.meeting_id, "edition_owned", kind)
        kept = self._kept_standup(
            principal_id, meeting, now=now, operator=operator, deadline=deadline, recheck=recheck
        )
        if kept is not None:
            return kept
        if not has_other_attendee(meeting, own):
            return self._skip(principal_id, meeting, kind, "self_only", now)
        digest = input_digest(meeting, kind, self._settings.remote_folder)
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
        try:
            built = self.build(meeting, principal_id=principal_id)
        except ContentHoldError as held:
            return self._layout_held(principal_id, meeting, kind, digest, row, held.code, now)
        except Exception:
            # The layout is a function of the brief: an error in it would repeat every tick.
            if not has_codes(meeting.prep_markdown):
                raise
            return self._layout_held(principal_id, meeting, kind, digest, row, "layout_error", now)
        if built.fallback is not None:
            self._log(
                {
                    "event": "meeting_notebooks.layout_fallback",
                    "meeting_id": meeting.meeting_id,
                    "reason": built.fallback,
                }
            )
        if built.layout.warnings:
            self._log(
                {
                    "event": "meeting_notebooks.layout_warnings",
                    "meeting_id": meeting.meeting_id,
                    "warnings": sorted(set(built.layout.warnings)),
                }
            )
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
        except _EditionOwnedError:
            return NotebookOutcome(meeting.meeting_id, "edition_owned", built.kind)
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

    def _legacy_standup(
        self, principal_id: str, meeting: NotebookMeetingInput
    ) -> NotebookOutcome | None:
        """The outcome when a standup notebook is, or may be, this Meeting's primary.

        Every prep version counts, and the ledger alone decides: the series, the
        title and the settings may have changed since. Nothing is written.
        """
        with self._unit_of_work() as unit:
            rows = unit.meeting_notebooks.standup_deliveries(principal_id, meeting.meeting_id)
        for row in rows:
            if row.status is NotebookDeliveryStatus.DELIVERED:
                return NotebookOutcome(meeting.meeting_id, "legacy_primary", row.kind)
        for row in rows:
            if not reached_no_cloud(row):
                if meeting.meeting_id not in self._held_logged:
                    self._held_logged.add(meeting.meeting_id)
                    self._log(
                        {
                            "event": "meeting_notebooks.legacy_unresolved",
                            "meeting_id": meeting.meeting_id,
                            "kind": row.kind.value,
                        }
                    )
                return NotebookOutcome(meeting.meeting_id, "legacy_unresolved", row.kind)
        return None

    def _has_edition(self, principal_id: str, meeting_id: str) -> bool:
        with self._unit_of_work() as unit:
            return unit.meeting_notebooks.claimed_by_an_edition(principal_id, meeting_id)

    def _keeps(self, meeting: NotebookMeetingInput) -> bool:
        series = self._settings.keep_series_id
        return bool(series) and meeting.meeting_series_id == series

    def _unchanged(
        self, meeting: NotebookMeetingInput, rows: tuple[NotebookDeliveryRecord, ...]
    ) -> bool:
        digest = input_digest(meeting, NotebookDeliveryKind.REGULAR, self._settings.remote_folder)
        return any(
            row.status is NotebookDeliveryStatus.DELIVERED and row.input_sha256 == digest
            for row in rows
        )

    def held(self, principal_id: str, meeting_id: str) -> str | None:
        """For the status output: why a standup's notebook stays as it is. Reads only."""
        with self._unit_of_work() as unit:
            meeting = unit.meeting_notebooks.meeting_input(principal_id, meeting_id)
            rows = unit.meeting_notebooks.ordinary_deliveries(principal_id, meeting_id)
        if meeting is None or not self._keeps(meeting):
            return None
        if any(row.status is NotebookDeliveryStatus.DELIVERED for row in rows):
            return None if self._unchanged(meeting, rows) else "standup_kept"
        return "standup_unresolved" if any(map(possibly_delivered, rows)) else None

    def _kept_standup(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        *,
        now: datetime,
        operator: bool,
        deadline: float | None,
        recheck: bool,
    ) -> NotebookOutcome | None:
        """The outcome when a standup has, or may have, its notebook; `None`: send the first.

        Every prep version's row counts, and nothing is written.
        """
        if not self._keeps(meeting):
            return None
        kind = NotebookDeliveryKind.REGULAR
        with self._unit_of_work() as unit:
            rows = unit.meeting_notebooks.ordinary_deliveries(principal_id, meeting.meeting_id)
        rows = tuple(filter(possibly_delivered, rows))
        if not rows:
            return None
        if any(
            row.status is NotebookDeliveryStatus.UPLOADING and now - row.updated_at < UPLOAD_STALE
            for row in rows
        ):
            return NotebookOutcome(meeting.meeting_id, "uploading", kind)
        if not recheck:
            if self._unchanged(meeting, rows):
                return NotebookOutcome(meeting.meeting_id, "unchanged", kind)
            if meeting.meeting_id in self._found or any(
                row.status in (NotebookDeliveryStatus.DELIVERED, NotebookDeliveryStatus.SKIPPED)
                for row in rows
            ):
                return self._keep_standup(meeting, "standup_kept")
            if not operator and any(
                row.next_attempt_at is not None and now < row.next_attempt_at for row in rows
            ):
                return NotebookOutcome(meeting.meeting_id, "backoff", kind)
        paths = {row.remote_path for row in rows}
        if self._delivery is None or None in paths:
            return self._keep_standup(meeting, "standup_unresolved")
        try:
            delivery = (
                self._delivery
                if deadline is None
                else self._delivery.with_time_left(deadline - self._monotonic())
            )
            found = any(delivery.stat(path) is not None for path in paths if path is not None)
        except NotebookDeliveryError as error:
            return self._keep_standup(meeting, "standup_unresolved", error.code)
        if found:
            self._found.add(meeting.meeting_id)
            return self._keep_standup(meeting, "standup_kept")
        return None

    def _keep_standup(
        self, meeting: NotebookMeetingInput, code: str, reason: str | None = None
    ) -> NotebookOutcome:
        """Leave the notebook alone; one log line per Meeting and code in this process."""
        key = f"{code}:{meeting.meeting_id}"
        if key not in self._held_logged:
            self._held_logged.add(key)
            self._log({"event": f"meeting_notebooks.{code}", "meeting_id": meeting.meeting_id})
        return NotebookOutcome(meeting.meeting_id, code, NotebookDeliveryKind.REGULAR, reason)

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
                self._keeps(meeting)
                or ours is None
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
        if self._keeps(meeting):
            remote = delivery.put_new(built.folder, built.layout.name, built.pdf)
        else:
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
            # Where an upload in doubt went: `_kept_standup` asks the cloud for it.
            remote_path=row.remote_path if row is not None and self._keeps(meeting) else None,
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

    def _layout_held(
        self,
        principal_id: str,
        meeting: NotebookMeetingInput,
        kind: NotebookDeliveryKind,
        digest: str,
        row: NotebookDeliveryRecord | None,
        code: str,
        now: datetime,
    ) -> NotebookOutcome:
        """Record that this brief gets no notebook; the same inputs are not tried again.

        What the ledger knows of a document already in the cloud is kept.
        """
        created = now if row is None else row.created_at
        fresh = NotebookDeliveryRecord(
            meeting_id=meeting.meeting_id,
            prep_version_number=meeting.prep_version_number,
            kind=kind,
            status=NotebookDeliveryStatus.FAILED,
            reason_code="check",
            pdf_sha256=None,
            page_count=None,
            remote_path=None,
            attempts=0,
            next_attempt_at=None,
            delivered_at=None,
            created_at=created,
            updated_at=max(now, created),
            input_sha256=digest,
        )
        if row is not None and row.remote_id is not None:
            fresh = replace(
                fresh,
                remote_path=row.remote_path,
                remote_id=row.remote_id,
                remote_version=row.remote_version,
                remote_modified_client=row.remote_modified_client,
            )
        with self._unit_of_work() as unit:
            unit.meeting_notebooks.save_delivery(principal_id, fresh)
        self._log(
            {
                "event": "meeting_notebooks.layout_held",
                "meeting_id": meeting.meeting_id,
                "reason": code,
            }
        )
        return NotebookOutcome(meeting.meeting_id, "failed_check", kind, "check", code)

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
            ledger = unit.meeting_notebooks
            if status is NotebookDeliveryStatus.UPLOADING and ledger.claimed_by_an_edition(
                principal_id, meeting.meeting_id
            ):
                raise _EditionOwnedError  # nothing was sent, and nothing is recorded
            ledger.save_delivery(principal_id, record)

    # ---- the files workspace ------------------------------------------------------------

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
