"""SCI-WP06 slice 2: personal workload and decision coordination (SCI-T041).

Oracles are hand-derived in the comments. Day indices and minutes are
synthetic; start day is 100.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

import pytest

from my_pa.domain.sci.receipt import CalculationStatus, InputRef
from my_pa.domain.sci_portfolio.receipt import PortfolioRefusalReason
from my_pa.domain.sci_portfolio.workload import (
    CapacityStep,
    Decision,
    DeferralConsequence,
    ShortfallWindow,
    WorkloadRequest,
    WorkloadResult,
    plan_workload,
)

START: Final = 100


def decision(ref: str, project: str, due: int, effort: int, *depends_on: str) -> Decision:
    return Decision(ref, project, due, effort, depends_on, InputRef("synthetic_fixture", ref, "v1"))


# a (p1, due 100, 60) <- b (p2, due 101, 120); c (p1, due 103, 60); d (p2, due 101, 30).
DECISIONS: Final = (
    decision("a", "p1", 100, 60),
    decision("b", "p2", 101, 120, "a"),
    decision("c", "p1", 103, 60),
    decision("d", "p2", 101, 30),
)
CAPACITY: Final = {100: 120, 101: 120, 102: 0, 103: 120}


def plan(
    decisions: tuple[Decision, ...] = DECISIONS, capacity: Mapping[int, int] = CAPACITY
) -> WorkloadResult:
    receipt = plan_workload(WorkloadRequest(decisions, capacity, START, 9_999))
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert receipt.result is not None
    return receipt.result


def rows(result: WorkloadResult) -> dict[str, tuple[int, int | None, int | None, bool, int]]:
    return {
        item.ref: (
            item.position,
            item.start_day,
            item.finish_day,
            item.on_time,
            item.overrun_minutes,
        )
        for item in result.schedule
    }


def test_feasible_plan_is_edf_in_dependency_order() -> None:
    # Order a(100), b(101,b), d(101,d), c(103). Day 100: a 60, b 60.
    # Day 101: b 60, d 30, c 30. Day 102 has no capacity. Day 103: c 30.
    result = plan()
    assert rows(result) == {
        "a": (1, 100, 100, True, 0),
        "b": (2, 100, 101, True, 0),
        "c": (4, 101, 103, True, 0),
        "d": (3, 101, 101, True, 0),
    }
    assert result.feasible and result.shortfalls == () and result.relaxation == ()
    assert result.late == () and result.unfinished == () and result.overdue == ()


def test_a_prerequisite_inherits_its_dependents_deadline() -> None:
    # q (due 100) waits on p (due 105). p's effective deadline is 100, so p runs
    # before r (due 101); plain EDF on own deadlines would do r first and make q late.
    result = plan(
        (
            decision("p", "p1", 105, 60),
            decision("q", "p2", 100, 60, "p"),
            decision("r", "p3", 101, 60),
        ),
        {100: 120, 101: 120},
    )
    effective = {item.ref: item.effective_due_day for item in result.schedule}
    assert effective == {"p": 100, "q": 100, "r": 101}
    assert rows(result) == {
        "p": (1, 100, 100, True, 0),
        "q": (2, 100, 100, True, 0),
        "r": (3, 101, 101, True, 0),
    }


def test_deferral_consequences_name_only_the_newly_late() -> None:
    # Defer a: order d, c, a, b. Day 100: d 30, c 60, a 30; day 101: a 30
    # (a late), b 90; day 103: b 30 (b late). Defer c: nothing moves late.
    # Defer d: d finishes day 103 (late itself), nothing else. Defer b: b late.
    result = plan()
    assert result.deferrals == (
        DeferralConsequence("a", True, ("b",)),
        DeferralConsequence("b", True, ()),
        DeferralConsequence("c", False, ()),
        DeferralConsequence("d", True, ()),
    )


def test_overload_reports_the_overrun_conflict_and_minimal_relaxation() -> None:
    # Day 101 cut to 60: supply through 101 is 180 against a+b+d = 210 -> 30 short.
    # Day 100: a 60, b 60; day 101: b 60; d waits to day 103 (2 days late, all 30
    # minutes overrun); c day 103 on time.
    result = plan(capacity={100: 120, 101: 60, 102: 0, 103: 120})
    assert not result.feasible
    assert result.late == ("d",)
    schedule = {item.ref: item for item in result.schedule}
    assert (schedule["d"].finish_day, schedule["d"].late_days) == (103, 2)
    assert schedule["d"].overrun_minutes == 30
    assert result.shortfalls == (
        ShortfallWindow(101, 210, 180, 30, ("a", "b", "d"), ("p1", "p2"), True),
    )
    assert result.relaxation == (CapacityStep(101, 30),)
    assert result.relaxation_total_minutes == 30
    assert result.canonical()["overload"] is True


def test_mechanism_adding_the_relaxation_resolves_the_overrun() -> None:
    # F005 positive mechanism: +30 minutes on or before day 101 makes it feasible.
    short = {100: 120, 101: 60, 102: 0, 103: 120}
    assert not plan(capacity=short).feasible
    for day in (100, 101):
        relaxed = dict(short)
        relaxed[day] += 30
        result = plan(capacity=relaxed)
        assert result.feasible and result.late == ()
    # 29 extra minutes are not enough: the relaxation is minimal.
    assert not plan(capacity={100: 120, 101: 89, 102: 0, 103: 120}).feasible


def test_relaxation_steps_follow_the_running_maximum_of_shortfalls() -> None:
    # x due 101 needs 150 vs 120 -> 30 short; by 103 demand 170 vs 120 -> 50 short.
    decisions = (decision("x", "p1", 101, 150), decision("y", "p2", 103, 20))
    capacity = {100: 60, 101: 60, 102: 0, 103: 0}
    result = plan(decisions, capacity)
    assert [w.short_minutes for w in result.shortfalls] == [30, 50]
    assert result.relaxation == (CapacityStep(101, 30), CapacityStep(103, 20))
    assert result.relaxation_total_minutes == 50
    relaxed = {100: 60, 101: 90, 102: 0, 103: 20}
    assert plan(decisions, relaxed).feasible


def test_zero_capacity_leaves_everything_unfinished_and_short() -> None:
    result = plan((decision("z", "p1", 100, 60),), {})
    (row,) = result.schedule
    assert (row.start_day, row.finish_day, row.late_days, row.overrun_minutes) == (
        None,
        None,
        None,
        60,
    )
    assert result.unfinished == ("z",) and result.late == ("z",)
    assert result.relaxation == (CapacityStep(100, 60),)
    explicit_zero = plan((decision("z", "p1", 100, 60),), {100: 0, 101: 0})
    assert explicit_zero.relaxation == (CapacityStep(100, 60),)


def test_partial_overrun_counts_minutes_not_done_by_the_due_day() -> None:
    result = plan((decision("w", "p1", 100, 180),), {100: 120, 101: 120})
    (row,) = result.schedule
    assert (row.finish_day, row.late_days, row.overrun_minutes) == (101, 1, 60)


def test_an_overdue_decision_is_not_feasible_and_not_fixed_by_capacity() -> None:
    result = plan((decision("o", "p1", 99, 60),), {100: 120})
    (row,) = result.schedule
    assert row.overdue and not row.on_time and row.late_days == 1
    assert result.overdue == ("o",) and not result.feasible
    assert result.shortfalls == ()


def test_dependency_cycle_is_refused_not_looped() -> None:
    receipt = plan_workload(
        WorkloadRequest(
            (
                decision("a", "p1", 100, 10, "b"),
                decision("b", "p1", 100, 10, "a"),
                decision("c", "p1", 100, 10, "a"),
                decision("s", "p2", 100, 10, "s"),
                decision("free", "p2", 100, 10),
            ),
            CAPACITY,
            START,
            9_999,
        )
    )
    assert receipt.result is None and receipt.refusal is not None
    assert receipt.refusal.reason is PortfolioRefusalReason.DEPENDENCY_CYCLE
    assert receipt.refusal.detail == ("a", "b", "s")
    assert receipt.status is CalculationStatus.NOT_REPORTABLE


def test_dangling_dependency_is_refused() -> None:
    receipt = plan_workload(
        WorkloadRequest((decision("a", "p1", 100, 10, "zz"),), CAPACITY, START, 9_999)
    )
    assert receipt.refusal is not None
    assert receipt.refusal.reason is PortfolioRefusalReason.DANGLING_DEPENDENCY
    assert receipt.refusal.detail == ("a -> zz",)
    assert receipt.status is CalculationStatus.UNSUPPORTED


def test_empty_input_is_refused() -> None:
    receipt = plan_workload(WorkloadRequest((), CAPACITY, START, 9_999))
    assert receipt.refusal is not None and receipt.result is None
    assert receipt.refusal.reason is PortfolioRefusalReason.EMPTY_INPUT


def test_reordering_gives_an_identical_digest() -> None:
    forward = plan_workload(WorkloadRequest(DECISIONS, CAPACITY, START, 9_999))
    shuffled = (
        DECISIONS[3],
        DECISIONS[1],
        DECISIONS[0],
        DECISIONS[2],
    )
    reversed_capacity = dict(reversed(list(CAPACITY.items())))
    backward = plan_workload(WorkloadRequest(shuffled, reversed_capacity, START, 9_999))
    assert forward.digest == backward.digest
    assert forward.canonical() == backward.canonical()
    changed = plan_workload(WorkloadRequest(DECISIONS, {**CAPACITY, 104: 1}, START, 9_999))
    assert changed.digest != forward.digest


def test_ties_break_by_own_deadline_then_ref() -> None:
    result = plan((decision("m2", "p1", 101, 10), decision("m1", "p2", 101, 10)), {100: 120})
    assert {item.ref: item.position for item in result.schedule} == {"m1": 1, "m2": 2}


@pytest.mark.parametrize(
    "build",
    [
        lambda: decision("a", "p1", 100, 0),
        lambda: decision("a", "p1", 100, -5),
        lambda: Decision("a", "p1", 100, 10, ["b"]),  # type: ignore[arg-type]
        lambda: Decision("a", "p1", "100", 10),  # type: ignore[arg-type]
        lambda: WorkloadRequest((DECISIONS[0], DECISIONS[0]), CAPACITY, START, 0),
        lambda: WorkloadRequest(DECISIONS, {99: 60}, START, 0),
        lambda: WorkloadRequest(DECISIONS, {100: 1441}, START, 0),
        lambda: WorkloadRequest(DECISIONS, {100: -1}, START, 0),
        lambda: WorkloadRequest(DECISIONS, {START + 3660: 60}, START, 0),
    ],
)
def test_malformed_inputs_fail_closed(build: object) -> None:
    with pytest.raises(ValueError):
        build()  # type: ignore[operator]


def _naive_all_on_time(order: tuple[Decision, ...], capacity: Mapping[int, int]) -> bool:
    """Independent restatement: fill a flat list of capacity minutes in order."""
    slots = [day for day in sorted(capacity) for _ in range(capacity[day])]
    cursor = 0
    for item in order:
        cursor += item.effort_minutes
        if cursor > len(slots) or slots[cursor - 1] > item.due_day:
            return False
    return True


def test_feasibility_matches_a_brute_force_over_every_dependency_order() -> None:
    # 81 synthetic instances: dues from {100, 101, 102} for four decisions,
    # with b waiting on a. The plan is feasible exactly when some dependency
    # respecting order (of 24 permutations) finishes everything on time.
    from itertools import permutations, product

    capacity = {100: 50, 101: 50, 102: 50}
    for dues in product((100, 101, 102), repeat=4):
        decisions = (
            decision("a", "p1", dues[0], 40),
            decision("b", "p2", dues[1], 30, "a"),
            decision("c", "p1", dues[2], 20),
            decision("d", "p2", dues[3], 40),
        )
        possible = any(
            _naive_all_on_time(order, capacity)
            for order in permutations(decisions)
            if [item.ref for item in order].index("a") < [item.ref for item in order].index("b")
        )
        result = plan(decisions, capacity)
        assert result.feasible is possible, dues
        assert (result.shortfalls == ()) is possible, dues
        assert (result.late == ()) is possible, dues


def test_an_already_late_decision_is_never_reported_as_newly_late() -> None:
    # Overload fixture: d is late in the plan itself. Defer c: order a, b, d, c is
    # unchanged, d stays late, so nothing is newly late. Defer a: order d, c, a, b
    # -> d on time, a late, b late (finishes day 103).
    result = plan(capacity={100: 120, 101: 60, 102: 0, 103: 120})
    assert result.deferrals == (
        DeferralConsequence("a", True, ("b",)),
        DeferralConsequence("b", True, ()),
        DeferralConsequence("c", False, ()),
        DeferralConsequence("d", True, ()),
    )
