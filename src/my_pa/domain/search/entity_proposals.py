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
* `bind_meeting_attendee`: attendees not removed and not bound, whose
  `email_normalized` equals, case-folded, exactly one active `email`
  communication method (in its effective window) of an active person or
  organization. WP-ELR-3b collapses these to **one candidate per (entity,
  normalized address)**, not one per attendee row: the same few addresses recur
  across thousands of meetings, and one reviewer decision about an address is
  the decision about all of its rows. The candidate names a representative row
  (the first read, i.e. the newest meeting's) and carries `attendee_count` and
  `meeting_count`, how many rows and distinct meetings the address covers now.

Two holders: no candidate, counted `ambiguous`. None: `no_match`. A holder in
`exclude` (`MY_PA_ENTITY_PROPOSALS_EXCLUDE`, e.g. the owner, who attends every
meeting): no candidate, counted `excluded`. These three, and `attendees_seen`,
count attendee *rows*; `candidates` counts collapsed candidates and
`attendee_rows_matched` the rows they cover.

Each payload carries `evidence_sha256`: a digest of the rule version, the kind and
the normalized key the rule matched. The dedupe digest is over the kind and the
payload (for a party: the source row, the entity and that evidence; for an
attendee: the entity and that evidence only, because the representative row and
the counts are left out of the digest, `proposal_payload._UNDIGESTED_FIELDS`), so
re-runs are idempotent while the counts drift. The pass never files a digest that
any proposal of these kinds already carries (open, accepted, rejected, deferred
or invalidated), which is what keeps a rejected proposal from returning until its
evidence changes.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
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
    "PROPOSAL_KIND_SWITCHES",
    "PROPOSAL_RULES_VERSION",
    "PROPOSER",
    "AttendeeRow",
    "Candidate",
    "PartyRow",
    "attendee_candidates",
    "evidence_digest",
    "parse_proposal_kinds",
    "party_candidates",
    "party_evidence",
    "proposal_kinds_named",
]

#: The method version every proposal of this pass carries (a bounded token).
#:
#: Deliberately still `elr-3a.1` after WP-ELR-3b's attendee collapse. It is part
#: of every `evidence_sha256`, so bumping it would move every party proposal's
#: dedupe digest and re-raise parties a reviewer already rejected, though the
#: matching rules did not change. Nothing needs the bump: production never ran
#: the ELR-3a pass, so no per-row (ELR-3a shaped) attendee proposal exists.
PROPOSAL_RULES_VERSION: Final = "elr-3a.1"
#: `entity_proposals.proposed_by` for this pass.
PROPOSER: Final = "entity_proposals"

#: WP-ELR-3b: the `MY_PA_ENTITY_PROPOSALS_KINDS` names and the kind each enables.
PROPOSAL_KIND_SWITCHES: Final[Mapping[str, EntityProposalKind]] = MappingProxyType(
    {
        "constraint_party": EntityProposalKind.BIND_CONSTRAINT_PARTY,
        "meeting_attendee": EntityProposalKind.BIND_MEETING_ATTENDEE,
    }
)


#: The switch names enabled when `MY_PA_ENTITY_PROPOSALS_KINDS` is unset or blank.
DEFAULT_KIND_SWITCHES: Final = ("constraint_party",)


def proposal_kinds_named(names: Iterable[str]) -> frozenset[EntityProposalKind]:
    """The kinds `names` (switch names, `PROPOSAL_KIND_SWITCHES`) enable."""
    return frozenset(PROPOSAL_KIND_SWITCHES[switch] for switch in names)


def parse_proposal_kinds(raw: str) -> frozenset[EntityProposalKind]:
    """`MY_PA_ENTITY_PROPOSALS_KINDS` as kinds, tolerantly.

    Items are stripped, case-folded and deduplicated; empty items are dropped
    (`"constraint_party, meeting_attendee,"` is fine). Nothing left is the
    default, parties only. Only an unknown name is refused, with a `ValueError`
    naming the accepted names (never the value).
    """
    names = {item.strip().casefold() for item in raw.split(",")} - {""}
    if not names:
        return proposal_kinds_named(DEFAULT_KIND_SWITCHES)
    if not names <= PROPOSAL_KIND_SWITCHES.keys():
        accepted = ", ".join(sorted(PROPOSAL_KIND_SWITCHES))
        raise ValueError(f"MY_PA_ENTITY_PROPOSALS_KINDS names only {accepted}")
    return proposal_kinds_named(names)


#: The closed count names of one pass's report (and of `coverage`).
PROPOSAL_COUNTS: Final = (
    "parties_seen",
    "attendees_seen",
    "attendee_rows_matched",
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


def party_evidence(label: str) -> str:
    """The `evidence_sha256` a `bind_constraint_party` proposal carries for `label`.

    WP-ELR-3c re-derives it at apply time: a party whose wording no longer hashes
    to its proposal's evidence is not the party the reviewer accepted.
    """
    return evidence_digest(EntityProposalKind.BIND_CONSTRAINT_PARTY, _PARTY_RULE, phrase_key(label))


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
                        "evidence_sha256": party_evidence(row.label),
                    },
                )
            )
        )
        counts["candidates"] += 1
    return found, counts


@dataclass(slots=True)
class _AttendeeGroup:
    """The attendee rows one (entity, normalized address) covers."""

    representative: AttendeeRow
    entity_id: str
    key: str = field(repr=False)
    rows: int = 0
    meetings: set[str] = field(default_factory=set)


def attendee_candidates(
    rows: Iterable[AttendeeRow], directory: EntityDirectory, exclude: frozenset[str] = frozenset()
) -> tuple[list[Candidate], Counter[str]]:
    """One candidate per (entity, address) held by exactly one entity (module docstring).

    In first-seen order, so with rows read newest meeting first the newest
    address leads and the representative is that address's newest row.
    """
    counts: Counter[str] = Counter()
    groups: dict[tuple[str, str], _AttendeeGroup] = {}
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
        group = groups.get((entity_id, key))
        if group is None:
            group = groups[(entity_id, key)] = _AttendeeGroup(row, entity_id, key)
        group.rows += 1
        group.meetings.add(row.meeting_id)
        counts["attendee_rows_matched"] += 1
    kind = EntityProposalKind.BIND_MEETING_ATTENDEE
    found = [
        Candidate(
            EntityProposalPayload.of(
                kind,
                {
                    "meeting_id": group.representative.meeting_id,
                    "attendee_id": group.representative.attendee_id,
                    "entity_id": group.entity_id,
                    "evidence_sha256": evidence_digest(kind, _EMAIL_RULE, group.key),
                    "attendee_count": str(group.rows),
                    "meeting_count": str(len(group.meetings)),
                },
            )
        )
        for group in groups.values()
    ]
    counts["candidates"] += len(found)
    return found, counts
