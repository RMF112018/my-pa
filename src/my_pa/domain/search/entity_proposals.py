"""WP-ELR-3a: which source rows an exact rule can bind to one entity, as proposals.

Pure and standard-library only: nothing here reads a table, calls a model or reads
a clock. It decides *candidates*; the application pass
(`application.entity_proposals`) files each through the one proposal write
(`EntityGovernanceService.propose`) onto the canonical Review surface, where a
person accepts or rejects it. Nothing here, and nothing the pass does, writes an
identity record: not `entities`, not a communication method, not
`project_constraint_parties.entity_id`, not `meeting_attendees.entity_id`.

Two kinds, both on the same exact rules the link layer uses
(`domain.search.entity_links`), so a proposal and a link never disagree about what
a label or an address names:

* `bind_constraint_party`: an `unresolved` BIC / Responsible party of a constraint
  that is not void, whose label (`display_label`, else `original_label`) is
  normalized and equals exactly one active person's or organization's display
  name, canonical name, typed name or alias (`LinkCollector.party`: a person label
  needs two tokens);
* `bind_meeting_attendee`: an attendee not removed and not bound, whose
  `email_normalized` equals, case-folded, exactly one active `email`
  communication method (in its effective window) of an active person or
  organization.

Two holders: no candidate, counted `ambiguous`. None: `no_match`. A holder in
`exclude` (`MY_PA_ENTITY_PROPOSALS_EXCLUDE`, e.g. the owner, who attends every
meeting): no candidate, counted `excluded`.

Each payload carries `evidence_sha256`: a digest of the rule version, the kind and
the normalized key the rule matched. The dedupe digest is over the kind and the
payload, so it moves exactly when the source row, the entity or that evidence
moves; the pass never files a digest that any proposal of these kinds already
carries (open, accepted, rejected, deferred or invalidated), which is what keeps
a rejected proposal from returning until its evidence changes.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final

from my_pa.domain.relationship.proposal_payload import (
    EntityProposalKind,
    EntityProposalPayload,
    dedupe_digest,
)
from my_pa.domain.search.entity_links import EntityDirectory, LinkCollector
from my_pa.domain.search.entity_mentions import phrase_key

__all__ = [
    "PROPOSAL_COUNTS",
    "PROPOSAL_RULES_VERSION",
    "PROPOSER",
    "AttendeeRow",
    "Candidate",
    "PartyRow",
    "attendee_candidates",
    "evidence_digest",
    "party_candidates",
]

#: The method version every proposal of this pass carries (a bounded token).
PROPOSAL_RULES_VERSION: Final = "elr-3a.1"
#: `entity_proposals.proposed_by` for this pass.
PROPOSER: Final = "entity_proposals"

#: The closed count names of one pass's report (and of `coverage`).
PROPOSAL_COUNTS: Final = (
    "parties_seen",
    "attendees_seen",
    "candidates",
    "ambiguous",
    "no_match",
    "excluded",
    "already_raised",
    "proposed",
    "open_equivalent",
    "suppressed",
    "deferred",
    "propose_failed",
    "lookup_failed",
)

_EMAIL_RULE: Final = "email_exact"
_PARTY_RULE: Final = "party_label_exact"


@dataclass(frozen=True, slots=True)
class PartyRow:
    """One unresolved constraint party, as read (never written)."""

    party_assignment_id: str
    constraint_id: str
    label: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AttendeeRow:
    """One unbound, not-removed meeting attendee, as read (never written)."""

    attendee_id: str
    meeting_id: str
    email: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Candidate:
    """One proposal the pass may file: its checked payload and its dedupe digest."""

    payload: EntityProposalPayload

    @property
    def kind(self) -> EntityProposalKind:
        return self.payload.kind

    @property
    def digest(self) -> str:
        return dedupe_digest(self.payload)


def evidence_digest(kind: EntityProposalKind, rule: str, key: str) -> str:
    """The SHA-256 of what one rule matched: version, kind, rule and normalized key."""
    material = f"{PROPOSAL_RULES_VERSION}\x1e{kind.value}\x1e{rule}\x1e{key}"
    return hashlib.sha256(material.encode()).hexdigest()


def party_candidates(
    rows: Iterable[PartyRow], directory: EntityDirectory, exclude: frozenset[str] = frozenset()
) -> tuple[list[Candidate], Counter[str]]:
    """One candidate per party whose label names exactly one entity (module docstring)."""
    counts: Counter[str] = Counter()
    found: list[Candidate] = []
    for row in rows:
        counts["parties_seen"] += 1
        collect = LinkCollector(directory)
        hit = collect.party(row.label)
        if hit is None:
            counts["ambiguous" if collect.counts["ambiguous"] else "no_match"] += 1
            continue
        entity_id, _ = hit
        if entity_id in exclude:
            counts["excluded"] += 1
            continue
        kind = EntityProposalKind.BIND_CONSTRAINT_PARTY
        found.append(
            Candidate(
                EntityProposalPayload.of(
                    kind,
                    {
                        "constraint_id": row.constraint_id,
                        "party_assignment_id": row.party_assignment_id,
                        "entity_id": entity_id,
                        "evidence_sha256": evidence_digest(
                            kind, _PARTY_RULE, phrase_key(row.label)
                        ),
                    },
                )
            )
        )
        counts["candidates"] += 1
    return found, counts


def attendee_candidates(
    rows: Iterable[AttendeeRow], directory: EntityDirectory, exclude: frozenset[str] = frozenset()
) -> tuple[list[Candidate], Counter[str]]:
    """One candidate per attendee whose address is exactly one entity's (module docstring)."""
    counts: Counter[str] = Counter()
    found: list[Candidate] = []
    for row in rows:
        counts["attendees_seen"] += 1
        key = row.email.strip().casefold()
        holders = directory.emails.get(key, frozenset()) if key else frozenset()
        if not holders:
            counts["no_match"] += 1
            continue
        if len(holders) > 1:
            counts["ambiguous"] += 1
            continue
        (entity_id,) = holders
        if entity_id in exclude:
            counts["excluded"] += 1
            continue
        kind = EntityProposalKind.BIND_MEETING_ATTENDEE
        found.append(
            Candidate(
                EntityProposalPayload.of(
                    kind,
                    {
                        "meeting_id": row.meeting_id,
                        "attendee_id": row.attendee_id,
                        "entity_id": entity_id,
                        "evidence_sha256": evidence_digest(kind, _EMAIL_RULE, key),
                    },
                )
            )
        )
        counts["candidates"] += 1
    return found, counts
