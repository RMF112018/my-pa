"""WP-ELR-3c: the apply-time rules for an accepted `bind_constraint_party` proposal.

Pure and standard-library only. The application pass
(`application.entity_proposal_apply`) reads the rows and performs the write
through Constraint Management; what lives here is what both it and the
persistence adapter must agree on: the applied marker (the Constraint
idempotency key), the closed stale vocabulary, and the precondition check.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.project_controls.constraint import ConstraintLifecycleState, ProjectConstraint
from my_pa.domain.project_controls.party import PartyKind, PartyRef
from my_pa.domain.search.entity_proposals import party_evidence

__all__ = [
    "APPLY_COUNTS",
    "APPLY_KEY_PREFIX",
    "REFUSED_REASON_PREFIX",
    "STALE_REASON_PREFIX",
    "TRANSIENT_ATTEMPT_CAP",
    "AcceptedBinding",
    "BindingCheck",
    "PartySlot",
    "PendingBindings",
    "StaleReason",
    "apply_key",
    "binding_check",
    "refused_reason_text",
    "stale_reason_text",
]

#: The Constraint idempotency key prefix; the key is the applied marker.
APPLY_KEY_PREFIX: Final = "entity-proposal-apply-"
#: `entity_proposals.invalidated_reason` of a proposal found stale at apply time.
STALE_REASON_PREFIX: Final = "apply_stale:"
#: `entity_proposals.invalidated_reason` of a proposal Constraint Management
#: refused deterministically (its stable error code follows the prefix).
REFUSED_REASON_PREFIX: Final = "apply_refused:"
#: How many transient failures one proposal may have in one process before the
#: pass stops attempting it (`quarantined`) until the process restarts.
TRANSIENT_ATTEMPT_CAP: Final = 3
#: A refusal code is a lower snake-case token; anything else is `refused`.
_REFUSAL_CODE: Final = re.compile(r"\A[a-z][a-z0-9_]{0,47}\Z")


class StaleReason(StrEnum):
    """Why an accepted binding was not applied. Closed: the invalidation vocabulary."""

    CONSTRAINT_MISSING = "constraint_missing"
    CONSTRAINT_VOID = "constraint_void"
    PARTY_MISSING = "party_missing"
    #: The slot is already an ENTITY party naming this entity (bound by hand).
    PARTY_ALREADY_BOUND = "party_already_bound"
    #: The slot is no longer `unresolved` (another entity, or the Principal).
    PARTY_RESOLVED = "party_resolved"
    #: The slot's wording no longer hashes to the proposal's `evidence_sha256`.
    LABEL_CHANGED = "label_changed"
    #: The entity is gone, not active, or not in this partition.
    ENTITY_UNAVAILABLE = "entity_unavailable"


#: The closed count names of one apply pass's report.
APPLY_COUNTS: Final = (
    "accepted_unapplied",
    "applied",
    "already_applied",
    "not_accepted",
    "deferred",
    "apply_failed",
    "apply_refused",
    "quarantined",
    "corrected_payload_missing",
    "payload_invalid",
    "lookup_failed",
    *(f"stale_{reason.value}" for reason in StaleReason),
)


def apply_key(proposal_id: str) -> str:
    """The Constraint idempotency key an accepted proposal is applied under."""
    return f"{APPLY_KEY_PREFIX}{proposal_id}"


def stale_reason_text(reason: StaleReason) -> str:
    """The `invalidated_reason` a stale accepted proposal is closed with."""
    return f"{STALE_REASON_PREFIX}{reason.value}"


def refused_reason_text(code: object) -> str:
    """The `invalidated_reason` of a deterministic refusal: its stable code, or `refused`."""
    token = code if isinstance(code, str) and _REFUSAL_CODE.fullmatch(code) else "refused"
    return f"{REFUSED_REASON_PREFIX}{token}"


@dataclass(frozen=True, slots=True)
class AcceptedBinding:
    """One accepted `bind_constraint_party` proposal's effective request."""

    proposal_id: str
    constraint_id: str
    party_assignment_id: str
    entity_id: str
    evidence_sha256: str


@dataclass(frozen=True, slots=True)
class PendingBindings:
    """What the apply pass lists: the applicable bindings, and the rows it cannot read.

    `corrected_payload_missing` counts `corrected_accepted` proposals whose latest
    correction is absent or malformed: they are never applied from the original
    payload (that is the entity the reviewer corrected away from). `payload_invalid`
    counts accepted proposals whose own payload is malformed. Neither is attempted.
    """

    bindings: tuple[AcceptedBinding, ...] = ()
    corrected_payload_missing: int = 0
    payload_invalid: int = 0


@dataclass(frozen=True, slots=True)
class PartySlot:
    """Where one party assignment sits: its role and ordinal (read, never written here)."""

    party_assignment_id: str
    role: str
    ordinal: int


@dataclass(frozen=True, slots=True)
class BindingCheck:
    """`binding_check`'s answer: a stale reason, or the slot to replace."""

    stale: StaleReason | None
    role: str = ""
    index: int = -1
    party: PartyRef | None = None


_ROLES: Final = frozenset({"bic", "responsible"})


def binding_check(
    constraint: ProjectConstraint | None,
    slots: Sequence[PartySlot],
    binding: AcceptedBinding,
    entity_active: Callable[[], bool],
) -> BindingCheck:
    """The apply preconditions, in order. Pure but for `entity_active`.

    The Constraint exists and is not void; the slot still exists; it is not
    already this entity (`party_already_bound`) nor otherwise resolved; its
    wording still hashes to the proposal's evidence; the entity is still active
    in this partition. The slot's position in its collection is its rank by
    ordinal within its role, which is how the Constraint repository builds the
    collections.
    """
    if constraint is None:
        return BindingCheck(StaleReason.CONSTRAINT_MISSING)
    if constraint.lifecycle_state is ConstraintLifecycleState.VOID:
        return BindingCheck(StaleReason.CONSTRAINT_VOID)
    slot = next(
        (each for each in slots if each.party_assignment_id == binding.party_assignment_id), None
    )
    if slot is None or slot.role not in _ROLES:
        return BindingCheck(StaleReason.PARTY_MISSING)
    ranked = sorted(each.ordinal for each in slots if each.role == slot.role)
    index = ranked.index(slot.ordinal)
    parties = constraint.bic if slot.role == "bic" else constraint.responsible
    if index >= len(parties):
        return BindingCheck(StaleReason.PARTY_MISSING)
    party = parties[index]
    if party.kind is PartyKind.ENTITY and party.entity_id == binding.entity_id:
        return BindingCheck(StaleReason.PARTY_ALREADY_BOUND)
    if party.kind is not PartyKind.UNRESOLVED:
        return BindingCheck(StaleReason.PARTY_RESOLVED)
    if party.label is None or party_evidence(party.label) != binding.evidence_sha256:
        return BindingCheck(StaleReason.LABEL_CHANGED)
    if not entity_active():
        return BindingCheck(StaleReason.ENTITY_UNAVAILABLE)
    return BindingCheck(None, slot.role, index, party)
