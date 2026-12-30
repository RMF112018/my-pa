"""The watchdog reports no missing notebook for a Meeting on a weekend: none is sent then."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from my_pa.application.prep_watchdog import WatchedMeeting, judge
from my_pa.domain.meeting.prep_alert import AlertKind
from my_pa.domain.meeting.prep_dispatch import PrepDispatchPolicy
from tests.unit.test_prep_dispatch import meeting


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
