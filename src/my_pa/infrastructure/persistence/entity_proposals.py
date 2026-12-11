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
"""

from __future__ import annotations

from collections import Counter
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from my_pa.contracts.ports import EntitiesRepository, RecordEventStager
from my_pa.domain.record_events import RecordEventDraft
from my_pa.domain.relationship.governance import SOURCE_BINDING_PROPOSAL_KINDS
from my_pa.domain.search.entity_links import DirectoryEntry
from my_pa.domain.search.entity_proposals import AttendeeRow, PartyRow
from my_pa.infrastructure.persistence.entity import SqlEntityRepository
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkStore
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    entity_proposals,
    meeting_attendees,
    meetings,
    project_constraint_parties,
    project_constraints,
)

__all__ = ["SqlEntityProposalStore"]

_UNRESOLVED: Final = "unresolved"
_VOID: Final = "void"
_KINDS: Final = tuple(sorted(kind.value for kind in SOURCE_BINDING_PROPOSAL_KINDS))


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
