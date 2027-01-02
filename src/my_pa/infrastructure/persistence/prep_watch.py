"""MPI-DDEP 07: heartbeats, alerts, the receiver of notices, enrolment and upload attempts.

`SqlAlertStore` is the outbox of the service's own alerts (`NoticeStore`, as the held refreshes
have one), and `SqlNoticeInbox` the receiver inside My PA (`NoticeSink`). The two are apart, so
that a notice is only `sent` once the receiver has a row of its own, and only acknowledged once a
person said so. `SqlUploadAttempts` raises `OSError`, as the attempts' folder does.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

from sqlalchemy import DateTime, Engine, Select, and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError

from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook_notice import Notice, NoticeCounts, NoticeState
from my_pa.domain.meeting.prep_alert import ServiceAlert
from my_pa.infrastructure.persistence.meeting_notebook_editions import (
    notice_values,
    stored_notice,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    meeting_notebook_editions,
    meetings,
    notebook_upload_attempts,
    prep_dispatch_jobs,
    prep_enrollment_checks,
    prep_notice_inbox,
    prep_service_alerts,
    prep_service_heartbeats,
)

__all__ = [
    "EnrollmentCheck",
    "ReceivedNotice",
    "SqlAlertStore",
    "SqlEnrollments",
    "SqlHeartbeats",
    "SqlNoticeInbox",
    "SqlUploadAttempts",
]

_alerts, _beats, _inbox = prep_service_alerts, prep_service_heartbeats, prep_notice_inbox
_checks, _uploads = prep_enrollment_checks, notebook_upload_attempts
_jobs, _meetings, _editions = prep_dispatch_jobs, meetings, meeting_notebook_editions
_OPEN: Final = tuple(
    state.value for state in (NoticeState.PENDING, NoticeState.SENDING, NoticeState.UNCERTAIN)
)


class SqlHeartbeats:
    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def beat(self, part: str) -> None:
        now = func.clock_timestamp()
        values = principal_bound_values({"part": part, "at": now}, _beats, self._context)
        with self._engine.begin() as link:
            link.execute(
                pg_insert(_beats)
                .values(values)
                .on_conflict_do_update(
                    index_elements=[_beats.c.principal_id, _beats.c.part], set_={"at": now}
                )
            )

    def last(self, parts: Collection[str]) -> Mapping[str, datetime | None]:
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(select(_beats.c.part, _beats.c.at), _beats, self._context)
            ).all()
        known = {row.part: row.at for row in rows}
        return {part: known.get(part) for part in parts}


class SqlAlertStore:
    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def raise_alert(self, alert: ServiceAlert, now: datetime) -> bool:
        """Once by its id. One that was withdrawn and is true again waits again."""
        notice = alert.notice(now)
        with self._engine.begin() as link:
            made = link.execute(
                pg_insert(_alerts)
                .values(principal_bound_values(_values(notice), _alerts, self._context))
                .on_conflict_do_nothing()
                .returning(_alerts.c.notice_id)
            ).first()
            if made is not None:
                return True
            gone = link.execute(
                self._scoped(select(_alerts.c.body))
                .where(
                    _alerts.c.notice_id == notice.notice_id,
                    _alerts.c.state == NoticeState.WITHDRAWN.value,
                )
                .with_for_update()
            ).first()
        if gone is None:
            return False
        old = stored_notice(gone.body)
        return self.move(replace(notice, row_version=old.row_version + 1), old.row_version)

    def withdraw_stale(self, now: datetime) -> int:
        """What waits to be told and speaks of a time that the Meeting no longer has."""
        waiting = self._with_meeting(select(_alerts.c.body)).where(
            _alerts.c.state == NoticeState.PENDING.value, ~_stands()
        )
        with self._engine.connect() as link:
            stale = [stored_notice(row.body) for row in link.execute(waiting)]
        gone = [
            replace(
                one,
                state=NoticeState.WITHDRAWN,
                updated_at=now,
                next_attempt_at=None,
                reason="meeting_moved_or_cancelled",
                row_version=one.row_version + 1,
            )
            for one in stale
        ]
        return sum(self.move(one, one.row_version - 1) for one in gone)

    def to_tell(self, now: datetime, limit: int) -> Sequence[Notice]:
        statement = (
            self._with_meeting(select(_alerts.c.body))
            .where(
                _alerts.c.state.in_(_OPEN),
                or_(_alerts.c.state != NoticeState.PENDING.value, _stands()),
                func.coalesce(_alerts.c.next_attempt_at, _alerts.c.created_at) <= now,
            )
            .order_by(_alerts.c.created_at, _alerts.c.notice_id)
            .limit(limit)
        )
        with self._engine.connect() as link:
            return tuple(stored_notice(row.body) for row in link.execute(statement))

    def move(self, notice: Notice, expected_row_version: int) -> bool:
        values = _values(notice)
        changed = {name: values[name] for name in ("state", "next_attempt_at", "row_version")}
        with self._engine.begin() as link:
            moved = link.execute(
                _alerts.update()
                .where(
                    partition_criterion(_alerts, self._context),
                    _alerts.c.notice_id == notice.notice_id,
                    _alerts.c.row_version == expected_row_version,
                )
                .values(**changed, body=values["body"])
                .returning(_alerts.c.notice_id)
            )
            return moved.first() is not None

    def counts(self) -> NoticeCounts:
        rows = self.all(_alerts.c.state.in_(_OPEN))
        many = [one.state for one in rows]
        return NoticeCounts(
            pending=many.count(NoticeState.PENDING),
            sending=many.count(NoticeState.SENDING),
            uncertain=many.count(NoticeState.UNCERTAIN),
            oldest_at=min((one.created_at for one in rows), default=None),
        )

    def all(self, *only: Any) -> Sequence[Notice]:  # noqa: ANN401
        statement = self._scoped(select(_alerts.c.body)).where(*only)
        with self._engine.connect() as link:
            rows = link.execute(statement.order_by(_alerts.c.created_at, _alerts.c.notice_id)).all()
        return tuple(stored_notice(row.body) for row in rows)

    def _scoped(self, statement: Select[Any]) -> Select[Any]:
        return principal_scoped(statement, _alerts, self._context)

    def _with_meeting(self, statement: Select[Any]) -> Select[Any]:
        same = and_(
            matching_partition_criterion(meetings, _alerts),
            meetings.c.meeting_id == _alerts.c.meeting_id,
        )
        return self._scoped(statement.select_from(_alerts.outerjoin(meetings, same)))


def _stands() -> Any:  # noqa: ANN401
    """It is about no Meeting, or about the time that its Meeting still has."""
    said = cast(_alerts.c.body["content"]["meeting_start_at"].astext, DateTime(timezone=True))
    return or_(
        _alerts.c.meeting_id.is_(None),
        and_(meetings.c.status != MeetingStatus.CANCELLED.value, meetings.c.start_at == said),
    )


def _values(notice: Notice) -> dict[str, object]:
    values = {name: one for name, one in notice_values(notice).items() if name != "ledger"}
    return {**values, "meeting_id": notice.meeting_id or None, "kind": notice.content["kind"]}


@dataclass(frozen=True, slots=True)
class ReceivedNotice:
    notice_id: str
    content: Mapping[str, object]
    received_at: datetime
    acknowledged_at: datetime | None
    acknowledged_by: str | None


class SqlNoticeInbox:
    """`NoticeSink`. It keeps the first content of an id; told once more, nothing changes."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def tell(self, notice_id: str, content: Mapping[str, object]) -> None:
        values: dict[str, object] = {"notice_id": notice_id, "content": dict(content)}
        with self._engine.begin() as link:
            link.execute(
                pg_insert(_inbox)
                .values(principal_bound_values(values, _inbox, self._context))
                .on_conflict_do_nothing()
            )

    def find(self, notice_id: str) -> bool | None:
        with self._engine.connect() as link:
            found = link.execute(
                principal_scoped(select(_inbox.c.notice_id), _inbox, self._context).where(
                    _inbox.c.notice_id == notice_id
                )
            ).first()
        return found is not None

    def acknowledge(self, notice_id: str, by: str) -> bool:
        with self._engine.begin() as link:
            seen = link.execute(
                _inbox.update()
                .where(
                    partition_criterion(_inbox, self._context),
                    _inbox.c.notice_id == notice_id,
                    _inbox.c.acknowledged_at.is_(None),
                )
                .values(acknowledged_at=func.clock_timestamp(), acknowledged_by=by)
                .returning(_inbox.c.notice_id)
            )
            return seen.first() is not None

    def unseen(self) -> Sequence[ReceivedNotice]:
        columns = [_inbox.c[name] for name in ReceivedNotice.__dataclass_fields__]
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(select(*columns), _inbox, self._context)
                .where(_inbox.c.acknowledged_at.is_(None))
                .order_by(_inbox.c.received_at, _inbox.c.notice_id)
            ).all()
        return tuple(ReceivedNotice(*row) for row in rows)


@dataclass(frozen=True, slots=True)
class EnrollmentCheck:
    meeting_series_id: str
    settings_sha256: str
    reasons: tuple[str, ...]
    checked_at: datetime

    @property
    def passed(self) -> bool:
        return not self.reasons


class SqlEnrollments:
    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def record(self, check: EnrollmentCheck) -> None:
        values: dict[str, object] = {
            "meeting_series_id": check.meeting_series_id,
            "settings_sha256": check.settings_sha256,
            "passed": check.passed,
            "reasons": list(check.reasons),
            "checked_at": check.checked_at,
        }
        with self._engine.begin() as link:
            link.execute(
                _checks.insert().values(principal_bound_values(values, _checks, self._context))
            )

    def last(self) -> Mapping[str, EnrollmentCheck]:
        """The last check of each series."""
        columns = (
            _checks.c.meeting_series_id,
            _checks.c.settings_sha256,
            _checks.c.reasons,
            _checks.c.checked_at,
        )
        with self._engine.connect() as link:
            rows = link.execute(
                principal_scoped(
                    select(*columns).distinct(_checks.c.meeting_series_id), _checks, self._context
                ).order_by(_checks.c.meeting_series_id, _checks.c.check_no.desc())
            ).all()
        return {
            row.meeting_series_id: EnrollmentCheck(
                row.meeting_series_id, row.settings_sha256, tuple(row.reasons), row.checked_at
            )
            for row in rows
        }

    def begun(self, since: datetime) -> frozenset[str]:
        """The Meetings from then on that a worker took, or that have an edition."""
        taken = (
            principal_scoped(select(_jobs.c.job_id), _jobs, self._context)
            .where(
                _jobs.c.meeting_id == _meetings.c.meeting_id,
                _jobs.c.provenance == "dispatch",
                _jobs.c.body["attempt"].as_integer() > 0,
            )
            .exists()
        )
        made = (
            principal_scoped(select(_editions.c.edition_id), _editions, self._context)
            .where(_editions.c.meeting_id == _meetings.c.meeting_id)
            .exists()
        )
        statement = principal_scoped(
            select(_meetings.c.meeting_id), _meetings, self._context
        ).where(_meetings.c.start_at > since, or_(taken, made))
        with self._engine.connect() as link:
            return frozenset(link.scalars(statement))

    def owned(
        self, named: Collection[str] | None, settings_sha256: str, since: datetime, now: datetime
    ) -> frozenset[str]:
        """Of the series that the setting names (`None`: of all), those whose last check passed
        as things are, and no longer ago than `since`."""
        if named is not None and not named:
            return frozenset()
        return frozenset(
            series
            for series, check in self.last().items()
            if (named is None or series in named)
            and check.passed
            and check.settings_sha256 == settings_sha256
            and since <= check.checked_at <= now
        )


class SqlUploadAttempts:
    """`AttemptMirror`: a path has one row, and with it one upload."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine, self._context = engine, capture_context(principal_id)

    def begin(self, attempt: Any) -> None:  # noqa: ANN401 - `edition_rmapi.Attempt`
        values: dict[str, object] = {
            "path_sha256": _path(attempt.path),
            "edition_id": attempt.edition,
            "document_id": attempt.document_id,
            "pdf_sha256": attempt.pdf_sha256,
        }
        try:
            with self._engine.begin() as link:
                made = link.execute(
                    pg_insert(_uploads)
                    .values(principal_bound_values(values, _uploads, self._context))
                    .on_conflict_do_nothing()
                    .returning(_uploads.c.path_sha256)
                ).first()
        except SQLAlchemyError:
            raise OSError("the attempt was not stored") from None
        if made is None:
            raise FileExistsError

    def acknowledge(self, attempt: Any) -> None:  # noqa: ANN401
        self._change(
            _uploads.update()
            .where(
                partition_criterion(_uploads, self._context),
                _uploads.c.path_sha256 == _path(attempt.path),
                _uploads.c.document_id == attempt.document_id,
            )
            .values(acknowledged=True)
        )

    def forget(self, path: str) -> None:
        self._change(
            _uploads.delete().where(
                partition_criterion(_uploads, self._context),
                _uploads.c.path_sha256 == _path(path),
            )
        )

    def _change(self, statement: Any) -> None:  # noqa: ANN401
        try:
            with self._engine.begin() as link:
                link.execute(statement)
        except SQLAlchemyError:
            raise OSError("the attempt was not changed") from None


def _path(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()
