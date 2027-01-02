"""MPI-DDEP 08: who is woken for a research request, when, and when to stop."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from my_pa.application.joint_research import LANES, MEETING_PIPELINE
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    MEETINGS_ONLY,
    SUBJECTS,
    SYNTHESIS,
    Act,
    ActKind,
    ExchangePolicy,
    OpenRequest,
    Role,
    Wake,
    again,
    free_from,
    lane,
    may_wake,
    plan,
    room,
    taken,
)

MINUTE = timedelta(minutes=1)
#: Tuesday 19 January 2027, 10:00 in New York.
NOW = datetime(2027, 1, 19, 15, 0, tzinfo=UTC)
POLICY = ExchangePolicy()
SIX = tuple(role for role in Role if role is not Role.SYNTHESIS)
TWO = (Role.DOCUMENTS, Role.MEETINGS)


def request(name: str = "req_1", roles: tuple[Role, ...] = TWO, **files: datetime) -> OpenRequest:
    return OpenRequest(name, roles, NOW, NOW + 40 * MINUTE, NOW + 60 * MINUTE, files)


def having(one: OpenRequest, *names: tuple[str, datetime]) -> OpenRequest:
    return replace(one, files={**one.files, **dict(names)})


def wake(
    role: Role, minutes: float, *, attempt: int = 1, counts: bool = True, of: str = "req_1"
) -> Wake:
    return Wake(of, role, attempt, NOW + minutes * MINUTE, counts)


def acts(
    one: OpenRequest, minutes: float, *wakes: Wake
) -> list[tuple[ActKind, Role | None, int, str]]:
    return [
        (a.kind, a.role, a.attempt, a.reason)
        for a in plan([one], wakes, POLICY, NOW + minutes * MINUTE)
    ]


def test_the_researchers_are_the_six_lanes_and_each_role_has_its_own_subject() -> None:
    assert tuple(role.value for role in SIX) == LANES
    assert SUBJECTS.keys() == set(Role)
    assert MEETINGS_ONLY == MEETING_PIPELINE
    assert len(set(SUBJECTS.values())) == len(Role)


def test_only_the_roles_that_are_asked_for_are_woken() -> None:
    assert acts(request(), 0) == [(ActKind.WAKE, role, 1, "") for role in TWO]


def test_a_wake_is_repeated_only_to_the_role_that_did_not_take_the_work() -> None:
    sent = [wake(role, 0) for role in TWO]
    one = having(request(), (taken(Role.DOCUMENTS, 1), NOW + MINUTE))
    assert acts(one, 4.9, *sent) == []
    assert acts(one, 5, *sent) == [(ActKind.WAKE, Role.MEETINGS, 1, "")]


def test_three_wakes_that_nobody_answers_are_told_and_no_fourth_is_sent() -> None:
    one = having(request(roles=(Role.DOCUMENTS,)))
    sent = [wake(Role.DOCUMENTS, n) for n in (0, 5, 10)]
    assert acts(one, 14, *sent) == []
    assert acts(one, 15, *sent) == [(ActKind.TELL, Role.DOCUMENTS, 1, "not_taken")]


def test_a_wake_that_certainly_did_not_go_out_is_not_counted_but_waits_as_long() -> None:
    one = request(roles=(Role.DOCUMENTS,))
    sent = [wake(Role.DOCUMENTS, n, counts=False) for n in (0, 5, 10, 15)]
    assert acts(one, 19, *sent) == []
    again = (ActKind.WAKE, Role.DOCUMENTS, 1, "")
    # It goes on trying, and from the third on somebody is told that nothing goes out.
    assert acts(one, 20, *sent) == [again, (ActKind.TELL, Role.DOCUMENTS, 1, "mail_not_sent")]
    assert acts(one, 10, *sent[:2]) == [again]


def test_an_attempt_that_broke_off_gets_one_more_and_only_while_there_is_time() -> None:
    one = having(request(roles=(Role.DOCUMENTS,)), (taken(Role.DOCUMENTS, 1), NOW))
    assert acts(one, 19) == []
    assert acts(one, 20) == [(ActKind.AGAIN, Role.DOCUMENTS, 2, "")]
    assert acts(one, 30) == [(ActKind.AGAIN, Role.DOCUMENTS, 2, "")]
    assert acts(one, 31) == [(ActKind.TELL, Role.DOCUMENTS, 1, "not_finished")]
    second = having(one, (again(Role.DOCUMENTS, 2), NOW + 20 * MINUTE))
    assert acts(second, 20, wake(Role.DOCUMENTS, 0)) == [(ActKind.WAKE, Role.DOCUMENTS, 2, "")]
    begun = having(second, (taken(Role.DOCUMENTS, 2), NOW + 10 * MINUTE))
    assert acts(begun, 30) == [(ActKind.TELL, Role.DOCUMENTS, 2, "not_finished")]


def test_the_synthesizer_is_woken_when_every_lane_is_there() -> None:
    one = having(request(), (lane(Role.DOCUMENTS), NOW + 9 * MINUTE))
    sent = [wake(role, 0) for role in TWO]
    assert (ActKind.WAKE, Role.SYNTHESIS, 1, "") not in acts(one, 10, *sent)
    full = having(one, (lane(Role.MEETINGS), NOW + 10 * MINUTE))
    assert acts(full, 10, *sent) == [(ActKind.WAKE, Role.SYNTHESIS, 1, "")]


def test_a_lane_that_does_not_come_holds_the_synthesis_only_until_its_time() -> None:
    one = having(request(), (lane(Role.DOCUMENTS), NOW + 9 * MINUTE),
                 (taken(Role.MEETINGS, 1), NOW + 35 * MINUTE))  # fmt: skip
    assert acts(one, 39) == []
    assert acts(one, 40) == [(ActKind.WAKE, Role.SYNTHESIS, 1, "")]


def test_when_a_lane_is_missing_the_synthesizer_has_the_time_after_it() -> None:
    one = having(request(), (lane(Role.DOCUMENTS), NOW + 9 * MINUTE),
                 (taken(Role.SYNTHESIS, 1), NOW + 40 * MINUTE))  # fmt: skip
    assert acts(one, 49) == []
    assert acts(one, 50) == [(ActKind.AGAIN, Role.SYNTHESIS, 2, "")]


def test_a_second_attempt_has_wakes_of_its_own() -> None:
    one = having(request(roles=(Role.DOCUMENTS,)), (taken(Role.DOCUMENTS, 1), NOW + 11 * MINUTE),
                 (again(Role.DOCUMENTS, 2), NOW + 31 * MINUTE))  # fmt: skip
    sent = [wake(Role.DOCUMENTS, n) for n in (0, 5, 10)]
    assert acts(one, 31, *sent) == [(ActKind.WAKE, Role.DOCUMENTS, 2, "")]
    assert acts(one, 35, *sent, wake(Role.DOCUMENTS, 31, attempt=2)) == []


def test_without_any_lane_there_is_nothing_to_synthesize() -> None:
    assert acts(request(), 40) == [(ActKind.CLOSE, None, 0, "no_research")]


@pytest.mark.parametrize("there", [(), (SYNTHESIS,), (BRIEF,)])
def test_a_request_is_closed_when_its_time_is_over(there: tuple[str, ...]) -> None:
    one = having(request(), *((name, NOW + 50 * MINUTE) for name in there))
    assert acts(one, 60) == [(ActKind.CLOSE, None, 0, "late")]


def test_it_is_collected_only_with_the_synthesis_and_the_brief() -> None:
    lanes = having(request(), *((lane(role), NOW + 9 * MINUTE) for role in TWO),
                   (taken(Role.SYNTHESIS, 1), NOW + 10 * MINUTE),
                   (SYNTHESIS, NOW + 20 * MINUTE))  # fmt: skip
    assert acts(lanes, 21) == []
    assert acts(having(lanes, (BRIEF, NOW + 21 * MINUTE)), 21) == [(ActKind.COLLECT, None, 0, "")]


@pytest.mark.parametrize(
    ("local", "done", "why"),
    [
        (datetime(2027, 1, 16, 15, 0, tzinfo=UTC), False, "closed_day"),  # Saturday
        (datetime(2027, 1, 17, 15, 0, tzinfo=UTC), True, "closed_day"),  # Sunday
        (datetime(2027, 1, 18, 15, 0, tzinfo=UTC), False, "closed_day"),  # a federal holiday
        (datetime(2027, 1, 11, 2, 59, tzinfo=UTC), False, "closed_day"),  # Sunday, 9:59 p.m.
        (datetime(2027, 1, 11, 3, 0, tzinfo=UTC), False, None),  # Sunday, 10 p.m.
        (datetime(2027, 1, 18, 3, 0, tzinfo=UTC), False, "closed_day"),  # before a closed Monday
        (datetime(2027, 1, 19, 7, 59, tzinfo=UTC), False, None),
        (datetime(2027, 1, 19, 8, 0, tzinfo=UTC), False, "daily_briefing"),
        (datetime(2027, 1, 19, 8, 0, tzinfo=UTC), True, None),
        (datetime(2027, 1, 19, 11, 44, tzinfo=UTC), False, "daily_briefing"),
        (datetime(2027, 1, 19, 11, 45, tzinfo=UTC), False, None),
    ],
)
def test_nobody_is_woken_on_a_closed_day_or_during_the_daily_briefing(
    local: datetime, done: bool, why: str | None
) -> None:
    assert may_wake(local, POLICY, done) == why
    one = OpenRequest("req_1", TWO, local, local + 40 * MINUTE, local + 60 * MINUTE, {})
    found = plan([one], [], POLICY, local, daily_done=done)
    assert len(found) == (2 if why is None else 0)


def test_the_hour_has_a_limit_over_all_requests_and_the_urgent_one_goes_first() -> None:
    later = replace(request("req_a", SIX), lanes_due=NOW + 45 * MINUTE)
    urgent = request("req_b", SIX)
    before = [wake(Role.DOCUMENTS, -30, of="req_0") for _ in range(14)]
    found = plan([later, urgent], before, POLICY, NOW)
    assert [a.request_id for a in found] == ["req_b"] * 6 + ["req_a"] * 2
    assert (
        room([*before, *(Wake(a.request_id, Role.MEETINGS, 1, NOW) for a in found)], NOW, POLICY)
        == 0
    )


def test_a_wake_leaves_the_count_after_an_hour_and_one_that_did_not_go_out_is_never_in_it() -> None:
    old = [wake(Role.DOCUMENTS, -60) for _ in range(22)]
    assert room(old, NOW - timedelta(seconds=1), POLICY) == 0
    assert room(old, NOW, POLICY) == 22
    assert room([wake(Role.DOCUMENTS, 0, counts=False)] * 40, NOW, POLICY) == 22


def test_the_hour_before_the_daily_briefing_leaves_room_for_it() -> None:
    two = datetime(2027, 1, 19, 7, 0, tzinfo=UTC)
    assert room([], two - MINUTE, POLICY) == 22
    assert room([], two, POLICY) == 14
    assert room([], two + 59 * MINUTE, POLICY) == 14
    assert room([], datetime(2027, 1, 20, 4, 30, tzinfo=UTC), POLICY) == 22  # 23:30


def test_a_full_hour_holds_back_wakes_and_nothing_else() -> None:
    full = [wake(Role.DOCUMENTS, -1, of="req_0")] * 22
    broke = having(request(roles=(Role.DOCUMENTS,)), (taken(Role.DOCUMENTS, 1), NOW - 25 * MINUTE))
    assert plan([broke], full, POLICY, NOW) == (Act(ActKind.AGAIN, "req_1", Role.DOCUMENTS, 2),)
    assert plan([request()], full, POLICY, NOW) == ()


@pytest.mark.parametrize("roles", [(), (Role.SYNTHESIS,), (Role.MEETINGS, Role.MEETINGS)])
def test_a_request_asks_for_researchers_each_once(roles: tuple[Role, ...]) -> None:
    with pytest.raises(ValueError, match="researchers"):
        request(roles=roles)


def test_a_request_keeps_the_order_of_its_times() -> None:
    with pytest.raises(ValueError, match="before"):
        replace(request(), lanes_due=NOW)
    with pytest.raises(ValueError, match="before"):
        replace(request(), synthesis_due=NOW + 40 * MINUTE)


@pytest.mark.parametrize(
    ("at", "work", "slack", "free"),
    [
        ((1, 45), 60, 15, None),  # its last wake is due before 3:00
        ((1, 46), 60, 15, (6, 30)),
        ((4, 0), 60, 15, (6, 30)),  # asked then, and woken at 6:45
        ((6, 29), 60, 15, (6, 30)),
        ((6, 30), 60, 15, None),
        ((6, 10), 20, 5, (6, 40)),  # an update
        ((2, 35), 20, 5, None),
        ((22, 0), 60, 15, None),
    ],
)
def test_work_does_not_begin_while_its_roles_belong_to_the_daily_briefing(
    at: tuple[int, int], work: int, slack: int, free: tuple[int, int] | None
) -> None:
    def moment(of: tuple[int, int]) -> datetime:
        return datetime(2027, 1, 12, *of, tzinfo=POLICY.zone).astimezone(UTC)

    spans = (timedelta(minutes=work), timedelta(minutes=slack), POLICY)
    assert free_from(moment(at), *spans, lambda: False) == moment(free or at)
    assert free_from(moment(at), *spans, lambda: True) == moment(at)
