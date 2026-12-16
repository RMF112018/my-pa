"""FFX: the scheduled retry of transcript publications that were written but never attached.

The cycles-plane step behind `MY_PA_TRANSCRIPT_RETRY_ENABLED` (default off,
`apps/worker.py`). One pass looks at the recent dated folders of the Meetings
folder, keeps only the ones whose transcript file is **complete**, and hands
them to the one-time backfill's own planner and apply
(`application.meeting_transcript_backfill`: `plan_backfill`, `apply_plan`,
`parse_plaud_state`) -- the same parser, matcher, same-digest collapse,
ambiguity rules and recording fields, and the same attach
(`meetings.transcript.attach` through the injected callable, which verifies
size and SHA-256 against the file again and records the source lineage).
Nothing here binds a folder the backfill would not: `ambiguous`, `unmatched`
and `meeting_missing` folders are reported and **never bound**.

**Complete, or skipped.** A file is never attached while it may be partial:

* With a completion marker -- `transcript.complete.json` beside the file,
  `{"sha256": "<64 hex>", "bytes": <n>}` of the WHOLE transcript, written by
  the client BEFORE its first chunk (marker first: the client knows the final
  digest and size before it sends a byte) -- the file is complete exactly when
  its size and SHA-256 equal the marker's (`marker_mismatch` otherwise; a
  marker that is not that shape is `marker_invalid`). A build that stalls
  after any chunk therefore never matches and is never attached.
* Without a marker, a file the product ever replaced or appended to (it has a
  preserved preimage in the files history) is `awaiting_marker`, however old:
  a chunked build that skipped the marker is caught from its first append.
* Without a marker and without that history -- a legacy single-call
  `files.write_text` (published whole by `rename`, so complete when it
  appears) or a file copied in by another writer -- the file is attached only
  when `markerless` is on (the default) and once it has not been modified for
  `quiet_seconds` (default 1,800 s), the stability rule the ingestion polls
  use against a writer still copying in place (`awaiting_quiet` until then).
  The residual: a chunking client that breaks the marker-first contract and
  stops after its FIRST call (a create, which leaves no history) looks exactly
  like a legacy single-call write. Turning `markerless` off
  (`MY_PA_TRANSCRIPT_RETRY_MARKERLESS_ENABLED=false`) closes it once every
  publisher writes markers; such files then stay `awaiting_marker`.

**Bounded and idempotent.** A pass lists the Meetings folder from the oldest
in-window date onward (`after=YYYYMMDD`: names sort by their UTF-8 bytes, so
older dated folders are never listed and cannot crowd the window out), at most
`MAX_LISTED_ENTRIES` names, considers the folders dated within `lookback_days`
(newest first) and reads at most `max_folders` transcript files and at most
`MAX_PASS_BYTES` bytes (`budget_reached` / `byte_budget_reached`). A folder
whose handling raises anything unexpected is `error:unexpected` and backs off
like a refusal; the rest of the pass goes on. A folder whose file version is unchanged
since it settled (attached, already attached, or a duplicate) is not read
again; one whose last outcome was a refusal (`ambiguous`, `unmatched`,
`meeting_missing`, `format_error`, `error:<code>`) waits out a per-folder
backoff (1 h, doubling to 24 h) unless its file changes; an incomplete one is
re-read only when its file or marker changes. A proposed folder already
attached to its Meeting with the same digest is `already_attached` and is not
sent to the attach at all. The memory is the process's own: a restarted step
re-reads the window once, and the attach's content idempotency (`no_op`) keeps
that harmless.

**Content-free report.** `RetryReport.counts` holds outcome counts only -- no
folder name, title, path or text -- for the step's one log line.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo

from my_pa.application.meeting_transcript_backfill import (
    FOLDER_TIMEZONE,
    MAX_STATE_BYTES,
    TRANSCRIPT_FILE_NAMES,
    AttachOutcome,
    BackfillEntry,
    BackfillStatus,
    FolderScan,
    PlaudState,
    PlaudStateError,
    apply_plan,
    folder_date_title,
    parse_plaud_state,
    plan_backfill,
)
from my_pa.contracts.ports import (
    FileWorkspaceEntry,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
    MeetingMatchCandidate,
)
from my_pa.domain.common.time import ensure_utc
from my_pa.domain.files.errors import FilesArgumentError, FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.transcript import MAX_TRANSCRIPT_BYTES

__all__ = [
    "COMPLETION_MARKER",
    "DEFAULT_QUIET_SECONDS",
    "MAX_LISTED_ENTRIES",
    "MAX_MARKER_BYTES",
    "MAX_PASS_BYTES",
    "RetryReport",
    "TranscriptRetrySettings",
    "TranscriptRetrySweep",
    "parse_completion_marker",
]

#: The completion marker a client writes beside the transcript after its last write.
COMPLETION_MARKER: Final = "transcript.complete.json"
#: A marker is a small JSON object; anything larger is `marker_invalid`.
MAX_MARKER_BYTES: Final = 4096
#: How long a marker-less, history-less file must be unmodified (30 minutes):
#: a single `files.write_text` is published whole, so this guards only against
#: another writer still copying a file in place (the ingestion stability rule).
DEFAULT_QUIET_SECONDS: Final = 1800
#: The most Meetings-folder names one pass lists from the window's start (a bound).
MAX_LISTED_ENTRIES: Final = 2000
#: The most transcript bytes one pass holds before planning (the first file is
#: always read: a single file is already bounded by `MAX_TRANSCRIPT_BYTES`).
MAX_PASS_BYTES: Final = 64 * 1024 * 1024
#: A refused folder's backoff: 1 hour, doubling per unchanged retry, at most 24 hours.
BACKOFF_BASE: Final = timedelta(hours=1)
BACKOFF_MAX: Final = timedelta(hours=24)

_ZONE: Final = ZoneInfo(FOLDER_TIMEZONE)
_PAGE: Final = 200
_SHA256_HEX: Final = frozenset("0123456789abcdef")
#: A backoff that holds whatever the file's version (an unexpected error).
_ANY_VERSION: Final = "*"
_UNEXPECTED: Final = "error:unexpected"
#: Outcomes after which an unchanged folder is never read again.
_SETTLED: Final = frozenset(
    {
        BackfillStatus.APPLIED.value,
        BackfillStatus.NO_OP.value,
        BackfillStatus.DUPLICATE_OF.value,
        "already_attached",
    }
)


def parse_completion_marker(data: bytes) -> tuple[str, int] | None:
    """`(sha256, bytes)` of a well-formed marker, else `None` (`marker_invalid`).

    One JSON object with a 64-lowercase-hex `sha256` and a non-negative integer
    `bytes` (not a boolean); other keys are ignored, a repeated key refuses.
    """
    if len(data) > MAX_MARKER_BYTES:
        return None

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        document = dict(pairs)
        if len(document) != len(pairs):
            raise ValueError("repeated key")
        return document

    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    sha256, size = document.get("sha256"), document.get("bytes")
    if (
        not isinstance(sha256, str)
        or len(sha256) != 64
        or not _SHA256_HEX.issuperset(sha256)
        or isinstance(size, bool)
        or not isinstance(size, int)
        or size < 0
    ):
        return None
    return sha256, size


@dataclass(frozen=True, slots=True)
class TranscriptRetrySettings:
    """One pass's bounds; `prefix` is the Meetings folder the attach reads under."""

    prefix: str
    lookback_days: int = 14
    max_folders: int = 50
    quiet_seconds: int = DEFAULT_QUIET_SECONDS
    #: Whether a marker-less, history-less file may be attached after the quiet period.
    markerless: bool = True
    #: The client's `state.json`, relative to `prefix`; `None` reads none.
    plaud_state_path: str | None = "_Plaud Sync/state.json"


@dataclass(frozen=True, slots=True)
class RetryReport:
    """Outcome counts only: never a folder name, title, path or text."""

    counts: Mapping[str, int]


@dataclass(slots=True)
class _Backoff:
    version: str
    attempts: int
    due_at: datetime


@dataclass(slots=True)
class _Memory:
    """What a long-lived step remembers per folder name (pruned to the window)."""

    settled: dict[str, tuple[str, str]] = field(default_factory=dict)
    backoff: dict[str, _Backoff] = field(default_factory=dict)
    incomplete: dict[str, tuple[str, str | None]] = field(default_factory=dict)

    def prune(self, keep: set[str]) -> None:
        for table in (self.settled, self.backoff, self.incomplete):
            for name in [name for name in table if name not in keep]:
                del table[name]


class _ByteBudgetError(Exception):
    """The pass holds `MAX_PASS_BYTES`; the rest waits for the next pass."""


@dataclass(frozen=True, slots=True)
class _Candidate:
    folder: str
    file_name: str
    entry: FileWorkspaceEntry


class TranscriptRetrySweep:
    """One bounded retry pass per call (module docstring).

    Collaborators are injected: `meetings()` the Principal's match candidates
    (read only), `attached(meeting_id, sha256)` whether that digest is already
    attached to that Meeting, `product_history(path)` whether the files plane
    preserved a preimage of that workspace path, and `attach(payload)` the
    `meetings.transcript.attach` request (the backfill's `cli_attacher`).
    """

    def __init__(
        self,
        *,
        store: FileWorkspaceStore,
        settings: TranscriptRetrySettings,
        meetings: Callable[[], Sequence[MeetingMatchCandidate]],
        attached: Callable[[str, str], bool],
        product_history: Callable[[str], bool],
        attach: Callable[[Mapping[str, object]], AttachOutcome],
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._settings = settings
        self._meetings = meetings
        self._attached = attached
        self._product_history = product_history
        self._attach = attach
        self._clock = clock
        self._memory = _Memory()
        self._held = 0

    # --- the pass ------------------------------------------------------------------

    def run(self) -> RetryReport:
        """One pass; a file's content or a folder's refusal is a count, never a raise."""
        counts: Counter[str] = Counter()
        self._held = 0
        now = ensure_utc(self._clock())
        try:
            folders = self._window(now, counts)
        except FilesRefusal as refusal:
            counts[
                "meetings_folder_missing"
                if refusal.reason is FilesReason.NOT_FOUND
                else "list_failed"
            ] += 1
            return RetryReport(dict(sorted(counts.items())))
        except FileWorkspaceUnavailableError:
            counts["list_failed"] += 1
            return RetryReport(dict(sorted(counts.items())))
        self._memory.prune(set(folders))
        ready: list[tuple[_Candidate, FolderScan]] = []
        for folder in folders:
            if counts["read"] + counts["read_incomplete"] >= self._settings.max_folders:
                counts["budget_reached"] += 1
                break
            try:
                self._consider(folder, now, counts, ready)
            except _ByteBudgetError:
                counts["byte_budget_reached"] += 1
                break
        if ready:
            self._plan_and_attach(ready, now, counts)
        return RetryReport(dict(sorted(counts.items())))

    def _entries(
        self, path: str, start_after: str, counts: Counter[str]
    ) -> Iterator[FileWorkspaceEntry]:
        after: str | None = start_after
        listed = 0
        while True:
            page = self._store.list_directory(path, after=after, page_size=_PAGE)
            for entry in page.entries:
                listed += 1
                if listed > MAX_LISTED_ENTRIES:
                    counts["listing_truncated"] += 1
                    return
                yield entry
            if page.next_after is None:
                return
            after = page.next_after

    def _window(self, now: datetime, counts: Counter[str]) -> list[str]:
        """The dated folders within the look-back, newest first."""
        oldest = now.astimezone(_ZONE).date() - timedelta(days=self._settings.lookback_days)
        dated: list[tuple[date, str]] = []
        # Every in-window name `YYYYMMDD-...` sorts after the bare oldest date.
        for entry in self._entries(self._settings.prefix, f"{oldest:%Y%m%d}", counts):
            if entry.kind is not EntryKind.DIRECTORY or entry.name.startswith((".", "_")):
                continue
            named = folder_date_title(entry.name)
            if named is not None and named[0] >= oldest:
                dated.append((named[0], entry.name))
        counts["folders_in_window"] += len(dated)
        return [name for _on, name in sorted(dated, reverse=True)]

    # --- one folder ----------------------------------------------------------------

    def _path(self, folder: str, name: str) -> str:
        return f"{self._settings.prefix}/{folder}/{name}"

    def _stat(self, path: str) -> FileWorkspaceEntry | None:
        try:
            return self._store.stat(path)
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return None
            raise

    def _consider(
        self,
        folder: str,
        now: datetime,
        counts: Counter[str],
        ready: list[tuple[_Candidate, FolderScan]],
    ) -> None:
        waiting = self._memory.backoff.get(folder)
        if waiting is not None and waiting.version == _ANY_VERSION and now < waiting.due_at:
            counts["backoff"] += 1
            return
        try:
            self._gate(folder, now, counts, ready)
        except (FilesRefusal, FilesArgumentError, FileWorkspaceUnavailableError):
            counts["read_failed"] += 1
        except _ByteBudgetError:
            raise
        except Exception:  # one folder's surprise never sinks the pass
            counts[_UNEXPECTED] += 1
            self._back_off(folder, _ANY_VERSION, now)

    def _gate(
        self,
        folder: str,
        now: datetime,
        counts: Counter[str],
        ready: list[tuple[_Candidate, FolderScan]],
    ) -> None:
        """Decide one folder up to the plan: skip it (a count) or add its bytes to `ready`."""
        found: tuple[str, FileWorkspaceEntry] | None = None
        for name in TRANSCRIPT_FILE_NAMES:
            entry = self._stat(self._path(folder, name))
            if entry is not None:
                found = (name, entry)
                break
        if found is None:
            counts["no_transcript"] += 1
            return
        file_name, entry = found
        if entry.kind is not EntryKind.FILE or entry.size is None:
            counts["error:unsupported_entry"] += 1
            return
        memory = self._memory
        settled = memory.settled.get(folder)
        if settled is not None and settled[0] == entry.version:
            counts["settled"] += 1
            return
        waiting = memory.backoff.get(folder)
        if waiting is not None and waiting.version == entry.version and now < waiting.due_at:
            counts["backoff"] += 1
            return
        marker_entry = self._stat(self._path(folder, COMPLETION_MARKER))
        marker_version = None if marker_entry is None else marker_entry.version
        if memory.incomplete.get(folder) == (entry.version, marker_version):
            counts["incomplete_unchanged"] += 1
            return
        if entry.size > MAX_TRANSCRIPT_BYTES:
            self._incomplete(folder, entry, marker_version, "error:too_large", counts)
            return
        expected: tuple[str, int] | None = None
        if marker_entry is None:
            if not self._settings.markerless or self._product_history(entry.path):
                # A product-built (appended or replaced) file is complete only by its marker.
                self._incomplete(folder, entry, None, "awaiting_marker", counts)
                return
            quiet_since = now - timedelta(seconds=self._settings.quiet_seconds)
            if _modified(entry) > quiet_since:
                counts["awaiting_quiet"] += 1  # time alone changes this: not remembered
                return
        else:
            expected = self._marker(marker_entry)
            if expected is None:
                self._incomplete(folder, entry, marker_version, "marker_invalid", counts)
                return
            if expected[1] != entry.size:
                self._incomplete(folder, entry, marker_version, "marker_mismatch", counts)
                return
        if self._held and self._held + entry.size > MAX_PASS_BYTES:
            raise _ByteBudgetError
        data = self._read(entry)
        if expected is not None and (
            len(data) != expected[1] or hashlib.sha256(data).hexdigest() != expected[0]
        ):
            counts["read_incomplete"] += 1
            self._incomplete(folder, entry, marker_version, "marker_mismatch", counts)
            return
        counts["read"] += 1
        self._held += len(data)
        candidate = _Candidate(folder, file_name, entry)
        ready.append((candidate, FolderScan(folder, file_name, data)))

    def _incomplete(
        self,
        folder: str,
        entry: FileWorkspaceEntry,
        marker_version: str | None,
        outcome: str,
        counts: Counter[str],
    ) -> None:
        """Skip and report; re-read only once the file or its marker changes."""
        self._memory.incomplete[folder] = (entry.version, marker_version)
        counts[outcome] += 1

    def _marker(self, entry: FileWorkspaceEntry) -> tuple[str, int] | None:
        if entry.kind is not EntryKind.FILE or entry.size is None or entry.size > MAX_MARKER_BYTES:
            return None
        return parse_completion_marker(self._read(entry))

    def _read(self, entry: FileWorkspaceEntry) -> bytes:
        """The file's bytes at the observed version; a change while reading refuses."""
        reader = self._store.open_download(entry.path, expected_version=entry.version)
        try:
            data = b"".join(reader.read_range(0, reader.size))
            reader.read_range(reader.size, 0)  # the fingerprint, re-checked after the bytes
        finally:
            reader.close()
        return data

    # --- plan and attach -------------------------------------------------------------

    def _state(self, counts: Counter[str]) -> PlaudState | None:
        relative = self._settings.plaud_state_path
        if not relative:
            return None
        try:
            entry = self._stat(f"{self._settings.prefix}/{relative}")
            if entry is None:
                return None
            if entry.kind is not EntryKind.FILE or (entry.size or 0) > MAX_STATE_BYTES:
                counts["state_invalid"] += 1
                return None
            return parse_plaud_state(self._read(entry))
        except PlaudStateError:
            counts["state_invalid"] += 1
        except (FilesRefusal, FilesArgumentError, FileWorkspaceUnavailableError):
            counts["state_unreadable"] += 1
        return None

    def _plan_and_attach(
        self,
        ready: list[tuple[_Candidate, FolderScan]],
        now: datetime,
        counts: Counter[str],
    ) -> None:
        by_folder = {candidate.folder: candidate for candidate, _scan in ready}
        # Same digest as a folder settled on an earlier pass: that folder is canonical.
        settled_digests = {sha: folder for folder, (_v, sha) in self._memory.settled.items()}
        scans: list[FolderScan] = []
        carried: list[BackfillEntry] = []
        for candidate, scan in ready:
            sha256 = hashlib.sha256(scan.data or b"").hexdigest()
            canonical = settled_digests.get(sha256)
            if canonical is not None and canonical != candidate.folder:
                carried.append(
                    BackfillEntry(
                        path=candidate.folder,
                        file=candidate.file_name,
                        status=BackfillStatus.DUPLICATE_OF,
                        sha256=sha256,
                        duplicate_of=canonical,
                    )
                )
            else:
                scans.append(scan)
        entries = list(carried)
        if scans:
            try:
                plan = plan_backfill(scans, self._meetings(), state=self._state(counts))
            except Exception:  # the Meetings read or the planner: every folder waits
                plan = None
            if plan is None:
                entries.extend(
                    BackfillEntry(path=scan.name, file=scan.file_name, status=_UNEXPECTED)
                    for scan in scans
                )
            else:
                checked = tuple(self._unless_attached(entry) for entry in plan.entries)
                entries.extend(apply_plan(replace(plan, entries=checked), self._guarded).entries)
        for entry in entries:
            self._settle(entry, by_folder[entry.path], now, counts)

    def _guarded(self, payload: Mapping[str, object]) -> AttachOutcome:
        """The attach; anything it raises is this folder's `error:unexpected`."""
        try:
            return self._attach(payload)
        except Exception:
            return AttachOutcome(_UNEXPECTED)

    def _unless_attached(self, entry: BackfillEntry) -> BackfillEntry:
        if (
            entry.status != BackfillStatus.PROPOSED
            or entry.meeting_id is None
            or entry.sha256 is None
        ):
            return entry
        try:
            found = self._attached(entry.meeting_id, entry.sha256)
        except Exception:
            return replace(entry, status=_UNEXPECTED)
        return replace(entry, status="already_attached") if found else entry

    def _settle(
        self, entry: BackfillEntry, candidate: _Candidate, now: datetime, counts: Counter[str]
    ) -> None:
        status = str(entry.status)
        counts[status] += 1
        memory = self._memory
        folder = candidate.folder
        version = candidate.entry.version
        memory.incomplete.pop(folder, None)
        if status in _SETTLED and entry.sha256 is not None:
            memory.settled[folder] = (version, entry.sha256)
            memory.backoff.pop(folder, None)
            return
        self._back_off(folder, version, now)

    def _back_off(self, folder: str, version: str, now: datetime) -> None:
        previous = self._memory.backoff.get(folder)
        attempts = 1 if previous is None or previous.version != version else previous.attempts + 1
        delay = min(BACKOFF_BASE * (2 ** (attempts - 1)), BACKOFF_MAX)
        self._memory.backoff[folder] = _Backoff(version, attempts, now + delay)


def _modified(entry: FileWorkspaceEntry) -> datetime:
    return datetime.fromtimestamp(entry.mtime_ns / 1_000_000_000, tz=UTC)
