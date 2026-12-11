"""WP-ELR-3c: apply accepted `bind_constraint_party` proposals, through Constraint Management.

Accepting a source-binding proposal on `review.decide` records reviewed intent and
writes no record (`domain.relationship.governance.SOURCE_BINDING_PROPOSAL_KINDS`).
This pass is the apply half for the constraint-party kind. It is a separate pass
rather than a step inside the decision on purpose: the review transaction is the
generic unit of work, which carries no Constraint repository, while Constraint
Management's write path (`ConstraintManagementService.update`) joins the
Constraint unit of work. Applying at decide time would mean widening the generic
port (and the review plane) for one kind; a pass needs neither.

Off unless `MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED` is on. One pass
(`ConstraintPartyApplyPass.apply_accepted`):

1. one read: the accepted (`accepted` / `corrected_accepted`)
   `bind_constraint_party` proposals with no Constraint receipt under their apply
   key yet, oldest decision first, each with its effective payload (the
   reviewer's correction for `corrected_accepted`);
2. at most `max_per_pass` of them (the rest `deferred` to the next pass), one
   transaction each, on the Constraint unit of work with the proposal reads and
   the one proposal write on the same connection:

   * the proposal row is locked and must still be accepted (`not_accepted`);
   * the Constraint row is locked (`get_for_update`); a receipt already stored
     under the apply key means it was applied (`already_applied`, nothing more);
   * the preconditions are re-checked under those locks
     (`domain.search.entity_proposal_apply.binding_check`). A failed check applies
     nothing and closes the proposal `invalidated` with the closed reason
     `apply_stale:<reason>` (`StaleReason`), keeping the reviewer's
     `decided_by` / `decided_at` / `decision_reason`;
   * otherwise the one slot is replaced by an `ENTITY` party (the preserved
     wording kept as its presentation label) through
     `ConstraintManagementService.update` with `expected_version` = the locked
     version, actor `system`, idempotency key `entity-proposal-apply-<proposal>`
     and Record Event source `entity_proposals.apply`: the version moves once,
     with a revision, an `applied` receipt and an `updated` Record Event, exactly
     as any other Constraint update. Constraint Management re-checks that the
     entity is in this Principal's partition.

Idempotent: the apply key is the marker (`project_constraint_history`), so an
applied proposal is not listed again and an apply in flight twice finds the
receipt under the Constraint row lock. A rejected, deferred or open proposal is
never read. Principal-partitioned throughout. The report is closed count names
and integers only, never a label or an id.

`bind_meeting_attendee` is not applied here or anywhere yet: the attendee row
belongs to the meeting plane, whose write it would be.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Final, NoReturn, Protocol

from my_pa.application.constraint_management import (
    ConstraintManagementService,
    ConstraintMutationDisposition,
    RecordEventOrigin,
)
from my_pa.contracts.ports import (
    ConstraintManagementRepository,
    ConstraintManagementUnitOfWork,
    ProjectRepository,
    RecordEventStager,
)
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_controls.history import ConstraintMutationActor
from my_pa.domain.project_controls.party import PartyKind, PartyRef
from my_pa.domain.search.entity_proposal_apply import (
    APPLY_COUNTS,
    AcceptedBinding,
    PartySlot,
    apply_key,
    binding_check,
    stale_reason_text,
)

__all__ = [
    "APPLY_SOURCE",
    "DEFAULT_MAX_PER_PASS",
    "ApplyReport",
    "ApplyWork",
    "ConstraintPartyApplyPass",
    "ConstraintPartyBindingStore",
]

#: The Record Event source of an applied binding (a bounded non-public token).
APPLY_SOURCE: Final = RecordEventOrigin("entity_proposals.apply")
#: The most proposals one pass applies (or finds stale) unless configured.
DEFAULT_MAX_PER_PASS: Final = 50


class ConstraintPartyBindingStore(Protocol):
    """The proposal-side reads and the one proposal write, on the apply transaction."""

    def accepted_unapplied(self, principal_id: str) -> list[AcceptedBinding]: ...

    def lock_accepted(self, principal_id: str, proposal_id: str) -> bool: ...

    def party_slots(self, principal_id: str, constraint_id: str) -> list[PartySlot]: ...

    def entity_active(self, principal_id: str, entity_id: str) -> bool: ...

    def invalidate_accepted(self, principal_id: str, proposal_id: str, *, reason: str) -> bool: ...


class ApplyWork(Protocol):
    """One transaction: what `ConstraintManagementService` joins, plus the binding store."""

    @property
    def constraints(self) -> ConstraintManagementRepository: ...

    @property
    def projects(self) -> ProjectRepository: ...

    @property
    def record_events(self) -> RecordEventStager: ...

    @property
    def bindings(self) -> ConstraintPartyBindingStore: ...


type Sessions = Callable[[], AbstractContextManager[ApplyWork]]


@dataclass(frozen=True, slots=True)
class ApplyReport:
    """Closed count names and integers only."""

    counts: Mapping[str, int]


def _no_own_transaction() -> NoReturn:
    """The apply always joins its own transaction (`active_uow`); it never opens one."""
    raise RuntimeError("the entity proposal apply joins the apply transaction")


def _service_unit_of_work() -> ConstraintManagementUnitOfWork:
    _no_own_transaction()


class ConstraintPartyApplyPass:
    """One bounded, idempotent apply pass (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        max_per_pass: int = DEFAULT_MAX_PER_PASS,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._sessions = sessions
        self._max_per_pass = max_per_pass
        self._service = ConstraintManagementService(unit_of_work=_service_unit_of_work, clock=clock)

    def apply_accepted(self, principal_id: str) -> ApplyReport:
        counts: Counter[str] = Counter(dict.fromkeys(APPLY_COUNTS, 0))
        try:
            with self._sessions() as work:
                pending = work.bindings.accepted_unapplied(principal_id)
        except Exception:
            counts["lookup_failed"] += 1
            return ApplyReport(dict(sorted(counts.items())))
        counts["accepted_unapplied"] = len(pending)
        for done, binding in enumerate(pending):
            if done >= self._max_per_pass:
                counts["deferred"] += len(pending) - done
                break
            counts[self._apply(principal_id, binding)] += 1
        return ApplyReport(dict(sorted(counts.items())))

    def _apply(self, principal_id: str, binding: AcceptedBinding) -> str:
        """Apply one binding in its own transaction; the outcome's count name."""
        try:
            with self._sessions() as work:
                if not work.bindings.lock_accepted(principal_id, binding.proposal_id):
                    return "not_accepted"
                current = work.constraints.get_for_update(principal_id, binding.constraint_id)
                key = apply_key(binding.proposal_id)
                if work.constraints.find_history_by_idempotency_key(principal_id, key) is not None:
                    return "already_applied"
                check = binding_check(
                    current,
                    work.bindings.party_slots(principal_id, binding.constraint_id),
                    binding,
                    lambda: work.bindings.entity_active(principal_id, binding.entity_id),
                )
                if check.stale is not None:
                    if not work.bindings.invalidate_accepted(
                        principal_id, binding.proposal_id, reason=stale_reason_text(check.stale)
                    ):
                        return "not_accepted"
                    return f"stale_{check.stale.value}"
                if current is None or check.party is None:  # pragma: no cover - checked above
                    raise RuntimeError("a passing check names its constraint and its party")
                parties = list(current.bic if check.role == "bic" else current.responsible)
                parties[check.index] = PartyRef(
                    kind=PartyKind.ENTITY, entity_id=binding.entity_id, label=check.party.label
                )
                result = self._service.update(
                    principal_id=principal_id,
                    constraint_id=binding.constraint_id,
                    expected_version=current.version,
                    actor=ConstraintMutationActor.SYSTEM,
                    values={check.role: tuple(parties)},
                    idempotency_key=key,
                    event_origin=APPLY_SOURCE,
                    active_uow=work,
                )
        except Exception:
            return "apply_failed"
        if result.disposition is ConstraintMutationDisposition.APPLIED:
            return "applied"
        return "already_applied"
