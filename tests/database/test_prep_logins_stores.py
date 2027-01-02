"""MPI-DDEP 08: every store of the preparation works under the login that the product gives it.

`RIGHTS` names tables, and a table that is not named there is found out when a step needs it.
Here each public method of each store that `bootstrap.prep_notebooks` composes is called under
its restricted login. A new store or method without a line here fails the first test.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.application.meeting_context import MeetingContextReads, MeetingContextRequest
from my_pa.bootstrap import prep_notebooks, prep_ownership
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.domain.meeting.notebook_notice import Ledger
from my_pa.domain.meeting.prep_alert import AlertKind, ServiceAlert
from my_pa.domain.meeting.prep_dispatch import Phase
from my_pa.domain.meeting.prep_run import WorkerStage
from my_pa.domain.meeting.prep_sources import SubmitRefusedError
from my_pa.domain.meeting.reading import SourceRef
from my_pa.infrastructure.meeting_notebooks.edition_rmapi import Attempt
from my_pa.infrastructure.persistence.prep_dispatch import Provenance
from my_pa.infrastructure.persistence.prep_writes import SqlPrepWriteRepository
from tests.database.test_meeting_reading_list import NOTE, SAY, Prepared, prepared
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.authority import CONTROLLER, READER
from tests.ddep_joint.native import WORKER
from tests.ddep_joint.packets import MINUTE

pytestmark = pytest.mark.database
ABSENT: Final = "0" * 64
type Calls = Mapping[str, Callable[[Any], object]]

#: Under another login: the plane's own, and the two that read sources (below).
ELSEWHERE: Final = {"SqlResearchCleaning", "SqlReadingSources"}
#: The worker records no check of a series; the operator's `check` does, under the plane's login.
NOT_ITS_OWN: Final = {("SqlEnrollments", "record")}


def composed() -> dict[str, type]:
    """The stores as the product names them, and the one behind its unit of work."""
    found = {
        name: one
        for of in (prep_notebooks, prep_ownership)
        for name, one in vars(of).items()
        if name.startswith("Sql") and inspect.isclass(one) and name not in ELSEWHERE
    }
    return {**found, "SqlPrepWriteRepository": SqlPrepWriteRepository}


def methods(store: type) -> set[str]:
    return {
        name
        for name, one in vars(store).items()
        if not name.startswith("_") and inspect.isfunction(one)
    }


def after_a_prep(url: str, root: Path) -> Prepared:
    """A prep was written and its notebook sent: each store has something of its own."""
    stage = prepared(url, root)
    run, team = stage.asked()
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    # From three hours before the start on.
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.entry().start_at - 179 * MINUTE)
    for _ in range(3):
        stage.plane()
        stage.comp.clock.now += MINUTE
    assert len(stage.comp.cloud.calls) == 1
    return stage


def refused(submit: Callable[..., object], *given: object) -> None:
    """It writes nothing by design, whoever asks."""
    with pytest.raises(SubmitRefusedError):
        submit(*given)


def worker_calls(stage: Prepared) -> dict[str, Calls]:
    now, me, meeting = stage.comp.clock.now, PRINCIPAL, stage.first.meeting_id
    past = now - timedelta(days=30)
    project = stage.first.document["occurrence"]["project_id"]
    job = stage.job(Phase.INITIAL)
    (run,) = stage.runs.of_job(job.job_id)
    store = stage.comp.store
    (edition,) = store.editions([meeting])
    seen = store.occurrence(meeting)
    assert seen is not None and seen.prep_version is not None
    version = seen.prep_version
    attempt = Attempt("/Synthetic/Editions/a", "f", edition.edition_id, "doc-1", ABSENT)
    alert = ServiceAlert(AlertKind.NO_JOB, meeting, seen.start_at)
    told = alert.notice(now)
    held = replace(told, notice_id="ntc_" + "1" * 32, ledger=Ledger.EDITIONS)
    older = replace(held, notice_id="ntc_" + "2" * 32, ledger=Ledger.OLDER)
    exchange = prep_notebooks.SqlResearchExchange(stage.comp.engine, me)
    (asked,) = exchange.handed_in(past)
    wake = exchange.wakes(past)[0]
    with stage.comp.engine.connect() as link:
        rows = SqlPrepWriteRepository(link)
        order, receipt = rows.order(me, job.job_id, 1), rows.receipt(me, job.job_id, 1)
    assert order is not None and receipt is not None

    def hold(of: Any) -> None:  # noqa: ANN401 - twice: the notice is withdrawn, and true again
        mine = replace(edition, row_version=edition.row_version + 1)
        assert of.hold(mine, edition.row_version, [held], [held.notice_id])
        for n, (live, new) in enumerate((([], []), ([held], [held.notice_id])), 2):
            again = replace(edition, row_version=edition.row_version + n)
            assert of.hold(again, again.row_version - 1, live, new)
        assert of.replace(replace(edition, row_version=again.row_version + 1), again.row_version)

    def hold_older(of: Any) -> None:  # noqa: ANN401
        assert of.hold_older(replace(edition, row_version=1), 0, (), [older], [older.notice_id])
        assert of.hold_older(replace(edition, row_version=2), 1, (), [], [])

    def raised(of: Any) -> None:  # noqa: ANN401 - and again after it was withdrawn
        moved = "UPDATE knowledge.meetings SET start_at = start_at {} interval '1 minute'"
        assert of.raise_alert(alert, now)
        stage.sql(moved.format("-"))
        assert of.withdraw_stale(now) == 1
        stage.sql(moved.format("+"))
        assert of.raise_alert(alert, now)

    return {
        "SqlAlertStore": {
            "raise_alert": raised,
            "withdraw_stale": lambda of: of.withdraw_stale(now),
            "to_tell": lambda of: of.to_tell(now, 5),
            "move": lambda of: of.move(told, 99),
            "counts": lambda of: of.counts(),
            "all": lambda of: of.all(),
        },
        "SqlEditionStore": {
            "occurrences": lambda of: of.occurrences(past, seen.start_at, None, 50),
            "occurrence": lambda of: of.occurrence(meeting),
            "prep": lambda of: of.prep(meeting, version),
            "own_addresses": lambda of: of.own_addresses(),
            "editions": lambda of: of.editions([meeting]),
            "unsettled": lambda of: of.unsettled(past),
            "older_deliveries": lambda of: of.older_deliveries([meeting]),
            "path_owner": lambda of: of.path_owner("/Synthetic/nobody"),
            "insert": lambda of: of.insert(edition),
            "replace": lambda of: of.replace(edition, 99),
            "older_holds": lambda of: of.older_holds([meeting]),
            "hold": hold,
            "hold_older": hold_older,
            "notices": lambda of: of.notices(meeting),
            "begin_send": lambda of: of.begin_send(edition, 99, seen, ()),
        },
        "SqlEnrollments": {
            "last": lambda of: of.last(),
            "begun": lambda of: of.begun(past),
            "owned": lambda of: of.owned(None, ABSENT, past, now),
        },
        "SqlHeartbeats": {
            "beat": lambda of: (of.beat("prep_worker"), of.beat("prep_worker")),
            "last": lambda of: of.last(["prep_worker"]),
        },
        "SqlNativePrep": {
            "history": lambda of: of.history(meeting),
            "submit": lambda of: refused(of.submit, meeting, ABSENT),
        },
        "SqlNoticeInbox": {
            "tell": lambda of: of.tell(told.notice_id, told.content),
            "find": lambda of: of.find(told.notice_id),
            "acknowledge": lambda of: of.acknowledge(told.notice_id, "synthetic"),
            "unseen": lambda of: of.unseen(),
        },
        "SqlNoticeStore": {
            "to_tell": lambda of: of.to_tell(now, 5),
            "move": lambda of: of.move(held, 99),
            "counts": lambda of: of.counts(),
        },
        "SqlOpenItemRegister": {
            "read": lambda of: of.read(project),
            "for_meeting": lambda of: of.for_meeting(meeting, project),
            "of_meeting": lambda of: of.of_meeting(meeting),
        },
        "SqlPrepCommitLock": {
            "acquire": lambda of: of.acquire("synthetic:1"),
            "holder": lambda of: of.holder(),
            "release": lambda of: of.release("synthetic:1"),
        },
        "SqlPrepJobLedger": {
            "is_used": lambda of: of.is_used(),
            "insert": lambda of: of.insert(job),
            "replace": lambda of: of.replace(job, 99),
            "renew": lambda of: of.renew(job, 99),
            "expire": lambda of: of.expire(job, 99),
            "now": lambda of: of.now(),
            "get": lambda of: of.get(job.job_id),
            "open_page": lambda of: of.open_page(None, 5),
            "closed_since": lambda of: of.closed_since(past),
            "latest_revision": lambda of: of.latest_revision(meeting),
        },
        "SqlPrepReceipts": {"receipt_of": lambda of: of.receipt_of(meeting, version)},
        "SqlPrepRoster": {
            "page": lambda of: of.page(past, seen.start_at + MINUTE, None),
            "occurrence": lambda of: of.occurrence(meeting),
        },
        "SqlPrepWriteRepository": {
            "hold_register": lambda of: of.hold_register(5000),
            "register": lambda of: of.register(me, meeting, project),
            "lock_job": lambda of: of.lock_job(me, job.job_id),
            "now": lambda of: of.now(),
            "lay": lambda of: of.lay(me, order),
            "order": lambda of: of.order(me, job.job_id, 1),
            "receipt": lambda of: of.receipt(me, job.job_id, 1),
            "receipt_of": lambda of: of.receipt_of(me, meeting, version),
            "insert_receipt": lambda of: of.insert_receipt(me, receipt),
            "reading": lambda of: of.reading(me, asked.request_id, ABSENT),
            "judged": lambda of: of.judged(me, asked.request_id, [ABSENT]),
            "keep_basis": lambda of: of.keep_basis(me, meeting, b"{}"),
        },
        "SqlResearchBook": {
            "used_attempts": lambda of: of.used_attempts(),
            "use": lambda of: of.use(["synthetic-attempt-1"]),
            "earlier": lambda of: of.earlier(meeting),
        },
        "SqlResearchExchange": {
            "add": lambda of: of.add(asked),
            "open": lambda of: of.open(),
            "close": lambda of: of.close(asked.request_id, "handed_in", now),
            "handed_in": lambda of: of.handed_in(past),
            "ended": lambda of: of.ended(asked.request_id),
            "seen": lambda of: of.seen(past),
            "wakes": lambda of: of.wakes(past),
            "lay": lambda of: of.lay("synthetic-nonce-" + "0" * 32, wake),
            "count_daily": lambda of: of.count_daily("synthetic-daily-code", [None], now),
            "not_sent": lambda of: of.not_sent("synthetic-nonce-" + "0" * 32, "refused"),
        },
        "SqlResearchRecords": {
            "roster": lambda of: of.roster(asked.request_id),
            "capture": lambda of: of.capture(ABSENT),
            "kept_reads": lambda of: of.kept_reads(asked.request_id),
            "authorizations": lambda of: of.authorizations(asked.request_id),
            "policy": lambda of: of.policy("synthetic", 1),
            "approval": lambda of: of.approval("synthetic"),
            "real_research": lambda of: of.real_research(),
            "judgements": lambda of: of.judgements(asked.request_id),
            "evidence": lambda of: of.evidence(asked.request_id),
            "request": lambda of: of.request(job.job_id, 1),
            "finished": lambda of: of.finished(asked.request_id, job.job_id, 1),
            "handed_in": lambda of: of.handed_in(job.job_id, 1),
        },
        "SqlResearchReturns": {
            "hand_in": lambda of: of.hand_in(job.job_id, 1, b"{}"),
            "returned": lambda of: of.returned(job.job_id, 1),
        },
        "SqlUploadAttempts": {
            "begin": lambda of: of.begin(attempt),
            "acknowledge": lambda of: of.acknowledge(attempt),
            "forget": lambda of: of.forget(attempt.path),
        },
        "SqlWorkerRuns": {
            "open_run": lambda of: of.open_run(run.worker),
            "of_job": lambda of: of.of_job(job.job_id),
            "roster_receipts": lambda of: of.roster_receipts(job.job_id, 1),
            "begin": lambda of: of.begin(run),
            "store": lambda of: of.store(run, 99),
        },
    }


def refusals(calls: Mapping[str, Calls], make: Callable[[str], Any]) -> list[str]:
    """What the login was not allowed, each with the words of the database."""
    found = []
    for store, ways in calls.items():
        for name, call in ways.items():
            try:
                call(make(store))
            except IntegrityError:
                pass  # allowed, and it is there already
            except (DBAPIError, OSError) as error:
                found.append(f"{store}.{name}: {str(error).splitlines()[0]}")
    return found


def test_every_store_of_the_worker_works_under_its_login(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = after_a_prep(cloned_database_url, tmp_path)
    assert type(stage.comp.store) is prep_notebooks.SqlEditionStore  # nothing stands in for it
    calls, stores = worker_calls(stage), composed()
    assert calls.keys() == stores.keys()
    for name, store in stores.items():
        others = {method for of, method in NOT_ITS_OWN if of == name}
        assert methods(store) - others == calls[name].keys(), name
    mine: Engine = stage.engines[WORKER]

    class InOne:
        """A repository of a unit of work, each call in a transaction of its own."""

        def __getattr__(self, name: str) -> Callable[..., object]:
            def call(*given: object) -> object:
                with mine.begin() as link:
                    done: object = getattr(SqlPrepWriteRepository(link), name)(*given)
                return done

            return call

    def make(name: str) -> Any:  # noqa: ANN401
        if name == "SqlPrepWriteRepository":
            return InOne()
        more = (Provenance.DISPATCH,) if name == "SqlPrepJobLedger" else ()
        return stores[name](mine, PRINCIPAL, *more)

    assert make("SqlEditionStore").own_addresses() == ("owner@example.com",)
    assert refusals(calls, make) == []


@pytest.mark.parametrize("login", [CONTROLLER, READER])
def test_the_logins_that_read_sources_may_open_each_kind(
    cloned_database_url: str, tmp_path: Path, login: str
) -> None:
    stage = after_a_prep(cloned_database_url, tmp_path)
    meeting, project = stage.first.meeting_id, stage.first.document["occurrence"]["project_id"]
    mail = "cmsg_srcha000001"
    refs = [SourceRef("MEETINGS", one) for one in (meeting, NOTE)]
    refs += [SourceRef("CORRESPONDENCE", mail), SourceRef("DOCUMENTS", "D-1")]
    now = stage.comp.clock.now
    reads: Calls = {
        "subject": lambda of: of.subject(meeting),
        "records_of": lambda of: of.records_of([meeting]),
        "threads": lambda of: of.threads([mail], now, 5),
        "documents_named": lambda of: of.documents_named(project, ["gate log.pdf"]),
        "exchanges_of": lambda of: of.exchanges_of(meeting, stage.series),
        "open": lambda of: of.open(refs, project),
    }
    assert methods(prep_notebooks.SqlReadingSources) == reads.keys()
    if login == READER:  # the list is the controller's work, and the reader only opens it
        reads = {name: call for name, call in reads.items() if name != "exchanges_of"}
    register: Calls = {
        "read": lambda of: of.read(project),
        "for_meeting": lambda of: of.for_meeting(meeting, project),
        "of_meeting": lambda of: of.of_meeting(meeting),
    }
    calls = {"SqlReadingSources": reads, "SqlOpenItemRegister": register}
    of = stage.engines[login]
    assert refusals(calls, lambda name: getattr(prep_notebooks, name)(of, PRINCIPAL)) == []
    opened = prep_notebooks.SqlReadingSources(of, PRINCIPAL).open(refs, project)
    assert {one.source_id for one in opened} == {meeting, NOTE, mail, "D-1"}


def test_the_controller_finds_mail_also_when_its_state_was_computed(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """What `MeetingContextReads` asks only now and then, each under the controller's login."""
    stage = after_a_prep(cloned_database_url, tmp_path)
    units = ingest_unit_of_work(stage.engines[CONTROLLER])
    mail = ["cmsg_srcha000001"]
    with units() as unit:
        of = unit.communications
        assert of.list_status_views(PRINCIPAL, mail) == ()
        of.list_message_lanes(PRINCIPAL, mail)
        of.list_message_identifiers(PRINCIPAL, mail, kind="rfi", version="1")
        of.title_term_frequencies(PRINCIPAL, ["hall"])
        of.bridge_participant_addresses(PRINCIPAL, pattern="^/", limit=5)
        of.status_summary(PRINCIPAL, rule_version="1", finals_of=mail)
        assert of.context_self_addresses(PRINCIPAL, limit=5).addresses == ("owner@example.com",)
    said = MeetingContextReads(unit_of_work=units, clock=stage.comp.clock).read(
        PRINCIPAL, MeetingContextRequest((stage.first.meeting_id,))
    )
    assert said.meetings


def test_the_standup_and_a_notebook_that_follows_an_update_are_sent_under_the_logins(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """The plane's own turns from the first prep past the refresh, with nothing in between."""
    stage = prepared(cloned_database_url, tmp_path)
    stage.settings = stage.settings.model_copy(
        update={"meeting_notebooks_standup_series_id": stage.series}
    )
    stage.new_process()
    for phase in (Phase.INITIAL, Phase.REFRESH):
        if phase is Phase.REFRESH:
            stage.comp.clock.now = stage.first.entry().start_at - 80 * MINUTE
        run, team = stage.asked()
        team.work(SAY, *(() if phase is Phase.INITIAL else ("verified_no_change",)))
        stage.turn()
        assert stage.run_at(WorkerStage.WANTING_REQUEST) is None
        assert stage.result(run)[0] in {"verified", "reviewed_unchanged"}
        for _ in range(3):
            stage.plane()
            stage.comp.clock.now += MINUTE
    assert len(stage.comp.cloud.calls) == 1
    assert not [line for line in stage.lines if line.get("error") or line.get("refused")]
