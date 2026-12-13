"""SCI-R041: personal workload and cross-project decision coordination.

Method (`sci-decision-workload-v1`), exact integer arithmetic, deterministic and
independent of input order. One person has open decisions (or commitments),
each with a project, a decide-by day (`due_day`, an integer day index on the
caller's axis; the decision is due by the end of that day), an effort in whole
minutes and the decisions it depends on. Capacity is caller supplied: integer
minutes per day index, from `start_day`; a day not listed has no capacity.

**Schedule.** Work is serial and may split across days. Each decision gets an
effective deadline: the earliest of its own `due_day` and the effective
deadlines of every decision that depends on it, so a prerequisite inherits the
urgency of what waits on it. Decisions are then taken in dependency order,
choosing among the ready ones the earliest effective deadline, then the
earliest own deadline, then the ref (earliest-deadline-first with precedence).
Each decision fills the remaining capacity day by day. For one person with a
common start, this order minimizes the maximum lateness, so when it leaves a
decision late no other order meets every deadline.

**Result.** Per decision: start and finish day (none when the supplied capacity
runs out first), whether it is on time, the days late, and the overrun (minutes
of its effort not done by the end of its `due_day`). A decision whose
effective deadline is before `start_day` is overdue. For each effective
deadline `d` the window demand is the effort of every decision whose effective
deadline (raised to `start_day` when overdue) is at most `d`, and the supply is
the capacity from `start_day` to `d`; a window whose demand exceeds its supply
is a shortfall, naming the decisions and projects that compete for that
capacity (`cross_project` when more than one project does). The plan is
**feasible** exactly when there is no shortfall and nothing is overdue.

**Overload and minimal relaxation.** When there is a shortfall, the relaxation
is the least extra capacity that removes every shortfall: steps "add N minutes
on or before day `d`", where the cumulative extra by each deadline is the
running maximum of the shortfalls up to it. Its total is the largest single
shortfall, and no smaller total can meet every deadline. It cannot make an
overdue decision on time; it only lets it finish on `start_day`.

**Deferral consequences.** For each decision `X`: deferring `X` puts `X` and
everything that depends on it (transitively) after every other decision, in
the same relative order. The consequence lists the decisions that were on time
and become late, and whether `X` itself becomes late; an empty list means `X`
can be deferred without making anything else late.

Refusals carry no schedule: `empty_input`, `dangling_dependency` (a dependency
names no listed decision) and `dependency_cycle` (detected by elimination,
never by walking the cycle; the detail lists the decisions on or between
cycles).
"""

from __future__ import annotations

import heapq
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from my_pa.domain.sci.receipt import CalculationStatus, InputRef
from my_pa.domain.sci_forecast.envelope import AnalysisBasis
from my_pa.domain.sci_portfolio.receipt import (
    PortfolioReceipt,
    PortfolioRefusal,
    PortfolioRefusalReason,
    check_token,
)

__all__ = [
    "MAX_DECISIONS",
    "MAX_HORIZON_DAYS",
    "WORKLOAD_METHOD",
    "WORKLOAD_METHOD_VERSION",
    "CapacityStep",
    "Decision",
    "DeferralConsequence",
    "ScheduledDecision",
    "ShortfallWindow",
    "WorkloadRequest",
    "WorkloadResult",
    "plan_workload",
]

WORKLOAD_METHOD: Final = "sci.decision_workload"
WORKLOAD_METHOD_VERSION: Final = "sci-decision-workload-v1"
SERIAL_WORK: Final = (
    "one person works serially; a decision may split across days; "
    "capacity is caller supplied and a missing day has none"
)
MAX_DECISIONS: Final = 300
MAX_HORIZON_DAYS: Final = 3660
MAX_DAY_MINUTES: Final = 1440
MAX_EFFORT_MINUTES: Final = 1440 * MAX_HORIZON_DAYS


@dataclass(frozen=True, slots=True)
class Decision:
    ref: str
    project: str
    due_day: int
    effort_minutes: int
    depends_on: tuple[str, ...] = ()
    source: InputRef | None = None

    def __post_init__(self) -> None:
        check_token(self.ref, "a decision ref")
        check_token(self.project, "a project id")
        if type(self.due_day) is not int:
            raise ValueError("a due day is an integer day index")
        effort = self.effort_minutes
        if type(effort) is not int or not 1 <= effort <= MAX_EFFORT_MINUTES:
            raise ValueError("an effort is a positive integer number of minutes")
        if not isinstance(self.depends_on, tuple):
            raise ValueError("depends_on is a tuple of refs")
        for ref in self.depends_on:
            check_token(ref, "a dependency ref")
        object.__setattr__(self, "depends_on", tuple(sorted(set(self.depends_on))))


@dataclass(frozen=True, slots=True)
class WorkloadRequest:
    decisions: tuple[Decision, ...]
    capacity: Mapping[int, int]
    start_day: int
    as_of: int
    assumptions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if len(self.decisions) > MAX_DECISIONS:
            raise ValueError(f"at most {MAX_DECISIONS} decisions")
        refs = [item.ref for item in self.decisions]
        if len(set(refs)) != len(refs):
            raise ValueError("decision refs are unique")
        if type(self.start_day) is not int or type(self.as_of) is not int:
            raise ValueError("start_day and as_of are integers")
        for day, minutes in self.capacity.items():
            if type(day) is not int or not 0 <= day - self.start_day < MAX_HORIZON_DAYS:
                raise ValueError("a capacity day is within the horizon from start_day")
            if type(minutes) is not int or not 0 <= minutes <= MAX_DAY_MINUTES:
                raise ValueError("a day's capacity is 0..1440 integer minutes")

    def days(self) -> tuple[int, ...]:
        """Capacity by offset from `start_day` through the last listed day."""
        span = max(self.capacity, default=self.start_day - 1) - self.start_day + 1
        return tuple(self.capacity.get(self.start_day + offset, 0) for offset in range(span))


@dataclass(frozen=True, slots=True)
class ScheduledDecision:
    ref: str
    project: str
    due_day: int
    effective_due_day: int
    effort_minutes: int
    depends_on: tuple[str, ...]
    position: int
    start_day: int | None
    finish_day: int | None
    on_time: bool
    late_days: int | None
    overrun_minutes: int
    overdue: bool

    def canonical(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "project": self.project,
            "due_day": self.due_day,
            "effective_due_day": self.effective_due_day,
            "effort_minutes": self.effort_minutes,
            "depends_on": list(self.depends_on),
            "position": self.position,
            "start_day": self.start_day,
            "finish_day": self.finish_day,
            "on_time": self.on_time,
            "late_days": self.late_days,
            "overrun_minutes": self.overrun_minutes,
            "overdue": self.overdue,
        }


@dataclass(frozen=True, slots=True)
class ShortfallWindow:
    by_day: int
    demand_minutes: int
    supply_minutes: int
    short_minutes: int
    refs: tuple[str, ...]
    projects: tuple[str, ...]
    cross_project: bool

    def canonical(self) -> dict[str, object]:
        return {
            "by_day": self.by_day,
            "demand_minutes": self.demand_minutes,
            "supply_minutes": self.supply_minutes,
            "short_minutes": self.short_minutes,
            "refs": list(self.refs),
            "projects": list(self.projects),
            "cross_project": self.cross_project,
        }


@dataclass(frozen=True, slots=True)
class CapacityStep:
    """Add `minutes` of capacity on or before `by_day`."""

    by_day: int
    minutes: int

    def canonical(self) -> dict[str, object]:
        return {"by_day": self.by_day, "minutes": self.minutes}


@dataclass(frozen=True, slots=True)
class DeferralConsequence:
    defer: str
    deferred_late: bool
    newly_late: tuple[str, ...]

    def canonical(self) -> dict[str, object]:
        return {
            "defer": self.defer,
            "deferred_late": self.deferred_late,
            "newly_late": list(self.newly_late),
        }


@dataclass(frozen=True, slots=True)
class WorkloadResult:
    start_day: int
    capacity: tuple[tuple[int, int], ...]
    schedule: tuple[ScheduledDecision, ...]
    feasible: bool
    overdue: tuple[str, ...]
    late: tuple[str, ...]
    unfinished: tuple[str, ...]
    shortfalls: tuple[ShortfallWindow, ...]
    relaxation: tuple[CapacityStep, ...]
    relaxation_total_minutes: int
    deferrals: tuple[DeferralConsequence, ...]

    def canonical(self) -> dict[str, object]:
        return {
            "method_version": WORKLOAD_METHOD_VERSION,
            "start_day": self.start_day,
            "capacity": [list(item) for item in self.capacity],
            "schedule": [item.canonical() for item in self.schedule],
            "feasible": self.feasible,
            "overload": not self.feasible,
            "overdue": list(self.overdue),
            "late": list(self.late),
            "unfinished": list(self.unfinished),
            "shortfalls": [item.canonical() for item in self.shortfalls],
            "relaxation": [item.canonical() for item in self.relaxation],
            "relaxation_total_minutes": self.relaxation_total_minutes,
            "deferrals": [item.canonical() for item in self.deferrals],
        }


@dataclass(frozen=True, slots=True)
class _Run:
    start: int | None
    finish: int | None
    done_by_due: int


def _cycle_members(
    decisions: Mapping[str, Decision],
    dependents: Mapping[str, Sequence[str]],
    refs: Sequence[str],
) -> list[str]:
    """Refs left after peeling sources and sinks: on a cycle or between cycles."""
    alive = set(refs)
    changed = True
    while changed:
        changed = False
        for ref in sorted(alive):
            preds = [dep for dep in decisions[ref].depends_on if dep in alive]
            succs = [child for child in dependents[ref] if child in alive]
            if not preds or not succs:
                alive.discard(ref)
                changed = True
    return sorted(alive)


def _simulate(order: Sequence[Decision], days: Sequence[int], start_day: int) -> dict[str, _Run]:
    used = [0] * len(days)
    runs: dict[str, _Run] = {}
    index = 0
    for decision in order:
        remaining = decision.effort_minutes
        started: int | None = None
        finished: int | None = None
        done_by_due = 0
        while remaining and index < len(days):
            free = days[index] - used[index]
            if not free:
                index += 1
                continue
            take = min(free, remaining)
            day = start_day + index
            if started is None:
                started = day
            if day <= decision.due_day:
                done_by_due += take
            used[index] += take
            remaining -= take
            if not remaining:
                finished = day
        runs[decision.ref] = _Run(started, finished, done_by_due)
    return runs


def _on_time(decision: Decision, run: _Run) -> bool:
    return run.finish is not None and run.finish <= decision.due_day


def plan_workload(request: WorkloadRequest) -> PortfolioReceipt[WorkloadResult]:
    decisions = {item.ref: item for item in request.decisions}
    inputs = tuple(item.source for item in request.decisions if item.source is not None)

    def refused(refusal: PortfolioRefusal) -> PortfolioReceipt[WorkloadResult]:
        return PortfolioReceipt(
            method=WORKLOAD_METHOD,
            method_version=WORKLOAD_METHOD_VERSION,
            basis=AnalysisBasis.DETERMINISTIC_CONDITIONAL,
            status=refusal.status,
            as_of=request.as_of,
            inputs=inputs,
            assumptions=(),
            refusal=refusal,
            result=None,
        )

    if not decisions:
        return refused(PortfolioRefusal(PortfolioRefusalReason.EMPTY_INPUT, ("no decisions",)))
    refs = sorted(decisions)
    dangling = [
        f"{ref} -> {dep}"
        for ref in refs
        for dep in decisions[ref].depends_on
        if dep not in decisions
    ]
    if dangling:
        return refused(
            PortfolioRefusal(PortfolioRefusalReason.DANGLING_DEPENDENCY, tuple(dangling))
        )
    dependents: dict[str, list[str]] = {ref: [] for ref in refs}
    for ref in refs:
        for dep in decisions[ref].depends_on:
            dependents[dep].append(ref)
    waiting = {ref: len(decisions[ref].depends_on) for ref in refs}
    topo: list[str] = []
    ready = [ref for ref in refs if not waiting[ref]]
    heapq.heapify(ready)
    while ready:
        ref = heapq.heappop(ready)
        topo.append(ref)
        for child in dependents[ref]:
            waiting[child] -= 1
            if not waiting[child]:
                heapq.heappush(ready, child)
    if len(topo) != len(refs):
        placed = set(topo)
        remaining = [ref for ref in refs if ref not in placed]
        return refused(
            PortfolioRefusal(
                PortfolioRefusalReason.DEPENDENCY_CYCLE,
                tuple(_cycle_members(decisions, dependents, remaining)),
            )
        )
    effective: dict[str, int] = {}
    for ref in reversed(topo):
        effective[ref] = min(
            [decisions[ref].due_day, *(effective[child] for child in dependents[ref])]
        )
    waiting = {ref: len(decisions[ref].depends_on) for ref in refs}
    queue = [(effective[ref], decisions[ref].due_day, ref) for ref in refs if not waiting[ref]]
    heapq.heapify(queue)
    order: list[Decision] = []
    while queue:
        _, _, ref = heapq.heappop(queue)
        order.append(decisions[ref])
        for child in dependents[ref]:
            waiting[child] -= 1
            if not waiting[child]:
                heapq.heappush(queue, (effective[child], decisions[child].due_day, child))
    days = request.days()
    start = request.start_day
    runs = _simulate(order, days, start)
    position = {item.ref: index for index, item in enumerate(order, start=1)}
    schedule = []
    for ref in refs:
        decision, run = decisions[ref], runs[ref]
        late_days = None if run.finish is None else max(0, run.finish - decision.due_day)
        schedule.append(
            ScheduledDecision(
                ref=ref,
                project=decision.project,
                due_day=decision.due_day,
                effective_due_day=effective[ref],
                effort_minutes=decision.effort_minutes,
                depends_on=decision.depends_on,
                position=position[ref],
                start_day=run.start,
                finish_day=run.finish,
                on_time=_on_time(decision, run),
                late_days=late_days,
                overrun_minutes=decision.effort_minutes - run.done_by_due,
                overdue=effective[ref] < start,
            )
        )
    clamped = {ref: max(effective[ref], start) for ref in refs}
    shortfalls: list[ShortfallWindow] = []
    for deadline in sorted(set(clamped.values())):
        members = [ref for ref in refs if clamped[ref] <= deadline]
        demand = sum(decisions[ref].effort_minutes for ref in members)
        supply = sum(days[: deadline - start + 1])
        if demand > supply:
            projects = tuple(sorted({decisions[ref].project for ref in members}))
            shortfalls.append(
                ShortfallWindow(
                    by_day=deadline,
                    demand_minutes=demand,
                    supply_minutes=supply,
                    short_minutes=demand - supply,
                    refs=tuple(members),
                    projects=projects,
                    cross_project=len(projects) > 1,
                )
            )
    relaxation: list[CapacityStep] = []
    covered = 0
    for window in shortfalls:
        if window.short_minutes > covered:
            relaxation.append(CapacityStep(window.by_day, window.short_minutes - covered))
            covered = window.short_minutes
    deferrals = []
    for ref in refs:
        moved = {ref}
        for item in order:
            if any(dep in moved for dep in item.depends_on):
                moved.add(item.ref)
        deferred_order = [item for item in order if item.ref not in moved] + [
            item for item in order if item.ref in moved
        ]
        deferred = _simulate(deferred_order, days, start)
        deferrals.append(
            DeferralConsequence(
                defer=ref,
                deferred_late=not _on_time(decisions[ref], deferred[ref]),
                newly_late=tuple(
                    other
                    for other in refs
                    if other != ref
                    and _on_time(decisions[other], runs[other])
                    and not _on_time(decisions[other], deferred[other])
                ),
            )
        )
    overdue = tuple(item.ref for item in schedule if item.overdue)
    return PortfolioReceipt(
        method=WORKLOAD_METHOD,
        method_version=WORKLOAD_METHOD_VERSION,
        basis=AnalysisBasis.DETERMINISTIC_CONDITIONAL,
        status=CalculationStatus.CONDITIONAL,
        as_of=request.as_of,
        inputs=inputs,
        assumptions=(
            SERIAL_WORK,
            *request.assumptions,
            *(
                f"unversioned decision: {item.ref}"
                for item in request.decisions
                if item.source is None
            ),
        ),
        refusal=None,
        result=WorkloadResult(
            start_day=start,
            capacity=tuple(sorted(request.capacity.items())),
            schedule=tuple(schedule),
            feasible=not shortfalls and not overdue,
            overdue=overdue,
            late=tuple(item.ref for item in schedule if not item.on_time),
            unfinished=tuple(item.ref for item in schedule if item.finish_day is None),
            shortfalls=tuple(shortfalls),
            relaxation=tuple(relaxation),
            relaxation_total_minutes=covered,
            deferrals=tuple(deferrals),
        ),
    )
