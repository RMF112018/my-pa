"""Per source family: current-state and point-in-time support, declared separately.

ADR-025 decision 7 and amendment finding SCI-SR-F002: each source adapter
declares its current and its historical capability separately, and the
current semantics of every native read stay unchanged. A family whose
historical clock is not mapped, or whose native history has no SCI adapter
yet, answers `HISTORICAL_VERSION_UNAVAILABLE`; it is never answered from the
current read filtered by date.

The declaration is a code-level catalog (ADR-025 decision 11): no table, no
crawl, no switch. `point_in_time_support` is the only door, so a family that
is not declared also answers `HISTORICAL_VERSION_UNAVAILABLE`.

Point-in-time states:

* `adapter_implemented`: an SCI as-known-at adapter exists in this
  repository (project reports only, SCI-WP02 slice 1);
* `native_history_unadapted`: the native plane keeps immutable history the
  ADR names for reuse (lineage `known_at`, meeting note and Capture versions,
  schedule publications), but no SCI adapter reads it yet;
* `clock_unmapped`: the admission clock is not mapped (communications, PDI);
  a PDI version selector is not a cutoff proof;
* `current_only`: the native read is current-only by construction (semantic
  retrieval rebuilds snippets from the current version and drops stale hits).

Only `adapter_implemented` is point-in-time available. Every other state
answers `HISTORICAL_VERSION_UNAVAILABLE` with the state as the reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.identity.operation import Capability

__all__ = [
    "HISTORICAL_VERSION_UNAVAILABLE",
    "SOURCE_FAMILIES",
    "CurrentStateSupport",
    "FamilyCapability",
    "PointInTimeAnswer",
    "PointInTimeSupport",
    "SourceFamily",
    "capability_of",
    "point_in_time_support",
]

#: The answer of a family that cannot be read as known at a cutoff.
HISTORICAL_VERSION_UNAVAILABLE: Final = "HISTORICAL_VERSION_UNAVAILABLE"


class SourceFamily(StrEnum):
    PROJECT_REPORTS = "project_reports"
    COMMUNICATIONS = "communications"
    PDI = "pdi"
    SEMANTIC_SEARCH = "semantic_search"
    LINEAGE = "lineage"
    MEETING_NOTES = "meeting_notes"
    CAPTURE = "capture"
    SCHEDULE = "schedule"


class CurrentStateSupport(StrEnum):
    #: The family's native current read, unchanged by SCI.
    NATIVE_CURRENT_READ = "native_current_read"


class PointInTimeSupport(StrEnum):
    ADAPTER_IMPLEMENTED = "adapter_implemented"
    NATIVE_HISTORY_UNADAPTED = "native_history_unadapted"
    CLOCK_UNMAPPED = "clock_unmapped"
    CURRENT_ONLY = "current_only"


@dataclass(frozen=True, slots=True)
class FamilyCapability:
    family: SourceFamily
    current_state: CurrentStateSupport
    #: The native capability that answers the current state.
    current_read: Capability
    point_in_time: PointInTimeSupport


@dataclass(frozen=True, slots=True)
class PointInTimeAnswer:
    """Whether a family can be read as known at a cutoff, and if not, why."""

    family: str
    available: bool
    #: `None` when available, else `HISTORICAL_VERSION_UNAVAILABLE`.
    code: str | None
    #: The point-in-time state, or `undeclared_family`.
    reason: str


def _declare(*entries: FamilyCapability) -> MappingProxyType[SourceFamily, FamilyCapability]:
    declared = {entry.family: entry for entry in entries}
    if len(declared) != len(entries) or set(declared) != set(SourceFamily):
        raise ValueError("every source family is declared exactly once")
    return MappingProxyType(declared)


_NATIVE: Final = CurrentStateSupport.NATIVE_CURRENT_READ

#: The catalog. Current-state and point-in-time support are separate columns.
SOURCE_FAMILIES: Final = _declare(
    FamilyCapability(
        SourceFamily.PROJECT_REPORTS,
        _NATIVE,
        Capability.PROJECT_REPORTS_QUERY,
        PointInTimeSupport.ADAPTER_IMPLEMENTED,
    ),
    FamilyCapability(
        SourceFamily.COMMUNICATIONS,
        _NATIVE,
        Capability.COMMUNICATIONS_READ,
        PointInTimeSupport.CLOCK_UNMAPPED,
    ),
    FamilyCapability(
        SourceFamily.PDI,
        _NATIVE,
        Capability.PROJECT_DOCUMENTS_READ,
        PointInTimeSupport.CLOCK_UNMAPPED,
    ),
    FamilyCapability(
        SourceFamily.SEMANTIC_SEARCH,
        _NATIVE,
        Capability.KNOWLEDGE_SEMANTIC_SEARCH,
        PointInTimeSupport.CURRENT_ONLY,
    ),
    FamilyCapability(
        SourceFamily.LINEAGE,
        _NATIVE,
        Capability.RECORDS_LINEAGE,
        PointInTimeSupport.NATIVE_HISTORY_UNADAPTED,
    ),
    FamilyCapability(
        SourceFamily.MEETING_NOTES,
        _NATIVE,
        Capability.MEETINGS_NOTES_READ_VERSION,
        PointInTimeSupport.NATIVE_HISTORY_UNADAPTED,
    ),
    FamilyCapability(
        SourceFamily.CAPTURE,
        _NATIVE,
        Capability.CAPTURE_READ,
        PointInTimeSupport.NATIVE_HISTORY_UNADAPTED,
    ),
    FamilyCapability(
        SourceFamily.SCHEDULE,
        _NATIVE,
        Capability.SCHEDULE_SERIES_CURRENT,
        PointInTimeSupport.NATIVE_HISTORY_UNADAPTED,
    ),
)


def capability_of(family: str) -> FamilyCapability | None:
    """The declared capability of a family, or `None` when it is not declared."""
    try:
        return SOURCE_FAMILIES.get(SourceFamily(family))
    except ValueError:
        return None


def point_in_time_support(family: str) -> PointInTimeAnswer:
    """The point-in-time answer of a family; undeclared fails closed."""
    declared = capability_of(family)
    if declared is None:
        return PointInTimeAnswer(
            family, available=False, code=HISTORICAL_VERSION_UNAVAILABLE, reason="undeclared_family"
        )
    if declared.point_in_time is PointInTimeSupport.ADAPTER_IMPLEMENTED:
        return PointInTimeAnswer(
            family, available=True, code=None, reason=declared.point_in_time.value
        )
    return PointInTimeAnswer(
        family,
        available=False,
        code=HISTORICAL_VERSION_UNAVAILABLE,
        reason=declared.point_in_time.value,
    )
