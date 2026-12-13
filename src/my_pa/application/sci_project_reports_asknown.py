"""SCI-WP02 slice 1: the project-reports as-known-at adapter (ADR-025 decision 7).

A *new, separate* historical adapter. For each snapshot of a Project it answers
what was known at a cutoff: the derivation chain member whose `derived_at` is
at or before the cutoff, the binding revision whose `recorded_at` is at or
before the cutoff, availability from the lifecycle's first-seen time, and a
censored `unavailable` (with its reason) wherever the history cannot establish
an answer (`my_pa.domain.sci_sources.asknown`).

`project_reports.query` and the rest of `project_reports_reads.py` are
untouched: they keep selecting current derivations, even for an older snapshot.
This module does not import them, and they do not import it.

Not wired to any capability, switch or client in this slice: no grant, purpose
or authorization path exists yet. Whoever wires it must apply the caller's
current authorization first (ADR-025 decision 7: current authorization is
enforced on every historical view). The history arrives through the
`ProjectReportHistorySource` port; `SqlProjectReportHistory` is its read-only
implementation.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from my_pa.domain.common.time import ensure_utc
from my_pa.domain.sci_sources.asknown import AsKnown, SnapshotHistory, as_known_at
from my_pa.domain.sci_sources.capabilities import SourceFamily, point_in_time_support

__all__ = ["ProjectReportHistorySource", "ProjectReportsAsKnownAt", "ProjectReportsAsKnownAtAnswer"]


class ProjectReportHistorySource(Protocol):
    def snapshot_histories(
        self, principal_id: str, *, project_id: str
    ) -> Sequence[SnapshotHistory]: ...


@dataclass(frozen=True, slots=True)
class ProjectReportsAsKnownAtAnswer:
    project_id: str
    cutoff: datetime
    #: One entry per snapshot ever stored for the Project, in snapshot order.
    snapshots: tuple[AsKnown, ...]


class ProjectReportsAsKnownAt:
    """The read-only as-known-at view of one Project's report snapshots."""

    def __init__(
        self, *, history: Callable[[], AbstractContextManager[ProjectReportHistorySource]]
    ) -> None:
        if not point_in_time_support(SourceFamily.PROJECT_REPORTS).available:
            raise RuntimeError("project reports are not declared point-in-time available")
        self._history = history

    def as_known_at(
        self, principal_id: str, *, project_id: str, cutoff: datetime
    ) -> ProjectReportsAsKnownAtAnswer:
        instant = ensure_utc(cutoff)
        with self._history() as source:
            histories = source.snapshot_histories(principal_id, project_id=project_id)
        ordered = sorted(histories, key=lambda history: history.snapshot_id)
        return ProjectReportsAsKnownAtAnswer(
            project_id=project_id,
            cutoff=instant,
            snapshots=tuple(as_known_at(h, instant, project_id=project_id) for h in ordered),
        )
