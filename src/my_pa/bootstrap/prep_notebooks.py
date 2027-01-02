"""MPI-DDEP SI-02: the prep dispatcher, the immutable notebooks and their notices, composed.

`compose_prep_notebooks` is the only place in the product that puts these parts together, and
only the `cycles` plane calls it (`prep_notebook_steps` in `apps/worker.py`). With both switches
off it is not called at all. `python -m my_pa.bootstrap.prep_notebooks status` lists, for an
operator, what is held and who has not been told; `wake-test` sends one wake email.

**What the product supplies today** (`PrepPorts()`, which is what the worker passes):

| Part | In the product | Effect |
|---|---|---|
| Meetings, jobs, editions, notices | PostgreSQL | read and written |
| Native prep | the protected write (`prep_write`) | only what a hand-over laid; there is none |
| Commit lock | one row in PostgreSQL | held from before a write until it is settled |
| Notebook cloud | `EditionRmapi`, needs the upload rule | without it: held, `upload_rule_not_set` |
| Series | those that passed their check (`prep_ownership`) | the older step keeps the others |
| Notice sink | the inbox in PostgreSQL (`prep_watch`) | received there; nothing leaves My PA |
| Wake | an email (`prep_wake_mail`), off by default | without it nobody is woken |
| Research (controller, reader, book, queue) | none | there is no worker and no hand-over |
| Exchange with the roles outside | `research_exchange`, off by default | needs a prep worker |
| Requests and My PA's own reader | none (`RoleLogins`) | others write them, or nobody |

`stored_research` makes the research ports from the stores of migration `f0b7d24c8e16`. The
worker of the product does not call it: that takes a separate decision, logins of their own for
the owner, the controllers and the readers, and a login of this process that cannot write what
they store. `status` names what of this is missing.

**No real research goes through, with or without these ports.** Every request, report, receipt and
hand-off has to be marked as synthetic, or it is refused (`joint_research`, `prep_handoff`). What
real authority looks like is an open decision, and no setting stands in for it.

Each of those is a decision of its own. A test gives other ports through the same function,
so that what is tested is this composition and not a copy of it.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import secrets
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from sqlalchemy import Engine, func, select

from my_pa.application.meeting_context import MeetingContextReads, MeetingContextRequest
from my_pa.application.meeting_notebook_delivery import NotebookPdfPort
from my_pa.application.meeting_notebook_editions import (
    CreateOnlyProvider,
    EditionSettings,
    EditionStore,
    EditionTick,
    MeetingNotebookEditions,
    NasCopies,
    WorkspaceCopies,
    read_status,
)
from my_pa.application.meeting_research_exchange import MeetingResearch
from my_pa.application.notebook_notices import NotebookNotices, NoticeSink
from my_pa.application.prep_dispatch import (
    AlertCode,
    CommitLock,
    NativePrep,
    PrepDispatch,
    TickReport,
    WakeEmitter,
    wake_again,
)
from my_pa.application.prep_handover import (
    BriefDesk,
    IndependentReader,
    OpenItemRegister,
    PrepHandover,
    ResearchBook,
    default_run_id,
)
from my_pa.application.prep_notebook_link import (
    binding_of,
    delta_of,
    prep_admission,
    record_edition,
    refresh_check,
)
from my_pa.application.prep_service import PrepWorker, ResearchQueue, WorkerRuns
from my_pa.application.prep_wake import WakeDesk
from my_pa.application.prep_write import prep_writer
from my_pa.application.reading_list import Correspondence, ReadingList
from my_pa.application.real_research import INVENTED, Gate
from my_pa.application.research_admission import Authority
from my_pa.application.research_cleaning import Cleaned, ResearchCleaner
from my_pa.application.research_exchange import (
    ExchangeFolder,
    ExchangeTick,
    ResearchExchange,
    RoleSender,
)
from my_pa.application.research_request import RequestWriter
from my_pa.application.research_stores import StoredBook, StoredReader
from my_pa.application.source_reader import Record, SourceReader
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work, ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.meeting_notebooks import notebook_pdf
from my_pa.bootstrap.prep_logins import LoginsError, logins_faults, open_logins, research_faults
from my_pa.bootstrap.prep_ownership import approval_fault, ownership
from my_pa.bootstrap.settings import Settings, SettingsError, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.notebook_binding import LayoutIdentity
from my_pa.domain.meeting.notebook_edition import EditionPolicy, Occurrence
from my_pa.domain.meeting.prep_alert import AlertKind, ServiceAlert
from my_pa.domain.meeting.prep_dispatch import (
    PhaseBudget,
    PrepDispatchPolicy,
    PrepJob,
    WakeNotSentError,
)
from my_pa.domain.meeting.prep_roster import Ownership
from my_pa.domain.meeting.research_exchange import (
    SUBJECTS,
    ExchangePolicy,
    FolderError,
    Role,
    free_from,
    suggest,
)
from my_pa.domain.reports.daily_start import BRIEFING_SUBJECT, Stage
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key
from my_pa.infrastructure.meeting_notebooks.edition_rmapi import EditionRmapi
from my_pa.infrastructure.meeting_notebooks.render import layout_identity, locate_fonts
from my_pa.infrastructure.persistence.meeting_notebook_editions import (
    SqlEditionStore,
    SqlNoticeStore,
)
from my_pa.infrastructure.persistence.prep_dispatch import (
    Provenance,
    SqlPrepJobLedger,
    SqlPrepRoster,
)
from my_pa.infrastructure.persistence.prep_service import (
    SqlResearchBook,
    SqlResearchRecords,
    SqlResearchReturns,
    SqlWorkerRuns,
    role_faults,
    store_record,
)
from my_pa.infrastructure.persistence.prep_sources import SqlNativePrep, SqlOpenItemRegister
from my_pa.infrastructure.persistence.prep_watch import (
    SqlAlertStore,
    SqlEnrollments,
    SqlHeartbeats,
    SqlNoticeInbox,
    SqlUploadAttempts,
)
from my_pa.infrastructure.persistence.prep_writes import SqlPrepCommitLock, SqlPrepReceipts
from my_pa.infrastructure.persistence.reading_sources import SqlReadingSources
from my_pa.infrastructure.persistence.research_cleaning import SqlResearchCleaning
from my_pa.infrastructure.persistence.research_exchange import SqlResearchExchange
from my_pa.infrastructure.prep_wake_mail import WAKE_SUBJECT, RefusedLogin, SmtpWakeEmitter
from my_pa.infrastructure.research_exchange_folder import WorkspaceExchange

__all__ = [
    "NOTEBOOK_NOTICES_LOCK_KEY",
    "PREP_DISPATCH_LOCK_KEY",
    "PREP_WORKER_LOCK_KEY",
    "RESEARCH_CLEANING_LOCK_KEY",
    "RESEARCH_CLEANING_SECONDS",
    "RESEARCH_EXCHANGE_LOCK_KEY",
    "PrepNotebooks",
    "PrepPorts",
    "ResearchNotSeparateError",
    "ResearchPorts",
    "RoleLogins",
    "clean_research",
    "compose_prep_notebooks",
    "dispatch_counts",
    "edition_counts",
    "exchange_counts",
    "main",
    "stored_research",
    "with_research",
]

#: The dispatcher's own tick lock. Not the report's, not a notebook's, not the commit lock.
PREP_DISPATCH_LOCK_KEY: Final = advisory_lock_key(b"my-pa-prep-dispatch")
#: Of the prep workers' step. Their claims exclude each other without it, too.
PREP_WORKER_LOCK_KEY: Final = advisory_lock_key(b"my-pa-prep-worker")
#: Of the exchange with the researchers outside.
RESEARCH_EXCHANGE_LOCK_KEY: Final = advisory_lock_key(b"my-pa-research-exchange")
#: Of the step that tells what is held. It uses no credential of the cloud.
NOTEBOOK_NOTICES_LOCK_KEY: Final = advisory_lock_key(b"my-pa-notebook-notices")
#: Of the step that erases what research leaves behind.
RESEARCH_CLEANING_LOCK_KEY: Final = advisory_lock_key(b"my-pa-research-cleaning")
RESEARCH_CLEANING_SECONDS: Final = 900
_AHEAD: Final = timedelta(hours=16)
_BEHIND: Final = timedelta(minutes=15)
_PAGE: Final = 200
_WEEK: Final = timedelta(days=7)

type Log = Callable[[Mapping[str, object]], None]


@dataclass(frozen=True, slots=True)
class RoleLogins:
    """MPI-DDEP 08: the controller's and the reader's own connections. With both, My PA writes
    each request itself and reads each source itself. The login of the plane is neither."""

    controller: Engine
    reader: Engine
    #: Whether this whole database is invented. Only a test says so; no setting can. `False`:
    #: a Meeting is researched only while the owner's approval stands (`real_research`).
    synthetic: bool = False


@dataclass(frozen=True, slots=True)
class ResearchPorts:
    """The research side's stores and people. All of them, or there is no hand-over."""

    authority: Authority
    reader: IndependentReader
    book: ResearchBook
    roster_receipts: Callable[[PrepJob], Collection[str]]
    #: `None`: the protected write of My PA itself.
    desk: BriefDesk | None = None
    #: `None`: the register of My PA itself.
    register: OpenItemRegister | None = None
    run_id: Callable[[PrepJob], str] | None = None
    #: What the prep worker works through. Without both there is a hand-over, and no worker.
    runs: WorkerRuns | None = None
    queue: ResearchQueue | None = None
    #: `None`: others write the requests and read the sources, as before.
    roles: RoleLogins | None = None
    #: Which Meetings may be researched. `stored_research` makes it from the store.
    gate: Gate = INVENTED


@dataclass(frozen=True, slots=True)
class PrepPorts:
    """What reaches outside. `None` is what the product has today (module docstring)."""

    native: NativePrep | None = None
    commit_lock: CommitLock | None = None
    wake: WakeEmitter | None = None
    provider: CreateOnlyProvider | None = None
    sink: NoticeSink | None = None
    research: ResearchPorts | None = None
    nas: NasCopies | None = None
    pdf: NotebookPdfPort | None = None
    store: EditionStore | None = None
    installed: LayoutIdentity | None = None
    clock: Callable[[], datetime] = utc_now
    monotonic: Callable[[], float] = time.monotonic
    token: Callable[[], str] = lambda: secrets.token_urlsafe(32)
    policy: PrepDispatchPolicy | None = None
    #: Who wakes the roles outside, and the request folders. `None`: the email and the workspace.
    role_sender: RoleSender | None = None
    exchange_folder: ExchangeFolder | None = None
    #: Whether today's daily briefing has its research. Nothing tells that yet, so the Meetings
    #: wait until the end of its hours (`ExchangePolicy.daily_until`).
    daily_done: Callable[[], bool] = lambda: False
    #: The name of the prep workers of this process. A second process takes another.
    worker: str = "cycles"
    #: Shared with the daily start, which uses the same account: a refused login stops both.
    refused: RefusedLogin = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PrepNotebooks:
    dispatch: PrepDispatch
    ledger: SqlPrepJobLedger
    #: `None` while `MY_PA_NOTEBOOK_EDITIONS_ENABLED` is off.
    editions: MeetingNotebookEditions | None
    store: EditionStore
    notices: NotebookNotices | None
    handover: PrepHandover | None
    clock: Callable[[], datetime]
    #: Called with the name of a step that ended its turn without an error.
    beat: Callable[[str], None]
    #: What this step has now (`prep_ownership`).
    owned: Callable[[], Ownership]
    #: One for each piece of research that may run at a time. None without the research side.
    workers: tuple[PrepWorker, ...] = ()
    #: What sends the wakes. `None`: nothing does, or a test gave its own.
    desk: WakeDesk | None = None
    #: The exchange with the researchers outside, and what gives it the workers' requests.
    exchange: ResearchExchange | None = None
    research: MeetingResearch | None = None
    #: What writes the requests. `None`: somebody else does.
    writer: RequestWriter | None = None
    alerts: SqlAlertStore | None = None

    def run_exchange(self) -> ExchangeTick | None:
        """New requests go out, wakes are laid, and what came back goes to its worker. The next
        requests are written last, so that a fault there stops nothing that is under way."""
        if self.exchange is None or self.research is None:
            return None
        self.research.ask_open(self.exchange, self.clock())
        tick = self.exchange.run()
        did = dict(tick.did)
        if read := self.research.finish(self.workers, self.exchange.store.ended):
            did["read_to_the_end"] = read
        if told := self.exchange.tell_results():
            did["result_told"] = told
        if self.writer is not None:
            did |= {f"request:{word}": n for word, n in self.writer.write().items()}
        if self.alerts is not None:
            for alert in research_alerts(tick):
                self.alerts.raise_alert(alert, self.clock())
        return replace(tick, did=did)

    def look_again(self) -> None:
        """Before each turn: a check can end, and be made again, while the process runs."""
        mine = self.owned()
        self.dispatch.rules = replace(
            self.dispatch.rules, enrolled_series_ids=mine.series, begun_meeting_ids=mine.begun
        )

    def run_editions(self) -> EditionTick | None:
        """One tick, then what is known of each notebook is told to its job. The caller has
        the notebook lock, as every step that uses the cloud's credential does."""
        if self.editions is None:
            return None
        tick = self.editions.run()
        for near in self._near():
            for edition in self.store.editions([seen.meeting_id for seen in near]):
                record_edition(self.dispatch, edition)
        return tick

    def _near(self) -> Iterator[Sequence[Occurrence]]:
        now, cursor = self.clock(), None
        while True:
            page = self.store.occurrences(now - _BEHIND, now + _AHEAD, cursor, _PAGE)
            if page:
                yield page
            if len(page) < _PAGE:
                return
            cursor = (page[-1].start_at, page[-1].meeting_id)


def compose_prep_notebooks(
    settings: Settings,
    engine: Engine,
    principal_id: str,
    *,
    ports: PrepPorts | None = None,
    log: Log = lambda fields: None,
) -> PrepNotebooks:
    """Only for a process whose settings say so: it refuses when the dispatcher is off."""
    if not settings.prep_dispatch_enabled:
        raise SettingsError("MY_PA_PREP_DISPATCH_ENABLED is off")
    ports = ports or PrepPorts()

    def owned() -> Ownership:
        return ownership(settings, engine, principal_id, ports.clock())

    enrolled = owned()
    policy = ports.policy or PrepDispatchPolicy()
    # With the exchange the roles are woken when there is a request, and not at an offer.
    desk = (
        None
        if ports.wake is not None or settings.research_exchange_enabled
        else _wake_desk(settings, policy.offer_ttl, log, ports.refused)
    )
    receipts = SqlPrepReceipts(engine, principal_id)
    units = ingest_unit_of_work(engine)
    gate = INVENTED if ports.research is None else ports.research.gate
    writer = prep_writer(units, principal_id, SqlNativePrep(engine, principal_id), gate=gate)
    native = ports.native or writer
    ledger = SqlPrepJobLedger(engine, principal_id, Provenance.DISPATCH)
    roster = SqlPrepRoster(engine, principal_id)
    hours = ExchangePolicy()

    def free(at: datetime, budget: PhaseBudget) -> datetime:
        if not settings.research_exchange_enabled:
            return at  # nobody is woken for it
        return free_from(at, budget.work, budget.slack, hours, ports.daily_done)

    dispatch = PrepDispatch(
        source=roster,
        ledger=ledger,
        prep=native,
        lock=ports.commit_lock or SqlPrepCommitLock(engine, principal_id),
        token=ports.token,
        rules=replace(
            settings.prep_dispatch_excluded(),
            enrolled_series_ids=enrolled.series,
            begun_meeting_ids=enrolled.begun,
        ),
        policy=policy,
        wake=ports.wake or desk,
        unsent=dict if desk is None else desk.unsent,
        head_must_be_checked=True,
        free_from=free,
        late_is_refused=settings.research_exchange_enabled,
    )
    store = ports.store or SqlEditionStore(engine, principal_id, owned)
    pinned = _pinned(settings)
    installed, pdf = ports.installed, ports.pdf
    editions, notices, handover = None, None, None
    if settings.notebook_editions_enabled or ports.research is not None:
        pdf = pdf or notebook_pdf(settings)
        if installed is None:
            fonts = locate_fonts(settings.meeting_notebooks_font_dir or None)
            installed = None if fonts is None else layout_identity(fonts)
    if settings.notebook_editions_enabled:
        assert pdf is not None  # noqa: S101 - for the type checker
        editions = MeetingNotebookEditions(
            store=store,
            nas=ports.nas or _nas(settings, engine),
            pdf=pdf,
            provider=ports.provider or _provider(settings, store, engine, principal_id),
            settings=EditionSettings(
                folder=settings.notebook_editions_folder,
                tick_budget=timedelta(seconds=settings.meeting_notebooks_tick_budget_s),
                create_seconds=float(settings.meeting_notebooks_rmapi_timeout_s),
                layout=pinned,
                one_notebook_series=_one_notebook(settings),
            ),
            clock=ports.clock,
            monotonic=ports.monotonic,
            log=log,
            admit=lambda seen: prep_admission(ledger, seen) or _unproven(receipts, seen),
            delta=lambda seen, parent: delta_of(ledger, seen, parent),
            expect=lambda seen, layout: binding_of(ledger, seen, layout),
            installed=lambda: installed,
        )
        sink = ports.sink or SqlNoticeInbox(engine, principal_id)
        notices = NotebookNotices(SqlNoticeStore(engine, principal_id), sink, ports.clock, log)
    if ports.research is not None:
        assert pdf is not None  # noqa: S101 - for the type checker
        side = ports.research
        handover = PrepHandover(
            jobs=ledger,
            meetings=roster,
            native=native,
            notebooks=store,
            authority=side.authority,
            reader=side.reader,
            book=side.book,
            desk=side.desk or writer,
            pdf=pdf,
            clock=ports.clock,
            roster_receipts=side.roster_receipts,
            register=side.register or SqlOpenItemRegister(engine, principal_id),
            pinned=pinned,
            installed=installed,
            gate=side.gate,
            run_id=side.run_id or default_run_id,
        )
    workers: tuple[PrepWorker, ...] = ()
    if ports.research is not None and handover is not None:
        side = ports.research
        if side.runs is not None and side.queue is not None:
            slots = policy.research_slots
            workers = tuple(
                PrepWorker(
                    name=f"{ports.worker}-{n}",
                    dispatch=dispatch,
                    jobs=ledger,
                    meetings=roster,
                    handover=handover,
                    runs=side.runs,
                    queue=side.queue,
                    clock=ports.clock,
                    monotonic=ports.monotonic,
                    token=ports.token,
                )
                for n in range(1, slots + 1)
            )
    exchange, research, writer_of_requests = None, None, None
    if settings.research_exchange_enabled:
        made = _exchange(settings, engine, principal_id, ports, workers, log)
        if made is not None:
            exchange, research, desk = made
            assert handover is not None and ports.research is not None  # noqa: S101 - it has workers
            writer_of_requests = _request_writer(
                settings, engine, principal_id, ports, ledger, handover, workers, policy
            )
    beat = SqlHeartbeats(engine, principal_id).beat
    return PrepNotebooks(
        dispatch,
        ledger,
        editions,
        store,
        notices,
        handover,
        ports.clock,
        beat,
        owned,
        workers,
        desk,
        exchange,
        research,
        writer_of_requests,
        SqlAlertStore(engine, principal_id),
    )


def _exchange(
    settings: Settings,
    engine: Engine,
    principal_id: str,
    ports: PrepPorts,
    workers: Sequence[PrepWorker],
    log: Log,
) -> tuple[ResearchExchange, MeetingResearch, WakeDesk | None] | None:
    """`None`: nobody asks for research, or nobody can be woken. Either is said once."""
    side = ports.research
    if side is None or side.runs is None or not workers:
        log({"event": "research_exchange.disabled", "reason": "no_prep_worker"})
        return None
    policy = ExchangePolicy()
    desk = None
    sender = ports.role_sender
    if sender is None:
        sender = desk = _wake_desk(settings, policy.answer, log, ports.refused)
    if sender is None:
        return None  # `_wake_desk` said why
    research = MeetingResearch(
        workers=[one.name for one in workers],
        runs=side.runs,
        returns=SqlResearchReturns(engine, principal_id),
        kept_reads=side.authority.kept_reads,
        reader=None
        if side.roles is None
        else _source_reader(side.roles, principal_id, ports.clock),
        queue=side.queue,
        gate=side.gate,
    )
    exchange = ResearchExchange(
        store=SqlResearchExchange(engine, principal_id),
        folder=ports.exchange_folder or _exchange_folder(settings, engine),
        sender=sender,
        deliver=research.deliver,
        clock=ports.clock,
        token=ports.token,
        policy=policy,
        daily_done=ports.daily_done,
        wanted=research.wanted,
        checked=research.check,
        judged=research.judged,
    )
    return exchange, research, desk


def _request_writer(
    settings: Settings,
    engine: Engine,
    principal_id: str,
    ports: PrepPorts,
    jobs: SqlPrepJobLedger,
    handover: PrepHandover,
    workers: Sequence[PrepWorker],
    policy: PrepDispatchPolicy,
) -> RequestWriter | None:
    side = ports.research
    if side is None or side.roles is None or side.runs is None or side.queue is None:
        return None
    login = side.roles.controller
    folder = ports.exchange_folder or _exchange_folder(settings, engine)
    context = MeetingContextReads(
        unit_of_work=ingest_unit_of_work(login),
        clock=ports.clock,
        automated_senders=settings.communications_automated_sender_addresses(),
    )

    def correspondence(meeting_id: str, most: int) -> Correspondence | None:
        said = context.read(
            principal_id, MeetingContextRequest((meeting_id,), per_meeting_limit=most)
        )
        if not said.meetings:
            return None
        mail, before = said.meetings[0].communications, said.meetings[0].history
        messages = tuple(one.message_id for one in mail.messages)
        earlier = () if before is None else tuple(one.meeting_id for one in before.occurrences)
        return Correspondence(
            messages,
            max(0, (mail.matched_total or 0) - len(messages)),
            earlier,
            0 if before is None else before.occurrences_total - len(earlier),
        )

    def suggestions(request_id: str) -> Sequence[bytes]:
        try:
            there = folder.files(request_id)
        except FolderError:
            return ()
        found = []
        for name in (suggest(role) for role in Role if role is not Role.SYNTHESIS):
            if name in there:
                with contextlib.suppress(FolderError):
                    found.append(folder.read(request_id, name))
        return found

    def store(name: str, body: bytes, request_id: str) -> None:
        with login.begin() as link:
            store_record(link, principal_id, "request", name, body, request_id)

    return RequestWriter(
        workers=[one.name for one in workers],
        runs=side.runs,
        jobs=jobs,
        stored=side.queue.request,
        reading=ReadingList(
            sources=SqlReadingSources(login, principal_id),
            register=SqlOpenItemRegister(login, principal_id),
            correspondence=correspondence,
            suggestions=suggestions,
        ),
        folder=folder,
        store=store,
        prior=handover.prior_of,
        clock=ports.clock,
        policy=policy,
        gate=side.gate,
    )


def _source_reader(
    roles: RoleLogins, principal_id: str, clock: Callable[[], datetime]
) -> SourceReader:
    login = roles.reader
    with login.connect() as link:
        name = str(link.scalar(select(func.session_user())))

    def store(request_id: str, records: Sequence[Record]) -> None:
        with login.begin() as link:
            for kind, called, body in records:
                store_record(link, principal_id, kind, called, body, request_id)

    return SourceReader(
        name=name,
        sources=SqlReadingSources(login, principal_id),
        register=SqlOpenItemRegister(login, principal_id),
        store=store,
        clock=clock,
    )


def _unproven(receipts: SqlPrepReceipts, seen: Occurrence) -> str | None:
    """A job can say that it wrote this prep. The write's own receipt has to say it as well."""
    receipt = receipts.receipt_of(seen.meeting_id, seen.prep_version)
    text = "" if seen.prep_markdown is None else seen.prep_markdown
    same = (
        receipt is not None and receipt.stored_sha256 == hashlib.sha256(text.encode()).hexdigest()
    )
    return None if same else "prep_without_its_receipt"


class ResearchNotSeparateError(Exception):
    """The research side cannot be composed for this login. `reasons` are closed words."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__(", ".join(self.reasons))


def stored_research(
    engine: Engine,
    principal_id: str,
    roles: RoleLogins | None = None,
) -> ResearchPorts:
    """The research side over its stored records, for a login that is a worker and no more.
    `roles`: My PA is the controller and the reader, too, each under its own login. Without them
    only invented research passes."""
    if reasons := role_faults(engine, principal_id):
        raise ResearchNotSeparateError(reasons)
    records, runs = SqlResearchRecords(engine, principal_id), SqlWorkerRuns(engine, principal_id)
    return ResearchPorts(
        authority=records,
        reader=StoredReader(records),
        book=StoredBook(SqlResearchBook(engine, principal_id)),
        roster_receipts=lambda job: runs.roster_receipts(job.job_id, job.attempt),
        runs=runs,
        queue=records,
        roles=roles,
        gate=INVENTED if roles is None or roles.synthetic else Gate(records.real_research),
    )


def with_research(
    settings: Settings, engine: Engine, principal_id: str, ports: PrepPorts, log: Log
) -> tuple[Engine, PrepPorts]:
    """The preparation with its research side, each part under its own login, if the settings name
    the logins. What is wrong with them is one line in the log; then the preparation runs as
    without them, and asks nobody for research. Whether a real Meeting may be researched is not
    decided here (`Gate`)."""
    if ports.research is not None or not settings.prep_research_logins_dir:
        return engine, ports
    try:
        logins = open_logins(settings)
    except LoginsError as error:
        log({"event": "prep_research.disabled", "reasons": [error.code]})
        return engine, ports
    try:
        faults = logins_faults(logins, principal_id)
        if not faults:
            roles = RoleLogins(logins.controller, logins.reader)
            side = stored_research(logins.worker, principal_id, roles)
            return logins.worker, replace(ports, research=side)
    except Exception:
        # The driver's words can hold the address of the database.
        faults = ("database_refused",)
    logins.close()
    log({"event": "prep_research.disabled", "reasons": list(faults)})
    return engine, ports


def _one_notebook(settings: Settings) -> str:
    """The series whose delivered notebook is never followed by an update: the standup."""
    kept = settings.meeting_notebooks_keep_standup
    return settings.meeting_notebooks_standup_series_id if kept else ""


def _pinned(settings: Settings) -> LayoutIdentity | None:
    template = settings.notebook_editions_template_sha256
    renderer = settings.notebook_editions_renderer_sha256
    return LayoutIdentity(template, renderer) if template and renderer else None


def _nas(settings: Settings, engine: Engine) -> WorkspaceCopies:
    """The notebooks' files workspace. Its lock keeps a write there apart from others."""
    workspace = settings.meeting_notebooks_workspace_id
    files = ingest_workspace_stores(settings, engine, eager=True)(workspace)
    unit_of_work = ingest_unit_of_work(engine)

    def locked(write: Callable[[], str]) -> str:
        with unit_of_work() as unit:
            unit.file_workspace.lock_workspace(workspace)
            return write()

    return WorkspaceCopies(files, locked)


def wake_mail(
    settings: Settings, subject: str = WAKE_SUBJECT, refused: RefusedLogin | None = None
) -> SmtpWakeEmitter:
    """The sender that the settings describe. `ValueError`: no such account can wake anybody.

    Senders that are given the same `refused` stop together after one refused login.
    """
    given = settings.prep_wake_account()
    return SmtpWakeEmitter(given, subject=subject, refused=[] if refused is None else refused)


def clean_research(
    settings: Settings, engine: Engine, principal_id: str, ports: PrepPorts
) -> Cleaned:
    """One turn of `application.research_cleaning`, which needs nothing of the preparation but the
    folder. It is composed anew each time, so that a fault of this is told like any other.

    What is still there that should be gone is an alert: each reason once a day. With the
    dispatcher on, its watchdog tells it; with that off, this does. An alert that could not be
    stored or told is in the answer, and so in the log."""
    now = ports.clock()
    try:
        folder = ports.exchange_folder
        cleaned = ResearchCleaner(
            SqlResearchCleaning(engine, principal_id),
            folder if isinstance(folder, WorkspaceExchange) else _exchange_folder(settings, engine),
            ports.clock,
        ).run()
    except Exception:
        cleaned = Cleaned({}, {"step:failed": ()})
    alerts = SqlAlertStore(engine, principal_id)
    kept = dict(cleaned.kept)
    try:
        for why, names in cleaned.kept.items():
            said = {"reason": why, "requests": len(names), "request_ids": list(names[:5])}
            alerts.raise_alert(
                ServiceAlert(AlertKind.RESEARCH_KEPT, of=f"{why}:{now:%Y-%m-%d}", said=said), now
            )
        if not settings.prep_dispatch_enabled:
            NotebookNotices(alerts, SqlNoticeInbox(engine, principal_id), ports.clock).run()
    except Exception:
        kept["alert:failed"] = ()
    try:
        SqlHeartbeats(engine, principal_id).beat("research_cleaning")
    except Exception:
        kept["heartbeat:failed"] = ()
    return replace(cleaned, kept=kept)


def _exchange_folder(settings: Settings, engine: Engine) -> WorkspaceExchange:
    files = ingest_workspace_stores(settings, engine, eager=True)(
        settings.meeting_notebooks_workspace_id
    )
    return WorkspaceExchange(
        files, _nas(settings, engine).create, settings.research_exchange_folder
    )


def _wake_desk(
    settings: Settings, ttl: timedelta, log: Log, refused: RefusedLogin
) -> WakeDesk | None:
    if not settings.prep_wake_enabled:
        return None
    try:
        return WakeDesk(wake_mail(settings, refused=refused), ttl)
    except ValueError:
        # The jobs are offered all the same, and the watchdog says that nobody answers.
        log({"event": "prep_wake.disabled", "reason": "account_refused"})
        return None


#: Each task that an email starts, also the one that only the daily briefing has.
_TEST_SUBJECTS: Final[Mapping[str, str]] = {
    **{role.value: subject for role, subject in SUBJECTS.items()},
    Stage.BRIEFING.value: BRIEFING_SUBJECT,
}


def _wake_test(settings: Settings, *subject: str) -> int:
    """One wake without a job, for an operator. Its word is on no offer, so it grants nothing."""
    word = secrets.token_urlsafe(32)
    try:
        if not settings.prep_wake_enabled:
            raise WakeNotSentError("switched_off")
        wake_mail(settings).emit(word, *subject)
    except WakeNotSentError as error:
        # `null`: it may have gone out all the same, and the mailbox tells.
        said = {"sent": None, "word": word} if error.maybe_sent else {"sent": False}
        print(json.dumps({**said, "reason": error.reason}), flush=True)
        return 1
    except ValueError:
        print(json.dumps({"sent": False, "reason": "account_refused"}), flush=True)
        return 1
    print(json.dumps({"sent": True, "word": word}), flush=True)
    return 0


def _provider(
    settings: Settings, store: EditionStore, engine: Engine, principal_id: str
) -> EditionRmapi:
    """The reMarkable client. It sends only under the upload rule, which is empty by default."""
    return EditionRmapi(
        folder=settings.notebook_editions_folder,
        folder_id=settings.notebook_editions_folder_id,
        owner=store.path_owner,
        attempts=Path(settings.notebook_editions_attempts_dir),
        store_id=settings.notebook_editions_attempts_store_id,
        admitted=bool(settings.notebook_editions_upload_rule),
        mirror=SqlUploadAttempts(engine, principal_id),
        config_path=Path(settings.meeting_notebooks_rmapi_config),
        timeout_seconds=float(settings.meeting_notebooks_rmapi_timeout_s),
    )


# ------------------------------------------------------------------- the log lines


def dispatch_counts(report: TickReport) -> dict[str, object]:
    """Counts and closed codes: no Meeting, title or person."""
    alerts: dict[str, int] = {}
    silent: dict[str, int] = {}
    for alert in report.alerts:
        alerts[alert.code.value] = alerts.get(alert.code.value, 0) + 1
        if alert.code is AlertCode.WAKE_FAILED:
            why = alert.detail or "failed"
            silent[why] = silent.get(why, 0) + 1
    return {
        "roster_read": report.roster is not None,
        "dispositions": {k.value: n for k, n in sorted(report.dispositions.items()) if n},
        "open": report.open_jobs,
        "waiting": report.waiting,
        "offered": len(report.offered),
        # Offers of this turn that woke nobody, and why.
        "not_woken": dict(sorted(silent.items())),
        "alerts": alerts,
    }


def research_alerts(tick: ExchangeTick) -> list[ServiceAlert]:
    """Each fact once, however many turns see it. A request's id says nothing of its Meeting."""
    found = [
        ServiceAlert(AlertKind.RESEARCH_ENDED, of=f"{name}:{end}",
                     said={"request_id": name, "reason": end})
        for name, end in tick.ended
    ]  # fmt: skip
    for act in tick.alerts:
        role = "" if act.role is None else act.role.value
        found.append(
            ServiceAlert(
                AlertKind.RESEARCH_SILENT,
                of=f"{act.request_id}:{role}:{act.attempt}:{act.reason}",
                said={"request_id": act.request_id, "role": role, "reason": act.reason},
            )
        )
    return found


def exchange_counts(tick: ExchangeTick) -> dict[str, object]:
    """Counts and closed codes: no request, Meeting or person. A role is not a person."""
    alerts: dict[str, int] = {}
    for act in tick.alerts:
        name = f"{act.reason}:{act.role}"
        alerts[name] = alerts.get(name, 0) + 1
    return {"open": tick.open, "did": dict(tick.did), "held": tick.held, "alerts": alerts}


def edition_counts(tick: EditionTick) -> dict[str, object]:
    alerts: dict[str, int] = {}
    for word, _ in tick.alerts:
        alerts[word] = alerts.get(word, 0) + 1
    return {
        "read": tick.read,
        "complete": tick.complete,
        "queue": tick.queue,
        "left": tick.left,
        "outcomes": dict(sorted(tick.outcomes.items())),
        "alerts": dict(sorted(alerts.items())),
        "held_new": len(tick.notices),
    }


# --------------------------------------------------------------------- the command


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="prep_notebooks", description=(__doc__ or "").split("\n")[0]
    )
    parser.add_argument("command", choices=("status", "wake-test", "wake-again"))
    parser.add_argument(
        "--role", choices=list(_TEST_SUBJECTS), help="wake-test: with this role's subject"
    )
    given = parser.parse_args(argv)
    command = given.command
    if given.role is not None and command != "wake-test":
        parser.error("--role goes with wake-test")
    try:
        settings = load_settings()
    except SettingsError:
        print(json.dumps({"refused": "settings"}), flush=True)
        return 1
    if command == "wake-test":
        return _wake_test(settings, *([] if given.role is None else [_TEST_SUBJECTS[given.role]]))
    principal, now = local_principal().principal_id, utc_now()
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    if command == "wake-again":
        try:
            ledger = SqlPrepJobLedger(engine, principal, Provenance.DISPATCH)
            print(json.dumps({"woken_again": wake_again(ledger, "operator")}), flush=True)
        except Exception:
            print(json.dumps({"refused": "run_failed"}), flush=True)
            return 1
        finally:
            engine.dispose()
        return 0
    try:
        # Read whatever the switches say: what is held stays visible after a switch-off.
        store = SqlEditionStore(engine, principal)
        ledger = SqlPrepJobLedger(engine, principal, Provenance.DISPATCH)
        counts = SqlNoticeStore(engine, principal).counts()
        research = research_faults(settings, principal)
        exchange = SqlResearchExchange(engine, principal).seen(now - _WEEK)
        checks = SqlEnrollments(engine, principal).last()
        unseen = len(SqlNoticeInbox(engine, principal).unseen())
        meetings: list[Mapping[str, object]] = []
        cursor: tuple[datetime, str] | None = None
        while True:
            page = store.occurrences(now - _BEHIND, now + _AHEAD, cursor, _PAGE)
            for seen in page:
                check = refresh_check(ledger, seen.meeting_id)
                answer = read_status(
                    store, EditionPolicy(), seen.meeting_id, now, check, _one_notebook(settings)
                )
                if answer is not None:
                    meetings.append(answer)
            if len(page) < _PAGE:
                break
            cursor = (page[-1].start_at, page[-1].meeting_id)
    except Exception:
        # Never a traceback: a driver error can quote a row.
        print(json.dumps({"refused": "run_failed"}), flush=True)
        return 1
    finally:
        engine.dispose()
    document = {
        "dispatch_enabled": settings.prep_dispatch_enabled,
        "wake_enabled": settings.prep_wake_enabled,
        "exchange_enabled": settings.research_exchange_enabled,
        "editions_enabled": settings.notebook_editions_enabled,
        "enrolled_series": "all"
        if settings.prep_enrolls_all
        else len(settings.prep_enrolled_series()),
        # Whether the plane composes a research side, and why not.
        "research": {
            "composed": not research,
            "missing": research,
            "approved": None
            if not settings.prep_research_logins_dir
            else approval_fault(settings, engine, principal) is None,
        },
        # Of the last seven days: how requests ended, and why wakes did not go out.
        "exchange": exchange,
        "enrollment": {
            key: {"passed": one.passed, "reasons": one.reasons, "checked_at": one.checked_at}
            for key, one in checks.items()
        },
        "notices": {
            "pending": counts.pending,
            "sending": counts.sending,
            "uncertain": counts.uncertain,
            "received_and_not_seen": unseen,
            "oldest_at": None if counts.oldest_at is None else counts.oldest_at.isoformat(),
        },
        "meetings": meetings,
    }
    print(json.dumps(document, sort_keys=True, default=str), flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())
