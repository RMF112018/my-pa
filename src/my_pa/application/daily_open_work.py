"""What My PA itself still has to do before the daily briefing may start.

Owner, 2026-12-30: when the briefing starts, nothing should be pending. `DailyStart` asks the
ingestion records whether the sources are current; this asks what has arrived and is not done:
uploads, e-mail attachments, transcripts, handwriting and jobs. Only features that are switched
on are asked. It writes nothing.

What is new since the previous operating day's sync is waited for. Older work that never ended
is stuck: it would hold up every morning alike, so it is counted (`noted`) and not waited for.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from my_pa.application.meeting_transcript_backfill import (
    FOLDER_TIMEZONE,
    TRANSCRIPT_FILE_NAMES,
    folder_date_title,
)
from my_pa.contracts.ports import (
    FileWorkspaceEntry,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
)
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.reports.daily_start import SourceState

__all__ = ["Folder", "OpenWork", "OpenWorkCounts"]

#: A file that changed this recently may still be growing.
_QUIET: Final = timedelta(minutes=10)
_PAGE: Final = 200
#: The most entries of one folder that are looked at.
_MOST: Final = 2_000
_ZONE: Final = ZoneInfo(FOLDER_TIMEZONE)


class OpenWorkCounts(Protocol):
    def uploads(self, now: datetime) -> int: ...
    def looks(self, since: datetime) -> int: ...
    def work(self, since: datetime) -> tuple[int, int]: ...
    def unread_ink(self, since: datetime, kinds: Collection[str]) -> tuple[int, int]: ...
    def attached(self, digests: Collection[str]) -> frozenset[str]: ...
    def mail_with_files(self, since: datetime) -> tuple[tuple[str, ...], ...]: ...


@dataclass(frozen=True, slots=True)
class Folder:
    workspace_id: str
    path: str


class OpenWork:
    def __init__(
        self,
        *,
        counts: OpenWorkCounts,
        stores: Callable[[str], FileWorkspaceStore],
        #: Holds one folder for each message that has attachments; `None`: not asked.
        attachments: Folder | None = None,
        #: Holds one dated folder for each Meeting; `None`: transcripts are not taken in.
        meetings: Folder | None = None,
        #: Whose handwriting is read back: `meeting`, `daily_report`.
        notebooks: Collection[str] = (),
    ) -> None:
        self._counts = counts
        self._stores = stores
        self._attachments = attachments
        self._meetings = meetings
        self._notebooks = frozenset(notebooks)

    def __call__(self, now: datetime, since: datetime) -> tuple[SourceState, ...]:
        """`since` is the previous operating day's sync."""
        asked: dict[str, Callable[[], SourceState]] = {
            "files": lambda: SourceState("files", now, waiting=self._counts.uploads(now)),
            "work": lambda: self._work(now, since),
        }
        if self._notebooks:
            asked["handwriting"] = lambda: self._handwriting(now, since)
        if (mail := self._attachments) is not None:
            asked["attachments"] = lambda: self._mail_files(mail, now, since)
        if (meetings := self._meetings) is not None:
            asked["transcripts"] = lambda: self._transcripts(meetings, now, since)
        return tuple(_or_unknown(family, now, look) for family, look in asked.items())

    def _work(self, now: datetime, since: datetime) -> SourceState:
        new, old = self._counts.work(since)
        return SourceState("work", now, waiting=new + self._counts.looks(since), noted=old)

    def _handwriting(self, now: datetime, since: datetime) -> SourceState:
        new, old = self._counts.unread_ink(since, self._notebooks)
        return SourceState("handwriting", now, waiting=new, noted=old)

    def _mail_files(self, root: Folder, now: datetime, since: datetime) -> SourceState:
        """Attachments that still change. A message without a folder is only counted: My PA
        cannot know whether its sender's side publishes one."""
        waiting = absent = 0
        try:
            store = self._stores(root.workspace_id)
            for names in self._counts.mail_with_files(since):
                there = [
                    one
                    for name in names
                    if (one := _entry(store, f"{root.path}/{name}")) is not None
                    and one.kind is EntryKind.DIRECTORY
                ]
                absent += not there
                waiting += any(
                    now - _changed(each) < _QUIET
                    for one in there
                    for each in (one, *_entries(store, one.path))
                )
        except (FilesRefusal, FileWorkspaceUnavailableError):
            return SourceState("attachments", now, completed=False)
        return SourceState("attachments", now, waiting=waiting, noted=absent)

    def _transcripts(self, root: Folder, now: datetime, since: datetime) -> SourceState:
        """Transcripts that came since then and that no Meeting holds yet."""
        first, digests = since.astimezone(_ZONE).date() - timedelta(days=7), []
        try:
            store = self._stores(root.workspace_id)
            for folder in _entries(store, root.path, after=f"{first:%Y%m%d}"):
                if folder.kind is not EntryKind.DIRECTORY or not _dated(folder.name, first):
                    continue
                for name in TRANSCRIPT_FILE_NAMES:
                    path = f"{folder.path}/{name}"
                    entry = _entry(store, path)
                    if entry is None:
                        continue
                    if entry.kind is EntryKind.FILE and _changed(entry) >= since:
                        digests.append(store.stat(path, include_sha256=True).sha256 or path)
                    break
        except (FilesRefusal, FileWorkspaceUnavailableError):
            return SourceState("transcripts", now, completed=False)
        held = self._counts.attached(digests) if digests else frozenset()
        return SourceState("transcripts", now, waiting=len(set(digests) - held))


def _or_unknown(family: str, now: datetime, look: Callable[[], SourceState]) -> SourceState:
    """A look that fails says so for its own family, and never for the whole day."""
    try:
        return look()
    except Exception:
        return SourceState(family, now, completed=False)


def _changed(entry: FileWorkspaceEntry) -> datetime:
    return datetime.fromtimestamp(entry.mtime_ns / 1e9, UTC)


def _dated(name: str, first: date) -> bool:
    named = folder_date_title(name)
    return named is not None and named[0] >= first


def _entry(store: FileWorkspaceStore, path: str) -> FileWorkspaceEntry | None:
    try:
        return store.stat(path)
    except FilesRefusal as refusal:
        # An id that cannot be a folder's name has no folder.
        if refusal.reason in (FilesReason.NOT_FOUND, FilesReason.INVALID_PATH):
            return None
        raise


def _entries(
    store: FileWorkspaceStore, path: str, after: str | None = None
) -> Iterable[FileWorkspaceEntry]:
    for _ in range(_MOST // _PAGE):
        page = store.list_directory(path, after=after, page_size=_PAGE)
        yield from page.entries
        after = page.next_after
        if after is None:
            return
