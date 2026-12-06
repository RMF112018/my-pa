"""WP-SUS-1: standup tracking list exports ingested as immutable snapshots, and their diff.

The client exports the standup tracking list as a CSV into the standup's meeting
folder of the files workspace (`<prefix>/<YYYYMMDD-title>/tbr-standup-tracking-
<YYYYMMDD>.csv`; any `*standup*tracking*.csv` there qualifies). The ingest reads
those folders through the composed `FileWorkspaceStore` (the same contained store
the attach and the notebook step read), never a host path.

**One pass** (`StandupSnapshotIngest.run`): list the prefix's dated folders
(within `lookback_days` of today, all of them when `0`), list each one's export
files (the naming contract is `domain.meeting.standup_list.is_standup_export_name`),
and for each file: its size first (over `MAX_EXPORT_BYTES` is `too_large`, never
hashed); a file modified within `settle_seconds` waits for a later pass
(`not_settled`); then its SHA-256 from the store. A digest the Principal already
holds is skipped (`known`): ingest is idempotent by digest, wherever the bytes are
found. A new one is read (bound to the listed version), checked against the
digest and parsed (`domain.meeting.standup_list`, which never raises on content).
An unusable export (empty, malformed or cut off, no `ItemKey` column, no item) is
not recorded (`skipped_unusable`); a usable one is written as one snapshot with
its items in one transaction. A pass writes at most `max_new` snapshots; folders
are visited in name order, so a backfill ingests the oldest first.

**One bad file never blocks the rest.** A workspace refusal or outage on a file
is `read_failed`; a store failure is `lookup_failed` or `write_failed`
(`StandupStoreError`, which carries no server detail); either way the pass goes
on to the next file.

**The Meeting.** First the folder's current transcript: a Meeting whose current
transcript was attached from this workspace folder (`transcript_folder`). Else the
transcript backfill's own matcher on the folder's date and title (`folder_match`).
Neither, or more than one, is no Meeting: a snapshot never guesses.

**Dates.** `as_of_date` is the date in the file name, else the folder's date,
else the file's modification date in `FOLDER_TIMEZONE`; `exported_at` is the
file's modification instant.

**The diff** (`snapshot_diff`) compares two snapshots of one list, by default
its newest two, and answers keys, change kinds, statuses and counts only.

Nothing here logs or returns cell text, a title or a path.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from my_pa.application.meeting_transcript_backfill import (
    FOLDER_TIMEZONE,
    BackfillStatus,
    folder_date_title,
    match_folder,
)
from my_pa.contracts.ports import (
    FileWorkspaceEntry,
    FileWorkspaceReader,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
    MeetingMatchCandidate,
)
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.standup_diff import SnapshotDiff, diff_items
from my_pa.domain.meeting.standup_list import (
    MAX_EXPORT_BYTES,
    PARSER_VERSION,
    NewSnapshot,
    SnapshotSummary,
    StandupItem,
    is_standup_export_name,
    list_name_of,
    parse_standup_csv,
)

__all__ = [
    "DEFAULT_LOOKBACK_DAYS",
    "DEFAULT_MAX_NEW",
    "DEFAULT_SETTLE_SECONDS",
    "IngestReport",
    "StandupIngestSettings",
    "StandupSnapshotIngest",
    "StandupSnapshotStore",
    "StandupStoreError",
    "diff_payload",
    "snapshot_diff",
]

#: How far back a pass looks at dated meeting folders, in days.
DEFAULT_LOOKBACK_DAYS: Final = 45
#: The most snapshots one pass writes.
DEFAULT_MAX_NEW: Final = 20
#: A file modified more recently than this many seconds ago may still be being
#: written: it waits for a later pass (`not_settled`).
DEFAULT_SETTLE_SECONDS: Final = 120
#: Entries per directory page.
_PAGE: Final = 200
_ZONE: Final = ZoneInfo(FOLDER_TIMEZONE)

TRANSCRIPT_FOLDER: Final = "transcript_folder"
FOLDER_MATCH: Final = "folder_match"


class StandupStoreError(Exception):
    """The snapshot store failed; `code` is closed (`lookup_failed`, `write_failed`).

    The composition raises it in place of the driver's error, without that error
    attached, so no server detail (which can quote a cell) reaches a count or a log.
    """

    def __init__(self, code: str = "write_failed") -> None:
        super().__init__(code)
        self.code = code


@contextmanager
def _failing_as(code: str) -> Iterator[None]:
    """Re-raise a store failure under `code` (the original is not chained)."""
    try:
        yield
    except StandupStoreError:
        raise StandupStoreError(code) from None


class StandupSnapshotStore(Protocol):
    """The slice of `infrastructure.persistence.standup_snapshots` this service uses."""

    def has_digest(self, principal_id: str, sha256: str) -> bool: ...

    def transcript_meetings(
        self, principal_id: str, workspace_id: str, folder: str
    ) -> set[str]: ...

    def match_candidates(self, principal_id: str) -> Sequence[MeetingMatchCandidate]: ...

    def record(self, principal_id: str, snapshot: NewSnapshot) -> str | None: ...

    def snapshots(self, principal_id: str, list_name: str) -> list[SnapshotSummary]: ...

    def items(self, principal_id: str, snapshot_id: str) -> tuple[StandupItem, ...]: ...


type Sessions = Callable[[], AbstractContextManager[StandupSnapshotStore]]


@dataclass(frozen=True, slots=True)
class StandupIngestSettings:
    """Where the exports are and how much one pass may do."""

    workspace_id: str
    prefix: str
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    max_new: int = DEFAULT_MAX_NEW
    settle_seconds: int = DEFAULT_SETTLE_SECONDS


@dataclass(frozen=True, slots=True)
class IngestReport:
    """One pass: closed counts only."""

    counts: Counter[str]


def _local_date(moment: datetime) -> date:
    return moment.astimezone(_ZONE).date()


class StandupSnapshotIngest:
    """The ingest pass (module docstring)."""

    def __init__(
        self,
        *,
        stores: Callable[[str], FileWorkspaceStore],
        sessions: Sessions,
        settings: StandupIngestSettings,
        clock: Callable[[], datetime],
    ) -> None:
        self._stores = stores
        self._sessions = sessions
        self._settings = settings
        self._clock = clock

    def run(self, principal_id: str) -> IngestReport:
        """One bounded pass over the meeting folders; never raises on a file's content."""
        counts: Counter[str] = Counter()
        try:
            store = self._stores(self._settings.workspace_id)
        except LookupError:
            counts["workspace_unavailable"] += 1
            return IngestReport(counts)
        candidates: list[Sequence[MeetingMatchCandidate]] = []
        try:
            folders = list(self._folders(store, counts))
        except FilesRefusal as refusal:
            counts[
                "prefix_missing" if refusal.reason is FilesReason.NOT_FOUND else "list_failed"
            ] += 1
            return IngestReport(counts)
        except FileWorkspaceUnavailableError:
            counts["list_failed"] += 1
            return IngestReport(counts)
        for folder, on, title in folders:
            counts["folders_scanned"] += 1
            try:
                files = [
                    entry
                    for entry in self._entries(store, folder.path)
                    if entry.kind is EntryKind.FILE and is_standup_export_name(entry.name)
                ]
            except (FilesRefusal, FileWorkspaceUnavailableError):
                counts["list_failed"] += 1
                continue
            for entry in files:
                if counts["ingested"] >= self._settings.max_new:
                    counts["budget_reached"] += 1
                    return IngestReport(counts)
                counts["files_seen"] += 1
                self._one(principal_id, store, entry, on, title, counts, candidates)
        return IngestReport(counts)

    # --- the folders ---------------------------------------------------------------

    def _entries(self, store: FileWorkspaceStore, path: str) -> Iterator[FileWorkspaceEntry]:
        after: str | None = None
        while True:
            page = store.list_directory(path, after=after, page_size=_PAGE)
            yield from page.entries
            if page.next_after is None:
                return
            after = page.next_after

    def _folders(
        self, store: FileWorkspaceStore, counts: Counter[str]
    ) -> Iterator[tuple[FileWorkspaceEntry, date, str]]:
        lookback = self._settings.lookback_days
        oldest = _local_date(self._clock()) - timedelta(days=lookback) if lookback else None
        for entry in self._entries(store, self._settings.prefix):
            if entry.kind is not EntryKind.DIRECTORY:
                continue
            dated = folder_date_title(entry.name)
            if dated is None:
                counts["folders_undated"] += 1
                continue
            on, title = dated
            if oldest is not None and on < oldest:
                continue
            yield entry, on, title

    # --- one file -------------------------------------------------------------------

    def _one(
        self,
        principal_id: str,
        store: FileWorkspaceStore,
        entry: FileWorkspaceEntry,
        folder_date: date,
        folder_title: str,
        counts: Counter[str],
        candidates: list[Sequence[MeetingMatchCandidate]],
    ) -> None:
        """One file; whatever goes wrong with it is a count, and the pass goes on."""
        try:
            self._ingest_file(
                principal_id, store, entry, folder_date, folder_title, counts, candidates
            )
        except (FilesRefusal, FileWorkspaceUnavailableError):
            counts["read_failed"] += 1
        except StandupStoreError as error:
            counts[error.code] += 1

    def _ingest_file(
        self,
        principal_id: str,
        store: FileWorkspaceStore,
        entry: FileWorkspaceEntry,
        folder_date: date,
        folder_title: str,
        counts: Counter[str],
        candidates: list[Sequence[MeetingMatchCandidate]],
    ) -> None:
        listed = store.stat(entry.path)
        if listed.size is None:
            counts["read_failed"] += 1
            return
        if listed.size > MAX_EXPORT_BYTES:
            counts["too_large"] += 1
            return
        exported_at = datetime.fromtimestamp(listed.mtime_ns / 1e9, tz=UTC)
        if exported_at > self._clock() - timedelta(seconds=self._settings.settle_seconds):
            counts["not_settled"] += 1
            return
        observed = store.stat(entry.path, include_sha256=True)
        digest = observed.sha256
        if digest is None or observed.size is None or observed.size > MAX_EXPORT_BYTES:
            counts["read_failed"] += 1
            return
        with _failing_as("lookup_failed"), self._sessions() as session:
            known = session.has_digest(principal_id, digest)
        if known:
            counts["known"] += 1
            return
        data = self._read(store, observed)
        if data is None or hashlib.sha256(data).hexdigest() != digest:
            counts["read_failed"] += 1
            return
        parsed = parse_standup_csv(data)
        if not parsed.usable:
            counts["skipped_unusable"] += 1
            return
        list_name, named_on = list_name_of(entry.name)
        folder = entry.path.rsplit("/", 1)[0]
        with _failing_as("write_failed"), self._sessions() as session:
            meeting_id, link = self._meeting(
                session, principal_id, folder, folder_date, folder_title, candidates
            )
            snapshot_id = session.record(
                principal_id,
                NewSnapshot(
                    list_name=list_name,
                    sha256=digest,
                    size_bytes=len(data),
                    workspace_id=self._settings.workspace_id,
                    path=entry.path,
                    meeting_id=meeting_id,
                    meeting_link=link,
                    as_of_date=named_on or folder_date,
                    exported_at=datetime.fromtimestamp(observed.mtime_ns / 1e9, tz=UTC),
                    ingested_at=self._clock(),
                    parsed=parsed,
                ),
            )
        if snapshot_id is None:
            counts["known"] += 1
            return
        counts["ingested"] += 1
        counts["items"] += len(parsed.items)
        counts["rows_rejected"] += parsed.rows_rejected
        counts["parse_warnings"] += len(parsed.warnings)
        counts["meeting_linked" if meeting_id is not None else "meeting_unlinked"] += 1

    def _read(self, store: FileWorkspaceStore, entry: FileWorkspaceEntry) -> bytes | None:
        reader: FileWorkspaceReader | None = None
        try:
            reader = store.open_download(entry.path, expected_version=entry.version)
            if reader.size > MAX_EXPORT_BYTES:
                return None
            data = b"".join(reader.read_range(0, reader.size))
            reader.read_range(reader.size, 0)
            return data
        except FilesRefusal:
            return None
        finally:
            if reader is not None:
                reader.close()

    def _meeting(
        self,
        session: StandupSnapshotStore,
        principal_id: str,
        folder: str,
        on: date,
        title: str,
        candidates: list[Sequence[MeetingMatchCandidate]],
    ) -> tuple[str | None, str | None]:
        found = session.transcript_meetings(principal_id, self._settings.workspace_id, folder)
        if len(found) == 1:
            return next(iter(found)), TRANSCRIPT_FOLDER
        if found:
            return None, None
        if not candidates:
            candidates.append(session.match_candidates(principal_id))
        match = match_folder(on, title, candidates[0])
        if match.status is BackfillStatus.PROPOSED and match.meeting_id is not None:
            return match.meeting_id, FOLDER_MATCH
        return None, None


# --- the diff -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DiffAnswer:
    """The two snapshots compared and their diff; `None` sides when there are too few."""

    earlier: SnapshotSummary | None
    later: SnapshotSummary | None
    diff: SnapshotDiff | None


def snapshot_diff(
    sessions: Sessions,
    principal_id: str,
    list_name: str,
    *,
    earlier_id: str | None = None,
    later_id: str | None = None,
) -> DiffAnswer:
    """The diff between two snapshots of `list_name` (default: its newest two with items).

    A named snapshot that is not one of the list's answers no diff.
    """
    with sessions() as session:
        named = session.snapshots(principal_id, list_name)
        by_id = {summary.snapshot_id: summary for summary in named}
        # A snapshot with no item is never a default side (nor the index's current).
        stored = [summary for summary in named if summary.row_count > 0]
        later = by_id.get(later_id) if later_id is not None else (stored[0] if stored else None)
        if earlier_id is not None:
            earlier = by_id.get(earlier_id)
        else:
            older = [s for s in stored if later is not None and s.snapshot_id != later.snapshot_id]
            earlier = (
                next((s for s in older if _order(s) < _order(later)), None)
                if later is not None
                else None
            )
        if earlier is None or later is None:
            return DiffAnswer(earlier, later, None)
        before = session.items(principal_id, earlier.snapshot_id)
        after = session.items(principal_id, later.snapshot_id)
    return DiffAnswer(earlier, later, diff_items(before, after))


def _order(summary: SnapshotSummary) -> tuple[date, datetime, str]:
    return (summary.as_of_date, summary.exported_at, summary.snapshot_id)


def diff_payload(answer: DiffAnswer) -> dict[str, object]:
    """The diff as plain data: snapshot ids and dates, counts and item-keyed changes."""

    def side(summary: SnapshotSummary | None) -> dict[str, object] | None:
        if summary is None:
            return None
        return {
            "snapshot_id": summary.snapshot_id,
            "as_of_date": summary.as_of_date.isoformat(),
            "row_count": summary.row_count,
        }

    diff = answer.diff
    return {
        "parser_version": PARSER_VERSION,
        "earlier": side(answer.earlier),
        "later": side(answer.later),
        "counts": dict(diff.counts) if diff is not None else None,
        "changes": [
            {
                "item_key": change.item_key,
                "kinds": sorted(kind.value for kind in change.kinds),
                "status_before": change.status_before.value if change.status_before else None,
                "status_after": change.status_after.value if change.status_after else None,
            }
            for change in (diff.changes if diff is not None else ())
        ],
    }
