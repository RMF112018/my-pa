"""The notebook reads, their pages and transcriptions (WP-RMNT-1), on one connection.

Reads `meeting_notebook_deliveries` and `meetings` (the delivered notebooks of
Meetings that ended inside the pull window) and reads and writes
`meeting_notebook_reads`, `meeting_notebook_read_pages` and
`meeting_notebook_transcriptions`, the three tables this plane owns. It never
commits: the caller's `engine.begin()` is the transaction.

**The partition is reached through the guard**, in the `meeting_notebooks.py`
shape: every SELECT and UPDATE composes `_mine` over `partition_criterion`,
every INSERT `_bound` over `principal_bound_values`, and each join
`matching_partition_criterion`. No hand-written partition comparison.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Table, and_, func, select, update
from sqlalchemy.engine import Connection, RowMapping

from my_pa.domain.meeting.notebook_reads import (
    DueNotebook,
    NotebookReadPage,
    NotebookReadRecord,
    NotebookReadStatus,
    NotebookTranscriptionRecord,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.tables import (
    meeting_notebook_deliveries,
    meeting_notebook_read_pages,
    meeting_notebook_reads,
    meeting_notebook_transcriptions,
    meetings,
)

__all__ = ["SqlNotebookReadStore"]

reads = meeting_notebook_reads
pages = meeting_notebook_read_pages
transcriptions = meeting_notebook_transcriptions
deliveries = meeting_notebook_deliveries


def _mine(table: Table, principal_id: str) -> ColumnElement[bool]:
    return partition_criterion(table, capture_context(principal_id))


def _bound(table: Table, principal_id: str, values: dict[str, object]) -> dict[str, object]:
    return principal_bound_values(values, table, capture_context(principal_id))


def _read(row: RowMapping) -> NotebookReadRecord:
    return NotebookReadRecord(
        read_id=row["read_id"],
        meeting_id=row["meeting_id"],
        remote_path=row["remote_path"],
        notebook_name=row["notebook_name"],
        version=row["version"],
        status=NotebookReadStatus(row["status"]),
        reason_code=row["reason_code"],
        ink_set_sha256=row["ink_set_sha256"],
        ink_pages=tuple(row["ink_pages"]),
        page_count=row["page_count"],
        document_id=row["document_id"],
        remote_modified_client=row["remote_modified_client"],
        annotations_sha256=row["annotations_sha256"],
        nas_folder=row["nas_folder"],
        exported_transcription_id=row["exported_transcription_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        meeting_title=row.get("meeting_title"),
        meeting_start_at=row.get("meeting_start_at"),
        nas_refusal=row["nas_refusal"],
        export_attempted_at=row["export_attempted_at"],
    )


def _transcription(row: RowMapping) -> NotebookTranscriptionRecord:
    return NotebookTranscriptionRecord(
        transcription_id=row["transcription_id"],
        read_id=row["read_id"],
        version=row["version"],
        ink_set_sha256=row["ink_set_sha256"],
        client_id=row["client_id"],
        document=row["document"],
        document_sha256=row["document_sha256"],
        entry_count=row["entry_count"],
        created_at=row["created_at"],
    )


class SqlNotebookReadStore:
    """The store the pull step and the `notebooks.transcription.*` names use (module docstring)."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # ---- the pull step ---------------------------------------------------------------

    def due_notebooks(
        self, principal_id: str, *, ended_after: datetime, ended_before: datetime, limit: int
    ) -> tuple[DueNotebook, ...]:
        """Delivered notebooks of Meetings that ended in `[ended_after, ended_before]`.

        One entry per (Meeting, cloud path): a notebook replaced in place under
        the same path is one notebook.
        """
        rows = self._connection.execute(
            select(
                deliveries.c.meeting_id,
                deliveries.c.remote_path,
                func.max(meetings.c.title).label("title"),
                func.max(meetings.c.start_at).label("start_at"),
                func.max(meetings.c.end_at).label("end_at"),
                func.max(meetings.c.timezone_name).label("timezone_name"),
            )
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
                deliveries.c.status == "delivered",
                deliveries.c.remote_path.is_not(None),
                meetings.c.end_at >= ended_after,
                meetings.c.end_at <= ended_before,
            )
            .group_by(deliveries.c.meeting_id, deliveries.c.remote_path)
            .order_by(func.max(meetings.c.end_at).desc(), deliveries.c.remote_path)
            .limit(limit)
        ).mappings()
        return tuple(
            DueNotebook(
                meeting_id=row["meeting_id"],
                remote_path=row["remote_path"],
                title=row["title"],
                start_at=row["start_at"],
                end_at=row["end_at"],
                timezone_name=row["timezone_name"],
            )
            for row in rows
        )

    def meeting(self, principal_id: str, meeting_id: str) -> DueNotebook | None:
        """One Meeting of the Principal as a notebook to pull (no path yet)."""
        row = (
            self._connection.execute(
                select(
                    meetings.c.meeting_id,
                    meetings.c.title,
                    meetings.c.start_at,
                    meetings.c.end_at,
                    meetings.c.timezone_name,
                ).where(_mine(meetings, principal_id), meetings.c.meeting_id == meeting_id)
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return DueNotebook(
            meeting_id=row["meeting_id"],
            remote_path="",
            title=row["title"],
            start_at=row["start_at"],
            end_at=row["end_at"],
            timezone_name=row["timezone_name"],
        )

    def current_read(self, principal_id: str, remote_path: str) -> NotebookReadRecord | None:
        """The one non-stale read of a notebook, if any."""
        row = (
            self._connection.execute(
                select(reads).where(
                    _mine(reads, principal_id),
                    reads.c.remote_path == remote_path,
                    reads.c.status != NotebookReadStatus.STALE.value,
                )
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _read(row)

    def latest_version(self, principal_id: str, remote_path: str) -> int:
        found = self._connection.execute(
            select(func.max(reads.c.version)).where(
                _mine(reads, principal_id), reads.c.remote_path == remote_path
            )
        ).scalar_one()
        return int(found or 0)

    def insert_read(
        self,
        principal_id: str,
        record: NotebookReadRecord,
        read_pages: Sequence[NotebookReadPage],
    ) -> None:
        """Mark the current read of the same notebook stale, then insert `record` and its pages."""
        self._connection.execute(
            update(reads)
            .where(
                _mine(reads, principal_id),
                reads.c.remote_path == record.remote_path,
                reads.c.status != NotebookReadStatus.STALE.value,
            )
            .values(status=NotebookReadStatus.STALE.value, updated_at=record.created_at)
        )
        values: dict[str, object] = {
            "read_id": record.read_id,
            "meeting_id": record.meeting_id,
            "remote_path": record.remote_path,
            "notebook_name": record.notebook_name,
            "version": record.version,
            "status": record.status.value,
            "reason_code": record.reason_code,
            "ink_set_sha256": record.ink_set_sha256,
            "ink_pages": list(record.ink_pages),
            "page_count": record.page_count,
            "document_id": record.document_id,
            "remote_modified_client": record.remote_modified_client,
            "annotations_sha256": record.annotations_sha256,
            "nas_folder": record.nas_folder,
            "exported_transcription_id": None,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }
        self._connection.execute(reads.insert().values(**_bound(reads, principal_id, values)))
        for page in read_pages:
            self._connection.execute(
                pages.insert().values(
                    **_bound(
                        pages,
                        principal_id,
                        {
                            "read_id": record.read_id,
                            "page": page.number,
                            "png_bytes": page.png,
                            "png_sha256": page.png_sha256,
                            "byte_length": len(page.png),
                            "width": page.width,
                            "height": page.height,
                            "typed_text": page.typed_text,
                            "heading": page.heading,
                            "created_at": record.created_at,
                        },
                    )
                )
            )

    def _update(self, principal_id: str, read_id: str, values: Mapping[str, Any]) -> None:
        self._connection.execute(
            update(reads)
            .where(_mine(reads, principal_id), reads.c.read_id == read_id)
            .values(**values)
        )

    def touch_remote(
        self,
        principal_id: str,
        read_id: str,
        document_id: str,
        modified_client: str | None,
        at: datetime,
    ) -> None:
        """The cloud document moved (or was replaced) but its ink did not: remember it."""
        self._update(
            principal_id,
            read_id,
            {
                "document_id": document_id,
                "remote_modified_client": modified_client,
                "updated_at": at,
            },
        )

    def record_export_attempt(
        self, principal_id: str, read_id: str, at: datetime, *, refusal: str | None
    ) -> None:
        """The export pass tried this read; a permanent page-copy refusal stops its retries."""
        values: dict[str, object] = {"export_attempted_at": at, "updated_at": at}
        if refusal is not None:
            values["nas_refusal"] = refusal
        self._update(principal_id, read_id, values)

    def transcription_count(self, principal_id: str, read_id: str) -> int:
        return int(
            self._connection.execute(
                select(func.count())
                .select_from(transcriptions)
                .where(_mine(transcriptions, principal_id), transcriptions.c.read_id == read_id)
            ).scalar_one()
        )

    def set_nas_folder(self, principal_id: str, read_id: str, folder: str, at: datetime) -> None:
        self._update(principal_id, read_id, {"nas_folder": folder, "updated_at": at})

    def mark_exported(
        self, principal_id: str, read_id: str, transcription_id: str, at: datetime
    ) -> None:
        self._update(
            principal_id,
            read_id,
            {"exported_transcription_id": transcription_id, "updated_at": at},
        )

    def set_status(
        self,
        principal_id: str,
        read_id: str,
        status: NotebookReadStatus,
        at: datetime,
        *,
        expected: Sequence[NotebookReadStatus],
    ) -> bool:
        """Compare-and-set the status; False when the read is no longer in `expected`."""
        result = self._connection.execute(
            update(reads)
            .where(
                _mine(reads, principal_id),
                reads.c.read_id == read_id,
                reads.c.status.in_([state.value for state in expected]),
            )
            .values(status=status.value, updated_at=at)
        )
        return bool(result.rowcount)

    def unexported(self, principal_id: str, *, limit: int) -> tuple[NotebookReadRecord, ...]:
        """Non-stale reads whose page copy or newest transcription is not on the NAS yet.

        A read whose page copy was refused for good (`nas_refusal`) is due only
        for a transcription. Least recently tried first, so a read that keeps
        failing rotates behind the others instead of holding the head.
        """
        newest = (
            select(transcriptions.c.transcription_id)
            .where(
                matching_partition_criterion(transcriptions, reads),
                transcriptions.c.read_id == reads.c.read_id,
            )
            .order_by(transcriptions.c.created_at.desc(), transcriptions.c.transcription_id)
            .limit(1)
            .scalar_subquery()
        )
        rows = self._connection.execute(
            self._reads_with_meeting()
            .where(
                _mine(reads, principal_id),
                reads.c.status != NotebookReadStatus.STALE.value,
                (reads.c.nas_folder.is_(None) & reads.c.nas_refusal.is_(None))
                | (
                    newest.is_not(None)
                    & (
                        reads.c.exported_transcription_id.is_(None)
                        | (reads.c.exported_transcription_id != newest)
                    )
                ),
            )
            .order_by(
                reads.c.export_attempted_at.asc().nulls_first(),
                reads.c.created_at,
                reads.c.read_id,
            )
            .limit(limit)
        ).mappings()
        return tuple(_read(row) for row in rows)

    # ---- the capabilities ------------------------------------------------------------

    def _reads_with_meeting(self) -> Any:  # noqa: ANN401 - a Select
        return select(
            reads,
            meetings.c.title.label("meeting_title"),
            meetings.c.start_at.label("meeting_start_at"),
        ).select_from(
            reads.join(
                meetings,
                and_(
                    matching_partition_criterion(meetings, reads),
                    meetings.c.meeting_id == reads.c.meeting_id,
                ),
            )
        )

    def pending(
        self, principal_id: str, *, limit: int, after_read_id: str | None
    ) -> tuple[NotebookReadRecord, ...]:
        """Pending reads, oldest first, keyset-paged by read id within creation order."""
        statement = self._reads_with_meeting().where(
            _mine(reads, principal_id), reads.c.status == NotebookReadStatus.PENDING.value
        )
        if after_read_id is not None:
            anchor = (
                select(reads.c.created_at)
                .where(_mine(reads, principal_id), reads.c.read_id == after_read_id)
                .scalar_subquery()
            )
            statement = statement.where(
                (reads.c.created_at > anchor)
                | ((reads.c.created_at == anchor) & (reads.c.read_id > after_read_id))
            )
        rows = self._connection.execute(
            statement.order_by(reads.c.created_at, reads.c.read_id).limit(limit)
        ).mappings()
        return tuple(_read(row) for row in rows)

    def read(self, principal_id: str, read_id: str) -> NotebookReadRecord | None:
        row = (
            self._connection.execute(
                self._reads_with_meeting().where(
                    _mine(reads, principal_id), reads.c.read_id == read_id
                )
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _read(row)

    def read_for_update(self, principal_id: str, read_id: str) -> NotebookReadRecord | None:
        """The read, its row locked until the transaction ends (the submit's guard)."""
        row = (
            self._connection.execute(
                select(reads)
                .where(_mine(reads, principal_id), reads.c.read_id == read_id)
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _read(row)

    def pages(
        self, principal_id: str, read_id: str, numbers: Sequence[int]
    ) -> tuple[NotebookReadPage, ...]:
        rows = self._connection.execute(
            select(pages)
            .where(
                _mine(pages, principal_id),
                pages.c.read_id == read_id,
                pages.c.page.in_(list(numbers)),
            )
            .order_by(pages.c.page)
        ).mappings()
        return tuple(
            NotebookReadPage(
                number=row["page"],
                png=bytes(row["png_bytes"]),
                png_sha256=row["png_sha256"],
                width=row["width"],
                height=row["height"],
                typed_text=row["typed_text"],
                heading=row["heading"],
            )
            for row in rows
        )

    def page_sizes(self, principal_id: str, read_id: str) -> dict[int, int]:
        """Each stored page's PNG size, without loading the bytes."""
        rows = self._connection.execute(
            select(pages.c.page, pages.c.byte_length).where(
                _mine(pages, principal_id), pages.c.read_id == read_id
            )
        )
        return {row.page: row.byte_length for row in rows}

    def transcription_by_digest(
        self, principal_id: str, read_id: str, document_sha256: str
    ) -> NotebookTranscriptionRecord | None:
        row = (
            self._connection.execute(
                select(transcriptions).where(
                    _mine(transcriptions, principal_id),
                    transcriptions.c.read_id == read_id,
                    transcriptions.c.document_sha256 == document_sha256,
                )
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _transcription(row)

    def latest_transcription(
        self, principal_id: str, read_id: str
    ) -> NotebookTranscriptionRecord | None:
        row = (
            self._connection.execute(
                select(transcriptions)
                .where(_mine(transcriptions, principal_id), transcriptions.c.read_id == read_id)
                .order_by(transcriptions.c.created_at.desc(), transcriptions.c.transcription_id)
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else _transcription(row)

    def insert_transcription(
        self, principal_id: str, record: NotebookTranscriptionRecord, schema_version: str
    ) -> None:
        self._connection.execute(
            transcriptions.insert().values(
                **_bound(
                    transcriptions,
                    principal_id,
                    {
                        "transcription_id": record.transcription_id,
                        "read_id": record.read_id,
                        "version": record.version,
                        "ink_set_sha256": record.ink_set_sha256,
                        "client_id": record.client_id,
                        "schema_version": schema_version,
                        "document": dict(record.document),
                        "document_sha256": record.document_sha256,
                        "entry_count": record.entry_count,
                        "created_at": record.created_at,
                    },
                )
            )
        )
