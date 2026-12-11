"""WP-ELR-3a: what the entity proposal pass reads, over one connection.

Read only on every identity and source table: `project_constraint_parties`,
`project_constraints`, `meeting_attendees`, `meetings` and the entity directory
(through `SqlEntityLinkStore.directory`) are only ever selected here. The pass's
one write goes through `entities` (`SqlEntityRepository`, as the application's
`EntityGovernanceService.propose` uses it), which writes `entity_proposals` and
nothing else for a proposal. Filing a proposal is not a canonical mutation and
stages no Record Event (proposals are outside the mutation ledger), so the
repository is built with a stager that refuses one: a future change that made the
proposal path stage an event fails this transaction instead of losing the event
(the flush belongs to the unit-of-work exits alone).

WP-ELR-3c adds the apply side (`SqlConstraintPartyBindingStore`, on
`SqlEntityProposalApplyUnitOfWork`, which is the Constraint Management unit of
work with this store on the same connection). It reads the accepted
`bind_constraint_party` proposals with no Constraint receipt under their apply
key, locks one proposal row, reads one Constraint's party slots and one entity's
status, and makes one write of its own: closing a stale *accepted* proposal as
`invalidated` with its `apply_stale:` reason. The party itself is written only by
`ConstraintManagementService.update`, never here.
"""

from __future__ import annotations

from collections import Counter
from typing import Final

from sqlalchemy import func, literal, select, update
from sqlalchemy.engine import Connection

from my_pa.contracts.ports import EntitiesRepository, RecordEventStager
from my_pa.domain.capture.review import Disposition
from my_pa.domain.record_events import RecordEventDraft
from my_pa.domain.relationship.governance import (
    ACCEPTED_PROPOSAL_STATES,
    SOURCE_BINDING_PROPOSAL_KINDS,
    EntityProposalState,
)
from my_pa.domain.relationship.proposal_payload import EntityProposalKind
from my_pa.domain.search.entity_links import DirectoryEntry
from my_pa.domain.search.entity_proposal_apply import (
    APPLY_KEY_PREFIX,
    AcceptedBinding,
    PartySlot,
    PendingBindings,
)
from my_pa.domain.search.entity_proposals import AttendeeRow, PartyRow
from my_pa.infrastructure.persistence.constraints import (
    SqlAlchemyConstraintManagementUnitOfWork,
)
from my_pa.infrastructure.persistence.entity import SqlEntityRepository
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkStore
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    entities,
    entity_proposal_review_decisions,
    entity_proposals,
    meeting_attendees,
    meetings,
    project_constraint_history,
    project_constraint_parties,
    project_constraints,
)

__all__ = [
    "SqlConstraintPartyBindingStore",
    "SqlEntityProposalApplyUnitOfWork",
    "SqlEntityProposalStore",
]

_UNRESOLVED: Final = "unresolved"
_VOID: Final = "void"
_KINDS: Final = tuple(sorted(kind.value for kind in SOURCE_BINDING_PROPOSAL_KINDS))
_ACTIVE: Final = "active"
_ACCEPTED: Final = tuple(state.value for state in ACCEPTED_PROPOSAL_STATES)
_PARTY_KIND: Final = EntityProposalKind.BIND_CONSTRAINT_PARTY.value


class _NoRecordEvents(RecordEventStager):
    """A stager for a path that must stage nothing: staging is refused."""

    def stage(self, draft: RecordEventDraft) -> None:
        raise RuntimeError("the entity proposal pass stages no Record Event")

    @property
    def pending_count(self) -> int:
        return 0

    def truncate(self, count: int) -> None:
        if count != 0:
            raise ValueError("nothing was staged")


class SqlEntityProposalStore:
    """The pass's reads, and the entity repository its proposal write goes through."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._stager = _NoRecordEvents()

    @property
    def entities(self) -> EntitiesRepository:
        return SqlEntityRepository(self._connection, stager=self._stager)

    def directory(self, principal_id: str) -> list[DirectoryEntry]:
        return SqlEntityLinkStore(self._connection).directory(principal_id)

    def unresolved_parties(self, principal_id: str) -> list[PartyRow]:
        """Unresolved parties of constraints that are not void, in a stable order.

        Closed constraints are included on purpose: binding a closed
        constraint's party still makes its history findable by entity. The label
        is the display label when it is non-blank, else the original label.
        """
        context = capture_context(principal_id)
        p = project_constraint_parties
        c = project_constraints
        rows = self._connection.execute(
            principal_scoped(
                principal_scoped(
                    select(
                        p.c.party_assignment_id,
                        p.c.constraint_id,
                        func.coalesce(
                            func.nullif(func.trim(p.c.display_label), ""), p.c.original_label
                        ).label("label"),
                    ).join(
                        c,
                        (c.c.constraint_id == p.c.constraint_id)
                        & matching_partition_criterion(p, c),
                    ),
                    p,
                    context,
                ),
                c,
                context,
            )
            .where(p.c.party_kind == _UNRESOLVED, c.c.lifecycle_state != _VOID)
            .order_by(p.c.constraint_id, p.c.role, p.c.ordinal)
        )
        return [
            PartyRow(row.party_assignment_id, row.constraint_id, row.label)
            for row in rows
            if row.label and row.label.strip()
        ]

    def unbound_attendees(self, principal_id: str) -> list[AttendeeRow]:
        """Attendees not removed, not bound, with an address; newest meeting first."""
        context = capture_context(principal_id)
        a = meeting_attendees
        m = meetings
        rows = self._connection.execute(
            principal_scoped(
                principal_scoped(
                    select(a.c.attendee_id, a.c.meeting_id, a.c.email_normalized).join(
                        m, (m.c.meeting_id == a.c.meeting_id) & matching_partition_criterion(a, m)
                    ),
                    a,
                    context,
                ),
                m,
                context,
            )
            .where(
                a.c.removed_at.is_(None),
                a.c.entity_id.is_(None),
                a.c.email_normalized.is_not(None),
            )
            .order_by(m.c.start_at.desc(), a.c.meeting_id, a.c.attendee_id)
        )
        return [AttendeeRow(row.attendee_id, row.meeting_id, row.email_normalized) for row in rows]

    def raised_digests(self, principal_id: str) -> frozenset[str]:
        """The dedupe digest of every source-binding proposal, in any state."""
        e = entity_proposals
        rows = self._connection.execute(
            principal_scoped(
                select(e.c.dedupe_sha256).where(e.c.kind.in_(_KINDS)),
                e,
                capture_context(principal_id),
            )
        )
        return frozenset(row.dedupe_sha256 for row in rows)

    def proposal_states(self, principal_id: str) -> dict[str, dict[str, int]]:
        """Source-binding proposals per kind and state (counts only)."""
        e = entity_proposals
        rows = self._connection.execute(
            principal_scoped(
                select(e.c.kind, e.c.state, func.count().label("n"))
                .where(e.c.kind.in_(_KINDS))
                .group_by(e.c.kind, e.c.state),
                e,
                capture_context(principal_id),
            )
        )
        found: dict[str, dict[str, int]] = {kind: {} for kind in _KINDS}
        for row in rows:
            found[row.kind][row.state] = int(row.n)
        return found

    def accepted_unapplied_count(self, principal_id: str) -> int:
        """WP-ELR-3c: how many accepted party proposals the apply step has not applied."""
        pending = SqlConstraintPartyBindingStore(self._connection).accepted_unapplied(principal_id)
        return len(pending.bindings) + pending.corrected_payload_missing + pending.payload_invalid

    def row_totals(self, principal_id: str) -> Counter[str]:
        """How many party and attendee rows there are and how many are bound (counts only)."""
        context = capture_context(principal_id)
        p = project_constraint_parties
        a = meeting_attendees
        parties = self._connection.execute(
            principal_scoped(
                select(
                    func.count().label("rows"),
                    func.count().filter(p.c.party_kind == _UNRESOLVED).label("unresolved"),
                    func.count().filter(p.c.entity_id.is_not(None)).label("bound"),
                ),
                p,
                context,
            )
        ).one()
        attendees = self._connection.execute(
            principal_scoped(
                select(
                    func.count().label("rows"),
                    func.count().filter(a.c.removed_at.is_(None)).label("current"),
                    func.count().filter(a.c.entity_id.is_not(None)).label("bound"),
                ),
                a,
                context,
            )
        ).one()
        return Counter(
            {
                "party_rows": int(parties.rows),
                "party_unresolved": int(parties.unresolved),
                "party_bound": int(parties.bound),
                "attendee_rows": int(attendees.rows),
                "attendee_current": int(attendees.current),
                "attendee_bound": int(attendees.bound),
            }
        )


_BINDING_FIELDS: Final = ("constraint_id", "party_assignment_id", "entity_id", "evidence_sha256")


def _binding(proposal_id: str, payload: object) -> AcceptedBinding | None:
    """One payload as an applicable binding, or `None` when it is not a well-formed one."""
    if not isinstance(payload, dict):
        return None
    values = [payload.get(name) for name in _BINDING_FIELDS]
    if not all(isinstance(value, str) and value for value in values):
        return None
    constraint_id, party_assignment_id, entity_id, evidence = (str(v) for v in values)
    return AcceptedBinding(proposal_id, constraint_id, party_assignment_id, entity_id, evidence)


class SqlConstraintPartyBindingStore:
    """WP-ELR-3c: the apply pass's proposal-side reads and its one proposal write."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def accepted_unapplied(self, principal_id: str) -> PendingBindings:
        """Accepted party proposals with no Constraint receipt under their apply key.

        Oldest decision first. A `corrected_accepted` proposal's effective payload
        is its latest `correct_and_accept` ledger row's `corrected_payload`, and
        only that: a missing or malformed correction never falls back to the
        original payload (`corrected_payload_missing`, not applied).
        """
        context = capture_context(principal_id)
        e = entity_proposals
        d = entity_proposal_review_decisions
        h = project_constraint_history
        applied = (
            select(h.c.history_id)
            .where(
                partition_criterion(h, context),
                h.c.idempotency_key == literal(APPLY_KEY_PREFIX) + e.c.proposal_id,
            )
            .correlate(e)
            .exists()
        )
        corrected = (
            select(d.c.corrected_payload)
            .where(
                partition_criterion(d, context),
                d.c.proposal_id == e.c.proposal_id,
                d.c.disposition == Disposition.CORRECT_AND_ACCEPT.value,
            )
            .order_by(d.c.sequence.desc())
            .limit(1)
            .correlate(e)
            .scalar_subquery()
        )
        rows = self._connection.execute(
            principal_scoped(
                select(e.c.proposal_id, e.c.state, e.c.payload, corrected.label("corrected")),
                e,
                context,
            )
            .where(e.c.kind == _PARTY_KIND, e.c.state.in_(_ACCEPTED), ~applied)
            .order_by(e.c.decided_at, e.c.proposal_id)
        )
        found: list[AcceptedBinding] = []
        corrected_missing = 0
        invalid = 0
        for row in rows:
            corrected = row.state == EntityProposalState.CORRECTED_ACCEPTED.value
            payload = row.corrected if corrected else row.payload
            binding = _binding(row.proposal_id, payload)
            if binding is None:
                if corrected:
                    corrected_missing += 1
                else:
                    invalid += 1
                continue
            found.append(binding)
        return PendingBindings(tuple(found), corrected_missing, invalid)

    def lock_accepted(self, principal_id: str, proposal_id: str) -> bool:
        """Lock one party proposal's row; whether it is still accepted."""
        e = entity_proposals
        state = self._connection.execute(
            principal_scoped(select(e.c.state), e, capture_context(principal_id))
            .where(e.c.proposal_id == proposal_id, e.c.kind == _PARTY_KIND)
            .with_for_update()
        ).scalar_one_or_none()
        return state in _ACCEPTED

    def party_slots(self, principal_id: str, constraint_id: str) -> list[PartySlot]:
        """One Constraint's party assignments: id, role and ordinal (read only)."""
        p = project_constraint_parties
        rows = self._connection.execute(
            principal_scoped(
                select(p.c.party_assignment_id, p.c.role, p.c.ordinal),
                p,
                capture_context(principal_id),
            )
            .where(p.c.constraint_id == constraint_id)
            .order_by(p.c.role, p.c.ordinal)
        )
        return [PartySlot(row.party_assignment_id, row.role, int(row.ordinal)) for row in rows]

    def entity_active(self, principal_id: str, entity_id: str) -> bool:
        """Whether the entity exists, is active, and is in this partition.

        `FOR SHARE`: the entity row stays locked until the apply transaction ends,
        so a merge, archive or retirement (each an UPDATE of that row) cannot land
        between this check and the binding write.
        """
        status = self._connection.execute(
            principal_scoped(select(entities.c.status), entities, capture_context(principal_id))
            .where(entities.c.entity_id == entity_id)
            .with_for_update(read=True)
        ).scalar_one_or_none()
        return status == _ACTIVE

    def invalidate_accepted(self, principal_id: str, proposal_id: str, *, reason: str) -> bool:
        """Close one stale accepted party proposal as `invalidated` (guarded on its state).

        Only `state` and `invalidated_reason` move: the reviewer's `decided_by`,
        `decided_at` and `decision_reason` stay, because the acceptance happened
        and this records only that the ground moved before it could be applied.
        """
        e = entity_proposals
        result = self._connection.execute(
            update(e)
            .where(
                partition_criterion(e, capture_context(principal_id)),
                e.c.proposal_id == proposal_id,
                e.c.kind == _PARTY_KIND,
                e.c.state.in_(_ACCEPTED),
                e.c.accepted_record_id.is_(None),
            )
            .values(state=EntityProposalState.INVALIDATED.value, invalidated_reason=reason)
        )
        return result.rowcount == 1


class SqlEntityProposalApplyUnitOfWork(SqlAlchemyConstraintManagementUnitOfWork):
    """The Constraint Management unit of work, with the binding store on its connection."""

    @property
    def bindings(self) -> SqlConstraintPartyBindingStore:
        connection = self._connection
        if connection is None:
            raise RuntimeError("this unit of work is not inside a transaction")
        return SqlConstraintPartyBindingStore(connection)
