"""WP-PDI-14: recording association decisions (the operator CLI's service).

Every write appends one record to its slot's chain
(`domain.project_documents.association`): the new record supersedes the slot's
current head, inside one transaction holding the project's association lock.
Nothing is updated or deleted; a revocation is a superseding record with no
class. A decision identical to the slot's live head is `unchanged` and writes
nothing, so an import can be re-run (idempotent).

**Who may be named.** The subject project must be the Principal's own and hold
a PDI registration (else `not_found`, the reads' one answer). Every project in
`other_projects` must be the Principal's own project. Naming another project
never admits a document to it: its own registration, admission and grants
decide what it serves (the policy only restricts and labels).

**Proposals** (`propose`) come only from the deterministic helper
(`association.propose`) and are version-scoped `unresolved` records that never
change serving. An item with a live owner or operator decision is not proposed
again.

Reports are counts and closed codes only; the CLI prints them.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from my_pa.application.project_document_association_policy import (
    association_status,
    under_prefix,
)
from my_pa.contracts.ports import ProjectDocumentAssociationRepository
from my_pa.domain.project_documents.association import (
    MIN_EQUIVALENCE_PASSAGES,
    AssociationClass,
    AssociationError,
    AssociationRecord,
    Authority,
    BasisRef,
    DecidedBy,
    Equivalence,
    EvidencePassage,
    ImportedDecision,
    OtherProject,
    ProposalInput,
    Proposed,
    Scope,
    Target,
    excerpt_hash,
    heads,
    load_import,
    page_of,
    path_rule_excludes,
    path_rule_grants_control,
    propose,
    record_id_for,
    same_decision,
    slot_key,
    validate,
)
from my_pa.domain.project_documents.authority_scope import normalized_scope
from my_pa.domain.project_documents.catalog import PassageEvidence as ProjectDocumentPassage

__all__ = [
    "DEFAULT_EQUIVALENCE_THRESHOLD",
    "EQUIVALENCE_METHOD",
    "PROPAGATE_ACTOR",
    "PROPOSAL_ACTOR",
    "AssociationService",
    "Placement",
    "WriteReport",
    "decision_from",
    "scope_of",
]

#: The actor id of every deterministic proposal.
PROPOSAL_ACTOR: Final = "pdi-proposal-v1"
#: WP-PDI-18: the actor id of every equivalence proposal (`propagate`).
PROPAGATE_ACTOR: Final = "pdi-propagate-v1"
#: WP-PDI-18: the equivalence measurement `propagate` records.
EQUIVALENCE_METHOD: Final = "passage_sha256_coverage_v1"
#: The default and the floor of the equivalence threshold (a share of passage hashes).
DEFAULT_EQUIVALENCE_THRESHOLD: Final = 0.9
MIN_EQUIVALENCE_THRESHOLD: Final = 0.5
#: The most passages one document is measured over; a larger one is not measured.
MAX_EQUIVALENCE_PASSAGES: Final = 2000
APPENDED: Final = "appended"
UNCHANGED: Final = "unchanged"
NOTHING_TO_REVOKE: Final = "nothing_to_revoke"

type Session = Callable[[], AbstractContextManager[ProjectDocumentAssociationRepository]]


@dataclass(frozen=True, slots=True)
class Placement:
    """Where one decision lands in its chain: the outcome and the new record."""

    outcome: str
    record: AssociationRecord | None


@dataclass(slots=True)
class WriteReport:
    """A write command's counts (`outcomes`) and the ids it appended."""

    dry_run: bool
    outcomes: Counter[str] = field(default_factory=Counter)
    record_ids: list[str] = field(default_factory=list)

    def document(self) -> dict[str, object]:
        return {
            "dry_run": self.dry_run,
            "outcomes": dict(sorted(self.outcomes.items())),
            "appended": len(self.record_ids),
        }


def _place(
    store: ProjectDocumentAssociationRepository,
    principal_id: str,
    project_id: str,
    decision: ImportedDecision,
    now: datetime,
) -> Placement:
    slot = slot_key(project_id, decision.decided_by, decision.target)
    head = store.slot_head(principal_id, project_id, slot)
    if decision.association_class is None and (head is None or head.revoked):
        return Placement(NOTHING_TO_REVOKE, None)
    decided_at = decision.decided_at or now
    # A file-supplied time is bounded: never in the future, never before the
    # record it supersedes (so it cannot reorder a slot's chain or win a
    # cross-slot tie by forward-dating).
    if decided_at > now:
        raise AssociationError("decided_at_in_future")
    if head is not None and decided_at < head.decided_at:
        raise AssociationError("decided_at_before_predecessor")
    supersedes = None if head is None else head.record_id
    record = validate(
        AssociationRecord(
            record_id=record_id_for(slot, supersedes, decided_at),
            project_id=project_id,
            target=decision.target,
            association_class=decision.association_class,
            authority=decision.authority,
            authority_qualifier=decision.authority_qualifier,
            other_projects=decision.other_projects,
            basis=decision.basis,
            decided_by=decision.decided_by,
            actor_id=decision.actor_id,
            decided_at=decided_at,
            supersedes=supersedes,
            authority_scope=decision.authority_scope,
            scope_note=decision.scope_note,
            proposal_id=decision.proposal_id,
            evidence=decision.evidence,
            proposed=decision.proposed,
        )
    )
    if head is not None and not head.revoked and same_decision(head, record):
        return Placement(UNCHANGED, None)
    return Placement(APPENDED, record)


class AssociationService:
    """The operator's association commands over one store per transaction."""

    def __init__(self, session: Session, *, clock: Callable[[], datetime]) -> None:
        self._session = session
        self._clock = clock

    @staticmethod
    def _require(
        store: ProjectDocumentAssociationRepository,
        principal_id: str,
        project_id: str,
        others: Sequence[OtherProject] = (),
    ) -> None:
        if (
            not store.owns_project(principal_id, project_id)
            or store.registration(principal_id, project_id) is None
        ):
            raise AssociationError("not_found")
        for other in others:
            if not store.owns_project(principal_id, other.project_id):
                raise AssociationError("other_project_not_found")

    def apply(
        self,
        principal_id: str,
        project_id: str,
        decisions: Sequence[ImportedDecision],
        *,
        dry_run: bool,
    ) -> WriteReport:
        """Place every decision in its chain, all or nothing (one transaction).

        `dry_run` validates and reports the outcomes and writes nothing.
        """
        report = WriteReport(dry_run=dry_run)
        now = self._clock()
        with self._session() as store:
            self._require(store, principal_id, project_id)
            if not dry_run:
                store.lock_associations(principal_id, project_id)
            for decision in decisions:
                self._require(store, principal_id, project_id, decision.other_projects)
                if decision.target.scope is Scope.PATH_RULE and path_rule_excludes(
                    decision.association_class, decision.authority
                ):
                    # Owner decision D1: no folder-level exclusion; a path rule
                    # may only propose (`propose_by_prefix`).
                    raise AssociationError("path_rule_exclusion_refused")
                if decision.target.scope is Scope.PATH_RULE and path_rule_grants_control(
                    decision.authority, decision.other_projects
                ):
                    # D1 clarification: controlling is per document only.
                    raise AssociationError("path_rule_controlling_refused")
                placed = _place(store, principal_id, project_id, decision, now)
                if decision.proposal_id is not None:
                    _accepted_proposal(
                        store,
                        principal_id,
                        project_id,
                        decision,
                        changes=placed.record is not None,
                    )
                report.outcomes[placed.outcome] += 1
                if placed.record is not None:
                    report.record_ids.append(placed.record.record_id)
                    if not dry_run:
                        store.append_association(principal_id, placed.record)
        return report

    def import_file(self, principal_id: str, data: bytes, *, dry_run: bool) -> WriteReport:
        """A decisions file (`association.load_import`), validated then applied."""
        project_id, decisions = load_import(data)
        return self.apply(principal_id, project_id, decisions, dry_run=dry_run)

    def revoke(
        self,
        principal_id: str,
        project_id: str,
        *,
        decided_by: DecidedBy,
        target: Target,
        actor_id: str,
        note: str | None,
        dry_run: bool,
    ) -> WriteReport:
        """Revoke the live decision of one slot (a superseding record, no class)."""
        decision = ImportedDecision(
            target=target,
            association_class=None,
            authority=None,
            decided_by=decided_by,
            actor_id=actor_id,
            basis=() if note is None else (BasisRef("note", note),),
        )
        return self.apply(principal_id, project_id, [decision], dry_run=dry_run)

    def propose(
        self,
        principal_id: str,
        project_id: str,
        *,
        dry_run: bool,
        max_items: int = 5000,
        page: int = 200,
        passages_per_item: int = 20,
    ) -> WriteReport:
        """Deterministic `unresolved` proposals for this project's current items."""
        report = WriteReport(dry_run=dry_run)
        now = self._clock()
        with self._session() as store:
            self._require(store, principal_id, project_id)
            if not dry_run:
                store.lock_associations(principal_id, project_id)
            markers = store.project_markers(principal_id)
            subject = next((m for m in markers if m.project_id == project_id), None)
            if subject is None:
                raise AssociationError("not_found")
            others = [m for m in markers if m.project_id != project_id]
            after: tuple[str, str] | None = None
            scanned = 0
            while scanned < max_items:
                inputs = store.proposal_inputs(
                    principal_id,
                    project_id,
                    after=after,
                    limit=min(page, max_items - scanned),
                    passages_per_item=passages_per_item,
                )
                if not inputs:
                    break
                scanned += len(inputs)
                after = (inputs[-1].drive_id, inputs[-1].item_id)
                decided = {
                    (record.target.drive_id, record.target.item_id)
                    for record in heads(
                        store.association_heads(
                            principal_id,
                            project_id,
                            [(entry.drive_id, entry.item_id) for entry in inputs],
                        )
                    )
                    if record.project_id == project_id
                    and record.decided_by in (DecidedBy.OWNER, DecidedBy.OPERATOR)
                    and not record.revoked
                }
                for entry in inputs:
                    report.outcomes["scanned"] += 1
                    if (entry.drive_id, entry.item_id) in decided:
                        report.outcomes["already_decided"] += 1
                        continue
                    signal = propose(subject, others, entry)
                    if signal is None:
                        continue
                    decision = ImportedDecision(
                        target=Target(
                            Scope.VERSION, entry.drive_id, entry.item_id, entry.source_etag
                        ),
                        association_class=AssociationClass.UNRESOLVED,
                        authority=Authority.NONE,
                        decided_by=DecidedBy.PROPOSAL,
                        actor_id=PROPOSAL_ACTOR,
                        other_projects=tuple(
                            OtherProject(pid, AssociationClass.UNRESOLVED, Authority.NONE)
                            for pid in signal.other_projects
                        ),
                        basis=(
                            *(BasisRef("signal", code) for code in signal.signals),
                            *(BasisRef("passage", locator) for locator in signal.locators),
                        ),
                        # WP-PDI-18: each signalled passage by locator and hash only.
                        evidence=tuple(
                            EvidencePassage(
                                drive_id=entry.drive_id,
                                item_id=entry.item_id,
                                source_etag=entry.source_etag,
                                locator=locator,
                                excerpt_hash=excerpt_hash(text),
                                reviewer_id=PROPOSAL_ACTOR,
                                page=page_of(locator),
                                lineage=entry.version_key,
                            )
                            for locator, text in _first_passages(entry.passages, signal.locators)
                        ),
                    )
                    placed = _place(store, principal_id, project_id, decision, now)
                    report.outcomes[f"proposal_{placed.outcome}"] += 1
                    if placed.record is not None:
                        report.record_ids.append(placed.record.record_id)
                        if not dry_run:
                            store.append_association(principal_id, placed.record)
                if len(inputs) < page:
                    break
        return report

    def listing(self, principal_id: str, project_id: str) -> list[dict[str, object]]:
        """The live chain heads of this project (proposals and revocations included)."""
        with self._session() as store:
            self._require(store, principal_id, project_id)
            records = store.association_records(principal_id, project_id)
        return [record.document() for record in heads(records)]

    def history(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str | None
    ) -> list[dict[str, object]]:
        """Every record of one item (or one drive's rules), oldest first.

        Then, for an item, the live records of *other* projects that list this
        project in `other_projects` for it (`inherited: true`, with
        `source_project_id`): they apply here only when this project has no
        own decision that does (`association.resolve`).
        """
        with self._session() as store:
            self._require(store, principal_id, project_id)
            records = store.association_records(
                principal_id, project_id, drive_id=drive_id, item_id=item_id
            )
            inherited = (
                []
                if item_id is None
                else [
                    record
                    for record in heads(
                        store.association_heads(principal_id, project_id, [(drive_id, item_id)])
                    )
                    if record.project_id != project_id
                    and record.target.drive_id == drive_id
                    and record.target.item_id == item_id
                ]
            )
        live = {record.record_id for record in heads(records)}
        # WP-PDI-18: the whole chain -- each record's successor, and for a proposal
        # the decisions that accepted it (proposal -> evidence -> decision ->
        # supersession).
        successor = {r.supersedes: r.record_id for r in records if r.supersedes is not None}
        accepted: dict[str, list[str]] = {}
        for record in records:
            if record.proposal_id is not None:
                accepted.setdefault(record.proposal_id, []).append(record.record_id)
        return [
            {
                **record.document(),
                "live_head": record.record_id in live,
                "inherited": False,
                "superseded_by": successor.get(record.record_id),
                "accepted_by": accepted.get(record.record_id, [])
                if record.decided_by is DecidedBy.PROPOSAL
                else None,
            }
            for record in records
        ] + [
            {
                **record.document(),
                "live_head": True,
                "inherited": True,
                "source_project_id": record.project_id,
            }
            for record in inherited
        ]

    def propose_reviewed(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str,
        item_id: str,
        source_etag: str,
        locators: Sequence[str],
        reviewer_id: str,
        proposed: Proposed | None,
        note: str | None,
        dry_run: bool,
    ) -> WriteReport:
        """WP-PDI-18: a reviewer's proposal for one current version, with evidence.

        Each locator must name a captured passage of exactly that current
        version; it is recorded by locator, eTag, page, a 16-hex excerpt hash and
        its lineage (the content version key), never by its text. The proposal is
        `unresolved`/`none` like every proposal (it never changes serving);
        `proposed` is the decision it suggests to the owner.
        """
        if not locators:
            raise AssociationError("evidence_required")
        report = WriteReport(dry_run=dry_run)
        now = self._clock()
        with self._session() as store:
            self._require(store, principal_id, project_id)
            if not dry_run:
                store.lock_associations(principal_id, project_id)
            # The item's current selected passages (the guarded current read, never a
            # serving surface): a locator of another version is not found.
            current = store.current_item_passages(
                principal_id, project_id, drive_id, item_id, limit=MAX_EQUIVALENCE_PASSAGES
            )
            by_locator: dict[str, ProjectDocumentPassage] = {}
            for passage in current:
                if passage.source_etag == source_etag:
                    by_locator.setdefault(passage.locator, passage)
            evidence: list[EvidencePassage] = []
            for locator in dict.fromkeys(locators):
                cited = by_locator.get(locator)
                if cited is None:
                    raise AssociationError("evidence_locator_not_found")
                evidence.append(
                    EvidencePassage(
                        drive_id=drive_id,
                        item_id=item_id,
                        source_etag=source_etag,
                        locator=locator,
                        excerpt_hash=excerpt_hash(cited.text),
                        reviewer_id=reviewer_id,
                        page=page_of(locator),
                        lineage=cited.version_key,
                    )
                )
            decision = ImportedDecision(
                target=Target(Scope.VERSION, drive_id, item_id, source_etag),
                association_class=AssociationClass.UNRESOLVED,
                authority=Authority.NONE,
                decided_by=DecidedBy.PROPOSAL,
                actor_id=reviewer_id,
                basis=() if note is None else (BasisRef("note", note),),
                evidence=tuple(evidence),
                proposed=proposed,
            )
            placed = _place(store, principal_id, project_id, decision, now)
            report.outcomes[f"proposal_{placed.outcome}"] += 1
            if placed.record is not None:
                report.record_ids.append(placed.record.record_id)
                if not dry_run:
                    store.append_association(principal_id, placed.record)
        return report

    def propose_by_prefix(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str,
        path_prefix: str,
        reviewer_id: str,
        proposed: Proposed | None,
        note: str | None,
        dry_run: bool,
        max_items: int = 5000,
        page: int = 200,
    ) -> WriteReport:
        """Corrective cycle 2 (owner decision D1): a path prefix only *proposes*.

        Every current document of the project under `path_prefix` on `drive_id`
        with no live owner or operator decision gets its own `unresolved`
        proposal (the prefix recorded as its basis, `proposed` the suggestion),
        which the owner decides document by document. Nothing is decided and
        serving is unchanged: no path rule is written.
        """
        prefix = path_prefix.strip("/")
        if not prefix:
            raise AssociationError("path_prefix")
        report = WriteReport(dry_run=dry_run)
        now = self._clock()
        with self._session() as store:
            self._require(store, principal_id, project_id)
            if not dry_run:
                store.lock_associations(principal_id, project_id)
            after: tuple[str, str] | None = None
            scanned = 0
            while scanned < max_items:
                inputs = store.proposal_inputs(
                    principal_id,
                    project_id,
                    after=after,
                    limit=min(page, max_items - scanned),
                    passages_per_item=1,
                )
                if not inputs:
                    break
                scanned += len(inputs)
                after = (inputs[-1].drive_id, inputs[-1].item_id)
                # The policy point is the one place a prefix is matched.
                under = under_prefix(inputs, drive_id, prefix)
                decided = _decided_items(store, principal_id, project_id, under)
                for entry in under:
                    report.outcomes["under_prefix"] += 1
                    if (entry.drive_id, entry.item_id) in decided:
                        report.outcomes["already_decided"] += 1
                        continue
                    decision = ImportedDecision(
                        target=Target(
                            Scope.VERSION, entry.drive_id, entry.item_id, entry.source_etag
                        ),
                        association_class=AssociationClass.UNRESOLVED,
                        authority=Authority.NONE,
                        decided_by=DecidedBy.PROPOSAL,
                        actor_id=reviewer_id,
                        basis=(
                            BasisRef("path", prefix),
                            *(() if note is None else (BasisRef("note", note),)),
                        ),
                        proposed=proposed,
                    )
                    placed = _place(store, principal_id, project_id, decision, now)
                    report.outcomes[f"proposal_{placed.outcome}"] += 1
                    if placed.record is not None:
                        report.record_ids.append(placed.record.record_id)
                        if not dry_run:
                            store.append_association(principal_id, placed.record)
                if len(inputs) < page:
                    break
        return report

    def decide_proposal(
        self,
        principal_id: str,
        project_id: str,
        *,
        proposal_id: str,
        decided_by: DecidedBy,
        actor_id: str,
        scope: Scope = Scope.VERSION,
        association_class: AssociationClass | None = None,
        authority: Authority | None = None,
        qualifier: str | None = None,
        authority_scope: Sequence[str] | None = None,
        no_scope: bool = False,
        other_projects: Sequence[OtherProject] | None = None,
        scope_note: str | None = None,
        basis: Sequence[BasisRef] = (),
        dry_run: bool,
    ) -> WriteReport:
        """WP-PDI-18: decide an open proposal by its id (the decision links to it).

        The target is the proposal's document (its version, or with `scope` `item`
        the whole item). Corrective cycle 1 (B-3): the decision inherits every
        field the proposal suggests (`proposed`: class, authority, qualifier,
        scope and other projects). A stated field that differs from the
        suggestion is refused (`proposal_override_conflict`), except a scope that
        narrows: `authority_scope` a non-empty subset of the suggested scope, or
        `no_scope` when the suggestion has none or claims no controlling
        authority (removing a scope never widens a record that is not
        controlling). A scope is never dropped silently. A proposal with no
        suggestion needs a stated class and authority (`decision_required`).
        A proposal that is superseded or already accepted is refused
        (`proposal_not_open`, B-13).
        """
        if scope is Scope.PATH_RULE:
            raise AssociationError("proposal_target")
        if no_scope and authority_scope:
            raise AssociationError("proposal_override_conflict")
        with self._session() as store:
            self._require(store, principal_id, project_id)
            records = store.association_records(principal_id, project_id)
        proposal = next((r for r in records if r.record_id == proposal_id), None)
        if proposal is None or proposal.decided_by is not DecidedBy.PROPOSAL:
            raise AssociationError("proposal_not_found")
        if not _open(proposal, records):
            raise AssociationError("proposal_not_open")
        suggested = proposal.proposed
        stated_scope = None if authority_scope is None else scope_of(authority_scope)
        if suggested is None:
            if association_class is None or authority is None:
                raise AssociationError("decision_required")
            klass, level, chosen_qualifier = association_class, authority, qualifier
            chosen_scope = () if no_scope or stated_scope is None else stated_scope
            others = tuple(other_projects or ())
        else:
            conflicts = (
                association_class is not None
                and association_class is not suggested.association_class,
                authority is not None and authority is not suggested.authority,
                qualifier is not None and qualifier != suggested.authority_qualifier,
                other_projects is not None
                and _others(other_projects) != _others(suggested.other_projects),
                stated_scope is not None
                and not (stated_scope and set(stated_scope) <= set(suggested.authority_scope)),
                no_scope
                and bool(suggested.authority_scope)
                and suggested.authority is Authority.CONTROLLING,
            )
            if any(conflicts):
                raise AssociationError("proposal_override_conflict")
            klass, level = suggested.association_class, suggested.authority
            chosen_qualifier = suggested.authority_qualifier
            if no_scope:
                chosen_scope = ()
            elif stated_scope is not None:
                chosen_scope = stated_scope
            else:
                chosen_scope = suggested.authority_scope
            others = suggested.other_projects
        target = proposal.target
        decision = ImportedDecision(
            target=Target(
                scope,
                target.drive_id,
                target.item_id,
                target.source_etag if scope is Scope.VERSION else None,
            ),
            association_class=klass,
            authority=level,
            decided_by=decided_by,
            actor_id=actor_id,
            authority_qualifier=chosen_qualifier,
            other_projects=others,
            basis=tuple(basis),
            authority_scope=chosen_scope,
            scope_note=scope_note if chosen_scope else None,
            proposal_id=proposal.record_id,
        )
        return self.apply(principal_id, project_id, [decision], dry_run=dry_run)

    def propagate(
        self,
        principal_id: str,
        project_id: str,
        *,
        from_record: str,
        threshold: float = DEFAULT_EQUIVALENCE_THRESHOLD,
        dry_run: bool,
        max_items: int = 5000,
        page: int = 200,
    ) -> WriteReport:
        """WP-PDI-18: propose a decided document's decision for equivalent documents.

        Equivalence is measured, never guessed: the distinct SHA-256 hashes of
        each document's captured passages (whitespace collapsed) are compared,
        and `coverage = shared / max(source, candidate)` (the smaller of the two
        shares) must reach `threshold`. Each equivalent current document of this
        project with no live owner or operator decision gets one `unresolved`
        proposal carrying the measurement (`Equivalence`) and the source decision
        as its suggestion (`proposed`). Nothing is decided and serving is
        unchanged; no folder, name or path is consulted.
        """
        if not MIN_EQUIVALENCE_THRESHOLD <= threshold <= 1.0:
            raise AssociationError("threshold")
        bound = round(threshold, 4)
        report = WriteReport(dry_run=dry_run)
        now = self._clock()
        with self._session() as store:
            self._require(store, principal_id, project_id)
            if not dry_run:
                store.lock_associations(principal_id, project_id)
            source = _record(store, principal_id, project_id, from_record)
            live = {r.record_id for r in heads(store.association_records(principal_id, project_id))}
            if (
                source is None
                or source.record_id not in live
                or source.revoked
                or source.decided_by not in (DecidedBy.OWNER, DecidedBy.OPERATOR)
                or source.target.scope is Scope.PATH_RULE
                or source.association_class is None
                or source.authority is None
            ):
                raise AssociationError("source_not_a_decision")
            drive_id, item_id = source.target.drive_id, source.target.item_id or ""
            passages = store.current_item_passages(
                principal_id, project_id, drive_id, item_id, limit=MAX_EQUIVALENCE_PASSAGES + 1
            )
            etags = {passage.source_etag for passage in passages}
            if (
                not passages
                or len(etags) != 1
                or (source.target.source_etag is not None and etags != {source.target.source_etag})
                or len(passages) > MAX_EQUIVALENCE_PASSAGES
            ):
                raise AssociationError("source_not_measurable")
            source_etag = next(iter(etags))
            wanted = {_passage_hash(passage.text) for passage in passages}
            if len(wanted) < MIN_EQUIVALENCE_PASSAGES:
                raise AssociationError("source_too_small")
            suggested = Proposed(
                association_class=source.association_class,
                authority=source.authority,
                authority_qualifier=source.authority_qualifier,
                authority_scope=source.authority_scope,
                other_projects=source.other_projects,
            )
            after: tuple[str, str] | None = None
            scanned = 0
            while scanned < max_items:
                inputs = store.proposal_inputs(
                    principal_id,
                    project_id,
                    after=after,
                    limit=min(page, max_items - scanned),
                    passages_per_item=MAX_EQUIVALENCE_PASSAGES + 1,
                )
                if not inputs:
                    break
                scanned += len(inputs)
                after = (inputs[-1].drive_id, inputs[-1].item_id)
                decided = _decided_items(store, principal_id, project_id, inputs)
                for entry in inputs:
                    report.outcomes["scanned"] += 1
                    if (entry.drive_id, entry.item_id) == (drive_id, item_id):
                        continue
                    if (entry.drive_id, entry.item_id) in decided:
                        report.outcomes["already_decided"] += 1
                        continue
                    if not entry.passages or len(entry.passages) > MAX_EQUIVALENCE_PASSAGES:
                        report.outcomes["not_measurable"] += 1
                        continue
                    held = {_passage_hash(text) for _, text in entry.passages}
                    if len(held) < MIN_EQUIVALENCE_PASSAGES:
                        report.outcomes["too_few_passages"] += 1
                        continue
                    shared = len(wanted & held)
                    # Both directions: shared over the source's and over the
                    # candidate's own passages; the smaller must reach the bound.
                    coverage = round(min(shared / len(wanted), shared / len(held)), 4)
                    if coverage < bound:
                        report.outcomes["below_threshold"] += 1
                        continue
                    report.outcomes["equivalent"] += 1
                    decision = ImportedDecision(
                        target=Target(
                            Scope.VERSION, entry.drive_id, entry.item_id, entry.source_etag
                        ),
                        association_class=AssociationClass.UNRESOLVED,
                        authority=Authority.NONE,
                        decided_by=DecidedBy.PROPOSAL,
                        actor_id=PROPAGATE_ACTOR,
                        basis=(BasisRef("signal", "equivalent_to_decided"),),
                        evidence=(
                            Equivalence(
                                source_record_id=source.record_id,
                                source_drive_id=drive_id,
                                source_item_id=item_id,
                                source_etag=source_etag,
                                source_passages=len(wanted),
                                candidate_passages=len(held),
                                shared_passages=shared,
                                coverage=coverage,
                                threshold=bound,
                                method=EQUIVALENCE_METHOD,
                            ),
                        ),
                        proposed=suggested,
                    )
                    placed = _place(store, principal_id, project_id, decision, now)
                    report.outcomes[f"proposal_{placed.outcome}"] += 1
                    if placed.record is not None:
                        report.record_ids.append(placed.record.record_id)
                        if not dry_run:
                            store.append_association(principal_id, placed.record)
                if len(inputs) < page:
                    break
        return report

    def status(self, principal_id: str, project_id: str) -> dict[str, object]:
        """PLAT-18 counts (`association_status`)."""
        with self._session() as store:
            self._require(store, principal_id, project_id)
            return association_status(store, principal_id=principal_id, project_id=project_id)


def _passage_hash(text: str) -> str:
    """The full SHA-256 of a passage's text, whitespace collapsed (in memory only)."""
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


def _first_passages(
    passages: Sequence[tuple[str, str]], locators: Sequence[str]
) -> list[tuple[str, str]]:
    """The first passage at each locator, in `locators` order."""
    found: dict[str, str] = {}
    for locator, text in passages:
        found.setdefault(locator, text)
    return [(locator, found[locator]) for locator in locators if locator in found]


def _record(
    store: ProjectDocumentAssociationRepository,
    principal_id: str,
    project_id: str,
    record_id: str,
) -> AssociationRecord | None:
    return next(
        (
            r
            for r in store.association_records(principal_id, project_id)
            if r.record_id == record_id
        ),
        None,
    )


def _others(others: Sequence[OtherProject]) -> list[tuple[str, str, str]]:
    return sorted((o.project_id, o.association_class.value, o.authority.value) for o in others)


def _open(proposal: AssociationRecord, records: Sequence[AssociationRecord]) -> bool:
    """A proposal is open while it is its slot's head and no decision accepted it."""
    return not any(
        record.supersedes == proposal.record_id or record.proposal_id == proposal.record_id
        for record in records
    )


def _accepted_proposal(
    store: ProjectDocumentAssociationRepository,
    principal_id: str,
    project_id: str,
    decision: ImportedDecision,
    *,
    changes: bool,
) -> None:
    """A decision may name only a proposal of this project about its own document.

    Corrective cycle 2: a decision that changes anything (not an unchanged
    re-import) must also name an open proposal (`proposal_not_open`) and follow
    its suggestion with the rules of `decide --proposal`
    (`proposal_override_conflict`), from a decisions file as from the CLI.
    """
    proposal_id = decision.proposal_id
    assert proposal_id is not None  # noqa: S101
    records = store.association_records(principal_id, project_id)
    proposal = next((r for r in records if r.record_id == proposal_id), None)
    if proposal is None or proposal.decided_by is not DecidedBy.PROPOSAL:
        raise AssociationError("proposal_not_found")
    target = decision.target
    if (
        target.scope is Scope.PATH_RULE
        or target.drive_id != proposal.target.drive_id
        or target.item_id != proposal.target.item_id
        or (target.scope is Scope.VERSION and target.source_etag != proposal.target.source_etag)
    ):
        raise AssociationError("proposal_target_mismatch")
    if not changes:
        return
    if not _open(proposal, records):
        raise AssociationError("proposal_not_open")
    if proposal.proposed is not None and not _follows(proposal.proposed, decision):
        raise AssociationError("proposal_override_conflict")


def _follows(suggested: Proposed, decision: ImportedDecision) -> bool:
    """Whether `decision` is the suggestion, or narrows only its scope."""
    scope = set(decision.authority_scope)
    if decision.authority_scope:
        scope_ok = scope <= set(suggested.authority_scope)
    else:
        scope_ok = not suggested.authority_scope or suggested.authority is not Authority.CONTROLLING
    return (
        decision.association_class is suggested.association_class
        and decision.authority is suggested.authority
        and decision.authority_qualifier == suggested.authority_qualifier
        and _others(decision.other_projects) == _others(suggested.other_projects)
        and scope_ok
    )


def _decided_items(
    store: ProjectDocumentAssociationRepository,
    principal_id: str,
    project_id: str,
    inputs: Sequence[ProposalInput],
) -> set[tuple[str, str | None]]:
    return {
        (record.target.drive_id, record.target.item_id)
        for record in heads(
            store.association_heads(
                principal_id, project_id, [(entry.drive_id, entry.item_id) for entry in inputs]
            )
        )
        if record.project_id == project_id
        and record.decided_by in (DecidedBy.OWNER, DecidedBy.OPERATOR)
        and not record.revoked
    }


def decision_from(
    *,
    scope: Scope,
    drive_id: str,
    item_id: str | None,
    source_etag: str | None,
    path_prefix: str | None,
    association_class: AssociationClass,
    authority: Authority,
    decided_by: DecidedBy,
    actor_id: str,
    qualifier: str | None = None,
    other_projects: Sequence[OtherProject] = (),
    basis: Sequence[BasisRef] = (),
    authority_scope: Sequence[str] = (),
    scope_note: str | None = None,
) -> ImportedDecision:
    """One CLI `decide` as a decision (validated when placed)."""
    return ImportedDecision(
        target=Target(scope, drive_id, item_id, source_etag, path_prefix),
        association_class=association_class,
        authority=authority,
        decided_by=decided_by,
        actor_id=actor_id,
        authority_qualifier=qualifier,
        other_projects=tuple(other_projects),
        basis=tuple(basis),
        authority_scope=scope_of(authority_scope),
        scope_note=scope_note,
    )


def scope_of(values: Sequence[str]) -> tuple[str, ...]:
    """WP-PDI-18: an operator's scope areas in canonical order, or `authority_scope`."""
    try:
        return normalized_scope(values)
    except ValueError:
        raise AssociationError("authority_scope") from None
