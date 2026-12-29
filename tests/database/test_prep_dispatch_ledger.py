"""MPI-DDEP D2: the prep job ledger on real PostgreSQL, with real competitors.

`SqlPrepJobLedger` over the migrated table: every field survives, pages are in deadline
order, one of several writers wins, and another Principal sees nothing.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.prep_dispatch import PrepDispatch, RenewalOutcome
from my_pa.domain.meeting.prep_dispatch import (
    DependencyCheck,
    JobState,
    Phase,
    PrepDispatchPolicy,
    PrepJob,
    Stage,
    StageReceipt,
    StageState,
    new_job,
    transition,
)
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.infrastructure.persistence.prep_dispatch import Provenance, SqlPrepJobLedger
from tests.db.fictional_clock import DatabaseClock, fictional_engine
from tests.unit.test_prep_dispatch import (
    EVIDENCE,
    FRIDAY_NOON,
    MINUTE,
    MONDAY_8,
    RULES,
    Clock,
    Crash,
    Lock,
    Native,
    Source,
    World,
    meeting,
)

pytestmark = pytest.mark.database

PRINCIPAL = "prn_prepledger01"
DISPATCH = Provenance.DISPATCH


@pytest.fixture
def engine(cloned_database_url: str) -> Iterator[Engine]:
    made = fictional_engine(cloned_database_url, pool_size=12, pool_timeout=20)
    with made.begin() as connection:
        for n in range(1, 100):
            put_meeting(connection, meeting(n))
    try:
        yield made
    finally:
        made.dispose()


def put_meeting(connection: Connection, entry: RosterEntry, principal: str = PRINCIPAL) -> None:
    connection.execute(
        text(
            "INSERT INTO knowledge.meetings (meeting_id, principal_id, meeting_series_id, title,"
            " start_at, end_at, timezone_name, status, cancelled_at, version, created_at,"
            " updated_at) VALUES (:id, :principal, :series, :title, :start, :end, :zone, :status,"
            " :cancelled, :version, :at, :at)"
        ),
        {
            "id": entry.meeting_id,
            "principal": principal,
            "series": entry.meeting_series_id,
            "title": entry.title,
            "start": entry.start_at,
            "end": entry.end_at,
            "zone": entry.timezone_name,
            "status": entry.status.value,
            "cancelled": entry.updated_at if entry.status.value == "cancelled" else None,
            "version": entry.version,
            "at": entry.updated_at,
        },
    )


def world_on(engine: Engine) -> World:
    world = World()
    world.clock = world.native.clock = DatabaseClock(engine, world.clock.now)  # type: ignore[assignment]
    world.ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)  # type: ignore[assignment]
    world.restart()
    return world


def test_a_job_with_every_field_set_survives_the_table(engine: Engine) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    now = FRIDAY_NOON
    base = new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), now)
    full = replace(
        transition(base, JobState.OFFERED, "offered", now, nonce="n", offered_at=now),
        predecessor_job_id="pdj_x",
        claim_token="t",  # noqa: S106 - synthetic
        claimed_at=now,
        commit_open=True,
        changed_sources=("log",),
        new_records=2,
        holds=("source_absent", "held_calendar_conflict"),
        lease_until=now + MINUTE,
        renewals=2,
        renewed_at=now,
        unread_renewals=1,
        expected_head=3,
        submitted_digest="d",
        evidence_cutoff=now,
        dependencies=(DependencyCheck("log", "v1"), DependencyCheck("mail", None)),
        prep_version=4,
        edition_id="ped_x",
        completed_at=now,
        obsolete=JobState.CANCELLED,
        receipts=(StageReceipt(Stage.NAS, StageState.UNKNOWN, "ped_x", now),),
    )
    assert ledger.insert(full)
    assert not ledger.insert(full)
    assert ledger.get(full.job_id) == full
    assert SqlPrepJobLedger(engine, "prn_prepledger02", DISPATCH).get(full.job_id) is None


def test_open_jobs_are_paged_in_deadline_order_past_settled_ones(engine: Engine) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    policy = PrepDispatchPolicy()
    for n in range(1, 90):
        job = new_job(meeting(n, MONDAY_8 + (n % 7) * MINUTE), Phase.INITIAL, policy, FRIDAY_NOON)
        ledger.insert(job)
        if n <= 60:
            ledger.replace(transition(job, JobState.CANCELLED, "x", FRIDAY_NOON), 1)
    seen: list[PrepJob] = []
    after = None
    while page := ledger.open_page(after, 10):
        seen += page
        after = (page[-1].native_deadline, page[-1].job_id)
    keys = [(job.native_deadline, job.job_id) for job in seen]
    assert (len(seen), keys) == (29, sorted(set(keys)))


def test_twelve_workers_asking_at_once_get_each_job_once(engine: Engine) -> None:
    world = world_on(engine)
    world.policy = PrepDispatchPolicy(research_slots=5)
    world.restart()
    world.source.put(*(meeting(n) for n in range(1, 6)))
    assert len(world.at(MONDAY_8 - 240 * MINUTE).offered) == 5
    gate = threading.Barrier(12)
    minted = threading.Lock()

    def worker(n: int) -> list[str]:
        def token() -> str:
            with minted:
                return world.token()

        clock = Clock(world.clock.now)
        ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
        mine = PrepDispatch(
            Source(),
            ledger,
            Native(clock),
            Lock(),
            token,
            RULES,
        )
        gate.wait(timeout=20)
        found = []
        while (job := mine.claim_next()) is not None:
            found.append(job.job_id)
        return found

    with ThreadPoolExecutor(12) as pool:
        claimed = [job_id for part in pool.map(worker, range(12)) for job_id in part]
    # A worker that loses a race may stop early; what matters is no job twice.
    assert len(claimed) == len(set(claimed))
    while (job := world.service.claim_next()) is not None:
        claimed.append(job.job_id)
    assert len(claimed) == len(set(claimed)) == 5


def test_a_row_stored_before_claims_could_be_renewed_is_still_read(engine: Engine) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    job = new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), FRIDAY_NOON)
    assert ledger.insert(job)
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.prep_dispatch_jobs"
                " SET body = body - 'renewals' - 'renewed_at' - 'unread_renewals'"
            )
        )
    assert ledger.get(job.job_id) == job


@pytest.mark.parametrize(("minutes", "stored"), [(-1, False), (30, True)])
def test_the_table_refuses_a_renewal_of_a_lease_that_ran_out(
    engine: Engine, minutes: int, stored: bool
) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    now = datetime.now(UTC)
    base = new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), now)
    held = replace(base, state=JobState.CLAIMED, lease_until=now + minutes * MINUTE)
    assert ledger.insert(held)
    longer = replace(held, lease_until=now + 60 * MINUTE, row_version=2)
    assert not ledger.renew(longer, 2)
    assert not SqlPrepJobLedger(engine, "prn_prepledger02", DISPATCH).renew(longer, 1)
    assert ledger.renew(longer, 1) is stored
    assert ledger.get(held.job_id) == (longer if stored else held)
    without = new_job(meeting(2), Phase.INITIAL, PrepDispatchPolicy(), now)
    assert ledger.insert(without)
    assert not ledger.renew(replace(without, row_version=2), 1)


def test_closed_jobs_are_read_from_a_deadline_on(engine: Engine) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    jobs = [
        new_job(meeting(n, MONDAY_8 + n * MINUTE), Phase.INITIAL, PrepDispatchPolicy(), FRIDAY_NOON)
        for n in range(1, 5)
    ]
    for job in jobs:
        assert ledger.insert(job)
    closed = [transition(job, JobState.CANCELLED, "x", FRIDAY_NOON) for job in jobs[:3]]
    assert all(ledger.replace(job, 1) for job in closed)
    assert ledger.closed_since(jobs[1].native_deadline) == (closed[1], closed[2])
    assert (
        SqlPrepJobLedger(engine, "prn_prepledger02", DISPATCH).closed_since(MONDAY_8 - 999 * MINUTE)
        == ()
    )


def test_twelve_renewals_of_one_claim_at_once_renew_it_once(engine: Engine) -> None:
    world = world_on(engine)
    job = world.claimed()
    world.clock.now += 70 * MINUTE
    gate = threading.Barrier(12)

    def worker(n: int) -> RenewalOutcome:
        clock = Clock(world.clock.now)
        mine = PrepDispatch(
            world.source, SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH), Native(clock), Lock(),
            world.token, RULES,
        )  # fmt: skip
        gate.wait(timeout=20)
        return mine.renew(job.job_id, job.claim_token or "").outcome

    with ThreadPoolExecutor(12) as pool:
        outcomes = list(pool.map(worker, range(12)))
    assert outcomes.count(RenewalOutcome.RENEWED) == 1
    assert set(outcomes) <= {
        RenewalOutcome.RENEWED, RenewalOutcome.CONFLICT, RenewalOutcome.TOO_EARLY,
    }  # fmt: skip
    kept = world.job(1)
    assert (kept.renewals, kept.attempt, kept.row_version) == (1, 1, job.row_version + 1)


def test_a_renewal_and_a_release_at_once_leave_one_of_them(engine: Engine) -> None:
    world = world_on(engine)
    job = world.claimed()
    world.clock.now += 70 * MINUTE
    gate = threading.Barrier(2)

    def renew() -> bool:
        gate.wait(timeout=20)
        renewal = world.service.renew(job.job_id, job.claim_token or "")
        return renewal.outcome is RenewalOutcome.RENEWED

    def release() -> bool:
        gate.wait(timeout=20)
        return world.service.release(job.job_id, EVIDENCE)

    with ThreadPoolExecutor(2) as pool:
        renewed, released = pool.submit(renew), pool.submit(release)
        assert renewed.result() or released.result()
    kept = world.job(1)
    if released.result():
        assert (kept.state, kept.claim_token, kept.lease_until) == (JobState.PLANNED, None, None)
    else:
        assert (kept.state, kept.claim_token) == (JobState.CLAIMED, job.claim_token)


def test_a_crash_after_the_write_is_settled_by_a_new_process(engine: Engine) -> None:
    world = world_on(engine)
    job = world.claimed()

    def crash(meeting_id: str) -> None:
        raise Crash

    world.native.after_store = crash
    with pytest.raises(Crash):
        world.commit(job)
    world.native.after_store = lambda meeting_id: None
    world.ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)  # type: ignore[assignment]
    world.restart()
    assert world.job(1).state is JobState.COMMITTING
    world.at(world.clock.now + timedelta(minutes=95))
    assert (world.job(1).state, world.lock.held_by) == (JobState.VERIFIED, None)
    assert len(world.native.sent) == 1


def test_of_many_writers_of_one_version_exactly_one_wins(engine: Engine) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    job = new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), FRIDAY_NOON)
    assert ledger.insert(job)
    gate = threading.Barrier(12)

    def write(n: int) -> bool:
        moved = transition(job, JobState.HELD, f"writer_{n}", FRIDAY_NOON, holds=(f"w{n}",))
        gate.wait(timeout=20)
        return SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH).replace(moved, 1)

    with ThreadPoolExecutor(12) as pool:
        won = [n for n, stored in enumerate(pool.map(write, range(12))) if stored]
    assert len(won) == 1
    kept = ledger.get(job.job_id)
    assert kept is not None and (kept.row_version, kept.holds) == (2, (f"w{won[0]}",))


def test_another_principal_reads_and_changes_nothing(engine: Engine) -> None:
    mine = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    other = SqlPrepJobLedger(engine, "prn_prepledger02", DISPATCH)
    job = new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), FRIDAY_NOON)
    assert mine.insert(job)
    assert not other.replace(transition(job, JobState.CANCELLED, "x", FRIDAY_NOON), 1)
    assert (other.get(job.job_id), other.open_page(None, 50)) == (None, ())
    assert other.latest_revision(job.meeting_id) == ()
    # It cannot name the Meeting of someone else either.
    with pytest.raises(DBAPIError):
        other.insert(job)
    assert mine.get(job.job_id) == job


def test_a_page_of_open_jobs_comes_from_the_partial_index(engine: Engine) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    for n in range(1, 90):
        ledger.insert(new_job(meeting(n), Phase.INITIAL, PrepDispatchPolicy(), FRIDAY_NOON))
    seen: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _keep(_c: object, _cur: object, statement: str, params: object, *_: object) -> None:
        seen.append(statement)
        kept.append(params)

    kept: list[object] = []
    page = ledger.open_page(None, 10)
    ledger.open_page((page[-1].native_deadline, page[-1].job_id), 10)
    event.remove(engine, "before_cursor_execute", _keep)
    with engine.begin() as connection:
        connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
        connection.exec_driver_sql("SET LOCAL enable_sort = off")
        for statement, params in zip(seen, kept, strict=True):
            plan = connection.exec_driver_sql(f"EXPLAIN {statement}", params)  # type: ignore[arg-type]
            shown = "\n".join(row[0] for row in plan)
            assert "prep_dispatch_jobs_open" in shown and "Sort" not in shown, shown
