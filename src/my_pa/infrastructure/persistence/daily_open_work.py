"""What My PA has not finished yet, counted for the start of the daily briefing.

`application.daily_start.OpenWork` over PostgreSQL. It only reads, and it answers with counts,
file digests and folder names: no title, no text, no address.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import ColumnElement, Engine, and_, func, select

from my_pa.domain.meeting.model import MeetingHistoryAction
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
)
from my_pa.infrastructure.persistence.tables import (
    JobState,
    capture_jobs,
    communication_mailbox_items,
    communication_messages,
    file_publications,
    file_workspace_transfers,
    ingest_runs,
    ingest_snapshots,
    ingest_sources,
    jobs,
    meeting_history,
    meeting_notebook_reads,
    meeting_transcripts,
    schedule_jobs,
)

__all__ = ["SqlOpenWork"]

#: An upload without an end in this time was abandoned, not slow.
_ALIVE: Final = timedelta(hours=1)
_JOBS: Final = (jobs, capture_jobs, schedule_jobs)


class SqlOpenWork:
    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine = engine.execution_options(postgresql_readonly=True)
        self._context = capture_context(principal_id)

    def _count(self, *where: ColumnElement[bool]) -> int:
        with self._engine.connect() as connection:
            return int(connection.execute(select(func.count()).where(*where)).scalar_one())

    def uploads(self, now: datetime) -> int:
        """Files that a client is still sending or that My PA is still putting in place."""
        single, many = file_workspace_transfers, file_publications
        return self._count(
            partition_criterion(single, self._context),
            single.c.kind == "upload",
            single.c.state == "open",
            single.c.expires_at > now,
            single.c.created_at > now - _ALIVE,
        ) + self._count(
            partition_criterion(many, self._context),
            # One that awaits a person's approval is not on its way.
            many.c.state.in_(("OPEN", "SEALED", "APPLYING")),
            many.c.touched_at > now - _ALIVE,
        )

    def looks(self, since: datetime) -> int:
        """Looks for new files, of the sources switched on, that began from `since` on, have not
        ended and were followed by none that has. One that hangs is not forgotten."""
        runs = ingest_runs
        mine = partition_criterion(runs, self._context)
        ended = (
            select(runs.c.ingest_source_id, func.max(runs.c.started_at))
            .where(mine, runs.c.finished_at.is_not(None))
            .group_by(runs.c.ingest_source_id)
        )
        begun = select(runs.c.ingest_source_id, runs.c.started_at).where(
            mine,
            partition_criterion(ingest_sources, self._context),
            ingest_sources.c.ingest_source_id == runs.c.ingest_source_id,
            ingest_sources.c.enabled,
            runs.c.finished_at.is_(None),
            runs.c.started_at >= since,
        )
        with self._engine.connect() as connection:
            last = {row[0]: row[1] for row in connection.execute(ended)}
            return sum(
                source not in last or last[source] < at for source, at in connection.execute(begun)
            )

    def work(self, since: datetime) -> tuple[int, int]:
        """Jobs that wait or run: those made from `since` on, and the older ones."""
        new = old = 0
        for table in _JOBS:
            left = and_(
                partition_criterion(table, self._context),
                table.c.state.in_((JobState.QUEUED.value, JobState.RUNNING.value)),
            )
            new += self._count(left, table.c.created_at >= since)
            old += self._count(left, table.c.created_at < since)
        return new, old

    def last_meeting_entry(self) -> datetime | None:
        """When the last new Meeting was entered.

        Never a change of one: a prep, a note and an attachment are updates too, and the history
        does not say what an update changed. So this is rather too old than too new.
        """
        table = meeting_history
        with self._engine.connect() as connection:
            last: datetime | None = connection.execute(
                select(func.max(table.c.occurred_at)).where(
                    partition_criterion(table, self._context),
                    table.c.action == MeetingHistoryAction.CREATE.value,
                )
            ).scalar_one()
        return last

    def unread_ink(self, since: datetime, kinds: Collection[str]) -> tuple[int, int]:
        """Notebooks whose new handwriting was fetched and that nobody has read yet."""
        table = meeting_notebook_reads
        left = and_(
            partition_criterion(table, self._context),
            table.c.status == "pending",
            table.c.source_kind.in_(sorted(kinds)),
        )
        return (
            self._count(left, table.c.created_at >= since),
            self._count(left, table.c.created_at < since),
        )

    def attached(self, digests: Collection[str]) -> frozenset[str]:
        """Those of these transcript files that some Meeting already holds."""
        table = meeting_transcripts
        with self._engine.connect() as connection:
            found = connection.execute(
                select(table.c.sha256).where(
                    partition_criterion(table, self._context),
                    table.c.sha256.in_(sorted(digests)),
                )
            )
            return frozenset(found.scalars())

    def mail_with_files(self, since: datetime) -> tuple[tuple[str, ...], ...]:
        """For each message that came in from `since` on and has attachments: the names that
        its attachment folder may have."""
        messages, items, seen = (
            communication_messages,
            communication_mailbox_items,
            ingest_snapshots,
        )
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(messages.c.message_id, items.c.provider_id)
                .select_from(messages)
                .join(
                    seen,
                    and_(
                        partition_criterion(seen, self._context),
                        seen.c.snapshot_id == messages.c.first_snapshot_id,
                    ),
                )
                .join(
                    items,
                    and_(
                        partition_criterion(items, self._context),
                        items.c.message_id == messages.c.message_id,
                    ),
                )
                .where(
                    partition_criterion(messages, self._context),
                    messages.c.has_attachments.is_(True),
                    seen.c.first_seen_at >= since,
                )
                .order_by(messages.c.message_id, items.c.provider_id)
            )
            named: dict[str, list[str]] = {}
            for message, provider in rows:
                named.setdefault(message, []).append(provider)
        return tuple(tuple(one) for one in named.values())
