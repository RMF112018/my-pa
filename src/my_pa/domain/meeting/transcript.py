"""PREPLOOP WP1: the Meeting transcript and the Meeting record, provider-neutral.

Pure domain: nothing here persists, reads a file, mints an identifier or reads a
clock. It fixes what a transcript *is* so the persistence, the attach and the
record read (and WP1's operator backfill, which reuses `parse_transcript`
unchanged) cannot disagree about it:

* the closed transcript formats and the one parser that detects and reads them;
* the bounds a transcript is held to (`MAX_TRANSCRIPT_CHARACTERS`,
  `MAX_TRANSCRIPT_BYTES`);
* the normalized attach and record-read request values;
* the `record_state` rule;
* a closed error family whose only payload is a field *token*, never a value.

**The three formats** (Manager facts, 2026-12-04; `plaud-client-prompt.md` section 3):

* `timestamped_md_v1` -- YAML front matter (`---` ... `---`) naming
  `format: timestamped_md_v1`, then one utterance per line,
  `[hh:mm:ss] Speaker: text`, hours always present;
* `legacy_headed` -- Markdown headings (`# Title`, `### Transcript`) before the
  first utterance, then `[mm:ss] Name: text` lines (minutes may exceed 59) or
  `[hh:mm:ss] Name: text` lines, usually separated by blank lines;
* `legacy_bare` -- no front matter and no heading: bare
  `[hh:mm:ss] Speaker N: text` lines (or `[mm:ss]`).

**Decided rules** (each pinned by `tests/unit/test_meeting_transcript_parser.py`):

* A leading byte-order mark (U+FEFF) is dropped; CRLF and a lone CR are LF.
* Blank lines are ignored everywhere (between utterances and trailing).
* A non-blank line that is not an utterance, after the first utterance, is a
  **continuation**: it is appended to the previous utterance's text with one
  LF. In `legacy_headed` a heading line is skipped wherever it appears; before
  the first utterance any non-heading line of a `legacy_headed` file is
  preamble and ignored. In `timestamped_md_v1` and `legacy_bare` nothing may
  precede the first utterance.
* An utterance's speaker is the text before its first `:`, trimmed, when that
  is 1..`MAX_SPEAKER_CHARACTERS` characters; a line with no such prefix (a
  *missing speaker*) is still an utterance, with `speaker=None` and the whole
  remainder as text. The text may be empty.
* `timestamped_md_v1` requires `[hh:mm:ss]` (hours present) on every
  utterance; a `[mm:ss]` line there is a format error. Minutes and seconds of
  `hh:mm:ss` are 00..59; the leading field of `mm:ss` is any count of minutes.
* `last_offset_seconds` is the **largest** offset (a transcript whose stamps
  are not monotonic still reports how far it reaches).
* An empty (or whitespace-only) file, a file with no utterance, front matter
  that is unterminated or names another format, and anything else is
  `TranscriptFormatError` -- `invalid_request` / `transcript_format`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.common.time import NaiveDatetimeError, ensure_utc

__all__ = [
    "DEFAULT_TRANSCRIPT_LIMIT",
    "MAX_RECORD_MEETINGS",
    "MAX_SPEAKER_CHARACTERS",
    "MAX_TRANSCRIPT_BYTES",
    "MAX_TRANSCRIPT_CHARACTERS",
    "MAX_TRANSCRIPT_LIMIT",
    "MAX_TRANSCRIPT_PATH_BYTES",
    "MEETING_RECORD_READY_FIELDS",
    "MeetingRecordError",
    "MeetingRecordField",
    "MeetingRecordInvalidError",
    "MeetingRecordState",
    "ParsedTranscript",
    "RecordReadRequest",
    "TranscriptAttachRequest",
    "TranscriptFormat",
    "TranscriptFormatError",
    "TranscriptRecording",
    "TranscriptTooLargeError",
    "Utterance",
    "check_declared_format",
    "parse_transcript",
    "record_state",
    "transcript_slice",
]

# -------------------------------------------------------------------------- bounds

#: The transcript text snapshot an attach stores, in code points. A 60-minute
#: meeting transcribes to roughly 60,000 characters, so this admits well over
#: a day of speech; a file whose decoded text is longer is `too_large`.
MAX_TRANSCRIPT_CHARACTERS: Final = 2_000_000
#: The byte cap consistent with it: a UTF-8 code point is at most 4 bytes, so a
#: file this size can hold every admissible text, and a larger file is refused
#: `too_large` before a byte of it is read (its size is known from the stat).
MAX_TRANSCRIPT_BYTES: Final = 4 * MAX_TRANSCRIPT_CHARACTERS
#: `workspace_path` (relative to the Meetings prefix), in UTF-8 bytes. The files
#: workspace's own path bound applies to the composed path as well.
MAX_TRANSCRIPT_PATH_BYTES: Final = 1024
#: A speaker label (`Speaker 2`, `Bobby Fetting`), in code points.
MAX_SPEAKER_CHARACTERS: Final = 100
#: `meetings.record.read`: at most this many Meetings per call.
MAX_RECORD_MEETINGS: Final = 10
#: `meetings.record.read`: the transcript characters returned per Meeting when
#: `transcript_limit` is omitted, and the most a caller may ask for. Ten
#: Meetings at the maximum, each with a full 100,000-character note, stay
#: under three million characters.
DEFAULT_TRANSCRIPT_LIMIT: Final = 50_000
MAX_TRANSCRIPT_LIMIT: Final = 200_000

#: The `changed_fields` vocabulary of a record-ready event: what advanced.
MEETING_RECORD_READY_FIELDS: Final = frozenset({"notes", "transcript"})


class TranscriptFormat(StrEnum):
    """The closed transcript formats (module docstring)."""

    TIMESTAMPED_MD_V1 = "timestamped_md_v1"
    LEGACY_HEADED = "legacy_headed"
    LEGACY_BARE = "legacy_bare"


class MeetingRecordState(StrEnum):
    """What a Meeting's record holds: both halves, one, or neither."""

    READY = "ready"
    NOTES_ONLY = "notes_only"
    TRANSCRIPT_ONLY = "transcript_only"
    EMPTY = "empty"


def record_state(*, has_notes: bool, has_transcript: bool) -> MeetingRecordState:
    """`ready` when the Meeting has a notes head and a current transcript."""
    if has_notes and has_transcript:
        return MeetingRecordState.READY
    if has_notes:
        return MeetingRecordState.NOTES_ONLY
    if has_transcript:
        return MeetingRecordState.TRANSCRIPT_ONLY
    return MeetingRecordState.EMPTY


# ------------------------------------------------------------------ error family


class MeetingRecordField(StrEnum):
    """The closed field tokens a Meeting record error carries.

    Every value is a `SafeDetail` value, so the application's translation is a
    lookup and never a new token.
    """

    MEETING_ID = "meeting_id"
    MEETING_IDS = "meeting_ids"
    MEETING_IDS_COUNT = "meeting_ids_count"
    MEETING_IDS_DUPLICATE = "meeting_ids_duplicate"
    MEETING_IDS_FORMAT = "meeting_ids_format"
    KNOWN_BEFORE = "known_before"
    WORKSPACE_PATH = "workspace_path"
    SHA256 = "sha256"
    SIZE_BYTES = "size_bytes"
    TRANSCRIPT_FORMAT = "transcript_format"
    RECORDING = "recording"
    TRANSCRIPT_OFFSET = "transcript_offset"
    TRANSCRIPT_LIMIT = "transcript_limit"
    ENCODING = "encoding"
    TOO_LARGE = "too_large"


class MeetingRecordError(ValueError):
    """Base of the closed Meeting record error family: a field token, nothing else."""

    _summary: str = "meeting record request refused"

    def __init__(self, field: MeetingRecordField) -> None:
        self.field: MeetingRecordField = MeetingRecordField(field)
        super().__init__(f"{self._summary}: {self.field.value}")


class MeetingRecordInvalidError(MeetingRecordError):
    """A malformed or out-of-bounds field: `invalid_request`."""

    _summary = "invalid meeting record request"


class TranscriptFormatError(MeetingRecordInvalidError):
    """The text is not one of the three formats, or not the declared one."""

    _summary = "unrecognised transcript format"

    def __init__(self, field: MeetingRecordField = MeetingRecordField.TRANSCRIPT_FORMAT) -> None:
        super().__init__(field)


class TranscriptTooLargeError(MeetingRecordInvalidError):
    """The file or its text exceeds the transcript bounds: `invalid_request` / `too_large`."""

    _summary = "transcript too large"

    def __init__(self, field: MeetingRecordField = MeetingRecordField.TOO_LARGE) -> None:
        super().__init__(field)


def _invalid(field: MeetingRecordField) -> MeetingRecordInvalidError:
    return MeetingRecordInvalidError(field)


# ------------------------------------------------------------------------ parser


@dataclass(frozen=True, slots=True)
class Utterance:
    """One transcript line: seconds from the recording's start, speaker, text."""

    offset_seconds: int
    speaker: str | None
    text: str


@dataclass(frozen=True, slots=True)
class ParsedTranscript:
    """What `parse_transcript` read: the detected format and the utterances."""

    format: TranscriptFormat
    utterances: tuple[Utterance, ...]

    @property
    def utterance_count(self) -> int:
        return len(self.utterances)

    @property
    def last_offset_seconds(self) -> int:
        return max(utterance.offset_seconds for utterance in self.utterances)


#: `[hh:mm:ss]` (hours 1+ digits) or `[mm:ss]` (minutes 1+ digits), then the rest.
_UTTERANCE: Final = re.compile(
    r"\A\[(?:(?P<h>\d{1,4}):(?P<hm>[0-5]\d)|(?P<m>\d{1,5})):(?P<s>[0-5]\d)\][ \t]*(?P<rest>.*)\Z"
)
_HEADING: Final = re.compile(r"\A#{1,6}(?:[ \t]|\Z)")
_FRONT_MATTER_FENCE: Final = "---"
_V1_FORMAT_LINE: Final = re.compile(r"\Aformat:[ \t]*[\"']?timestamped_md_v1[\"']?[ \t]*\Z")
_FORMAT_KEY: Final = re.compile(r"\Aformat:")


@dataclass(frozen=True, slots=True)
class _Stamp:
    offset_seconds: int
    has_hours: bool
    rest: str


def _stamp(line: str) -> _Stamp | None:
    match = _UTTERANCE.match(line)
    if match is None:
        return None
    seconds = int(match.group("s"))
    if match.group("h") is not None:
        offset = int(match.group("h")) * 3600 + int(match.group("hm")) * 60 + seconds
        return _Stamp(offset, True, match.group("rest"))
    return _Stamp(int(match.group("m")) * 60 + seconds, False, match.group("rest"))


def _utterance(stamp: _Stamp) -> Utterance:
    rest = stamp.rest
    head, separator, tail = rest.partition(":")
    speaker = head.strip()
    if separator and 1 <= len(speaker) <= MAX_SPEAKER_CHARACTERS and "[" not in speaker:
        return Utterance(stamp.offset_seconds, speaker, tail.strip())
    return Utterance(stamp.offset_seconds, None, rest.strip())


def _lines(text: str) -> list[str]:
    if text.startswith("﻿"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _body(
    lines: Sequence[str],
    *,
    require_hours: bool,
    skip_headings: bool,
    allow_preamble: bool,
) -> tuple[Utterance, ...]:
    """The utterances of `lines` under one format's rules (module docstring)."""
    found: list[Utterance] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if skip_headings and _HEADING.match(line):
            continue
        stamp = _stamp(line)
        if stamp is not None:
            if require_hours and not stamp.has_hours:
                raise TranscriptFormatError()
            found.append(_utterance(stamp))
            continue
        if not found:
            if allow_preamble:
                continue
            raise TranscriptFormatError()
        previous = found[-1]
        joined = f"{previous.text}\n{line}" if previous.text else line
        found[-1] = Utterance(previous.offset_seconds, previous.speaker, joined)
    if not found:
        raise TranscriptFormatError()
    return tuple(found)


def parse_transcript(text: str) -> ParsedTranscript:
    """Detect the format of `text` and read its utterances, or `TranscriptFormatError`.

    Pure and total over `str`: the operator backfill calls it on the same text
    an attach decodes.
    """
    if not isinstance(text, str):
        raise TranscriptFormatError()
    lines = _lines(text)
    first = next((index for index, line in enumerate(lines) if line.strip()), None)
    if first is None:
        raise TranscriptFormatError()
    if lines[first].strip() == _FRONT_MATTER_FENCE:
        closing = next(
            (
                index
                for index in range(first + 1, len(lines))
                if lines[index].strip() == _FRONT_MATTER_FENCE
            ),
            None,
        )
        if closing is None:
            raise TranscriptFormatError()
        front = [line.strip() for line in lines[first + 1 : closing]]
        declared = [line for line in front if _FORMAT_KEY.match(line)]
        if len(declared) != 1 or not _V1_FORMAT_LINE.match(declared[0]):
            raise TranscriptFormatError()
        utterances = _body(
            lines[closing + 1 :], require_hours=True, skip_headings=False, allow_preamble=False
        )
        return ParsedTranscript(TranscriptFormat.TIMESTAMPED_MD_V1, utterances)
    leading = lines[first].strip()
    if _HEADING.match(leading):
        utterances = _body(
            lines[first:], require_hours=False, skip_headings=True, allow_preamble=True
        )
        return ParsedTranscript(TranscriptFormat.LEGACY_HEADED, utterances)
    if _stamp(leading) is not None:
        utterances = _body(
            lines[first:], require_hours=False, skip_headings=False, allow_preamble=False
        )
        return ParsedTranscript(TranscriptFormat.LEGACY_BARE, utterances)
    raise TranscriptFormatError()


def check_declared_format(declared: TranscriptFormat, parsed: ParsedTranscript) -> None:
    """A declared format that is not the detected one is refused, not recorded over.

    The caller's `format` is an assertion about the file it hashed. A mismatch
    means the wrong file, or a client that mislabels what it publishes; storing
    the detected format instead would hide exactly that defect, so the attach
    answers `invalid_request` / `transcript_format` and stores nothing. The
    operator backfill parses first and declares what it detected.
    """
    if parsed.format is not declared:
        raise TranscriptFormatError()


# ------------------------------------------------------------------- requests

_HEX64: Final = re.compile(r"\A[0-9a-f]{64}\Z")
_SOURCE: Final = re.compile(r"\A[a-z][a-z0-9_]{0,31}\Z")
_LANGUAGE: Final = re.compile(r"\A[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8}){0,4}\Z")
_OPAQUE: Final = re.compile(r"\A[\x21-\x7e]{1,256}\Z")
#: A JSON-safe integer bound for `source_version` and `duration_ms`.
_MAX_SAFE_INTEGER: Final = 2**53 - 1
_RECORDING_KEYS: Final = frozenset(
    {"source", "source_recording_id", "source_version", "started_at", "duration_ms", "language"}
)


def _meeting_id(value: object, field: MeetingRecordField) -> str:
    if not isinstance(value, str):
        raise _invalid(field)
    try:
        return validate_identifier(value, IdKind.MEETING)
    except InvalidIdentifierError:
        raise _invalid(field) from None


def _non_negative(value: object, field: MeetingRecordField, *, ceiling: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= ceiling:
        raise _invalid(field)
    return value


@dataclass(frozen=True, slots=True)
class TranscriptRecording:
    """The recording a transcript came from, as the publishing client states it.

    Every field but `source` is optional, so a transcript published before the
    client recorded them (the operator backfill's legacy folders) still attaches.
    Stored as stated; nothing here is used to find or read anything.
    """

    source: str
    source_recording_id: str | None = None
    source_version: int | None = None
    started_at: datetime | None = None
    duration_ms: int | None = None
    language: str | None = None

    @classmethod
    def from_mapping(cls, value: object) -> TranscriptRecording:
        """The `recording` argument, validated, or a refusal naming `recording`."""
        field = MeetingRecordField.RECORDING
        if not isinstance(value, dict) or not set(value) <= _RECORDING_KEYS:
            raise _invalid(field)
        source = value.get("source")
        if not isinstance(source, str) or not _SOURCE.match(source):
            raise _invalid(field)
        recording_id = value.get("source_recording_id")
        if recording_id is not None and (
            not isinstance(recording_id, str) or not _OPAQUE.match(recording_id)
        ):
            raise _invalid(field)
        version = value.get("source_version")
        if version is not None:
            version = _non_negative(version, field, ceiling=_MAX_SAFE_INTEGER)
        duration = value.get("duration_ms")
        if duration is not None:
            duration = _non_negative(duration, field, ceiling=_MAX_SAFE_INTEGER)
        language = value.get("language")
        if language is not None and (
            not isinstance(language, str) or not _LANGUAGE.match(language)
        ):
            raise _invalid(field)
        started = value.get("started_at")
        started_at: datetime | None = None
        if started is not None:
            if isinstance(started, str):
                try:
                    started = datetime.fromisoformat(started)
                except ValueError:
                    raise _invalid(field) from None
            if not isinstance(started, datetime):
                raise _invalid(field)
            try:
                started_at = ensure_utc(started)
            except NaiveDatetimeError:
                raise _invalid(field) from None
        return cls(
            source=source,
            source_recording_id=recording_id,
            source_version=version,
            started_at=started_at,
            duration_ms=duration,
            language=language,
        )


def _workspace_path(value: object) -> str:
    """`workspace_path` as stated: a bounded string. The files plane judges its shape."""
    if not isinstance(value, str) or not value:
        raise _invalid(MeetingRecordField.WORKSPACE_PATH)
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise _invalid(MeetingRecordField.WORKSPACE_PATH) from None
    if size > MAX_TRANSCRIPT_PATH_BYTES:
        raise _invalid(MeetingRecordField.WORKSPACE_PATH)
    return value


@dataclass(frozen=True, slots=True)
class TranscriptAttachRequest:
    """`meetings.transcript.attach`, normalized. The Principal and writer are never here."""

    meeting_id: str
    workspace_path: str
    sha256: str
    size_bytes: int
    format: TranscriptFormat
    recording: TranscriptRecording | None = None

    @classmethod
    def build(
        cls,
        *,
        meeting_id: object,
        workspace_path: object,
        sha256: object,
        size_bytes: object,
        format: object,  # noqa: A002 - the published argument name
        recording: object = None,
    ) -> TranscriptAttachRequest:
        if not isinstance(sha256, str) or not _HEX64.match(sha256):
            raise _invalid(MeetingRecordField.SHA256)
        if not isinstance(format, str):
            raise TranscriptFormatError()
        try:
            declared = TranscriptFormat(format)
        except ValueError:
            raise TranscriptFormatError() from None
        size = _non_negative(size_bytes, MeetingRecordField.SIZE_BYTES, ceiling=_MAX_SAFE_INTEGER)
        if size < 1:
            raise _invalid(MeetingRecordField.SIZE_BYTES)
        if size > MAX_TRANSCRIPT_BYTES:
            raise TranscriptTooLargeError()
        return cls(
            meeting_id=_meeting_id(meeting_id, MeetingRecordField.MEETING_ID),
            workspace_path=_workspace_path(workspace_path),
            sha256=sha256,
            size_bytes=size,
            format=declared,
            recording=None if recording is None else TranscriptRecording.from_mapping(recording),
        )


@dataclass(frozen=True, slots=True)
class RecordReadRequest:
    """`meetings.record.read`, normalized.

    `meeting_ids` is 1..`MAX_RECORD_MEETINGS` well-formed ids, each once (a
    repeat is refused `meeting_ids_duplicate`, as `meetings.context.read` does).
    `transcript_offset` and `transcript_limit` are code points into each
    Meeting's stored transcript text; the limit defaults to
    `DEFAULT_TRANSCRIPT_LIMIT` and may not exceed `MAX_TRANSCRIPT_LIMIT`.
    """

    meeting_ids: tuple[str, ...]
    transcript_offset: int = 0
    transcript_limit: int = DEFAULT_TRANSCRIPT_LIMIT
    known_before: datetime | None = None

    @classmethod
    def build(
        cls,
        *,
        meeting_ids: object,
        transcript_offset: object = 0,
        transcript_limit: object = DEFAULT_TRANSCRIPT_LIMIT,
        known_before: object = None,
    ) -> RecordReadRequest:
        if not isinstance(meeting_ids, tuple | list):
            raise _invalid(MeetingRecordField.MEETING_IDS)
        if not 1 <= len(meeting_ids) <= MAX_RECORD_MEETINGS:
            raise _invalid(MeetingRecordField.MEETING_IDS_COUNT)
        ids = tuple(
            _meeting_id(value, MeetingRecordField.MEETING_IDS_FORMAT) for value in meeting_ids
        )
        if len(set(ids)) != len(ids):
            raise _invalid(MeetingRecordField.MEETING_IDS_DUPLICATE)
        offset = _non_negative(
            transcript_offset,
            MeetingRecordField.TRANSCRIPT_OFFSET,
            ceiling=MAX_TRANSCRIPT_CHARACTERS,
        )
        limit = _non_negative(
            transcript_limit, MeetingRecordField.TRANSCRIPT_LIMIT, ceiling=MAX_TRANSCRIPT_LIMIT
        )
        if limit < 1:
            raise _invalid(MeetingRecordField.TRANSCRIPT_LIMIT)
        if known_before is not None and (
            not isinstance(known_before, datetime) or known_before.tzinfo is None
        ):
            raise _invalid(MeetingRecordField.KNOWN_BEFORE)
        return cls(
            meeting_ids=ids,
            transcript_offset=offset,
            transcript_limit=limit,
            known_before=known_before,
        )


def transcript_slice(text_length: int, offset: int, limit: int) -> tuple[int, int, int | None]:
    """`(start, end, next_offset)` of one page of a stored text of `text_length` code points.

    `next_offset` is `None` when the page reaches the end; an offset at or past
    the end answers an empty page and `None`.
    """
    start = min(offset, text_length)
    end = min(start + limit, text_length)
    return start, end, (end if end < text_length else None)
