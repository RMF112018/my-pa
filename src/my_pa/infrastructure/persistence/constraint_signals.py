"""Persistence for constraint signals (WP-CSIG).

Functions over one `Connection`, called by `SqlConstraintManagementRepository`
inside its unit of work, so every one runs in the request's (or the sweep's)
transaction. Each is partitioned by the caller's Principal and answers an absent
or foreign row as absent.

Three groups: **the sweep's reads** (the open Constraints it matches against and
the mail and meeting-note versions it has not read yet), **the sweep's writes**
(a signal upserted only while it is `new`, and the scan record), and **the
client's** `list` and `review`. A decided signal is never rewritten by the
sweep, which is what makes a dismissal permanent.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import (
    Table,
    and_,
    delete,
    false,
    func,
    insert,
    literal_column,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import ColumnElement, Select

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_controls.signals import (
    ConstraintFacts,
    ItemKind,
    SignalHit,
    SignalKind,
    SignalState,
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
    communication_messages as messages,
)
from my_pa.infrastructure.persistence.tables import (
    constraint_external_refs,
    constraint_signal_scans,
    constraint_signals,
    meeting_note_versions,
    project_constraint_evidence_links,
    project_constraint_history,
    project_constraints,
)
from my_pa.infrastructure.persistence.tables import (
    meetings as meetings_table,
)

__all__ = [
    "list_signals",
    "open_constraint_facts",
    "record_scan",
    "retire_expired_stale_signals",
    "retire_stale_signals",
    "review_signals",
    "thread_scores",
    "unscanned_messages",
    "unscanned_notes",
    "upsert_signal",
]

sigs = constraint_signals
scans = constraint_signal_scans

#: The states a Constraint is matched against: the ones still being worked.
_OPEN_STATES: Final = ("identified", "in_progress", "on_hold")
_ITEM_NUMBER: Final = re.compile(r"^xl:(\d+\.\d+)$")
_REVIEW_CONTEXT: Final = "constraint_signal_confirmed"


# --- the sweep's reads ---------------------------------------------------------------


def open_constraint_facts(
    connection: Connection, principal_id: str
) -> dict[str, list[ConstraintFacts]]:
    """The Principal's still-open Constraints by Project, with their paired log item numbers."""
    context = capture_context(principal_id)
    rows = connection.execute(
        principal_scoped(
            select(
                project_constraints.c.project_id,
                project_constraints.c.constraint_id,
                project_constraints.c.constraint_code,
                project_constraints.c.description,
                project_constraints.c.reference,
            ),
            project_constraints,
            context,
        ).where(
            project_constraints.c.lifecycle_state.in_(_OPEN_STATES),
            project_constraints.c.project_id.is_not(None),
            project_constraints.c.description.is_not(None),
        )
    ).all()
    refs = connection.execute(
        principal_scoped(
            select(
                constraint_external_refs.c.constraint_id,
                constraint_external_refs.c.external_row_key,
            ),
            constraint_external_refs,
            context,
        ).where(constraint_external_refs.c.retired_at.is_(None))
    ).all()
    numbers: dict[str, list[str]] = defaultdict(list)
    for ref in refs:
        found = _ITEM_NUMBER.match(ref.external_row_key)
        if found:
            numbers[ref.constraint_id].append(found.group(1))
    by_project: dict[str, list[ConstraintFacts]] = defaultdict(list)
    for row in rows:
        by_project[row.project_id].append(
            ConstraintFacts(
                constraint_id=row.constraint_id,
                code=row.constraint_code,
                description=row.description,
                reference=row.reference,
                item_numbers=tuple(sorted(numbers.get(row.constraint_id, ()))),
            )
        )
    return dict(by_project)


def _unscanned(
    statement: Select[Any], digest: ColumnElement[str], rule_version: str
) -> Select[Any]:
    return statement.where(
        or_(
            scans.c.item_ref.is_(None),
            scans.c.rule_version != rule_version,
            scans.c.content_digest != digest,
        )
    )


def unscanned_messages(
    connection: Connection,
    principal_id: str,
    *,
    rule_version: str,
    since: datetime,
    limit: int,
) -> list[Row[Any]]:
    """Mail the sweep has not read under this rule version, oldest first, within the window."""
    digest = func.coalesce(
        messages.c.search_text_sha256,
        func.encode(
            func.sha256(func.convert_to(func.coalesce(messages.c.subject, ""), "UTF8")), "hex"
        ),
    )
    joined = messages.outerjoin(
        scans,
        and_(
            matching_partition_criterion(scans, messages),
            scans.c.item_kind == ItemKind.COMMUNICATION_MESSAGE.value,
            scans.c.item_ref == messages.c.message_id,
        ),
    )
    statement = principal_scoped(
        select(
            messages.c.message_id,
            messages.c.conversation_id,
            messages.c.subject,
            messages.c.search_text,
            digest.label("digest"),
            messages.c.message_time,
        ).select_from(joined),
        messages,
        capture_context(principal_id),
    ).where(messages.c.message_time >= since)
    statement = _unscanned(statement, digest, rule_version)
    return list(
        connection.execute(
            statement.order_by(messages.c.message_time, messages.c.message_id).limit(limit)
        ).all()
    )


def unscanned_notes(
    connection: Connection,
    principal_id: str,
    *,
    rule_version: str,
    since: datetime,
    limit: int,
) -> list[Row[Any]]:
    """The current note version of each meeting the sweep has not read under this rule version."""
    other = meeting_note_versions.alias("other_versions")
    latest = (
        select(func.max(other.c.version_number))
        .where(
            matching_partition_criterion(cast(Table, other), meetings_table),
            other.c.meeting_id == meetings_table.c.meeting_id,
        )
        .scalar_subquery()
    )
    joined = meeting_note_versions.join(
        meetings_table,
        and_(
            matching_partition_criterion(meetings_table, meeting_note_versions),
            meetings_table.c.meeting_id == meeting_note_versions.c.meeting_id,
        ),
    ).outerjoin(
        scans,
        and_(
            matching_partition_criterion(scans, meeting_note_versions),
            scans.c.item_kind == ItemKind.MEETING_NOTE_VERSION.value,
            scans.c.item_ref == meeting_note_versions.c.note_version_id,
        ),
    )
    statement = principal_scoped(
        select(
            meeting_note_versions.c.note_version_id,
            meetings_table.c.meeting_id,
            meetings_table.c.title,
            meetings_table.c.project_id,
            meeting_note_versions.c.content_markdown,
            meeting_note_versions.c.content_sha256.label("digest"),
            meeting_note_versions.c.recorded_at,
        ).select_from(joined),
        meeting_note_versions,
        capture_context(principal_id),
    ).where(
        meeting_note_versions.c.version_number == latest,
        meeting_note_versions.c.recorded_at >= since,
    )
    statement = _unscanned(statement, meeting_note_versions.c.content_sha256, rule_version)
    return list(
        connection.execute(
            statement.order_by(
                meeting_note_versions.c.recorded_at, meeting_note_versions.c.note_version_id
            ).limit(limit)
        ).all()
    )


def thread_scores(
    connection: Connection, principal_id: str, conversation_id: str, *, exclude_ref: str
) -> dict[str, tuple[str, int]]:
    """Best live match score per Constraint among the other messages of one conversation.

    A dismissed signal is not carried: a person already said that pair is wrong.
    """
    rows = connection.execute(
        principal_scoped(
            select(sigs.c.constraint_id, sigs.c.project_id, func.max(sigs.c.score).label("best"))
            .select_from(
                sigs.join(
                    messages,
                    and_(
                        matching_partition_criterion(messages, sigs),
                        sigs.c.item_kind == ItemKind.COMMUNICATION_MESSAGE.value,
                        messages.c.message_id == sigs.c.item_ref,
                    ),
                )
            )
            .group_by(sigs.c.constraint_id, sigs.c.project_id),
            sigs,
            capture_context(principal_id),
        ).where(
            messages.c.conversation_id == conversation_id,
            sigs.c.item_ref != exclude_ref,
            sigs.c.signal_kind == SignalKind.MATCH.value,
            sigs.c.state != SignalState.DISMISSED.value,
        )
    ).all()
    return {row.constraint_id: (row.project_id, int(row.best)) for row in rows}


# --- the sweep's writes -------------------------------------------------------------


def upsert_signal(
    connection: Connection,
    principal_id: str,
    *,
    project_id: str,
    item_kind: ItemKind,
    item_ref: str,
    item_time: datetime,
    hit: SignalHit | None,
    candidate_score: int | None,
    rule_version: str,
    at: datetime,
) -> str:
    """Insert a `new` signal, or refresh one still `new`; `created`, `refreshed` or `unchanged`.

    A signal that is `confirmed` or `dismissed` is never written: the conflict
    clause only updates a `new` row, so a dismissal cannot be undone by a rescan.
    """
    candidate = hit is None
    values = principal_bound_values(
        {
            "signal_id": issue_identifier(IdKind.CONSTRAINT_SIGNAL),
            "project_id": project_id,
            "constraint_id": None if candidate else hit.constraint_id,  # type: ignore[union-attr]
            "signal_kind": (SignalKind.CANDIDATE if candidate else SignalKind.MATCH).value,
            "item_kind": item_kind.value,
            "item_ref": item_ref,
            "item_time": item_time,
            "state": SignalState.NEW.value,
            "score": candidate_score if candidate else hit.score,  # type: ignore[union-attr]
            "reasons": ["candidate_language"] if candidate else [r.value for r in hit.reasons],  # type: ignore[union-attr]
            "rule_version": rule_version,
            "version": 1,
            "created_at": at,
            "updated_at": at,
        },
        sigs,
        capture_context(principal_id),
    )
    insertion = pg_insert(sigs).values(values)
    excluded = insertion.excluded
    if candidate:
        index_elements = [sigs.c.principal_id, sigs.c.item_kind, sigs.c.item_ref, sigs.c.project_id]
        index_where = sigs.c.signal_kind == SignalKind.CANDIDATE.value
    else:
        index_elements = [
            sigs.c.principal_id,
            sigs.c.item_kind,
            sigs.c.item_ref,
            sigs.c.constraint_id,
        ]
        index_where = sigs.c.constraint_id.is_not(None)
    statement = insertion.on_conflict_do_update(  # type: ignore[var-annotated]
        index_elements=index_elements,
        index_where=index_where,
        set_={
            "score": excluded.score,
            "reasons": excluded.reasons,
            "rule_version": excluded.rule_version,
            "item_time": excluded.item_time,
            "updated_at": func.greatest(excluded.updated_at, sigs.c.created_at),
            "version": sigs.c.version + 1,
        },
        where=and_(
            sigs.c.state == SignalState.NEW.value,
            or_(
                sigs.c.score != excluded.score,
                sigs.c.reasons != excluded.reasons,
                sigs.c.rule_version != excluded.rule_version,
            ),
        ),
    ).returning(literal_column("(xmax = 0)").label("inserted"))
    row = connection.execute(statement).one_or_none()
    if row is None:
        return "unchanged"
    return "created" if row.inserted else "refreshed"


def retire_stale_signals(
    connection: Connection,
    principal_id: str,
    *,
    item_kind: ItemKind,
    item_ref: str,
    keep_constraint_ids: Sequence[str],
    keep_candidate_projects: Sequence[str],
) -> int:
    """Delete the item's undecided signals that this scan did not produce.

    A signal written under an older rule, or for text that has since changed, is
    a stale pointer and nobody has decided it, so it goes. A `confirmed` or
    `dismissed` signal is never touched: that is what keeps a dismissal final and
    a linked item linked.
    """
    context = capture_context(principal_id)
    kept = or_(
        func.coalesce(sigs.c.constraint_id.in_(list(keep_constraint_ids)), false()),
        and_(
            sigs.c.signal_kind == SignalKind.CANDIDATE.value,
            sigs.c.project_id.in_(list(keep_candidate_projects)),
        ),
    )
    result = connection.execute(
        delete(sigs).where(
            partition_criterion(sigs, context),
            sigs.c.item_kind == item_kind.value,
            sigs.c.item_ref == item_ref,
            sigs.c.state == SignalState.NEW.value,
            ~kept,
        )
    )
    return int(result.rowcount)


def retire_expired_stale_signals(
    connection: Connection, principal_id: str, *, rule_version: str, before: datetime
) -> int:
    """Delete undecided signals of an older rule whose item has left the scan window.

    The sweep only rescans items inside its window, so a signal written under an
    older rule for an older item would otherwise stay `new` forever: a stale
    pointer nobody can clear by rescanning. A signal under the current rule is
    kept however old its item (it is still what the current rule says), and a
    `confirmed` or `dismissed` signal is never touched.
    """
    result = connection.execute(
        delete(sigs).where(
            partition_criterion(sigs, capture_context(principal_id)),
            sigs.c.state == SignalState.NEW.value,
            sigs.c.rule_version != rule_version,
            sigs.c.item_time < before,
        )
    )
    return int(result.rowcount)


def record_scan(
    connection: Connection,
    principal_id: str,
    *,
    item_kind: ItemKind,
    item_ref: str,
    content_digest: str,
    rule_version: str,
    at: datetime,
) -> None:
    """Remember what was read, so the next sweep skips this item until it changes."""
    values = principal_bound_values(
        {
            "item_kind": item_kind.value,
            "item_ref": item_ref,
            "content_digest": content_digest,
            "rule_version": rule_version,
            "scanned_at": at,
        },
        scans,
        capture_context(principal_id),
    )
    insertion = pg_insert(scans).values(values)
    connection.execute(
        insertion.on_conflict_do_update(
            constraint="constraint_signal_scans_pkey",
            set_={
                "content_digest": insertion.excluded.content_digest,
                "rule_version": insertion.excluded.rule_version,
                "scanned_at": insertion.excluded.scanned_at,
            },
        )
    )


# --- the client's list ---------------------------------------------------------------


def _signal(row: Row[Any]) -> dict[str, object]:
    mapping = row._mapping
    constraint: dict[str, object] | None = None
    if mapping["constraint_id"] is not None:
        constraint = {
            "constraint_id": mapping["constraint_id"],
            "constraint_code": mapping["constraint_code"],
            "title": mapping["constraint_title"],
            "state": mapping["constraint_state"],
        }
    return {
        "signal_id": mapping["signal_id"],
        "project_id": mapping["project_id"],
        "signal_kind": mapping["signal_kind"],
        "state": mapping["state"],
        "score": mapping["score"],
        "reasons": list(mapping["reasons"]),
        "rule_version": mapping["rule_version"],
        "version": mapping["version"],
        "item": {
            "item_kind": mapping["item_kind"],
            "item_ref": mapping["item_ref"],
            "item_time": mapping["item_time"],
            "title": mapping["item_title"],
            "meeting_id": mapping["meeting_id"],
        },
        "constraint": constraint,
        "created_at": mapping["created_at"],
        "reviewed_at": mapping["reviewed_at"],
        "evidence_link_id": mapping["evidence_link_id"],
    }


def _listing() -> Select[Any]:
    joined = (
        sigs.outerjoin(
            project_constraints,
            and_(
                matching_partition_criterion(project_constraints, sigs),
                project_constraints.c.constraint_id == sigs.c.constraint_id,
            ),
        )
        .outerjoin(
            messages,
            and_(
                matching_partition_criterion(messages, sigs),
                sigs.c.item_kind == ItemKind.COMMUNICATION_MESSAGE.value,
                messages.c.message_id == sigs.c.item_ref,
            ),
        )
        .outerjoin(
            meeting_note_versions,
            and_(
                matching_partition_criterion(meeting_note_versions, sigs),
                sigs.c.item_kind == ItemKind.MEETING_NOTE_VERSION.value,
                meeting_note_versions.c.note_version_id == sigs.c.item_ref,
            ),
        )
        .outerjoin(
            meetings_table,
            and_(
                matching_partition_criterion(meetings_table, sigs),
                meetings_table.c.meeting_id == meeting_note_versions.c.meeting_id,
            ),
        )
    )
    return select(
        sigs.c.signal_id,
        sigs.c.project_id,
        sigs.c.constraint_id,
        sigs.c.signal_kind,
        sigs.c.state,
        sigs.c.score,
        sigs.c.reasons,
        sigs.c.rule_version,
        sigs.c.version,
        sigs.c.item_kind,
        sigs.c.item_ref,
        sigs.c.item_time,
        sigs.c.created_at,
        sigs.c.reviewed_at,
        sigs.c.evidence_link_id,
        project_constraints.c.constraint_code,
        project_constraints.c.description.label("constraint_title"),
        project_constraints.c.lifecycle_state.label("constraint_state"),
        func.coalesce(messages.c.subject, meetings_table.c.title).label("item_title"),
        meeting_note_versions.c.meeting_id.label("meeting_id"),
    ).select_from(joined)


def list_signals(
    connection: Connection,
    principal_id: str,
    project_id: str,
    *,
    state: str | None,
    signal_kind: str | None,
    constraint_id: str | None,
    limit: int,
    cursor: str | None,
) -> dict[str, object] | None:
    """One keyset page, newest item first, or `None` for a cursor that names no signal."""
    context = capture_context(principal_id)
    statement: Select[Any] = principal_scoped(_listing(), sigs, context).where(
        sigs.c.project_id == project_id
    )
    if state is not None:
        statement = statement.where(sigs.c.state == state)
    if signal_kind is not None:
        statement = statement.where(sigs.c.signal_kind == signal_kind)
    if constraint_id is not None:
        statement = statement.where(sigs.c.constraint_id == constraint_id)
    if cursor is not None:
        anchor = connection.execute(
            principal_scoped(select(sigs.c.item_time, sigs.c.signal_id), sigs, context).where(
                sigs.c.project_id == project_id, sigs.c.signal_id == cursor
            )
        ).one_or_none()
        if anchor is None:
            return None
        statement = statement.where(
            tuple_(sigs.c.item_time, sigs.c.signal_id) < tuple_(anchor.item_time, anchor.signal_id)
        )
    rows = connection.execute(
        statement.order_by(sigs.c.item_time.desc(), sigs.c.signal_id.desc()).limit(limit + 1)
    ).all()
    page = rows[:limit]
    return {
        "signals": [_signal(row) for row in page],
        "next_cursor": page[-1].signal_id if len(rows) > limit else None,
    }


# --- the client's review --------------------------------------------------------------


_EVIDENCE_KIND: Final = {
    ItemKind.COMMUNICATION_MESSAGE.value: "communication_message",
    ItemKind.MEETING_NOTE_VERSION.value: "meeting_note_version",
}


def _link_evidence(
    connection: Connection,
    principal_id: str,
    signal: Row[Any],
    *,
    actor: str,
    at: datetime,
) -> str:
    """Link the flagged item to its Constraint as evidence, behind a no-op receipt.

    The link table names the receipt that made each link, so a link written
    here records one: operation `update`, outcome `no_op`, the Constraint's
    version unchanged and no revision, with a context naming what happened. If
    the Constraint already links that item, the existing link is returned and no
    second receipt is written.
    """
    context = capture_context(principal_id)
    existing = connection.execute(
        principal_scoped(
            select(project_constraint_evidence_links.c.evidence_link_id),
            project_constraint_evidence_links,
            context,
        ).where(
            project_constraint_evidence_links.c.constraint_id == signal.constraint_id,
            project_constraint_evidence_links.c.evidence_ref == signal.item_ref,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return str(existing)
    version = connection.execute(
        principal_scoped(select(project_constraints.c.version), project_constraints, context).where(
            project_constraints.c.constraint_id == signal.constraint_id
        )
    ).scalar_one()
    history_id = issue_identifier(IdKind.PROJECT_CONSTRAINT_HISTORY)
    connection.execute(
        insert(project_constraint_history).values(
            principal_bound_values(
                {
                    "history_id": history_id,
                    "project_id": signal.project_id,
                    "constraint_id": signal.constraint_id,
                    "operation": "update",
                    "actor": actor,
                    "outcome": "no_op",
                    "before_version": version,
                    "after_version": version,
                    "occurred_at": at,
                    "recorded_at": at,
                    "client_context": _REVIEW_CONTEXT,
                },
                project_constraint_history,
                context,
            )
        )
    )
    link_id = issue_identifier(IdKind.PROJECT_CONSTRAINT_EVIDENCE_LINK)
    connection.execute(
        insert(project_constraint_evidence_links).values(
            principal_bound_values(
                {
                    "evidence_link_id": link_id,
                    "project_id": signal.project_id,
                    "constraint_id": signal.constraint_id,
                    "evidence_kind": _EVIDENCE_KIND[signal.item_kind],
                    "evidence_ref": signal.item_ref,
                    "role": "reference",
                    "created_by_history_id": history_id,
                    "created_at": at,
                },
                project_constraint_evidence_links,
                context,
            )
        )
    )
    return link_id


def review_signals(
    connection: Connection,
    principal_id: str,
    project_id: str,
    reviews: Sequence[Mapping[str, object]],
    *,
    origin: str,
    actor: str,
    at: datetime,
) -> list[dict[str, object]]:
    """Decide each signal in request order; one outcome per review, never a batch failure.

    Outcomes: `confirmed`, `dismissed`, `unchanged` (already decided the same
    way), `already_decided` (decided the other way), `stale` (the version moved)
    and `not_found` (absent, foreign, or another Project's).
    """
    context = capture_context(principal_id)
    answers: list[dict[str, object]] = []
    for review in reviews:
        signal_id = str(review["signal_id"])
        decision = str(review["decision"])
        answer: dict[str, object] = {"signal_id": signal_id, "decision": decision}
        locked = connection.execute(
            principal_scoped(select(sigs), sigs, context)
            .where(sigs.c.signal_id == signal_id, sigs.c.project_id == project_id)
            .with_for_update()
        ).one_or_none()
        if locked is None:
            answer["outcome"] = "not_found"
            answers.append(answer)
            continue
        wanted = SignalState.CONFIRMED if decision == "confirm" else SignalState.DISMISSED
        if locked.state != SignalState.NEW.value:
            answer["outcome"] = "unchanged" if locked.state == wanted.value else "already_decided"
            answer["state"] = locked.state
            answer["version"] = locked.version
            answers.append(answer)
            continue
        if locked.version != review["expected_version"]:
            answer["outcome"] = "stale"
            answer["state"] = locked.state
            answer["version"] = locked.version
            answers.append(answer)
            continue
        link_id: str | None = None
        try:
            with connection.begin_nested():
                if wanted is SignalState.CONFIRMED and locked.signal_kind == SignalKind.MATCH.value:
                    link_id = _link_evidence(connection, principal_id, locked, actor=actor, at=at)
                connection.execute(
                    update(sigs)
                    .where(partition_criterion(sigs, context), sigs.c.signal_id == signal_id)
                    .values(
                        state=wanted.value,
                        version=locked.version + 1,
                        reviewed_at=at,
                        reviewed_origin=origin,
                        updated_at=func.greatest(sigs.c.created_at, at),
                        evidence_link_id=link_id,
                    )
                )
        except IntegrityError:
            answer["outcome"] = "stale"
            answers.append(answer)
            continue
        answer["outcome"] = "confirmed" if wanted is SignalState.CONFIRMED else "dismissed"
        answer["state"] = wanted.value
        answer["version"] = locked.version + 1
        if link_id is not None:
            answer["evidence_link_id"] = link_id
        answers.append(answer)
    return answers
