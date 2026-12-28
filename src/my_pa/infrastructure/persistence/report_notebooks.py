"""The daily report notebook ledger, behind `ReportNotebookRepository`.

The one table is `report_notebook_deliveries`, a row for an operating day. Every write but
the first insert locks that row (`FOR UPDATE`) and decides from what it reads, so two
workers can never both hold a day, and a worker whose claim is over writes nothing.

**The partition is reached through the guard**: every SELECT and UPDATE composes `_mine`
over `partition_criterion`, the INSERT `_bound` over `principal_bound_values`.
"""

from __future__ import annotations

from dataclasses import asdict, fields
from datetime import date, datetime
from typing import Final

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, RowMapping

from my_pa.contracts.ports import (
    RemoteDocument,
    ReportNotebookBinding,
    ReportNotebookRecord,
    ReportNotebookRepository,
    ReportNotebookStatus,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.tables import report_notebook_deliveries

__all__ = ["SqlReportNotebookRepository"]

deliveries = report_notebook_deliveries
_BINDING: Final = tuple(field.name for field in fields(ReportNotebookBinding))


def _mine(principal_id: str, day: date | None = None) -> ColumnElement[bool]:
    mine = partition_criterion(deliveries, capture_context(principal_id))
    return mine if day is None else mine & (deliveries.c.operating_date == day)


def _bound(principal_id: str, values: dict[str, object]) -> dict[str, object]:
    return principal_bound_values(values, deliveries, capture_context(principal_id))


def _record(row: RowMapping) -> ReportNotebookRecord:
    bound = row["report_id"] is not None
    return ReportNotebookRecord(
        operating_date=row["operating_date"],
        status=ReportNotebookStatus(row["status"]),
        reason_code=row["reason_code"],
        binding=ReportNotebookBinding(**{name: row[name] for name in _BINDING}) if bound else None,
        fence=row["fence"],
        attempts=row["attempts"],
        check_after=row["check_after"],
        remote_id=row["remote_id"],
        remote_modified_client=row["remote_modified_client"],
        delivered_at=row["delivered_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class SqlReportNotebookRepository(ReportNotebookRepository):
    def __init__(self, connection: Connection) -> None:
        self._connection: Final = connection

    def read(self, principal_id: str, day: date) -> ReportNotebookRecord | None:
        row = self._connection.execute(
            select(deliveries).where(_mine(principal_id, day))
        ).one_or_none()
        return None if row is None else _record(row._mapping)

    def recent(self, principal_id: str, *, limit: int) -> tuple[ReportNotebookRecord, ...]:
        rows = self._connection.execute(
            select(deliveries)
            .where(_mine(principal_id))
            .order_by(deliveries.c.operating_date.desc())
            .limit(limit)
        )
        return tuple(_record(row._mapping) for row in rows)

    def _locked(self, principal_id: str, day: date, at: datetime) -> ReportNotebookRecord:
        """The day's row under its lock, made first when there is none."""
        self._connection.execute(
            pg_insert(deliveries)
            .values(
                _bound(
                    principal_id,
                    {
                        "operating_date": day,
                        "status": ReportNotebookStatus.HELD.value,
                        "reason_code": "not_looked_at",
                        "fence": 0,
                        "attempts": 0,
                        "check_after": at,
                        "created_at": at,
                        "updated_at": at,
                    },
                )
            )
            .on_conflict_do_nothing()
        )
        row = self._connection.execute(
            select(deliveries).where(_mine(principal_id, day)).with_for_update()
        ).one()
        return _record(row._mapping)

    def _write(self, principal_id: str, day: date, at: datetime, **values: object) -> None:
        self._connection.execute(
            update(deliveries).where(_mine(principal_id, day)).values(updated_at=at, **values)
        )

    def hold(
        self, principal_id: str, day: date, reason: str, *, at: datetime, check_after: datetime
    ) -> bool:
        row = self._locked(principal_id, day, at)
        live = row.status is ReportNotebookStatus.CLAIMED and row.check_after > at
        if live or row.attempts > 0 or row.status is ReportNotebookStatus.DELIVERED:
            return False
        self._write(
            principal_id,
            day,
            at,
            status=ReportNotebookStatus.HELD.value,
            reason_code=reason,
            check_after=check_after,
        )
        return True

    def claim(
        self,
        principal_id: str,
        binding: ReportNotebookBinding,
        *,
        at: datetime,
        until: datetime,
    ) -> int | None:
        day = binding.operating_date
        row = self._locked(principal_id, day, at)
        if row.status is ReportNotebookStatus.DELIVERED:
            return None
        if row.status is not ReportNotebookStatus.HELD and row.check_after > at:
            return None
        if row.attempts > 0 and row.binding != binding:  # another version may have arrived
            return None
        fence = row.fence + 1
        self._write(
            principal_id,
            day,
            at,
            status=ReportNotebookStatus.CLAIMED.value,
            reason_code="claimed",
            fence=fence,
            check_after=until,
            **asdict(binding),
        )
        return fence

    def _in_hand(
        self, principal_id: str, day: date, fence: int, status: ReportNotebookStatus, at: datetime
    ) -> ReportNotebookRecord | None:
        row = self._locked(principal_id, day, at)
        return row if row.fence == fence and row.status is status else None

    def _begun(
        self, principal_id: str, day: date, fence: int, at: datetime
    ) -> ReportNotebookRecord | None:
        """The upload that began under `fence`, also when a retry was claimed and then lost."""
        row = self._locked(principal_id, day, at)
        lost = row.status is ReportNotebookStatus.CLAIMED and row.check_after <= at
        began = row.status is ReportNotebookStatus.UPLOADING or (lost and row.attempts > 0)
        return row if row.fence == fence and began else None

    def begin_upload(self, principal_id: str, day: date, fence: int, *, at: datetime) -> bool:
        row = self._in_hand(principal_id, day, fence, ReportNotebookStatus.CLAIMED, at)
        if row is None or row.check_after <= at:
            return False
        self._write(
            principal_id,
            day,
            at,
            status=ReportNotebookStatus.UPLOADING.value,
            reason_code="uploading",
            attempts=row.attempts + 1,
        )
        return True

    def unconfirmed(
        self,
        principal_id: str,
        day: date,
        fence: int,
        reason: str,
        *,
        at: datetime,
        check_after: datetime,
    ) -> bool:
        if self._begun(principal_id, day, fence, at) is None:
            return False
        self._write(
            principal_id,
            day,
            at,
            status=ReportNotebookStatus.UPLOADING.value,
            reason_code=reason,
            check_after=check_after,
        )
        return True

    def delivered(
        self, principal_id: str, day: date, fence: int, document: RemoteDocument, *, at: datetime
    ) -> bool:
        if self._begun(principal_id, day, fence, at) is None:
            return False
        self._write(
            principal_id,
            day,
            at,
            status=ReportNotebookStatus.DELIVERED.value,
            reason_code=None,
            remote_id=document.document_id,
            remote_modified_client=document.modified_client,
            delivered_at=at,
        )
        return True
