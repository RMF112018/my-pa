"""MPI-DDEP I02: how a worker keeps its claim, against the real dispatcher.

Two clocks: the ledger's (`world.clock`) and the worker's own monotonic one, which may run on
while the ledger is away.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from my_pa.application.prep_dispatch import (
    CommitOutcome,
    Draft,
    PrepDispatch,
    Renewal,
    RenewalOutcome,
)
from my_pa.application.prep_worker import ClaimKeeper, KeeperPolicy
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep_dispatch import JobState, PrepJob
from tests.unit.test_prep_dispatch import EVIDENCE, MINUTE, MONDAY_8, World, meeting

TOKEN = "worker-token-" + "7" * 32


@dataclass
class Line:
    """The way to the dispatcher: it can be cut before the call or after it."""

    world: World
    cut: str | None = None
    calls: list[tuple[str, datetime]] = field(default_factory=list)

    def _over(self, name: str, call: Callable[[], Any]) -> Any:  # noqa: ANN401
        self.calls.append((name, self.world.clock.now))
        if self.cut == "before":
            raise ConnectionError
        answer = call()
        if self.cut == "after":
            raise ConnectionError
        return answer

    def claim_next(self, claim_token: str | None = None) -> PrepJob | None:
        return self._over("claim", lambda: self.world.service.claim_next(claim_token))

    def renew(self, job_id: str, claim_token: str) -> Renewal:
        return self._over("renew", lambda: self.world.service.renew(job_id, claim_token))

    def commit(self, job_id: str, claim_token: str, draft: Draft) -> CommitOutcome:
        return self._over("commit", lambda: self.world.service.commit(job_id, claim_token, draft))

    def give_up(self, job_id: str, claim_token: str) -> bool:
        return self._over("give_up", lambda: self.world.service.give_up(job_id, claim_token))


class Shift:
    """One worker with a claim, and both clocks."""

    def __init__(self, **policy: object) -> None:
        self.world = World(**policy)
        self.world.source.put(meeting(1))
        self.world.at(MONDAY_8 - 240 * MINUTE)
        self.mono = 1000.0
        self.line = Line(self.world)
        got = ClaimKeeper.claim(self.line, TOKEN, monotonic=lambda: self.mono)
        assert got is not None
        self.keeper, self.job = got

    def later(self, minutes: float, ledger: float | None = None) -> bool:
        self.mono += minutes * 60
        self.world.clock.now += timedelta(minutes=minutes if ledger is None else ledger)
        return self.keeper.go_on()

    @property
    def row(self) -> PrepJob:
        return self.world.job(1)


def test_a_claim_is_kept_by_renewals_and_ends_at_its_limit_before_the_lease_does() -> None:
    shift = Shift()
    worked = 0
    while shift.later(1):
        worked += 1
        shift.world.service.tick()
        assert shift.row.state is JobState.CLAIMED and shift.row.reason != "claim_expired"
    total = shift.world.policy.claim_total
    assert total - 2 * MINUTE < (worked + 1) * MINUTE <= total
    assert (shift.row.renewals >= 1, shift.row.attempt) == (True, 1)
    assert (shift.keeper.stopped, shift.keeper.acknowledged) == ("lease_over", True)


def test_it_checks_in_every_five_minutes_and_renews_when_it_is_time() -> None:
    shift = Shift()
    while shift.row.renewals == 0:
        assert shift.later(1)
    asked = [at for name, at in shift.line.calls if name == "renew"]
    assert max(b - a for a, b in pairwise(asked)) <= 5 * MINUTE
    start = shift.job.claimed_at
    assert start is not None
    due = shift.world.policy.renew_from(shift.job)
    assert asked[-1] - due < 1 * MINUTE + timedelta(seconds=1)


def test_a_lost_answer_to_a_renewal_loses_nothing() -> None:
    shift = Shift()
    due = shift.world.policy.renew_from(shift.job)
    while shift.world.clock.now + MINUTE < due:
        assert shift.later(1)
    shift.line.cut = "after"
    while shift.row.renewals == 0:
        assert shift.later(1)
    before = shift.keeper._until
    shift.line.cut = None
    assert shift.later(1)
    assert shift.keeper._until > before and shift.row.renewals == 1


def test_while_the_ledger_is_away_it_asks_with_growing_waits_and_stops_before_the_lease() -> None:
    shift = Shift()
    shift.line.cut = "before"
    begun = shift.mono
    asked: list[float] = []
    while True:
        calls = len(shift.line.calls)
        going = shift.later(0.25)
        if len(shift.line.calls) > calls and shift.line.calls[-1][0] == "renew":
            asked.append(shift.mono)
        if not going:
            break
    waits = [b - a for a, b in pairwise(asked)]
    assert waits[:4] == [15, 30, 60, 120] and set(waits[4:]) == {240}
    lease = shift.job.lease_until
    assert lease is not None and shift.world.clock.now < lease
    assert lease - shift.world.clock.now <= timedelta(seconds=45)
    assert shift.keeper.stopped == "lease_over" and not shift.keeper.acknowledged
    assert shift.mono - begun < shift.world.policy.claim_lease.total_seconds()


def test_an_outage_that_ends_in_time_changes_nothing() -> None:
    shift = Shift()
    shift.line.cut = "before"
    for _ in range(20):
        assert shift.later(1)
    shift.line.cut = None
    for _ in range(5):
        assert shift.later(1)
    assert shift.keeper._failures == 0 and shift.row.state is JobState.CLAIMED


@pytest.mark.parametrize("drift", [-30, 30, 100_000])
def test_a_wrong_wall_clock_does_not_matter(drift: int) -> None:
    """Only the ledger's clock and the machine's own seconds are used."""
    shift = Shift()
    shift.mono += drift * 60
    fresh = ClaimKeeper.resume(shift.line, shift.job.job_id, TOKEN, monotonic=lambda: shift.mono)
    assert fresh.may_work
    lease = shift.job.lease_until
    assert lease is not None
    left = (lease - shift.world.clock.now).total_seconds() - 30
    assert fresh._until == pytest.approx(shift.mono + left)


def test_a_slow_answer_shortens_the_time_and_never_lengthens_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shift = Shift()
    real = shift.world.service.renew

    def slow(job_id: str, token: str) -> Renewal:
        answer = real(job_id, token)
        shift.mono += 200
        return answer

    monkeypatch.setattr(PrepDispatch, "renew", lambda self, *a: slow(*a))
    asked = shift.mono
    shift.keeper.beat()
    lease = shift.job.lease_until
    assert lease is not None
    left = (lease - shift.world.clock.now).total_seconds() - 30
    assert shift.keeper._until == pytest.approx(asked + left)


@pytest.mark.parametrize("cut", ["before", "after"])
def test_a_lost_answer_to_the_claim_is_asked_for_again(cut: str) -> None:
    world = World()
    world.source.put(meeting(1), meeting(2))
    world.at(MONDAY_8 - 240 * MINUTE)
    line = Line(world, cut)
    with pytest.raises(ConnectionError):
        ClaimKeeper.claim(line, TOKEN, monotonic=lambda: 0.0)
    line.cut = None
    got = ClaimKeeper.claim(line, TOKEN, monotonic=lambda: 0.0)
    assert got is not None and got[0].may_work
    claimed = [j for j in world.ledger.jobs.values() if j.state is JobState.CLAIMED]
    assert [j.job_id for j in claimed] == [got[1].job_id] and claimed[0].attempt == 1


def test_a_new_process_goes_on_with_what_was_written_down_and_a_stranger_does_not() -> None:
    shift = Shift()
    shift.world.restart()
    again = ClaimKeeper.resume(shift.line, shift.job.job_id, TOKEN, monotonic=lambda: 5.0)
    assert again.may_work and shift.row.attempt == 1
    other = ClaimKeeper.resume(shift.line, shift.job.job_id, "9" * 40, monotonic=lambda: 5.0)
    assert not other.may_work and other.stopped == "not_your_claim"
    assert shift.row.claim_token == TOKEN and again.go_on()


def test_a_process_that_comes_back_after_the_lease_does_not_get_it_back() -> None:
    shift = Shift()
    lease = shift.job.lease_until
    assert lease is not None
    shift.world.at(lease)
    again = ClaimKeeper.resume(shift.line, shift.job.job_id, TOKEN, monotonic=lambda: 5.0)
    assert not again.may_work and again.stopped == "expired"
    # It said itself that it had stopped, which only the holder of the token can: the job may
    # be offered again as another attempt. Had it stayed silent, a named release was needed.
    assert (shift.row.state, shift.row.reason) == (JobState.PLANNED, "given_up")
    assert ClaimKeeper.claim(shift.line, TOKEN, monotonic=lambda: 5.0) is None


def test_the_expired_claim_of_a_worker_that_never_came_back_waits_for_a_named_release() -> None:
    shift = Shift()
    lease = shift.job.lease_until
    assert lease is not None
    for minutes in range(0, 60, 10):
        shift.world.at(lease + minutes * MINUTE)
        assert shift.row.reason == "claim_expired" and shift.world.service.claim_next() is None
    assert shift.world.service.release(shift.job.job_id, EVIDENCE)
    assert shift.row.state is JobState.PLANNED


def test_before_the_ledger_has_answered_once_it_does_not_work() -> None:
    shift = Shift()
    shift.line.cut = "before"
    blind = ClaimKeeper.resume(shift.line, shift.job.job_id, TOKEN, monotonic=lambda: shift.mono)
    assert not blind.may_work and blind.stopped is None
    shift.line.cut = None
    shift.mono += 15
    assert blind.go_on()


@pytest.mark.parametrize(
    "changed",
    [
        {"status": MeetingStatus.CANCELLED, "version": 2},
        {"start_at": MONDAY_8 + 600 * MINUTE, "end_at": MONDAY_8 + 660 * MINUTE, "version": 2},
    ],
)
def test_a_meeting_that_was_cancelled_or_moved_stops_the_work_and_frees_the_slot(
    changed: dict[str, object],
) -> None:
    shift = Shift()
    shift.world.source.put(meeting(1, **changed))  # type: ignore[arg-type]
    shift.world.service.tick()
    old = shift.world.ledger.jobs[shift.job.job_id]
    assert (old.claim_token, old.stopping) == (None, TOKEN)
    minutes = 0
    while shift.later(1):
        minutes += 1
    assert minutes < 5 and shift.keeper.stopped is not None and shift.keeper.acknowledged
    assert shift.world.ledger.jobs[shift.job.job_id].stopping is None


def test_the_draft_is_sent_once_and_a_lost_answer_is_never_sent_again() -> None:
    shift = Shift()
    shift.line.cut = "after"
    assert shift.keeper.commit(shift.world.draft(shift.job)) is None
    shift.line.cut = None
    assert shift.keeper.stopped == "commit_unanswered"
    assert shift.keeper.commit(shift.world.draft(shift.job)) is None
    assert not shift.keeper.go_on()
    assert len(shift.world.native.sent) == 1 and shift.row.state is JobState.VERIFIED
    assert [name for name, _ in shift.line.calls].count("commit") == 1
    assert "give_up" not in [name for name, _ in shift.line.calls]


def test_a_commit_that_could_not_read_the_meeting_is_tried_again_and_reads_it_afresh() -> None:
    shift = Shift()
    shift.world.source.down = True
    first = shift.keeper.commit(shift.world.draft(shift.job))
    assert first is CommitOutcome.SOURCE_UNAVAILABLE and shift.keeper.may_work
    shift.world.source.down = False
    shift.world.source.put(meeting(1, title="Moved on", version=2))
    draft = shift.world.draft(shift.job, source_version=1)
    assert shift.keeper.commit(draft) is CommitOutcome.SOURCE_CHANGED
    assert shift.world.native.sent == [] and shift.keeper.stopped == "source_changed"


def test_after_its_time_it_sends_nothing() -> None:
    shift = Shift()
    shift.mono += 24 * 3600
    assert shift.keeper.commit(shift.world.draft(shift.job)) is None
    assert shift.world.native.sent == [] and shift.keeper.stopped == "lease_over"


def test_an_uncertain_write_is_not_handed_back_and_waits_for_a_named_release() -> None:
    shift = Shift()

    def lost(meeting_id: str) -> None:
        shift.world.native.unreadable = True

    shift.world.native.before_store = lost
    assert shift.keeper.commit(shift.world.draft(shift.job)) is CommitOutcome.UNCERTAIN
    assert shift.row.state in (JobState.COMMITTING, JobState.UNCERTAIN)
    assert not shift.keeper.go_on() and len(shift.world.native.sent) == 1


def test_a_policy_that_could_outlast_the_lease_is_refused() -> None:
    with pytest.raises(ValueError, match="before its lease"):
        KeeperPolicy(margin=timedelta(0))
    with pytest.raises(ValueError, match="retries"):
        KeeperPolicy(first_retry=timedelta(0))


def test_only_answers_that_the_claim_stands_let_it_go_on() -> None:
    from my_pa.application import prep_worker

    ends = set(RenewalOutcome) - prep_worker._STANDS - {RenewalOutcome.CONFLICT}
    assert {
        RenewalOutcome.NOT_YOUR_CLAIM, RenewalOutcome.EXPIRED, RenewalOutcome.STARTED
    } <= ends  # fmt: skip


def test_a_hand_back_that_was_not_heard_is_said_again() -> None:
    shift = Shift()
    entry = shift.world.source.rows[shift.job.meeting_id]
    shift.world.source.put(replace(entry, status=MeetingStatus.CANCELLED, version=2))
    shift.world.service.tick()
    give_up, shift.line.give_up = shift.line.give_up, _not_heard  # type: ignore[method-assign]
    assert not shift.later(6)
    assert shift.keeper.stopped is not None and not shift.keeper.acknowledged
    shift.line.give_up = give_up  # type: ignore[method-assign]
    assert not shift.later(1)
    assert shift.keeper.acknowledged and shift.row.stopping is None


def _not_heard(job_id: str, claim_token: str) -> bool:
    raise ConnectionError
