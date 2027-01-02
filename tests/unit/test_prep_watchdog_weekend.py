"""The watchdog reports no missing notebook for a Meeting on a weekend: none is sent then."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from my_pa.application.prep_watchdog import WatchedMeeting, judge
from my_pa.bootstrap.prep_watch import _watched_from
from my_pa.domain.meeting.prep_alert import AlertKind
from my_pa.domain.meeting.prep_dispatch import JobState, PrepDispatchPolicy
from tests.unit.test_prep_dispatch import World, et, meeting


@pytest.mark.parametrize(
    ("day", "told"),
    [(15, True), (16, False), (17, False), (18, True)],  # Friday to Monday
)
@pytest.mark.parametrize("minutes", [-30, 5])
def test_a_missing_notebook_is_told_on_working_days_only(
    day: int, told: bool, minutes: int
) -> None:
    start = datetime(2027, 1, day, 14, 0, tzinfo=UTC)
    seen = WatchedMeeting(entry=meeting(1, start), enrolled=True, older_step=False, prepared=False)
    found = judge(seen, PrepDispatchPolicy(), start + timedelta(minutes=minutes))
    assert (AlertKind.MISSING_NOTEBOOK in {one.kind for one in found}) is told


@pytest.mark.parametrize(
    ("start", "ten"),
    [
        (datetime(2027, 1, 11, 13, 15, tzinfo=UTC), datetime(2027, 1, 11, 3, 0, tzinfo=UTC)),
        # The Tuesday after a closed Monday: on the Friday.
        (datetime(2027, 1, 19, 13, 15, tzinfo=UTC), datetime(2027, 1, 16, 3, 0, tzinfo=UTC)),
    ],
)
@pytest.mark.parametrize(("minute", "told"), [(-1, False), (0, True)])
def test_a_missing_job_of_an_early_meeting_is_told_from_the_evening_before_on(
    start: datetime, ten: datetime, minute: int, told: bool
) -> None:
    now = ten + timedelta(minutes=minute)
    seen = WatchedMeeting(entry=meeting(1, start), enrolled=True, older_step=False)
    found = judge(seen, PrepDispatchPolicy(), now)
    assert (AlertKind.NO_JOB in {one.kind for one in found}) is told
    # It is looked at from a day ahead on, and here from that evening.
    day_ahead = now >= start - timedelta(hours=24)
    assert (now >= _watched_from(start, PrepDispatchPolicy())) is (told or day_ahead)


@pytest.mark.parametrize("refused", [True, False])
def test_a_first_prep_that_can_only_be_late_is_told_before_its_deadline(refused: bool) -> None:
    world = World(et(2027, 1, 11, 4))
    start = et(2027, 1, 11, 10)  # due at 7:00, with an hour of work
    world.source.put(meeting(1, start))
    world.at(et(2027, 1, 11, 4))
    job = world.job(1)

    def missed(at: datetime, state: JobState = JobState.PLANNED) -> bool:
        seen = WatchedMeeting(
            entry=meeting(1, start), enrolled=True, older_step=False,
            jobs=(replace(job, state=state),), late_is_refused=refused,
        )  # fmt: skip
        found = judge(seen, PrepDispatchPolicy(), at)
        return AlertKind.INITIAL_MISSED in {one.kind for one in found}

    assert not missed(et(2027, 1, 11, 5, 59))
    assert missed(et(2027, 1, 11, 6)) is refused
    assert not missed(et(2027, 1, 11, 6), JobState.CLAIMED)  # somebody is at it
    assert missed(et(2027, 1, 11, 7))
