"""The prep job ledger, and the native roster it is reconciled with (MPI-DDEP D2).

`SqlPrepJobLedger` is `JobLedger` over `prep_dispatch_jobs`: each call is one statement
in its own transaction, and `replace` compares the row version, so of two writers one
wins and the other is told. It sees and writes the rows of one `provenance` only: a report's
jobs are never a dispatcher's, not even for the same Meeting, and the table refuses a
report's job in any state that a dispatcher alone can give.

`SqlPrepRoster` is `RosterSource` over `meetings` and `meeting_series`, in read-only
transactions that PostgreSQL itself holds to reading.

Every statement reaches the partition through `principal_scope`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import fields
from datetime import UTC, datetime
from enum import Enum, StrEnum
from typing import Any, Final, cast

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Engine,
    Select,
    Tuple,
    and_,
    func,
    select,
    tuple_,
)
from sqlalchemy import literal as sql_literal
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Row
from sqlalchemy.exc import SQLAlchemyError

from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep_dispatch import (
    DependencyCheck,
    JobEvent,
    JobState,
    Phase,
    PrepJob,
    Stage,
    StageReceipt,
    StageState,
)
from my_pa.domain.meeting.prep_roster import RosterEntry, RosterPage, SourceUnavailableError
from my_pa.domain.meeting.refresh_result import Delta, DeltaItem, DeltaKind
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import meeting_series, meetings, prep_dispatch_jobs

__all__ = ["ROSTER_PAGE_SIZE", "Provenance", "SqlPrepJobLedger", "SqlPrepRoster", "stored_job"]

ROSTER_PAGE_SIZE: Final = 100
#: One more than the 50 pages a reader takes, so that a cut read never looks complete.
MAX_ROSTER_ROWS: Final = 50 * ROSTER_PAGE_SIZE + 1


class Provenance(StrEnum):
    """Whose jobs these are. Part of the key; no call changes it."""

    #: Forecasts. Nobody works on them.
    REPORT_ONLY = "report_only"
    DISPATCH = "dispatch"


_jobs = prep_dispatch_jobs
_TIMES: Final = frozenset(f.name for f in fields(PrepJob) if "datetime" in str(f.type))


def _plain(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if hasattr(value, "__dataclass_fields__"):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(cast(Any, value))}
    return value


def stored_job(body: dict[str, Any]) -> PrepJob:
    row = dict(body)
    for name in _TIMES:
        row[name] = None if row.get(name) is None else datetime.fromisoformat(row[name])
    row["phase"], row["state"] = Phase(row["phase"]), JobState(row["state"])
    row["obsolete"] = None if row["obsolete"] is None else JobState(row["obsolete"])
    row["holds"], row["changed_sources"] = tuple(row["holds"]), tuple(row["changed_sources"])
    row["dependencies"] = tuple(DependencyCheck(**check) for check in row["dependencies"])
    row["receipts"] = tuple(
        StageReceipt(
            Stage(receipt["stage"]),
            StageState(receipt["state"]),
            receipt["edition_id"],
            datetime.fromisoformat(receipt["observed_at"]),
        )
        for receipt in row["receipts"]
    )
    row["events"] = tuple(
        JobEvent(
            datetime.fromisoformat(event["at"]),
            JobState(event["state"]),
            event["reason"],
            event["attempt"],
        )
        for event in row["events"]
    )
    row["delta"] = _delta(row.get("delta"))
    return PrepJob(**row)


def _delta(said: dict[str, Any] | None) -> Delta | None:
    if said is None:
        return None
    items = tuple(
        DeltaItem(
            **{
                **item,
                "kind": DeltaKind(item["kind"]),
                "citations": tuple(item["citations"]),
                "options": tuple(item["options"]),
            }
        )
        for item in said["items"]
    )
    return Delta(items, said["findings_unchanged"], said["sources_unchanged"])


def _position(at: datetime, key: str) -> Tuple:
    return tuple_(sql_literal(at, DateTime(timezone=True)), sql_literal(key))


class SqlPrepJobLedger:
    def __init__(self, engine: Engine, principal_id: str, provenance: Provenance) -> None:
        self._engine = engine
        self._context = capture_context(principal_id)
        self._provenance = provenance

    def _mine(self) -> ColumnElement[bool]:
        return and_(
            partition_criterion(_jobs, self._context),
            _jobs.c.provenance == self._provenance.value,
        )

    def is_used(self) -> bool:
        """Whether any job of this provenance was ever stored, open or closed."""
        with self._engine.connect() as connection:
            found = connection.execute(select(_jobs.c.job_id).where(self._mine()).limit(1))
            return found.first() is not None

    def insert(self, job: PrepJob) -> bool:
        values = principal_bound_values(
            {
                "provenance": self._provenance.value,
                "job_id": job.job_id,
                "meeting_id": job.meeting_id,
                "phase": job.phase.value,
                "schedule_revision": job.schedule_revision,
                "native_deadline": job.native_deadline,
                "is_open": not job.state.terminal,
                "row_version": job.row_version,
                "body": _plain(job),
            },
            _jobs,
            self._context,
        )
        with self._engine.begin() as connection:
            stored = connection.execute(
                pg_insert(_jobs).values(values).on_conflict_do_nothing().returning(_jobs.c.job_id)
            )
            return stored.first() is not None

    def replace(self, job: PrepJob, expected_row_version: int) -> bool:
        return self._store(job, expected_row_version)

    def renew(self, job: PrepJob, expected_row_version: int) -> bool:
        lease = _jobs.c.body["lease_until"].astext.cast(DateTime(timezone=True))
        return self._store(job, expected_row_version, lease > func.clock_timestamp())

    def expire(self, job: PrepJob, expected_row_version: int) -> bool:
        lease = _jobs.c.body["lease_until"].astext.cast(DateTime(timezone=True))
        return self._store(job, expected_row_version, lease <= func.clock_timestamp())

    def now(self) -> datetime:
        with self._engine.connect() as connection:
            at: datetime = connection.execute(select(func.clock_timestamp())).scalar_one()
        return at.astimezone(UTC)

    def _store(self, job: PrepJob, expected: int, *only: ColumnElement[bool]) -> bool:
        statement = (
            _jobs.update()
            .where(
                self._mine(),
                _jobs.c.job_id == job.job_id,
                _jobs.c.row_version == expected,
                *only,
            )
            .values(is_open=not job.state.terminal, row_version=job.row_version, body=_plain(job))
            .returning(_jobs.c.job_id)
        )
        with self._engine.begin() as connection:
            return connection.execute(statement).first() is not None

    def _read(self, statement: Select[Any]) -> tuple[PrepJob, ...]:
        with self._engine.connect() as connection:
            return tuple(stored_job(row.body) for row in connection.execute(statement))

    def _select(self) -> Select[Any]:
        return self._scoped(select(_jobs.c.body))

    def _scoped(self, statement: Select[Any]) -> Select[Any]:
        scoped = principal_scoped(statement, _jobs, self._context)
        return scoped.where(_jobs.c.provenance == self._provenance.value)

    def get(self, job_id: str) -> PrepJob | None:
        found = self._read(self._select().where(_jobs.c.job_id == job_id))
        return found[0] if found else None

    def open_page(self, after: tuple[datetime, str] | None, limit: int) -> Sequence[PrepJob]:
        statement = self._select().where(_jobs.c.is_open)
        if after is not None:
            position = tuple_(_jobs.c.native_deadline, _jobs.c.job_id)
            statement = statement.where(
                position
                > tuple_(sql_literal(after[0], DateTime(timezone=True)), sql_literal(after[1]))
            )
        return self._read(statement.order_by(_jobs.c.native_deadline, _jobs.c.job_id).limit(limit))

    def closed_since(self, native_deadline: datetime) -> Sequence[PrepJob]:
        closed = self._select().where(~_jobs.c.is_open, _jobs.c.native_deadline >= native_deadline)
        return self._read(closed.order_by(_jobs.c.native_deadline, _jobs.c.job_id))

    def latest_revision(self, meeting_id: str) -> Sequence[PrepJob]:
        newest = (
            self._scoped(select(func.max(_jobs.c.schedule_revision)))
            .where(_jobs.c.meeting_id == meeting_id)
            .scalar_subquery()
        )
        return self._read(
            self._select()
            .where(_jobs.c.meeting_id == meeting_id, _jobs.c.schedule_revision == newest)
            .order_by(_jobs.c.phase)
        )


class SqlPrepRoster:
    """The native Meetings, scheduled and cancelled, in the order `meetings.list` has."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine = engine.execution_options(postgresql_readonly=True)
        self._context = capture_context(principal_id)
        self._read: tuple[datetime | None, datetime | None, tuple[RosterEntry, ...]]
        self._read = (None, None, ())

    def _select(self) -> Select[Any]:
        columns = (
            meetings.c.meeting_id,
            meetings.c.version,
            meetings.c.status,
            meetings.c.title,
            meetings.c.start_at,
            meetings.c.end_at,
            meetings.c.timezone_name,
            meetings.c.updated_at,
            meetings.c.meeting_series_id,
            meeting_series.c.title.label("series_title"),
        )
        joined = meetings.outerjoin(
            meeting_series,
            and_(
                meeting_series.c.meeting_series_id == meetings.c.meeting_series_id,
                matching_partition_criterion(meeting_series, meetings),
            ),
        )
        return principal_scoped(select(*columns).select_from(joined), meetings, self._context)

    def _rows(self, statement: Select[Any]) -> Sequence[Row[Any]]:
        try:
            with self._engine.connect() as connection:
                return connection.execute(statement).all()
        except SQLAlchemyError:
            # The driver's message can quote a row; only the fact leaves.
            raise SourceUnavailableError from None

    def page(self, window_from: datetime, window_until: datetime, after: str | None) -> RosterPage:
        """The first page reads the whole window in one statement; later ones serve from it.

        One statement sees one moment, so a Meeting that is moved while a caller turns
        the pages is neither lost nor returned twice.
        """
        if after is None:
            within = (meetings.c.start_at >= window_from, meetings.c.start_at < window_until)
            order = (meetings.c.start_at, meetings.c.meeting_id)
            rows = self._rows(self._select().where(*within).order_by(*order).limit(MAX_ROSTER_ROWS))
            self._read = (window_from, window_until, tuple(_entry(row) for row in rows))
        read_from, read_until, entries = self._read
        ids = [entry.meeting_id for entry in entries]
        if (read_from, read_until) != (window_from, window_until) or (
            after is not None and after not in ids
        ):
            raise SourceUnavailableError
        first = 0 if after is None else ids.index(after) + 1
        last = first + ROSTER_PAGE_SIZE
        return RosterPage(entries[first:last], last < len(entries))

    def occurrence(self, meeting_id: str) -> RosterEntry | None:
        rows = self._rows(self._select().where(meetings.c.meeting_id == meeting_id))
        return _entry(rows[0]) if rows else None


def _entry(row: Row[Any]) -> RosterEntry:
    return RosterEntry(
        meeting_id=row.meeting_id,
        version=row.version,
        status=MeetingStatus(row.status),
        title=row.title,
        start_at=row.start_at.astimezone(UTC),
        end_at=None if row.end_at is None else row.end_at.astimezone(UTC),
        timezone_name=row.timezone_name,
        updated_at=row.updated_at.astimezone(UTC),
        meeting_series_id=row.meeting_series_id,
        series_title=row.series_title,
    )
