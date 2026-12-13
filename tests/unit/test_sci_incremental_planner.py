"""SCI-WP10 slice 1: refresh budget planner and watermark advance (SCI-T051, T052, T055).

Dependency-ordered refresh, budget exhaustion with explicit `deferred_by_budget`
records, strict priority (no queue jumping), oversized units, aging (no
starvation across passes), refused roots recorded deferred, and the watermark
that never passes an unaccounted event. Synthetic data only.
"""

from __future__ import annotations

import pytest

from my_pa.domain.sci_incremental.events import ChangeBatch, ChangeEvent
from my_pa.domain.sci_incremental.invalidation import (
    Deferral,
    Invalidation,
    SituationHead,
    invalidate,
)
from my_pa.domain.sci_incremental.planner import (
    PassBudget,
    PlannedRefresh,
    RefreshPlan,
    plan_refresh,
)
from my_pa.domain.sci_incremental.vocabulary import (
    MAX_PASS_ROOTS,
    DeferralReason,
    Severity,
)
from my_pa.domain.sci_incremental.watermark import WatermarkAdvance, advance_watermark
from my_pa.domain.sci_situations.fence import FenceToken, InputFence
from my_pa.domain.sci_situations.records import RevisionRecord
from my_pa.domain.sci_situations.vocabulary import (
    FenceFamily,
    InvalidSciValueError,
    RevisionAction,
)

TASK = FenceFamily.RECORD_EVENT


def head(
    root: str, inputs: int = 1, *, deps: tuple[str, ...] = (), revision_no: int = 1
) -> SituationHead:
    tokens = [FenceToken(TASK, f"{root}-in{n}", 1) for n in range(inputs)]
    tokens += [FenceToken(FenceFamily.SCI_DEPENDENCY, up, 1) for up in deps]
    fence = InputFence.of(tokens)
    record = RevisionRecord(
        root,
        revision_no,
        RevisionAction.DETECTED if revision_no == 1 else RevisionAction.REVISED,
        None,
        fence.digest(),
        None,
        f"key-{root}",
        f"digest-{root}",
    )
    return SituationHead(record, fence)


def change(sequence: int, root: str, at: int | None = None) -> ChangeEvent:
    """A change to `root`'s first own input."""
    return ChangeEvent(sequence, TASK, f"{root}-in0", 2, sequence * 100 if at is None else at)


def run(
    heads: list[SituationHead],
    events: list[ChangeEvent],
    severities: dict[str, Severity],
    budget: PassBudget,
    *,
    carried: tuple[Deferral, ...] = (),
    after: int = 0,
    through: int = 100,
) -> tuple[Invalidation, RefreshPlan]:
    invalidation = invalidate(heads, ChangeBatch.of(after, through, events), carried=carried)
    return invalidation, plan_refresh(invalidation, severities, budget)


def _planned(plan: RefreshPlan) -> list[str]:
    return [item.situation_root_id for item in plan.refresh]


def _deferred(plan: RefreshPlan) -> dict[str, tuple[DeferralReason, int]]:
    return {item.situation_root_id: (item.reason, item.deferrals) for item in plan.deferred}


ROOMY = PassBudget(max_roots=100, max_inputs=1000)


def test_refresh_runs_upstream_first_then_by_priority() -> None:
    heads = [head("sit-a"), head("sit-b", deps=("sit-a",)), head("sit-c")]
    severities = {"sit-a": Severity.LOW, "sit-b": Severity.CRITICAL, "sit-c": Severity.HIGH}
    _, plan = run(heads, [change(5, "sit-a"), change(6, "sit-c")], severities, ROOMY)
    # sit-b is critical but reads sit-a, so sit-a precedes it; sit-c (high)
    # outranks sit-a (low) among the roots that are ready.
    assert _planned(plan) == ["sit-c", "sit-a", "sit-b"]
    assert plan.deferred == ()
    assert plan.refresh[1] == PlannedRefresh("sit-a", 1, Severity.LOW, 1, 500)
    assert (plan.roots_used, plan.inputs_used) == (3, 4)


def test_budget_exhaustion_records_explicit_deferrals() -> None:
    heads = [head("sit-low"), head("sit-crit"), head("sit-mid")]
    severities = {
        "sit-low": Severity.LOW,
        "sit-crit": Severity.CRITICAL,
        "sit-mid": Severity.MEDIUM,
    }
    events = [change(5, "sit-low"), change(6, "sit-crit"), change(7, "sit-mid")]
    _, plan = run(heads, events, severities, PassBudget(max_roots=1, max_inputs=100))
    assert _planned(plan) == ["sit-crit"]
    assert _deferred(plan) == {
        "sit-low": (DeferralReason.DEFERRED_BY_BUDGET, 1),
        "sit-mid": (DeferralReason.DEFERRED_BY_BUDGET, 1),
    }


def test_the_input_budget_is_strict_priority_with_no_queue_jumping() -> None:
    heads = [head("sit-x", 4), head("sit-y", 3), head("sit-z", 1)]
    severities = {"sit-x": Severity.CRITICAL, "sit-y": Severity.HIGH, "sit-z": Severity.LOW}
    events = [change(5, "sit-x"), change(6, "sit-y"), change(7, "sit-z")]
    _, plan = run(heads, events, severities, PassBudget(max_roots=10, max_inputs=5))
    assert _planned(plan) == ["sit-x"]
    assert _deferred(plan)["sit-z"] == (DeferralReason.DEFERRED_BY_BUDGET, 1)


def test_a_unit_larger_than_a_whole_pass_is_recorded_not_blocking() -> None:
    heads = [head("sit-a"), head("sit-b", deps=("sit-a",)), head("sit-huge", 9), head("sit-c")]
    severities = {
        "sit-a": Severity.LOW,
        "sit-b": Severity.CRITICAL,
        "sit-huge": Severity.CRITICAL,
        "sit-c": Severity.LOW,
    }
    events = [change(5, "sit-a"), change(6, "sit-huge"), change(7, "sit-c")]
    _, plan = run(heads, events, severities, PassBudget(max_roots=1, max_inputs=5))
    # sit-b needs sit-a with it (2 roots > 1); sit-huge has 9 inputs > 5.
    assert _planned(plan) == ["sit-a"]
    assert _deferred(plan) == {
        "sit-b": (DeferralReason.OVERSIZED_FOR_BUDGET, 1),
        "sit-huge": (DeferralReason.OVERSIZED_FOR_BUDGET, 1),
        "sit-c": (DeferralReason.DEFERRED_BY_BUDGET, 1),
    }


def test_a_dependent_takes_its_stale_upstream_with_it() -> None:
    """Never refresh a dependent while its stale upstream waits for budget."""
    heads = [head("sit-a"), head("sit-b", deps=("sit-a",)), head("sit-c")]
    severities = {"sit-a": Severity.LOW, "sit-b": Severity.HIGH, "sit-c": Severity.CRITICAL}
    carried = (Deferral("sit-b", 1, DeferralReason.DEFERRED_BY_BUDGET, 1, 1),)
    events = [change(5, "sit-a", at=900), change(6, "sit-c", at=500)]
    _, plan = run(heads, events, severities, PassBudget(2, 100), carried=carried)
    assert _planned(plan) == ["sit-a", "sit-b"]
    assert _deferred(plan) == {"sit-c": (DeferralReason.DEFERRED_BY_BUDGET, 1)}


def test_an_aged_deferral_outranks_a_new_root_of_the_same_severity() -> None:
    heads = [head("sit-old"), head("sit-new")]
    severities = {"sit-old": Severity.HIGH, "sit-new": Severity.HIGH}
    carried = (Deferral("sit-old", 1, DeferralReason.DEFERRED_BY_BUDGET, 9_000, 1),)
    _, plan = run(
        heads, [change(5, "sit-new", at=1)], severities, PassBudget(1, 100), carried=carried
    )
    assert _planned(plan) == ["sit-old"]
    assert _deferred(plan) == {"sit-new": (DeferralReason.DEFERRED_BY_BUDGET, 1)}


def test_no_starvation_under_a_stream_of_new_critical_roots() -> None:
    """A low root deferred every pass is refreshed on the fourth pass."""
    budget = PassBudget(max_roots=1, max_inputs=100)
    carried: tuple[Deferral, ...] = ()
    low = head("sit-low")
    served_at = None
    for pass_no in range(1, 10):
        fresh = head(f"sit-new{pass_no}")
        events = [change(pass_no * 10, fresh.situation_root_id)]
        if pass_no == 1:
            events.append(change(5, "sit-low"))
        heads = [low, fresh] + [
            head(d.situation_root_id) for d in carried if d.situation_root_id != "sit-low"
        ]
        severities = {h.situation_root_id: Severity.CRITICAL for h in heads}
        severities["sit-low"] = Severity.LOW
        _, plan = run(
            heads,
            events,
            severities,
            budget,
            carried=carried,
            after=(pass_no - 1) * 10,
            through=pass_no * 10,
        )
        if "sit-low" in _planned(plan):
            served_at = pass_no
            break
        carried = plan.deferred
    assert served_at == 4  # ranks: low 3 - three deferrals == critical 0, older wins


def test_refused_roots_are_recorded_deferred_with_their_reason() -> None:
    x = head("sit-x", deps=("sit-y",))
    y = head("sit-y", deps=("sit-x",))
    severities = {"sit-x": Severity.HIGH, "sit-y": Severity.HIGH}
    _, plan = run([x, y], [change(5, "sit-x")], severities, ROOMY)
    assert plan.refresh == ()
    assert _deferred(plan) == {
        "sit-x": (DeferralReason.DEPENDENCY_CYCLE, 1),
        "sit-y": (DeferralReason.DEPENDENCY_CYCLE, 1),
    }


def test_equal_ranks_break_by_age_then_root() -> None:
    heads = [head("sit-b"), head("sit-a"), head("sit-c")]
    severities = dict.fromkeys(("sit-a", "sit-b", "sit-c"), Severity.MEDIUM)
    events = [change(5, "sit-b", at=10), change(6, "sit-a", at=20), change(7, "sit-c", at=10)]
    _, plan = run(heads, events, severities, PassBudget(2, 100))
    assert _planned(plan) == ["sit-b", "sit-c"]


def test_severities_fail_closed_and_budgets_are_bounded() -> None:
    heads = [head("sit-a")]
    with pytest.raises(InvalidSciValueError):
        run(heads, [change(5, "sit-a")], {}, ROOMY)
    with pytest.raises(InvalidSciValueError):
        run(heads, [change(5, "sit-a")], {"sit-a": "critical"}, ROOMY)  # type: ignore[dict-item]
    for roots, inputs in [(0, 1), (1, 0), (True, 1), (MAX_PASS_ROOTS + 1, 1)]:
        with pytest.raises(InvalidSciValueError):
            PassBudget(roots, inputs)


def test_planning_is_deterministic_on_replay() -> None:
    heads = [head("sit-a"), head("sit-b", deps=("sit-a",)), head("sit-c", 2)]
    severities = {"sit-a": Severity.LOW, "sit-b": Severity.HIGH, "sit-c": Severity.HIGH}
    events = [change(5, "sit-a"), change(6, "sit-c")]
    first = run(heads, events, severities, PassBudget(2, 3))
    second = run(list(reversed(heads)), list(reversed(events)), severities, PassBudget(2, 3))
    assert first == second
    assert advance_watermark(*first) == advance_watermark(*second)


# -- watermark -------------------------------------------------------------------


def test_the_watermark_advances_through_the_batch_when_all_is_accounted() -> None:
    heads = [head("sit-a"), head("sit-b")]
    severities = {"sit-a": Severity.LOW, "sit-b": Severity.LOW}
    events = [change(5, "sit-a"), change(6, "sit-b"), ChangeEvent(7, TASK, "unrelated", 1, 0)]
    invalidation, plan = run(heads, events, severities, PassBudget(1, 100), after=4, through=9)
    assert advance_watermark(invalidation, plan) == WatermarkAdvance(4, 9, None, ())
    assert len(plan.deferred) == 1  # a recorded deferral counts as accounted


def test_the_watermark_never_skips_an_unaccounted_event() -> None:
    heads = [head("sit-a"), head("sit-b"), head("sit-c")]
    severities = dict.fromkeys(("sit-a", "sit-b", "sit-c"), Severity.LOW)
    events = [change(5, "sit-a"), change(6, "sit-b"), change(7, "sit-c")]
    invalidation, plan = run(heads, events, severities, ROOMY, after=4, through=9)
    lossy = RefreshPlan(
        refresh=tuple(i for i in plan.refresh if i.situation_root_id != "sit-b"),
        deferred=plan.deferred,
        roots_used=plan.roots_used,
        inputs_used=plan.inputs_used,
    )
    assert advance_watermark(invalidation, lossy) == WatermarkAdvance(4, 5, 6, (("sit-b", 1),))
    first_lost = RefreshPlan((), (), 0, 0)
    assert advance_watermark(invalidation, first_lost).advanced_to == 4


def test_a_transitive_root_must_be_accounted_too() -> None:
    heads = [head("sit-a"), head("sit-b", deps=("sit-a",))]
    severities = {"sit-a": Severity.LOW, "sit-b": Severity.LOW}
    invalidation, plan = run(heads, [change(5, "sit-a")], severities, ROOMY, after=4, through=9)
    upstream_only = RefreshPlan(plan.refresh[:1], (), 1, 1)
    advance = advance_watermark(invalidation, upstream_only)
    assert (advance.advanced_to, advance.blocked_at) == (4, 5)


def test_an_account_at_the_wrong_revision_does_not_count() -> None:
    heads = [head("sit-a")]
    invalidation, _ = run(heads, [change(5, "sit-a")], {"sit-a": Severity.LOW}, ROOMY)
    wrong = RefreshPlan((PlannedRefresh("sit-a", 2, Severity.LOW, 1, 500),), (), 1, 1)
    assert advance_watermark(invalidation, wrong).blocked_at == 5


def test_an_empty_or_irrelevant_batch_advances_to_its_end() -> None:
    invalidation, plan = run([head("sit-a")], [], {}, ROOMY, after=7, through=7)
    assert advance_watermark(invalidation, plan) == WatermarkAdvance(7, 7, None, ())
    other = ChangeEvent(9, TASK, "unrelated", 1, 0)
    invalidation, plan = run([head("sit-a")], [other], {}, ROOMY, after=7, through=12)
    assert advance_watermark(invalidation, plan).advanced_to == 12
    with pytest.raises(InvalidSciValueError):
        advance_watermark(invalidation, "plan")  # type: ignore[arg-type]
