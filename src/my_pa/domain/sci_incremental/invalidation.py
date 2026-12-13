"""Change-driven dependency invalidation of SCI situations (SCI-R050, SCI-R051).

`invalidate` takes the live situation heads (each with the input fence its
revision was derived under), one `ChangeBatch` and the deferrals carried from
earlier passes, and answers:

* **directly stale** roots: a batch event names an input the root's fence holds
  at a *different* version (`1` and `"1"` differ, as in `compare_fence`). This
  is conservative: any differing event stales the root, even when a later
  event in the batch restores the fenced version, so the answer never depends
  on event order inside the batch;
* **transitively stale** roots: B depends on A when B's fence holds a
  `sci_dependency` head naming A (ADR-025 decision 6), or when an explicit
  `merged_into`, `split_from` or `user_confirmed_link` edge says so (decisions
  1 and 2). Inferred relations are not edges. Staleness flows from A to B;
* **refused** roots: a root on a dependency cycle (`dependency_cycle`), further
  than `max_depth` edges from every stale seed (`depth_exceeded`), or downstream
  of a refused root (`upstream_refused`). They are never planned for refresh
  (there is no dependency order to refresh them in) and never served as
  current; the planner records them deferred with their reason;
* **unaffected** heads, **irrelevant** events (`not_fenced`,
  `already_reflected`) and **dropped** carried deferrals (`root_not_live`,
  `already_refreshed`);
* one `EventImpact` per stale-making event: every root the event reaches
  directly or transitively. The watermark rule reads it.

The traversal is breadth-first over a finite visited set and cycles are found
by strongly connected components, so it always terminates. Every output is
sorted, so the result is independent of input order and equal on replay.

Pure: no I/O.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from my_pa.domain.sci_incremental.events import ChangeBatch
from my_pa.domain.sci_incremental.vocabulary import (
    MAX_DEPTH,
    MAX_EDGES,
    MAX_HEADS,
    DeferralReason,
    DependencyBasis,
    DropReason,
    IrrelevanceReason,
    RefusalReason,
)
from my_pa.domain.sci_situations.fence import InputFence, InputKey, Version
from my_pa.domain.sci_situations.records import RevisionRecord, situation_root_id
from my_pa.domain.sci_situations.vocabulary import (
    FenceFamily,
    InvalidSciValueError,
    positive_int,
    require_member,
)

__all__ = [
    "DEFAULT_MAX_DEPTH",
    "EXPLICIT_BASES",
    "Deferral",
    "DependencyEdge",
    "DroppedDeferral",
    "EventImpact",
    "Invalidation",
    "IrrelevantEvent",
    "RefusedRoot",
    "SituationHead",
    "StaleRoot",
    "SupersededInput",
    "invalidate",
]

DEFAULT_MAX_DEPTH: Final = 8
#: The bases a caller may state as an explicit edge. `sci_dependency_token`
#: edges come only from fences.
EXPLICIT_BASES: Final = frozenset(
    {
        DependencyBasis.MERGED_INTO,
        DependencyBasis.SPLIT_FROM,
        DependencyBasis.USER_CONFIRMED_LINK,
    }
)


def _non_negative(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidSciValueError(f"{field} must be an integer of at least 0")
    return value


def _same_version(left: Version, right: Version) -> bool:
    return type(left) is type(right) and left == right


@dataclass(frozen=True, slots=True)
class SituationHead:
    """A root's live head revision with the input fence it was derived under."""

    record: RevisionRecord
    fence: InputFence

    def __post_init__(self) -> None:
        if type(self.record) is not RevisionRecord or type(self.fence) is not InputFence:
            raise InvalidSciValueError("a head is a RevisionRecord with its InputFence")
        if not self.record.is_live:
            raise InvalidSciValueError("only a live head carries a fence to invalidate")
        if self.record.input_fence_digest != self.fence.digest():
            raise InvalidSciValueError("the fence is not the one the revision recorded")

    @property
    def situation_root_id(self) -> str:
        return self.record.situation_root_id

    @property
    def revision_no(self) -> int:
        return self.record.revision_no

    @property
    def input_count(self) -> int:
        return len(self.fence.tokens)


@dataclass(frozen=True, slots=True)
class DependencyEdge:
    """An explicit statement that `dependent_root_id` depends on `upstream_root_id`."""

    dependent_root_id: str
    upstream_root_id: str
    basis: DependencyBasis

    def __post_init__(self) -> None:
        situation_root_id(self.dependent_root_id)
        situation_root_id(self.upstream_root_id)
        require_member(DependencyBasis, self.basis, "basis")
        if self.basis not in EXPLICIT_BASES:
            raise InvalidSciValueError("a sci_dependency edge comes only from a fence")
        if self.dependent_root_id == self.upstream_root_id:
            raise InvalidSciValueError("a root never depends on itself")


@dataclass(frozen=True, slots=True)
class Deferral:
    """A stale root recorded deferred by a pass; the next pass carries it."""

    situation_root_id: str
    revision_no: int
    reason: DeferralReason
    stale_since: int
    deferrals: int

    def __post_init__(self) -> None:
        situation_root_id(self.situation_root_id)
        positive_int(self.revision_no, "revision_no")
        require_member(DeferralReason, self.reason, "reason")
        _non_negative(self.stale_since, "stale_since")
        positive_int(self.deferrals, "deferrals")


@dataclass(frozen=True, slots=True)
class SupersededInput:
    """One fenced input a batch event moved away from the fenced version."""

    family: FenceFamily
    key: str
    fenced_version: Version
    event_sequence: int
    event_version: Version


@dataclass(frozen=True, slots=True)
class StaleRoot:
    """A root to refresh. `depth` 0 is a seed; `via` names its stale upstream roots."""

    situation_root_id: str
    revision_no: int
    depth: int
    stale_since: int
    input_count: int
    superseded: tuple[SupersededInput, ...]
    via: tuple[str, ...]
    carried_deferrals: int


@dataclass(frozen=True, slots=True)
class RefusedRoot:
    """A stale root that cannot be refreshed in dependency order this pass."""

    situation_root_id: str
    revision_no: int
    reason: RefusalReason
    stale_since: int
    carried_deferrals: int


@dataclass(frozen=True, slots=True)
class IrrelevantEvent:
    sequence: int
    reason: IrrelevanceReason


@dataclass(frozen=True, slots=True)
class DroppedDeferral:
    situation_root_id: str
    reason: DropReason


@dataclass(frozen=True, slots=True)
class EventImpact:
    """Every `(root, revision_no)` one event stales, directly or transitively."""

    sequence: int
    roots: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class Invalidation:
    """The sorted answer of one `invalidate` call."""

    batch: ChangeBatch
    max_depth: int
    stale: tuple[StaleRoot, ...]
    refused: tuple[RefusedRoot, ...]
    unaffected: tuple[str, ...]
    irrelevant: tuple[IrrelevantEvent, ...]
    dropped: tuple[DroppedDeferral, ...]
    impacts: tuple[EventImpact, ...]


def _checked_heads(heads: Iterable[SituationHead]) -> dict[str, SituationHead]:
    by_root: dict[str, SituationHead] = {}
    for head in heads:
        if type(head) is not SituationHead:
            raise InvalidSciValueError("heads holds SituationHead values only")
        if head.situation_root_id in by_root:
            raise InvalidSciValueError("a root has one live head")
        by_root[head.situation_root_id] = head
    if len(by_root) > MAX_HEADS:
        raise InvalidSciValueError(f"a pass considers at most {MAX_HEADS} heads")
    return by_root


def _graph(
    by_root: Mapping[str, SituationHead], edges: Iterable[DependencyEdge]
) -> dict[str, frozenset[str]]:
    """`upstream -> dependents`, over live dependents only (others cannot go stale)."""
    collected = tuple(edges)
    if len(collected) > MAX_EDGES:
        raise InvalidSciValueError(f"a pass considers at most {MAX_EDGES} edges")
    dependents: dict[str, set[str]] = {}
    for head in by_root.values():
        for token in head.fence.tokens:
            if token.family is FenceFamily.SCI_DEPENDENCY:
                upstream = situation_root_id(token.key)
                dependents.setdefault(upstream, set()).add(head.situation_root_id)
    for edge in collected:
        if type(edge) is not DependencyEdge:
            raise InvalidSciValueError("edges holds DependencyEdge values only")
        if edge.dependent_root_id in by_root:
            dependents.setdefault(edge.upstream_root_id, set()).add(edge.dependent_root_id)
    return {upstream: frozenset(nodes) for upstream, nodes in dependents.items()}


def _reach(graph: Mapping[str, frozenset[str]], starts: Iterable[str]) -> set[str]:
    seen = set(starts)
    queue = deque(sorted(seen))
    while queue:
        node = queue.popleft()
        for nxt in sorted(graph.get(node, frozenset())):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _depths(graph: Mapping[str, frozenset[str]], seeds: Iterable[str]) -> dict[str, int]:
    """Shortest edge count from any seed (multi-source breadth-first)."""
    depth = dict.fromkeys(seeds, 0)
    queue = deque(sorted(depth))
    while queue:
        node = queue.popleft()
        for nxt in sorted(graph.get(node, frozenset())):
            if nxt not in depth:
                depth[nxt] = depth[node] + 1
                queue.append(nxt)
    return depth


def _stale_since(graph: Mapping[str, frozenset[str]], seeds: Mapping[str, int]) -> dict[str, int]:
    """Per reached root, the earliest `stale_since` of any seed that reaches it.

    Seeds are visited oldest first; a root already assigned was reached by an
    older (or equal) seed, and so were all roots below it.
    """
    since: dict[str, int] = {}
    for seed in sorted(seeds, key=lambda root: (seeds[root], root)):
        if seed in since:
            continue
        value = seeds[seed]
        since[seed] = value
        queue = deque([seed])
        while queue:
            node = queue.popleft()
            for nxt in sorted(graph.get(node, frozenset())):
                if nxt not in since:
                    since[nxt] = value
                    queue.append(nxt)
    return since


def _cyclic(graph: Mapping[str, frozenset[str]], nodes: set[str]) -> set[str]:
    """Members of a dependency cycle within `nodes` (iterative Kosaraju)."""
    order: list[str] = []
    visited: set[str] = set()
    for start in sorted(nodes):
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, iter(sorted(graph.get(start, frozenset()) & nodes)))]
        while stack:
            node, successors = stack[-1]
            nxt = next(successors, None)
            if nxt is None:
                stack.pop()
                order.append(node)
            elif nxt not in visited:
                visited.add(nxt)
                stack.append((nxt, iter(sorted(graph.get(nxt, frozenset()) & nodes))))
    reverse: dict[str, set[str]] = {}
    for node in nodes:
        for nxt in graph.get(node, frozenset()) & nodes:
            reverse.setdefault(nxt, set()).add(node)
    assigned: set[str] = set()
    cyclic: set[str] = set()
    for root in reversed(order):
        if root in assigned:
            continue
        assigned.add(root)
        component = [root]
        pending = [root]
        while pending:
            node = pending.pop()
            for previous in sorted(reverse.get(node, set())):
                if previous not in assigned:
                    assigned.add(previous)
                    component.append(previous)
                    pending.append(previous)
        if len(component) > 1 or root in graph.get(root, frozenset()):
            cyclic.update(component)
    return cyclic


def invalidate(
    heads: Iterable[SituationHead],
    batch: ChangeBatch,
    *,
    edges: Iterable[DependencyEdge] = (),
    carried: Iterable[Deferral] = (),
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> Invalidation:
    """Which live situations a change batch (plus carried deferrals) makes stale."""
    if type(batch) is not ChangeBatch:
        raise InvalidSciValueError("invalidate needs a ChangeBatch")
    if type(max_depth) is not int or not 0 <= max_depth <= MAX_DEPTH:
        raise InvalidSciValueError(f"max_depth must be an integer in 0..{MAX_DEPTH}")
    by_root = _checked_heads(heads)
    graph = _graph(by_root, edges)

    fenced: dict[InputKey, list[tuple[str, Version]]] = {}
    for root in sorted(by_root):
        for token in by_root[root].fence.tokens:
            fenced.setdefault(token.input_key, []).append((root, token.version))

    superseded: dict[str, list[SupersededInput]] = {}
    seeds: dict[str, int] = {}
    direct: dict[int, set[str]] = {}
    irrelevant: list[IrrelevantEvent] = []
    for event in batch.events:
        holders = fenced.get(event.input_key, [])
        hit: set[str] = set()
        for root, version in holders:
            if _same_version(version, event.version):
                continue
            hit.add(root)
            superseded.setdefault(root, []).append(
                SupersededInput(
                    event.family, event.native_id, version, event.sequence, event.version
                )
            )
            seeds[root] = min(seeds.get(root, event.recorded_at), event.recorded_at)
        if hit:
            direct[event.sequence] = hit
        else:
            reason = (
                IrrelevanceReason.ALREADY_REFLECTED if holders else IrrelevanceReason.NOT_FENCED
            )
            irrelevant.append(IrrelevantEvent(event.sequence, reason))

    carried_count: dict[str, int] = {}
    carried_roots: set[str] = set()
    dropped: list[DroppedDeferral] = []
    for deferral in carried:
        if type(deferral) is not Deferral:
            raise InvalidSciValueError("carried holds Deferral values only")
        root = deferral.situation_root_id
        if root in carried_roots:
            raise InvalidSciValueError("a root is carried at most once")
        carried_roots.add(root)
        head = by_root.get(root)
        if head is None:
            dropped.append(DroppedDeferral(root, DropReason.ROOT_NOT_LIVE))
            continue
        if head.revision_no > deferral.revision_no:
            dropped.append(DroppedDeferral(root, DropReason.ALREADY_REFRESHED))
            continue
        if head.revision_no < deferral.revision_no:
            raise InvalidSciValueError("a deferral names a revision past the live head")
        carried_count[root] = deferral.deferrals
        seeds[root] = min(seeds.get(root, deferral.stale_since), deferral.stale_since)

    reached = _reach(graph, seeds)
    depth = _depths(graph, seeds)
    since = _stale_since(graph, seeds)
    cycle = _cyclic(graph, reached)
    too_deep = {root for root in reached - cycle if depth[root] > max_depth}
    tainted = _reach(graph, cycle | too_deep) - cycle - too_deep

    def refusal(root: str) -> RefusalReason | None:
        if root in cycle:
            return RefusalReason.DEPENDENCY_CYCLE
        if root in tainted:
            return RefusalReason.UPSTREAM_REFUSED
        if root in too_deep:
            return RefusalReason.DEPTH_EXCEEDED
        return None

    upstream_of: dict[str, set[str]] = {}
    for upstream, nodes in graph.items():
        if upstream in reached:
            for node in nodes:
                upstream_of.setdefault(node, set()).add(upstream)

    stale: list[StaleRoot] = []
    refused: list[RefusedRoot] = []
    for root in sorted(reached):
        head = by_root[root]
        refused_as = refusal(root)
        if refused_as is not None:
            refused.append(
                RefusedRoot(
                    root, head.revision_no, refused_as, since[root], carried_count.get(root, 0)
                )
            )
            continue
        stale.append(
            StaleRoot(
                situation_root_id=root,
                revision_no=head.revision_no,
                depth=depth[root],
                stale_since=since[root],
                input_count=head.input_count,
                superseded=tuple(
                    sorted(
                        superseded.get(root, []),
                        key=lambda item: (item.event_sequence, item.family.value, item.key),
                    )
                ),
                via=tuple(sorted(upstream_of.get(root, set()))),
                carried_deferrals=carried_count.get(root, 0),
            )
        )

    impacts = tuple(
        EventImpact(
            sequence,
            tuple((root, by_root[root].revision_no) for root in sorted(_reach(graph, roots))),
        )
        for sequence, roots in sorted(direct.items())
    )
    return Invalidation(
        batch=batch,
        max_depth=max_depth,
        stale=tuple(stale),
        refused=tuple(refused),
        unaffected=tuple(sorted(set(by_root) - reached)),
        irrelevant=tuple(irrelevant),
        dropped=tuple(sorted(dropped, key=lambda item: item.situation_root_id)),
        impacts=impacts,
    )
