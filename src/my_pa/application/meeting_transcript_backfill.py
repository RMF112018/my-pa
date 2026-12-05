"""PREPLOOP WP1: the one-time operator backfill of published Meeting transcripts.

The planning half of `python -m my_pa.bootstrap.meeting_transcript_backfill`
(the entry point and its composition live in `bootstrap`). Everything here is
pure: it is handed the scanned folders, the parsed Plaud `state.json` and the
Principal's Meetings, and decides; it reads no file, opens no connection and
reads no clock. `apply_plan` attaches through an injected callable, which the
composition binds to the operator CLI transport, so an attach made by the
backfill is a `meetings.transcript.attach` request like any other.

**Two binding sources, in this order.**

* `plaud_state`: a `state.json` record with status `COMMITTED` and a
  `meeting_id`. Its `path` (`My PA/Meetings/<folder>[/<file>]`) names the
  folder. The binding is the publishing client's own committed decision, so it
  is *proposed* as stated -- after checking the Meeting exists in the
  Principal's partition (`meeting_missing` otherwise; never bound elsewhere).
  Two committed records naming one folder with different Meetings make the
  folder `ambiguous`.
* `matcher`: every other `YYYYMMDD-<title>` folder. A candidate is a Meeting
  whose start falls on the folder's date in `FOLDER_TIMEZONE` and whose
  normalized title (`normalize_title`) equals the folder's -- or, for a
  Meeting in a series, whose series title does. A folder a `state.json` record
  binds to a series only (`series_id`, no `meeting_id`) is matched among that
  series' Meetings on that date: exactly one is enough, whatever its title.
  Exactly one candidate is `proposed`; none is `unmatched` and more than one
  `ambiguous`, each reported with its candidates and **never bound**.

**Files.** Per folder `transcript.md`, else `transcript.txt`
(`TRANSCRIPT_FILE_NAMES`); neither is `error:no_transcript`. Folders whose
chosen files have the same SHA-256 collapse onto one (`duplicate_of`): the
canonical one is the `state.json`-bound folder, else the one holding
`transcript.md`, else the first by name. A same-digest group whose committed
`state.json` records name more than one Meeting does not collapse: every
folder in it is `ambiguous`, with those Meetings as candidates. Each file is
decoded as strict UTF-8 (`error:encoding`, as is text holding U+0000), held to
the attach's caps (`error:too_large`) and parsed with the attach's own parser
(`format_error` when it is none of the three formats); the detected format is
what an apply declares, so the attach's declared-format check cannot disagree
with the plan.

**Recording fields** come from the `state.json` record when one binds the
folder (`source` `plaud`, its recording id, version, start, duration and
language as stated), else from a `timestamped_md_v1` front matter (`source`
`plaud`), else the minimal `{"source": "backfill"}`. Every field but `source`
is nullable, as `TranscriptRecording` allows. A value that does not validate
is dropped to the next origin rather than guessed.

**`state.json` is untrusted data.** It is bounded (`MAX_STATE_BYTES`,
`MAX_STATE_RECORDS`), must be one JSON object with `schema_version` (or
`schema`) in `PLAUD_STATE_SCHEMA_VERSIONS`, refuses duplicate keys and
non-finite numbers, and its `records` must be a list or an object of objects.
Anything else fails closed (`PlaudStateError`, a message naming the rule and
never a value). A single record that is malformed is skipped and reported by
its index; a record is never repaired.

**The report** (`report_document`) is deterministic -- folders by name, keys
sorted by the caller's serializer -- and carries paths, digests, counts,
statuses and candidate Meetings, never transcript text.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Final
from zoneinfo import ZoneInfo

from my_pa.contracts.ports import MeetingMatchCandidate
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.common.time import ensure_utc, format_rfc3339
from my_pa.domain.meeting.transcript import (
    MAX_TRANSCRIPT_BYTES,
    MAX_TRANSCRIPT_CHARACTERS,
    MeetingRecordError,
    TranscriptFormatError,
    TranscriptRecording,
    parse_transcript,
)

__all__ = [
    "FOLDER_TIMEZONE",
    "MAX_STATE_BYTES",
    "MAX_STATE_RECORDS",
    "PLAUD_PATH_PREFIX",
    "PLAUD_STATE_SCHEMA_VERSIONS",
    "REPORT_VERSION",
    "TRANSCRIPT_FILE_NAMES",
    "AttachOutcome",
    "BackfillEntry",
    "BackfillPlan",
    "BackfillStatus",
    "BindingSource",
    "FolderScan",
    "MatchResult",
    "PlaudRecord",
    "PlaudState",
    "PlaudStateError",
    "apply_plan",
    "attach_payload",
    "folder_date_title",
    "match_folder",
    "normalize_title",
    "parse_plaud_state",
    "plan_backfill",
    "report_document",
]

#: The time zone a folder's `YYYYMMDD` is a date in: the operator's, where the
#: recordings are made. A Meeting matches on its start's date in this zone.
FOLDER_TIMEZONE: Final = "America/New_York"
_ZONE: Final = ZoneInfo(FOLDER_TIMEZONE)
#: The prefix `state.json` writes in front of every `path`.
PLAUD_PATH_PREFIX: Final = "My PA/Meetings/"
#: The `state.json` schema versions this backfill reads (measured: schema 1).
PLAUD_STATE_SCHEMA_VERSIONS: Final = frozenset({1})
#: `state.json` bounds: it is the client's ledger of ~20 records, so these are
#: generous and exist only so hostile input cannot exhaust the process.
MAX_STATE_BYTES: Final = 8_000_000
MAX_STATE_RECORDS: Final = 50_000
#: The transcript file of a folder, in preference order.
TRANSCRIPT_FILE_NAMES: Final = ("transcript.md", "transcript.txt")
#: The report's own shape version.
REPORT_VERSION: Final = 1

_COMMITTED: Final = "COMMITTED"
_FOLDER: Final = re.compile(r"\A(\d{8})-(.+)\Z", re.DOTALL)
_DATE_PREFIX: Final = re.compile(r"\A\s*(\d{1,2})[-/.](\d{1,2})(?=\D|\Z)")
_NOT_WORD: Final = re.compile(r"[\W_]+", re.UNICODE)
# A set, not a pattern: `search` is a port-method name, and the memory-reach walk
# cannot type a module-level pattern receiver (claim 5 of its architecture guard).
_CONTROL_CHARACTERS: Final = frozenset(chr(code) for code in (*range(0x20), 0x7F))


class BackfillStatus(StrEnum):
    """A folder's outcome (the `error:<code>` statuses are spelt by `_error`)."""

    PROPOSED = "proposed"
    AMBIGUOUS = "ambiguous"
    UNMATCHED = "unmatched"
    DUPLICATE_OF = "duplicate_of"
    FORMAT_ERROR = "format_error"
    MEETING_MISSING = "meeting_missing"
    APPLIED = "applied"
    NO_OP = "no_op"


class BindingSource(StrEnum):
    """Where a folder's binding came from."""

    PLAUD_STATE = "plaud_state"
    MATCHER = "matcher"


def _error(code: str) -> str:
    return f"error:{code}"


# --------------------------------------------------------------------- state.json


class PlaudStateError(ValueError):
    """`state.json` cannot be read safely: the backfill stops (fail closed).

    The message names the rule broken, never a value from the file.
    """


@dataclass(frozen=True, slots=True)
class PlaudRecord:
    """One usable `state.json` record: the folder it names and what it binds it to."""

    index: int
    status: str
    folder: str
    file_name: str | None
    meeting_id: str | None
    series_id: str | None
    recording: TranscriptRecording | None


@dataclass(frozen=True, slots=True)
class PlaudState:
    """The parsed `state.json`: its usable records and the records it skipped, by index."""

    schema_version: int
    records: tuple[PlaudRecord, ...]
    record_count: int
    skipped: tuple[Mapping[str, object], ...] = ()

    def committed_meeting_records(self) -> tuple[PlaudRecord, ...]:
        return tuple(r for r in self.records if r.status == _COMMITTED and r.meeting_id)

    def committed_series_records(self) -> tuple[PlaudRecord, ...]:
        return tuple(
            r for r in self.records if r.status == _COMMITTED and not r.meeting_id and r.series_id
        )


def _refuse_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for key, value in pairs:
        if key in document:
            raise PlaudStateError("state.json repeats a key within one object")
        document[key] = value
    return document


def _refuse_constant(_name: str) -> object:
    raise PlaudStateError("state.json holds a non-finite number")


def _first(record: Mapping[str, object], *keys: str) -> object:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _folder_of(path: str) -> tuple[str, str | None] | None:
    """`(folder, file)` of a `My PA/Meetings/<folder>[/<file>]` path, or `None`."""
    if not path.startswith(PLAUD_PATH_PREFIX) or not _CONTROL_CHARACTERS.isdisjoint(path):
        return None
    parts = path[len(PLAUD_PATH_PREFIX) :].strip("/").split("/")
    if not 1 <= len(parts) <= 2 or any(part in {"", ".", ".."} for part in parts):
        return None
    if len(parts) == 2 and parts[1] not in TRANSCRIPT_FILE_NAMES:
        # A path to some other file of the folder (a summary): the folder still names it.
        return parts[0], None
    return parts[0], (parts[1] if len(parts) == 2 else None)


def _identifier(value: object, kind: IdKind) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return validate_identifier(value, kind)
    except InvalidIdentifierError:
        return None


def _state_recording(record: Mapping[str, object], key: str | None) -> TranscriptRecording | None:
    stated: dict[str, object] = {"source": "plaud"}
    recording_id = _first(record, "source_recording_id", "recording_id", "file_id")
    if recording_id is None and key is not None:
        recording_id = key
    for name, value in (
        ("source_recording_id", recording_id),
        ("source_version", _first(record, "source_version", "version")),
        ("started_at", _first(record, "started_at", "start_time")),
        ("duration_ms", _first(record, "duration_ms")),
        ("language", _first(record, "language")),
    ):
        if value is not None:
            stated[name] = value
    try:
        return TranscriptRecording.from_mapping(stated)
    except MeetingRecordError:
        return None


def _state_record(index: int, key: str | None, value: object) -> PlaudRecord | Mapping[str, object]:
    """A usable record, or the reason (`{"index", "issue"}`) it was skipped."""
    if not isinstance(value, dict):
        return {"index": index, "issue": "not_an_object"}
    status = value.get("status")
    if not isinstance(status, str):
        return {"index": index, "issue": "status"}
    path = value.get("path")
    if not isinstance(path, str):
        return {"index": index, "issue": "path"}
    located = _folder_of(path)
    if located is None:
        return {"index": index, "issue": "path_outside_meetings"}
    meeting_raw = value.get("meeting_id")
    meeting_id = _identifier(meeting_raw, IdKind.MEETING)
    if meeting_raw is not None and meeting_id is None:
        return {"index": index, "issue": "meeting_id"}
    series_raw = value.get("series_id")
    series_id = _identifier(series_raw, IdKind.MEETING_SERIES)
    if series_raw is not None and series_id is None:
        return {"index": index, "issue": "series_id"}
    return PlaudRecord(
        index=index,
        status=status,
        folder=located[0],
        file_name=located[1],
        meeting_id=meeting_id,
        series_id=series_id,
        recording=_state_recording(value, key),
    )


def parse_plaud_state(data: bytes) -> PlaudState:
    """`state.json`, read defensively (module docstring), or `PlaudStateError`."""
    if len(data) > MAX_STATE_BYTES:
        raise PlaudStateError("state.json exceeds the backfill's size bound")
    try:
        text = data.decode("utf-8", errors="strict")
        document = json.loads(
            text, object_pairs_hook=_refuse_duplicates, parse_constant=_refuse_constant
        )
    except PlaudStateError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise PlaudStateError("state.json is not well-formed UTF-8 JSON") from None
    if not isinstance(document, dict):
        raise PlaudStateError("state.json is not one JSON object")
    version = _first(document, "schema_version", "schema")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version not in PLAUD_STATE_SCHEMA_VERSIONS
    ):
        raise PlaudStateError(
            "state.json has an unknown schema version; this backfill reads "
            f"{sorted(PLAUD_STATE_SCHEMA_VERSIONS)} only"
        )
    raw = document.get("records")
    items: list[tuple[str | None, object]]
    if isinstance(raw, list):
        items = [(None, value) for value in raw]
    elif isinstance(raw, dict):
        items = [(str(key), value) for key, value in raw.items()]
    else:
        raise PlaudStateError("state.json has no records list or object")
    if len(items) > MAX_STATE_RECORDS:
        raise PlaudStateError("state.json holds more records than the backfill's bound")
    records: list[PlaudRecord] = []
    skipped: list[Mapping[str, object]] = []
    for index, (key, value) in enumerate(items):
        parsed = _state_record(index, key, value)
        if isinstance(parsed, PlaudRecord):
            records.append(parsed)
        else:
            skipped.append(parsed)
    return PlaudState(
        schema_version=version,
        records=tuple(records),
        record_count=len(items),
        skipped=tuple(skipped),
    )


# ------------------------------------------------------------------------ matcher


def folder_date_title(name: str) -> tuple[date, str] | None:
    """`(date, title)` of a `YYYYMMDD-<title>` folder name, or `None`."""
    match = _FOLDER.match(name)
    if match is None or not match.group(2).strip():
        return None
    try:
        on = datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None
    return on, match.group(2)


def normalize_title(title: str, on: date | None = None) -> str:
    """A title as the matcher compares it.

    NFKC, casefolded; a leading `MM-DD` (or `M/D`, `MM.DD`) equal to `on` -- the
    date the folder prefix already carries, repeated in the title -- removed;
    every run of punctuation, symbols and whitespace one space; trimmed.
    """
    folded = unicodedata.normalize("NFKC", title).casefold()
    if on is not None:
        prefix = _DATE_PREFIX.match(folded)
        if prefix is not None and (int(prefix.group(1)), int(prefix.group(2))) == (
            on.month,
            on.day,
        ):
            folded = folded[prefix.end() :]
    return _NOT_WORD.sub(" ", folded).strip()


def _local_date(moment: datetime) -> date:
    return ensure_utc(moment).astimezone(_ZONE).date()


@dataclass(frozen=True, slots=True)
class MatchResult:
    """The matcher's answer for one folder."""

    status: BackfillStatus
    basis: str | None
    meeting_id: str | None
    candidates: tuple[MeetingMatchCandidate, ...]


def match_folder(
    on: date,
    title: str,
    meetings: Sequence[MeetingMatchCandidate],
    *,
    series_ids: frozenset[str] = frozenset(),
) -> MatchResult:
    """Bind a folder to exactly one Meeting or to none (module docstring).

    `unmatched` carries every Meeting of that date as its candidates (what the
    operator reviews); `ambiguous` the ones that matched.
    """
    same_day = tuple(m for m in meetings if _local_date(m.start_at) == on)
    if series_ids:
        in_series = tuple(m for m in same_day if m.meeting_series_id in series_ids)
        if len(in_series) == 1:
            return MatchResult(
                BackfillStatus.PROPOSED, "series_date", in_series[0].meeting_id, in_series
            )
        if in_series:
            same_day = in_series
    wanted = normalize_title(title, on)
    matched = tuple(
        m
        for m in same_day
        if wanted
        and (
            normalize_title(m.title, on) == wanted
            or (
                m.meeting_series_id is not None
                and m.series_title is not None
                and normalize_title(m.series_title, on) == wanted
            )
        )
    )
    if len(matched) == 1:
        return MatchResult(BackfillStatus.PROPOSED, "date_title", matched[0].meeting_id, matched)
    if matched:
        return MatchResult(BackfillStatus.AMBIGUOUS, "date_title", None, matched)
    return MatchResult(BackfillStatus.UNMATCHED, None, None, same_day)


# --------------------------------------------------------------------------- plan


@dataclass(frozen=True, slots=True)
class FolderScan:
    """One `YYYYMMDD-<title>` folder as the composition read it.

    `data` is the chosen file's bytes (bounded by the caller to
    `MAX_TRANSCRIPT_BYTES`); `error` a closed code when there is no usable file
    (`no_transcript`, `unsupported_entry`, `too_large`, `read`).
    """

    name: str
    file_name: str | None = None
    data: bytes | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class BackfillEntry:
    """One folder's line of the plan and the report. Never transcript text."""

    path: str
    file: str | None
    status: str
    sha256: str | None = None
    size_bytes: int | None = None
    format: str | None = None
    utterance_count: int | None = None
    binding_source: BindingSource | None = None
    match_basis: str | None = None
    meeting_id: str | None = None
    duplicate_of: str | None = None
    candidates: tuple[MeetingMatchCandidate, ...] = ()
    recording: TranscriptRecording | None = None
    recording_origin: str | None = None
    result: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class BackfillPlan:
    """Every folder's entry (by name), and what `state.json` named that no folder holds."""

    entries: tuple[BackfillEntry, ...]
    ignored: tuple[str, ...] = ()
    state: PlaudState | None = None
    state_without_folder: tuple[Mapping[str, object], ...] = field(default=())


def _front_matter_recording(text: str) -> TranscriptRecording | None:
    lines = text.lstrip("﻿").replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    stated: dict[str, object] = {"source": "plaud"}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, separator, value = line.partition(":")
        key, value = key.strip(), value.strip().strip("\"'")
        if not separator or not value or line[:1].isspace():
            continue
        if key == "source_recording_id":
            stated[key] = value
        elif key in {"source_version", "duration_ms"} and value.isdecimal():
            stated[key] = int(value)
        elif key in {"started_at", "language"}:
            stated[key] = value
    if len(stated) == 1:
        return None
    try:
        return TranscriptRecording.from_mapping(stated)
    except MeetingRecordError:
        return None


def _examined(scan: FolderScan) -> tuple[BackfillEntry, str | None]:
    """The entry of one folder before binding, and its decoded text (kept only to plan)."""
    if scan.error is not None or scan.data is None or scan.file_name is None:
        return BackfillEntry(scan.name, scan.file_name, _error(scan.error or "no_transcript")), None
    data = scan.data
    entry = BackfillEntry(
        path=scan.name,
        file=scan.file_name,
        status=BackfillStatus.PROPOSED,
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
    )
    if len(data) > MAX_TRANSCRIPT_BYTES:
        return replace(entry, status=_error("too_large")), None
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return replace(entry, status=_error("encoding")), None
    if "\x00" in text:
        # The attach refuses NUL (Postgres TEXT cannot hold it) as `encoding`.
        return replace(entry, status=_error("encoding")), None
    if len(text) > MAX_TRANSCRIPT_CHARACTERS:
        return replace(entry, status=_error("too_large")), None
    try:
        parsed = parse_transcript(text)
    except TranscriptFormatError:
        return replace(entry, status=BackfillStatus.FORMAT_ERROR), None
    return (
        replace(entry, format=parsed.format.value, utterance_count=parsed.utterance_count),
        text,
    )


def _canonical_order(entry: BackfillEntry, bound: frozenset[str]) -> tuple[int, int, str]:
    return (
        0 if entry.path in bound else 1,
        0 if entry.file == TRANSCRIPT_FILE_NAMES[0] else 1,
        entry.path,
    )


def plan_backfill(
    folders: Sequence[FolderScan],
    meetings: Sequence[MeetingMatchCandidate],
    *,
    state: PlaudState | None = None,
    ignored: Sequence[str] = (),
) -> BackfillPlan:
    """Decide every folder (module docstring). Pure; nothing is bound outside the plan."""
    known = {meeting.meeting_id for meeting in meetings}
    by_folder: dict[str, list[PlaudRecord]] = {}
    series_by_folder: dict[str, set[str]] = {}
    if state is not None:
        for record in state.committed_meeting_records():
            by_folder.setdefault(record.folder, []).append(record)
        for record in state.committed_series_records():
            if record.series_id is not None:
                series_by_folder.setdefault(record.folder, set()).add(record.series_id)
    bound = frozenset(by_folder)

    examined: list[tuple[BackfillEntry, str | None]] = [
        _examined(scan) for scan in sorted(folders, key=lambda scan: scan.name)
    ]
    # Dedupe by SHA-256 across folders, onto the canonical one.
    groups: dict[str, list[BackfillEntry]] = {}
    for entry, _text in examined:
        if entry.sha256 is not None:
            groups.setdefault(entry.sha256, []).append(entry)
    canonical: dict[str, str] = {}
    conflicted: dict[str, tuple[str, ...]] = {}
    for members in groups.values():
        committed = sorted(
            {
                record.meeting_id
                for member in members
                for record in by_folder.get(member.path, ())
                if record.meeting_id
            }
        )
        if len(committed) > 1:
            # Committed records bind identical bytes to different Meetings:
            # collapsing would silently pick one, so the whole group is ambiguous.
            for member in members:
                conflicted[member.path] = tuple(committed)
            continue
        chosen = min(members, key=lambda entry: _canonical_order(entry, bound))
        for member in members:
            if member.path != chosen.path:
                canonical[member.path] = chosen.path

    by_id = {meeting.meeting_id: meeting for meeting in meetings}
    entries: list[BackfillEntry] = []
    for entry, text in examined:
        if entry.path in conflicted:
            entries.append(
                replace(
                    entry,
                    status=BackfillStatus.AMBIGUOUS,
                    binding_source=BindingSource.PLAUD_STATE,
                    candidates=tuple(by_id[i] for i in conflicted[entry.path] if i in by_id),
                )
            )
            continue
        if entry.path in canonical:
            entries.append(
                replace(
                    entry,
                    status=BackfillStatus.DUPLICATE_OF,
                    duplicate_of=canonical[entry.path],
                )
            )
            continue
        if entry.status != BackfillStatus.PROPOSED or text is None:
            entries.append(entry)
            continue
        entries.append(_bound_entry(entry, text, by_folder, series_by_folder, meetings, known))

    present = {scan.name for scan in folders}
    without: list[Mapping[str, object]] = []
    if state is not None:
        for record in state.committed_meeting_records():
            if record.folder not in present:
                without.append(
                    {
                        "index": record.index,
                        "folder": record.folder,
                        "meeting_id": record.meeting_id,
                    }
                )
    return BackfillPlan(
        entries=tuple(entries),
        ignored=tuple(sorted(ignored)),
        state=state,
        state_without_folder=tuple(without),
    )


def _bound_entry(
    entry: BackfillEntry,
    text: str,
    by_folder: Mapping[str, list[PlaudRecord]],
    series_by_folder: Mapping[str, set[str]],
    meetings: Sequence[MeetingMatchCandidate],
    known: set[str],
) -> BackfillEntry:
    """Bind one canonical, parsed folder and choose its recording fields."""
    records = by_folder.get(entry.path, [])
    front = _front_matter_recording(text)
    stated = next((r.recording for r in records if r.recording is not None), None)
    recording, origin = (
        (stated, "plaud_state")
        if stated is not None
        else (front, "front_matter")
        if front is not None
        else (TranscriptRecording(source="backfill"), "minimal")
    )
    entry = replace(entry, recording=recording, recording_origin=origin)
    if records:
        meeting_ids = sorted({r.meeting_id for r in records if r.meeting_id})
        by_id = {m.meeting_id: m for m in meetings}
        if len(meeting_ids) > 1:
            return replace(
                entry,
                status=BackfillStatus.AMBIGUOUS,
                binding_source=BindingSource.PLAUD_STATE,
                candidates=tuple(by_id[i] for i in meeting_ids if i in by_id),
            )
        (meeting_id,) = meeting_ids
        if meeting_id not in known:
            return replace(
                entry,
                status=BackfillStatus.MEETING_MISSING,
                binding_source=BindingSource.PLAUD_STATE,
                meeting_id=meeting_id,
            )
        return replace(
            entry,
            status=BackfillStatus.PROPOSED,
            binding_source=BindingSource.PLAUD_STATE,
            match_basis="committed",
            meeting_id=meeting_id,
            candidates=(by_id[meeting_id],),
        )
    named = folder_date_title(entry.path)
    if named is None:
        return replace(entry, status=_error("folder_name"))
    result = match_folder(
        named[0],
        named[1],
        meetings,
        series_ids=frozenset(series_by_folder.get(entry.path, ())),
    )
    return replace(
        entry,
        status=result.status,
        binding_source=BindingSource.MATCHER,
        match_basis=result.basis,
        meeting_id=result.meeting_id,
        candidates=result.candidates,
    )


# -------------------------------------------------------------------------- apply


@dataclass(frozen=True, slots=True)
class AttachOutcome:
    """One attach's answer: `applied`, `no_op` or `error:<code>`, and the receipt's ids."""

    status: str
    transcript_id: str | None = None
    version_number: int | None = None
    details: tuple[str, ...] = ()


def _recording_document(recording: TranscriptRecording) -> dict[str, object]:
    document: dict[str, object] = {"source": recording.source}
    if recording.source_recording_id is not None:
        document["source_recording_id"] = recording.source_recording_id
    if recording.source_version is not None:
        document["source_version"] = recording.source_version
    if recording.started_at is not None:
        document["started_at"] = format_rfc3339(ensure_utc(recording.started_at))
    if recording.duration_ms is not None:
        document["duration_ms"] = recording.duration_ms
    if recording.language is not None:
        document["language"] = recording.language
    return document


def attach_payload(entry: BackfillEntry) -> dict[str, object]:
    """The `meetings.transcript.attach` payload of a proposed entry.

    `workspace_path` is relative to the Meetings prefix, as the attach reads it;
    `format` is the one the plan detected; absent recording fields are omitted
    rather than sent as null.
    """
    if (
        entry.status != BackfillStatus.PROPOSED
        or entry.meeting_id is None
        or entry.file is None
        or entry.sha256 is None
        or entry.size_bytes is None
        or entry.format is None
    ):
        raise ValueError("only a proposed entry is attached")
    payload: dict[str, object] = {
        "meeting_id": entry.meeting_id,
        "workspace_path": f"{entry.path}/{entry.file}",
        "sha256": entry.sha256,
        "size_bytes": entry.size_bytes,
        "format": entry.format,
    }
    if entry.recording is not None:
        payload["recording"] = _recording_document(entry.recording)
    return payload


def apply_plan(
    plan: BackfillPlan, attach: Callable[[Mapping[str, object]], AttachOutcome]
) -> BackfillPlan:
    """Attach every `proposed` entry, in name order; nothing else is touched.

    Each entry takes the attach's answer as its status (`applied`, `no_op` or
    `error:<code>`) and its receipt ids; an entry that is not proposed is
    carried over unchanged.
    """
    entries: list[BackfillEntry] = []
    for entry in plan.entries:
        if entry.status != BackfillStatus.PROPOSED:
            entries.append(entry)
            continue
        outcome = attach(attach_payload(entry))
        result: dict[str, object] = {}
        if outcome.transcript_id is not None:
            result["transcript_id"] = outcome.transcript_id
        if outcome.version_number is not None:
            result["version_number"] = outcome.version_number
        if outcome.details:
            result["details"] = list(outcome.details)
        entries.append(replace(entry, status=outcome.status, result=result or None))
    return replace(plan, entries=tuple(entries))


# ------------------------------------------------------------------------- report


def _candidate(meeting: MeetingMatchCandidate) -> dict[str, object]:
    return {
        "meeting_id": meeting.meeting_id,
        "title": meeting.title,
        "start_at": format_rfc3339(ensure_utc(meeting.start_at)),
        "local_date": _local_date(meeting.start_at).isoformat(),
        "status": meeting.status,
        "meeting_series_id": meeting.meeting_series_id,
        "series_title": meeting.series_title,
    }


def _entry_document(entry: BackfillEntry) -> dict[str, object]:
    return {
        "path": entry.path,
        "file": entry.file,
        "sha256": entry.sha256,
        "size_bytes": entry.size_bytes,
        "format": entry.format,
        "utterance_count": entry.utterance_count,
        "binding_source": None if entry.binding_source is None else entry.binding_source.value,
        "match_basis": entry.match_basis,
        "meeting_id": entry.meeting_id,
        "status": str(entry.status),
        "duplicate_of": entry.duplicate_of,
        "candidates": [_candidate(meeting) for meeting in entry.candidates],
        "recording_origin": entry.recording_origin,
        "recording": None if entry.recording is None else _recording_document(entry.recording),
        "result": None if entry.result is None else dict(entry.result),
    }


def report_document(
    plan: BackfillPlan,
    *,
    mode: str,
    generated_at: datetime,
    meetings_dir: str,
    target: Mapping[str, object],
) -> dict[str, Any]:
    """The JSON report: deterministic but for `generated_at`; never transcript text."""
    statuses: dict[str, int] = {}
    for entry in plan.entries:
        statuses[str(entry.status)] = statuses.get(str(entry.status), 0) + 1
    state: dict[str, object] | None = None
    if plan.state is not None:
        state = {
            "schema_version": plan.state.schema_version,
            "records": plan.state.record_count,
            "committed_with_meeting": len(plan.state.committed_meeting_records()),
            "committed_series_only": len(plan.state.committed_series_records()),
            "skipped": [dict(item) for item in plan.state.skipped],
            "committed_without_folder": [dict(item) for item in plan.state_without_folder],
        }
    return {
        "report_version": REPORT_VERSION,
        "mode": mode,
        "generated_at": format_rfc3339(ensure_utc(generated_at)),
        "meetings_dir": meetings_dir,
        "folder_timezone": FOLDER_TIMEZONE,
        "target": dict(target),
        "state": state,
        "folders": [_entry_document(entry) for entry in plan.entries],
        "ignored_entries": list(plan.ignored),
        "totals": {
            "folders": len(plan.entries),
            "duplicates_collapsed": statuses.get(BackfillStatus.DUPLICATE_OF.value, 0),
            "by_status": dict(sorted(statuses.items())),
        },
    }
