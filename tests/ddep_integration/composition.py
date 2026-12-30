"""MPI-DDEP 06: the isolated composition of the dispatcher (D2) and the notebooks (D3).

Real: the dispatcher and its ledger, the roster, the worker's claim, the envelope check, the
link, the edition service and its ledger, the older notebook step, the page layout, the PDF
renderer and the files workspace, all over one throwaway PostgreSQL database.

Invented: the Meetings, sources and briefs, the worker's research, the native prep store
(rows written straight into the throwaway database), the wake, the commit lock and the
notebook cloud. Nothing here can reach a network, and nothing in `apps` or `src` imports it.

`refuse_unless_disposable` runs first: only a local PostgreSQL, only a database whose name
says that it is a throwaway, and only while it holds no Meeting.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.engine import make_url

from my_pa.application.brief_items import ItemCheck
from my_pa.application.meeting_notebook_delivery import MeetingNotebookDelivery, NotebookSettings
from my_pa.application.meeting_notebook_editions import (
    EditionSettings,
    EditionTick,
    MeetingNotebookEditions,
    WorkspaceCopies,
    read_status,
)
from my_pa.application.notebook_preflight import LayoutCheck
from my_pa.application.open_items import OpenItems
from my_pa.application.prep_dispatch import (
    NativePrepVersion,
    PrepDispatch,
    PrepDispatchPolicy,
    SubmitUncertainError,
    TickReport,
)
from my_pa.application.prep_handoff import Accepted, Assignment, Refused, check_handoff
from my_pa.application.prep_notebook_link import (
    binding_of,
    delta_of,
    prep_admission,
    record_edition,
    refresh_check,
)
from my_pa.application.prep_worker import ClaimKeeper
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.meeting_notebooks import MEETING_NOTEBOOKS_LOCK_KEY
from my_pa.domain.meeting.notebook_binding import LayoutIdentity
from my_pa.domain.meeting.notebook_edition import EditionPhase, EditionPolicy, EditionState
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob
from my_pa.domain.meeting.prep_roster import EligibilityRules, RosterEntry
from my_pa.domain.meeting.refresh_result import RefreshResult
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.meeting_notebook_editions import SqlEditionStore
from my_pa.infrastructure.persistence.prep_dispatch import (
    Provenance,
    SqlPrepJobLedger,
    SqlPrepRoster,
)
from tests.database.test_meeting_notebooks import Uploader
from tests.db.fictional_clock import DatabaseClock, fictional_engine
from tests.ddep_integration.assignments import assignment_for
from tests.ddep_integration.envelopes import ROSTER_RECEIPT, Ref, envelope_for, sha
from tests.ddep_integration.open_items import held_to
from tests.ddep_integration.reader import nothing_but_form
from tests.meeting_notebook_fixtures import notebook_pdf
from tests.unit.test_meeting_notebook_editions import Provider

PRINCIPAL = "prn_synthetic0001"
MINUTE = timedelta(minutes=1)
RESERVED = "/Synthetic/Notebooks"
#: The key of the dispatcher's own tick lock. Free here; a real one is the integrator's.
TICK_LOCK = 6_006_001
_THROWAWAY = ("my_pa_", "int_", "ddep_")


class NotDisposableError(RuntimeError):
    pass


def refuse_unless_disposable(url: str) -> None:
    parsed = make_url(url)
    host = parsed.query.get("host") or parsed.host or ""
    name = parsed.database or ""
    local = str(host).startswith("/") or host in ("localhost", "127.0.0.1", "::1")
    marked = name.startswith(_THROWAWAY) and name not in ("my_pa", "my_pa_production")
    if not (local and marked):
        raise NotDisposableError("only a local, throwaway database")
    engine = fictional_engine(url)
    try:
        with engine.connect() as connection:
            if connection.scalar(text("SELECT count(*) FROM knowledge.meetings")):
                raise NotDisposableError("the database already holds Meetings")
    finally:
        engine.dispose()


def _id(kind: str, *parts: object) -> str:
    return f"{kind}_{hashlib.sha256(repr(parts).encode()).hexdigest()[:32]}"


@dataclass
class NativeMock:
    """`NativePrep` over the throwaway database: what a submit would leave, and no more.

    Like the real one it has no expected head: it writes after whatever is there. The brief
    itself is taken from `desk`, where the worker left it, by its digest.
    """

    engine: Engine
    clock: Callable[[], datetime]
    desk: dict[str, str] = field(default_factory=dict)
    sent: list[tuple[datetime, str, str]] = field(default_factory=list)
    #: Meeting ids whose next submit loses its answer, before or after it was stored.
    lose_before: set[str] = field(default_factory=set)
    lose_after: set[str] = field(default_factory=set)

    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT version_number, content_sha256, recorded_at"
                    " FROM knowledge.meeting_prep_versions"
                    " WHERE principal_id = :me AND meeting_id = :id ORDER BY 1"
                ),
                {"me": PRINCIPAL, "id": meeting_id},
            )
            return tuple(NativePrepVersion(r[0], r[1], r[2], body_sha256=r[1]) for r in rows)

    def submit(self, meeting_id: str, digest: str) -> None:
        self.sent.append((self.clock(), meeting_id, digest))
        if meeting_id in self.lose_before:
            self.lose_before.remove(meeting_id)
            raise SubmitUncertainError
        with self.engine.begin() as connection:
            self.write(connection, meeting_id, self.desk[digest])
        if meeting_id in self.lose_after:
            self.lose_after.remove(meeting_id)
            raise SubmitUncertainError

    def write(self, connection: Connection, meeting_id: str, body: str) -> None:
        at = self.clock()
        head = connection.execute(
            text(
                "SELECT prep_version_id, version_number FROM knowledge.meeting_prep_versions"
                " WHERE meeting_id = :id ORDER BY version_number DESC LIMIT 1"
            ),
            {"id": meeting_id},
        ).one_or_none()
        number = 1 if head is None else head[1] + 1
        version = connection.scalar(
            text("SELECT version FROM knowledge.meetings WHERE meeting_id = :id"),
            {"id": meeting_id},
        )
        connection.execute(
            text("UPDATE knowledge.meetings SET version = version + 1 WHERE meeting_id = :id"),
            {"id": meeting_id},
        )
        history = _id("mhst", meeting_id, number)
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_history (history_id, principal_id, meeting_id,"
                " action, actor, outcome, before_version, after_version, idempotency_key,"
                " request_digest, occurred_at, recorded_at) VALUES (:history, :me, :id,"
                " 'update', 'principal', 'applied', :version, :after, :key, :digest, :at, :at)"
            ),
            {"history": history, "me": PRINCIPAL, "id": meeting_id, "version": version,
             "after": version + 1, "key": history, "digest": sha(history), "at": at},
        )  # fmt: skip
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_prep_versions (prep_version_id, principal_id,"
                " meeting_id, version_number, supersedes_prep_version_id, content_markdown,"
                " content_sha256, meeting_history_id, recorded_at) VALUES (:prep, :me, :id,"
                " :number, :before, :body, :digest, :history, :at)"
            ),
            {"prep": _id("mprep", meeting_id, number), "me": PRINCIPAL, "id": meeting_id,
             "number": number, "before": None if head is None else head[0], "body": body,
             "digest": sha(body), "history": history, "at": at},
        )  # fmt: skip


@dataclass
class MockLock:
    """Stands for the one production commit lock, which is never touched here."""

    held_by: str | None = None

    def acquire(self, holder: str) -> bool:
        if self.held_by is not None:
            return False
        self.held_by = holder
        return True

    def release(self, holder: str) -> None:
        if self.held_by == holder:
            self.held_by = None

    def holder(self) -> str | None:
        return self.held_by


@dataclass
class Signals:
    """Mock event signals. One is a hint to look, never an order: the worker still claims."""

    nonces: list[str] = field(default_factory=list)

    def emit(self, nonce: str) -> None:
        self.nonces.append(nonce)


class Editions(SqlEditionStore):
    """The real store; only the owner's own address is given, not learned from sent mail."""

    def own_addresses(self) -> tuple[str, ...]:
        return ("owner@example.com",)


@dataclass(frozen=True)
class Meet:
    """One invented Meeting."""

    key: str
    start: datetime
    title: str
    minutes: int = 60
    series: str | None = None
    emails: tuple[str, ...] = ("owner@example.com", "other@example.com")
    status: str = "scheduled"

    @property
    def meeting_id(self) -> str:
        return _id("mtg", self.key)

    @property
    def series_id(self) -> str | None:
        return None if self.series is None else _id("mser", self.series)


@dataclass
class Work:
    """What one worker has: exactly what it would keep on disk, and its keeper."""

    job_id: str
    token: str
    since: datetime
    keeper: ClaimKeeper


@dataclass
class Desk:
    """The invented sources and briefs, by Meeting: what the worker 'reads' and 'writes'."""

    lanes: dict[str, dict[str, tuple[Ref, ...]]] = field(default_factory=dict)
    briefs: dict[tuple[str, int], str] = field(default_factory=dict)
    #: Meetings whose worker says "no change" although a source differs, once.
    lies: set[str] = field(default_factory=set)


class Composition:
    """Everything of one run. `restart` is a new process over the same stored state."""

    #: The template and renderer that were accepted, and those of this process.
    pinned: LayoutIdentity | None = None
    installed: LayoutIdentity | None = None

    def __init__(
        self,
        url: str,
        root: Path,
        now: datetime,
        rules: EligibilityRules,
        policy: PrepDispatchPolicy | None = None,
    ) -> None:
        refuse_unless_disposable(url)
        self.engine = fictional_engine(url, pool_size=8)
        self.clock = DatabaseClock(self.engine, now)
        self.root, self.rules = root, rules
        self.policy = policy or PrepDispatchPolicy()
        self.lock, self.signals, self.desk = MockLock(), Signals(), Desk()
        self.native = NativeMock(self.engine, self.clock)
        self.cloud = Provider(self.clock)  # type: ignore[arg-type]
        self.uploader = Uploader()
        self.pdf = notebook_pdf()
        self.workers: dict[str, Work] = {}
        #: The dispatcher's side: the project of a Meeting, and what each attempt was asked for.
        self.projects: dict[str, str] = {}
        self.assignments: dict[tuple[str, int], Assignment] = {}
        self.minted = 0
        self.log: list[dict[str, Any]] = []
        #: By Meeting: the open items of its register as admitted. Without any: it has none.
        self.open_items: Mapping[str, OpenItems] = {}
        self.item_checks: list[ItemCheck] = []
        self.refusals: list[tuple[str, str, tuple[str, ...]]] = []
        self.restart()

    # ---- processes ---------------------------------------------------------------

    def monotonic(self) -> float:
        return self.clock.now.timestamp()

    def token(self) -> str:
        self.minted += 1
        return f"synthetic-token-{self.minted:04d}-" + "0" * 24

    def restart(self) -> None:
        self.engine.dispose()
        self.ledger = SqlPrepJobLedger(self.engine, PRINCIPAL, Provenance.DISPATCH)
        self.roster = SqlPrepRoster(self.engine, PRINCIPAL)
        self.dispatch = PrepDispatch(
            source=self.roster, ledger=self.ledger, prep=self.native, lock=self.lock,
            token=self.token, rules=self.rules, policy=self.policy, wake=self.signals,
        )  # fmt: skip
        self.store = Editions(self.engine, PRINCIPAL)
        files = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        self.editions = MeetingNotebookEditions(
            store=self.store, nas=WorkspaceCopies(files, lambda write: write()), pdf=self.pdf,
            provider=self.cloud, settings=EditionSettings(folder=RESERVED, layout=self.pinned),
            clock=self.clock,
            monotonic=self.monotonic,
            admit=lambda seen: prep_admission(self.ledger, seen),
            delta=lambda seen, parent: delta_of(self.ledger, seen, parent),
            expect=lambda seen, pinned: binding_of(self.ledger, seen, pinned),
            installed=lambda: self.installed,
        )  # fmt: skip
        self.older = MeetingNotebookDelivery(
            unit_of_work=ingest_unit_of_work(self.engine), stores=lambda _: files, pdf=self.pdf,
            delivery=self.uploader,  # type: ignore[arg-type]
            settings=NotebookSettings(
                lead=timedelta(minutes=60), remote_folder="/Synthetic/Older", workspace_id="mcp"
            ),
            clock=self.clock, log=lambda fields: None, monotonic=self.monotonic,
        )  # fmt: skip
        for name, work in list(self.workers.items()):
            again = ClaimKeeper.resume(
                self.dispatch, work.job_id, work.token, monotonic=self.monotonic
            )
            self.workers[name] = Work(work.job_id, work.token, work.since, again)

    # ---- the native side, invented --------------------------------------------------

    def put(self, meet: Meet) -> None:
        """Add it, or change it, which gives it its next version."""
        at = self.clock.now
        with self.engine.begin() as connection:
            if meet.series is not None:
                connection.execute(
                    text(
                        "INSERT INTO knowledge.meeting_series (meeting_series_id, principal_id,"
                        " title, created_at, updated_at) VALUES (:id, :me, :title, :at, :at)"
                        " ON CONFLICT DO NOTHING"
                    ),
                    {"id": meet.series_id, "me": PRINCIPAL, "title": meet.title, "at": at},
                )
            connection.execute(
                text(
                    "INSERT INTO knowledge.meetings (meeting_id, principal_id, meeting_series_id,"
                    " title, start_at, end_at, timezone_name, status, cancelled_at, version,"
                    " created_at, updated_at) VALUES (:id, :me, :series, :title, :start, :end,"
                    " 'America/New_York', :status, :cancelled, 1, :at, :at)"
                    " ON CONFLICT (meeting_id) DO UPDATE SET title = excluded.title,"
                    " start_at = excluded.start_at, end_at = excluded.end_at,"
                    " status = excluded.status, cancelled_at = excluded.cancelled_at,"
                    " version = meetings.version + 1, updated_at = excluded.updated_at"
                ),
                {"id": meet.meeting_id, "me": PRINCIPAL, "series": meet.series_id,
                 "title": meet.title, "start": meet.start,
                 "end": meet.start + meet.minutes * MINUTE, "status": meet.status,
                 "cancelled": at if meet.status == "cancelled" else None,
                 "at": at},
            )  # fmt: skip
            for email in meet.emails:
                connection.execute(
                    text(
                        "INSERT INTO knowledge.meeting_attendees (attendee_id, principal_id,"
                        " meeting_id, email_normalized, added_at)"
                        " VALUES (:id, :me, :meeting, :email, :at) ON CONFLICT DO NOTHING"
                    ),
                    {"id": _id("matt", meet.key, email), "me": PRINCIPAL,
                     "meeting": meet.meeting_id, "email": email, "at": at},
                )  # fmt: skip

    def prep_by_hand(self, meet: Meet, body: str) -> None:
        with self.engine.begin() as connection:
            self.native.write(connection, meet.meeting_id, body)

    # ---- one step of each part --------------------------------------------------------

    def tick(self) -> TickReport | None:
        with single_flight(self.engine, key=TICK_LOCK) as mine:
            return self.dispatch.tick() if mine else None

    def notebooks(self) -> EditionTick | None:
        """The edition step under the older step's own lock, then the link back to the jobs."""
        with single_flight(self.engine, key=MEETING_NOTEBOOKS_LOCK_KEY) as mine:
            if not mine:
                return None
            tick = self.editions.run()
        ids = [seen.meeting_id for seen in self._near()]
        for edition in self.store.editions(ids):
            record_edition(self.dispatch, edition)
        return tick

    def older_step(self) -> dict[str, int]:
        with single_flight(self.engine, key=MEETING_NOTEBOOKS_LOCK_KEY) as mine:
            assert mine
            return dict(self.older.run_due(PRINCIPAL).counts)

    def _near(self) -> Sequence[Any]:
        now = self.clock.now
        return self.store.occurrences(now - 15 * MINUTE, now + timedelta(hours=16), None, 200)

    def status(self, meet: Meet) -> dict[str, Any]:
        check = refresh_check(self.ledger, meet.meeting_id)
        answer = read_status(self.store, EditionPolicy(), meet.meeting_id, self.clock.now, check)
        assert answer is not None
        return answer

    # ---- a worker, invented research and real claim ------------------------------------

    def work(self, name: str, minutes: dict[Phase, int]) -> str | None:
        """One step of one worker. It returns what became of its job, when something did."""
        work = self.workers.get(name)
        if work is None:
            token = self.token()
            got = ClaimKeeper.claim(self.dispatch, token, monotonic=self.monotonic)
            if got is not None:
                keeper, job = got
                self._assign(job)  # before the worker has anything
                self.workers[name] = Work(job.job_id, token, self.clock.now, keeper)
                self._say(name, job, "claimed")
            return None
        job = self.ledger.get(work.job_id)
        assert job is not None
        if not work.keeper.go_on():
            if work.keeper.stopped is not None:
                del self.workers[name]
                self._say(name, job, f"stopped:{work.keeper.stopped}")
            return work.keeper.stopped
        if self.clock.now - work.since < minutes[job.phase] * MINUTE:
            return None
        outcome = self._hand_over(name, job, work)
        if work.keeper.stopped is not None or outcome == "refused":
            if outcome == "refused":
                self.dispatch.give_up(work.job_id, work.token)
            del self.workers[name]
        self._say(name, job, outcome)
        return outcome

    def _assign(self, job: PrepJob) -> None:
        """Freeze what this attempt is asked for, from the ledgers alone. Once."""
        key = (job.job_id, job.attempt)
        assert key not in self.assignments
        history = self.native.history(job.meeting_id)
        prior = None
        if job.phase is Phase.REFRESH:
            rows = self.ledger.latest_revision(job.meeting_id)
            prior = next(row for row in rows if row.phase is Phase.INITIAL)
        elif history:
            prior = self._writer_of(job.meeting_id, history[-1].version)
        self.assignments[key] = assignment_for(
            job,
            project=self.projects.get(job.meeting_id),
            prior=prior,
            primary=self.primary_of(job.meeting_id),
        )

    def primary_of(self, meeting_id: str) -> str | None:
        """The primary notebook that was read back from the cloud, or `None`: not known."""
        for edition in self.store.editions([meeting_id]):
            if edition.phase is EditionPhase.PRIMARY and edition.state is EditionState.CONFIRMED:
                return edition.edition_id
        return None

    def _say(self, name: str, job: PrepJob, what: str) -> None:
        self.log.append(
            {"at": self.clock.now.isoformat(), "worker": name, "meeting": job.meeting_id,
             "phase": job.phase.value, "attempt": job.attempt, "what": what}
        )  # fmt: skip

    def envelope(
        self, job: PrepJob, entry: RosterEntry
    ) -> tuple[dict[str, Any], str | None, RefreshResult | None]:
        """What this worker's research gives: from the desk, at this moment.

        The last part is the reader's comparison, when it found that the brief still stands.
        """
        stands = False
        lanes = self.desk.lanes.get(job.meeting_id, {})
        asked = self.assignments[(job.job_id, job.attempt)]
        primary = None if asked.prior is None else asked.prior.primary_edition_id
        history = self.native.history(job.meeting_id)
        body = self.desk.briefs.get((job.meeting_id, len(history) + 1))
        prior = None
        if job.phase is Phase.REFRESH:
            rows = self.ledger.latest_revision(job.meeting_id)
            prior = next(row for row in rows if row.phase is Phase.INITIAL)
            known = {d.key: d.version for d in prior.dependencies}
            fresh = envelope_for(
                job, entry, now=self.clock.now, lanes=lanes, body=body or "x", prior=prior,
                project=asked.project_id, primary=primary,
            )  # fmt: skip
            checked = check_handoff(
                fresh, assignment=asked, job=job, entry=entry, head=history[-1], initial=prior,
                roster_receipts={ROSTER_RECEIPT}, now=self.clock.now, body=(body or "x").encode(),
                layout=self.check_layout(entry, body), items=self.check_items(entry, body or "x"),
            )  # fmt: skip
            same = isinstance(checked, Refused) and (
                "a_change_that_no_source_shows" in checked.reasons
            )
            if same or job.meeting_id in self.desk.lies:
                self.desk.lies.discard(job.meeting_id)
                body = None
            elif body is None and known:
                stands = True  # read again, and the brief is still right
        elif history:
            prior = self._writer_of(job.meeting_id, history[-1].version)
        made = envelope_for(
            job, entry, now=self.clock.now, lanes=lanes, body=body, prior=prior,
            project=asked.project_id, primary=primary,
        )  # fmt: skip
        compared = nothing_but_form(made, prior) if stands and prior is not None else None
        return made, body, compared

    def check_layout(self, entry: RosterEntry, body: str | None) -> LayoutCheck | None:
        """The composer's own check of a brief with layout codes. Here nobody makes one."""
        return None

    def check_items(self, entry: RosterEntry, body: str | None) -> ItemCheck | None:
        """What the brief says of tracked items, held to the register of this Meeting."""
        if body is None:
            return None
        items = self.open_items.get(entry.meeting_id)
        found = held_to(body, items, entry.timezone_name, entry.start_at, entry.title)
        self.item_checks.append(found)
        return found

    def _writer_of(self, meeting_id: str, version: int) -> PrepJob | None:
        found = [
            job
            for job in self.ledger.closed_since(self.clock.now - timedelta(days=30))
            if job.meeting_id == meeting_id and job.prep_version == version
        ]
        return found[-1] if found else None

    def _head_body(self, meeting_id: str) -> str:
        with self.engine.connect() as connection:
            return str(
                connection.scalar(
                    text(
                        "SELECT content_markdown FROM knowledge.meeting_prep_versions"
                        " WHERE meeting_id = :id ORDER BY version_number DESC LIMIT 1"
                    ),
                    {"id": meeting_id},
                )
            )

    def _hand_over(self, name: str, job: PrepJob, work: Work) -> str:
        entry = self.roster.occurrence(job.meeting_id)
        assert entry is not None
        envelope, body, compared = self.envelope(job, entry)
        history = self.native.history(job.meeting_id)
        initial = None
        if job.phase is Phase.REFRESH:
            rows = self.ledger.latest_revision(job.meeting_id)
            initial = next(row for row in rows if row.phase is Phase.INITIAL)
        answer = check_handoff(
            envelope, assignment=self.assignments[(job.job_id, job.attempt)],
            job=job, entry=entry, head=history[-1] if history else None,
            initial=initial, roster_receipts={ROSTER_RECEIPT}, now=self.clock.now,
            body=None if body is None else body.encode(), compared=compared,
            layout=self.check_layout(entry, body), items=self.check_items(entry, body),
        )  # fmt: skip
        if not isinstance(answer, Accepted):
            reasons = answer.reasons if isinstance(answer, Refused) else (answer.reason,)
            self.refusals.append((job.meeting_id, job.phase.value, reasons))
            return "refused"
        if body is not None:
            self.native.desk[sha(body)] = body
        outcome = work.keeper.commit(answer.draft)
        return "unanswered" if outcome is None else outcome.value

    def live(self) -> list[PrepJob]:
        """Every job whose slot is in use, by what is stored."""
        return [
            job
            for job in self.ledger.open_page(None, 500)
            if job.state in (JobState.OFFERED, JobState.COMMITTING)
            or (job.state is JobState.CLAIMED and job.reason != "claim_expired")
            or job.commit_open
        ]
