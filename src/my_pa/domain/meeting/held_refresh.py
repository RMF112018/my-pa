"""An updated prep that exists and is not on the tablet: why, until when, and what to do.

MPI-DDEP 07 COR/NCS R02 (F1). A notebook that was sent never changes, and an update is sent
only for a change that is proven and can be laid out. Everything between is held, and a held
refresh is never silent. Four answers are kept apart:

* `not_checked`: nobody compared the notebook's prep with its sources again;
* `no_change_verified`: somebody did, over every source, and it stands;
* `HELD_MATERIAL_CHANGE`: a change is proven, and no update can be sent for it yet;
* `HELD_UNPROVEN_COMPARISON`: there is another prep, and nobody can say whether it matters.

A `HeldRefresh` is stored with the notebook that it concerns. It has ids, digests, times and
closed words: no title, name or line of a prep. It ends only by a `ComparisonRuling` on exactly
these two texts, by a newer prep, or when both texts are the same again.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.meeting.refresh_result import RefreshKind

__all__ = [
    "ACTIONS",
    "ComparisonRuling",
    "HeldOutcome",
    "HeldRefresh",
    "Milestone",
    "notice_of",
]


class HeldOutcome(StrEnum):
    MATERIAL_CHANGE = "held_material_change"
    UNPROVEN_COMPARISON = "held_unproven_comparison"


class Milestone(StrEnum):
    """When a held refresh is told: once each, and the latest one only when several passed."""

    FOUND = "found"
    DEADLINE = "update_deadline"
    START = "meeting_start"


#: What is known, and what somebody has to do. Never what the prep says.
ACTIONS: Final[Mapping[HeldOutcome, tuple[str, str]]] = {
    HeldOutcome.UNPROVEN_COMPARISON: (
        "Updated prep exists; materiality unverified; notebook not updated.",
        "read_the_current_prep_and_rule_on_the_change",
    ),
    HeldOutcome.MATERIAL_CHANGE: (
        "Updated prep has a verified change; notebook not updated.",
        "read_the_current_prep_before_the_meeting",
    ),
}


@dataclass(frozen=True, slots=True)
class ComparisonRuling:
    """Somebody with the authority to do so compared exactly these two texts."""

    meeting_id: str
    edition_id: str
    prior_sha256: str
    current_sha256: str
    kind: RefreshKind
    ruled_by: str
    ruled_at: datetime
    receipt_sha256: str


@dataclass(frozen=True, slots=True)
class HeldRefresh:
    outcome: HeldOutcome
    reason: str
    meeting_id: str
    meeting_version: int
    #: The notebook that stays as it is, and the prep that it shows.
    edition_id: str
    prior_prep_version: int
    prior_prep_run_id: str | None
    prior_sha256: str | None
    prior_recorded_at: datetime | None
    #: The prep that is not on the tablet.
    prep_version: int
    prep_version_id: str | None
    prep_run_id: str | None
    prep_sha256: str
    prep_recorded_at: datetime | None
    #: Whether that prep is one that a finished job wrote.
    prep_admitted: bool
    deadline_at: datetime
    start_at: datetime
    found_at: datetime
    told: tuple[Milestone, ...] = ()
    resolved_at: datetime | None = None
    resolution: str | None = None

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None

    def same_as(self, other: HeldRefresh) -> bool:
        return (self.outcome, self.edition_id, self.prep_version, self.prep_sha256) == (
            other.outcome,
            other.edition_id,
            other.prep_version,
            other.prep_sha256,
        )

    def passed(self, now: datetime) -> tuple[Milestone, ...]:
        return (
            Milestone.FOUND,
            *((Milestone.DEADLINE,) if now >= self.deadline_at else ()),
            *((Milestone.START,) if now >= self.start_at else ()),
        )


def notice_of(held: HeldRefresh, milestone: Milestone) -> dict[str, object]:
    """What an operator is told. Nothing sends it: it is reported and logged."""
    says, action = ACTIONS[held.outcome]
    return {
        "code": held.outcome.value,
        "milestone": milestone.value,
        "message": says,
        "required_action": action,
        "reason": held.reason,
        "meeting_id": held.meeting_id,
        "edition_id": held.edition_id,
        "prior_prep_version": held.prior_prep_version,
        "prior_prep_run_id": held.prior_prep_run_id,
        "prep_version": held.prep_version,
        "prep_run_id": held.prep_run_id,
        "prep_recorded_at": held.prep_recorded_at,
        "prep_admitted": held.prep_admitted,
        "update_deadline_at": held.deadline_at,
        "meeting_start_at": held.start_at,
        "disposition": "held",
    }
