"""Closed tokens and bounds of SCI incremental invalidation (SCI-WP10 slice 1).

Every enumerated value is a closed `StrEnum`, checked with the SCI situation
domain's `require_member` and parsed only by its fail-closed `parse_token`
(`my_pa.domain.sci_situations.vocabulary`), so an unknown token is refused,
never guessed. The change-event family is the situation domain's `FenceFamily`:
a change event is a new head for one fenced input.

ADR-025 names none of these tokens; all are this slice's provisional choices
and are reported as open questions by SCI-WP10.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

__all__ = [
    "MAX_BATCH_EVENTS",
    "MAX_DEPTH",
    "MAX_EDGES",
    "MAX_HEADS",
    "MAX_PASS_INPUTS",
    "MAX_PASS_ROOTS",
    "SEVERITY_RANK",
    "DeferralReason",
    "DependencyBasis",
    "DropReason",
    "IrrelevanceReason",
    "RefusalReason",
    "Severity",
]

#: Most change events one batch may hold.
MAX_BATCH_EVENTS: Final = 2000
#: Most live situation heads one pass may consider.
MAX_HEADS: Final = 5000
#: Most explicit dependency edges one pass may consider.
MAX_EDGES: Final = 20000
#: Largest admissible dependency propagation depth.
MAX_DEPTH: Final = 64
#: Largest admissible per-pass budgets.
MAX_PASS_ROOTS: Final = 5000
MAX_PASS_INPUTS: Final = 5000 * 512


class Severity(StrEnum):
    """The severity token a refresh is prioritized by. Provisional tokens."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


#: Lower ranks are more urgent. Every member has exactly one rank.
SEVERITY_RANK: Final = {
    Severity.CRITICAL: 0,
    Severity.HIGH: 1,
    Severity.MEDIUM: 2,
    Severity.LOW: 3,
}


class DependencyBasis(StrEnum):
    """Why situation B depends on situation A (ADR-025 decisions 2 and 6).

    `fence_dependency` is derived from B's input fence (a `sci_dependency`
    head naming A); the other three are stated explicitly. An inferred or
    unreviewed relation is deliberately absent: it never makes B depend on A.
    """

    FENCE_DEPENDENCY = "fence_dependency"
    MERGED_INTO = "merged_into"
    SPLIT_FROM = "split_from"
    USER_CONFIRMED_LINK = "user_confirmed_link"


class IrrelevanceReason(StrEnum):
    """Why a change event stales no situation."""

    #: No live head fences the event's input.
    NOT_FENCED = "not_fenced"
    #: Every head fencing the input already holds the event's version.
    ALREADY_REFLECTED = "already_reflected"


class RefusalReason(StrEnum):
    """Why a stale root cannot be refreshed in dependency order this pass."""

    #: The root lies on a dependency cycle.
    DEPENDENCY_CYCLE = "dependency_cycle"
    #: The root is further than the depth bound from every changed input.
    DEPTH_EXCEEDED = "depth_exceeded"
    #: The root depends, directly or transitively, on a refused root.
    UPSTREAM_REFUSED = "upstream_refused"


class DeferralReason(StrEnum):
    """Why a stale root was recorded deferred instead of planned."""

    #: The pass budget ran out before the root's turn.
    DEFERRED_BY_BUDGET = "deferred_by_budget"
    #: The root (with its stale upstream) is larger than a whole pass budget.
    OVERSIZED_FOR_BUDGET = "oversized_for_budget"
    DEPENDENCY_CYCLE = "dependency_cycle"
    DEPTH_EXCEEDED = "depth_exceeded"
    UPSTREAM_REFUSED = "upstream_refused"


class DropReason(StrEnum):
    """Why a carried deferral no longer needs a refresh."""

    #: The root has no live head any more (withdrawn, invalidated, merged, ...).
    ROOT_NOT_LIVE = "root_not_live"
    #: The root's head moved past the deferred revision: it was refreshed.
    ALREADY_REFRESHED = "already_refreshed"
