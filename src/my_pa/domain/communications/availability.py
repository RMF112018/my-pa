"""When a stored mail batch became readable, and whether that was before a cutoff.

A reader that works to a cutoff may use only what it could already have read then. A
message date, a file date or a later stored head does not prove that. The ingestion
lifecycle's own clocks do:

* `recorded_at` -- written inside the transaction that stored the batch. The batch was
  **not readable before** it;
* `proven_at` -- the earliest moment at which another transaction is known to have seen
  the batch committed: the end of the run that stored it, or a later run that found it
  already there. The batch was **readable by** it. `None` when no run proves it (one
  that crashed before it finished).

Between the two nothing is known, so a cutoff that falls there is `UNPROVEN`, never a
guess. The comparison with the cutoff is strict and at full precision: a batch proven
exactly at the cutoff is not before it.

What no stored fact states is not reported as a number: when the producer finished the
export and when its file became durable are `None` (`Stages`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from my_pa.domain.communications.corpus import Interval
from my_pa.domain.communications.model import WINDOW_RESOLUTION

__all__ = [
    "Eligibility",
    "SnapshotClocks",
    "Stages",
    "complete_through",
    "eligibility",
    "stages",
]


class Eligibility(StrEnum):
    BEFORE = "before_cutoff"
    AFTER = "after_cutoff"
    UNPROVEN = "unproven"


@dataclass(frozen=True, slots=True)
class SnapshotClocks:
    """One stored batch's clocks (module docstring); `window_end` is what it declares to cover."""

    snapshot_id: str
    first_seen_at: datetime
    recorded_at: datetime | None
    proven_at: datetime | None
    window_end: datetime | None = None


@dataclass(frozen=True, slots=True)
class Stages:
    """The delay of each stage in seconds; `None` where no stored fact measures it."""

    #: The end of the covered window to the first sight of the file: the export, its
    #: upload and the wait for the next poll together, which nothing stored separates.
    window_end_to_seen: float | None
    seen_to_recorded: float | None
    recorded_to_proven: float | None
    export_finalized: None = None
    export_durable: None = None


def eligibility(clocks: SnapshotClocks | None, cutoff: datetime) -> Eligibility:
    """Whether the batch was readable strictly before `cutoff`."""
    if clocks is None:
        return Eligibility.UNPROVEN
    if clocks.proven_at is not None and clocks.proven_at < cutoff:
        return Eligibility.BEFORE
    # Not readable before the latest of its own clocks.
    if max(clocks.first_seen_at, clocks.recorded_at or clocks.first_seen_at) >= cutoff:
        return Eligibility.AFTER
    return Eligibility.UNPROVEN


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    return None if start is None or end is None else (end - start) / timedelta(seconds=1)


def stages(clocks: SnapshotClocks) -> Stages:
    return Stages(
        window_end_to_seen=_seconds(clocks.window_end, clocks.first_seen_at),
        seen_to_recorded=_seconds(clocks.first_seen_at, clocks.recorded_at),
        recorded_to_proven=_seconds(clocks.recorded_at, clocks.proven_at),
    )


def complete_through(intervals: Iterable[Interval], start: datetime) -> datetime | None:
    """The last covered second reached from `start` without a gap; `None` when `start` is not.

    A reader's watermark: coverage after a hole never moves it past the hole.
    `intervals` are merged (`corpus.merge_intervals`).
    """
    floor = start.replace(microsecond=0)
    for interval in intervals:
        if interval.start <= floor <= interval.end + WINDOW_RESOLUTION:
            return interval.end if interval.end >= floor else None
    return None
