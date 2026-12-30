"""The Meeting records tables, behind `contracts.ports.MeetingRepository` (WP-MTG-02).

Eleven tables are reached here and nowhere else: `meeting_series`, `meetings`,
`meeting_attendees`, `meeting_attachments`, `meeting_history`,
`meeting_note_versions`, `meeting_prep_versions` (ADR-020),
`meeting_series_history`, `meeting_write_requests`, and the communications
intelligence WP2 provider bindings `meeting_provider_bindings` and
`meeting_series_provider_bindings`.
Tables of other planes are read and never written: `entities` (the
attendee Person references, share-locked), `projects` (ownership, and the
Project number for the Meeting context batch), the managed-document tables
(ownership, state and the safe title/media projection of an attachment) and,
for the Meeting context batch only (WP5), `meeting_provider_review_marks`
(whether a Meeting is marked `no_provider_event`).

**The Meeting context batch is set-based.** `read_context_inputs` reads every
named Meeting in seven statements whatever their number (core, attendees,
note heads, prep heads, bindings with their series, review marks, Projects),
each `meeting_id IN (...)` under the partition guard. The description and the
note and prep heads are read as `left(content, 20000)` with a longer-than flag:
the identifier scan's inputs (ruling D14), never a body the answer returns.
Its history (WP-SERIESCTX) costs one statement for the whole batch
(`context_history_candidates`) and one more for the heads of the occurrences
kept (`context_history_heads`, metadata only, never a body).

**The partition is reached through the guard, never written by hand.** The
`persistence/constraints.py` idiom, exactly: every SELECT is built through
`principal_scoped` or `_mine` (a one-line wrapper over `partition_criterion`),
every UPDATE composes `_mine`, every INSERT composes `_bound` (a one-line wrapper
over `principal_bound_values`), and every correlated predicate between two
tables composes `matching_partition_criterion` with `_mine` on the outer table.
There is no hand-written partition comparison, and the Principal is only ever a
parameter: nothing here reads it back from a row or a record.

**Lock order is the package section 35.10 order, and it is structural.** Every
provider binding writer first takes the per-Principal binding-writer advisory
lock (`lock_provider_binding_writers`, class
`MEETING_PROVIDER_BINDING_LOCK_CLASS`, WP3b ruling D8). The
only row locks this module takes are, first, a Meeting provider binding row `FOR
UPDATE` when the write is a provider bind, unbind or sync (communications
intelligence WP2: binding before Meeting, the one order every provider path
uses), then the Meeting or MeetingSeries parent `FOR
UPDATE` and the attendee Person Entities `FOR SHARE`, the latter sorted by
`entity_id` in SQL so two writers naming the same Entities lock them in the same
order. Children are read under the parent lock without locks of their own, and
Project and ManagedDocument references are nonlocking reads: their composite
same-Principal foreign keys supply the structural custody.

**Arbitration is the write-request primary key.** A reservation is an `INSERT
... ON CONFLICT DO NOTHING` on `(principal_id, capability, idempotency_key)`.
PostgreSQL makes a concurrent second insert wait for the first transaction and
then report the conflict, so the loser reads the committed winner and classifies
it; it never sees a raw `IntegrityError`.

**Search is the package section 34.15 statement.** One `websearch_to_tsquery`
under the `simple` configuration, matched against the Meeting core text, the
series title through its own correlated `EXISTS`, or the current note head or
the current prep head (ADR-020 C5), each through a correlated `EXISTS` with a
`NOT EXISTS` successor test. The text-search
configuration and the empty and separator strings are rendered as SQL literals,
never bound, so each expression is the same tree as its functional GIN index.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Integer,
    Select,
    Table,
    Text,
    and_,
    column,
    delete,
    func,
    insert,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import ARRAY, REGCONFIG
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row, RowMapping

from my_pa.contracts.ports import (
    CoveredProviderBinding,
    MeetingAttachmentRecord,
    MeetingAttendeeRecord,
    MeetingContextInput,
    MeetingCursorAnchor,
    MeetingEntityState,
    MeetingHistoryCandidate,
    MeetingHistoryHead,
    MeetingHistoryPrep,
    MeetingListPage,
    MeetingMatchCandidate,
    MeetingNoteRecord,
    MeetingNoteVersionPage,
    MeetingNoteVersionRecord,
    MeetingPrepRecord,
    MeetingPrepVersionRecord,
    MeetingProviderBindingRecord,
    MeetingRecord,
    MeetingRecordHead,
    MeetingRecordNoteHead,
    MeetingRepository,
    MeetingSeriesProviderBindingRecord,
    MeetingTranscriptRecord,
    MeetingWriteRequestRecord,
    RepositoryFailureError,
)
from my_pa.contracts.v1.meetings import (
    MeetingAttachmentView,
    MeetingAttendeeView,
    MeetingHistoryView,
    MeetingListEntry,
    MeetingNoteVersionEntry,
    MeetingNoteView,
    MeetingProviderBindingView,
    MeetingSeriesHistoryView,
    MeetingSeriesView,
    MeetingView,
)
from my_pa.domain.documents.managed import DocumentState, LifecycleTransition
from my_pa.domain.meeting.availability import MeetingFacts
from my_pa.domain.meeting.context import (
    HISTORY_EXCLUDED_STATUSES,
    HISTORY_TITLE_PREFIXES,
    IDENTIFIER_SCAN_CHARACTERS,
    ContextText,
    HistoryTarget,
    PastOccurrence,
)
from my_pa.domain.meeting.model import (
    AttendeeResponseStatus,
    MeetingActor,
    MeetingAttachmentAvailability,
    MeetingCursorError,
    MeetingHistoryAction,
    MeetingIdempotencyConflictError,
    MeetingListRequest,
    MeetingOutcome,
    MeetingSearchRequest,
    MeetingSortDirection,
    MeetingStatus,
    MeetingTimeScope,
)
from my_pa.domain.meeting_sync.model import ProviderBindingState, ProviderEventIdFormat
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    entities,
    managed_document_lifecycle_events,
    managed_document_versions,
    managed_documents,
    meeting_attachments,
    meeting_attendees,
    meeting_history,
    meeting_note_versions,
    meeting_notebook_reads,
    meeting_prep_versions,
    meeting_provider_bindings,
    meeting_provider_review_marks,
    meeting_record_ready_pairs,
    meeting_series,
    meeting_series_history,
    meeting_series_provider_bindings,
    meeting_transcripts,
    meeting_write_requests,
    meetings,
    projects,
)

__all__ = ["MEETING_PROVIDER_BINDING_LOCK_CLASS", "SqlMeetingRepository"]

#: The advisory-lock class of the per-Principal binding-writer lock (WP3b,
#: Manager ruling D8): `pg_advisory_xact_lock(class, hashtext(principal_id))`,
#: the two-key form, so it shares no key space with any one-key lock. ASCII
#: "MPSB" (meeting provider sync binding), distinct from every other two-key
#: class in the repository (`LINE`, `SCPM`, `SSCP`).
MEETING_PROVIDER_BINDING_LOCK_CLASS: Final = 0x4D505342


def _mine(table: Table, principal_id: str) -> ColumnElement[bool]:
    return partition_criterion(table, capture_context(principal_id))


def _bound(table: Table, principal_id: str, values: dict[str, object]) -> dict[str, object]:
    return principal_bound_values(values, table, capture_context(principal_id))


#: The named primary key of `meeting_write_requests`, the one conflict target a
#: reservation absorbs. Named rather than spelled as columns, so a conflict on
#: any other constraint still raises.
_WRITE_REQUEST_KEY: Final = "meeting_write_requests_pkey"

#: The text-search configuration, rendered as a literal: a bound configuration
#: compiles to a parameter, and a parameter is a different expression tree from
#: the `'simple'` constant every Meeting GIN index was built over.
_SIMPLE: Final = literal_column("'simple'", REGCONFIG)
#: The two string constants the core-text expression concatenates, rendered as
#: literals for the same reason.
_EMPTY: Final = literal_column("''", Text)
_SPACE: Final = literal_column("' '", Text)

#: The note version that supersedes another, as a second reference to the one
#: note table. A `Table`-typed alias so the partition helpers accept it; at run
#: time every helper reads only its column collection, which the alias has.
_SUCCESSOR: Final = cast(Table, meeting_note_versions.alias("successor"))
#: The prep version that supersedes another (ADR-020), on the same argument.
_PREP_SUCCESSOR: Final = cast(Table, meeting_prep_versions.alias("prep_successor"))

_MEETING_COLUMNS: Final = (
    meetings.c.meeting_id,
    meetings.c.meeting_series_id,
    meetings.c.title,
    meetings.c.start_at,
    meetings.c.end_at,
    meetings.c.timezone_name,
    meetings.c.status,
    meetings.c.cancelled_at,
    meetings.c.location_text,
    meetings.c.virtual_meeting_url,
    meetings.c.description,
    meetings.c.project_id,
    meetings.c.version,
    meetings.c.created_at,
    meetings.c.updated_at,
)

_SERIES_COLUMNS: Final = (
    meeting_series.c.meeting_series_id,
    meeting_series.c.title,
    meeting_series.c.version,
    meeting_series.c.created_at,
    meeting_series.c.updated_at,
)


# ------------------------------------------------------------------ expressions


def _core_document() -> ColumnElement[Any]:
    """The Meeting core text, the same expression as `meetings_core_text`."""
    return func.to_tsvector(
        _SIMPLE,
        func.coalesce(meetings.c.title, _EMPTY)
        .concat(_SPACE)
        .concat(func.coalesce(meetings.c.description, _EMPTY))
        .concat(_SPACE)
        .concat(func.coalesce(meetings.c.location_text, _EMPTY)),
    )


def _series_document() -> ColumnElement[Any]:
    """The series title text, the same expression as `meeting_series_title_text`."""
    return func.to_tsvector(_SIMPLE, func.coalesce(meeting_series.c.title, _EMPTY))


def _note_document() -> ColumnElement[Any]:
    """The note body text, the same expression as `meeting_note_versions_text`."""
    return func.to_tsvector(_SIMPLE, meeting_note_versions.c.content_markdown)


def _prep_document() -> ColumnElement[Any]:
    """The prep body text, the same expression as `meeting_prep_versions_text`."""
    return func.to_tsvector(_SIMPLE, meeting_prep_versions.c.content_markdown)


def _series_title() -> ColumnElement[Any]:
    """The occurrence's series title, correlated to the outer Meeting row."""
    return (
        select(meeting_series.c.title)
        .where(
            matching_partition_criterion(meeting_series, meetings),
            meeting_series.c.meeting_series_id == meetings.c.meeting_series_id,
        )
        .scalar_subquery()
    )


def _series_version() -> ColumnElement[Any]:
    """The occurrence's series version, correlated to the outer Meeting row (D-21)."""
    return (
        select(meeting_series.c.version)
        .where(
            matching_partition_criterion(meeting_series, meetings),
            meeting_series.c.meeting_series_id == meetings.c.meeting_series_id,
        )
        .scalar_subquery()
    )


def _active_count(table: Table) -> ColumnElement[Any]:
    """How many active relations of `table` the outer Meeting row has."""
    return (
        select(func.count())
        .select_from(table)
        .where(
            matching_partition_criterion(table, meetings),
            table.c.meeting_id == meetings.c.meeting_id,
            table.c.removed_at.is_(None),
        )
        .scalar_subquery()
    )


def _document_head(column: ColumnElement[Any]) -> ColumnElement[Any]:
    """`column` of the attached document's newest version, read at read time.

    No snapshot: the ManagedDocument keeps custody of its metadata, and an
    attachment projects whatever the current head says.
    """
    return (
        select(column)
        .where(
            matching_partition_criterion(managed_document_versions, meeting_attachments),
            managed_document_versions.c.document_id == meeting_attachments.c.document_id,
        )
        .order_by(managed_document_versions.c.version_number.desc())
        .limit(1)
        .scalar_subquery()
    )


def _with_active_attendee(predicate: ColumnElement[bool]) -> ColumnElement[bool]:
    """The outer Meeting has an active attendee satisfying `predicate`.

    An `EXISTS`, never a join: a join would repeat a Meeting once per matching
    attendee, and the partial active-attendee indexes serve the probe.
    """
    return (
        select(meeting_attendees.c.attendee_id)
        .where(
            matching_partition_criterion(meeting_attendees, meetings),
            meeting_attendees.c.meeting_id == meetings.c.meeting_id,
            meeting_attendees.c.removed_at.is_(None),
            predicate,
        )
        .exists()
    )


#: PREPLOOP WP1: the conflict target a replayed or concurrent record-ready pair
#: absorbs. Named, so a conflict on the ready number (the primary key) still raises.
_READY_PAIR_KEY: Final = "one_meeting_record_ready_event_per_pair"

#: Every `meeting_transcripts` column but the text snapshot.
_TRANSCRIPT_COLUMNS: Final = tuple(
    column
    for column in meeting_transcripts.c
    if column.name not in {"principal_id", "content_text"}
)


def _transcript_record(mapping: RowMapping) -> MeetingTranscriptRecord:
    return MeetingTranscriptRecord(
        **{column.name: mapping[column.name] for column in _TRANSCRIPT_COLUMNS}
    )


def _has_no_successor() -> ColumnElement[bool]:
    """The note version in scope is its Meeting's current head."""
    return ~(
        select(_SUCCESSOR.c.note_version_id)
        .where(
            matching_partition_criterion(_SUCCESSOR, meeting_note_versions),
            _SUCCESSOR.c.meeting_id == meeting_note_versions.c.meeting_id,
            _SUCCESSOR.c.supersedes_note_version_id == meeting_note_versions.c.note_version_id,
        )
        .exists()
    )


def _prep_has_no_successor() -> ColumnElement[bool]:
    """The prep version in scope is its Meeting's current head (ADR-020 C1)."""
    return ~(
        select(_PREP_SUCCESSOR.c.prep_version_id)
        .where(
            matching_partition_criterion(_PREP_SUCCESSOR, meeting_prep_versions),
            _PREP_SUCCESSOR.c.meeting_id == meeting_prep_versions.c.meeting_id,
            _PREP_SUCCESSOR.c.supersedes_prep_version_id == meeting_prep_versions.c.prep_version_id,
        )
        .exists()
    )


#: The columns of one prep version as the prep reads return it.
_PREP_COLUMNS: Final = (
    meeting_prep_versions.c.prep_version_id,
    meeting_prep_versions.c.meeting_id,
    meeting_prep_versions.c.version_number,
    meeting_prep_versions.c.supersedes_prep_version_id,
    meeting_prep_versions.c.content_sha256,
    meeting_prep_versions.c.content_markdown,
    meeting_prep_versions.c.recorded_at,
)


def _to_prep_version(row: Row[Any]) -> MeetingPrepVersionRecord:
    mapping = row._mapping
    return MeetingPrepVersionRecord(
        prep_version_id=mapping["prep_version_id"],
        meeting_id=mapping["meeting_id"],
        version_number=mapping["version_number"],
        supersedes_prep_version_id=mapping["supersedes_prep_version_id"],
        content_sha256=mapping["content_sha256"],
        body=mapping["content_markdown"],
        recorded_at=mapping["recorded_at"],
        is_current=bool(mapping["is_current"]),
    )


#: The columns of one note version as the S1 note-history reads return it.
_NOTE_HISTORY_COLUMNS: Final = (
    meeting_note_versions.c.note_version_id,
    meeting_note_versions.c.meeting_id,
    meeting_note_versions.c.version_number,
    meeting_note_versions.c.supersedes_note_version_id,
    meeting_note_versions.c.content_sha256,
    meeting_note_versions.c.content_markdown,
    meeting_note_versions.c.recorded_at,
)


def _to_note_version(row: Row[Any]) -> MeetingNoteVersionRecord:
    mapping = row._mapping
    return MeetingNoteVersionRecord(
        note_version_id=mapping["note_version_id"],
        meeting_id=mapping["meeting_id"],
        version_number=mapping["version_number"],
        supersedes_note_version_id=mapping["supersedes_note_version_id"],
        content_sha256=mapping["content_sha256"],
        body=mapping["content_markdown"],
        recorded_at=mapping["recorded_at"],
        is_current=bool(mapping["is_current"]),
    )


def _matches(query: str) -> ColumnElement[bool]:
    """Package section 34.15: core text, series-title branch, current-note branch.

    ADR-020 C5 adds the current-prep branch, the note branch's exact parallel.
    """
    tsquery = func.websearch_to_tsquery(_SIMPLE, literal(query, Text))
    series_branch = (
        select(meeting_series.c.meeting_series_id)
        .where(
            matching_partition_criterion(meeting_series, meetings),
            meeting_series.c.meeting_series_id == meetings.c.meeting_series_id,
            _series_document().bool_op("@@")(tsquery),
        )
        .exists()
    )
    note_branch = (
        select(meeting_note_versions.c.note_version_id)
        .where(
            matching_partition_criterion(meeting_note_versions, meetings),
            meeting_note_versions.c.meeting_id == meetings.c.meeting_id,
            _has_no_successor(),
            _note_document().bool_op("@@")(tsquery),
        )
        .exists()
    )
    prep_branch = (
        select(meeting_prep_versions.c.prep_version_id)
        .where(
            matching_partition_criterion(meeting_prep_versions, meetings),
            meeting_prep_versions.c.meeting_id == meetings.c.meeting_id,
            _prep_has_no_successor(),
            _prep_document().bool_op("@@")(tsquery),
        )
        .exists()
    )
    return or_(_core_document().bool_op("@@")(tsquery), series_branch, note_branch, prep_branch)


def _filters(request: MeetingListRequest, now: datetime) -> list[ColumnElement[bool]]:
    """The request's structured filters, ANDed. The partition is added by the caller."""
    criteria: list[ColumnElement[bool]] = []
    if request.meeting_series_id is not None:
        criteria.append(meetings.c.meeting_series_id == request.meeting_series_id)
    if request.project_id is not None:
        criteria.append(meetings.c.project_id == request.project_id)
    if request.start_at_from is not None:
        criteria.append(meetings.c.start_at >= request.start_at_from)
    if request.start_at_before is not None:
        criteria.append(meetings.c.start_at < request.start_at_before)
    if request.status is not None:
        criteria.append(meetings.c.status == MeetingStatus(request.status).value)
    scope = MeetingTimeScope(request.time_scope)
    if scope is MeetingTimeScope.UPCOMING:
        criteria.append(func.coalesce(meetings.c.end_at, meetings.c.start_at) >= now)
    elif scope is MeetingTimeScope.PAST:
        criteria.append(func.coalesce(meetings.c.end_at, meetings.c.start_at) < now)
    if request.attendee_entity_id is not None:
        criteria.append(
            _with_active_attendee(meeting_attendees.c.entity_id == request.attendee_entity_id)
        )
    if request.attendee_email is not None:
        criteria.append(
            _with_active_attendee(meeting_attendees.c.email_normalized == request.attendee_email)
        )
    return criteria


# --------------------------------------------------------------------- hydration


def _to_series(row: Row[Any]) -> MeetingSeriesView:
    mapping = row._mapping
    return MeetingSeriesView(
        meeting_series_id=mapping["meeting_series_id"],
        title=mapping["title"],
        version=mapping["version"],
        created_at=mapping["created_at"],
        updated_at=mapping["updated_at"],
    )


def _to_meeting_receipt(mapping: RowMapping) -> MeetingHistoryView:
    return MeetingHistoryView(
        history_id=mapping["receipt_history_id"],
        meeting_id=mapping["receipt_meeting_id"],
        action=MeetingHistoryAction(mapping["receipt_action"]),
        actor=MeetingActor(mapping["receipt_actor"]),
        outcome=MeetingOutcome(mapping["receipt_outcome"]),
        before_version=mapping["receipt_before_version"],
        after_version=mapping["receipt_after_version"],
        occurred_at=mapping["receipt_occurred_at"],
        recorded_at=mapping["receipt_recorded_at"],
    )


def _to_series_receipt(mapping: RowMapping) -> MeetingSeriesHistoryView:
    return MeetingSeriesHistoryView(
        series_history_id=mapping["series_receipt_id"],
        meeting_series_id=mapping["series_receipt_series_id"],
        action=MeetingHistoryAction(mapping["series_receipt_action"]),
        actor=MeetingActor(mapping["series_receipt_actor"]),
        outcome=MeetingOutcome(mapping["series_receipt_outcome"]),
        before_version=mapping["series_receipt_before_version"],
        after_version=mapping["series_receipt_after_version"],
        occurred_at=mapping["series_receipt_occurred_at"],
        recorded_at=mapping["series_receipt_recorded_at"],
    )


def _to_list_entry(row: Row[Any]) -> MeetingListEntry:
    mapping = row._mapping
    return MeetingListEntry(
        meeting_id=mapping["meeting_id"],
        meeting_series_id=mapping["meeting_series_id"],
        series_title=mapping["series_title"],
        series_version=mapping["series_version"],
        title=mapping["title"],
        status=MeetingStatus(mapping["status"]),
        start_at=mapping["start_at"],
        end_at=mapping["end_at"],
        timezone_name=mapping["timezone_name"],
        location_text=mapping["location_text"],
        project_id=mapping["project_id"],
        version=mapping["version"],
        attendee_count=mapping["attendee_count"],
        attachment_count=mapping["attachment_count"],
        updated_at=mapping["updated_at"],
    )


def _availability(title: str | None, transition: str | None) -> MeetingAttachmentAvailability:
    if title is None:
        return MeetingAttachmentAvailability.UNAVAILABLE
    if transition is None:
        return MeetingAttachmentAvailability.ACTIVE
    state = LifecycleTransition(transition).resulting_state()
    if state is DocumentState.ARCHIVED:
        return MeetingAttachmentAvailability.ARCHIVED
    return MeetingAttachmentAvailability.ACTIVE


class SqlMeetingRepository(MeetingRepository):
    """`MeetingRepository`, over the general unit of work's `Connection`.

    Takes the connection rather than opening one: the caller owns the
    transaction, and this class only issues statements on it. Nothing here
    commits.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- write-request arbitration ---------------------------------------

    def reserve_write_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        request_digest: str,
        *,
        created_at: datetime,
    ) -> MeetingWriteRequestRecord | None:
        inserted = self._connection.execute(
            pg_insert(meeting_write_requests)
            .values(
                _bound(
                    meeting_write_requests,
                    principal_id,
                    {
                        "capability": capability,
                        "idempotency_key": idempotency_key,
                        "request_digest": request_digest,
                        "created_at": created_at,
                    },
                )
            )
            .on_conflict_do_nothing(constraint=_WRITE_REQUEST_KEY)
            .returning(meeting_write_requests.c.capability)
        ).first()
        if inserted is not None:
            return None

        # The key was taken. `ON CONFLICT` waited for the transaction that holds
        # it, so the row read here is that transaction's committed outcome.
        winner = self.read_write_request(principal_id, capability, idempotency_key)
        if winner is None:
            # A conflict on the primary key with no row behind it: the store is
            # inconsistent, not something a caller can repair.
            raise RepositoryFailureError
        if winner.request_digest != request_digest:
            raise MeetingIdempotencyConflictError()
        if winner.completed_at is None:
            # The same request, still incomplete after its owner ended. Never
            # stolen: an unproven reservation is an internal failure (35.7).
            raise RepositoryFailureError
        return winner

    def read_write_request(
        self, principal_id: str, capability: str, idempotency_key: str
    ) -> MeetingWriteRequestRecord | None:
        request = meeting_write_requests
        row = self._connection.execute(
            select(
                request.c.capability,
                request.c.request_digest,
                request.c.created_at,
                request.c.completed_at,
                request.c.meeting_id,
                request.c.meeting_series_id,
                request.c.meeting_history_id,
                request.c.meeting_series_history_id,
                request.c.result_version,
                meeting_history.c.history_id.label("receipt_history_id"),
                meeting_history.c.meeting_id.label("receipt_meeting_id"),
                meeting_history.c.action.label("receipt_action"),
                meeting_history.c.actor.label("receipt_actor"),
                meeting_history.c.outcome.label("receipt_outcome"),
                meeting_history.c.before_version.label("receipt_before_version"),
                meeting_history.c.after_version.label("receipt_after_version"),
                meeting_history.c.occurred_at.label("receipt_occurred_at"),
                meeting_history.c.recorded_at.label("receipt_recorded_at"),
                meeting_series_history.c.series_history_id.label("series_receipt_id"),
                meeting_series_history.c.meeting_series_id.label("series_receipt_series_id"),
                meeting_series_history.c.action.label("series_receipt_action"),
                meeting_series_history.c.actor.label("series_receipt_actor"),
                meeting_series_history.c.outcome.label("series_receipt_outcome"),
                meeting_series_history.c.before_version.label("series_receipt_before_version"),
                meeting_series_history.c.after_version.label("series_receipt_after_version"),
                meeting_series_history.c.occurred_at.label("series_receipt_occurred_at"),
                meeting_series_history.c.recorded_at.label("series_receipt_recorded_at"),
            )
            .select_from(
                request.outerjoin(
                    meeting_history,
                    and_(
                        matching_partition_criterion(meeting_history, request),
                        meeting_history.c.history_id == request.c.meeting_history_id,
                    ),
                ).outerjoin(
                    meeting_series_history,
                    and_(
                        matching_partition_criterion(meeting_series_history, request),
                        meeting_series_history.c.series_history_id
                        == request.c.meeting_series_history_id,
                    ),
                )
            )
            .where(
                _mine(request, principal_id),
                request.c.capability == capability,
                request.c.idempotency_key == idempotency_key,
            )
        ).one_or_none()
        if row is None:
            return None
        mapping = row._mapping
        return MeetingWriteRequestRecord(
            capability=mapping["capability"],
            request_digest=mapping["request_digest"],
            created_at=mapping["created_at"],
            completed_at=mapping["completed_at"],
            meeting_id=mapping["meeting_id"],
            meeting_series_id=mapping["meeting_series_id"],
            meeting_history_id=mapping["meeting_history_id"],
            meeting_series_history_id=mapping["meeting_series_history_id"],
            result_version=mapping["result_version"],
            meeting_receipt=(
                None if mapping["receipt_history_id"] is None else _to_meeting_receipt(mapping)
            ),
            series_receipt=(
                None if mapping["series_receipt_id"] is None else _to_series_receipt(mapping)
            ),
        )

    def complete_write_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        *,
        request_digest: str,
        meeting_id: str | None,
        meeting_series_id: str | None,
        meeting_history_id: str | None,
        meeting_series_history_id: str | None,
        result_version: int,
        completed_at: datetime,
    ) -> None:
        completed = self._connection.execute(
            update(meeting_write_requests)
            .where(
                _mine(meeting_write_requests, principal_id),
                meeting_write_requests.c.capability == capability,
                meeting_write_requests.c.idempotency_key == idempotency_key,
                meeting_write_requests.c.request_digest == request_digest,
                meeting_write_requests.c.completed_at.is_(None),
            )
            .values(
                meeting_id=meeting_id,
                meeting_series_id=meeting_series_id,
                meeting_history_id=meeting_history_id,
                meeting_series_history_id=meeting_series_history_id,
                result_version=result_version,
                completed_at=completed_at,
            )
            .returning(meeting_write_requests.c.capability)
        ).first()
        if completed is None:
            raise RepositoryFailureError

    # --- parent locks and reference reads ---------------------------------

    def lock_meeting_for_update(self, principal_id: str, meeting_id: str) -> MeetingView | None:
        locked = self._connection.execute(
            principal_scoped(
                select(meetings.c.meeting_id),
                meetings,
                capture_context(principal_id),
            )
            .where(meetings.c.meeting_id == meeting_id)
            .with_for_update()
        ).one_or_none()
        if locked is None:
            return None
        return self.read_meeting(principal_id, meeting_id)

    def lock_series_for_update(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesView | None:
        row = self._connection.execute(
            self._series_statement(principal_id, meeting_series_id).with_for_update()
        ).one_or_none()
        return None if row is None else _to_series(row)

    def read_owned_series(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesView | None:
        row = self._connection.execute(
            self._series_statement(principal_id, meeting_series_id)
        ).one_or_none()
        return None if row is None else _to_series(row)

    def share_lock_person_entities(
        self, principal_id: str, entity_ids: Collection[str]
    ) -> tuple[MeetingEntityState, ...]:
        wanted = sorted(set(entity_ids))
        if not wanted:
            return ()
        rows = self._connection.execute(
            principal_scoped(
                select(entities.c.entity_id, entities.c.entity_type, entities.c.status),
                entities,
                capture_context(principal_id),
            )
            .where(entities.c.entity_id.in_(wanted))
            # The sort sits below the row locks in the plan, so the locks are
            # taken in ascending `entity_id` order: a deterministic multi-Entity
            # lock order for every Meeting writer.
            .order_by(entities.c.entity_id.asc())
            .with_for_update(read=True)
        ).all()
        return tuple(
            MeetingEntityState(
                entity_id=row._mapping["entity_id"],
                entity_type=row._mapping["entity_type"],
                status=row._mapping["status"],
            )
            for row in rows
        )

    def project_is_owned(self, principal_id: str, project_id: str) -> bool:
        row = self._connection.execute(
            principal_scoped(
                select(projects.c.project_id),
                projects,
                capture_context(principal_id),
            ).where(projects.c.project_id == project_id)
        ).first()
        return row is not None

    def owned_managed_documents(
        self, principal_id: str, document_ids: Collection[str]
    ) -> Mapping[str, DocumentState]:
        wanted = sorted(set(document_ids))
        if not wanted:
            return {}
        latest = (
            select(managed_document_lifecycle_events.c.transition)
            .where(
                matching_partition_criterion(managed_document_lifecycle_events, managed_documents),
                managed_document_lifecycle_events.c.document_id == managed_documents.c.document_id,
            )
            .order_by(managed_document_lifecycle_events.c.sequence_number.desc())
            .limit(1)
            .scalar_subquery()
        )
        rows = self._connection.execute(
            principal_scoped(
                select(managed_documents.c.document_id, latest.label("transition")),
                managed_documents,
                capture_context(principal_id),
            ).where(managed_documents.c.document_id.in_(wanted))
        ).all()
        found: dict[str, DocumentState] = {}
        for row in rows:
            transition = row._mapping["transition"]
            found[row._mapping["document_id"]] = (
                DocumentState.ACTIVE
                if transition is None
                else LifecycleTransition(transition).resulting_state()
            )
        return found

    # --- writes ------------------------------------------------------------

    def insert_series(self, principal_id: str, series: MeetingSeriesView) -> None:
        self._connection.execute(
            insert(meeting_series).values(
                _bound(
                    meeting_series,
                    principal_id,
                    {
                        "meeting_series_id": series.meeting_series_id,
                        "title": series.title,
                        "version": series.version,
                        "created_at": series.created_at,
                        "updated_at": series.updated_at,
                    },
                )
            )
        )

    def update_series_title(
        self,
        principal_id: str,
        meeting_series_id: str,
        *,
        title: str,
        version: int,
        updated_at: datetime,
    ) -> None:
        changed = self._connection.execute(
            update(meeting_series)
            .where(
                _mine(meeting_series, principal_id),
                meeting_series.c.meeting_series_id == meeting_series_id,
            )
            .values(title=title, version=version, updated_at=updated_at)
            .returning(meeting_series.c.meeting_series_id)
        ).first()
        if changed is None:
            raise RepositoryFailureError

    def insert_series_history(
        self,
        principal_id: str,
        receipt: MeetingSeriesHistoryView,
        *,
        idempotency_key: str,
        request_digest: str,
    ) -> None:
        self._connection.execute(
            insert(meeting_series_history).values(
                _bound(
                    meeting_series_history,
                    principal_id,
                    {
                        "series_history_id": receipt.series_history_id,
                        "meeting_series_id": receipt.meeting_series_id,
                        "action": MeetingHistoryAction(receipt.action).value,
                        "actor": MeetingActor(receipt.actor).value,
                        "outcome": MeetingOutcome(receipt.outcome).value,
                        "before_version": receipt.before_version,
                        "after_version": receipt.after_version,
                        "idempotency_key": idempotency_key,
                        "request_digest": request_digest,
                        "occurred_at": receipt.occurred_at,
                        "recorded_at": receipt.recorded_at,
                    },
                )
            )
        )

    def insert_meeting(self, principal_id: str, meeting: MeetingRecord) -> None:
        self._connection.execute(
            insert(meetings).values(
                _bound(
                    meetings,
                    principal_id,
                    {
                        "meeting_id": meeting.meeting_id,
                        "created_at": meeting.created_at,
                        **_mutable_meeting_values(meeting),
                    },
                )
            )
        )

    def update_meeting(self, principal_id: str, meeting: MeetingRecord) -> None:
        changed = self._connection.execute(
            update(meetings)
            .where(
                _mine(meetings, principal_id),
                meetings.c.meeting_id == meeting.meeting_id,
            )
            .values(**_mutable_meeting_values(meeting))
            .returning(meetings.c.meeting_id)
        ).first()
        if changed is None:
            raise RepositoryFailureError

    def retire_attendees(
        self,
        principal_id: str,
        meeting_id: str,
        attendee_ids: Collection[str],
        *,
        removed_at: datetime,
    ) -> int:
        return self._retire(
            meeting_attendees,
            meeting_attendees.c.attendee_id,
            principal_id,
            meeting_id,
            attendee_ids,
            removed_at,
        )

    def insert_attendees(
        self,
        principal_id: str,
        meeting_id: str,
        attendees: Sequence[MeetingAttendeeRecord],
        *,
        added_at: datetime,
    ) -> None:
        if not attendees:
            return
        self._connection.execute(
            insert(meeting_attendees),
            [
                _bound(
                    meeting_attendees,
                    principal_id,
                    {
                        "attendee_id": record.attendee_id,
                        "meeting_id": meeting_id,
                        "entity_id": record.attendee.entity_id,
                        "display_name": record.attendee.display_name,
                        "email_normalized": record.attendee.email_normalized,
                        "is_organizer": record.attendee.is_organizer,
                        "response_status": AttendeeResponseStatus(
                            record.attendee.response_status
                        ).value,
                        "added_at": added_at,
                        "removed_at": None,
                    },
                )
                for record in attendees
            ],
        )

    def retire_attachments(
        self,
        principal_id: str,
        meeting_id: str,
        attachment_ids: Collection[str],
        *,
        removed_at: datetime,
    ) -> int:
        return self._retire(
            meeting_attachments,
            meeting_attachments.c.attachment_id,
            principal_id,
            meeting_id,
            attachment_ids,
            removed_at,
        )

    def insert_attachments(
        self,
        principal_id: str,
        meeting_id: str,
        attachments: Sequence[MeetingAttachmentRecord],
        *,
        added_at: datetime,
    ) -> None:
        if not attachments:
            return
        self._connection.execute(
            insert(meeting_attachments),
            [
                _bound(
                    meeting_attachments,
                    principal_id,
                    {
                        "attachment_id": record.attachment_id,
                        "meeting_id": meeting_id,
                        "document_id": record.document_id,
                        "added_at": added_at,
                        "removed_at": None,
                    },
                )
                for record in attachments
            ],
        )

    def insert_meeting_history(
        self,
        principal_id: str,
        receipt: MeetingHistoryView,
        *,
        meeting_series_id: str | None,
        idempotency_key: str,
        request_digest: str,
    ) -> None:
        self._connection.execute(
            insert(meeting_history).values(
                _bound(
                    meeting_history,
                    principal_id,
                    {
                        "history_id": receipt.history_id,
                        "meeting_id": receipt.meeting_id,
                        "meeting_series_id": meeting_series_id,
                        "action": MeetingHistoryAction(receipt.action).value,
                        "actor": MeetingActor(receipt.actor).value,
                        "outcome": MeetingOutcome(receipt.outcome).value,
                        "before_version": receipt.before_version,
                        "after_version": receipt.after_version,
                        "idempotency_key": idempotency_key,
                        "request_digest": request_digest,
                        "occurred_at": receipt.occurred_at,
                        "recorded_at": receipt.recorded_at,
                    },
                )
            )
        )

    def insert_note_version(self, principal_id: str, note: MeetingNoteRecord) -> None:
        self._connection.execute(
            insert(meeting_note_versions).values(
                _bound(
                    meeting_note_versions,
                    principal_id,
                    {
                        "note_version_id": note.note_version_id,
                        "meeting_id": note.meeting_id,
                        "version_number": note.version_number,
                        "supersedes_note_version_id": note.supersedes_note_version_id,
                        "content_markdown": note.content_markdown,
                        "content_sha256": note.content_sha256,
                        "meeting_history_id": note.meeting_history_id,
                        "recorded_at": note.recorded_at,
                    },
                )
            )
        )

    def insert_prep_version(self, principal_id: str, prep: MeetingPrepRecord) -> None:
        self._connection.execute(
            insert(meeting_prep_versions).values(
                _bound(
                    meeting_prep_versions,
                    principal_id,
                    {
                        "prep_version_id": prep.prep_version_id,
                        "meeting_id": prep.meeting_id,
                        "version_number": prep.version_number,
                        "supersedes_prep_version_id": prep.supersedes_prep_version_id,
                        "content_markdown": prep.content_markdown,
                        "content_sha256": prep.content_sha256,
                        "meeting_history_id": prep.meeting_history_id,
                        "recorded_at": prep.recorded_at,
                    },
                )
            )
        )

    # --- reads -------------------------------------------------------------

    def read_prep_head(self, principal_id: str, meeting_id: str) -> MeetingPrepVersionRecord | None:
        row = self._connection.execute(
            principal_scoped(
                select(*_PREP_COLUMNS, literal(True).label("is_current")),
                meeting_prep_versions,
                capture_context(principal_id),
            ).where(
                meeting_prep_versions.c.meeting_id == meeting_id,
                _prep_has_no_successor(),
            )
        ).one_or_none()
        return None if row is None else _to_prep_version(row)

    def read_prep_version(
        self, principal_id: str, meeting_id: str, version_number: int
    ) -> MeetingPrepVersionRecord | None:
        row = self._connection.execute(
            principal_scoped(
                select(*_PREP_COLUMNS, _prep_has_no_successor().label("is_current")),
                meeting_prep_versions,
                capture_context(principal_id),
            ).where(
                meeting_prep_versions.c.meeting_id == meeting_id,
                meeting_prep_versions.c.version_number == version_number,
            )
        ).one_or_none()
        return None if row is None else _to_prep_version(row)

    def current_note(self, principal_id: str, meeting_id: str) -> MeetingNoteView | None:
        row = self._connection.execute(
            principal_scoped(
                select(
                    meeting_note_versions.c.note_version_id,
                    meeting_note_versions.c.version_number,
                    meeting_note_versions.c.content_markdown,
                    meeting_note_versions.c.recorded_at,
                ),
                meeting_note_versions,
                capture_context(principal_id),
            ).where(
                meeting_note_versions.c.meeting_id == meeting_id,
                _has_no_successor(),
            )
        ).one_or_none()
        if row is None:
            return None
        mapping = row._mapping
        return MeetingNoteView(
            note_version_id=mapping["note_version_id"],
            version_number=mapping["version_number"],
            body_markdown=mapping["content_markdown"],
            recorded_at=mapping["recorded_at"],
        )

    # --- note history (record lineage S1 contract section 7.2) -----------------

    def meeting_is_owned(self, principal_id: str, meeting_id: str) -> bool:
        row = self._connection.execute(
            principal_scoped(
                select(meetings.c.meeting_id), meetings, capture_context(principal_id)
            ).where(meetings.c.meeting_id == meeting_id)
        ).first()
        return row is not None

    def list_note_versions(
        self, principal_id: str, meeting_id: str, *, page_size: int, after: str | None
    ) -> MeetingNoteVersionPage:
        criteria: list[ColumnElement[bool]] = [meeting_note_versions.c.meeting_id == meeting_id]
        if after is not None:
            anchor = self._connection.execute(
                principal_scoped(
                    select(meeting_note_versions.c.version_number),
                    meeting_note_versions,
                    capture_context(principal_id),
                ).where(
                    meeting_note_versions.c.meeting_id == meeting_id,
                    meeting_note_versions.c.note_version_id == after,
                )
            ).one_or_none()
            if anchor is None:
                raise MeetingCursorError()
            criteria.append(meeting_note_versions.c.version_number < anchor.version_number)
        rows = self._connection.execute(
            principal_scoped(
                select(*_NOTE_HISTORY_COLUMNS, _has_no_successor().label("is_current")),
                meeting_note_versions,
                capture_context(principal_id),
            )
            .where(*criteria)
            .order_by(meeting_note_versions.c.version_number.desc())
            .limit(page_size + 1)
        ).all()
        return MeetingNoteVersionPage(
            entries=tuple(_to_note_version(row) for row in rows[:page_size]),
            has_more=len(rows) > page_size,
        )

    def read_note_version(
        self, principal_id: str, meeting_id: str, note_version_id: str
    ) -> MeetingNoteVersionRecord | None:
        row = self._connection.execute(
            principal_scoped(
                select(*_NOTE_HISTORY_COLUMNS, _has_no_successor().label("is_current")),
                meeting_note_versions,
                capture_context(principal_id),
            ).where(
                meeting_note_versions.c.meeting_id == meeting_id,
                meeting_note_versions.c.note_version_id == note_version_id,
            )
        ).one_or_none()
        return None if row is None else _to_note_version(row)

    def read_meeting(self, principal_id: str, meeting_id: str) -> MeetingView | None:
        row = self._connection.execute(
            principal_scoped(
                select(
                    *_MEETING_COLUMNS,
                    _series_title().label("series_title"),
                    _series_version().label("series_version"),
                ),
                meetings,
                capture_context(principal_id),
            ).where(meetings.c.meeting_id == meeting_id)
        ).one_or_none()
        if row is None:
            return None
        mapping = row._mapping
        return MeetingView(
            meeting_id=mapping["meeting_id"],
            meeting_series_id=mapping["meeting_series_id"],
            series_title=mapping["series_title"],
            series_version=mapping["series_version"],
            title=mapping["title"],
            status=MeetingStatus(mapping["status"]),
            start_at=mapping["start_at"],
            end_at=mapping["end_at"],
            timezone_name=mapping["timezone_name"],
            location_text=mapping["location_text"],
            virtual_meeting_url=mapping["virtual_meeting_url"],
            description=mapping["description"],
            project_id=mapping["project_id"],
            version=mapping["version"],
            created_at=mapping["created_at"],
            updated_at=mapping["updated_at"],
            cancelled_at=mapping["cancelled_at"],
            attendees=self._active_attendees(principal_id, meeting_id),
            attachments=self._active_attachments(principal_id, meeting_id),
            notes=self.current_note(principal_id, meeting_id),
        )

    def read_context_inputs(
        self, principal_id: str, meeting_ids: Sequence[str]
    ) -> tuple[MeetingContextInput, ...]:
        """Seven statements for the whole batch, each `meeting_id IN (...)` (WP5 design 3.10)."""
        wanted = list(dict.fromkeys(meeting_ids))
        context = capture_context(principal_id)
        cores = self._connection.execute(
            principal_scoped(
                select(
                    meetings.c.meeting_id,
                    meetings.c.meeting_series_id,
                    _series_title().label("series_title"),
                    meetings.c.title,
                    meetings.c.status,
                    meetings.c.start_at,
                    meetings.c.end_at,
                    meetings.c.timezone_name,
                    meetings.c.project_id,
                    meetings.c.version,
                    *_scan_head(meetings.c.description),
                ),
                meetings,
                context,
            ).where(meetings.c.meeting_id.in_(wanted))
        ).all()
        attendees: dict[str, list[MeetingAttendeeView]] = {}
        for row in self._connection.execute(
            principal_scoped(
                select(
                    meeting_attendees.c.meeting_id,
                    meeting_attendees.c.attendee_id,
                    meeting_attendees.c.entity_id,
                    meeting_attendees.c.display_name,
                    meeting_attendees.c.email_normalized,
                    meeting_attendees.c.is_organizer,
                    meeting_attendees.c.response_status,
                    meeting_attendees.c.added_at,
                ),
                meeting_attendees,
                context,
            )
            .where(
                meeting_attendees.c.meeting_id.in_(wanted),
                meeting_attendees.c.removed_at.is_(None),
            )
            .order_by(meeting_attendees.c.meeting_id.asc(), meeting_attendees.c.attendee_id.asc())
        ):
            attendees.setdefault(row.meeting_id, []).append(
                MeetingAttendeeView(
                    attendee_id=row.attendee_id,
                    entity_id=row.entity_id,
                    display_name=row.display_name,
                    email=row.email_normalized,
                    is_organizer=row.is_organizer,
                    response_status=AttendeeResponseStatus(row.response_status),
                    added_at=row.added_at,
                )
            )
        notes = self._scan_heads(meeting_note_versions, _has_no_successor(), principal_id, wanted)
        preps = self._scan_heads(
            meeting_prep_versions, _prep_has_no_successor(), principal_id, wanted
        )
        bindings = self._binding_views(principal_id, wanted)
        marked = set(
            self._connection.execute(
                principal_scoped(
                    select(meeting_provider_review_marks.c.meeting_id),
                    meeting_provider_review_marks,
                    context,
                ).where(meeting_provider_review_marks.c.meeting_id.in_(wanted))
            ).scalars()
        )
        project_ids = sorted({row.project_id for row in cores if row.project_id is not None})
        numbers: dict[str, str | None] = {
            row.project_id: row.project_number
            for row in self._connection.execute(
                principal_scoped(
                    select(projects.c.project_id, projects.c.project_number),
                    projects,
                    context,
                ).where(projects.c.project_id.in_(project_ids))
            )
        }
        by_id = {row.meeting_id: row for row in cores}
        return tuple(
            MeetingContextInput(
                meeting_id=row.meeting_id,
                meeting_series_id=row.meeting_series_id,
                series_title=row.series_title,
                title=row.title,
                status=MeetingStatus(row.status),
                start_at=row.start_at,
                end_at=row.end_at,
                timezone_name=row.timezone_name,
                project_id=row.project_id,
                version=row.version,
                # `MeetingView`'s order: the organizer first, then attendee id.
                attendees=tuple(
                    sorted(
                        attendees.get(row.meeting_id, ()),
                        key=lambda attendee: (not attendee.is_organizer, attendee.attendee_id),
                    )
                ),
                description=_context_text(row.scan_text, row.scan_truncated),
                note=notes.get(row.meeting_id),
                prep=preps.get(row.meeting_id),
                provider_binding=bindings.get(row.meeting_id),
                review_marked=row.meeting_id in marked,
                project_number=(None if row.project_id is None else numbers.get(row.project_id)),
            )
            for row in (by_id[meeting_id] for meeting_id in wanted if meeting_id in by_id)
        )

    def _scan_heads(
        self,
        table: Table,
        is_head: ColumnElement[bool],
        principal_id: str,
        meeting_ids: Sequence[str],
    ) -> dict[str, ContextText]:
        """The current note or prep head of each Meeting, capped for the identifier scan."""
        rows = self._connection.execute(
            principal_scoped(
                select(table.c.meeting_id, *_scan_head(table.c.content_markdown)),
                table,
                capture_context(principal_id),
            ).where(table.c.meeting_id.in_(meeting_ids), is_head)
        ).all()
        heads: dict[str, ContextText] = {}
        for row in rows:
            text = _context_text(row.scan_text, row.scan_truncated)
            if row.meeting_id in heads or text is None:
                # One head per Meeting is the chain's invariant.
                raise RepositoryFailureError
            heads[row.meeting_id] = text
        return heads

    def _binding_views(
        self, principal_id: str, meeting_ids: Sequence[str]
    ) -> dict[str, MeetingProviderBindingView]:
        """Each Meeting's binding with the series its UID is bound to (`_binding_view`, batched)."""
        binding = meeting_provider_bindings
        series = meeting_series_provider_bindings
        rows = self._connection.execute(
            principal_scoped(
                select(
                    *_BINDING_COLUMNS,
                    series.c.meeting_series_id.label("bound_series_id"),
                ).select_from(
                    binding.outerjoin(
                        series,
                        and_(
                            _mine(series, principal_id),
                            matching_partition_criterion(series, binding),
                            series.c.calendar_ref == binding.c.calendar_ref,
                            series.c.series_ical_uid == binding.c.series_ical_uid,
                        ),
                    )
                ),
                binding,
                capture_context(principal_id),
            ).where(binding.c.meeting_id.in_(meeting_ids))
        ).all()
        views: dict[str, MeetingProviderBindingView] = {}
        for row in rows:
            record = _to_binding(row)
            if record.series_ical_uid is not None and row.bound_series_id is None:
                # The composite foreign key keeps an occurrence's series bound.
                raise RepositoryFailureError
            views[record.meeting_id] = MeetingProviderBindingView(
                binding_id=record.binding_id,
                meeting_id=record.meeting_id,
                calendar_ref=record.calendar_ref,
                ical_uid=record.ical_uid,
                occurrence_original_start_utc=record.occurrence_original_start_utc,
                series_ical_uid=record.series_ical_uid,
                meeting_series_id=row.bound_series_id,
                provider_event_id=record.provider_event_id,
                provider_event_id_format=record.provider_event_id_format,
                provider_state=record.provider_state,
                last_seen_at=record.last_seen_at,
                version=record.version,
                created_at=record.created_at,
                updated_at=record.updated_at,
            )
        return views

    def context_history_candidates(
        self, principal_id: str, targets: Sequence[HistoryTarget]
    ) -> tuple[MeetingHistoryCandidate, ...]:
        """One statement for every target (WP-SERIESCTX; `select_history` decides exactly).

        The targets are arrays unnested into `history_targets`, joined to the
        Principal's Meetings on the start index (`meetings_by_principal_start`)
        by window, status and either the series or the title prefilter
        (`_history_title_prefilter`). Each row carries its active attendees'
        Entities and emails, each through its own aliased correlated subquery.
        """
        if not targets:
            return ()
        moment = DateTime(timezone=True)
        asked = (
            select(
                func.unnest(
                    _array(list(range(len(targets))), Integer),
                    _array([t.meeting_series_id for t in targets], Text),
                    _array([t.title_key for t in targets], Text),
                    _array([t.window.start for t in targets], moment),
                    _array([t.window.until for t in targets], moment),
                )
                .table_valued(
                    column("ord", Integer),
                    column("series_id", Text),
                    column("title_key", Text),
                    column("w_start", moment),
                    column("w_until", moment),
                )
                .render_derived()
            )
        ).subquery("history_targets")
        past = cast(Table, meetings.alias("history_meetings"))
        entities = cast(Table, meeting_attendees.alias("history_entities"))
        emails = cast(Table, meeting_attendees.alias("history_emails"))

        def attendee_values(alias: Table, value: ColumnElement[Any]) -> ColumnElement[Any]:
            return (
                select(func.array_agg(value).filter(value.is_not(None)))
                .where(
                    matching_partition_criterion(alias, past),
                    alias.c.meeting_id == past.c.meeting_id,
                    alias.c.removed_at.is_(None),
                )
                .scalar_subquery()
            )

        rows = self._connection.execute(
            select(
                asked.c.ord,
                past.c.meeting_id,
                past.c.meeting_series_id,
                past.c.title,
                past.c.start_at,
                attendee_values(entities, entities.c.entity_id).label("entity_ids"),
                attendee_values(emails, emails.c.email_normalized).label("emails"),
            )
            .select_from(
                asked.join(
                    past,
                    and_(
                        _mine(past, principal_id),
                        past.c.start_at >= asked.c.w_start,
                        past.c.start_at < asked.c.w_until,
                        past.c.status.not_in(sorted(s.value for s in HISTORY_EXCLUDED_STATUSES)),
                        or_(
                            past.c.meeting_series_id == asked.c.series_id,
                            and_(
                                asked.c.title_key != "",
                                _history_title_prefilter(past.c.title, asked.c.title_key),
                            ),
                        ),
                    ),
                )
            )
            .order_by(asked.c.ord, past.c.start_at.desc(), past.c.meeting_id)
        ).all()
        return tuple(
            MeetingHistoryCandidate(
                ordinal=row.ord,
                occurrence=PastOccurrence(
                    meeting_id=row.meeting_id,
                    meeting_series_id=row.meeting_series_id,
                    title=row.title,
                    start_at=row.start_at,
                    entity_ids=frozenset(row.entity_ids or ()),
                    emails=frozenset(row.emails or ()),
                ),
            )
            for row in rows
        )

    def context_history_heads(
        self, principal_id: str, meeting_ids: Sequence[str]
    ) -> tuple[MeetingHistoryHead, ...]:
        """The note and prep heads in one `UNION ALL`: ids, numbers, instants, lengths, no text."""
        wanted = sorted(set(meeting_ids))
        if not wanted:
            return ()
        context = capture_context(principal_id)
        notes = principal_scoped(
            select(
                literal("note", Text).label("kind"),
                meeting_note_versions.c.meeting_id,
                meeting_note_versions.c.note_version_id.label("version_id"),
                meeting_note_versions.c.version_number,
                meeting_note_versions.c.supersedes_note_version_id.label("supersedes"),
                meeting_note_versions.c.recorded_at,
                func.char_length(meeting_note_versions.c.content_markdown).label("character_count"),
            ),
            meeting_note_versions,
            context,
        ).where(meeting_note_versions.c.meeting_id.in_(wanted), _has_no_successor())
        preps = principal_scoped(
            select(
                literal("prep", Text).label("kind"),
                meeting_prep_versions.c.meeting_id,
                meeting_prep_versions.c.prep_version_id.label("version_id"),
                meeting_prep_versions.c.version_number,
                literal(None, Text).label("supersedes"),
                meeting_prep_versions.c.recorded_at,
                literal(None, Integer).label("character_count"),
            ),
            meeting_prep_versions,
            context,
        ).where(meeting_prep_versions.c.meeting_id.in_(wanted), _prep_has_no_successor())
        found: dict[str, dict[str, Row[Any]]] = {}
        for row in self._connection.execute(union_all(notes, preps)).all():
            heads = found.setdefault(row.meeting_id, {})
            if row.kind in heads:
                # One head per Meeting is the chain's invariant.
                raise RepositoryFailureError
            heads[row.kind] = row
        answers = []
        for meeting_id in sorted(found):
            note, prep = found[meeting_id].get("note"), found[meeting_id].get("prep")
            answers.append(
                MeetingHistoryHead(
                    meeting_id=meeting_id,
                    prep=(
                        None
                        if prep is None
                        else MeetingHistoryPrep(
                            prep_version_id=prep.version_id, version_number=prep.version_number
                        )
                    ),
                    note=(
                        None
                        if note is None
                        else MeetingNoteVersionEntry(
                            note_version_id=note.version_id,
                            version_number=note.version_number,
                            supersedes_note_version_id=note.supersedes,
                            character_count=note.character_count,
                            recorded_at=note.recorded_at,
                            is_current=True,
                        )
                    ),
                )
            )
        return tuple(answers)

    def list_meetings(
        self, principal_id: str, request: MeetingListRequest, *, now: datetime
    ) -> MeetingListPage:
        return self._page(principal_id, request, now=now, query=None)

    def search_meetings(
        self, principal_id: str, request: MeetingSearchRequest, *, now: datetime
    ) -> MeetingListPage:
        return self._page(principal_id, request.filters, now=now, query=request.query)

    def resolve_cursor_anchor(
        self,
        principal_id: str,
        request: MeetingListRequest,
        *,
        now: datetime,
        query: str | None = None,
    ) -> MeetingCursorAnchor:
        if request.after is None:
            raise MeetingCursorError()
        criteria = _filters(request, now)
        if query is not None:
            criteria.append(_matches(query))
        row = self._connection.execute(
            principal_scoped(
                select(meetings.c.start_at, meetings.c.meeting_id),
                meetings,
                capture_context(principal_id),
            ).where(meetings.c.meeting_id == request.after, *criteria)
        ).one_or_none()
        if row is None:
            raise MeetingCursorError()
        return MeetingCursorAnchor(
            start_at=row._mapping["start_at"], meeting_id=row._mapping["meeting_id"]
        )

    # --- internals ---------------------------------------------------------

    # --- the Meeting record (PREPLOOP WP1) --------------------------------------

    def list_match_candidates(self, principal_id: str) -> tuple[MeetingMatchCandidate, ...]:
        """Every Meeting of the Principal, with its series title: the backfill's match set.

        PREPLOOP WP1's operator transcript backfill (read-only; never served by
        a capability). Two statements, each partitioned: the Meetings, then the
        titles of the series they name. Ordered by start, then id.
        """
        rows = self._connection.execute(
            select(
                meetings.c.meeting_id,
                meetings.c.title,
                meetings.c.start_at,
                meetings.c.status,
                meetings.c.meeting_series_id,
            )
            .where(_mine(meetings, principal_id))
            .order_by(meetings.c.start_at, meetings.c.meeting_id)
        ).all()
        series_ids = sorted({row.meeting_series_id for row in rows if row.meeting_series_id})
        titles: dict[str, str] = {}
        if series_ids:
            titles = {
                str(row.meeting_series_id): str(row.title)
                for row in self._connection.execute(
                    select(meeting_series.c.meeting_series_id, meeting_series.c.title).where(
                        _mine(meeting_series, principal_id),
                        meeting_series.c.meeting_series_id.in_(series_ids),
                    )
                )
            }
        return tuple(
            MeetingMatchCandidate(
                meeting_id=str(row.meeting_id),
                title=str(row.title),
                start_at=row.start_at,
                status=str(row.status),
                meeting_series_id=row.meeting_series_id,
                series_title=(
                    None if row.meeting_series_id is None else titles.get(row.meeting_series_id)
                ),
            )
            for row in rows
        )

    def _transcripts(
        self, principal_id: str, meeting_id: str, *criteria: ColumnElement[bool]
    ) -> MeetingTranscriptRecord | None:
        row = self._connection.execute(
            principal_scoped(
                select(*_TRANSCRIPT_COLUMNS), meeting_transcripts, capture_context(principal_id)
            ).where(meeting_transcripts.c.meeting_id == meeting_id, *criteria)
        ).one_or_none()
        return None if row is None else _transcript_record(row._mapping)

    def read_current_transcript(
        self, principal_id: str, meeting_id: str
    ) -> MeetingTranscriptRecord | None:
        return self._transcripts(principal_id, meeting_id, meeting_transcripts.c.is_current)

    def read_transcript_by_digest(
        self, principal_id: str, meeting_id: str, sha256: str
    ) -> MeetingTranscriptRecord | None:
        return self._transcripts(principal_id, meeting_id, meeting_transcripts.c.sha256 == sha256)

    def next_transcript_version_number(self, principal_id: str, meeting_id: str) -> int:
        highest = self._connection.execute(
            principal_scoped(
                select(func.max(meeting_transcripts.c.version_number)),
                meeting_transcripts,
                capture_context(principal_id),
            ).where(meeting_transcripts.c.meeting_id == meeting_id)
        ).scalar_one()
        return 1 if highest is None else int(highest) + 1

    def retire_current_transcript(self, principal_id: str, meeting_id: str) -> int:
        retired = self._connection.execute(
            update(meeting_transcripts)
            .where(
                _mine(meeting_transcripts, principal_id),
                meeting_transcripts.c.meeting_id == meeting_id,
                meeting_transcripts.c.is_current,
            )
            .values(is_current=False)
            .returning(meeting_transcripts.c.transcript_id)
        ).all()
        return len(retired)

    def insert_transcript(
        self, principal_id: str, transcript: MeetingTranscriptRecord, content_text: str
    ) -> None:
        values: dict[str, object] = {
            "transcript_id": transcript.transcript_id,
            "meeting_id": transcript.meeting_id,
            "version_number": transcript.version_number,
            "is_current": transcript.is_current,
            "workspace_id": transcript.workspace_id,
            "path": transcript.path,
            "sha256": transcript.sha256,
            "size_bytes": transcript.size_bytes,
            "format": transcript.format,
            "utterance_count": transcript.utterance_count,
            "last_offset_seconds": transcript.last_offset_seconds,
            "character_count": transcript.character_count,
            "content_text": content_text,
            "attached_by": transcript.attached_by,
            "attached_at": transcript.attached_at,
        }
        # Omitted rather than bound as NULL: the SQLAlchemy dependency floor.
        recording: dict[str, object | None] = {
            "recording_source": transcript.recording_source,
            "recording_source_recording_id": transcript.recording_source_recording_id,
            "recording_source_version": transcript.recording_source_version,
            "recording_started_at": transcript.recording_started_at,
            "recording_duration_ms": transcript.recording_duration_ms,
            "recording_language": transcript.recording_language,
        }
        values.update({name: value for name, value in recording.items() if value is not None})
        self._connection.execute(
            insert(meeting_transcripts).values(_bound(meeting_transcripts, principal_id, values))
        )

    def next_record_ready_number(self, principal_id: str, meeting_id: str) -> int:
        highest = self._connection.execute(
            principal_scoped(
                select(func.max(meeting_record_ready_pairs.c.ready_number)),
                meeting_record_ready_pairs,
                capture_context(principal_id),
            ).where(meeting_record_ready_pairs.c.meeting_id == meeting_id)
        ).scalar_one()
        return 1 if highest is None else int(highest) + 1

    def insert_record_ready_pair(
        self,
        principal_id: str,
        meeting_id: str,
        *,
        ready_number: int,
        note_version_id: str,
        transcript_id: str,
        event_id: str,
        recorded_at: datetime,
    ) -> bool:
        inserted = self._connection.execute(
            pg_insert(meeting_record_ready_pairs)
            .values(
                _bound(
                    meeting_record_ready_pairs,
                    principal_id,
                    {
                        "meeting_id": meeting_id,
                        "ready_number": ready_number,
                        "note_version_id": note_version_id,
                        "transcript_id": transcript_id,
                        "event_id": event_id,
                        "recorded_at": recorded_at,
                    },
                )
            )
            .on_conflict_do_nothing(constraint=_READY_PAIR_KEY)
            .returning(meeting_record_ready_pairs.c.ready_number)
        ).first()
        return inserted is not None

    def read_record_heads(
        self,
        principal_id: str,
        meeting_ids: Sequence[str],
        *,
        transcript_offset: int,
        transcript_limit: int,
        known_before: datetime | None = None,
    ) -> tuple[MeetingRecordHead, ...]:
        wanted = list(dict.fromkeys(meeting_ids))
        if not wanted:
            return ()
        context = capture_context(principal_id)
        owned = {
            row.meeting_id
            for row in self._connection.execute(
                principal_scoped(select(meetings.c.meeting_id), meetings, context).where(
                    meetings.c.meeting_id.in_(wanted)
                )
            )
        }
        notes: dict[str, MeetingRecordNoteHead] = {}
        for row in self._connection.execute(
            principal_scoped(
                select(
                    meeting_note_versions.c.meeting_id,
                    meeting_note_versions.c.note_version_id,
                    meeting_note_versions.c.version_number,
                    meeting_note_versions.c.content_markdown,
                    meeting_note_versions.c.content_sha256,
                    meeting_note_versions.c.recorded_at,
                ),
                meeting_note_versions,
                context,
            )
            .where(
                meeting_note_versions.c.meeting_id.in_(wanted),
                _has_no_successor()
                if known_before is None
                else meeting_note_versions.c.recorded_at < known_before,
            )
            # With a cutoff, the last row of a Meeting is its newest version.
            .order_by(meeting_note_versions.c.version_number)
        ):
            notes[row.meeting_id] = MeetingRecordNoteHead(
                note_version_id=row.note_version_id,
                version_number=row.version_number,
                content_markdown=row.content_markdown,
                content_sha256=row.content_sha256,
                recorded_at=row.recorded_at,
            )
        transcripts: dict[str, tuple[MeetingTranscriptRecord, str]] = {}
        sliced = func.substr(
            meeting_transcripts.c.content_text, transcript_offset + 1, transcript_limit
        ).label("transcript_slice")
        for row in self._connection.execute(
            principal_scoped(select(*_TRANSCRIPT_COLUMNS, sliced), meeting_transcripts, context)
            .where(
                meeting_transcripts.c.meeting_id.in_(wanted),
                meeting_transcripts.c.is_current
                if known_before is None
                else meeting_transcripts.c.attached_at < known_before,
            )
            .order_by(meeting_transcripts.c.version_number)
        ):
            mapping = row._mapping
            transcripts[mapping["meeting_id"]] = (
                _transcript_record(mapping),
                mapping["transcript_slice"] or "",
            )
        facts = (
            {} if known_before is None else self._record_facts(principal_id, wanted, known_before)
        )
        heads: list[MeetingRecordHead] = []
        for meeting_id in wanted:
            if meeting_id not in owned:
                continue
            current = transcripts.get(meeting_id)
            heads.append(
                MeetingRecordHead(
                    meeting_id=meeting_id,
                    notes=notes.get(meeting_id),
                    transcript=None if current is None else current[0],
                    transcript_text="" if current is None else current[1],
                    facts=facts.get(meeting_id),
                )
            )
        return tuple(heads)

    def _record_facts(
        self, principal_id: str, meeting_ids: Sequence[str], known_before: datetime
    ) -> dict[str, MeetingFacts]:
        """Each Meeting's schedule and what came at or after the cutoff, in one statement."""
        context = capture_context(principal_id)

        def later(
            table: Table, *criteria: ColumnElement[bool], each: ColumnElement[Any] | None = None
        ) -> ColumnElement[Any]:
            counted = select(func.count() if each is None else func.count(each.distinct())).where(
                matching_partition_criterion(table, meetings),
                table.c.meeting_id == meetings.c.meeting_id,
                *criteria,
            )
            return counted.correlate(meetings).scalar_subquery()

        notes, transcripts, reads = (
            meeting_note_versions,
            meeting_transcripts,
            meeting_notebook_reads,
        )
        newer = cast(Table, reads.alias("newer"))
        newest = cast(Table, reads.alias("newest"))
        rows = self._connection.execute(
            principal_scoped(
                select(
                    meetings.c.meeting_id,
                    meetings.c.status,
                    meetings.c.start_at,
                    meetings.c.end_at,
                    meetings.c.updated_at,
                    meetings.c.version,
                    later(notes, notes.c.recorded_at >= known_before).label("notes"),
                    later(transcripts, transcripts.c.attached_at >= known_before).label(
                        "transcripts"
                    ),
                    later(
                        reads,
                        # Whatever became of the read: its ink is not in the notes. One that
                        # is stale now may have been added before.
                        reads.c.appended_at.is_(None),
                        reads.c.created_at < known_before,
                        # A notebook is read whole each time: only the newest read counts,
                        # also of one that was moved. Under one path the version says which
                        # is newer; the time only counts for the newest read of a path, for
                        # what that path held before may be gone from there. The same ink in
                        # the notes from another path is in the notes; so is what a later read
                        # of the same document, in the notes, held along with its own ink.
                        ~(
                            select(literal(1))
                            .where(
                                matching_partition_criterion(newer, reads),
                                newer.c.created_at < known_before,
                                or_(
                                    and_(
                                        newer.c.remote_path == reads.c.remote_path,
                                        newer.c.version > reads.c.version,
                                    ),
                                    and_(
                                        newer.c.meeting_id == reads.c.meeting_id,
                                        newer.c.created_at > reads.c.created_at,
                                        ~(
                                            select(literal(1))
                                            .where(
                                                matching_partition_criterion(newest, newer),
                                                newest.c.remote_path == newer.c.remote_path,
                                                newest.c.version > newer.c.version,
                                                newest.c.created_at < known_before,
                                            )
                                            .exists()
                                        ),
                                        or_(
                                            newer.c.document_id == reads.c.document_id,
                                            newer.c.ink_set_sha256 == reads.c.ink_set_sha256,
                                        ),
                                    ),
                                    and_(
                                        newer.c.meeting_id == reads.c.meeting_id,
                                        newer.c.appended_at.is_not(None),
                                        or_(
                                            newer.c.ink_set_sha256 == reads.c.ink_set_sha256,
                                            and_(
                                                newer.c.document_id == reads.c.document_id,
                                                newer.c.created_at > reads.c.created_at,
                                            ),
                                        ),
                                    ),
                                ),
                            )
                            .exists()
                        ),
                        each=reads.c.remote_path,
                    ).label("ink"),
                ),
                meetings,
                context,
            ).where(meetings.c.meeting_id.in_(meeting_ids))
        )
        return {
            row.meeting_id: MeetingFacts(
                cancelled=row.status == MeetingStatus.CANCELLED.value,
                start_at=row.start_at,
                end_at=row.end_at,
                updated_at=row.updated_at,
                version=row.version,
                later_notes=row.notes,
                later_transcripts=row.transcripts,
                pending_handwriting=row.ink,
            )
            for row in rows
        }

    # --- provider bindings (communications intelligence WP2) -----------------

    def lock_provider_binding_writers(self, principal_id: str) -> None:
        self._connection.execute(
            select(
                func.pg_advisory_xact_lock(
                    sql_cast(literal(MEETING_PROVIDER_BINDING_LOCK_CLASS), Integer),
                    func.hashtext(literal(principal_id, Text)),
                )
            )
        ).all()

    def lock_provider_bindings_in_window(
        self,
        principal_id: str,
        calendar_refs: Collection[str],
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[CoveredProviderBinding, ...]:
        refs = sorted(set(calendar_refs))
        if not refs:
            return ()
        binding = meeting_provider_bindings
        rows = self._connection.execute(
            principal_scoped(
                select(*_BINDING_COLUMNS, meetings.c.start_at.label("meeting_start_at")),
                binding,
                capture_context(principal_id),
            )
            .join(
                meetings,
                matching_partition_criterion(meetings, binding)
                & (meetings.c.meeting_id == binding.c.meeting_id),
            )
            .where(
                binding.c.calendar_ref.in_(refs),
                meetings.c.start_at >= start_utc,
                meetings.c.start_at <= end_utc,
            )
            .order_by(
                binding.c.calendar_ref,
                binding.c.ical_uid,
                binding.c.occurrence_original_start_utc.asc().nulls_first(),
                binding.c.binding_id,
            )
            .with_for_update(of=binding)
        )
        return tuple(
            CoveredProviderBinding(binding=_to_binding(row), meeting_start_at=row.meeting_start_at)
            for row in rows
        )

    def lock_provider_binding(
        self,
        principal_id: str,
        calendar_ref: str,
        ical_uid: str,
        occurrence_original_start_utc: datetime | None,
    ) -> MeetingProviderBindingRecord | None:
        binding = meeting_provider_bindings
        original = (
            binding.c.occurrence_original_start_utc.is_(None)
            if occurrence_original_start_utc is None
            else binding.c.occurrence_original_start_utc == occurrence_original_start_utc
        )
        row = self._connection.execute(
            principal_scoped(select(*_BINDING_COLUMNS), binding, capture_context(principal_id))
            .where(
                binding.c.calendar_ref == calendar_ref,
                binding.c.ical_uid == ical_uid,
                original,
            )
            .with_for_update()
        ).one_or_none()
        return None if row is None else _to_binding(row)

    def provider_uid_bound_as_other_kind(
        self,
        principal_id: str,
        calendar_ref: str,
        ical_uid: str,
        *,
        occurrence: bool,
    ) -> bool:
        binding = meeting_provider_bindings
        other = (
            binding.c.occurrence_original_start_utc.is_(None)
            if occurrence
            else binding.c.occurrence_original_start_utc.is_not(None)
        )
        row = self._connection.execute(
            principal_scoped(select(binding.c.binding_id), binding, capture_context(principal_id))
            .where(binding.c.calendar_ref == calendar_ref, binding.c.ical_uid == ical_uid, other)
            .limit(1)
        ).first()
        return row is not None

    def read_series_provider_binding(
        self, principal_id: str, calendar_ref: str, series_ical_uid: str
    ) -> MeetingSeriesProviderBindingRecord | None:
        series = meeting_series_provider_bindings
        row = self._connection.execute(
            principal_scoped(
                select(
                    series.c.series_binding_id,
                    series.c.meeting_series_id,
                    series.c.calendar_ref,
                    series.c.series_ical_uid,
                    series.c.created_at,
                ),
                series,
                capture_context(principal_id),
            ).where(
                series.c.calendar_ref == calendar_ref,
                series.c.series_ical_uid == series_ical_uid,
            )
        ).one_or_none()
        if row is None:
            return None
        return MeetingSeriesProviderBindingRecord(
            series_binding_id=row.series_binding_id,
            meeting_series_id=row.meeting_series_id,
            calendar_ref=row.calendar_ref,
            series_ical_uid=row.series_ical_uid,
            created_at=row.created_at,
        )

    def read_provider_binding_for_meeting(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderBindingRecord | None:
        binding = meeting_provider_bindings
        row = self._connection.execute(
            principal_scoped(
                select(*_BINDING_COLUMNS), binding, capture_context(principal_id)
            ).where(binding.c.meeting_id == meeting_id)
        ).one_or_none()
        return None if row is None else _to_binding(row)

    def lock_provider_binding_for_meeting(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderBindingRecord | None:
        binding = meeting_provider_bindings
        row = self._connection.execute(
            principal_scoped(select(*_BINDING_COLUMNS), binding, capture_context(principal_id))
            .where(binding.c.meeting_id == meeting_id)
            .with_for_update()
        ).one_or_none()
        return None if row is None else _to_binding(row)

    def read_series_provider_binding_for_series(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesProviderBindingRecord | None:
        series = meeting_series_provider_bindings
        row = self._connection.execute(
            principal_scoped(
                select(
                    series.c.series_binding_id,
                    series.c.meeting_series_id,
                    series.c.calendar_ref,
                    series.c.series_ical_uid,
                    series.c.created_at,
                ),
                series,
                capture_context(principal_id),
            ).where(series.c.meeting_series_id == meeting_series_id)
        ).one_or_none()
        if row is None:
            return None
        return MeetingSeriesProviderBindingRecord(
            series_binding_id=row.series_binding_id,
            meeting_series_id=row.meeting_series_id,
            calendar_ref=row.calendar_ref,
            series_ical_uid=row.series_ical_uid,
            created_at=row.created_at,
        )

    def delete_provider_binding(self, principal_id: str, binding_id: str) -> None:
        deleted = self._connection.execute(
            delete(meeting_provider_bindings)
            .where(
                _mine(meeting_provider_bindings, principal_id),
                meeting_provider_bindings.c.binding_id == binding_id,
            )
            .returning(meeting_provider_bindings.c.binding_id)
        ).first()
        if deleted is None:
            raise RepositoryFailureError

    def insert_series_provider_binding(
        self, principal_id: str, binding: MeetingSeriesProviderBindingRecord
    ) -> None:
        self._connection.execute(
            insert(meeting_series_provider_bindings).values(
                _bound(
                    meeting_series_provider_bindings,
                    principal_id,
                    {
                        "series_binding_id": binding.series_binding_id,
                        "meeting_series_id": binding.meeting_series_id,
                        "calendar_ref": binding.calendar_ref,
                        "series_ical_uid": binding.series_ical_uid,
                        "created_at": binding.created_at,
                    },
                )
            )
        )

    def insert_provider_binding(
        self, principal_id: str, binding: MeetingProviderBindingRecord
    ) -> None:
        self._connection.execute(
            insert(meeting_provider_bindings).values(
                _bound(
                    meeting_provider_bindings,
                    principal_id,
                    {
                        "binding_id": binding.binding_id,
                        "meeting_id": binding.meeting_id,
                        "calendar_ref": binding.calendar_ref,
                        "ical_uid": binding.ical_uid,
                        "occurrence_original_start_utc": binding.occurrence_original_start_utc,
                        "series_ical_uid": binding.series_ical_uid,
                        "created_at": binding.created_at,
                        # Set once, here; the WP3b origin trigger refuses a change.
                        "origin_snapshot_id": binding.origin_snapshot_id,
                        **_mutable_binding_values(binding),
                    },
                )
            )
        )

    def update_provider_binding(
        self, principal_id: str, binding: MeetingProviderBindingRecord
    ) -> None:
        changed = self._connection.execute(
            update(meeting_provider_bindings)
            .where(
                _mine(meeting_provider_bindings, principal_id),
                meeting_provider_bindings.c.binding_id == binding.binding_id,
            )
            .values(**_mutable_binding_values(binding))
            .returning(meeting_provider_bindings.c.binding_id)
        ).first()
        if changed is None:
            raise RepositoryFailureError

    def _series_statement(self, principal_id: str, meeting_series_id: str) -> Select[Any]:
        return principal_scoped(
            select(*_SERIES_COLUMNS),
            meeting_series,
            capture_context(principal_id),
        ).where(meeting_series.c.meeting_series_id == meeting_series_id)

    def _retire(
        self,
        table: Table,
        identity: ColumnElement[Any],
        principal_id: str,
        meeting_id: str,
        identifiers: Collection[str],
        removed_at: datetime,
    ) -> int:
        wanted = sorted(set(identifiers))
        if not wanted:
            return 0
        retired = self._connection.execute(
            update(table)
            .where(
                _mine(table, principal_id),
                table.c.meeting_id == meeting_id,
                identity.in_(wanted),
                table.c.removed_at.is_(None),
            )
            .values(removed_at=removed_at)
            .returning(identity)
        ).all()
        return len(retired)

    def _active_attendees(
        self, principal_id: str, meeting_id: str
    ) -> tuple[MeetingAttendeeView, ...]:
        rows = self._connection.execute(
            principal_scoped(
                select(
                    meeting_attendees.c.attendee_id,
                    meeting_attendees.c.entity_id,
                    meeting_attendees.c.display_name,
                    meeting_attendees.c.email_normalized,
                    meeting_attendees.c.is_organizer,
                    meeting_attendees.c.response_status,
                    meeting_attendees.c.added_at,
                ),
                meeting_attendees,
                capture_context(principal_id),
            )
            .where(
                meeting_attendees.c.meeting_id == meeting_id,
                meeting_attendees.c.removed_at.is_(None),
            )
            .order_by(meeting_attendees.c.attendee_id.asc())
        ).all()
        return tuple(
            MeetingAttendeeView(
                attendee_id=row._mapping["attendee_id"],
                entity_id=row._mapping["entity_id"],
                display_name=row._mapping["display_name"],
                email=row._mapping["email_normalized"],
                is_organizer=row._mapping["is_organizer"],
                response_status=AttendeeResponseStatus(row._mapping["response_status"]),
                added_at=row._mapping["added_at"],
            )
            for row in rows
        )

    def _active_attachments(
        self, principal_id: str, meeting_id: str
    ) -> tuple[MeetingAttachmentView, ...]:
        latest = (
            select(managed_document_lifecycle_events.c.transition)
            .where(
                matching_partition_criterion(
                    managed_document_lifecycle_events, meeting_attachments
                ),
                managed_document_lifecycle_events.c.document_id
                == meeting_attachments.c.document_id,
            )
            .order_by(managed_document_lifecycle_events.c.sequence_number.desc())
            .limit(1)
            .scalar_subquery()
        )
        rows = self._connection.execute(
            principal_scoped(
                select(
                    meeting_attachments.c.attachment_id,
                    meeting_attachments.c.document_id,
                    meeting_attachments.c.added_at,
                    _document_head(managed_document_versions.c.title).label("title"),
                    _document_head(managed_document_versions.c.media_type).label("media_type"),
                    latest.label("transition"),
                ),
                meeting_attachments,
                capture_context(principal_id),
            )
            .where(
                meeting_attachments.c.meeting_id == meeting_id,
                meeting_attachments.c.removed_at.is_(None),
            )
            .order_by(meeting_attachments.c.attachment_id.asc())
        ).all()
        views: list[MeetingAttachmentView] = []
        for row in rows:
            mapping = row._mapping
            availability = _availability(mapping["title"], mapping["transition"])
            available = availability is not MeetingAttachmentAvailability.UNAVAILABLE
            views.append(
                MeetingAttachmentView(
                    attachment_id=mapping["attachment_id"],
                    document_id=mapping["document_id"],
                    availability=availability,
                    title=mapping["title"] if available else None,
                    media_type=mapping["media_type"] if available else None,
                    added_at=mapping["added_at"],
                )
            )
        return tuple(views)

    def _page(
        self,
        principal_id: str,
        request: MeetingListRequest,
        *,
        now: datetime,
        query: str | None,
    ) -> MeetingListPage:
        criteria = _filters(request, now)
        if query is not None:
            criteria.append(_matches(query))
        ascending = MeetingSortDirection(request.sort_direction) is MeetingSortDirection.ASC
        if request.after is not None:
            anchor = self.resolve_cursor_anchor(principal_id, request, now=now, query=query)
            position = tuple_(meetings.c.start_at, meetings.c.meeting_id)
            boundary = tuple_(
                literal(anchor.start_at, DateTime(timezone=True)),
                literal(anchor.meeting_id, Text),
            )
            criteria.append(position > boundary if ascending else position < boundary)
        order = (
            (meetings.c.start_at.asc(), meetings.c.meeting_id.asc())
            if ascending
            else (meetings.c.start_at.desc(), meetings.c.meeting_id.desc())
        )
        rows = self._connection.execute(
            principal_scoped(
                select(
                    meetings.c.meeting_id,
                    meetings.c.meeting_series_id,
                    _series_title().label("series_title"),
                    _series_version().label("series_version"),
                    meetings.c.title,
                    meetings.c.status,
                    meetings.c.start_at,
                    meetings.c.end_at,
                    meetings.c.timezone_name,
                    meetings.c.location_text,
                    meetings.c.project_id,
                    meetings.c.version,
                    meetings.c.updated_at,
                    _active_count(meeting_attendees).label("attendee_count"),
                    _active_count(meeting_attachments).label("attachment_count"),
                ),
                meetings,
                capture_context(principal_id),
            )
            .where(*criteria)
            .order_by(*order)
            .limit(request.page_size + 1)
        ).all()
        return MeetingListPage(
            entries=tuple(_to_list_entry(row) for row in rows[: request.page_size]),
            has_more=len(rows) > request.page_size,
        )


def _mutable_meeting_values(meeting: MeetingRecord) -> dict[str, object]:
    """The columns an update may rewrite: everything but identity and creation.

    `meeting_series_id` is among them (operator decision 2026-10-09, retiring
    AC-007): series membership is written in the same UPDATE, under the
    Meeting's existing `FOR UPDATE` lock and `expected_version` gate. Neither
    the old nor the new series is locked or version-bumped, exactly as create
    reads an existing series without a lock: a series is never deleted (its
    foreign keys are RESTRICT), the composite foreign key `(meeting_series_id,
    principal_id)` enforces same-principal custody structurally, and a series
    version covers only the series' own fields, never its occurrence set.
    """
    return {
        "meeting_series_id": meeting.meeting_series_id,
        "title": meeting.title,
        "start_at": meeting.start_at,
        "end_at": meeting.end_at,
        "timezone_name": meeting.timezone_name,
        "status": MeetingStatus(meeting.status).value,
        "cancelled_at": meeting.cancelled_at,
        "location_text": meeting.location_text,
        "virtual_meeting_url": meeting.virtual_meeting_url,
        "description": meeting.description,
        "project_id": meeting.project_id,
        "version": meeting.version,
        "updated_at": meeting.updated_at,
    }


_BINDING_COLUMNS: Final = (
    meeting_provider_bindings.c.binding_id,
    meeting_provider_bindings.c.meeting_id,
    meeting_provider_bindings.c.calendar_ref,
    meeting_provider_bindings.c.ical_uid,
    meeting_provider_bindings.c.occurrence_original_start_utc,
    meeting_provider_bindings.c.series_ical_uid,
    meeting_provider_bindings.c.provider_event_id,
    meeting_provider_bindings.c.provider_event_id_format,
    meeting_provider_bindings.c.provider_state,
    meeting_provider_bindings.c.last_seen_source_sha256,
    meeting_provider_bindings.c.last_seen_record_ordinal,
    meeting_provider_bindings.c.last_seen_at,
    meeting_provider_bindings.c.last_applied_generated_at_utc,
    meeting_provider_bindings.c.origin_snapshot_id,
    meeting_provider_bindings.c.last_seen_snapshot_id,
    meeting_provider_bindings.c.version,
    meeting_provider_bindings.c.created_at,
    meeting_provider_bindings.c.updated_at,
)


def _array(values: Sequence[object], item: Any) -> ColumnElement[Any]:  # noqa: ANN401
    return literal(list(values), ARRAY(item))


#: `HISTORY_TITLE_PREFIXES` as the server's leading-marker pattern (any number, any case).
_HISTORY_PREFIX_PATTERN: Final = (
    "^((" + "|".join(prefix for prefix in HISTORY_TITLE_PREFIXES) + ") ?)+"
)
if not all(prefix[:-1].isalpha() and prefix.endswith(":") for prefix in HISTORY_TITLE_PREFIXES):
    raise AssertionError("each history title prefix is letters and a colon")  # pragma: no cover


def _history_title_prefilter(
    title: ColumnElement[Any], key: ColumnElement[Any]
) -> ColumnElement[bool]:
    """A superset of `normalized_meeting_title(title) == key` (WP-SERIESCTX).

    For a title of printable ASCII only (U+0020..U+007E: the space is its
    only whitespace) the server computes exactly `normalized_meeting_title`:
    runs of spaces collapsed, the ends trimmed, the leading markers dropped
    with their space, then lowered (`lower` and `casefold` agree on ASCII).
    Any other title passes, and Python decides it: `casefold` and Unicode
    whitespace have no exact server form.
    """
    collapsed = func.btrim(func.regexp_replace(title, " +", " ", "g"))
    server_key = func.lower(func.regexp_replace(collapsed, _HISTORY_PREFIX_PATTERN, "", "i"))
    return or_(~title.regexp_match("^[ -~]*$"), server_key == key)


def _scan_head(column: ColumnElement[Any]) -> tuple[ColumnElement[Any], ColumnElement[Any]]:
    """`left(column, 20000)` and whether the stored text is longer (ruling D14)."""
    return (
        func.left(column, IDENTIFIER_SCAN_CHARACTERS).label("scan_text"),
        (func.char_length(column) > IDENTIFIER_SCAN_CHARACTERS).label("scan_truncated"),
    )


def _context_text(text: str | None, truncated: bool | None) -> ContextText | None:
    return None if text is None else ContextText(text=text, truncated=bool(truncated))


def _to_binding(row: Row[Any]) -> MeetingProviderBindingRecord:
    return MeetingProviderBindingRecord(
        binding_id=row.binding_id,
        meeting_id=row.meeting_id,
        calendar_ref=row.calendar_ref,
        ical_uid=row.ical_uid,
        occurrence_original_start_utc=row.occurrence_original_start_utc,
        series_ical_uid=row.series_ical_uid,
        provider_event_id=row.provider_event_id,
        provider_event_id_format=ProviderEventIdFormat(row.provider_event_id_format),
        provider_state=ProviderBindingState(row.provider_state),
        last_seen_source_sha256=row.last_seen_source_sha256,
        last_seen_record_ordinal=row.last_seen_record_ordinal,
        last_seen_at=row.last_seen_at,
        last_applied_generated_at_utc=row.last_applied_generated_at_utc,
        origin_snapshot_id=row.origin_snapshot_id,
        last_seen_snapshot_id=row.last_seen_snapshot_id,
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _mutable_binding_values(binding: MeetingProviderBindingRecord) -> dict[str, object]:
    """The attributes a binding write sets; never an identity column."""
    return {
        "provider_event_id": binding.provider_event_id,
        "provider_event_id_format": binding.provider_event_id_format.value,
        "provider_state": binding.provider_state.value,
        "last_seen_source_sha256": binding.last_seen_source_sha256,
        "last_seen_record_ordinal": binding.last_seen_record_ordinal,
        "last_seen_at": binding.last_seen_at,
        "last_applied_generated_at_utc": binding.last_applied_generated_at_utc,
        "last_seen_snapshot_id": binding.last_seen_snapshot_id,
        "version": binding.version,
        "updated_at": binding.updated_at,
    }
