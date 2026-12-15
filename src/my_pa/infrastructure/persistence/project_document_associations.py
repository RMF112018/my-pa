"""WP-PDI-14: the association records' rows and live-head reads (revision `9c4e2a7f1b3d`).

`project_document_associations` is append-only (its triggers refuse `UPDATE`,
`DELETE` and `TRUNCATE`). A record is a chain *head* while no record of its
Principal and project supersedes it; the partial unique indexes keep each slot
one linear chain.

Every statement here is partitioned by the Principal (`partition_criterion` on
the caller's capture context, joins through `matching_partition_criterion`) and,
except the cross-project read below, by the subject project. The cross-project
read is the Principal's own records of *other* projects that name the subject
project in `other_projects`; it only ever labels a document the subject's own
scoped catalog read already produced (the policy never widens; see
`application.project_document_association_policy`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, cast

from sqlalchemy import ColumnElement, Table, and_, false, literal, null, or_, select, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection, Row

from my_pa.domain.project_documents.association import (
    AssociationClass,
    AssociationRecord,
    Authority,
    BasisRef,
    DecidedBy,
    Equivalence,
    Evidence,
    EvidencePassage,
    OtherProject,
    Proposed,
    Scope,
    Target,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
)
from my_pa.infrastructure.persistence.tables import project_document_associations

__all__ = [
    "associations",
    "evidence_of",
    "live_association_heads",
    "live_head",
    "record_of",
    "record_values",
]

associations: Final = project_document_associations
_SUCCESSOR: Final = cast(Table, associations.alias("successor"))
#: At most this many keys per `IN` list.
_KEY_BATCH: Final = 500


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _opt(value: object) -> str | None:
    return value if isinstance(value, str) else None


def evidence_of(value: object) -> tuple[Evidence, ...]:
    """WP-PDI-18: the stored `evidence` array as domain entries (unknown kinds dropped)."""
    found: list[Evidence] = []
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("kind") == "passage":
            page = entry.get("page")
            found.append(
                EvidencePassage(
                    drive_id=str(entry.get("drive_id")),
                    item_id=str(entry.get("item_id")),
                    source_etag=str(entry.get("source_etag")),
                    locator=str(entry.get("locator")),
                    excerpt_hash=str(entry.get("excerpt_hash")),
                    reviewer_id=str(entry.get("reviewer_id")),
                    page=page if isinstance(page, int) else None,
                    lineage=_opt(entry.get("lineage")),
                )
            )
        elif entry.get("kind") == "equivalence":
            coverage, threshold = entry.get("coverage"), entry.get("threshold")
            found.append(
                Equivalence(
                    source_record_id=str(entry.get("source_record_id")),
                    source_drive_id=str(entry.get("source_drive_id")),
                    source_item_id=str(entry.get("source_item_id")),
                    source_etag=str(entry.get("source_etag")),
                    source_passages=_int(entry.get("source_passages")),
                    candidate_passages=_int(entry.get("candidate_passages")),
                    shared_passages=_int(entry.get("shared_passages")),
                    coverage=float(coverage) if isinstance(coverage, int | float) else 0.0,
                    threshold=float(threshold) if isinstance(threshold, int | float) else 0.0,
                    method=str(entry.get("method")),
                )
            )
    return tuple(found)


def _proposed_of(value: object) -> Proposed | None:
    if not isinstance(value, Mapping):
        return None
    scope = value.get("authority_scope")
    others = value.get("other_projects")
    return Proposed(
        association_class=AssociationClass(str(value["association_class"])),
        authority=Authority(str(value["authority"])),
        authority_qualifier=_opt(value.get("authority_qualifier")),
        authority_scope=tuple(str(area) for area in scope) if isinstance(scope, list) else (),
        other_projects=tuple(
            OtherProject(
                project_id=str(other["project_id"]),
                association_class=AssociationClass(str(other["association_class"])),
                authority=Authority(str(other["authority"])),
            )
            for other in (others if isinstance(others, list) else [])
            if isinstance(other, Mapping)
        ),
    )


def record_of(row: Row[Any]) -> AssociationRecord:
    """One stored row as the domain record."""
    others = row.other_projects if isinstance(row.other_projects, list) else []
    basis = row.basis if isinstance(row.basis, list) else []
    return AssociationRecord(
        record_id=row.record_id,
        project_id=row.project_id,
        target=Target(
            scope=Scope(row.scope),
            drive_id=row.drive_id,
            item_id=row.item_id,
            source_etag=row.source_etag,
            path_prefix=row.path_prefix,
        ),
        association_class=None
        if row.association_class is None
        else AssociationClass(row.association_class),
        authority=None if row.authority is None else Authority(row.authority),
        authority_qualifier=row.authority_qualifier,
        other_projects=tuple(
            OtherProject(
                project_id=str(other["project_id"]),
                association_class=AssociationClass(str(other["association_class"])),
                authority=Authority(str(other["authority"])),
            )
            for other in others
            if isinstance(other, Mapping)
        ),
        basis=tuple(
            BasisRef(kind=str(ref["kind"]), value=str(ref["value"]))
            for ref in basis
            if isinstance(ref, Mapping)
        ),
        decided_by=DecidedBy(row.decided_by),
        actor_id=row.actor_id,
        decided_at=row.decided_at,
        supersedes=row.supersedes,
        authority_scope=tuple(row.authority_scope or ()),
        scope_note=row.scope_note,
        proposal_id=row.proposal_id,
        evidence=evidence_of(row.evidence),
        proposed=_proposed_of(row.proposed),
    )


def record_values(record: AssociationRecord) -> dict[str, object]:
    """One record's INSERT values, without the partition column."""
    target = record.target
    return {
        "project_id": record.project_id,
        "record_id": record.record_id,
        "slot_key": record.slot,
        "scope": target.scope.value,
        "drive_id": target.drive_id,
        "item_id": target.item_id,
        "source_etag": target.source_etag,
        "path_prefix": target.path_prefix,
        "association_class": None
        if record.association_class is None
        else record.association_class.value,
        "authority": None if record.authority is None else record.authority.value,
        "authority_qualifier": record.authority_qualifier,
        "other_projects": [other.document() for other in record.other_projects],
        "basis": [ref.document() for ref in record.basis],
        "decided_by": record.decided_by.value,
        "actor_id": record.actor_id,
        "decided_at": record.decided_at,
        "supersedes": record.supersedes,
        "authority_scope": list(record.authority_scope) or None,
        "scope_note": record.scope_note,
        "proposal_id": record.proposal_id,
        "evidence": [entry.document() for entry in record.evidence],
        # SQL NULL, never a JSON `null` (the column's CHECK reads SQL NULL).
        "proposed": null() if record.proposed is None else record.proposed.document(),
    }


def live_head() -> ColumnElement[bool]:
    """Correlated: no record of the same Principal and project supersedes this one."""
    s = _SUCCESSOR
    return ~(
        select(s.c.record_id)
        .where(
            matching_partition_criterion(s, associations),
            s.c.project_id == associations.c.project_id,
            s.c.supersedes == associations.c.record_id,
        )
        .correlate_except(s)
        .exists()
    )


def _names(project_id: str) -> ColumnElement[bool]:
    """`other_projects` lists `project_id`."""
    return associations.c.other_projects.op("@>")(
        literal([{"project_id": project_id}], type_=JSONB)
    )


def live_association_heads(
    connection: Connection,
    principal_id: str,
    project_id: str,
    keys: Sequence[tuple[str, str]] | None,
) -> list[AssociationRecord]:
    """The port's `association_heads` (`ProjectDocumentReadRepository`)."""
    a = associations
    mine = partition_criterion(a, capture_context(principal_id))
    found: list[AssociationRecord] = []
    if keys is None:
        statement = select(a).where(
            mine, live_head(), or_(a.c.project_id == project_id, _names(project_id))
        )
        return [record_of(row) for row in connection.execute(statement.order_by(a.c.record_id))]
    rules = select(a).where(
        mine, live_head(), a.c.project_id == project_id, a.c.scope == Scope.PATH_RULE.value
    )
    found.extend(record_of(row) for row in connection.execute(rules.order_by(a.c.record_id)))
    listed = sorted(set(keys))
    for start in range(0, len(listed), _KEY_BATCH):
        batch = listed[start : start + _KEY_BATCH]
        keyed = (
            tuple_(a.c.drive_id, a.c.item_id).in_(
                [tuple_(literal(d), literal(i)) for d, i in batch]
            )
            if batch
            else false()
        )
        statement = select(a).where(
            mine,
            live_head(),
            a.c.scope != Scope.PATH_RULE.value,
            keyed,
            or_(
                a.c.project_id == project_id,
                and_(a.c.project_id != project_id, _names(project_id)),
            ),
        )
        found.extend(
            record_of(row) for row in connection.execute(statement.order_by(a.c.record_id))
        )
    return found
