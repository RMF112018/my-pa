"""MPI-DDEP I02: slots, leases and commits with real, concurrent PostgreSQL transactions.

The database's clock is the test's (`fictional_clock`), and every actor has a ledger and
connections of its own. What must always hold: no more research slots in use than there are,
and never two live claims of one job.
"""

from __future__ import annotations

import random
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from functools import partial

import pytest
from sqlalchemy import Engine, event, text

from my_pa.application.prep_dispatch import (
    CommitOutcome,
    PrepDispatch,
    PrepDispatchPolicy,
    RenewalOutcome,
)
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob, new_job, transition
from my_pa.domain.meeting.prep_roster import SourceUnavailableError
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.prep_dispatch import Provenance, SqlPrepJobLedger
from tests.database.test_prep_dispatch_ledger import DISPATCH, PRINCIPAL, engine, world_on
from tests.unit.test_prep_dispatch import (
    EVIDENCE,
    FRIDAY_NOON,
    MINUTE,
    MONDAY_8,
    RULES,
    Crash,
    World,
    meeting,
)

pytestmark = pytest.mark.database
__all__ = ["engine"]  # the fixture

FOUR_HOURS = 240 * MINUTE


def dispatcher(world: World, engine: Engine) -> PrepDispatch:
    """Another process: a ledger, a commit lock view and a token source of its own."""
    return PrepDispatch(
        source=world.source,
        ledger=SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH),
        prep=world.native,
        lock=world.lock,
        token=world.token,
        policy=world.policy,
        rules=RULES,
    )


def in_use(world: World) -> list[PrepJob]:
    """Every job whose worker may be at work by what is stored and the ledger's clock."""
    now = world.clock.now
    rows = [*world.ledger.open_page(None, 500), *world.ledger.closed_since(now - 2 * FOUR_HOURS)]
    return [
        job
        for job in rows
        if job.commit_open
        or job.state in (JobState.OFFERED, JobState.COMMITTING)
        or (job.state is JobState.CLAIMED and job.reason != "claim_expired")
        or (job.stopping and job.lease_until is not None and job.lease_until > now)
    ]


def busy_world(engine: Engine, meetings: int, slots: int) -> World:
    world = world_on(engine)
    world.policy = PrepDispatchPolicy(research_slots=slots)
    world.restart()
    world.source.put(*(meeting(n, MONDAY_8 + n * MINUTE) for n in range(1, meetings + 1)))
    world.at(MONDAY_8 - FOUR_HOURS)
    return world


@pytest.mark.parametrize("behind", [0, 2, 10])
def test_a_commit_that_spans_the_expiry_keeps_its_slot_until_it_has_ended(
    engine: Engine, behind: int
) -> None:
    """The known limit of the claim renewal, now with one clock: `behind` is by how many
    minutes the worker's own machine would be wrong. It is asked nothing."""
    world = busy_world(engine, 3, 1)
    job = world.service.claim_next()
    assert job is not None and job.lease_until is not None and job.claim_token
    # The worker reads the Meeting, with the lease all but over, and the read hangs.
    world.clock.now = job.lease_until - MINUTE
    worker = dispatcher(world, engine)
    real = world.source.occurrence
    seen: list[object] = []

    def hangs(meeting_id: str) -> object:
        world.source.occurrence = real  # type: ignore[method-assign]
        world.clock.now = job.lease_until + (behind + 1) * MINUTE  # type: ignore[operator]
        report = world.service.tick()
        seen.extend((report.offered, world.service.claim_next()))
        raise SourceUnavailableError

    world.source.occurrence = hangs  # type: ignore[assignment]
    outcome = worker.commit(job.job_id, job.claim_token, world.draft(job))
    assert outcome is CommitOutcome.SOURCE_UNAVAILABLE and seen == [(), None]
    # Ended unwritten: it cannot be renewed any more, and only now the slot is free.
    assert worker.renew(job.job_id, job.claim_token).outcome is RenewalOutcome.EXPIRED
    assert len(in_use(world)) == 1
    world.service.tick()
    follower = world.service.claim_next()
    assert follower is not None and follower.job_id != job.job_id
    assert [j.job_id for j in in_use(world)] == [follower.job_id]
    assert worker.renew(job.job_id, job.claim_token).outcome is RenewalOutcome.EXPIRED


def _one_of_two(
    engine: Engine, gate: threading.Barrier, jobs: tuple[PrepJob, PrepJob], expire: bool
) -> bool:
    mine = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    gate.wait(timeout=20)
    return mine.expire(jobs[1], 1) if expire else mine.renew(jobs[0], 1)


def test_renewal_and_expiry_of_one_claim_at_the_same_moment_give_one_of_them(
    engine: Engine,
) -> None:
    """Forty rounds, half of them with the lease over: the answer is always the clock's."""
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    world = world_on(engine)
    policy = PrepDispatchPolicy()
    for n in range(1, 41):
        over = n % 2 == 0
        now = world.clock.now
        base = new_job(meeting(n), Phase.INITIAL, policy, now)
        lease = now if over else now + MINUTE
        held = replace(base, state=JobState.CLAIMED, claim_token="t" * 32, lease_until=lease)
        assert ledger.insert(held)
        renewed = replace(held, lease_until=now + 60 * MINUTE, renewals=1, row_version=2)
        ended = replace(held, reason="claim_expired", row_version=2)
        gate = threading.Barrier(2)

        jobs = (renewed, ended)
        with ThreadPoolExecutor(2) as pool:
            renewal, expiry = pool.map(partial(_one_of_two, engine, gate, jobs), (False, True))
        assert (renewal, expiry) == (not over, over)
        assert ledger.get(held.job_id) == (ended if over else renewed)


@pytest.fixture
def tick_lock(engine: Engine) -> Iterator[int]:
    yield 7_001


@pytest.mark.parametrize("seed", range(4))
def test_many_ticks_workers_renewals_and_expiries_never_exceed_the_slots(
    engine: Engine, tick_lock: int, seed: int
) -> None:
    """Six workers and two dispatchers at once, for forty rounds of the ledger's clock."""
    slots = 2 + seed % 2
    world = busy_world(engine, 24, slots)
    rng = random.Random(seed)  # noqa: S311 - an invented day
    held: list[PrepJob | None] = [None] * 6
    claims: list[tuple[str, int]] = []
    guard = threading.Lock()

    def ticks(n: int) -> None:
        with single_flight(engine, key=tick_lock) as mine:
            if mine:
                dispatcher(world, engine).tick()

    def works(n: int, luck: float) -> None:
        service, job = dispatcher(world, engine), held[n]
        if job is None or job.claim_token is None:
            got = service.claim_next()
            held[n] = got
            if got is not None:
                with guard:
                    claims.append((got.job_id, got.attempt))
        elif luck < 0.45:
            service.renew(job.job_id, job.claim_token)
        elif luck < 0.65:
            service.commit(job.job_id, job.claim_token, world.draft(job))
            held[n] = None
        elif luck < 0.8:
            service.give_up(job.job_id, job.claim_token)
            held[n] = None
        elif luck < 0.88:
            held[n] = None  # the process is gone

    for _ in range(40):
        with ThreadPoolExecutor(8) as pool:
            luck = [rng.random() for _ in range(6)]
            running = [pool.submit(works, n, luck[n]) for n in range(6)]
            running += [pool.submit(ticks, n) for n in range(2)]
            for each in running:
                each.result()
        using = in_use(world)
        assert len(using) <= slots, [(j.job_id, j.state, j.reason) for j in using]
        world.clock.now += rng.choice((1, 4, 9)) * MINUTE
    assert claims and len(claims) == len(set(claims))
    assert max(world.native.sent.count(m) for m in {*world.native.sent, ""}) <= 2


@pytest.mark.parametrize("answers", [True, False])
@pytest.mark.parametrize("cancelled", [True, False])
def test_a_claim_that_was_taken_away_keeps_its_slot_until_its_worker_has_stopped(
    engine: Engine, answers: bool, cancelled: bool
) -> None:
    world = busy_world(engine, 3, 1)
    job = world.service.claim_next()
    assert job is not None and job.lease_until is not None and job.claim_token
    n = int(job.meeting_id[-2:], 16)
    status = {"status": MeetingStatus.CANCELLED} if cancelled else {"title": "Another subject"}
    start = MONDAY_8 + (n if cancelled else 600) * MINUTE
    world.source.put(meeting(n, start, version=2, **status))  # type: ignore[arg-type]
    assert world.service.tick().offered == ()
    old = world.ledger.get(job.job_id)
    assert old is not None and (old.claim_token, old.stopping) == (None, job.claim_token)
    assert world.service.claim_next() is None
    if answers:
        assert not world.service.give_up(job.job_id, "somebody-else")
        assert world.service.give_up(job.job_id, job.claim_token)
    else:
        world.at(job.lease_until - MINUTE)
        assert world.service.claim_next() is None
        world.at(job.lease_until)
    world.service.tick()
    follower = world.service.claim_next()
    assert follower is not None and follower.meeting_id != job.meeting_id


def test_a_job_is_not_offered_again_while_its_last_worker_may_be_at_work(engine: Engine) -> None:
    """A hold that comes and goes within one lease: never two workers on one job."""
    world = busy_world(engine, 1, 2)
    job = world.service.claim_next()
    assert job is not None and job.claim_token
    twin = {"title": meeting(1).title, "version": 1}
    world.source.put(meeting(2, MONDAY_8 + MINUTE, **twin))  # type: ignore[arg-type]
    world.service.tick()
    assert world.job(1).state is JobState.HELD
    world.source.put(
        meeting(2, MONDAY_8 + MINUTE, title=twin["title"], version=2,
                status=MeetingStatus.CANCELLED)
    )  # fmt: skip
    for _ in range(3):
        world.at(world.clock.now + 5 * MINUTE)
        assert world.service.claim_next() is None and world.job(1).stopping == job.claim_token
    assert world.service.give_up(job.job_id, job.claim_token)
    world.service.tick()
    again = world.service.claim_next()
    assert again is not None and (again.job_id, again.attempt) == (job.job_id, 2)
    assert again.stopping is None


def test_an_outage_of_the_database_during_a_commit_leaves_a_job_that_is_only_reconciled(
    engine: Engine,
) -> None:
    """The connection breaks right after the write: nothing is sent again, by anybody."""
    world = busy_world(engine, 2, 1)
    job = world.service.claim_next()
    assert job is not None and job.claim_token
    down = threading.Event()

    def broken(*_: object) -> None:
        if down.is_set():
            raise ConnectionError("synthetic outage")

    event.listen(engine, "before_cursor_execute", broken)
    world.native.after_store = lambda meeting_id: down.set()
    try:
        with pytest.raises(ConnectionError):
            world.service.commit(job.job_id, job.claim_token, world.draft(job))
    finally:
        event.remove(engine, "before_cursor_execute", broken)
    world.native.after_store = lambda meeting_id: None
    after = world.ledger.get(job.job_id)
    assert after is not None and after.state is JobState.COMMITTING and after.commit_open
    other = dispatcher(world, engine)
    assert other.claim_next() is None and len(world.native.sent) == 1
    assert (
        other.commit(job.job_id, job.claim_token, world.draft(job)) is not (CommitOutcome.VERIFIED)
        or len(world.native.sent) == 1
    )
    world.lock.held_by = job.job_id
    world.at(world.clock.now + 95 * MINUTE)
    settled = world.ledger.get(job.job_id)
    assert settled is not None and settled.state is JobState.VERIFIED
    assert len(world.native.sent) == 1


def test_a_process_that_died_with_an_open_commit_is_said_and_keeps_its_slot(
    engine: Engine,
) -> None:
    world = busy_world(engine, 2, 1)
    job = world.service.claim_next()
    assert job is not None and job.claim_token and job.lease_until

    def dies(meeting_id: str) -> object:
        raise Crash

    real = world.source.occurrence
    world.source.occurrence = dies  # type: ignore[assignment]
    with pytest.raises(Crash):
        world.service.commit(job.job_id, job.claim_token, world.draft(job))
    world.source.occurrence = real  # type: ignore[method-assign]
    world.at(job.lease_until + MINUTE)
    row = world.ledger.get(job.job_id)
    assert row is not None and row.commit_open and world.service.claim_next() is None
    assert world.service.release(job.job_id, EVIDENCE)
    world.service.tick()
    assert world.service.claim_next() is not None


def test_twenty_four_claimers_of_two_offers_get_two(engine: Engine) -> None:
    world = busy_world(engine, 6, 2)
    gate = threading.Barrier(12)

    def claim(n: int) -> PrepJob | None:
        service = dispatcher(world, engine)
        gate.wait(timeout=20)
        return service.claim_next()

    with ThreadPoolExecutor(12) as pool:
        got = [job for job in pool.map(claim, range(12)) if job is not None]
    assert len(got) == 2 == len({job.job_id for job in got})


def test_a_report_and_a_dispatcher_never_see_each_others_jobs(engine: Engine) -> None:
    dispatch = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    report = SqlPrepJobLedger(engine, PRINCIPAL, Provenance.REPORT_ONLY)
    job = new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), FRIDAY_NOON)
    assert report.insert(job) and dispatch.get(job.job_id) is None
    assert dispatch.open_page(None, 50) == dispatch.latest_revision(job.meeting_id) == ()
    assert not dispatch.replace(transition(job, JobState.CANCELLED, "x", FRIDAY_NOON), 1)
    # The same Meeting and phase for the dispatcher, with a life of its own.
    assert dispatch.insert(job)
    offered = transition(job, JobState.OFFERED, "offered", FRIDAY_NOON)
    assert dispatch.replace(offered, 1)
    assert (report.get(job.job_id), dispatch.get(job.job_id)) == (job, offered)
    for state in (JobState.OFFERED, JobState.CLAIMED, JobState.COMMITTING, JobState.VERIFIED):
        with pytest.raises(Exception, match="a_reported_prep_job_is_never_worked_on"):
            report.replace(replace(job, state=state, row_version=2), 1)
    with engine.connect() as connection:
        kinds = connection.execute(
            text("SELECT provenance, body ->> 'state' FROM knowledge.prep_dispatch_jobs ORDER BY 1")
        ).all()
    assert [tuple(k) for k in kinds] == [("dispatch", "offered"), ("report_only", "planned")]


def test_the_ledgers_clock_is_the_databases(engine: Engine) -> None:
    ledger = SqlPrepJobLedger(engine, PRINCIPAL, DISPATCH)
    world = world_on(engine)
    world.clock.now = FRIDAY_NOON + timedelta(seconds=7)
    assert ledger.now() == FRIDAY_NOON + timedelta(seconds=7)
    assert ledger.now().utcoffset() == timedelta(0)
