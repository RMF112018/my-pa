"""WP-ELR-3a: the deterministic entity proposal pass.

Model-free. One pass (`EntityProposalPass.run`):

1. in one read transaction: builds the entity directory under the link layer's
   exact rules (`EntityDirectory.build`, no exclusions), reads the unresolved
   constraint parties (of every non-void constraint, closed ones included:
   binding a closed constraint's party still makes its history findable by
   entity) and the unbound meeting attendees (read only), and the
   dedupe digests every `bind_constraint_party` / `bind_meeting_attendee`
   proposal already carries, in any state;
2. derives the candidates of the enabled kinds (`domain.search.entity_proposals`;
   `MY_PA_ENTITY_PROPOSALS_KINDS`, WP-ELR-3b, default constraint parties only;
   a disabled kind's rows are not even read): exactly one holder, not excluded,
   attendees collapsed to one candidate per (entity, normalized address);
3. files, constraint parties first, then attendees newest meeting first, each
   candidate whose digest no proposal carries yet through
   `EntityGovernanceService.propose` (the one proposal write: `needs_review`, a
   review case on the canonical Review surface, method `deterministic`), one
   transaction each, at most `max_proposals` written per pass; the rest are
   `deferred`. Only a written proposal spends the budget: a candidate that
   fails, is suppressed or is already open does not, so a candidate that fails
   every pass cannot starve the ones behind it.

It writes only `entity_proposals` (through `propose`). It never writes an entity,
a communication method, `project_constraint_parties` or `meeting_attendees`, and
it decides nothing: a person accepts or rejects each proposal through
`review.decide`. Accepting one records reviewed intent and writes no record.
The constraint-party apply is WP-ELR-3c's separate pass
(`application.entity_proposal_apply`, off unless
`MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED`), through Constraint Management; the
attendee apply belongs to the meeting plane and is not built.

Idempotent: a candidate whose digest any proposal of these kinds carries is
`already_raised` and not filed, so a second pass with nothing changed files
nothing, and a rejected proposal is raised again only when its source row, its
entity or its evidence digest moves. Its report is closed count names and
integers only, never a label, an address or an id.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from my_pa.application.entity_governance import EntityGovernanceService, ProposalSuppressedError
from my_pa.contracts.ports import EntitiesRepository
from my_pa.domain.common.time import utc_now
from my_pa.domain.relationship.governance import EntityProposalMethod
from my_pa.domain.relationship.proposal_payload import EntityProposalKind
from my_pa.domain.search.entity_links import DirectoryEntry, EntityDirectory
from my_pa.domain.search.entity_proposals import (
    PROPOSAL_COUNTS,
    PROPOSAL_RULES_VERSION,
    PROPOSER,
    AttendeeRow,
    Candidate,
    PartyRow,
    attendee_candidates,
    party_candidates,
)

__all__ = [
    "ALL_PROPOSAL_KINDS",
    "DEFAULT_MAX_PROPOSALS",
    "DEFAULT_PROPOSAL_KINDS",
    "EntityProposalPass",
    "EntityProposalReport",
    "EntityProposalSettings",
    "EntityProposalStore",
    "candidates_by_kind",
    "candidates_for",
]

#: The most proposals one pass files.
DEFAULT_MAX_PROPOSALS: Final = 50
#: WP-ELR-3b: the kinds a pass files unless configured otherwise. Constraint
#: parties only: attendee proposals are enabled deliberately, after the parties.
DEFAULT_PROPOSAL_KINDS: Final = frozenset({EntityProposalKind.BIND_CONSTRAINT_PARTY})
#: Every source-binding kind, in filing order (parties first).
ALL_PROPOSAL_KINDS: Final = (
    EntityProposalKind.BIND_CONSTRAINT_PARTY,
    EntityProposalKind.BIND_MEETING_ATTENDEE,
)


class EntityProposalStore(Protocol):
    """What the pass reads, and the entity repository its one write goes through."""

    @property
    def entities(self) -> EntitiesRepository: ...

    def directory(self, principal_id: str) -> list[DirectoryEntry]: ...

    def unresolved_parties(self, principal_id: str) -> list[PartyRow]: ...

    def unbound_attendees(self, principal_id: str) -> list[AttendeeRow]: ...

    def raised_digests(self, principal_id: str) -> frozenset[str]: ...


type Sessions = Callable[[], AbstractContextManager[EntityProposalStore]]


@dataclass(frozen=True, slots=True)
class EntityProposalSettings:
    """One pass's budget and exclusions."""

    max_proposals: int = DEFAULT_MAX_PROPOSALS
    #: Entities no proposal binds (`MY_PA_ENTITY_PROPOSALS_EXCLUDE`).
    exclude: frozenset[str] = frozenset()
    #: The kinds this pass files (`MY_PA_ENTITY_PROPOSALS_KINDS`, WP-ELR-3b).
    kinds: frozenset[EntityProposalKind] = DEFAULT_PROPOSAL_KINDS


@dataclass(frozen=True, slots=True)
class EntityProposalReport:
    """Closed count names and integers only."""

    counts: Mapping[str, int]


def candidates_by_kind(
    store: EntityProposalStore,
    principal_id: str,
    now: datetime,
    exclude: frozenset[str],
    kinds: frozenset[EntityProposalKind],
) -> dict[EntityProposalKind, tuple[list[Candidate], Counter[str]]]:
    """Each enabled kind's candidates and derivation counts, parties first (reads only).

    A kind not in `kinds` is absent and its source rows are not read.
    """
    directory = EntityDirectory.build(store.directory(principal_id), now)
    derived: dict[EntityProposalKind, tuple[list[Candidate], Counter[str]]] = {}
    if EntityProposalKind.BIND_CONSTRAINT_PARTY in kinds:
        derived[EntityProposalKind.BIND_CONSTRAINT_PARTY] = party_candidates(
            store.unresolved_parties(principal_id), directory, exclude
        )
    if EntityProposalKind.BIND_MEETING_ATTENDEE in kinds:
        derived[EntityProposalKind.BIND_MEETING_ATTENDEE] = attendee_candidates(
            store.unbound_attendees(principal_id), directory, exclude
        )
    return derived


def candidates_for(
    store: EntityProposalStore,
    principal_id: str,
    now: datetime,
    exclude: frozenset[str],
    kinds: frozenset[EntityProposalKind] = DEFAULT_PROPOSAL_KINDS,
) -> tuple[list[Candidate], Counter[str]]:
    """Every enabled candidate, parties first, with the summed derivation counts."""
    found: list[Candidate] = []
    counts: Counter[str] = Counter()
    for candidates, derived in candidates_by_kind(
        store, principal_id, now, exclude, kinds
    ).values():
        found.extend(candidates)
        counts.update(derived)
    return found, counts


class EntityProposalPass:
    """One bounded, idempotent proposal pass (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        settings: EntityProposalSettings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self._clock = clock

    def run(self, principal_id: str) -> EntityProposalReport:
        counts: Counter[str] = Counter(dict.fromkeys(PROPOSAL_COUNTS, 0))
        try:
            with self._sessions() as store:
                now = self._clock()
                candidates, derived = candidates_for(
                    store, principal_id, now, self._settings.exclude, self._settings.kinds
                )
                raised = store.raised_digests(principal_id)
        except Exception:
            counts["lookup_failed"] += 1
            return EntityProposalReport(dict(sorted(counts.items())))
        counts.update(derived)
        filed = 0
        for candidate in candidates:
            digest = candidate.digest
            if digest in raised:
                counts["already_raised"] += 1
                continue
            if filed >= self._settings.max_proposals:
                counts["deferred"] += 1
                continue
            outcome = self._file(principal_id, candidate)
            counts[outcome] += 1
            # Only a written row spends the budget: a candidate that fails,
            # is suppressed or is already open every pass must not starve the
            # candidates behind it.
            if outcome == "proposed":
                filed += 1
            raised = raised | {digest}
        return EntityProposalReport(dict(sorted(counts.items())))

    def _file(self, principal_id: str, candidate: Candidate) -> str:
        """File one candidate in its own transaction; the outcome's count name."""
        try:
            with self._sessions() as store:
                admission = EntityGovernanceService(store.entities).propose(
                    principal_id,
                    kind=candidate.kind,
                    payload=candidate.payload.as_mapping(),
                    observation_ids=(),
                    proposed_by=PROPOSER,
                    method=EntityProposalMethod.DETERMINISTIC,
                    method_version=PROPOSAL_RULES_VERSION,
                    at=self._clock(),
                )
        except ProposalSuppressedError:
            return "suppressed"
        except Exception:
            return "propose_failed"
        return "proposed" if admission.created else "open_equivalent"
