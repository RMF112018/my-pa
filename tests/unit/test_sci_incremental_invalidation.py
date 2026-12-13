"""SCI-WP10 slice 1: change-driven dependency invalidation (SCI-T050, SCI-T051).

Direct staleness from superseded fence tokens, irrelevant events, transitive
staleness through fence dependencies and explicit merge/split/user-confirmed
edges, cycle and depth refusal (never a loop), carried deferrals, order
independence and replay. Synthetic data only.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence

import pytest

from my_pa.domain.sci_incremental.events import ChangeBatch, ChangeEvent
from my_pa.domain.sci_incremental.invalidation import (
    Deferral,
    DependencyEdge,
    DroppedDeferral,
    EventImpact,
    IrrelevantEvent,
    RefusedRoot,
    SituationHead,
    StaleRoot,
    SupersededInput,
    invalidate,
)
from my_pa.domain.sci_incremental.vocabulary import (
    MAX_DEPTH,
    DeferralReason,
    DependencyBasis,
    DropReason,
    IrrelevanceReason,
    RefusalReason,
)
from my_pa.domain.sci_situations.fence import FenceToken, InputFence, Version
from my_pa.domain.sci_situations.records import RevisionRecord
from my_pa.domain.sci_situations.vocabulary import (
    FenceFamily,
    InvalidSciValueError,
    RevisionAction,
)

TASK = FenceFamily.RECORD_EVENT
REPORT = FenceFamily.REPORT_DERIVATION


def tok(family: FenceFamily, key: str, version: Version) -> FenceToken:
    return FenceToken(family, key, version)


def dep(root: str, revision_no: int = 1) -> FenceToken:
    return FenceToken(FenceFamily.SCI_DEPENDENCY, root, revision_no)


def head(root: str, *tokens: FenceToken, revision_no: int = 1) -> SituationHead:
    fence = InputFence.of(tokens)
    record = RevisionRecord(
        situation_root_id=root,
        revision_no=revision_no,
        action=RevisionAction.DETECTED if revision_no == 1 else RevisionAction.REVISED,
        related_root_id=None,
        input_fence_digest=fence.digest(),
        review_case_id=None,
        idempotency_key=f"key-{root}-{revision_no}",
        request_digest=f"digest-{root}-{revision_no}",
    )
    return SituationHead(record, fence)


def ev(sequence: int, family: FenceFamily, key: str, version: Version, at: int = 0) -> ChangeEvent:
    return ChangeEvent(sequence, family, key, version, at or sequence * 100)


def batch(*events: ChangeEvent, after: int = 0, through: int = 100) -> ChangeBatch:
    return ChangeBatch.of(after, through, events)


A = head("sit-a", tok(TASK, "task_a", 10))
B = head("sit-b", tok(TASK, "task_b", 20), dep("sit-a"))
C = head("sit-c", tok(TASK, "task_c", 30), dep("sit-b"))
LONE = head("sit-lone", tok(REPORT, "snap-1/cost", "prd_0001"))


def _roots(items: Sequence[StaleRoot | RefusedRoot]) -> list[str]:
    return [item.situation_root_id for item in items]


def test_a_superseded_fence_token_makes_its_root_stale_with_the_reason() -> None:
    result = invalidate([A, LONE], batch(ev(5, TASK, "task_a", 11, at=777)))
    assert _roots(result.stale) == ["sit-a"]
    stale = result.stale[0]
    assert stale.superseded == (SupersededInput(TASK, "task_a", 10, 5, 11),)
    assert (stale.depth, stale.stale_since, stale.via, stale.input_count) == (0, 777, (), 1)
    assert result.unaffected == ("sit-lone",)
    assert result.impacts == (EventImpact(5, (("sit-a", 1),)),)
    assert result.refused == () and result.irrelevant == ()


def test_unfenced_and_already_reflected_events_are_irrelevant() -> None:
    result = invalidate(
        [A, LONE],
        batch(ev(3, TASK, "task_zzz", 1), ev(4, TASK, "task_a", 10), ev(6, REPORT, "x", "y")),
    )
    assert result.stale == ()
    assert result.irrelevant == (
        IrrelevantEvent(3, IrrelevanceReason.NOT_FENCED),
        IrrelevantEvent(4, IrrelevanceReason.ALREADY_REFLECTED),
        IrrelevantEvent(6, IrrelevanceReason.NOT_FENCED),
    )
    assert result.unaffected == ("sit-a", "sit-lone")
    assert result.impacts == ()


def test_versions_compare_by_type_as_the_fence_does() -> None:
    result = invalidate([A], batch(ev(5, TASK, "task_a", "10")))
    assert _roots(result.stale) == ["sit-a"]


def test_staleness_is_conservative_when_a_later_event_restores_the_version() -> None:
    result = invalidate([A], batch(ev(5, TASK, "task_a", 11), ev(6, TASK, "task_a", 10)))
    assert _roots(result.stale) == ["sit-a"]
    assert result.irrelevant == (IrrelevantEvent(6, IrrelevanceReason.ALREADY_REFLECTED),)


def test_fence_dependencies_stale_downstream_roots_transitively() -> None:
    result = invalidate([C, A, B, LONE], batch(ev(5, TASK, "task_a", 11, at=900)))
    assert _roots(result.stale) == ["sit-a", "sit-b", "sit-c"]
    by_root = {item.situation_root_id: item for item in result.stale}
    assert [by_root[r].depth for r in ("sit-a", "sit-b", "sit-c")] == [0, 1, 2]
    assert by_root["sit-b"].via == ("sit-a",) and by_root["sit-c"].via == ("sit-b",)
    assert by_root["sit-c"].superseded == ()
    assert {item.stale_since for item in result.stale} == {900}
    assert result.impacts == (EventImpact(5, (("sit-a", 1), ("sit-b", 1), ("sit-c", 1))),)


def test_a_change_to_a_middle_root_does_not_stale_its_upstream() -> None:
    result = invalidate([A, B, C], batch(ev(5, TASK, "task_b", 21)))
    assert _roots(result.stale) == ["sit-b", "sit-c"]
    assert result.unaffected == ("sit-a",)


@pytest.mark.parametrize(
    "basis",
    [DependencyBasis.MERGED_INTO, DependencyBasis.SPLIT_FROM, DependencyBasis.USER_CONFIRMED_LINK],
)
def test_explicit_relations_propagate_staleness(basis: DependencyBasis) -> None:
    edge = DependencyEdge("sit-lone", "sit-a", basis)
    result = invalidate([A, LONE], batch(ev(5, TASK, "task_a", 11)), edges=[edge])
    assert _roots(result.stale) == ["sit-a", "sit-lone"]
    assert result.stale[1].via == ("sit-a",)


def test_explicit_edges_are_closed_and_never_self_referential() -> None:
    with pytest.raises(InvalidSciValueError):
        DependencyEdge("sit-b", "sit-a", DependencyBasis.FENCE_DEPENDENCY)
    with pytest.raises(InvalidSciValueError):
        DependencyEdge("sit-a", "sit-a", DependencyBasis.USER_CONFIRMED_LINK)
    with pytest.raises(InvalidSciValueError):
        DependencyEdge("sit-b", "sit-a", "user_confirmed_link")  # type: ignore[arg-type]
    with pytest.raises(InvalidSciValueError):
        invalidate([A], batch(), edges=["sit-a->sit-b"])  # type: ignore[list-item]


def test_an_edge_to_a_root_without_a_live_head_is_ignored() -> None:
    edge = DependencyEdge("sit-gone", "sit-a", DependencyBasis.USER_CONFIRMED_LINK)
    result = invalidate([A], batch(ev(5, TASK, "task_a", 11)), edges=[edge])
    assert _roots(result.stale) == ["sit-a"]


def test_a_dependency_cycle_is_refused_with_a_reason_and_never_loops() -> None:
    x = head("sit-x", tok(TASK, "task_x", 1), dep("sit-y"))
    y = head("sit-y", tok(TASK, "task_y", 1), dep("sit-x"))
    below = head("sit-z", tok(TASK, "task_z", 1), dep("sit-y"))
    result = invalidate(
        [A, x, y, below], batch(ev(5, TASK, "task_x", 2), ev(6, TASK, "task_a", 11))
    )
    refused = {item.situation_root_id: item.reason for item in result.refused}
    assert refused == {
        "sit-x": RefusalReason.DEPENDENCY_CYCLE,
        "sit-y": RefusalReason.DEPENDENCY_CYCLE,
        "sit-z": RefusalReason.UPSTREAM_REFUSED,
    }
    assert _roots(result.stale) == ["sit-a"]
    assert result.impacts[0] == EventImpact(5, (("sit-x", 1), ("sit-y", 1), ("sit-z", 1)))


def test_a_root_depending_on_itself_is_a_cycle() -> None:
    selfish = head("sit-self", tok(TASK, "task_s", 1), dep("sit-self"))
    result = invalidate([selfish], batch(ev(5, TASK, "task_s", 2)))
    assert [(i.situation_root_id, i.reason) for i in result.refused] == [
        ("sit-self", RefusalReason.DEPENDENCY_CYCLE)
    ]


def test_a_cycle_not_reached_by_any_change_is_left_alone() -> None:
    x = head("sit-x", tok(TASK, "task_x", 1), dep("sit-y"))
    y = head("sit-y", tok(TASK, "task_y", 1), dep("sit-x"))
    result = invalidate([A, x, y], batch(ev(5, TASK, "task_a", 11)))
    assert result.refused == ()
    assert result.unaffected == ("sit-x", "sit-y")


def test_depth_is_bounded_and_refused_beyond_the_bound() -> None:
    d = head("sit-d", tok(TASK, "task_d", 1), dep("sit-c"))
    e = head("sit-e", tok(TASK, "task_e", 1), dep("sit-d"))
    result = invalidate([A, B, C, d, e], batch(ev(5, TASK, "task_a", 11)), max_depth=2)
    assert _roots(result.stale) == ["sit-a", "sit-b", "sit-c"]
    assert [(i.situation_root_id, i.reason) for i in result.refused] == [
        ("sit-d", RefusalReason.DEPTH_EXCEEDED),
        ("sit-e", RefusalReason.DEPTH_EXCEEDED),
    ]
    # A root within the bound by one path but below a too-deep root by another
    # is refused too: refreshing it would read the too-deep root's stale reading.
    short = head("sit-short", tok(TASK, "task_s", 1), dep("sit-a"), dep("sit-d"))
    mixed = invalidate([A, B, C, d, short], batch(ev(5, TASK, "task_a", 11)), max_depth=2)
    assert {i.situation_root_id: i.reason for i in mixed.refused} == {
        "sit-d": RefusalReason.DEPTH_EXCEEDED,
        "sit-short": RefusalReason.UPSTREAM_REFUSED,
    }
    only_seeds = invalidate([A, B], batch(ev(5, TASK, "task_a", 11)), max_depth=0)
    assert _roots(only_seeds.stale) == ["sit-a"]
    assert _roots(only_seeds.refused) == ["sit-b"]


@pytest.mark.parametrize("depth", [-1, MAX_DEPTH + 1, True, "2"])
def test_an_invalid_depth_bound_is_refused(depth: object) -> None:
    with pytest.raises(InvalidSciValueError):
        invalidate([A], batch(), max_depth=depth)  # type: ignore[arg-type]


def test_stale_since_is_the_oldest_change_that_reaches_the_root() -> None:
    both = head("sit-both", tok(TASK, "task_q", 1), dep("sit-a"), dep("sit-lone"))
    result = invalidate(
        [A, LONE, both],
        batch(ev(5, TASK, "task_a", 11, at=500), ev(6, REPORT, "snap-1/cost", "prd_0002", at=300)),
    )
    by_root = {item.situation_root_id: item for item in result.stale}
    assert by_root["sit-both"].stale_since == 300
    assert by_root["sit-both"].via == ("sit-a", "sit-lone")
    assert by_root["sit-a"].stale_since == 500


def test_the_result_is_independent_of_input_order_and_equal_on_replay() -> None:
    heads = [A, B, C, LONE]
    events = [
        ev(5, TASK, "task_a", 11),
        ev(7, REPORT, "snap-1/cost", "prd_9"),
        ev(9, TASK, "nope", 1),
    ]
    edges = [
        DependencyEdge("sit-lone", "sit-c", DependencyBasis.USER_CONFIRMED_LINK),
        DependencyEdge("sit-b", "sit-lone", DependencyBasis.MERGED_INTO),
    ]
    expected = invalidate(heads, batch(*events), edges=edges)
    for order in itertools.permutations(range(4)):
        shuffled = [heads[i] for i in order]
        result = invalidate(shuffled, batch(*reversed(events)), edges=list(reversed(edges)))
        assert result == expected
    replay = invalidate(heads, batch(*events, *events), edges=edges + edges)
    assert replay == expected
    assert invalidate(heads, batch(*events), edges=edges) == expected


def test_carried_deferrals_reseed_drop_or_fail_closed() -> None:
    a2 = head("sit-a", tok(TASK, "task_a", 11), revision_no=2)
    carried = [
        Deferral("sit-lone", 1, DeferralReason.DEFERRED_BY_BUDGET, 40, 3),
        Deferral("sit-a", 1, DeferralReason.DEFERRED_BY_BUDGET, 50, 1),
        Deferral("sit-gone", 4, DeferralReason.DEPENDENCY_CYCLE, 60, 2),
    ]
    result = invalidate([a2, LONE], batch(), carried=carried)
    assert _roots(result.stale) == ["sit-lone"]
    assert (result.stale[0].carried_deferrals, result.stale[0].stale_since) == (3, 40)
    assert result.dropped == (
        DroppedDeferral("sit-a", DropReason.ALREADY_REFRESHED),
        DroppedDeferral("sit-gone", DropReason.ROOT_NOT_LIVE),
    )
    with pytest.raises(InvalidSciValueError):
        invalidate([LONE], batch(), carried=[carried[0], carried[0]])
    with pytest.raises(InvalidSciValueError):
        invalidate(
            [LONE], batch(), carried=[Deferral("sit-lone", 2, DeferralReason.DEPTH_EXCEEDED, 1, 1)]
        )


def test_a_carried_deferral_keeps_its_older_stale_since() -> None:
    carried = [Deferral("sit-a", 1, DeferralReason.DEFERRED_BY_BUDGET, 40, 1)]
    result = invalidate([A, B], batch(ev(5, TASK, "task_a", 11, at=900)), carried=carried)
    assert {item.stale_since for item in result.stale} == {40}


def test_heads_are_live_fenced_and_unique() -> None:
    fence = InputFence.of([tok(TASK, "task_a", 10)])
    withdrawn = RevisionRecord("sit-a", 2, RevisionAction.WITHDRAWN, None, None, None, "k", "d")
    with pytest.raises(InvalidSciValueError):
        SituationHead(withdrawn, fence)
    with pytest.raises(InvalidSciValueError):
        SituationHead(A.record, InputFence.of([tok(TASK, "task_a", 11)]))
    with pytest.raises(InvalidSciValueError):
        invalidate([A, A], batch())
    with pytest.raises(InvalidSciValueError):
        invalidate([A], "not a batch")  # type: ignore[arg-type]
