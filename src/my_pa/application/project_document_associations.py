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

from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from my_pa.application.project_document_association_policy import association_status
from my_pa.contracts.ports import ProjectDocumentAssociationRepository
from my_pa.domain.project_documents.association import (
    AssociationClass,
    AssociationError,
    AssociationRecord,
    Authority,
    BasisRef,
    DecidedBy,
    ImportedDecision,
    OtherProject,
    Scope,
    Target,
    heads,
    load_import,
    propose,
    record_id_for,
    same_decision,
    slot_key,
    validate,
)

__all__ = [
    "PROPOSAL_ACTOR",
    "AssociationService",
    "Placement",
    "WriteReport",
    "decision_from",
]

#: The actor id of every deterministic proposal.
PROPOSAL_ACTOR: Final = "pdi-proposal-v1"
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
                placed = _place(store, principal_id, project_id, decision, now)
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
        return [
            {**record.document(), "live_head": record.record_id in live, "inherited": False}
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

    def status(self, principal_id: str, project_id: str) -> dict[str, object]:
        """PLAT-18 counts (`association_status`)."""
        with self._session() as store:
            self._require(store, principal_id, project_id)
            return association_status(store, principal_id=principal_id, project_id=project_id)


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
    )
