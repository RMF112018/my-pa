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

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from sqlalchemy import Table, func, select
from sqlalchemy.engine import Connection
from sqlalchemy.sql import ColumnElement

from my_pa.contracts.ports import CitationLookupRepository
from my_pa.domain.capture.lifecycle import CaptureLifecycleState
from my_pa.domain.common.citation import eastern_date, eastern_time
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_reports.labels import filename_labels
from my_pa.domain.relationship.entity import (
    CommunicationMethodTypeCode,
    EntityCommunicationMethodState,
    EntityStatus,
)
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
    communication_participants,
    constraint_signals,
    entities,
    entity_communication_methods,
    ingest_snapshot_paths,
    ingest_snapshots,
    intelligence_artifacts,
    knowledge_assertions,
    managed_document_versions,
    managed_documents,
    meeting_attendees,
    meeting_notebook_reads,
    meeting_prep_versions,
    meeting_series,
    meeting_transcripts,
    meetings,
    project_constraints,
    project_report_bindings,
    projects,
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
    contacts, attendees = _names_of(
        connection,
        context,
        sorted({row.sender_address.lower() for row in rows if row.sender_address}),
    )
    linked = _linked_senders(connection, context, ids)
    values: Values = {}
    for row in rows:
        address = (row.sender_address or "").lower()
        values[row.message_id] = {
            "subject": row.subject,
            # Whose address the From line has; a link only where that says nothing.
            "sender": contacts[address] or row.sender_address
            if address in contacts
            else linked.get(row.message_id) or attendees.get(address) or row.sender_address,
            # What the stored time is of: a citation never calls a sent time a received one.
            _TIME_OF.get(row.message_time_basis, "dated"): row.message_time,
        }
    return values


def _linked_senders(
    connection: Connection, context: PrincipalContext, ids: list[str]
) -> dict[str, str]:
    """The one contact that the derived links name as the sender of a mail.

    The links make no difference between the From line and the Sender line (a mail sent on behalf
    of somebody, a shared mailbox). With a second address there is no telling, so there is none."""
    links, seen, mails = source_entity_links, communication_participants, communication_messages
    apart = set(
        connection.scalars(
            select(seen.c.message_id)
            .join(
                mails,
                (mails.c.message_id == seen.c.message_id)
                & matching_partition_criterion(mails, seen),
            )
            .where(
                _mine(seen, context),
                _mine(mails, context),
                seen.c.message_id.in_(ids),
                seen.c.field.in_(("from", "sender")),
                func.lower(seen.c.address) != func.lower(mails.c.sender_address),
            )
        )
    )
    found: dict[str, set[str]] = {}
    for link in connection.execute(
        select(links.c.source_id, links.c.entity_id).where(
            _mine(links, context),
            links.c.source_kind == "communication_message",
            links.c.role == "sender",
            links.c.source_id.in_(ids),
        )
    ):
        if link.source_id not in apart:
            found.setdefault(link.source_id, set()).add(link.entity_id)
    today = _present(connection, context, {one for some in found.values() for one in some})
    named = {mail: {today[one] for one in some if one in today} for mail, some in found.items()}
    return {mail: next(iter(some)).name for mail, some in named.items() if len(some) == 1}


class _Contact(NamedTuple):
    entity_id: str
    name: str
    active: bool


def _present(
    connection: Connection, context: PrincipalContext, ids: set[str]
) -> dict[str, _Contact]:
    """Each contact as it is today: one that was merged is the one it was merged into."""
    known: dict[str, Any] = {}
    asked = set(ids)
    while asked:
        for row in connection.execute(
            select(
                entities.c.entity_id,
                entities.c.display_name,
                entities.c.status,
                entities.c.superseded_by_entity_id,
            ).where(_mine(entities, context), entities.c.entity_id.in_(sorted(asked)))
        ):
            known[row.entity_id] = row
        asked = (
            {row.superseded_by_entity_id for row in known.values() if row.superseded_by_entity_id}
            - known.keys()
            - asked
        )
    today: dict[str, _Contact] = {}
    for one in ids & known.keys():
        row, passed = known[one], {one}
        while (after := row.superseded_by_entity_id) in known and after not in passed:
            row = known[after]
            passed.add(after)
        today[one] = _Contact(
            row.entity_id,
            " ".join(row.display_name.split()),
            row.status == EntityStatus.ACTIVE.value,
        )
    return today


_TIME_OF: Final[Mapping[str, str]] = MappingProxyType(
    {"received": "received_at", "sent": "sent_at"}  # `MessageTimeBasis`, as it is stored
)


def _names_of(
    connection: Connection, context: PrincipalContext, addresses: list[str]
) -> tuple[dict[str, str | None], dict[str, str]]:
    """Whose address it is: the one contact that has it (`None` when several do), and the one name
    that Meetings gave it. Where that is not clear, the address itself is shown."""
    if not addresses:
        return {}, {}
    way, seen = entity_communication_methods, meeting_attendees
    address = func.lower(way.c.normalized_value)
    owners = connection.execute(
        select(address.label("address"), way.c.entity_id).where(
            _mine(way, context),
            address.in_(addresses),
            way.c.method_type_code == CommunicationMethodTypeCode.EMAIL.value,
            way.c.state == EntityCommunicationMethodState.ACTIVE.value,
        )
    ).all()
    today = _present(connection, context, {row.entity_id for row in owners})
    contacts: dict[str, set[str]] = {}
    for row in owners:
        held = today.get(row.entity_id)
        if held is not None and held.active and held.name and "@" not in held.name:
            contacts.setdefault(row.address, set()).add(held.name)
    attendees: dict[str, set[str]] = {}
    for row in connection.execute(
        select(
            func.lower(seen.c.email_normalized).label("address"),
            seen.c.display_name.label("name"),
        ).where(_mine(seen, context), func.lower(seen.c.email_normalized).in_(addresses))
    ):
        name = " ".join((row.name or "").split())
        if name and "@" not in name:
            attendees.setdefault(row.address, set()).add(name)
    return (
        {one: min(said) if len(said) == 1 else None for one, said in contacts.items()},
        {one: min(said) for one, said in attendees.items() if len(said) == 1},
    )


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
        row.entity_id: {
            "display_name": row.display_name,
            "entity_type": row.entity_type.replace("_", " ").capitalize(),
        }
        for row in rows
    }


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
    return {
        row.assertion_id: {
            "statement": f"{_in_words(row.predicate_code)}: "
            f"{_fact(row.value_text, row.value_datetime)}".removesuffix(": ")
        }
        for row in rows
    }


def _in_words(code: str) -> str:
    """``project critical date`` for ``project.critical_date``."""
    return code.replace(".", " ").replace("_", " ")


def _fact(text: str | None, moment: datetime | None) -> str:
    if text is not None:
        return _in_words(text) if _A_CODE.fullmatch(text) else text
    return "" if moment is None else f"{eastern_time(moment)} on {eastern_date(moment)}"


_A_CODE: Final = re.compile(r"[a-z0-9]+(?:[._][a-z0-9]+)*_[a-z0-9]+(?:[._][a-z0-9]+)*")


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
    # is cited "without a title"). An archived root is withdrawn and resolves `unavailable`,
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
        # Corrective cycle 1 (L4): a savepoint, so a failed lookup leaves the
        # read's transaction usable and the read answers uncited.
        with self._connection.begin_nested():
            return loader(self._connection, capture_context(principal_id), ids)
