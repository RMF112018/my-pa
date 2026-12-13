"""The per-pass refresh budget planner (SCI-R051, SCI-R055).

`plan_refresh` turns an `Invalidation` into a deterministic plan: which stale
roots to refresh this pass (in dependency order, upstream first) and which to
record deferred, each with an explicit reason.

**Priority.** A root's effective rank is its severity rank (critical 0 .. low
3) minus the number of passes it has already been deferred. Ties break by
`stale_since` (older first), then depth, then root ID. An upstream needs no
rank of its own to serve its dependent: selection takes it with the
dependent. Because every deferral lowers the rank by one and a newly stale
root starts at rank 0 or more, an aged deferral eventually outranks every new
arrival: no starvation.

**Selection.** Candidates are taken strictly in priority order. Taking a root
takes its not-yet-taken stale upstream with it (a refresh never reads a stale
input). The first unit that does not fit the remaining budget ends selection:
nothing behind it jumps the queue, so a large root is never starved by small
ones. A unit larger than a *whole* pass budget can never run and is recorded
`oversized_for_budget` instead of blocking the queue.

**Deferral.** Every stale root not taken is recorded `deferred_by_budget` (or
`oversized_for_budget`); every refused root is recorded with its refusal reason.
Each record counts one more deferral; the next pass carries the records back
into `invalidate`.

Pure: no I/O.
"""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass

from my_pa.domain.sci_incremental.invalidation import Deferral, Invalidation, StaleRoot
from my_pa.domain.sci_incremental.vocabulary import (
    MAX_PASS_INPUTS,
    MAX_PASS_ROOTS,
    SEVERITY_RANK,
    DeferralReason,
    RefusalReason,
    Severity,
)
from my_pa.domain.sci_situations.vocabulary import (
    InvalidSciValueError,
    positive_int,
    require_member,
)

__all__ = [
    "PassBudget",
    "PlannedRefresh",
    "RefreshPlan",
    "plan_refresh",
]

_REFUSAL_DEFERRAL = {
    RefusalReason.DEPENDENCY_CYCLE: DeferralReason.DEPENDENCY_CYCLE,
    RefusalReason.DEPTH_EXCEEDED: DeferralReason.DEPTH_EXCEEDED,
    RefusalReason.UPSTREAM_REFUSED: DeferralReason.UPSTREAM_REFUSED,
}

type _Key = tuple[int, int, int, str]


@dataclass(frozen=True, slots=True)
class PassBudget:
    """At most `max_roots` refreshed roots and `max_inputs` fenced inputs per pass."""

    max_roots: int
    max_inputs: int

    def __post_init__(self) -> None:
        positive_int(self.max_roots, "max_roots")
        positive_int(self.max_inputs, "max_inputs")
        if self.max_roots > MAX_PASS_ROOTS or self.max_inputs > MAX_PASS_INPUTS:
            raise InvalidSciValueError("a pass budget is bounded")


@dataclass(frozen=True, slots=True)
class PlannedRefresh:
    situation_root_id: str
    revision_no: int
    severity: Severity
    input_count: int
    stale_since: int


@dataclass(frozen=True, slots=True)
class RefreshPlan:
    """`refresh` is in dependency order (upstream first); `deferred` is sorted by root."""

    refresh: tuple[PlannedRefresh, ...]
    deferred: tuple[Deferral, ...]
    roots_used: int
    inputs_used: int


def _topological(
    nodes: set[str], via: Mapping[str, tuple[str, ...]], key: dict[str, _Key]
) -> list[str]:
    """Upstream-first order of `nodes`, ties by priority key; refuse a cycle."""
    pending = {node: {up for up in via[node] if up in nodes} for node in nodes}
    below: dict[str, list[str]] = {}
    for node, ups in pending.items():
        for up in ups:
            below.setdefault(up, []).append(node)
    ready = [(key[node], node) for node, ups in pending.items() if not ups]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        _, node = heapq.heappop(ready)
        order.append(node)
        for nxt in below.get(node, []):
            pending[nxt].discard(node)
            if not pending[nxt]:
                heapq.heappush(ready, (key[nxt], nxt))
    if len(order) != len(nodes):
        raise InvalidSciValueError("the stale set is not acyclic")
    return order


def _ancestors(root: str, via: Mapping[str, tuple[str, ...]]) -> set[str]:
    seen: set[str] = set()
    pending = [root]
    while pending:
        for up in via[pending.pop()]:
            if up not in seen:
                seen.add(up)
                pending.append(up)
    return seen


def plan_refresh(
    invalidation: Invalidation,
    severities: Mapping[str, Severity],
    budget: PassBudget,
) -> RefreshPlan:
    """The deterministic refresh plan for one pass."""
    if type(invalidation) is not Invalidation or type(budget) is not PassBudget:
        raise InvalidSciValueError("plan_refresh needs an Invalidation and a PassBudget")
    stale: dict[str, StaleRoot] = {item.situation_root_id: item for item in invalidation.stale}
    for root in [*stale, *(item.situation_root_id for item in invalidation.refused)]:
        if root not in severities:
            raise InvalidSciValueError("every stale or refused root needs a severity")
        require_member(Severity, severities[root], "severity")
    via = {root: item.via for root, item in stale.items()}
    if any(up not in stale for ups in via.values() for up in ups):
        raise InvalidSciValueError("a stale root's upstream must itself be stale")

    key: dict[str, _Key] = {
        root: (
            SEVERITY_RANK[severities[root]] - item.carried_deferrals,
            item.stale_since,
            item.depth,
            root,
        )
        for root, item in stale.items()
    }
    # Refuse a hand-built stale set that is not acyclic before selecting.
    _topological(set(stale), via, key)

    taken: set[str] = set()
    too_large: set[str] = set()
    roots_used = 0
    inputs_used = 0
    exhausted = False
    for root in sorted(stale, key=key.__getitem__):
        if root in taken:
            continue
        whole = _ancestors(root, via) | {root}
        whole_inputs = sum(stale[node].input_count for node in whole)
        if len(whole) > budget.max_roots or whole_inputs > budget.max_inputs:
            too_large.add(root)
            continue
        if exhausted:
            continue
        unit = whole - taken
        unit_inputs = sum(stale[node].input_count for node in unit)
        if (
            roots_used + len(unit) > budget.max_roots
            or inputs_used + unit_inputs > budget.max_inputs
        ):
            exhausted = True
            continue
        taken |= unit
        roots_used += len(unit)
        inputs_used += unit_inputs

    refresh = tuple(
        PlannedRefresh(
            situation_root_id=root,
            revision_no=stale[root].revision_no,
            severity=severities[root],
            input_count=stale[root].input_count,
            stale_since=stale[root].stale_since,
        )
        for root in _topological(taken, via, key)
    )
    deferred = [
        Deferral(
            situation_root_id=root,
            revision_no=item.revision_no,
            reason=DeferralReason.OVERSIZED_FOR_BUDGET
            if root in too_large
            else DeferralReason.DEFERRED_BY_BUDGET,
            stale_since=item.stale_since,
            deferrals=item.carried_deferrals + 1,
        )
        for root, item in stale.items()
        if root not in taken
    ]
    deferred.extend(
        Deferral(
            situation_root_id=item.situation_root_id,
            revision_no=item.revision_no,
            reason=_REFUSAL_DEFERRAL[item.reason],
            stale_since=item.stale_since,
            deferrals=item.carried_deferrals + 1,
        )
        for item in invalidation.refused
    )
    return RefreshPlan(
        refresh=refresh,
        deferred=tuple(sorted(deferred, key=lambda item: item.situation_root_id)),
        roots_used=roots_used,
        inputs_used=inputs_used,
    )
