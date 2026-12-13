"""The change-watermark advance rule (ADR-025 decision 10, SCI-R050, SCI-R052).

After a pass, the watermark may move from `batch.after` towards
`batch.through` only past events that are fully accounted for:

* an irrelevant event is accounted for;
* a stale-making event is accounted for when every `(root, revision_no)` it
  reaches (its `EventImpact`) is either planned for refresh or recorded
  deferred in the plan.

The watermark stops just before the first event, in sequence order, that is
not accounted for, even when later events are. It never passes an unprocessed
event. When every event is accounted for it advances to `batch.through`: the
batch is the reader's claim of completeness up to that sequence.

Pure: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass

from my_pa.domain.sci_incremental.invalidation import Invalidation
from my_pa.domain.sci_incremental.planner import RefreshPlan
from my_pa.domain.sci_situations.vocabulary import InvalidSciValueError

__all__ = ["WatermarkAdvance", "advance_watermark"]


@dataclass(frozen=True, slots=True)
class WatermarkAdvance:
    """`advanced_to` is the new watermark; `blocked_at` the first unaccounted event."""

    previous: int
    advanced_to: int
    blocked_at: int | None
    unaccounted: tuple[tuple[str, int], ...]


def advance_watermark(invalidation: Invalidation, plan: RefreshPlan) -> WatermarkAdvance:
    """How far the watermark may move after `plan` handled `invalidation`."""
    if type(invalidation) is not Invalidation or type(plan) is not RefreshPlan:
        raise InvalidSciValueError("advance_watermark needs an Invalidation and a RefreshPlan")
    batch = invalidation.batch
    accounted = {(item.situation_root_id, item.revision_no) for item in plan.refresh}
    accounted |= {(item.situation_root_id, item.revision_no) for item in plan.deferred}
    for impact in sorted(invalidation.impacts, key=lambda item: item.sequence):
        missing = tuple(sorted(set(impact.roots) - accounted))
        if missing:
            return WatermarkAdvance(
                previous=batch.after,
                advanced_to=impact.sequence - 1,
                blocked_at=impact.sequence,
                unaccounted=missing,
            )
    return WatermarkAdvance(
        previous=batch.after, advanced_to=batch.through, blocked_at=None, unaccounted=()
    )
