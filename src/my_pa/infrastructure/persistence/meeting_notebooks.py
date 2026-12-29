"""The meeting notebook reads and ledger, behind `MeetingNotebookRepository` (WP-RMNB).

Reads `meetings`, `meeting_attendees` (active rows) and `meeting_prep_versions`
(the head: the highest version number) with the brief digest of its `prep_runs` row,
and reads and writes
`meeting_notebook_deliveries`, the one table this plane owns. The owner's
addresses come from `SqlCommunicationsRepository.context_self_addresses`
(`self_from_sent_lane_v3`, WP-SELFADDR) on the same connection, so "self" is the
one definition the Meeting context already uses.

**The partition is reached through the guard**, in the `meetings.py` shape:
every SELECT and UPDATE composes `_mine` over `partition_criterion`, every
INSERT composes `_bound` over `principal_bound_values`, and the correlated join
between a ledger row and its Meeting composes `matching_partition_criterion`. No
hand-written partition comparison.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Final

from sqlalchemy import ColumnElement, Table, and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, RowMapping

from my_pa.contracts.ports import (
    MeetingNotebookRepository,
    NotebookDeliveryEntry,
    NotebookDeliveryKind,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
    NotebookMeetingInput,
)
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook_edition import EditionState
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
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
    meeting_prep_versions,
    meetings,
    prep_runs,
)

__all__ = ["MAX_SELF_ADDRESSES", "SqlMeetingNotebookRepository", "notebook_sending_key"]

#: The owner-address cap, the Meeting context's own (`MAX_SELF_ADDRESSES`, 50).
MAX_SELF_ADDRESSES: Final = 50

deliveries = meeting_notebook_deliveries
editions = meeting_notebook_editions


def notebook_sending_key(principal_id: str, meeting_id: str) -> int:
    """The advisory lock under which either step says that it is about to send a notebook."""
    name = f"my-pa-notebook-sending:{principal_id}:{meeting_id}".encode()
    return int.from_bytes(hashlib.sha256(name).digest()[:8], "big", signed=True)


_NO_PREP: Final = (0, None, None)


def _mine(table: Table, principal_id: str) -> ColumnElement[bool]:
    return partition_criterion(table, capture_context(principal_id))


def _bound(table: Table, principal_id: str, values: dict[str, object]) -> dict[str, object]:
    return principal_bound_values(values, table, capture_context(principal_id))


def _record(row: RowMapping) -> NotebookDeliveryRecord:
    return NotebookDeliveryRecord(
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


class SqlMeetingNotebookRepository(MeetingNotebookRepository):
    """`MeetingNotebookRepository` over the unit of work's connection; it never commits."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- the Meeting inputs -----------------------------------------------------------

    def _inputs(
        self, principal_id: str, where: Sequence[ColumnElement[bool]], limit: int
    ) -> tuple[NotebookMeetingInput, ...]:
        context = capture_context(principal_id)
        core = self._connection.execute(
            principal_scoped(
                select(
                    meetings.c.meeting_id,
                    meetings.c.meeting_series_id,
                    meetings.c.title,
                    meetings.c.start_at,
                    meetings.c.end_at,
                    meetings.c.timezone_name,
                ),
                meetings,
                context,
            )
            .where(*where)
            .order_by(meetings.c.start_at, meetings.c.meeting_id)
            .limit(limit)
        ).all()
        if not core:
            return ()
        ids = [row.meeting_id for row in core]
        emails: dict[str, list[str | None]] = defaultdict(list)
        for row in self._connection.execute(
            principal_scoped(
                select(meeting_attendees.c.meeting_id, meeting_attendees.c.email_normalized),
                meeting_attendees,
                context,
            )
            .where(
                meeting_attendees.c.meeting_id.in_(ids),
                meeting_attendees.c.removed_at.is_(None),
                # A declined attendee is not someone the notebook is for (review nit).
                meeting_attendees.c.response_status != "declined",
            )
            .order_by(meeting_attendees.c.meeting_id, meeting_attendees.c.attendee_id)
        ):
            emails[row.meeting_id].append(row.email_normalized)
        heads = (
            principal_scoped(
                select(
                    meeting_prep_versions.c.meeting_id,
                    meeting_prep_versions.c.version_number,
                    meeting_prep_versions.c.content_markdown,
                    meeting_prep_versions.c.prep_version_id,
                )
                .distinct(meeting_prep_versions.c.meeting_id)
                .order_by(
                    meeting_prep_versions.c.meeting_id,
                    meeting_prep_versions.c.version_number.desc(),
                ),
                meeting_prep_versions,
                context,
            )
        ).where(meeting_prep_versions.c.meeting_id.in_(ids))
        preps = {
            row.meeting_id: (row.version_number, row.content_markdown, row.prep_version_id)
            for row in self._connection.execute(heads)
        }
        # The digest a prep run kept of the brief it sent, by the prep version it wrote.
        briefs = {
            row.prep_version_id: row.brief_sha256
            for row in self._connection.execute(
                principal_scoped(
                    select(prep_runs.c.prep_version_id, prep_runs.c.brief_sha256),
                    prep_runs,
                    context,
                ).where(
                    prep_runs.c.meeting_id.in_(ids),
                    prep_runs.c.prep_version_id.in_([prep[2] for prep in preps.values()]),
                    prep_runs.c.brief_sha256.is_not(None),
                )
            )
        }
        return tuple(
            NotebookMeetingInput(
                meeting_id=row.meeting_id,
                meeting_series_id=row.meeting_series_id,
                title=row.title,
                start_at=row.start_at,
                end_at=row.end_at,
                timezone_name=row.timezone_name,
                attendee_emails=tuple(emails.get(row.meeting_id, ())),
                prep_version_number=preps.get(row.meeting_id, _NO_PREP)[0],
                prep_markdown=preps.get(row.meeting_id, _NO_PREP)[1],
                prep_brief_sha256=briefs.get(preps.get(row.meeting_id, _NO_PREP)[2]),
            )
            for row in core
        )

    def due_meetings(
        self, principal_id: str, *, after: datetime, until: datetime, limit: int
    ) -> tuple[NotebookMeetingInput, ...]:
        return self._inputs(
            principal_id,
            (
                meetings.c.status != MeetingStatus.CANCELLED.value,
                meetings.c.start_at > after,
                meetings.c.start_at <= until,
            ),
            limit,
        )

    def meeting_input(self, principal_id: str, meeting_id: str) -> NotebookMeetingInput | None:
        found = self._inputs(principal_id, (meetings.c.meeting_id == meeting_id,), 1)
        return found[0] if found else None

    def self_addresses(self, principal_id: str) -> tuple[str, ...]:
        owner = SqlCommunicationsRepository(self._connection).context_self_addresses(
            principal_id, limit=MAX_SELF_ADDRESSES
        )
        return owner.addresses

    # --- the ledger ---------------------------------------------------------------

    def read_delivery(
        self,
        principal_id: str,
        meeting_id: str,
        prep_version_number: int,
        kind: NotebookDeliveryKind,
    ) -> NotebookDeliveryRecord | None:
        row = (
            self._connection.execute(
                select(deliveries).where(
                    _mine(deliveries, principal_id),
                    deliveries.c.meeting_id == meeting_id,
                    deliveries.c.prep_version_number == prep_version_number,
                    deliveries.c.kind == kind.value,
                )
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _record(row)

    def latest_delivery(
        self, principal_id: str, meeting_id: str, kind: NotebookDeliveryKind
    ) -> NotebookDeliveryRecord | None:
        row = (
            self._connection.execute(
                select(deliveries)
                .where(
                    _mine(deliveries, principal_id),
                    deliveries.c.meeting_id == meeting_id,
                    deliveries.c.kind == kind.value,
                )
                .order_by(deliveries.c.prep_version_number.desc())
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _record(row)

    def standup_deliveries(
        self, principal_id: str, meeting_id: str
    ) -> tuple[NotebookDeliveryRecord, ...]:
        rows = (
            self._connection.execute(
                select(deliveries)
                .where(
                    _mine(deliveries, principal_id),
                    deliveries.c.meeting_id == meeting_id,
                    deliveries.c.kind != NotebookDeliveryKind.REGULAR.value,
                )
                .order_by(deliveries.c.prep_version_number.desc(), deliveries.c.kind)
            )
            .mappings()
            .all()
        )
        return tuple(_record(row) for row in rows)

    def ordinary_deliveries(
        self, principal_id: str, meeting_id: str
    ) -> tuple[NotebookDeliveryRecord, ...]:
        rows = (
            self._connection.execute(
                select(deliveries)
                .where(
                    _mine(deliveries, principal_id),
                    deliveries.c.meeting_id == meeting_id,
                    deliveries.c.kind == NotebookDeliveryKind.REGULAR.value,
                )
                .order_by(deliveries.c.prep_version_number.desc())
            )
            .mappings()
            .all()
        )
        return tuple(_record(row) for row in rows)

    def last_upload(
        self, principal_id: str, meeting_id: str, remote_path: str
    ) -> NotebookDeliveryRecord | None:
        row = (
            self._connection.execute(
                select(deliveries)
                .where(
                    _mine(deliveries, principal_id),
                    deliveries.c.meeting_id == meeting_id,
                    deliveries.c.remote_path == remote_path,
                    deliveries.c.remote_id.is_not(None),
                )
                .order_by(deliveries.c.updated_at.desc(), deliveries.c.prep_version_number.desc())
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _record(row)

    def claimed_by_an_edition(self, principal_id: str, meeting_id: str) -> bool:
        self._connection.execute(
            select(func.pg_advisory_xact_lock(notebook_sending_key(principal_id, meeting_id)))
        )
        sent = [state.value for state in EditionState if state.possibly_sent]
        statement = (
            select(editions.c.edition_id)
            .where(
                _mine(editions, principal_id),
                editions.c.meeting_id == meeting_id,
                editions.c.state.in_(sent),
            )
            .limit(1)
        )
        return self._connection.execute(statement).first() is not None

    def save_delivery(self, principal_id: str, record: NotebookDeliveryRecord) -> None:
        values: dict[str, object] = {
            "meeting_id": record.meeting_id,
            "prep_version_number": record.prep_version_number,
            "kind": record.kind.value,
            "status": record.status.value,
            "reason_code": record.reason_code,
            "pdf_sha256": record.pdf_sha256,
            "page_count": record.page_count,
            "remote_path": record.remote_path,
            "attempts": record.attempts,
            "next_attempt_at": record.next_attempt_at,
            "delivered_at": record.delivered_at,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "input_sha256": record.input_sha256,
            "remote_id": record.remote_id,
            "remote_version": record.remote_version,
            "remote_modified_client": record.remote_modified_client,
        }
        statement = pg_insert(deliveries).values(**_bound(deliveries, principal_id, values))
        replaced = {
            name: statement.excluded[name]
            for name in (
                "status",
                "reason_code",
                "pdf_sha256",
                "page_count",
                "remote_path",
                "attempts",
                "next_attempt_at",
                "delivered_at",
                "updated_at",
                "input_sha256",
                "remote_id",
                "remote_version",
                "remote_modified_client",
            )
        }
        self._connection.execute(
            statement.on_conflict_do_update(
                constraint="meeting_notebook_deliveries_pkey",
                set_=replaced,
                where=_mine(deliveries, principal_id),
            )
        )

    def list_deliveries(
        self, principal_id: str, *, since: datetime, until: datetime, limit: int
    ) -> tuple[NotebookDeliveryEntry, ...]:
        rows = (
            self._connection.execute(
                select(deliveries, meetings.c.start_at.label("meeting_start_at"))
                .select_from(
                    deliveries.join(
                        meetings,
                        and_(
                            matching_partition_criterion(meetings, deliveries),
                            meetings.c.meeting_id == deliveries.c.meeting_id,
                        ),
                    )
                )
                .where(
                    _mine(deliveries, principal_id),
                    meetings.c.start_at >= since,
                    meetings.c.start_at < until,
                )
                .order_by(
                    meetings.c.start_at,
                    deliveries.c.meeting_id,
                    deliveries.c.kind,
                    deliveries.c.prep_version_number,
                )
                .limit(limit)
            )
            .mappings()
            .all()
        )
        return tuple(
            NotebookDeliveryEntry(record=_record(row), start_at=row["meeting_start_at"])
            for row in rows
        )
