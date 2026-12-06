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
    case,
    delete,
    false,
    func,
    insert,
    literal,
    literal_column,
    or_,
    select,
    true,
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
    SignalReason,
    SignalSource,
    SignalState,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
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
    communication_participants,
    constraint_external_refs,
    constraint_semantic_scans,
    constraint_signal_scans,
    constraint_signals,
    embedding_chunks,
    entity_communication_methods,
    entity_project_participations,
    meeting_note_versions,
    project_constraint_evidence_links,
    project_constraint_history,
    project_constraints,
    project_entity_links,
    projects,
)
from my_pa.infrastructure.persistence.tables import (
    meetings as meetings_table,
)

__all__ = [
    "SqlSemanticSignalStore",
    "linked_messages",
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
#: The most of the owner's own addresses the participant link excludes (far above any mailbox).
_SELF_ADDRESS_LIMIT: Final = 200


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

    A dismissed signal is not carried: a person already said that pair is wrong,
    and a `semantic` signal is not carried either: only title evidence spreads.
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
            # WP-LMR-3: only title evidence carries along a conversation; a judge's
            # pointer never seeds a title-rule signal on another message.
            sigs.c.signal_source == SignalSource.RULE.value,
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
            "signal_source": SignalSource.RULE.value,
            "version": 1,
            "created_at": at,
            "updated_at": at,
        },
        sigs,
        capture_context(principal_id),
    )
    if hit is not None and item_kind is ItemKind.COMMUNICATION_MESSAGE:
        _forget_semantic_scan_on_takeover(
            connection, principal_id, item_ref=item_ref, constraint_id=hit.constraint_id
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
            # WP-LMR-3: title evidence takes over an undecided semantic pointer.
            "signal_source": excluded.signal_source,
            "judge_model": None,
            "prompt_version": None,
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
                sigs.c.signal_source != excluded.signal_source,
            ),
        ),
    ).returning(literal_column("(xmax = 0)").label("inserted"))
    row = connection.execute(statement).one_or_none()
    if row is None:
        return "unchanged"
    return "created" if row.inserted else "refreshed"


def _forget_semantic_scan_on_takeover(
    connection: Connection, principal_id: str, *, item_ref: str, constraint_id: str
) -> None:
    """Before title evidence takes over an undecided semantic pair, forget the judge's scan.

    The takeover relabels the row `rule`, so a later title-rule rescan that no
    longer finds the pair deletes it, and with it the judge's verdict. Deleting the
    message's semantic scan makes the next semantic pass judge the message again:
    while the title rules hold the pair that is a no-op (`signals_unchanged`), and
    once they let it go the judge's signal is written back.
    """
    context = capture_context(principal_id)
    sem = constraint_semantic_scans
    taken_over = (
        select(literal(1))
        .select_from(sigs)
        .where(
            matching_partition_criterion(sigs, sem),
            sigs.c.item_kind == ItemKind.COMMUNICATION_MESSAGE.value,
            sigs.c.item_ref == item_ref,
            sigs.c.constraint_id == constraint_id,
            sigs.c.state == SignalState.NEW.value,
            sigs.c.signal_source == SignalSource.SEMANTIC.value,
        )
        .exists()
    )
    connection.execute(
        delete(sem).where(
            partition_criterion(sem, context), sem.c.message_id == item_ref, taken_over
        )
    )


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
            sigs.c.signal_source == SignalSource.RULE.value,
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
            sigs.c.signal_source == SignalSource.RULE.value,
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
        "signal_source": mapping["signal_source"],
        "judge": (
            {"model": mapping["judge_model"], "prompt_version": mapping["prompt_version"]}
            if mapping["judge_model"] is not None
            else None
        ),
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
        sigs.c.signal_source,
        sigs.c.judge_model,
        sigs.c.prompt_version,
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


# --- the semantic sweep (WP-LMR-3) -----------------------------------------------------


def _message_digest(table: Table) -> ColumnElement[str]:
    """A message's text version: the same expression the title rules and the index key on."""
    return func.coalesce(
        table.c.search_text_sha256,
        func.encode(
            func.sha256(func.convert_to(func.coalesce(table.c.subject, ""), "UTF8")), "hex"
        ),
    )


def _open_constraint_in(project: ColumnElement[str], anchor: Table) -> ColumnElement[bool]:
    """A still-open Constraint exists in `project` (correlated to `anchor`'s partition)."""
    constraint = cast(Table, project_constraints.alias("linked_open_constraint"))
    return (
        select(literal(1))
        .select_from(constraint)
        .where(
            matching_partition_criterion(constraint, anchor),
            constraint.c.project_id == project,
            constraint.c.lifecycle_state.in_(_OPEN_STATES),
        )
        .exists()
    )


def _linking_signals(message: Table) -> tuple[Any, Table, ColumnElement[bool]]:
    """Live `match` signals on `message` or on another message of its conversation.

    The project linkage the title rules already establish (the conversation read of
    `thread_scores`): a Project is linked to a message when the message, or a message
    of the same conversation, carries an undismissed title-rule `match` signal of that
    Project (a `semantic` signal never links).
    """
    linked = cast(Table, messages.alias("linking_message"))
    signal = cast(Table, sigs.alias("linking_signal"))
    joined = signal.join(
        linked,
        and_(
            matching_partition_criterion(linked, signal),
            signal.c.item_kind == ItemKind.COMMUNICATION_MESSAGE.value,
            linked.c.message_id == signal.c.item_ref,
        ),
    )
    predicate = and_(
        matching_partition_criterion(signal, message),
        signal.c.signal_kind == SignalKind.MATCH.value,
        signal.c.state != SignalState.DISMISSED.value,
        # Only title evidence links: the judge's own signals never widen what it reads.
        signal.c.signal_source == SignalSource.RULE.value,
        or_(
            linked.c.message_id == message.c.message_id,
            and_(
                message.c.conversation_id.is_not(None),
                linked.c.conversation_id == message.c.conversation_id,
            ),
        ),
    )
    return joined, signal, predicate


def _participant_projects(
    message: Table, exclude_addresses: Sequence[str], as_of: datetime
) -> tuple[Any, ColumnElement[str], ColumnElement[bool]]:
    """Projects a sender or recipient of `message` takes part in (the participant link).

    A participant address of the message (any field, the sender included) that is an
    active email method of an Entity with a current participation in a project Entity
    bound to a Project. Current means the row is `active`, the participation itself
    is `active` (not completed, terminated, on hold or unresolved), and it has not
    ended by `as_of`. The owner's own addresses (`exclude_addresses`, normalized)
    never link: the owner is on every Project.
    """
    party = cast(Table, communication_participants.alias("linking_party"))
    method = cast(Table, entity_communication_methods.alias("linking_method"))
    role = cast(Table, entity_project_participations.alias("linking_participation"))
    bound = cast(Table, project_entity_links.alias("linking_project_entity"))
    address = party.c.address  # stored lower case, a CHECK of the table
    joined = (
        party.join(
            method,
            and_(
                matching_partition_criterion(method, party),
                method.c.normalized_value == address,
                method.c.method_type_code == "email",
                method.c.state == "active",
            ),
        )
        .join(
            role,
            and_(
                matching_partition_criterion(role, method),
                role.c.participant_entity_id == method.c.entity_id,
                role.c.state == "active",
                role.c.relationship_status_code == "active",
                or_(role.c.effective_to.is_(None), role.c.effective_to > as_of),
            ),
        )
        .join(
            bound,
            and_(
                matching_partition_criterion(bound, role),
                bound.c.project_entity_id == role.c.project_entity_id,
                bound.c.linkage_state == "bound",
            ),
        )
    )
    predicate = and_(
        matching_partition_criterion(party, message),
        party.c.message_id == message.c.message_id,
        address.not_in(list(exclude_addresses)) if exclude_addresses else true(),
    )
    return joined, bound.c.project_id, predicate


def semantic_candidates(
    connection: Connection,
    principal_id: str,
    *,
    since: datetime,
    model: str,
    rule_version: str,
    prompt_version: str,
    judge_model: str,
    max_bad_outputs: int,
    limit: int,
    as_of: datetime,
    exclude_addresses: Sequence[str] = (),
) -> list[Row[Any]]:
    """Linked, indexed mail the semantic sweep has not judged under these versions.

    Newest first, so new mail is judged before a backlog. A message qualifies when it
    is in the window, its current text version is indexed under `model`, it is linked
    to a Project that still has an open Constraint (by its conversation or by a
    participant other than the owner, `exclude_addresses`), and it has no scan under
    exactly these versions and this text (or its last answer was unreadable fewer
    than `max_bad_outputs` times, or it was skipped before a conversation link to it
    appeared: a skip for too many or too distant Projects holds only without one).
    """
    context = capture_context(principal_id)
    digest = _message_digest(messages)
    indexed = (
        select(literal(1))
        .select_from(embedding_chunks)
        .where(
            matching_partition_criterion(embedding_chunks, messages),
            embedding_chunks.c.source_kind == "communication_message",
            embedding_chunks.c.source_id == messages.c.message_id,
            embedding_chunks.c.source_version == digest,
            embedding_chunks.c.model == model,
        )
        .exists()
    )
    joined, signal, linking = _linking_signals(messages)
    conversation_linked = (
        select(literal(1))
        .select_from(joined)
        .where(linking, _open_constraint_in(signal.c.project_id, messages))
        .exists()
    )
    party_joined, party_project, party_linking = _participant_projects(
        messages, exclude_addresses, as_of
    )
    participant_linked = (
        select(literal(1))
        .select_from(party_joined)
        .where(party_linking, _open_constraint_in(party_project, messages))
        .exists()
    )
    sem = constraint_semantic_scans
    later_joined, later_signal, later_linking = _linking_signals(messages)
    linked_since_skip = (
        select(literal(1))
        .select_from(later_joined)
        .where(
            later_linking,
            later_signal.c.created_at > sem.c.scanned_at,
            _open_constraint_in(later_signal.c.project_id, messages),
        )
        .exists()
    )
    source = messages.outerjoin(
        sem,
        and_(
            matching_partition_criterion(sem, messages), sem.c.message_id == messages.c.message_id
        ),
    )
    statement = principal_scoped(
        select(
            messages.c.message_id,
            messages.c.conversation_id,
            messages.c.subject,
            digest.label("digest"),
            messages.c.message_time,
        ).select_from(source),
        messages,
        context,
    ).where(
        messages.c.message_time >= since,
        indexed,
        or_(conversation_linked, participant_linked),
        or_(
            sem.c.message_id.is_(None),
            sem.c.rule_version != rule_version,
            sem.c.prompt_version != prompt_version,
            sem.c.judge_model != judge_model,
            sem.c.content_digest != digest,
            and_(
                sem.c.outcome == "bad_output",
                sem.c.bad_output_count < max_bad_outputs,
            ),
            and_(sem.c.outcome == "skipped", linked_since_skip),
        ),
    )
    return list(
        connection.execute(
            statement.order_by(messages.c.message_time.desc(), messages.c.message_id).limit(limit)
        ).all()
    )


def semantic_linked_projects(
    connection: Connection, principal_id: str, message_id: str
) -> list[str]:
    """The Projects with an open Constraint that one message is linked to (sorted)."""
    context = capture_context(principal_id)
    joined, signal, linking = _linking_signals(messages)
    rows = connection.execute(
        principal_scoped(
            select(signal.c.project_id).select_from(joined).distinct(),
            messages,
            context,
        ).where(
            messages.c.message_id == message_id,
            linking,
            _open_constraint_in(signal.c.project_id, messages),
        )
    ).all()
    return sorted(row.project_id for row in rows)


def semantic_participant_projects(
    connection: Connection,
    principal_id: str,
    message_id: str,
    *,
    as_of: datetime,
    exclude_addresses: Sequence[str] = (),
) -> list[str]:
    """The Projects with an open Constraint one message's participants link it to (sorted)."""
    context = capture_context(principal_id)
    joined, project, linking = _participant_projects(messages, exclude_addresses, as_of)
    rows = connection.execute(
        principal_scoped(
            select(project.label("project_id")).select_from(joined).distinct(),
            messages,
            context,
        ).where(
            messages.c.message_id == message_id,
            linking,
            _open_constraint_in(project, messages),
        )
    ).all()
    return sorted(row.project_id for row in rows)


def linked_messages(
    connection: Connection,
    principal_id: str,
    project_ids: Sequence[str],
    *,
    since: datetime,
    until: datetime,
    as_of: datetime,
    exclude_addresses: Sequence[str] = (),
    limit: int = 500,
) -> list[tuple[str, str]]:
    """Mail in `[since, until)` linked to any of `project_ids`, as `(message_id, project_id)`.

    WP-SUS-2 reuses the semantic sweep's two links unchanged: the conversation link
    (an undismissed title-rule `match` signal of the Project on the message or its
    conversation) and the participant link (a sender or recipient other than the
    owner with a current participation in the Project). A message linked to several
    of the Projects appears once per Project. Newest first, at most `limit` rows.
    """
    if not project_ids:
        return []
    context = capture_context(principal_id)
    joined, signal, linking = _linking_signals(messages)
    by_conversation = principal_scoped(
        select(
            messages.c.message_id,
            signal.c.project_id.label("project_id"),
            messages.c.message_time,
        ).select_from(messages.join(joined, linking)),
        messages,
        context,
    ).where(
        signal.c.project_id.in_(list(project_ids)),
        messages.c.message_time >= since,
        messages.c.message_time < until,
    )
    party_joined, party_project, party_linking = _participant_projects(
        messages, exclude_addresses, as_of
    )
    by_participant = principal_scoped(
        select(
            messages.c.message_id,
            party_project.label("project_id"),
            messages.c.message_time,
        ).select_from(messages.join(party_joined, party_linking)),
        messages,
        context,
    ).where(
        party_project.in_(list(project_ids)),
        messages.c.message_time >= since,
        messages.c.message_time < until,
    )
    union = by_conversation.union(by_participant).subquery()
    rows = connection.execute(
        select(union.c.message_id, union.c.project_id)
        .order_by(union.c.message_time.desc(), union.c.message_id, union.c.project_id)
        .limit(limit)
    ).all()
    return [(row.message_id, row.project_id) for row in rows]


def semantic_self_addresses(connection: Connection, principal_id: str) -> tuple[str, ...]:
    """The owner's own mail addresses, lower case (`context_self_addresses`, WP-SELFADDR)."""
    found = SqlCommunicationsRepository(connection).context_self_addresses(
        principal_id, limit=_SELF_ADDRESS_LIMIT
    )
    return tuple(sorted({address.lower() for address in found.addresses}))


def semantic_message_text(
    connection: Connection, principal_id: str, message_id: str
) -> tuple[str | None, str | None] | None:
    """One message's subject and stored searchable text, or `None` when absent."""
    row = connection.execute(
        principal_scoped(
            select(messages.c.subject, messages.c.search_text),
            messages,
            capture_context(principal_id),
        ).where(messages.c.message_id == message_id)
    ).one_or_none()
    return None if row is None else (row.subject, row.search_text)


def semantic_open_constraints(
    connection: Connection, principal_id: str
) -> dict[str, list[dict[str, str | None]]]:
    """The Principal's open Constraints by Project: id, code, description, latest status."""
    rows = connection.execute(
        principal_scoped(
            select(
                project_constraints.c.project_id,
                project_constraints.c.constraint_id,
                project_constraints.c.constraint_code,
                project_constraints.c.description,
                project_constraints.c.current_update,
            ),
            project_constraints,
            capture_context(principal_id),
        )
        .where(
            project_constraints.c.lifecycle_state.in_(_OPEN_STATES),
            project_constraints.c.project_id.is_not(None),
        )
        .order_by(project_constraints.c.project_id, project_constraints.c.constraint_id)
    ).all()
    found: dict[str, list[dict[str, str | None]]] = defaultdict(list)
    for row in rows:
        found[row.project_id].append(
            {
                "constraint_id": row.constraint_id,
                "code": row.constraint_code,
                "description": row.description,
                "status": row.current_update,
            }
        )
    return dict(found)


def semantic_project_labels(
    connection: Connection, principal_id: str
) -> dict[str, tuple[str, str | None]]:
    """Every Project of the Principal that is not closed: `(name, number)` by id."""
    rows = connection.execute(
        principal_scoped(
            select(projects.c.project_id, projects.c.name, projects.c.project_number),
            projects,
            capture_context(principal_id),
        )
        .where(projects.c.state != "closed")
        .order_by(projects.c.name, projects.c.project_id)
    ).all()
    return {row.project_id: (row.name, row.project_number) for row in rows}


def upsert_semantic_signal(
    connection: Connection,
    principal_id: str,
    *,
    project_id: str,
    constraint_id: str,
    item_ref: str,
    item_time: datetime,
    score: int,
    rule_version: str,
    prompt_version: str,
    judge_model: str,
    at: datetime,
) -> str:
    """Insert a `new` semantic match, or refresh one still `new` and still semantic.

    `created`, `refreshed` or `unchanged`. The pair's one row is shared with the title
    rules (`one_constraint_signal_per_item_and_constraint`): a pair already flagged by
    them, or already decided either way, is left exactly as it is, so a dismissal is
    never resurrected and a rule signal is never duplicated or relabelled.
    """
    values = principal_bound_values(
        {
            "signal_id": issue_identifier(IdKind.CONSTRAINT_SIGNAL),
            "project_id": project_id,
            "constraint_id": constraint_id,
            "signal_kind": SignalKind.MATCH.value,
            "item_kind": ItemKind.COMMUNICATION_MESSAGE.value,
            "item_ref": item_ref,
            "item_time": item_time,
            "state": SignalState.NEW.value,
            "score": score,
            "reasons": [SignalReason.SEMANTIC_JUDGE.value],
            "rule_version": rule_version,
            "signal_source": SignalSource.SEMANTIC.value,
            "judge_model": judge_model,
            "prompt_version": prompt_version,
            "version": 1,
            "created_at": at,
            "updated_at": at,
        },
        sigs,
        capture_context(principal_id),
    )
    insertion = pg_insert(sigs).values(values)
    excluded = insertion.excluded
    statement = insertion.on_conflict_do_update(  # type: ignore[var-annotated]
        index_elements=[
            sigs.c.principal_id,
            sigs.c.item_kind,
            sigs.c.item_ref,
            sigs.c.constraint_id,
        ],
        index_where=sigs.c.constraint_id.is_not(None),
        set_={
            "score": excluded.score,
            "rule_version": excluded.rule_version,
            "judge_model": excluded.judge_model,
            "prompt_version": excluded.prompt_version,
            "item_time": excluded.item_time,
            "updated_at": func.greatest(excluded.updated_at, sigs.c.created_at),
            "version": sigs.c.version + 1,
        },
        where=and_(
            sigs.c.state == SignalState.NEW.value,
            sigs.c.signal_source == SignalSource.SEMANTIC.value,
            or_(
                sigs.c.score != excluded.score,
                sigs.c.rule_version != excluded.rule_version,
                sigs.c.judge_model.is_distinct_from(excluded.judge_model),
                sigs.c.prompt_version.is_distinct_from(excluded.prompt_version),
            ),
        ),
    ).returning(literal_column("(xmax = 0)").label("inserted"))
    row = connection.execute(statement).one_or_none()
    if row is None:
        return "unchanged"
    return "created" if row.inserted else "refreshed"


def retire_stale_semantic_signals(
    connection: Connection, principal_id: str, *, item_ref: str, keep_constraint_ids: Sequence[str]
) -> int:
    """Delete one message's undecided semantic signals this judgement did not produce."""
    result = connection.execute(
        delete(sigs).where(
            partition_criterion(sigs, capture_context(principal_id)),
            sigs.c.item_kind == ItemKind.COMMUNICATION_MESSAGE.value,
            sigs.c.item_ref == item_ref,
            sigs.c.state == SignalState.NEW.value,
            sigs.c.signal_source == SignalSource.SEMANTIC.value,
            ~func.coalesce(sigs.c.constraint_id.in_(list(keep_constraint_ids)), false()),
        )
    )
    return int(result.rowcount)


def retire_expired_semantic_signals(
    connection: Connection,
    principal_id: str,
    *,
    rule_version: str,
    prompt_version: str,
    judge_model: str,
    before: datetime,
) -> int:
    """Delete undecided semantic signals of another version whose item left the window."""
    result = connection.execute(
        delete(sigs).where(
            partition_criterion(sigs, capture_context(principal_id)),
            sigs.c.state == SignalState.NEW.value,
            sigs.c.signal_source == SignalSource.SEMANTIC.value,
            sigs.c.item_time < before,
            or_(
                sigs.c.rule_version != rule_version,
                sigs.c.prompt_version.is_distinct_from(prompt_version),
                sigs.c.judge_model.is_distinct_from(judge_model),
            ),
        )
    )
    return int(result.rowcount)


def record_semantic_scan(
    connection: Connection,
    principal_id: str,
    *,
    message_id: str,
    content_digest: str,
    rule_version: str,
    prompt_version: str,
    judge_model: str,
    outcome: str,
    at: datetime,
) -> None:
    """Remember one judgement; an unreadable answer counts up under the same versions."""
    sem = constraint_semantic_scans
    bad = outcome == "bad_output"
    values = principal_bound_values(
        {
            "message_id": message_id,
            "content_digest": content_digest,
            "rule_version": rule_version,
            "prompt_version": prompt_version,
            "judge_model": judge_model,
            "outcome": outcome,
            "bad_output_count": 1 if bad else 0,
            "scanned_at": at,
        },
        sem,
        capture_context(principal_id),
    )
    insertion = pg_insert(sem).values(values)
    excluded = insertion.excluded
    same = and_(
        sem.c.outcome == "bad_output",
        sem.c.content_digest == excluded.content_digest,
        sem.c.rule_version == excluded.rule_version,
        sem.c.prompt_version == excluded.prompt_version,
        sem.c.judge_model == excluded.judge_model,
    )
    connection.execute(
        insertion.on_conflict_do_update(
            constraint="constraint_semantic_scans_pkey",
            set_={
                "content_digest": excluded.content_digest,
                "rule_version": excluded.rule_version,
                "prompt_version": excluded.prompt_version,
                "judge_model": excluded.judge_model,
                "outcome": excluded.outcome,
                "bad_output_count": case(
                    (and_(excluded.outcome == "bad_output", same), sem.c.bad_output_count + 1),
                    else_=excluded.bad_output_count,
                ),
                "scanned_at": excluded.scanned_at,
            },
        )
    )


class SqlSemanticSignalStore:
    """The semantic sweep's reads and writes over one `Connection` (one transaction)."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def candidates(
        self,
        principal_id: str,
        *,
        since: datetime,
        model: str,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        max_bad_outputs: int,
        limit: int,
        as_of: datetime,
        exclude_addresses: Sequence[str] = (),
    ) -> list[Row[Any]]:
        return semantic_candidates(
            self._connection,
            principal_id,
            since=since,
            model=model,
            rule_version=rule_version,
            prompt_version=prompt_version,
            judge_model=judge_model,
            max_bad_outputs=max_bad_outputs,
            limit=limit,
            as_of=as_of,
            exclude_addresses=exclude_addresses,
        )

    def linked_projects(self, principal_id: str, message_id: str) -> list[str]:
        return semantic_linked_projects(self._connection, principal_id, message_id)

    def participant_projects(
        self,
        principal_id: str,
        message_id: str,
        *,
        as_of: datetime,
        exclude_addresses: Sequence[str],
    ) -> list[str]:
        return semantic_participant_projects(
            self._connection,
            principal_id,
            message_id,
            as_of=as_of,
            exclude_addresses=exclude_addresses,
        )

    def self_addresses(self, principal_id: str) -> tuple[str, ...]:
        return semantic_self_addresses(self._connection, principal_id)

    def message_text(
        self, principal_id: str, message_id: str
    ) -> tuple[str | None, str | None] | None:
        return semantic_message_text(self._connection, principal_id, message_id)

    def open_constraints(self, principal_id: str) -> dict[str, list[dict[str, str | None]]]:
        return semantic_open_constraints(self._connection, principal_id)

    def project_labels(self, principal_id: str) -> dict[str, tuple[str, str | None]]:
        return semantic_project_labels(self._connection, principal_id)

    def upsert(
        self,
        principal_id: str,
        *,
        project_id: str,
        constraint_id: str,
        item_ref: str,
        item_time: datetime,
        score: int,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        at: datetime,
    ) -> str:
        return upsert_semantic_signal(
            self._connection,
            principal_id,
            project_id=project_id,
            constraint_id=constraint_id,
            item_ref=item_ref,
            item_time=item_time,
            score=score,
            rule_version=rule_version,
            prompt_version=prompt_version,
            judge_model=judge_model,
            at=at,
        )

    def retire_stale(
        self, principal_id: str, *, item_ref: str, keep_constraint_ids: Sequence[str]
    ) -> int:
        return retire_stale_semantic_signals(
            self._connection,
            principal_id,
            item_ref=item_ref,
            keep_constraint_ids=keep_constraint_ids,
        )

    def retire_expired(
        self,
        principal_id: str,
        *,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        before: datetime,
    ) -> int:
        return retire_expired_semantic_signals(
            self._connection,
            principal_id,
            rule_version=rule_version,
            prompt_version=prompt_version,
            judge_model=judge_model,
            before=before,
        )

    def record_scan(
        self,
        principal_id: str,
        *,
        message_id: str,
        content_digest: str,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        outcome: str,
        at: datetime,
    ) -> None:
        record_semantic_scan(
            self._connection,
            principal_id,
            message_id=message_id,
            content_digest=content_digest,
            rule_version=rule_version,
            prompt_version=prompt_version,
            judge_model=judge_model,
            outcome=outcome,
            at=at,
        )
