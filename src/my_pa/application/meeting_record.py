"""PREPLOOP WP1: the Meeting record -- transcript attach, record read, record-ready event.

Stateless, on the unit of work `ApplicationService.invoke` already opened, with
the authenticated `principal_id` as a parameter and every row reached through
`uow.meetings` (the partition on every statement).

**`meetings.transcript.attach`.** In order: the composition (no transcript
source is `unavailable`); the Meeting row `FOR UPDATE` (absent or foreign is
`not_found` / `meeting_id`) -- the same lock every Meeting write takes first, so
an attach and a notes write of one Meeting serialize and the record-ready pair
they may both reach is decided once; the file, read **once** through the files
workspace store under `<prefix>/<workspace_path>` (`_read_transcript_bytes`); the
size and SHA-256 of those bytes against the arguments (`conflict` /
`hash_mismatch`); strict UTF-8 without U+0000 (`invalid_request` / `encoding`); the
character cap (`invalid_request` / `too_large`); the parse and the declared
format (`invalid_request` / `transcript_format`); then the content identity.

* The same `(meeting_id, sha256)` attached before answers `no_op` with that
  version's receipt -- **whether or not it is still current**. Re-attaching
  an older version's bytes does not re-promote it: the current transcript only
  ever moves forward to new content, and the receipt's `is_current` tells the
  caller where it stands. A client that wants old content current again
  publishes it as a correction (its bytes then differ, or the operator decides).
* New content becomes version `n + 1` and the current one; the previous current
  version is kept with `is_current = false`.

There is **no `idempotency_key`**: the attach is idempotent by content, which
`meeting_transcripts (principal_id, meeting_id, sha256)` arbitrates, so a lost
response retried with the same bytes answers `no_op` with the same receipt and
a different file is a new version -- exactly what a key would decide, without a
key space a remote caller cannot write into (`REMOTE_OWNED_PAYLOAD_FIELDS`
refuses a caller-supplied one; the command has no such field for any transport).
This is the `reports.transfer.append` precedent in `adapters.remote_request`
(idempotent by its own identity, so no stamped key).

**Paths** are resolved by the files workspace, never here: `parse_path` judges
the shape and the store walks component by component with `O_NOFOLLOW`. This
module only chooses the public token. A `workspace_path` with an absolute
start or a `..` component is `path_outside_root`; any other shape refusal is
`invalid_request` / `workspace_path`. A symbolic link anywhere on the path, a
hard-linked file or a special file is refused by the store (`unsupported_entry`)
and answered `path_outside_root`: the store cannot prove such bytes live under
the prefix. A missing file is `not_found` / `workspace_path`.

**The record-ready event** (AC1.5) is `stage_record_ready`: called by the attach
when the Meeting has a notes head, and by `meetings.update` when it writes a
note version and the Meeting has a current transcript. Exactly once per (notes
head, transcript version) pair, enforced by the pair's UNIQUE in
`meeting_record_ready_pairs`: the draft is staged only if this transaction's
insert of the pair is the one that landed.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from my_pa.application.errors import (
    ApplicationError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
    UnavailableError,
)
from my_pa.contracts.ports import (
    FileWorkspaceReader,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
    MeetingRecordHead,
    MeetingRepository,
    MeetingTranscriptRecord,
    RecordEventStager,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.common.time import ensure_utc, format_rfc3339
from my_pa.domain.files.errors import FilesArgumentError, FilesRefusal
from my_pa.domain.files.paths import WorkspacePath, parse_path
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.availability import (
    MeetingFacts,
    availability,
    next_step,
)
from my_pa.domain.meeting.model import MeetingActor
from my_pa.domain.meeting.transcript import (
    MAX_TRANSCRIPT_BYTES,
    MAX_TRANSCRIPT_CHARACTERS,
    MeetingRecordError,
    MeetingRecordField,
    MeetingRecordInvalidError,
    RecordReadRequest,
    TranscriptAttachRequest,
    TranscriptTooLargeError,
    check_declared_format,
    parse_transcript,
    record_state,
    transcript_slice,
)
from my_pa.domain.record_events import (
    MEETING_ACTOR_CLASSES,
    NON_MEMORY_CLASSIFICATION,
    RecordEventDraft,
    RecordEventFamily,
    RecordEventKind,
    field_set,
)
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "DEFAULT_MEETING_TRANSCRIPTS_PREFIX",
    "MeetingRecordApplication",
    "MeetingTranscriptSource",
    "meeting_record_translated",
    "stage_record_ready",
]

#: `MY_PA_MEETING_TRANSCRIPTS_PREFIX`'s default: the Meetings folder of the files
#: workspace the publishing client writes into.
DEFAULT_MEETING_TRANSCRIPTS_PREFIX: Final = "My PA/Meetings"


@dataclass(frozen=True, slots=True)
class MeetingTranscriptSource:
    """Where an attach reads from: one composed workspace's store and the Meetings prefix."""

    workspace_id: str
    prefix: WorkspacePath
    store: FileWorkspaceStore
    #: Whether the caller may see this workspace at all (files contract section
    #: 18.1 `clients=`). A caller it does not admit is answered as if the file
    #: were absent (`not_found` / `workspace_path`), as `files.*` answers it.
    admitted: bool = True


@contextmanager
def meeting_record_translated() -> Iterator[None]:
    """The closed Meeting record family as public errors: a token lookup, never a value."""
    failure: ApplicationError | None = None
    try:
        yield
    except MeetingRecordInvalidError as error:
        failure = InvalidRequestError(SafeDetail(error.field.value))
    except MeetingRecordError as error:
        failure = InvalidRequestError(SafeDetail(error.field.value))
    if failure is not None:
        raise failure


# ------------------------------------------------------------------- the event


def stage_record_ready(
    meetings: MeetingRepository,
    stager: RecordEventStager,
    *,
    principal_id: str,
    meeting_id: str,
    note_version_id: str,
    transcript_id: str,
    advanced: str,
    source_capability: str,
    source_receipt_id: str,
    correlation_id: str | None,
    at: datetime,
    actor: MeetingActor = MeetingActor.PRINCIPAL,
    causation_event_id: str | None = None,
) -> bool:
    """Stage the `meeting_record` event for this pair unless the pair was recorded before.

    `advanced` is the half that just moved (`notes` or `transcript`); the first
    ready pair of a Meeting names both. Called under the Meeting row lock, so
    the ready number cannot race; the pair's UNIQUE is what makes the event
    exactly-once even so -- a replayed or concurrent attempt inserts nothing
    and stages nothing.
    """
    number = meetings.next_record_ready_number(principal_id, meeting_id)
    draft = RecordEventDraft.issue(
        principal_id=principal_id,
        record_family=RecordEventFamily.MEETING_RECORD,
        record_id=meeting_id,
        event_kind=RecordEventKind.CREATED if number == 1 else RecordEventKind.UPDATED,
        record_version=number,
        changed_fields=field_set("notes", "transcript") if number == 1 else field_set(advanced),
        source_capability=source_capability,
        actor_class=MEETING_ACTOR_CLASSES[actor],
        classification=NON_MEMORY_CLASSIFICATION,
        occurred_at=at,
        source_receipt_id=source_receipt_id,
        correlation_id=correlation_id,
        causation_event_id=causation_event_id,
    )
    if not meetings.insert_record_ready_pair(
        principal_id,
        meeting_id,
        ready_number=number,
        note_version_id=note_version_id,
        transcript_id=transcript_id,
        event_id=draft.event_id,
        recorded_at=at,
    ):
        return False
    stager.stage(draft)
    return True


# ------------------------------------------------------------------- the file


def _outside_root(raw: str) -> bool:
    """An absolute start or a `..` component: a path that would leave the prefix."""
    if raw.startswith(("/", "\\")):
        return True
    return any(part == ".." for part in raw.replace("\\", "/").split("/"))


def _target(source: MeetingTranscriptSource, workspace_path: str) -> WorkspacePath:
    """`<prefix>/<workspace_path>`, validated by the files plane's own path rules."""
    if _outside_root(workspace_path):
        raise InvalidRequestError(SafeDetail.PATH_OUTSIDE_ROOT)
    try:
        relative = parse_path(workspace_path, "workspace_path")
        return parse_path("/".join((*source.prefix.components, *relative.components)))
    except FilesRefusal:
        raise InvalidRequestError(SafeDetail.WORKSPACE_PATH) from None


def _store_refusal(reason: FilesReason) -> ApplicationError:
    if reason is FilesReason.NOT_FOUND:
        return NotFoundError(SafeDetail.WORKSPACE_PATH)
    if reason is FilesReason.UNSUPPORTED_ENTRY:
        return InvalidRequestError(SafeDetail.PATH_OUTSIDE_ROOT)
    if reason in (FilesReason.EXTERNAL_CHANGE_DETECTED, FilesReason.VERSION_CONFLICT):
        # The file moved under the read: its bytes cannot be the hashed ones.
        return ConflictError(SafeDetail.HASH_MISMATCH)
    if reason is FilesReason.INVALID_PATH:
        return InvalidRequestError(SafeDetail.WORKSPACE_PATH)
    return UnavailableError()


@contextmanager
def _contained_read() -> Iterator[None]:
    failure: ApplicationError | None = None
    try:
        yield
    except FilesRefusal as error:
        failure = _store_refusal(error.reason)
    except FilesArgumentError:
        failure = InvalidRequestError(SafeDetail.WORKSPACE_PATH)
    except FileWorkspaceUnavailableError:
        failure = UnavailableError()
    if failure is not None:
        raise failure


def _read_transcript_bytes(
    source: MeetingTranscriptSource, path: WorkspacePath, request: TranscriptAttachRequest
) -> bytes:
    """The file's bytes, read once and bounded, verified against the stated size and digest."""
    reader: FileWorkspaceReader | None = None
    try:
        with _contained_read():
            entry = source.store.stat(path.text)
            if entry.kind is EntryKind.DIRECTORY:
                raise InvalidRequestError(SafeDetail.WORKSPACE_PATH)
            if entry.kind is not EntryKind.FILE:
                raise InvalidRequestError(SafeDetail.PATH_OUTSIDE_ROOT)
            if entry.size is not None and entry.size > MAX_TRANSCRIPT_BYTES:
                raise InvalidRequestError(SafeDetail.TOO_LARGE)
            reader = source.store.open_download(path.text, expected_version=entry.version)
            if reader.size > MAX_TRANSCRIPT_BYTES:
                raise InvalidRequestError(SafeDetail.TOO_LARGE)
            if reader.size != request.size_bytes:
                raise ConflictError(SafeDetail.HASH_MISMATCH)
            data = b"".join(reader.read_range(0, reader.size))
            # The fingerprint re-read after the bytes: a zero-length read re-checks it.
            reader.read_range(reader.size, 0)
        if len(data) != request.size_bytes:
            raise ConflictError(SafeDetail.HASH_MISMATCH)
        if hashlib.sha256(data).hexdigest() != request.sha256:
            raise ConflictError(SafeDetail.HASH_MISMATCH)
        return data
    finally:
        if reader is not None:
            reader.close()


def _decoded(data: bytes) -> str:
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise MeetingRecordInvalidError(MeetingRecordField.ENCODING) from None
    if "\x00" in text:
        # Valid UTF-8, but Postgres TEXT cannot store NUL: refused as `encoding`.
        raise MeetingRecordInvalidError(MeetingRecordField.ENCODING)
    if len(text) > MAX_TRANSCRIPT_CHARACTERS:
        raise TranscriptTooLargeError()
    return text


# ----------------------------------------------------------------- the shapes


def _relative(source_prefix: WorkspacePath | None, path: str) -> str:
    if source_prefix is None or source_prefix.is_root:
        return path
    lead = source_prefix.text + "/"
    return path[len(lead) :] if path.startswith(lead) else path


def _recording(record: MeetingTranscriptRecord) -> dict[str, Any] | None:
    if record.recording_source is None:
        return None
    return {
        "source": record.recording_source,
        "source_recording_id": record.recording_source_recording_id,
        "source_version": record.recording_source_version,
        "started_at": (
            None
            if record.recording_started_at is None
            else format_rfc3339(ensure_utc(record.recording_started_at))
        ),
        "duration_ms": record.recording_duration_ms,
        "language": record.recording_language,
    }


def transcript_shape(
    record: MeetingTranscriptRecord, prefix: WorkspacePath | None = None
) -> dict[str, Any]:
    """A transcript version's metadata, as both capabilities answer it. Never its text."""
    return {
        "transcript_id": record.transcript_id,
        "version_number": record.version_number,
        "is_current": record.is_current,
        "workspace_id": record.workspace_id,
        "workspace_path": _relative(prefix, record.path),
        "sha256": record.sha256,
        "size_bytes": record.size_bytes,
        "format": record.format,
        "utterance_count": record.utterance_count,
        "last_offset_seconds": record.last_offset_seconds,
        "character_count": record.character_count,
        "recording": _recording(record),
        "attached_at": format_rfc3339(ensure_utc(record.attached_at)),
    }


def _record_entry(
    head: MeetingRecordHead, request: RecordReadRequest, prefix: WorkspacePath | None
) -> dict[str, Any]:
    notes = head.notes
    transcript = head.transcript
    entry: dict[str, Any] = {
        "meeting_id": head.meeting_id,
        "record_state": record_state(
            has_notes=notes is not None, has_transcript=transcript is not None
        ).value,
        "notes": (
            None
            if notes is None
            else {
                "note_version_id": notes.note_version_id,
                "version_number": notes.version_number,
                "content_sha256": notes.content_sha256,
                "character_count": len(notes.content_markdown),
                "recorded_at": format_rfc3339(ensure_utc(notes.recorded_at)),
                "text": notes.content_markdown,
            }
        ),
        "transcript": None,
    }
    if transcript is not None:
        start, _end, next_offset = transcript_slice(
            transcript.character_count, request.transcript_offset, request.transcript_limit
        )
        entry["transcript"] = {
            **transcript_shape(transcript, prefix),
            "offset": start,
            "next_offset": next_offset,
            "text": head.transcript_text,
        }
    if head.facts is not None and request.known_before is not None:
        entry["availability"] = _availability(head, head.facts, request.known_before)
    return entry


def _availability(head: MeetingRecordHead, facts: MeetingFacts, cutoff: datetime) -> dict[str, Any]:
    state = availability(
        facts,
        has_notes=head.notes is not None,
        has_transcript=head.transcript is not None,
        cutoff=cutoff,
    )
    step = next_step(state)
    return {
        "state": state.value,
        "known_before": cutoff.isoformat(),
        "schedule": {
            "status": "cancelled" if facts.cancelled else "scheduled",
            "start_at": format_rfc3339(ensure_utc(facts.start_at)),
            "end_at": None if facts.end_at is None else format_rfc3339(ensure_utc(facts.end_at)),
            "version": facts.version,
            # Changed since: what the schedule said before the cutoff is not stored.
            "as_known": facts.updated_at < cutoff,
        },
        "later_versions": {"notes": facts.later_notes, "transcripts": facts.later_transcripts},
        "pending_handwriting": facts.pending_handwriting,
        "owner": step.owner,
        "next_probe": step.probe,
    }


# --------------------------------------------------------------- the service


@dataclass(frozen=True, slots=True)
class MeetingRecordApplication:
    """The two Meeting record use cases, over the unit of work the caller opened."""

    def attach_transcript(
        self,
        uow: UnitOfWork,
        principal_id: str,
        request: TranscriptAttachRequest,
        *,
        source: MeetingTranscriptSource | None,
        attached_by: str,
        now: datetime,
        source_capability: str,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Attach one transcript version (module docstring) and answer its receipt."""
        if source is None:
            raise UnavailableError()
        at = ensure_utc(now)
        meetings = uow.meetings
        if meetings.lock_meeting_for_update(principal_id, request.meeting_id) is None:
            raise NotFoundError(SafeDetail.MEETING_ID)
        if not source.admitted:
            raise NotFoundError(SafeDetail.WORKSPACE_PATH)
        path = _target(source, request.workspace_path)
        # The file is read while the Meeting row lock is held. Accepted: the read
        # is bounded by the 8,000,000-byte cap, and holding the lock serializes
        # concurrent attaches to one Meeting so the digest check below is exact.
        data = _read_transcript_bytes(source, path, request)
        with meeting_record_translated():
            text = _decoded(data)
            parsed = parse_transcript(text)
            check_declared_format(request.format, parsed)

        prior = meetings.read_transcript_by_digest(principal_id, request.meeting_id, request.sha256)
        if prior is not None:
            return self._receipt(meetings, principal_id, prior, source, outcome="no_op")

        recording = request.recording
        record = MeetingTranscriptRecord(
            transcript_id=issue_identifier(IdKind.MEETING_TRANSCRIPT),
            meeting_id=request.meeting_id,
            version_number=meetings.next_transcript_version_number(
                principal_id, request.meeting_id
            ),
            is_current=True,
            workspace_id=source.workspace_id,
            path=path.text,
            sha256=request.sha256,
            size_bytes=len(data),
            format=parsed.format.value,
            utterance_count=parsed.utterance_count,
            last_offset_seconds=parsed.last_offset_seconds,
            character_count=len(text),
            attached_by=attached_by,
            attached_at=at,
            recording_source=None if recording is None else recording.source,
            recording_source_recording_id=(
                None if recording is None else recording.source_recording_id
            ),
            recording_source_version=None if recording is None else recording.source_version,
            recording_started_at=None if recording is None else recording.started_at,
            recording_duration_ms=None if recording is None else recording.duration_ms,
            recording_language=None if recording is None else recording.language,
        )
        meetings.retire_current_transcript(principal_id, request.meeting_id)
        meetings.insert_transcript(principal_id, record, text)
        notes = meetings.current_note(principal_id, request.meeting_id)
        if notes is not None:
            stage_record_ready(
                meetings,
                uow.record_events,
                principal_id=principal_id,
                meeting_id=request.meeting_id,
                note_version_id=notes.note_version_id,
                transcript_id=record.transcript_id,
                advanced="transcript",
                source_capability=source_capability,
                source_receipt_id=record.transcript_id,
                correlation_id=correlation_id,
                at=at,
            )
        return self._receipt(meetings, principal_id, record, source, outcome="applied")

    @staticmethod
    def _receipt(
        meetings: MeetingRepository,
        principal_id: str,
        record: MeetingTranscriptRecord,
        source: MeetingTranscriptSource,
        *,
        outcome: str,
    ) -> dict[str, Any]:
        has_notes = meetings.current_note(principal_id, record.meeting_id) is not None
        return {
            "outcome": outcome,
            "meeting_id": record.meeting_id,
            "transcript": transcript_shape(record, source.prefix),
            "record_state": record_state(has_notes=has_notes, has_transcript=True).value,
        }

    def read_records(
        self,
        uow: UnitOfWork,
        principal_id: str,
        request: RecordReadRequest,
        *,
        prefix: WorkspacePath | None = None,
    ) -> dict[str, Any]:
        """`meetings.record.read`: each owned Meeting's record; every other id in `not_found`."""
        heads = uow.meetings.read_record_heads(
            principal_id,
            request.meeting_ids,
            transcript_offset=request.transcript_offset,
            transcript_limit=request.transcript_limit,
            known_before=request.known_before,
        )
        found = {head.meeting_id for head in heads}
        return {
            "meetings": [_record_entry(head, request, prefix) for head in heads],
            "not_found": [
                meeting_id for meeting_id in request.meeting_ids if meeting_id not in found
            ],
        }
