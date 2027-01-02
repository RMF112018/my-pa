"""The notebook edition ledger, and the Meetings it is for (MPI-DDEP D3 R02B).

`SqlEditionStore` is the service's `EditionStore`. Every read is one transaction over one
snapshot that PostgreSQL itself holds to reading, so the status answer can write nothing.
Every write is one compare-and-set, so of two writers one wins and the other is told.

It writes `meeting_notebook_editions`, `meeting_notebook_holds` (what is held of a notebook that
the older step delivered) and `meeting_notebook_notices` (the outbox, always with its hold).
`meetings`, `meeting_attendees`, `meeting_prep_versions`, `prep_runs` and the older step's
`meeting_notebook_deliveries` are read, never locked or changed. Every statement reaches the
partition through `principal_scope`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, fields, replace
from datetime import datetime
from enum import Enum
from typing import Any, Final

from sqlalchemy import (
    DateTime,
    Engine,
    Select,
    Table,
    and_,
    cast,
    func,
    or_,
    select,
    text,
    tuple_,
)  # fmt: skip
from sqlalchemy import literal as sql_literal
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from my_pa.contracts.ports import (
    NotebookDeliveryKind,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
)
from my_pa.domain.meeting.held_refresh import HeldOutcome, HeldRefresh, Milestone
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook import NotebookMeeting
from my_pa.domain.meeting.notebook_edition import (
    Edition,
    EditionEvent,
    EditionPhase,
    EditionState,
    Occurrence,
    RemoteState,
)
from my_pa.domain.meeting.notebook_notice import Ledger, Notice, NoticeCounts, NoticeState
from my_pa.domain.meeting.prep_roster import Ownership
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from my_pa.infrastructure.persistence.meeting_notebooks import notebook_sending_key
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    meeting_attendees,
    meeting_notebook_deliveries,
    meeting_notebook_editions,
    meeting_notebook_holds,
    meeting_notebook_notices,
    meeting_prep_versions,
    meetings,
    prep_runs,
)

__all__ = [
    "SqlEditionStore",
    "SqlNoticeStore",
    "notice_values",
    "stored_notice",
]

_MAX_SELF_ADDRESSES: Final = 50
_editions = meeting_notebook_editions
_older = meeting_notebook_deliveries
_preps = meeting_prep_versions
_holds = meeting_notebook_holds
_notices = meeting_notebook_notices
_TIMES: Final = frozenset(f.name for f in fields(Edition) if "datetime" in str(f.type))
_HELD_TIMES: Final = frozenset(f.name for f in fields(HeldRefresh) if "datetime" in str(f.type))
_READ_ONLY: Final = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
_SERIALIZATION_FAILURE: Final = "40001"
_SNAPSHOT: Final = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")


def _plain(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    return value


def _body(edition: Edition) -> dict[str, object]:
    body = {f.name: _plain(getattr(edition, f.name)) for f in fields(Edition)}
    body["events"] = [
        {"at": event.at.isoformat(), "state": event.state.value, "reason": event.reason}
        for event in edition.events
    ]
    body["held_refreshes"] = _held_body(edition.held_refreshes)
    return body


def _held_body(holds: Sequence[HeldRefresh]) -> list[dict[str, object]]:
    return [
        {name: _plain(value) for name, value in asdict(held).items()}
        | {"told": [milestone.value for milestone in held.told]}
        for held in holds
    ]


def _held(body: dict[str, Any]) -> HeldRefresh:
    row = dict(body)
    for name in _HELD_TIMES:
        row[name] = None if row[name] is None else datetime.fromisoformat(row[name])
    row["outcome"] = HeldOutcome(row["outcome"])
    row["told"] = tuple(Milestone(name) for name in row["told"])
    return HeldRefresh(**row)


def _edition(body: dict[str, Any]) -> Edition:
    row = dict(body)
    for name in _TIMES:
        # A row from before the field was added has none; `Edition` gives it the default.
        if row.get(name) is not None:
            row[name] = datetime.fromisoformat(row[name])
    row["phase"], row["state"] = EditionPhase(row["phase"]), EditionState(row["state"])
    row["remote_state"] = RemoteState(row["remote_state"])
    row["events"] = tuple(
        EditionEvent(
            datetime.fromisoformat(event["at"]), EditionState(event["state"]), event["reason"]
        )
        for event in row["events"]
    )
    # A row from before there were any has none.
    row["held_refreshes"] = tuple(_held(held) for held in row.get("held_refreshes", ()))
    return Edition(**row)


class SqlEditionStore:
    """`owned`: only the Meetings that this step has at the moment are found by `occurrences`.
    `None`: all are.

    One Meeting that is asked for by its id is always found: a notebook that may have been
    sent is still read back after its series was taken off the list.
    """

    def __init__(
        self, engine: Engine, principal_id: str, owned: Callable[[], Ownership] | None = None
    ) -> None:
        self._engine = engine
        self._owned = owned
        self._principal_id = principal_id
        self._context = capture_context(principal_id)

    @contextmanager
    def _reading(self) -> Iterator[Connection]:
        with self._engine.connect() as connection, connection.begin():
            connection.execute(_READ_ONLY)
            yield connection

    def _scoped(self, statement: Select[Any], table: Table) -> Select[Any]:
        return principal_scoped(statement, table, self._context)

    # ---- the Meetings ----------------------------------------------------------

    def occurrences(
        self, after: datetime, until: datetime, cursor: tuple[datetime, str] | None, limit: int
    ) -> Sequence[Occurrence]:
        statement = self._meetings().where(
            meetings.c.start_at > after, meetings.c.start_at <= until
        )
        if self._owned is not None:
            mine = self._owned()
            statement = statement.where(
                or_(
                    meetings.c.meeting_series_id.in_(sorted(mine.series)),
                    meetings.c.meeting_id.in_(sorted(mine.begun)),
                )
            )
        if cursor is not None:
            statement = statement.where(
                tuple_(meetings.c.start_at, meetings.c.meeting_id)
                > tuple_(sql_literal(cursor[0], DateTime(timezone=True)), sql_literal(cursor[1]))
            )
        with self._reading() as connection:
            return self._occurrences(connection, statement.limit(limit))

    def occurrence(self, meeting_id: str) -> Occurrence | None:
        with self._reading() as connection:
            return self._one(connection, meeting_id)

    def _one(self, connection: Connection, meeting_id: str) -> Occurrence | None:
        statement = self._meetings().where(meetings.c.meeting_id == meeting_id)
        found = self._occurrences(connection, statement)
        return found[0] if found else None

    def _meetings(self) -> Select[Any]:
        columns = select(
            meetings.c.meeting_id,
            meetings.c.meeting_series_id,
            meetings.c.version,
            meetings.c.status,
            meetings.c.title,
            meetings.c.start_at,
            meetings.c.end_at,
            meetings.c.timezone_name,
        )
        return self._scoped(columns, meetings).order_by(meetings.c.start_at, meetings.c.meeting_id)

    def _occurrences(
        self, connection: Connection, statement: Select[Any]
    ) -> tuple[Occurrence, ...]:
        rows = connection.execute(statement).all()
        ids = [row.meeting_id for row in rows]
        if not ids:
            return ()
        emails: dict[str, list[str | None]] = defaultdict(list)
        # As the older step reads them: present, and not declined.
        attendees = (
            self._scoped(
                select(meeting_attendees.c.meeting_id, meeting_attendees.c.email_normalized),
                meeting_attendees,
            )
            .where(
                meeting_attendees.c.meeting_id.in_(ids),
                meeting_attendees.c.removed_at.is_(None),
                meeting_attendees.c.response_status != "declined",
            )
            .order_by(meeting_attendees.c.meeting_id, meeting_attendees.c.attendee_id)
        )
        for row in connection.execute(attendees):
            emails[row.meeting_id].append(row.email_normalized)
        heads = (
            self._scoped(
                select(
                    _preps.c.meeting_id,
                    _preps.c.prep_version_id,
                    _preps.c.version_number,
                    _preps.c.content_markdown,
                    _preps.c.recorded_at,
                ).distinct(_preps.c.meeting_id),
                _preps,
            )
            .where(_preps.c.meeting_id.in_(ids))
            .order_by(_preps.c.meeting_id, _preps.c.version_number.desc())
        )
        prep = {row.meeting_id: row for row in connection.execute(heads)}
        wrote = (
            self._scoped(
                select(
                    prep_runs.c.prep_version_id,
                    prep_runs.c.run_id,
                    prep_runs.c.brief_sha256,
                    prep_runs.c.content_sha256,
                ),
                prep_runs,
            )
            .where(prep_runs.c.prep_version_id.in_([row.prep_version_id for row in prep.values()]))
            .order_by(prep_runs.c.created_at, prep_runs.c.run_id)
        )
        run = {row.prep_version_id: row for row in connection.execute(wrote)}
        found = []
        for row in rows:
            head = prep.get(row.meeting_id)
            by = None if head is None else run.get(head.prep_version_id)
            found.append(
                Occurrence(
                    meeting=NotebookMeeting(
                        meeting_id=row.meeting_id,
                        title=row.title,
                        start_at=row.start_at,
                        end_at=row.end_at,
                        timezone_name=row.timezone_name,
                    ),
                    meeting_series_id=row.meeting_series_id,
                    version=row.version,
                    status=MeetingStatus(row.status),
                    attendee_emails=tuple(emails.get(row.meeting_id, ())),
                    prep_version=0 if head is None else head.version_number,
                    prep_markdown=None if head is None else head.content_markdown,
                    prep_recorded_at=None if head is None else head.recorded_at,
                    prep_run_id=None if by is None else by.run_id,
                    prep_version_id=None if head is None else head.prep_version_id,
                    prep_brief_sha256=None if by is None else by.brief_sha256,
                    prep_run_content_sha256=None if by is None else by.content_sha256,
                )
            )
        return tuple(found)

    def prep(self, meeting_id: str, version: int) -> tuple[str, datetime] | None:
        statement = self._scoped(
            select(_preps.c.content_markdown, _preps.c.recorded_at), _preps
        ).where(_preps.c.meeting_id == meeting_id, _preps.c.version_number == version)
        with self._reading() as connection:
            row = connection.execute(statement).one_or_none()
        return None if row is None else (row.content_markdown, row.recorded_at)

    def own_addresses(self) -> tuple[str, ...]:
        with self._reading() as connection:
            return (
                SqlCommunicationsRepository(connection)
                .context_self_addresses(self._principal_id, limit=_MAX_SELF_ADDRESSES)
                .addresses
            )

    # ---- the ledger ------------------------------------------------------------

    def editions(self, meeting_ids: Sequence[str]) -> Sequence[Edition]:
        statement = (
            self._scoped(select(_editions.c.body), _editions)
            .where(_editions.c.meeting_id.in_(meeting_ids))
            .order_by(_editions.c.created_at, _editions.c.edition_id)
        )
        with self._reading() as connection:
            return tuple(_edition(row.body) for row in connection.execute(statement))

    def unsettled(self, since: datetime) -> Sequence[Edition]:
        statement = (
            self._scoped(select(_editions.c.body), _editions)
            .where(_editions.c.state.in_(state.value for state in EditionState if state.unsettled))
            .order_by(_editions.c.created_at, _editions.c.edition_id)
        )
        with self._reading() as connection:
            rows = [_edition(row.body) for row in connection.execute(statement)]
        return tuple(row for row in rows if row.read_back_since >= since)

    def older_deliveries(self, meeting_ids: Sequence[str]) -> Sequence[NotebookDeliveryRecord]:
        with self._reading() as connection:
            return self._older_rows(connection, meeting_ids)

    def _older_rows(
        self, connection: Connection, meeting_ids: Sequence[str]
    ) -> tuple[NotebookDeliveryRecord, ...]:
        statement = (
            self._scoped(select(_older), _older)
            .where(_older.c.meeting_id.in_(meeting_ids))
            .order_by(_older.c.meeting_id, _older.c.prep_version_number, _older.c.kind)
        )
        rows = connection.execute(statement).mappings().all()
        return tuple(
            NotebookDeliveryRecord(
                meeting_id=row["meeting_id"],
                prep_version_number=row["prep_version_number"],
                kind=NotebookDeliveryKind(row["kind"]),
                status=NotebookDeliveryStatus(row["status"]),
                reason_code=row["reason_code"],
                pdf_sha256=row["pdf_sha256"],
                page_count=row["page_count"],
                remote_path=row["remote_path"],
                attempts=row["attempts"],
                next_attempt_at=row["next_attempt_at"],
                delivered_at=row["delivered_at"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                input_sha256=row["input_sha256"],
                remote_id=row["remote_id"],
                remote_version=row["remote_version"],
                remote_modified_client=row["remote_modified_client"],
            )
            for row in rows
        )

    def path_owner(self, remote_path: str) -> str | None:
        ours = self._scoped(select(_editions.c.edition_id), _editions).where(
            _editions.c.remote_path == remote_path
        )
        older = (
            self._scoped(select(_older.c.meeting_id), _older)
            .where(_older.c.remote_path == remote_path)
            .limit(1)
        )
        with self._reading() as connection:
            found = connection.scalar(ours) or connection.scalar(older)
        return None if found is None else str(found)

    def insert(self, edition: Edition) -> bool:
        values = principal_bound_values(
            {
                "edition_id": edition.edition_id,
                "meeting_id": edition.meeting_id,
                "phase": edition.phase.value,
                "state": edition.state.value,
                "remote_path": edition.remote_path,
                "created_at": edition.created_at,
                "row_version": edition.row_version,
                "body": _body(edition),
            },
            _editions,
            self._context,
        )
        with self._engine.begin() as connection:
            stored = connection.execute(
                pg_insert(_editions)
                .values(values)
                .on_conflict_do_nothing()
                .returning(_editions.c.edition_id)
            )
            return stored.first() is not None

    def replace(self, edition: Edition, expected_row_version: int) -> bool:
        with self._engine.begin() as connection:
            return self._store(connection, edition, expected_row_version)

    # ---- what is held, and who has to be told ------------------------------------

    def older_holds(
        self, meeting_ids: Sequence[str]
    ) -> Mapping[str, tuple[int, tuple[HeldRefresh, ...]]]:
        statement = self._scoped(
            select(_holds.c.meeting_id, _holds.c.row_version, _holds.c.body), _holds
        ).where(_holds.c.meeting_id.in_(meeting_ids))
        with self._reading() as connection:
            return {
                row.meeting_id: (
                    row.row_version, tuple(_held(held) for held in row.body["held_refreshes"]),
                )
                for row in connection.execute(statement)
            }  # fmt: skip

    def hold(
        self, edition: Edition, expected_row_version: int, live: Sequence[Notice],
        new: Collection[str],
    ) -> bool:  # fmt: skip
        with self._engine.begin() as connection:
            if not self._store(connection, edition, expected_row_version):
                return False
            self._announce(connection, Ledger.EDITIONS, edition.meeting_id, live, new)
            return True

    def hold_older(
        self,
        edition: Edition,
        expected_row_version: int,
        older: Sequence[NotebookDeliveryRecord],
        live: Sequence[Notice],
        new: Collection[str],
    ) -> bool:
        meeting_id = edition.meeting_id
        body = {
            "meeting_id": meeting_id,
            "held_refreshes": _held_body(edition.held_refreshes),
        }
        values = principal_bound_values(
            {"meeting_id": meeting_id, "row_version": edition.row_version, "body": body},
            _holds,
            self._context,
        )
        with self._engine.connect() as connection, connection.begin() as transaction:
            if self._older_rows(connection, [meeting_id]) != tuple(older):
                return False
            if expected_row_version == 0:
                stored = connection.execute(
                    pg_insert(_holds)
                    .values(values)
                    .on_conflict_do_nothing()
                    .returning(_holds.c.meeting_id)
                ).first()
            else:
                stored = connection.execute(
                    _holds.update()
                    .where(
                        partition_criterion(_holds, self._context),
                        _holds.c.meeting_id == meeting_id,
                        _holds.c.row_version == expected_row_version,
                    )
                    .values(row_version=edition.row_version, body=body)
                    .returning(_holds.c.meeting_id)
                ).first()
            if stored is None:
                return False
            self._announce(connection, Ledger.OLDER, meeting_id, live, new)
            transaction.commit()
            return True

    def _announce(
        self,
        connection: Connection,
        ledger: Ledger,
        meeting_id: str,
        live: Sequence[Notice],
        new: Collection[str],
    ) -> None:
        """Bring the outbox to what is held now, in the transaction that stored the hold.

        A notice that nobody was told yet says the present times, or is withdrawn when it is
        no longer true. One that was told, or may have been, stays as it is.
        """
        by_id = {notice.notice_id: notice for notice in live}
        waiting = self._scoped(select(_notices.c.body), _notices).where(
            _notices.c.meeting_id == meeting_id,
            _notices.c.ledger == ledger.value,
            _notices.c.state == NoticeState.PENDING.value,
        )
        for row in connection.execute(waiting.with_for_update()).all():
            old = stored_notice(row.body)
            now_says = by_id.get(old.notice_id)
            if now_says is None:
                changed = replace(old, state=NoticeState.WITHDRAWN, reason="no_longer_held")
            elif now_says.content != old.content:
                changed = replace(old, content=now_says.content)
            else:
                continue
            _move(
                connection,
                self._context,
                replace(changed, row_version=old.row_version + 1),
                old.row_version,
            )
        for name in new:
            values = principal_bound_values(notice_values(by_id[name]), _notices, self._context)
            added = connection.execute(
                pg_insert(_notices)
                .values(values)
                .on_conflict_do_nothing()
                .returning(_notices.c.notice_id)
            ).first()
            if added is not None:
                continue
            # It is known: told, being told, or withdrawn and now true again.
            gone = connection.execute(
                self._scoped(select(_notices.c.body), _notices)
                .where(
                    _notices.c.notice_id == name,
                    _notices.c.state == NoticeState.WITHDRAWN.value,
                )
                .with_for_update()
            ).first()
            if gone is not None:
                old = stored_notice(gone.body)
                again = replace(by_id[name], row_version=old.row_version + 1)
                _move(connection, self._context, again, old.row_version)

    def notices(self, meeting_id: str) -> Sequence[Notice]:
        statement = (
            self._scoped(select(_notices.c.body), _notices)
            .where(_notices.c.meeting_id == meeting_id)
            .order_by(_notices.c.created_at, _notices.c.notice_id)
        )
        with self._reading() as connection:
            return tuple(stored_notice(row.body) for row in connection.execute(statement))

    def begin_send(
        self,
        edition: Edition,
        expected_row_version: int,
        seen: Occurrence,
        older: Sequence[NotebookDeliveryRecord],
    ) -> bool:
        key = notebook_sending_key(self._principal_id, edition.meeting_id)
        try:
            with self._locked(key) as connection, connection.begin():
                connection.execute(_SNAPSHOT)
                if self._one(connection, edition.meeting_id) != seen:
                    return False
                if self._older_rows(connection, [edition.meeting_id]) != tuple(older):
                    return False
                return self._store(connection, edition, expected_row_version)
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) == _SERIALIZATION_FAILURE:
                return False  # another writer had this row first
            raise

    @contextmanager
    def _locked(self, key: int) -> Iterator[Connection]:
        """The lock is held before the snapshot is taken, so that the snapshot shows what
        the older step stored while it had the lock."""
        with self._engine.connect() as connection:
            with connection.begin():
                connection.execute(select(func.pg_advisory_lock(key)))
            try:
                yield connection
            finally:
                try:
                    with connection.begin():
                        connection.execute(select(func.pg_advisory_unlock(key)))
                except Exception:
                    connection.invalidate()  # the session ends, and the lock with it
                    raise

    def _store(self, connection: Connection, edition: Edition, expected: int) -> bool:
        statement = (
            _editions.update()
            .where(
                partition_criterion(_editions, self._context),
                _editions.c.edition_id == edition.edition_id,
                _editions.c.row_version == expected,
            )
            .values(
                state=edition.state.value,
                remote_path=edition.remote_path,
                row_version=edition.row_version,
                body=_body(edition),
            )
            .returning(_editions.c.edition_id)
        )
        return connection.execute(statement).first() is not None


_NOTICE_TIMES: Final = frozenset(f.name for f in fields(Notice) if "datetime" in str(f.type))


def stored_notice(body: dict[str, Any]) -> Notice:
    row = dict(body)
    for name in _NOTICE_TIMES:
        row[name] = None if row[name] is None else datetime.fromisoformat(row[name])
    row["ledger"] = None if row["ledger"] is None else Ledger(row["ledger"])
    row["state"] = NoticeState(row["state"])
    return Notice(**row)


def notice_values(notice: Notice) -> dict[str, object]:
    body = {f.name: _plain(getattr(notice, f.name)) for f in fields(Notice)}
    return {
        "notice_id": notice.notice_id,
        "meeting_id": notice.meeting_id,
        "ledger": None if notice.ledger is None else notice.ledger.value,
        "state": notice.state.value,
        "created_at": notice.created_at,
        "next_attempt_at": notice.next_attempt_at,
        "row_version": notice.row_version,
        "body": body | {"content": dict(notice.content)},
    }


def _move(connection: Connection, context: Any, notice: Notice, expected: int) -> bool:  # noqa: ANN401
    values = notice_values(notice)
    statement = (
        _notices.update()
        .where(
            partition_criterion(_notices, context),
            _notices.c.notice_id == notice.notice_id,
            _notices.c.row_version == expected,
        )
        .values(
            {name: values[name] for name in ("state", "next_attempt_at", "row_version", "body")}
        )
        .returning(_notices.c.notice_id)
    )
    return connection.execute(statement).first() is not None


class SqlNoticeStore:
    """The outbox as its teller sees it (`NoticeStore`)."""

    _OPEN: Final = tuple(
        state.value for state in (NoticeState.PENDING, NoticeState.SENDING, NoticeState.UNCERTAIN)
    )

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine = engine
        self._context = capture_context(principal_id)

    def to_tell(self, now: datetime, limit: int) -> Sequence[Notice]:
        statement = (
            principal_scoped(select(_notices.c.body), _notices, self._context)
            .join(
                meetings,
                and_(
                    matching_partition_criterion(meetings, _notices),
                    meetings.c.meeting_id == _notices.c.meeting_id,
                ),
            )
            .where(
                _notices.c.state.in_(self._OPEN),
                or_(
                    _notices.c.state != NoticeState.PENDING.value,
                    and_(
                        meetings.c.status != MeetingStatus.CANCELLED.value,
                        meetings.c.start_at
                        == cast(
                            _notices.c.body["content"]["meeting_start_at"].astext,
                            DateTime(timezone=True),
                        ),
                    ),
                ),
                func.coalesce(_notices.c.next_attempt_at, _notices.c.created_at) <= now,
            )
            .order_by(_notices.c.created_at, _notices.c.notice_id)
            .limit(limit)
        )
        with self._engine.connect() as connection:
            return tuple(stored_notice(row.body) for row in connection.execute(statement))

    def move(self, notice: Notice, expected_row_version: int) -> bool:
        with self._engine.begin() as connection:
            return _move(connection, self._context, notice, expected_row_version)

    def counts(self) -> NoticeCounts:
        statement = (
            principal_scoped(
                select(
                    _notices.c.state,
                    func.count().label("many"),
                    func.min(_notices.c.created_at).label("oldest"),
                ),
                _notices,
                self._context,
            )
            .where(_notices.c.state.in_(self._OPEN))
            .group_by(_notices.c.state)
        )
        with self._engine.connect() as connection:
            rows = connection.execute(statement).all()
        many = {row.state: row.many for row in rows}
        return NoticeCounts(
            pending=many.get("pending", 0),
            sending=many.get("sending", 0),
            uncertain=many.get("uncertain", 0),
            oldest_at=min((row.oldest for row in rows), default=None),
        )
