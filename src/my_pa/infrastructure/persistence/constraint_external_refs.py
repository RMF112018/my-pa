"""Persistence for the log-row to Constraint pairing (WP-CEREF).

Four functions over one `Connection`, called by `SqlConstraintManagementRepository`
inside its unit of work, so every one runs in the request's transaction and the
commit or rollback is the unit of work's. Each is partitioned by the caller's
Principal and answers an absent or foreign row as absent.

A pairing joins `external_row_key` (a key the owner of an external log issues)
within an `external_scope` (one workbook) to a Constraint. It is retired, never
deleted; two partial unique indexes over live pairings make a row key and a
Constraint each pair at most once per scope.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import and_, insert, select, tuple_, update
from sqlalchemy.engine import Connection, Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import Join, Select

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_controls.external_ref import (
    ExternalRefBindOutcome,
    ExternalRefOrigin,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    constraint_external_refs as refs,
)
from my_pa.infrastructure.persistence.tables import (
    project_constraints,
)

__all__ = [
    "bind_external_refs",
    "list_external_refs",
    "resolve_external_refs",
    "unbind_external_ref",
]

#: The one external system a pairing can name today.
_KIND: Final = "excel_workbook"


def _joined() -> Join:
    return refs.join(
        project_constraints,
        and_(
            matching_partition_criterion(project_constraints, refs),
            project_constraints.c.constraint_id == refs.c.constraint_id,
        ),
    )


def _columns() -> list[Any]:
    return [
        refs.c.external_ref_id,
        refs.c.project_id,
        refs.c.constraint_id,
        refs.c.external_kind,
        refs.c.external_scope,
        refs.c.external_row_key,
        refs.c.external_row_label,
        refs.c.origin,
        refs.c.version,
        refs.c.created_at,
        refs.c.retired_at,
        project_constraints.c.constraint_code,
        project_constraints.c.description.label("constraint_title"),
        project_constraints.c.lifecycle_state.label("constraint_state"),
        project_constraints.c.due_date.label("constraint_due_date"),
    ]


def _select() -> Select[tuple[Any, ...]]:
    return select(*_columns()).select_from(_joined())


def _ref(row: Row[Any]) -> dict[str, object]:
    mapping = row._mapping
    return {
        "external_ref_id": mapping["external_ref_id"],
        "project_id": mapping["project_id"],
        "external_kind": mapping["external_kind"],
        "external_scope": mapping["external_scope"],
        "external_row_key": mapping["external_row_key"],
        "external_row_label": mapping["external_row_label"],
        "origin": mapping["origin"],
        "version": mapping["version"],
        "created_at": mapping["created_at"],
        "retired_at": mapping["retired_at"],
        "constraint": {
            "constraint_id": mapping["constraint_id"],
            "constraint_code": mapping["constraint_code"],
            "title": mapping["constraint_title"],
            "state": mapping["constraint_state"],
            "due_date": mapping["constraint_due_date"],
        },
    }


def list_external_refs(
    connection: Connection,
    principal_id: str,
    project_id: str,
    *,
    external_scope: str | None,
    constraint_id: str | None,
    include_retired: bool,
    limit: int,
    cursor: str | None,
) -> dict[str, object] | None:
    """One keyset page of the Project's pairings, or `None` for a cursor that names none."""
    context = capture_context(principal_id)
    statement = principal_scoped(_select(), refs, context).where(
        refs.c.project_id == project_id, refs.c.external_kind == _KIND
    )
    if external_scope is not None:
        statement = statement.where(refs.c.external_scope == external_scope)
    if constraint_id is not None:
        statement = statement.where(refs.c.constraint_id == constraint_id)
    if not include_retired:
        statement = statement.where(refs.c.retired_at.is_(None))
    if cursor is not None:
        anchor = connection.execute(
            principal_scoped(
                select(refs.c.external_row_key, refs.c.external_ref_id), refs, context
            ).where(refs.c.project_id == project_id, refs.c.external_ref_id == cursor)
        ).one_or_none()
        if anchor is None:
            return None
        statement = statement.where(
            tuple_(refs.c.external_row_key, refs.c.external_ref_id)
            > tuple_(anchor.external_row_key, anchor.external_ref_id)
        )
    rows = connection.execute(
        statement.order_by(refs.c.external_row_key, refs.c.external_ref_id).limit(limit + 1)
    ).all()
    page = rows[:limit]
    return {
        "external_refs": [_ref(row) for row in page],
        "next_cursor": page[-1].external_ref_id if len(rows) > limit else None,
    }


def resolve_external_refs(
    connection: Connection,
    principal_id: str,
    project_id: str,
    external_scope: str,
    row_keys: Sequence[str],
) -> list[dict[str, object]]:
    """The live pairing of each requested row key, in request order, or `bound: false`."""
    keys = list(dict.fromkeys(row_keys))
    rows = connection.execute(
        principal_scoped(_select(), refs, capture_context(principal_id)).where(
            refs.c.project_id == project_id,
            refs.c.external_kind == _KIND,
            refs.c.external_scope == external_scope,
            refs.c.external_row_key.in_(keys),
            refs.c.retired_at.is_(None),
        )
    ).all()
    by_key = {row.external_row_key: row for row in rows}
    answers: list[dict[str, object]] = []
    for key in keys:
        found = by_key.get(key)
        if found is None:
            answers.append({"external_row_key": key, "bound": False})
        else:
            answers.append({"external_row_key": key, "bound": True, "external_ref": _ref(found)})
    return answers


def _live_by_key(
    connection: Connection, principal_id: str, project_id: str, scope: str, key: str
) -> Row[Any] | None:
    return connection.execute(
        principal_scoped(_select(), refs, capture_context(principal_id)).where(
            refs.c.project_id == project_id,
            refs.c.external_kind == _KIND,
            refs.c.external_scope == scope,
            refs.c.external_row_key == key,
            refs.c.retired_at.is_(None),
        )
    ).one_or_none()


def _live_by_constraint(
    connection: Connection, principal_id: str, project_id: str, scope: str, constraint_id: str
) -> Row[Any] | None:
    return connection.execute(
        principal_scoped(_select(), refs, capture_context(principal_id)).where(
            refs.c.project_id == project_id,
            refs.c.external_kind == _KIND,
            refs.c.external_scope == scope,
            refs.c.constraint_id == constraint_id,
            refs.c.retired_at.is_(None),
        )
    ).one_or_none()


def _constraint_exists(
    connection: Connection, principal_id: str, project_id: str, constraint_id: str
) -> bool:
    return (
        connection.execute(
            principal_scoped(
                select(project_constraints.c.constraint_id),
                project_constraints,
                capture_context(principal_id),
            ).where(
                project_constraints.c.project_id == project_id,
                project_constraints.c.constraint_id == constraint_id,
            )
        ).first()
        is not None
    )


def bind_external_refs(
    connection: Connection,
    principal_id: str,
    project_id: str,
    external_scope: str,
    bindings: Sequence[Mapping[str, object]],
    *,
    origin: ExternalRefOrigin,
    at: datetime,
) -> list[dict[str, object]]:
    """Pair each log row with its Constraint; one disposition per pairing, in request order.

    A refusal stands for its own pairing and never rolls back the others. A race
    that reaches a unique index is reported as the same refusal a sequential
    bind would have produced, from a savepoint, so it cannot poison the batch.
    """
    answers: list[dict[str, object]] = []
    for binding in bindings:
        key = str(binding["external_row_key"])
        constraint_id = str(binding["constraint_id"])
        label = binding.get("external_row_label")
        answer: dict[str, object] = {"external_row_key": key, "constraint_id": constraint_id}

        if not _constraint_exists(connection, principal_id, project_id, constraint_id):
            answer["outcome"] = ExternalRefBindOutcome.CONSTRAINT_NOT_FOUND.value
            answers.append(answer)
            continue
        taken = _live_by_key(connection, principal_id, project_id, external_scope, key)
        if taken is not None:
            same = taken.constraint_id == constraint_id
            answer["outcome"] = (
                ExternalRefBindOutcome.UNCHANGED if same else ExternalRefBindOutcome.ROW_KEY_TAKEN
            ).value
            answer["external_ref_id"] = taken.external_ref_id
            if not same:
                answer["existing_constraint_id"] = taken.constraint_id
            answers.append(answer)
            continue
        paired = _live_by_constraint(
            connection, principal_id, project_id, external_scope, constraint_id
        )
        if paired is not None:
            answer["outcome"] = ExternalRefBindOutcome.CONSTRAINT_ALREADY_BOUND.value
            answer["external_ref_id"] = paired.external_ref_id
            answer["existing_row_key"] = paired.external_row_key
            answers.append(answer)
            continue

        ref_id = issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF)
        values = principal_bound_values(
            {
                "external_ref_id": ref_id,
                "project_id": project_id,
                "constraint_id": constraint_id,
                "external_kind": _KIND,
                "external_scope": external_scope,
                "external_row_key": key,
                "external_row_label": label,
                "origin": origin.value,
                "version": 1,
                "created_at": at,
                "updated_at": at,
            },
            refs,
            capture_context(principal_id),
        )
        try:
            with connection.begin_nested():
                connection.execute(insert(refs).values(values))
        except IntegrityError:
            # A concurrent bind took the key or the Constraint after the reads
            # above. Report what a sequential bind would have found.
            raced = _live_by_key(connection, principal_id, project_id, external_scope, key)
            if raced is not None and raced.constraint_id == constraint_id:
                answer["outcome"] = ExternalRefBindOutcome.UNCHANGED.value
                answer["external_ref_id"] = raced.external_ref_id
            elif raced is not None:
                answer["outcome"] = ExternalRefBindOutcome.ROW_KEY_TAKEN.value
                answer["existing_constraint_id"] = raced.constraint_id
            else:
                answer["outcome"] = ExternalRefBindOutcome.CONSTRAINT_ALREADY_BOUND.value
            answers.append(answer)
            continue
        answer["outcome"] = ExternalRefBindOutcome.CREATED.value
        answer["external_ref_id"] = ref_id
        answers.append(answer)
    return answers


def unbind_external_ref(
    connection: Connection,
    principal_id: str,
    external_ref_id: str,
    expected_version: int,
    *,
    at: datetime,
) -> dict[str, object] | None:
    """Retire one pairing: `None` if absent, `ValueError` on a stale version.

    Already retired is `unchanged` when the caller's version is not newer than
    the stored one, which makes a replayed `unbind` harmless.
    """
    context = capture_context(principal_id)
    locked = connection.execute(
        principal_scoped(select(refs.c.version, refs.c.retired_at), refs, context)
        .where(refs.c.external_ref_id == external_ref_id)
        .with_for_update()
    ).one_or_none()
    if locked is None:
        return None
    if locked.retired_at is not None:
        if expected_version > locked.version:
            raise ValueError("a pairing's version is stale")
        disposition = "unchanged"
    else:
        if locked.version != expected_version:
            raise ValueError("a pairing's version is stale")
        connection.execute(
            update(refs)
            .where(partition_criterion(refs, context), refs.c.external_ref_id == external_ref_id)
            .values(retired_at=at, updated_at=at, version=locked.version + 1)
        )
        disposition = "retired"
    row = connection.execute(
        principal_scoped(_select(), refs, context).where(refs.c.external_ref_id == external_ref_id)
    ).one()
    return {"disposition": disposition, "external_ref": _ref(row)}
