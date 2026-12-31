"""Whether the owner's calendar was synced this night: the last record that the sync left.

The rules are `domain/reports/daily_calendar_sync.py`. The time that counts is the file's change
time on My PA's own storage. No client can choose it; renaming a file moves it to that moment, so
the record's own times must be of this night as well. Nothing is written.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time

from my_pa.application.daily_open_work import Folder
from my_pa.contracts.ports import FileWorkspaceEntry, FileWorkspaceStore
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.reports.daily_brief import ZONE
from my_pa.domain.reports.daily_calendar_sync import (
    ENDING,
    MOST_BYTES,
    judge,
    nothing_received,
    record_names,
)
from my_pa.domain.reports.daily_start import SourceState

__all__ = ["CalendarSyncs"]


class CalendarSyncs:
    def __init__(self, *, stores: Callable[[str], FileWorkspaceStore], folder: Folder) -> None:
        self._stores = stores
        self._folder = folder

    def __call__(self, day: date, now: datetime) -> SourceState:
        """The last record received this night decides: an earlier good one does not hide that
        a later run broke off. A folder that cannot be read raises."""
        store = self._stores(self._folder.workspace_id)
        midnight = datetime.combine(day, time(0), tzinfo=ZONE)
        tonight = [one for one in self._records(store, day) if _received(one) >= midnight]
        if not tonight:
            return nothing_received(now)
        last = max(tonight, key=lambda one: (one.ctime_ns, one.name))
        return judge(_bytes(store, last), received=_received(last), day=day, now=now)

    def _records(self, store: FileWorkspaceStore, day: date) -> list[FileWorkspaceEntry]:
        begin, found = record_names(day), []
        after: str | None = begin
        while after is not None:
            try:
                page = store.list_directory(self._folder.path, after=after)
            except FilesRefusal as refusal:
                if refusal.reason is FilesReason.NOT_FOUND:
                    return []  # no sync has ever left a record
                raise
            # In the order of their names: another beginning ends the day's.
            mine = [one for one in page.entries if one.name.startswith(begin)]
            found += [
                one for one in mine if one.kind is EntryKind.FILE and one.name.endswith(ENDING)
            ]
            after = page.next_after if len(mine) == len(page.entries) else None
        return found


def _received(entry: FileWorkspaceEntry) -> datetime:
    return datetime.fromtimestamp(entry.ctime_ns / 1e9, UTC)


def _bytes(store: FileWorkspaceStore, entry: FileWorkspaceEntry) -> bytes:
    """The record, or nothing of a file that is too large to be one."""
    if entry.size is None or entry.size > MOST_BYTES:
        return b""
    reader = store.open_download(entry.path, expected_version=entry.version)
    try:
        return b"".join(reader.read_range(0, entry.size))
    finally:
        reader.close()
