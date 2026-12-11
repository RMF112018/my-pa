"""The values a record citation shows, read in bulk (WP-CITE).

`SqlCitationLookup.values` answers, for ids of one `IdKind`, the fields that
kind's format in `domain.common.citation.CITATION_FORMATS` names -- titles,
subjects, names, numbers and the instants the format renders. One loader per
citable kind, one statement (or a few) per call, every table constrained to the
caller's own partition through `partition_criterion`. An id that is not the
caller's, or does not exist, is simply absent from the answer. Never a body.

A kind with no loader (`conv`, `tli`: their records have no stored title a
citation could show yet) answers nothing, so every id of it is `unavailable`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from types import MappingProxyType
from typing import Final

from sqlalchemy import Table, select
from sqlalchemy.engine import Connection
from sqlalchemy.sql import ColumnElement

from my_pa.contracts.ports import CitationLookupRepository
from my_pa.domain.capture.lifecycle import CaptureLifecycleState
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_reports.labels import filename_labels
from my_pa.infrastructure.persistence.capture import current_display_label
from my_pa.infrastructure.persistence.capture_lifecycle import capture_lifecycle_states
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    matching_partition_criterion,
    partition_criterion,
)
from my_pa.infrastructure.persistence.tables import (
    captures,
    commitments,
    communication_messages,
    constraint_signals,
    entities,
    ingest_snapshot_paths,
    ingest_snapshots,
    intelligence_artifacts,
    knowledge_assertions,
    managed_document_versions,
    managed_documents,
    meeting_notebook_reads,
    meeting_prep_versions,
    meeting_series,
    meeting_transcripts,
    meetings,
    project_constraints,
    project_report_bindings,
    projects,
    relationship_organizations,
    relationship_people,
    report_roots,
    report_versions,
    schedule_activities,
    schedule_publications,
    schedule_rows,
    situations,
    source_entity_links,
    standup_items,
    standup_list_snapshots,
    standup_signals,
    tasks,
)

__all__ = ["LOADERS", "SqlCitationLookup"]

type Values = dict[str, dict[str, object]]
type Loader = Callable[[Connection, PrincipalContext, list[str]], Values]


def _mine(table: Table, context: PrincipalContext) -> ColumnElement[bool]:
    return partition_criterion(table, context)


def _day(value: object) -> date | None:
    """A stored date (`date`, ISO `YYYY-MM-DD` or `YYYYMMDD` text) as a `date`."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        digits = value.replace("-", "")[:8]
        if len(digits) == 8 and digits.isdigit():
            try:
                return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
            except ValueError:
                return None
    return None


def _project_numbers(
    connection: Connection, context: PrincipalContext, ids: set[str]
) -> dict[str, str | None]:
    if not ids:
        return {}
    rows = connection.execute(
        select(projects.c.project_id, projects.c.project_number).where(
            _mine(projects, context), projects.c.project_id.in_(sorted(ids))
        )
    )
    return {row.project_id: row.project_number for row in rows}


def _messages(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = list(
        connection.execute(
            select(
                communication_messages.c.message_id,
                communication_messages.c.subject,
                communication_messages.c.sender_address,
                communication_messages.c.message_time,
                communication_messages.c.message_time_basis,
            ).where(
                _mine(communication_messages, context),
                communication_messages.c.message_id.in_(ids),
            )
        )
    )
    # The sender is the canonical entity the derived links name as the sender
    # (an organization's display name for a shared organizational mailbox).
    senders: dict[str, str] = {}
    links = source_entity_links
    for link in connection.execute(
        select(links.c.source_id, entities.c.display_name)
        .join(entities, entities.c.entity_id == links.c.entity_id)
        .where(
            _mine(links, context),
            _mine(entities, context),
            links.c.source_kind == "communication_message",
            links.c.role == "sender",
            links.c.source_id.in_(ids),
        )
        .order_by(links.c.source_id, entities.c.entity_id)
    ):
        senders.setdefault(link.source_id, link.display_name)
    return {
        row.message_id: {
            "subject": row.subject,
            "sender": senders.get(row.message_id) or row.sender_address,
            # The sent time; a message whose sent time was not observed shows
            # the time the store selected for it.
            "sent_at": row.message_time,
        }
        for row in rows
    }


def _meetings(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(meetings.c.meeting_id, meetings.c.title, meetings.c.start_at).where(
            _mine(meetings, context), meetings.c.meeting_id.in_(ids)
        )
    )
    return {row.meeting_id: {"title": row.title, "start_at": row.start_at} for row in rows}


def _through_meeting(table: Table, key: str) -> Loader:
    """A record cited by its Meeting's title and scheduled start."""

    def load(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
        column = table.c[key]
        rows = connection.execute(
            select(column.label("record_id"), meetings.c.title, meetings.c.start_at)
            .join(meetings, meetings.c.meeting_id == table.c.meeting_id)
            .where(_mine(table, context), _mine(meetings, context), column.in_(ids))
        )
        return {row.record_id: {"title": row.title, "start_at": row.start_at} for row in rows}

    return load


def _notebook_reads(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    reads = meeting_notebook_reads
    rows = connection.execute(
        select(reads.c.read_id, reads.c.notebook_name, meetings.c.start_at)
        .join(meetings, meetings.c.meeting_id == reads.c.meeting_id)
        .where(_mine(reads, context), _mine(meetings, context), reads.c.read_id.in_(ids))
    )
    return {
        row.read_id: {"notebook_name": row.notebook_name, "meeting_date": row.start_at}
        for row in rows
    }


def _series(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(meeting_series.c.meeting_series_id, meeting_series.c.title).where(
            _mine(meeting_series, context), meeting_series.c.meeting_series_id.in_(ids)
        )
    )
    return {row.meeting_series_id: {"title": row.title} for row in rows}


def _tasks(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(tasks.c.task_id, tasks.c.title).where(
            _mine(tasks, context), tasks.c.task_id.in_(ids)
        )
    )
    return {row.task_id: {"title": row.title} for row in rows}


def _commitments(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(commitments.c.commitment_id, commitments.c.summary).where(
            _mine(commitments, context), commitments.c.commitment_id.in_(ids)
        )
    )
    return {row.commitment_id: {"title": row.summary} for row in rows}


def _entities(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(entities.c.entity_id, entities.c.display_name, entities.c.entity_type).where(
            _mine(entities, context), entities.c.entity_id.in_(ids)
        )
    )
    return {
        row.entity_id: {"display_name": row.display_name, "entity_type": row.entity_type}
        for row in rows
    }


def _relationship_identity(table: Table, key: str, label: str) -> Loader:
    def load(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
        column = table.c[key]
        rows = connection.execute(
            select(column.label("record_id"), table.c.display_name).where(
                _mine(table, context), column.in_(ids)
            )
        )
        return {
            row.record_id: {"display_name": row.display_name, "entity_type": label} for row in rows
        }

    return load


def _projects(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(projects.c.project_id, projects.c.project_number, projects.c.name).where(
            _mine(projects, context), projects.c.project_id.in_(ids)
        )
    )
    return {
        row.project_id: {"project_number": row.project_number, "name": row.name} for row in rows
    }


def _constraints(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = list(
        connection.execute(
            select(
                project_constraints.c.constraint_id,
                project_constraints.c.project_id,
                project_constraints.c.description,
            ).where(
                _mine(project_constraints, context),
                project_constraints.c.constraint_id.in_(ids),
            )
        )
    )
    numbers = _project_numbers(connection, context, {row.project_id for row in rows})
    return {
        row.constraint_id: {
            "project_number": numbers.get(row.project_id),
            "title": row.description,
        }
        for row in rows
    }


def _constraint_signals(
    connection: Connection, context: PrincipalContext, ids: list[str]
) -> Values:
    signals = constraint_signals
    rows = connection.execute(
        select(signals.c.signal_id, project_constraints.c.description, signals.c.created_at)
        .join(
            project_constraints,
            project_constraints.c.constraint_id == signals.c.constraint_id,
        )
        .where(
            _mine(signals, context),
            _mine(project_constraints, context),
            signals.c.signal_id.in_(ids),
        )
    )
    return {
        row.signal_id: {"title": row.description, "signal_date": row.created_at} for row in rows
    }


def _assertions(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(
            knowledge_assertions.c.assertion_id,
            knowledge_assertions.c.predicate_code,
            knowledge_assertions.c.value_text,
            knowledge_assertions.c.value_datetime,
        ).where(
            _mine(knowledge_assertions, context),
            knowledge_assertions.c.assertion_id.in_(ids),
        )
    )
    values: Values = {}
    for row in rows:
        value = row.value_text
        if value is None and row.value_datetime is not None:
            value = row.value_datetime.isoformat()
        values[row.assertion_id] = {"statement": f"{row.predicate_code}: {value or ''}".strip()}
    return values


def _reports(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(report_roots.c.report_id, report_versions.c.title, report_versions.c.report_date)
        .join(report_versions, report_versions.c.version_id == report_roots.c.head_version_id)
        .where(
            _mine(report_roots, context),
            _mine(report_versions, context),
            report_roots.c.report_id.in_(ids),
        )
    )
    return {
        row.report_id: {"title": row.title, "report_date": _day(row.report_date)} for row in rows
    }


def _artifacts(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(
            intelligence_artifacts.c.artifact_id,
            intelligence_artifacts.c.title,
            intelligence_artifacts.c.report_date,
        ).where(
            _mine(intelligence_artifacts, context),
            intelligence_artifacts.c.artifact_id.in_(ids),
        )
    )
    return {
        row.artifact_id: {"title": row.title, "cycle_date": _day(row.report_date)} for row in rows
    }


def _schedule_activities(
    connection: Connection, context: PrincipalContext, ids: list[str]
) -> Values:
    rows = list(
        connection.execute(
            select(
                schedule_activities.c.schedule_activity_id,
                schedule_activities.c.project_id,
                schedule_activities.c.published_activity_id,
            ).where(
                _mine(schedule_activities, context),
                schedule_activities.c.schedule_activity_id.in_(ids),
            )
        )
    )
    names: dict[str, str] = {}
    for row in connection.execute(
        select(schedule_rows.c.schedule_activity_id, schedule_rows.c.activity_name)
        .where(
            _mine(schedule_rows, context),
            schedule_rows.c.schedule_activity_id.in_(ids),
            schedule_rows.c.activity_name.is_not(None),
        )
        .order_by(schedule_rows.c.schedule_activity_id, schedule_rows.c.created_at.desc())
    ):
        names.setdefault(row.schedule_activity_id, row.activity_name)
    numbers = _project_numbers(connection, context, {row.project_id for row in rows})
    return {
        row.schedule_activity_id: {
            "project_number": numbers.get(row.project_id),
            "activity_code": row.published_activity_id,
            "activity_name": names.get(row.schedule_activity_id),
        }
        for row in rows
    }


def _schedule_publications(
    connection: Connection, context: PrincipalContext, ids: list[str]
) -> Values:
    rows = list(
        connection.execute(
            select(
                schedule_publications.c.publication_id,
                schedule_publications.c.project_id,
                schedule_publications.c.data_date,
            ).where(
                _mine(schedule_publications, context),
                schedule_publications.c.publication_id.in_(ids),
            )
        )
    )
    numbers = _project_numbers(connection, context, {row.project_id for row in rows})
    return {
        row.publication_id: {
            "project_number": numbers.get(row.project_id),
            "data_date": _day(row.data_date),
        }
        for row in rows
    }


def _standup_signals(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    signals = standup_signals
    rows = connection.execute(
        select(
            signals.c.signal_id,
            standup_list_snapshots.c.as_of_date,
            standup_items.c.title,
            signals.c.item_key,
        )
        .join(
            standup_list_snapshots,
            standup_list_snapshots.c.snapshot_id == signals.c.snapshot_id,
        )
        .outerjoin(
            standup_items,
            (standup_items.c.snapshot_id == signals.c.snapshot_id)
            & (standup_items.c.item_key == signals.c.item_key)
            & matching_partition_criterion(standup_items, signals),
        )
        .where(
            _mine(signals, context),
            _mine(standup_list_snapshots, context),
            signals.c.signal_id.in_(ids),
        )
    )
    return {
        row.signal_id: {
            "standup_date": _day(row.as_of_date),
            "item_label": row.title or row.item_key,
        }
        for row in rows
    }


def _standup_lists(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    snapshots = standup_list_snapshots
    rows = connection.execute(
        select(snapshots.c.snapshot_id, snapshots.c.list_name, snapshots.c.as_of_date).where(
            _mine(snapshots, context), snapshots.c.snapshot_id.in_(ids)
        )
    )
    return {
        row.snapshot_id: {"title": row.list_name, "as_of": _day(row.as_of_date)} for row in rows
    }


def _pulse_snapshots(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = list(
        connection.execute(
            select(
                ingest_snapshots.c.snapshot_id,
                ingest_snapshots.c.ingest_source_id,
                ingest_snapshots.c.first_seen_at,
            ).where(_mine(ingest_snapshots, context), ingest_snapshots.c.snapshot_id.in_(ids))
        )
    )
    if not rows:
        return {}
    # The labels come from the snapshot's earliest-first-seen path (ruling D4),
    # exactly as the project-report reads label a version.
    paths: dict[str, str] = {}
    for row in connection.execute(
        select(ingest_snapshot_paths.c.snapshot_id, ingest_snapshot_paths.c.relative_path)
        .where(
            _mine(ingest_snapshot_paths, context),
            ingest_snapshot_paths.c.snapshot_id.in_(ids),
        )
        .order_by(
            ingest_snapshot_paths.c.snapshot_id,
            ingest_snapshot_paths.c.first_seen_at,
            ingest_snapshot_paths.c.relative_path,
        )
    ):
        paths.setdefault(row.snapshot_id, row.relative_path)
    sources = sorted({row.ingest_source_id for row in rows})
    bound: dict[str, str] = {}
    for row in connection.execute(
        select(project_report_bindings.c.ingest_source_id, projects.c.project_number)
        .join(projects, projects.c.project_id == project_report_bindings.c.project_id)
        .where(
            _mine(project_report_bindings, context),
            _mine(projects, context),
            project_report_bindings.c.ingest_source_id.in_(sources),
        )
        .order_by(project_report_bindings.c.ingest_source_id)
    ):
        if row.project_number is not None:
            bound.setdefault(row.ingest_source_id, row.project_number)
    values: Values = {}
    for row in rows:
        labels = filename_labels(paths.get(row.snapshot_id, ""))
        values[row.snapshot_id] = {
            "project_number": bound.get(row.ingest_source_id),
            "report_name": labels.slug_label,
            "published_on": _day(labels.date_label) or row.first_seen_at,
        }
    return values


def _captures(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    # Named by its list-safe display label, never by capture text: `capture.list`
    # and `capture.search` must not carry the content (an unlabelled capture
    # cites `unknown`). An archived root is withdrawn and resolves `unavailable`,
    # as an absent one does.
    states = capture_lifecycle_states(connection, ids, context=context)
    ids = [key for key in ids if states.get(key) is CaptureLifecycleState.ACTIVE]
    if not ids:
        return {}
    rows = connection.execute(
        select(
            captures.c.capture_id,
            captures.c.created_at,
            current_display_label(captures.c.capture_id).label("display_label"),
        ).where(_mine(captures, context), captures.c.capture_id.in_(ids))
    )
    return {
        row.capture_id: {"title": row.display_label, "captured_on": row.created_at} for row in rows
    }


def _managed_documents(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    titles: Values = {}
    for row in connection.execute(
        select(managed_document_versions.c.document_id, managed_document_versions.c.title)
        .join(
            managed_documents,
            managed_documents.c.document_id == managed_document_versions.c.document_id,
        )
        .where(
            _mine(managed_documents, context),
            _mine(managed_document_versions, context),
            managed_document_versions.c.document_id.in_(ids),
        )
        .order_by(
            managed_document_versions.c.document_id,
            managed_document_versions.c.version_number.desc(),
        )
    ):
        titles.setdefault(row.document_id, {"title": row.title})
    return titles


def _situations(connection: Connection, context: PrincipalContext, ids: list[str]) -> Values:
    rows = connection.execute(
        select(situations.c.situation_id, situations.c.title).where(
            _mine(situations, context), situations.c.situation_id.in_(ids)
        )
    )
    return {row.situation_id: {"title": row.title} for row in rows}


#: One loader per citable kind that has one. A test keeps every key citable.
LOADERS: Final[Mapping[IdKind, Loader]] = MappingProxyType(
    {
        IdKind.COMMUNICATION_MESSAGE: _messages,
        IdKind.MEETING: _meetings,
        IdKind.MEETING_TRANSCRIPT: _through_meeting(meeting_transcripts, "transcript_id"),
        IdKind.MEETING_PREP_VERSION: _through_meeting(meeting_prep_versions, "prep_version_id"),
        IdKind.NOTEBOOK_READ: _notebook_reads,
        IdKind.MEETING_SERIES: _series,
        IdKind.TASK: _tasks,
        IdKind.COMMITMENT: _commitments,
        IdKind.ENTITY: _entities,
        IdKind.PERSON: _relationship_identity(relationship_people, "person_id", "person"),
        IdKind.ORGANIZATION: _relationship_identity(
            relationship_organizations, "organization_id", "organization"
        ),
        IdKind.PROJECT: _projects,
        IdKind.PROJECT_CONSTRAINT: _constraints,
        IdKind.CONSTRAINT_SIGNAL: _constraint_signals,
        IdKind.KNOWLEDGE_ASSERTION: _assertions,
        IdKind.REPORT: _reports,
        IdKind.INTELLIGENCE_ARTIFACT: _artifacts,
        IdKind.SCHEDULE_ACTIVITY: _schedule_activities,
        IdKind.SCHEDULE_PUBLICATION: _schedule_publications,
        IdKind.STANDUP_SIGNAL: _standup_signals,
        IdKind.STANDUP_LIST_SNAPSHOT: _standup_lists,
        IdKind.INGEST_SNAPSHOT: _pulse_snapshots,
        IdKind.CAPTURE: _captures,
        IdKind.MANAGED_DOCUMENT: _managed_documents,
        IdKind.SITUATION: _situations,
    }
)


class SqlCitationLookup(CitationLookupRepository):
    """`CitationLookupRepository` on one transaction's connection (WP-CITE)."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def values(
        self, principal_id: str, kind: IdKind, record_ids: Sequence[str]
    ) -> Mapping[str, Mapping[str, object]]:
        loader = LOADERS.get(kind)
        ids = sorted(set(record_ids))
        if loader is None or not ids:
            return {}
        return loader(self._connection, capture_context(principal_id), ids)
