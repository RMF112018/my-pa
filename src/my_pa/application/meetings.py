"""The Meeting records use cases, on the general unit of work (WP-MTG-03).

`MeetingApplication` is stateless. Every method takes the unit of work that
`ApplicationService.invoke` has **already opened**, the authenticated
`principal_id` as a plain parameter, the normalized WP-MTG-01 request value and,
for a write, the idempotency key and the authorization time. It opens no
transaction, nests none and owns no factory for one (readiness F015): each
reservation, parent lock, child write, receipt, note version and request
completion below runs in the caller's one transaction, so any exception rolls
all of them back together (AC-031).

**The Principal is a parameter, never read back.** Nothing here reads a
`principal_id` off a record, a view or a request, and nothing names a table:
every row is reached through `uow.meetings`, which applies the partition on
every statement (plan D-23/D-24).

**Errors are the closed domain Meeting family only** (plan D-20). An absent or
foreign reference is `MeetingNotFoundError`, a refused value is
`MeetingInvalidRequestError`, a stale `expected_version` is
`MeetingStaleVersionError`, and a reused key with a different digest is
`MeetingIdempotencyConflictError` (raised by the repository's reservation). Each
carries a field token and nothing else. WP-MTG-04 translates them to the fixed
`ErrorCode`/`RetryGuidance`/`SafeDetail` map. A state that the schema and this
module together make impossible (a completed request whose receipt is missing,
say) raises the port's existing `RepositoryFailureError`, which is what the
repository itself raises for the same class of fault; it is an internal error,
never a refusal a caller could correct.

**The order of every write is package section 35.10's.** Create: digest,
reserve, nonlocking Project and ManagedDocument reads, Person Entities `FOR
SHARE` in ascending id, the existing series read without a lock or a new series
and its receipt, the Meeting, its attendees in digest order, its attachments,
its receipt, its first note version, its first prep version (ADR-020), then
completion. Update: digest, reserve, Meeting `FOR UPDATE`, version gate,
nonlocking reference reads, Entities `FOR SHARE`, a target series read without a
lock (only when the request reassigns membership), the prep head read, the exact
no-op/material delta, the core row and child retire/insert, one receipt, the note
version, the prep version, completion. Series update: digest, reserve, series
`FOR UPDATE`, version gate, the title, one receipt, completion. No child
row is locked, and no Project, ManagedDocument or MeetingSeries read by a
Meeting write is locked at all.

**Replay answers with the original receipt and the current state** (section
35.7): the receipt the request row names, beside a fresh read of the aggregate,
and `replayed=True`. No response body is ever stored.

**A same-field set and clear: the clear wins.** `MeetingUpdateRequest` accepts
`end_at`, `location_text`, `virtual_meeting_url` or `description` together with
the same field in `clear_fields` (only the `project_id` pair is refused, which
is all section 19.6/34.17/35.8 say). Sections 34 and 35 are silent on the
other four pairs, so the rule rests on the post-WP03 operator ruling R3-02,
which accepts clear-wins: an explicit clear always leaves the field NULL, and
the supplied value is still part of the request digest (WP-MTG-01 review
finding F-01, now resolved by that ruling).

The history-bearing results carry their receipt as `receipt`, and the methods
are named `*_meeting(s)`, so no Meeting symbol shares a name with the
relationship-memory port methods the memory-row guard sweeps for (plan D-29).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final

from my_pa.application.meeting_record import stage_record_ready
from my_pa.contracts.ports import (
    MeetingAttachmentRecord,
    MeetingAttendeeRecord,
    MeetingListPage,
    MeetingNoteRecord,
    MeetingPrepRecord,
    MeetingPrepVersionRecord,
    MeetingProviderBindingRecord,
    MeetingProviderKeyTombstoneRecord,
    MeetingRecord,
    MeetingRepository,
    MeetingSeriesProviderBindingRecord,
    MeetingWriteRequestRecord,
    RecordEventStager,
    RepositoryFailureError,
    UnitOfWork,
)
from my_pa.contracts.v1.meetings import (
    MeetingAttendeeView,
    MeetingHistoryView,
    MeetingPrepView,
    MeetingProviderBindingView,
    MeetingSeriesHistoryView,
    MeetingSeriesView,
    MeetingView,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.common.time import ensure_utc
from my_pa.domain.identity.operation import Capability
from my_pa.domain.meeting.model import (
    MAX_MEETING_ATTACHMENTS,
    MAX_MEETING_IDEMPOTENCY_KEY_CHARACTERS,
    MEETINGS_CREATE_NAME,
    MEETINGS_PROVIDER_BIND_NAME,
    MEETINGS_SERIES_UPDATE_NAME,
    MEETINGS_UPDATE_NAME,
    MIN_MEETING_IDEMPOTENCY_KEY_CHARACTERS,
    MeetingActor,
    MeetingClearField,
    MeetingCreateRequest,
    MeetingErrorField,
    MeetingHistoryAction,
    MeetingInvalidRequestError,
    MeetingListRequest,
    MeetingNotesMode,
    MeetingNotFoundError,
    MeetingOutcome,
    MeetingSearchRequest,
    MeetingSeriesSelector,
    MeetingSeriesUpdateRequest,
    MeetingStaleVersionError,
    MeetingStatus,
    MeetingUpdateRequest,
    NormalizedAttendee,
    attendee_digest_sort_key,
    compose_appended_note,
    note_content_sha256,
    validate_meeting_notes_markdown,
    validate_meeting_prep_markdown,
    validate_meeting_time_range,
)
from my_pa.domain.meeting_sync.binding import (
    BoundSeries,
    MeetingProviderBindRequest,
    ProviderBindAction,
    bind_decision,
)
from my_pa.domain.meeting_sync.model import ProviderBindingState
from my_pa.domain.record_events import (
    MEETING_ACTOR_CLASSES,
    NON_MEMORY_CLASSIFICATION,
    RecordEventDraft,
    RecordEventFamily,
    RecordEventKind,
    field_set,
)
from my_pa.domain.relationship.entity import EntityStatus, EntityType
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "MeetingApplication",
    "MeetingProviderBindResult",
    "MeetingSeriesWriteResult",
    "MeetingWriteResult",
    "meeting_request_digest",
]

#: `request_capability` (create and update) is the `meeting_write_requests`
#: namespace the write is arbitrated in and digested under: the client
#: capability by default, and `MEETING_PROVIDER_SYNC_NAME` for every provider
#: sync write (WP2-W3), so a sync key never shares a client's key space.
#:
#: The receipt actor a write records unless its caller names another (readiness
#: F020). Client writes always take this default; the provider sync
#: (`application.meeting_provider_sync`, communications intelligence WP2 ruling
#: D12) is the one caller that passes `MeetingActor.SYSTEM`.
_DEFAULT_ACTOR: Final = MeetingActor.PRINCIPAL


# ------------------------------------------------------------------- results


@dataclass(frozen=True, slots=True)
class MeetingWriteResult:
    """What `meetings.create` and `meetings.update` answer.

    `meeting` is the current Meeting view, read after the write (or, on a
    replay, now). `receipt` is the immutable Meeting receipt of the original
    write. `series_receipt` is present only for a create that also created its
    series: the one request identity names both receipts (section 34.14).
    """

    meeting: MeetingView
    receipt: MeetingHistoryView
    replayed: bool
    series_receipt: MeetingSeriesHistoryView | None = None


@dataclass(frozen=True, slots=True)
class MeetingSeriesWriteResult:
    """What `meetings.series.update` answers: the current series and its receipt."""

    series: MeetingSeriesView
    receipt: MeetingSeriesHistoryView
    replayed: bool


@dataclass(frozen=True, slots=True)
class MeetingProviderBindResult:
    """What `meetings.provider.bind` answers (WP2-W3).

    `version` is the Meeting version the original write left (on a replay, the
    stored `result_version`). `binding` is the Meeting's binding now: the one a
    bind created, `None` after an unbind -- on a replay, a fresh read beside the
    original receipt (section 35.7).
    """

    meeting_id: str
    version: int
    action: ProviderBindAction
    binding: MeetingProviderBindingView | None
    receipt: MeetingHistoryView
    replayed: bool


# -------------------------------------------------------------------- digest


type _DigestValue = str | int | bool | list[_DigestValue] | dict[str, _DigestValue] | None


def _instant(value: datetime) -> str:
    """Canonical UTC RFC 3339, with every stored microsecond.

    Not `format_rfc3339`, which truncates to milliseconds: two schedules one
    microsecond apart are different stored states and must hash differently.
    """
    return ensure_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sorted_strings(values: Iterable[str]) -> list[_DigestValue]:
    """A lexicographically sorted identifier or token collection (section 35.9)."""
    ordered: list[_DigestValue] = []
    ordered.extend(sorted(values))
    return ordered


def _attendee_document(attendee: NormalizedAttendee) -> dict[str, _DigestValue]:
    return {
        "display_name": attendee.display_name,
        "email_normalized": attendee.email_normalized,
        "entity_id": attendee.entity_id,
        "is_organizer": attendee.is_organizer,
        "response_status": attendee.response_status.value,
    }


def _attendees_document(attendees: tuple[NormalizedAttendee, ...]) -> list[_DigestValue]:
    """The attendee set in `attendee_digest_sort_key` order (section 35.9)."""
    return [
        _attendee_document(attendee) for attendee in sorted(attendees, key=attendee_digest_sort_key)
    ]


def _present(document: dict[str, _DigestValue], name: str, value: _DigestValue) -> None:
    """Record `value` under `name` only when supplied: omission is not null."""
    if value is not None:
        document[name] = value


def _create_document(request: MeetingCreateRequest) -> dict[str, _DigestValue]:
    document: dict[str, _DigestValue] = {
        "title": request.title,
        "start_at": _instant(request.start_at),
        "timezone_name": request.timezone_name,
        "series_selector": request.series_selector.value,
        "attendees": _attendees_document(request.attendees),
        "attachment_document_ids": _sorted_strings(request.attachment_document_ids),
    }
    _present(document, "end_at", None if request.end_at is None else _instant(request.end_at))
    _present(document, "meeting_series_id", request.meeting_series_id)
    _present(document, "series_title", request.series_title)
    _present(document, "location_text", request.location_text)
    _present(document, "virtual_meeting_url", request.virtual_meeting_url)
    _present(document, "description", request.description)
    _present(document, "project_id", request.project_id)
    _present(document, "notes_markdown", request.notes_markdown)
    # ADR-020 C2: present only when sent, so every pre-existing digest is
    # byte-identical.
    _present(document, "prep_markdown", request.prep_markdown)
    return document


def _update_document(
    request: MeetingUpdateRequest, expected_version: int | None
) -> dict[str, _DigestValue]:
    document: dict[str, _DigestValue] = {
        "meeting_id": request.meeting_id,
        "expected_version": expected_version,
        "clear_fields": _sorted_strings(member.value for member in request.clear_fields),
        "attachment_add_document_ids": _sorted_strings(request.attachment_add_document_ids),
        "attachment_remove_ids": _sorted_strings(request.attachment_remove_ids),
    }
    _present(document, "title", request.title)
    _present(document, "start_at", None if request.start_at is None else _instant(request.start_at))
    _present(document, "end_at", None if request.end_at is None else _instant(request.end_at))
    _present(document, "timezone_name", request.timezone_name)
    _present(document, "status", None if request.status is None else request.status.value)
    _present(document, "location_text", request.location_text)
    _present(document, "virtual_meeting_url", request.virtual_meeting_url)
    _present(document, "description", request.description)
    _present(document, "project_id", request.project_id)
    if request.attendees_replace is not None:
        # Present-and-empty replaces the active set with nothing; absent leaves
        # it alone. The two must hash differently (section 35.9).
        document["attendees_replace"] = _attendees_document(request.attendees_replace)
    _present(
        document, "notes_mode", None if request.notes_mode is None else request.notes_mode.value
    )
    _present(document, "notes_markdown", request.notes_markdown)
    # ADR-020 C2: present only when sent (replace only, no mode), so every
    # pre-existing request digest is byte-identical.
    _present(document, "prep_markdown", request.prep_markdown)
    # Series membership (operator decision 2026-10-09, retiring AC-007): the key
    # appears only when the caller sent it -- the id to attach or move, JSON null
    # to detach. Absent adds no key, so every pre-existing request digest is
    # byte-identical to what it was before membership became reassignable.
    if request.detach_series:
        document["meeting_series_id"] = None
    else:
        _present(document, "meeting_series_id", request.meeting_series_id)
    return document


def _series_update_document(
    request: MeetingSeriesUpdateRequest, expected_version: int | None
) -> dict[str, _DigestValue]:
    return {
        "meeting_series_id": request.meeting_series_id,
        "expected_version": expected_version,
        "title": request.title,
    }


def _bind_document(
    request: MeetingProviderBindRequest, expected_version: int | None
) -> dict[str, _DigestValue]:
    """The bind/unbind request: the action, the Meeting and every key part sent."""
    document: dict[str, _DigestValue] = {
        "action": request.action.value,
        "meeting_id": request.meeting_id,
        "expected_version": expected_version,
    }
    _present(document, "calendar_ref", request.calendar_ref)
    _present(document, "ical_uid", request.ical_uid)
    original = request.occurrence_original_start_utc
    _present(
        document, "occurrence_original_start_utc", None if original is None else _instant(original)
    )
    _present(document, "series_ical_uid", request.series_ical_uid)
    _present(document, "provider_event_id", request.provider_event_id)
    event_id_format = request.provider_event_id_format
    _present(
        document,
        "provider_event_id_format",
        None if event_id_format is None else event_id_format.value,
    )
    # WP3b ruling D6: named only when set, so every earlier bind keeps its digest.
    if request.adopt_provider_series:
        document["adopt_provider_series"] = True
    return document


def meeting_request_digest(
    capability_name: str,
    principal_id: str,
    normalized_request: MeetingCreateRequest
    | MeetingUpdateRequest
    | MeetingSeriesUpdateRequest
    | MeetingProviderBindRequest,
    *,
    expected_version: int | None = None,
) -> str:
    """The application request digest of one Meeting write (sections 34.14, 35.9).

    Computed over the capability, the authenticated Principal and the normalized
    domain request -- plus `expected_version` for the two version-bearing
    writes -- serialized as UTF-8 canonical JSON (sorted keys, `(",", ":")`
    separators) and hashed with SHA-256, lowercase hex.

    Excluded by construction, because none of them is an input here: the
    idempotency key, request/correlation/audit identifiers, the server clock and
    every server-minted identifier. Timestamps are canonical UTC RFC 3339; the
    virtual URL is the exact accepted string; `clear_fields` and attachment
    identifier collections are sorted; attendees are ordered by
    `attendee_digest_sort_key`; an omitted field is absent from the document,
    so it is distinct from an explicit empty replacement, and a clear appears
    only in `clear_fields`, never as a null.
    """
    request: dict[str, _DigestValue]
    if isinstance(normalized_request, MeetingCreateRequest):
        request = _create_document(normalized_request)
    elif isinstance(normalized_request, MeetingUpdateRequest):
        request = _update_document(normalized_request, expected_version)
    elif isinstance(normalized_request, MeetingProviderBindRequest):
        request = _bind_document(normalized_request, expected_version)
    else:
        request = _series_update_document(normalized_request, expected_version)
    document: dict[str, _DigestValue] = {
        "capability": capability_name,
        "principal_id": principal_id,
        "request": request,
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ helpers


def _checked_idempotency_key(value: object) -> str:
    """A key of 1..128 characters, no character class (section 35.6, plan D-16)."""
    if not isinstance(value, str) or not (
        MIN_MEETING_IDEMPOTENCY_KEY_CHARACTERS
        <= len(value)
        <= MAX_MEETING_IDEMPOTENCY_KEY_CHARACTERS
    ):
        raise MeetingInvalidRequestError(MeetingErrorField.IDEMPOTENCY_KEY)
    return value


def _checked_expected_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MeetingInvalidRequestError(MeetingErrorField.EXPECTED_VERSION)
    return value


def _snapshot(attendee: MeetingAttendeeView) -> NormalizedAttendee:
    """An active attendee row in the normalized form a replacement is compared in."""
    return NormalizedAttendee(
        display_name=attendee.display_name,
        email_normalized=attendee.email,
        entity_id=attendee.entity_id,
        is_organizer=attendee.is_organizer,
        response_status=attendee.response_status,
    )


def _in_digest_order(attendees: tuple[NormalizedAttendee, ...]) -> tuple[NormalizedAttendee, ...]:
    return tuple(sorted(attendees, key=attendee_digest_sort_key))


def _require_project(meetings: MeetingRepository, principal_id: str, project_id: str) -> None:
    """Any-state same-Principal Project; absent and foreign are one answer."""
    if not meetings.project_is_owned(principal_id, project_id):
        raise MeetingNotFoundError(MeetingErrorField.PROJECT_ID)


def _require_documents(
    meetings: MeetingRepository, principal_id: str, document_ids: tuple[str, ...]
) -> None:
    """Every named ManagedDocument is this Principal's, ACTIVE or ARCHIVED.

    `DocumentState` has exactly those two members, so any owned document is an
    eligible attachment target; an absent or foreign one has no entry.
    """
    if not document_ids:
        return
    owned = meetings.owned_managed_documents(principal_id, document_ids)
    if any(document_id not in owned for document_id in document_ids):
        raise MeetingNotFoundError(MeetingErrorField.DOCUMENT_ID)


def _require_active_people(
    meetings: MeetingRepository, principal_id: str, attendees: tuple[NormalizedAttendee, ...]
) -> None:
    """Share-lock the named Person Entities in ascending id and validate them.

    Absent or foreign: not found. Present but not a Person, or not ACTIVE
    (inactive, historical, merged redirect, archived): invalid, and a merge
    redirect is never followed (section 35.6).
    """
    wanted = sorted({attendee.entity_id for attendee in attendees if attendee.entity_id})
    if not wanted:
        return
    locked = meetings.share_lock_person_entities(principal_id, wanted)
    found = {state.entity_id: state for state in locked}
    if any(entity_id not in found for entity_id in wanted):
        raise MeetingNotFoundError(MeetingErrorField.ENTITY_ID)
    for entity_id in wanted:
        state = found[entity_id]
        if (
            state.entity_type != EntityType.PERSON.value
            or state.status != EntityStatus.ACTIVE.value
        ):
            raise MeetingInvalidRequestError(MeetingErrorField.ENTITY_ID)


def _attendee_records(
    attendees: tuple[NormalizedAttendee, ...],
) -> tuple[MeetingAttendeeRecord, ...]:
    """Minted attendee rows, in deterministic normalized (digest) order."""
    return tuple(
        MeetingAttendeeRecord(
            attendee_id=issue_identifier(IdKind.MEETING_ATTENDEE), attendee=attendee
        )
        for attendee in _in_digest_order(attendees)
    )


def _attachment_records(document_ids: tuple[str, ...]) -> tuple[MeetingAttachmentRecord, ...]:
    return tuple(
        MeetingAttachmentRecord(
            attachment_id=issue_identifier(IdKind.MEETING_ATTACHMENT), document_id=document_id
        )
        for document_id in sorted(document_ids)
    )


def _prep_view(record: MeetingPrepVersionRecord) -> MeetingPrepView:
    """One stored prep version as the public view (ADR-020 C4)."""
    return MeetingPrepView(
        prep_version_id=record.prep_version_id,
        version_number=record.version_number,
        supersedes_prep_version_id=record.supersedes_prep_version_id,
        content_sha256=record.content_sha256,
        character_count=len(record.body),
        recorded_at=record.recorded_at,
        is_current=record.is_current,
        body_markdown=record.body,
    )


def _with_prep(meetings: MeetingRepository, principal_id: str, view: MeetingView) -> MeetingView:
    """`view` carrying its current prep head (ADR-020 C4), read in the same partition."""
    head = meetings.read_prep_head(principal_id, view.meeting_id)
    if head is None:
        return view
    return view.model_copy(update={"prep": _prep_view(head)})


def _current_meeting(
    meetings: MeetingRepository, principal_id: str, meeting_id: str
) -> MeetingView:
    """The Meeting a completed write names, with its prep head. Absence is an internal fault."""
    view = meetings.read_meeting(principal_id, meeting_id)
    if view is None:
        raise RepositoryFailureError
    return _with_prep(meetings, principal_id, view)


def _create_completion_ids(
    selector: MeetingSeriesSelector,
    meeting: MeetingView,
    series_receipt: MeetingSeriesHistoryView | None,
) -> tuple[str | None, str | None]:
    """`(meeting_series_id, meeting_series_history_id)` a completed create stores.

    Package section 35.7's application rule, which the schema's nullable
    composite keys cannot enforce alone (WP-MTG-02 review F-05): a create that
    made a new series stores both its id and its create receipt, a standalone
    create stores neither, and an existing-series occurrence stores the series
    id and no series receipt. The series id is the Meeting's own.
    """
    series_id = meeting.meeting_series_id
    if selector is MeetingSeriesSelector.NEW_SERIES:
        if (
            series_id is None
            or series_receipt is None
            or series_receipt.meeting_series_id != series_id
        ):
            raise RepositoryFailureError
        return series_id, series_receipt.series_history_id
    if selector is MeetingSeriesSelector.EXISTING_SERIES:
        if series_id is None or series_receipt is not None:
            raise RepositoryFailureError
        return series_id, None
    if series_id is not None or series_receipt is not None:
        raise RepositoryFailureError
    return None, None


# ------------------------------------------------- WP-RE-05: Record Events
#
# Rows MT1-MT4 of the emitter matrix. Staged on the caller's generic unit of
# work (U1) only on an APPLIED, non-replay branch, after the request is
# completed; U1 flushes the buffer in `__exit__`. Names, versions and ids only:
# `changed_fields` names fields, never a value, a note body or an attendee.

#: The scalar fields every Meeting create materializes.
_MEETING_CREATED_FIELDS: Final = ("start_at", "status", "timezone_name", "title")
#: The one field a MeetingSeries create or retitle writes.
_SERIES_TITLE_FIELDS: Final = ("title",)


def _stage_meeting_event(
    stager: RecordEventStager,
    *,
    principal_id: str,
    record_family: RecordEventFamily,
    record_id: str,
    event_kind: RecordEventKind,
    record_version: int,
    changed_fields: tuple[str, ...],
    source_capability: str,
    correlation_id: str | None,
    source_receipt_id: str,
    occurred_at: datetime,
    actor: MeetingActor,
    causation_event_id: str | None = None,
) -> RecordEventDraft:
    """Build one Meeting-plane draft, stage it, and return it (for causation).

    `principal_id` is the server-resolved caller the application was handed,
    never a value read off a record.
    """
    draft = RecordEventDraft.issue(
        principal_id=principal_id,
        record_family=record_family,
        record_id=record_id,
        event_kind=event_kind,
        record_version=record_version,
        changed_fields=changed_fields,
        source_capability=source_capability,
        actor_class=MEETING_ACTOR_CLASSES[actor],
        classification=NON_MEMORY_CLASSIFICATION,
        occurred_at=occurred_at,
        source_receipt_id=source_receipt_id,
        correlation_id=correlation_id,
        causation_event_id=causation_event_id,
    )
    stager.stage(draft)
    return draft


def _meeting_created_fields(request: MeetingCreateRequest) -> tuple[str, ...]:
    """MT2: the static scalar names plus each optional part the create holds."""
    optional: dict[str, bool] = {
        "end_at": request.end_at is not None,
        "location_text": request.location_text is not None,
        "virtual_meeting_url": request.virtual_meeting_url is not None,
        "description": request.description is not None,
        "project_id": request.project_id is not None,
        "meeting_series_id": (
            request.meeting_series_id is not None or request.series_title is not None
        ),
        "attendees": bool(request.attendees),
        "attachments": bool(request.attachment_document_ids),
        "notes": request.notes_markdown is not None,
        "prep": request.prep_markdown is not None,
    }
    return field_set(*_MEETING_CREATED_FIELDS, *(name for name, held in optional.items() if held))


# --------------------------------------------------------------- the service


@dataclass(frozen=True, slots=True)
class MeetingApplication:
    """The six Meeting use cases, over the unit of work the caller already opened.

    Stateless: no constructor dependencies, no clock (`now` is an argument),
    and no transaction of its own.
    """

    # --- meetings.create --------------------------------------------------

    def create_meeting(
        self,
        uow: UnitOfWork,
        principal_id: str,
        request: MeetingCreateRequest,
        idempotency_key: str,
        now: datetime,
        *,
        source_capability: str = Capability.MEETINGS_CREATE.value,
        correlation_id: str | None = None,
        actor: MeetingActor = _DEFAULT_ACTOR,
        request_capability: str = MEETINGS_CREATE_NAME,
    ) -> MeetingWriteResult:
        """Create a standalone Meeting, a new series and its first occurrence, or
        an occurrence of an existing series, as one request identity (AC-022).

        Stages the series `created` event first when this call made the series,
        then the Meeting `created` event, caused by it (WP-RE-05 MT1/MT2).
        """
        key = _checked_idempotency_key(idempotency_key)
        at = ensure_utc(now)
        digest = meeting_request_digest(request_capability, principal_id, request)
        meetings = uow.meetings

        prior = meetings.reserve_write_request(
            principal_id, request_capability, key, digest, created_at=at
        )
        if prior is not None:
            return self._replayed_meeting(meetings, principal_id, prior)

        if request.project_id is not None:
            _require_project(meetings, principal_id, request.project_id)
        _require_documents(meetings, principal_id, request.attachment_document_ids)
        _require_active_people(meetings, principal_id, request.attendees)

        series_id: str | None = None
        series_receipt: MeetingSeriesHistoryView | None = None
        # The selector is derived from exactly these two fields (WP-MTG-01), and
        # the request refuses both at once, so branching on them is the selector.
        if request.meeting_series_id is not None:
            # Read-only for an occurrence create: no lock, no version change.
            if meetings.read_owned_series(principal_id, request.meeting_series_id) is None:
                raise MeetingNotFoundError(MeetingErrorField.MEETING_SERIES_ID)
            series_id = request.meeting_series_id
        elif request.series_title is not None:
            series = MeetingSeriesView(
                meeting_series_id=issue_identifier(IdKind.MEETING_SERIES),
                title=request.series_title,
                version=1,
                created_at=at,
                updated_at=at,
            )
            series_receipt = MeetingSeriesHistoryView(
                series_history_id=issue_identifier(IdKind.MEETING_SERIES_HISTORY),
                meeting_series_id=series.meeting_series_id,
                action=MeetingHistoryAction.CREATE,
                actor=actor,
                outcome=MeetingOutcome.APPLIED,
                before_version=0,
                after_version=1,
                occurred_at=at,
                recorded_at=at,
            )
            meetings.insert_series(principal_id, series)
            meetings.insert_series_history(
                principal_id, series_receipt, idempotency_key=key, request_digest=digest
            )
            series_id = series.meeting_series_id

        meeting_id = issue_identifier(IdKind.MEETING)
        meetings.insert_meeting(
            principal_id,
            MeetingRecord(
                meeting_id=meeting_id,
                meeting_series_id=series_id,
                title=request.title,
                start_at=request.start_at,
                end_at=request.end_at,
                timezone_name=request.timezone_name,
                status=MeetingStatus.SCHEDULED,
                cancelled_at=None,
                location_text=request.location_text,
                virtual_meeting_url=request.virtual_meeting_url,
                description=request.description,
                project_id=request.project_id,
                version=1,
                created_at=at,
                updated_at=at,
            ),
        )
        meetings.insert_attendees(
            principal_id, meeting_id, _attendee_records(request.attendees), added_at=at
        )
        meetings.insert_attachments(
            principal_id,
            meeting_id,
            _attachment_records(request.attachment_document_ids),
            added_at=at,
        )
        receipt = MeetingHistoryView(
            history_id=issue_identifier(IdKind.MEETING_HISTORY),
            meeting_id=meeting_id,
            action=MeetingHistoryAction.CREATE,
            actor=actor,
            outcome=MeetingOutcome.APPLIED,
            before_version=0,
            after_version=1,
            occurred_at=at,
            recorded_at=at,
        )
        meetings.insert_meeting_history(
            principal_id,
            receipt,
            meeting_series_id=series_id,
            idempotency_key=key,
            request_digest=digest,
        )
        if request.notes_markdown is not None:
            body = validate_meeting_notes_markdown(request.notes_markdown)
            meetings.insert_note_version(
                principal_id,
                MeetingNoteRecord(
                    note_version_id=issue_identifier(IdKind.MEETING_NOTE_VERSION),
                    meeting_id=meeting_id,
                    version_number=1,
                    supersedes_note_version_id=None,
                    content_markdown=body,
                    content_sha256=note_content_sha256(body),
                    meeting_history_id=receipt.history_id,
                    recorded_at=at,
                ),
            )
        if request.prep_markdown is not None:
            prep = validate_meeting_prep_markdown(request.prep_markdown)
            meetings.insert_prep_version(
                principal_id,
                MeetingPrepRecord(
                    prep_version_id=issue_identifier(IdKind.MEETING_PREP_VERSION),
                    meeting_id=meeting_id,
                    version_number=1,
                    supersedes_prep_version_id=None,
                    content_markdown=prep,
                    content_sha256=note_content_sha256(prep),
                    meeting_history_id=receipt.history_id,
                    recorded_at=at,
                ),
            )

        view = _current_meeting(meetings, principal_id, meeting_id)
        completed_series_id, completed_series_receipt_id = _create_completion_ids(
            request.series_selector, view, series_receipt
        )
        meetings.complete_write_request(
            principal_id,
            request_capability,
            key,
            request_digest=digest,
            meeting_id=meeting_id,
            meeting_series_id=completed_series_id,
            meeting_history_id=receipt.history_id,
            meeting_series_history_id=completed_series_receipt_id,
            result_version=view.version,
            completed_at=at,
        )
        series_event_id: str | None = None
        if series_receipt is not None:
            series_event_id = _stage_meeting_event(
                uow.record_events,
                principal_id=principal_id,
                record_family=RecordEventFamily.MEETING_SERIES,
                record_id=series_receipt.meeting_series_id,
                event_kind=RecordEventKind.CREATED,
                record_version=series_receipt.after_version,
                changed_fields=_SERIES_TITLE_FIELDS,
                source_capability=source_capability,
                correlation_id=correlation_id,
                source_receipt_id=series_receipt.series_history_id,
                occurred_at=at,
                actor=actor,
            ).event_id
        _stage_meeting_event(
            uow.record_events,
            principal_id=principal_id,
            record_family=RecordEventFamily.MEETING,
            record_id=meeting_id,
            event_kind=RecordEventKind.CREATED,
            record_version=receipt.after_version,
            changed_fields=_meeting_created_fields(request),
            source_capability=source_capability,
            correlation_id=correlation_id,
            source_receipt_id=receipt.history_id,
            occurred_at=at,
            actor=actor,
            causation_event_id=series_event_id,
        )
        return MeetingWriteResult(
            meeting=view, receipt=receipt, replayed=False, series_receipt=series_receipt
        )

    # --- meetings.read / list / search -------------------------------------

    def read_meeting(
        self,
        uow: UnitOfWork,
        principal_id: str,
        meeting_id: str,
        prep_version_number: int | None = None,
    ) -> MeetingView:
        """One Meeting by durable id, with its current prep head. Absent and
        foreign are the same answer.

        With `prep_version_number` (ADR-020 C6), the view also carries that exact
        prep version as `prep_version`; a number with no version under this
        Meeting is `not_found` on field `prep`. The Meeting is checked first, so
        an absent or foreign Meeting stays `not_found` on `meeting_id`.
        """
        meetings = uow.meetings
        view = meetings.read_meeting(principal_id, meeting_id)
        if view is None:
            raise MeetingNotFoundError(MeetingErrorField.MEETING_ID)
        view = _with_prep(meetings, principal_id, view)
        if prep_version_number is None:
            return view
        version = meetings.read_prep_version(principal_id, meeting_id, prep_version_number)
        if version is None:
            raise MeetingNotFoundError(MeetingErrorField.PREP)
        return view.model_copy(update={"prep_version": _prep_view(version)})

    def list_meetings(
        self, uow: UnitOfWork, principal_id: str, request: MeetingListRequest, now: datetime
    ) -> MeetingListPage:
        """One bounded keyset page under the structured filters (AC-024).

        An `after` anchor that is absent, foreign or outside the same filter
        partition raises `MeetingCursorError` from the repository.
        """
        return uow.meetings.list_meetings(principal_id, request, now=ensure_utc(now))

    def search_meetings(
        self, uow: UnitOfWork, principal_id: str, request: MeetingSearchRequest, now: datetime
    ) -> MeetingListPage:
        """One bounded keyset page of Meetings matching the query (AC-025)."""
        return uow.meetings.search_meetings(principal_id, request, now=ensure_utc(now))

    # --- meetings.update -----------------------------------------------------

    def update_meeting(
        self,
        uow: UnitOfWork,
        principal_id: str,
        request: MeetingUpdateRequest,
        expected_version: int,
        idempotency_key: str,
        now: datetime,
        *,
        source_capability: str = Capability.MEETINGS_UPDATE.value,
        correlation_id: str | None = None,
        actor: MeetingActor = _DEFAULT_ACTOR,
        request_capability: str = MEETINGS_UPDATE_NAME,
    ) -> MeetingWriteResult:
        """Patch one Meeting's scalars, attendees, attachments, note and prep atomically.

        One row lock, one `expected_version` gate and at most one version
        increment, however many children change (section 19.6). A request that
        normalizes to the current state records a `no_op` receipt and leaves the
        version alone (section 35.9). Only a material change stages its one
        `updated` event (WP-RE-05 MT3); a cancel is an `updated` event too.
        """
        key = _checked_idempotency_key(idempotency_key)
        version = _checked_expected_version(expected_version)
        at = ensure_utc(now)
        digest = meeting_request_digest(
            request_capability, principal_id, request, expected_version=version
        )
        meetings = uow.meetings

        prior = meetings.reserve_write_request(
            principal_id, request_capability, key, digest, created_at=at
        )
        if prior is not None:
            return self._replayed_meeting(meetings, principal_id, prior)

        current = meetings.lock_meeting_for_update(principal_id, request.meeting_id)
        if current is None:
            raise MeetingNotFoundError(MeetingErrorField.MEETING_ID)
        if current.version != version:
            raise MeetingStaleVersionError()

        if request.project_id is not None:
            _require_project(meetings, principal_id, request.project_id)
        _require_documents(meetings, principal_id, request.attachment_add_document_ids)
        if request.attendees_replace is not None:
            _require_active_people(meetings, principal_id, request.attendees_replace)
        # Series reassignment (operator decision 2026-10-09, retiring AC-007).
        # Checked last, as create checks it after the project, documents and
        # people, and only after the lock and the `expected_version` gate, so a
        # stale version still wins over a missing or foreign series. The read is
        # principal-scoped and read-only, exactly as create's occurrence path:
        # a missing and a foreign series are the same not-found refusal, and
        # neither series is locked or versioned.
        if request.meeting_series_id is not None and (
            meetings.read_owned_series(principal_id, request.meeting_series_id) is None
        ):
            raise MeetingNotFoundError(MeetingErrorField.MEETING_SERIES_ID)

        record, scalar_fields = _updated_record(current, request, at)
        # Ruling D6 (communications intelligence WP2): a provider-bound Meeting's
        # series is the provider's, so a move or detach is refused. Checked after
        # the version gate and the reference reads, before anything is written.
        if record.meeting_series_id != current.meeting_series_id and (
            meetings.read_provider_binding_for_meeting(principal_id, current.meeting_id) is not None
        ):
            raise MeetingInvalidRequestError(
                MeetingErrorField.MEETING_SERIES_CHANGE_REFUSED_PROVIDER_BOUND
            )

        attendees_retired: tuple[str, ...] = ()
        attendees_added: tuple[MeetingAttendeeRecord, ...] = ()
        if request.attendees_replace is not None:
            replacement = _in_digest_order(request.attendees_replace)
            active = _in_digest_order(tuple(_snapshot(a) for a in current.attendees))
            if replacement != active:
                attendees_retired = tuple(a.attendee_id for a in current.attendees)
                attendees_added = _attendee_records(replacement)

        attachments_retired, attachments_added = _attachment_delta(current, request)

        note_body = _note_body(current, request)
        # Read under the Meeting row lock every prep write takes first, so the
        # head cannot move before this request's version supersedes it.
        prep_head = meetings.read_prep_head(principal_id, current.meeting_id)
        prep_body = _prep_body(prep_head, request)
        material = (
            bool(scalar_fields)
            or bool(attendees_retired or attendees_added)
            or bool(attachments_retired or attachments_added)
            or note_body is not None
            or prep_body is not None
        )
        after_version = current.version + 1 if material else current.version

        if material:
            meetings.update_meeting(
                principal_id, replace(record, version=after_version, updated_at=at)
            )
            if attendees_retired:
                meetings.retire_attendees(
                    principal_id, current.meeting_id, attendees_retired, removed_at=at
                )
            meetings.insert_attendees(
                principal_id, current.meeting_id, attendees_added, added_at=at
            )
            if attachments_retired:
                meetings.retire_attachments(
                    principal_id, current.meeting_id, attachments_retired, removed_at=at
                )
            meetings.insert_attachments(
                principal_id, current.meeting_id, attachments_added, added_at=at
            )

        receipt = MeetingHistoryView(
            history_id=issue_identifier(IdKind.MEETING_HISTORY),
            meeting_id=current.meeting_id,
            action=MeetingHistoryAction.UPDATE,
            actor=actor,
            outcome=MeetingOutcome.APPLIED if material else MeetingOutcome.NO_OP,
            before_version=current.version,
            after_version=after_version,
            occurred_at=at,
            recorded_at=at,
        )
        # The receipt, the note linkage and the completed request all name the
        # Meeting's post-write series (WP-MTG-02 F-05): `record` carries the
        # target series, which is the current one unless this request reassigns
        # it (operator decision 2026-10-09, retiring AC-007). A no_op leaves it
        # equal to the current series.
        meetings.insert_meeting_history(
            principal_id,
            receipt,
            meeting_series_id=record.meeting_series_id,
            idempotency_key=key,
            request_digest=digest,
        )
        new_note_version_id: str | None = None
        if note_body is not None:
            head = current.notes
            new_note_version_id = issue_identifier(IdKind.MEETING_NOTE_VERSION)
            meetings.insert_note_version(
                principal_id,
                MeetingNoteRecord(
                    note_version_id=new_note_version_id,
                    meeting_id=current.meeting_id,
                    version_number=1 if head is None else head.version_number + 1,
                    supersedes_note_version_id=None if head is None else head.note_version_id,
                    content_markdown=note_body,
                    content_sha256=note_content_sha256(note_body),
                    meeting_history_id=receipt.history_id,
                    recorded_at=at,
                ),
            )
        if prep_body is not None:
            meetings.insert_prep_version(
                principal_id,
                MeetingPrepRecord(
                    prep_version_id=issue_identifier(IdKind.MEETING_PREP_VERSION),
                    meeting_id=current.meeting_id,
                    version_number=1 if prep_head is None else prep_head.version_number + 1,
                    supersedes_prep_version_id=(
                        None if prep_head is None else prep_head.prep_version_id
                    ),
                    content_markdown=prep_body,
                    content_sha256=note_content_sha256(prep_body),
                    meeting_history_id=receipt.history_id,
                    recorded_at=at,
                ),
            )
        view = _current_meeting(meetings, principal_id, current.meeting_id)
        if view.meeting_series_id != record.meeting_series_id or view.version != after_version:
            raise RepositoryFailureError
        meetings.complete_write_request(
            principal_id,
            request_capability,
            key,
            request_digest=digest,
            meeting_id=current.meeting_id,
            meeting_series_id=record.meeting_series_id,
            meeting_history_id=receipt.history_id,
            meeting_series_history_id=None,
            result_version=after_version,
            completed_at=at,
        )
        if material:
            child_fields: dict[str, bool] = {
                "attendees": bool(attendees_retired or attendees_added),
                "attachments": bool(attachments_retired or attachments_added),
                "notes": note_body is not None,
                "prep": prep_body is not None,
            }
            updated = _stage_meeting_event(
                uow.record_events,
                principal_id=principal_id,
                record_family=RecordEventFamily.MEETING,
                record_id=current.meeting_id,
                event_kind=RecordEventKind.UPDATED,
                record_version=after_version,
                changed_fields=field_set(
                    *scalar_fields, *(name for name, held in child_fields.items() if held)
                ),
                source_capability=source_capability,
                correlation_id=correlation_id,
                source_receipt_id=receipt.history_id,
                occurred_at=at,
                actor=actor,
            )
            # PREPLOOP WP1 (AC1.5): a new notes head of a Meeting with a current
            # transcript is a new (notes head, transcript) pair: its
            # `meeting_record` event, caused by this `updated` event. Read under
            # the Meeting row lock the attach takes too.
            if new_note_version_id is not None:
                transcript = meetings.read_current_transcript(principal_id, current.meeting_id)
                if transcript is not None:
                    stage_record_ready(
                        meetings,
                        uow.record_events,
                        principal_id=principal_id,
                        meeting_id=current.meeting_id,
                        note_version_id=new_note_version_id,
                        transcript_id=transcript.transcript_id,
                        advanced="notes",
                        source_capability=source_capability,
                        source_receipt_id=receipt.history_id,
                        correlation_id=correlation_id,
                        at=at,
                        actor=actor,
                        causation_event_id=updated.event_id,
                    )
        return MeetingWriteResult(meeting=view, receipt=receipt, replayed=False)

    # --- meetings.series.update ---------------------------------------------

    def update_meeting_series(
        self,
        uow: UnitOfWork,
        principal_id: str,
        request: MeetingSeriesUpdateRequest,
        expected_version: int,
        idempotency_key: str,
        now: datetime,
        *,
        source_capability: str = Capability.MEETINGS_SERIES_UPDATE.value,
        correlation_id: str | None = None,
        actor: MeetingActor = _DEFAULT_ACTOR,
    ) -> MeetingSeriesWriteResult:
        """Retitle one MeetingSeries. No occurrence is locked or rewritten (AC-027).

        Only a material retitle stages its one `updated` event (WP-RE-05 MT4).
        """
        key = _checked_idempotency_key(idempotency_key)
        version = _checked_expected_version(expected_version)
        at = ensure_utc(now)
        digest = meeting_request_digest(
            MEETINGS_SERIES_UPDATE_NAME, principal_id, request, expected_version=version
        )
        meetings = uow.meetings

        prior = meetings.reserve_write_request(
            principal_id, MEETINGS_SERIES_UPDATE_NAME, key, digest, created_at=at
        )
        if prior is not None:
            if prior.meeting_series_id is None or prior.series_receipt is None:
                raise RepositoryFailureError
            series = meetings.read_owned_series(principal_id, prior.meeting_series_id)
            if series is None:
                raise RepositoryFailureError
            return MeetingSeriesWriteResult(
                series=series, receipt=prior.series_receipt, replayed=True
            )

        current = meetings.lock_series_for_update(principal_id, request.meeting_series_id)
        if current is None:
            raise MeetingNotFoundError(MeetingErrorField.MEETING_SERIES_ID)
        if current.version != version:
            raise MeetingStaleVersionError()

        material = request.title != current.title
        after_version = current.version + 1 if material else current.version
        if material:
            meetings.update_series_title(
                principal_id,
                current.meeting_series_id,
                title=request.title,
                version=after_version,
                updated_at=at,
            )
        receipt = MeetingSeriesHistoryView(
            series_history_id=issue_identifier(IdKind.MEETING_SERIES_HISTORY),
            meeting_series_id=current.meeting_series_id,
            action=MeetingHistoryAction.UPDATE,
            actor=actor,
            outcome=MeetingOutcome.APPLIED if material else MeetingOutcome.NO_OP,
            before_version=current.version,
            after_version=after_version,
            occurred_at=at,
            recorded_at=at,
        )
        meetings.insert_series_history(
            principal_id, receipt, idempotency_key=key, request_digest=digest
        )
        meetings.complete_write_request(
            principal_id,
            MEETINGS_SERIES_UPDATE_NAME,
            key,
            request_digest=digest,
            meeting_id=None,
            meeting_series_id=current.meeting_series_id,
            meeting_history_id=None,
            meeting_series_history_id=receipt.series_history_id,
            result_version=after_version,
            completed_at=at,
        )
        if material:
            _stage_meeting_event(
                uow.record_events,
                principal_id=principal_id,
                record_family=RecordEventFamily.MEETING_SERIES,
                record_id=current.meeting_series_id,
                event_kind=RecordEventKind.UPDATED,
                record_version=after_version,
                changed_fields=_SERIES_TITLE_FIELDS,
                source_capability=source_capability,
                correlation_id=correlation_id,
                source_receipt_id=receipt.series_history_id,
                occurred_at=at,
                actor=actor,
            )
        series = meetings.read_owned_series(principal_id, current.meeting_series_id)
        if series is None:
            raise RepositoryFailureError
        return MeetingSeriesWriteResult(series=series, receipt=receipt, replayed=False)

    # --- meetings.provider.bind (communications intelligence WP2-W3) --------

    def bind_meeting_provider(
        self,
        uow: UnitOfWork,
        principal_id: str,
        request: MeetingProviderBindRequest,
        expected_version: int,
        idempotency_key: str,
        now: datetime,
        *,
        source_capability: str = MEETINGS_PROVIDER_BIND_NAME,
        correlation_id: str | None = None,
    ) -> MeetingProviderBindResult:
        """Bind an existing Meeting to a provider key, or unbind it (rule 4, D10).

        The Meeting write order: digest, the Principal's binding-writer
        advisory lock (WP3b ruling D8), reserve, the binding row `FOR UPDATE`
        (the Meeting's own binding for an unbind, the requested key's binding
        for a bind), Meeting `FOR UPDATE`, version gate, then the binding reads
        -- the Meeting's binding, whether the UID is bound as the other kind,
        and for an occurrence both series bindings -- the closed `bind_decision`, the
        binding insert (and, for an occurrence of an unbound provider series,
        the series binding to the Meeting's current series) or the binding
        delete, the Meeting version bump, one `update` receipt, completion, and
        one Meeting `updated` event naming `provider_binding`. The series
        binding is append-only: an unbind leaves it. An unbind also records the
        key's tombstone naming the receipt (WP3b ruling D5). The receipt actor is always
        the Principal: only a client calls this.
        """
        key = _checked_idempotency_key(idempotency_key)
        version = _checked_expected_version(expected_version)
        at = ensure_utc(now)
        digest = meeting_request_digest(
            MEETINGS_PROVIDER_BIND_NAME, principal_id, request, expected_version=version
        )
        meetings = uow.meetings

        # The Principal's binding-writer lock comes before anything else (WP3b
        # ruling D8): a bind, an unbind, the sync apply and its `not_seen` pass
        # never interleave their row locks.
        meetings.lock_provider_binding_writers(principal_id)
        prior = meetings.reserve_write_request(
            principal_id, MEETINGS_PROVIDER_BIND_NAME, key, digest, created_at=at
        )
        if prior is not None:
            if (
                prior.meeting_id is None
                or prior.meeting_receipt is None
                or prior.result_version is None
            ):
                raise RepositoryFailureError
            return MeetingProviderBindResult(
                meeting_id=prior.meeting_id,
                version=prior.result_version,
                action=request.action,
                binding=_binding_view(meetings, principal_id, prior.meeting_id),
                receipt=prior.meeting_receipt,
                replayed=True,
            )

        # The binding row lock comes first, then the Meeting lock: the provider
        # sync locks a key's binding and then its Meeting, so the opposite order
        # here could deadlock against it (R1-2). An unbind locks the Meeting's
        # own binding; a bind locks the requested key's binding.
        if request.action is ProviderBindAction.UNBIND:
            locked = meetings.lock_provider_binding_for_meeting(principal_id, request.meeting_id)
        else:
            locked = meetings.lock_provider_binding(
                principal_id,
                request.key.calendar_ref,
                request.key.ical_uid,
                request.key.original_start_utc,
            )
        current = meetings.lock_meeting_for_update(principal_id, request.meeting_id)
        if current is None:
            raise MeetingNotFoundError(MeetingErrorField.MEETING_ID)
        if current.version != version:
            raise MeetingStaleVersionError()

        unbound: MeetingProviderBindingRecord | None = None
        series: _AdoptedSeries | None = None
        if request.action is ProviderBindAction.UNBIND:
            if locked is None:
                raise MeetingInvalidRequestError(MeetingErrorField.MEETING_NOT_PROVIDER_BOUND)
            meetings.delete_provider_binding(principal_id, locked.binding_id)
            unbound = locked
        else:
            existing = meetings.read_provider_binding_for_meeting(principal_id, current.meeting_id)
            series = self._bind(
                meetings,
                principal_id,
                request,
                current,
                existing is not None,
                locked,
                at,
                idempotency_key=key,
                request_digest=digest,
            )
        series_id = current.meeting_series_id if series is None else series.meeting_series_id

        after_version = current.version + 1
        meetings.update_meeting(
            principal_id,
            replace(
                _unchanged_record(current),
                meeting_series_id=series_id,
                version=after_version,
                updated_at=at,
            ),
        )
        receipt = MeetingHistoryView(
            history_id=issue_identifier(IdKind.MEETING_HISTORY),
            meeting_id=current.meeting_id,
            action=MeetingHistoryAction.UPDATE,
            actor=_DEFAULT_ACTOR,
            outcome=MeetingOutcome.APPLIED,
            before_version=current.version,
            after_version=after_version,
            occurred_at=at,
            recorded_at=at,
        )
        meetings.insert_meeting_history(
            principal_id,
            receipt,
            meeting_series_id=series_id,
            idempotency_key=key,
            request_digest=digest,
        )
        if unbound is not None:
            # WP3b ruling D5: the unbound key's tombstone, naming this receipt,
            # in the same transaction, so the sync never re-creates the Meeting
            # the Principal detached. A later bind of the key supersedes it.
            uow.meeting_sync.insert_key_tombstone(
                principal_id,
                MeetingProviderKeyTombstoneRecord(
                    binding_id=unbound.binding_id,
                    meeting_id=current.meeting_id,
                    calendar_ref=unbound.calendar_ref,
                    ical_uid=unbound.ical_uid,
                    occurrence_original_start_utc=unbound.occurrence_original_start_utc,
                    series_ical_uid=unbound.series_ical_uid,
                    unbound_at=at,
                    meeting_history_id=receipt.history_id,
                ),
            )
        meetings.complete_write_request(
            principal_id,
            MEETINGS_PROVIDER_BIND_NAME,
            key,
            request_digest=digest,
            meeting_id=current.meeting_id,
            meeting_series_id=series_id,
            meeting_history_id=receipt.history_id,
            meeting_series_history_id=None,
            result_version=after_version,
            completed_at=at,
        )
        series_event_id: str | None = None
        if series is not None and series.receipt is not None:
            # D6 adopt created the series: its `created` event first, causing the Meeting's.
            series_event_id = _stage_meeting_event(
                uow.record_events,
                principal_id=principal_id,
                record_family=RecordEventFamily.MEETING_SERIES,
                record_id=series.meeting_series_id,
                event_kind=RecordEventKind.CREATED,
                record_version=series.receipt.after_version,
                changed_fields=_SERIES_TITLE_FIELDS,
                source_capability=source_capability,
                correlation_id=correlation_id,
                source_receipt_id=series.receipt.series_history_id,
                occurred_at=at,
                actor=_DEFAULT_ACTOR,
            ).event_id
        _stage_meeting_event(
            uow.record_events,
            principal_id=principal_id,
            record_family=RecordEventFamily.MEETING,
            record_id=current.meeting_id,
            event_kind=RecordEventKind.UPDATED,
            record_version=after_version,
            changed_fields=(
                _PROVIDER_BINDING_FIELDS
                if series_id == current.meeting_series_id
                else _PROVIDER_BINDING_SERIES_FIELDS
            ),
            source_capability=source_capability,
            correlation_id=correlation_id,
            source_receipt_id=receipt.history_id,
            occurred_at=at,
            actor=_DEFAULT_ACTOR,
            causation_event_id=series_event_id,
        )
        return MeetingProviderBindResult(
            meeting_id=current.meeting_id,
            version=after_version,
            action=request.action,
            binding=_binding_view(meetings, principal_id, current.meeting_id),
            receipt=receipt,
            replayed=False,
        )

    @staticmethod
    def _bind(
        meetings: MeetingRepository,
        principal_id: str,
        request: MeetingProviderBindRequest,
        current: MeetingView,
        meeting_is_bound: bool,
        key_bound: MeetingProviderBindingRecord | None,
        at: datetime,
        *,
        idempotency_key: str,
        request_digest: str,
    ) -> _AdoptedSeries | None:
        """Decide one bind over the state read under both locks, then write it.

        `key_bound` is the requested key's binding, locked `FOR UPDATE` before
        the Meeting lock by the caller. Answers the MeetingSeries the Meeting
        must be in afterwards when D6 adopt changes it (moved into the provider
        series' MeetingSeries, or a series created for it, with its receipt),
        else `None`; the caller writes the Meeting.
        """
        key = request.key
        other_kind_bound = meetings.provider_uid_bound_as_other_kind(
            principal_id, key.calendar_ref, key.ical_uid, occurrence=key.is_occurrence
        )
        uid_series = (
            None
            if request.series_ical_uid is None
            else meetings.read_series_provider_binding(
                principal_id, key.calendar_ref, request.series_ical_uid
            )
        )
        series_binding = (
            None
            if current.meeting_series_id is None or request.series_ical_uid is None
            else meetings.read_series_provider_binding_for_series(
                principal_id, current.meeting_series_id
            )
        )
        decision = bind_decision(
            request,
            meeting_id=current.meeting_id,
            meeting_series_id=current.meeting_series_id,
            meeting_is_bound=meeting_is_bound,
            key_bound_meeting_id=None if key_bound is None else key_bound.meeting_id,
            other_kind_bound=other_kind_bound,
            uid_series=_bound_series(uid_series),
            meeting_series_binding=_bound_series(series_binding),
        )
        adopted: _AdoptedSeries | None = None
        if decision.move_to_series_id is not None:
            adopted = _AdoptedSeries(decision.move_to_series_id, None)
        elif decision.create_series:
            created = MeetingSeriesView(
                meeting_series_id=issue_identifier(IdKind.MEETING_SERIES),
                title=current.title,
                version=1,
                created_at=at,
                updated_at=at,
            )
            series_receipt = MeetingSeriesHistoryView(
                series_history_id=issue_identifier(IdKind.MEETING_SERIES_HISTORY),
                meeting_series_id=created.meeting_series_id,
                action=MeetingHistoryAction.CREATE,
                actor=_DEFAULT_ACTOR,
                outcome=MeetingOutcome.APPLIED,
                before_version=0,
                after_version=1,
                occurred_at=at,
                recorded_at=at,
            )
            meetings.insert_series(principal_id, created)
            meetings.insert_series_history(
                principal_id,
                series_receipt,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
            )
            adopted = _AdoptedSeries(created.meeting_series_id, series_receipt)
        target_series_id = (
            current.meeting_series_id if adopted is None else adopted.meeting_series_id
        )
        if decision.create_series_binding:
            if target_series_id is None or request.series_ical_uid is None:
                raise RepositoryFailureError
            meetings.insert_series_provider_binding(
                principal_id,
                MeetingSeriesProviderBindingRecord(
                    series_binding_id=issue_identifier(IdKind.MEETING_SERIES_PROVIDER_BINDING),
                    meeting_series_id=target_series_id,
                    calendar_ref=key.calendar_ref,
                    series_ical_uid=request.series_ical_uid,
                    created_at=at,
                ),
            )
        meetings.insert_provider_binding(
            principal_id,
            MeetingProviderBindingRecord(
                binding_id=issue_identifier(IdKind.MEETING_PROVIDER_BINDING),
                meeting_id=current.meeting_id,
                calendar_ref=key.calendar_ref,
                ical_uid=key.ical_uid,
                occurrence_original_start_utc=key.original_start_utc,
                series_ical_uid=request.series_ical_uid,
                provider_event_id=request.provider_event_id,
                provider_event_id_format=request.event_id_format,
                # A reconciliation is not an observation: no `last_seen_*` until
                # the provider sync next sees the event.
                provider_state=ProviderBindingState.ACTIVE,
                last_seen_source_sha256=None,
                last_seen_record_ordinal=None,
                last_seen_at=None,
                version=1,
                created_at=at,
                updated_at=at,
            ),
        )
        return adopted

    # --- replay -------------------------------------------------------------

    @staticmethod
    def _replayed_meeting(
        meetings: MeetingRepository, principal_id: str, prior: MeetingWriteRequestRecord
    ) -> MeetingWriteResult:
        """The original receipt(s) beside the Meeting's current view (section 35.7)."""
        if prior.meeting_id is None or prior.meeting_receipt is None:
            raise RepositoryFailureError
        return MeetingWriteResult(
            meeting=_current_meeting(meetings, principal_id, prior.meeting_id),
            receipt=prior.meeting_receipt,
            replayed=True,
            series_receipt=prior.series_receipt,
        )


# ------------------------------------------------------ provider binding


#: The one changed-field token every bind and unbind event names (WP2-W3).
_PROVIDER_BINDING_FIELDS: Final = ("provider_binding",)
#: A D6 adopt bind also changes the Meeting's series (WP3b-S4).
_PROVIDER_BINDING_SERIES_FIELDS: Final = ("meeting_series_id", "provider_binding")


@dataclass(frozen=True, slots=True)
class _AdoptedSeries:
    """The series a D6 adopt bind puts the Meeting in; `receipt` when it created it."""

    meeting_series_id: str
    receipt: MeetingSeriesHistoryView | None


def _bound_series(record: MeetingSeriesProviderBindingRecord | None) -> BoundSeries | None:
    if record is None:
        return None
    return BoundSeries(
        meeting_series_id=record.meeting_series_id,
        calendar_ref=record.calendar_ref,
        series_ical_uid=record.series_ical_uid,
    )


def _binding_view(
    meetings: MeetingRepository, principal_id: str, meeting_id: str
) -> MeetingProviderBindingView | None:
    """The Meeting's binding now, with the series its UID is bound to, or `None`."""
    binding = meetings.read_provider_binding_for_meeting(principal_id, meeting_id)
    if binding is None:
        return None
    series = (
        None
        if binding.series_ical_uid is None
        else meetings.read_series_provider_binding(
            principal_id, binding.calendar_ref, binding.series_ical_uid
        )
    )
    if binding.series_ical_uid is not None and series is None:
        # The composite foreign key keeps an occurrence's series bound.
        raise RepositoryFailureError
    return MeetingProviderBindingView(
        binding_id=binding.binding_id,
        meeting_id=binding.meeting_id,
        calendar_ref=binding.calendar_ref,
        ical_uid=binding.ical_uid,
        occurrence_original_start_utc=binding.occurrence_original_start_utc,
        series_ical_uid=binding.series_ical_uid,
        meeting_series_id=None if series is None else series.meeting_series_id,
        provider_event_id=binding.provider_event_id,
        provider_event_id_format=binding.provider_event_id_format,
        provider_state=binding.provider_state,
        last_seen_at=binding.last_seen_at,
        version=binding.version,
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


def _unchanged_record(current: MeetingView) -> MeetingRecord:
    """The locked Meeting's scalar state exactly as stored (a bind changes none)."""
    return MeetingRecord(
        meeting_id=current.meeting_id,
        meeting_series_id=current.meeting_series_id,
        title=current.title,
        start_at=current.start_at,
        end_at=current.end_at,
        timezone_name=current.timezone_name,
        status=current.status,
        cancelled_at=current.cancelled_at,
        location_text=current.location_text,
        virtual_meeting_url=current.virtual_meeting_url,
        description=current.description,
        project_id=current.project_id,
        version=current.version,
        created_at=current.created_at,
        updated_at=current.updated_at,
    )


# ------------------------------------------------------------ update deltas


def _updated_record(
    current: MeetingView, request: MeetingUpdateRequest, at: datetime
) -> tuple[MeetingRecord, tuple[str, ...]]:
    """The Meeting's scalar state after the patch, and the names of the fields
    that differ (sorted; empty when nothing scalar changes).

    Omitted means unchanged; a `clear_fields` member means NULL, and wins over
    a value supplied for the same field (module docstring, ruling R3-02).
    Identity and creation time are carried over unchanged. Series membership is
    reassignable (operator decision 2026-10-09, retiring AC-007): an absent
    `meeting_series_id` keeps the current series, a series id moves to it, and
    `detach_series` makes the Meeting standalone. It is a scalar like the rest:
    named in the changed fields only when it differs, so the same series, or a
    detach of a standalone Meeting, is unchanged.
    """
    clears = frozenset(request.clear_fields)

    def patched[ValueT](
        supplied: ValueT | None, existing: ValueT | None, clear: MeetingClearField | None
    ) -> ValueT | None:
        if clear is not None and clear in clears:
            return None
        return existing if supplied is None else supplied

    title = current.title if request.title is None else request.title
    start_at = current.start_at if request.start_at is None else request.start_at
    end_at = patched(request.end_at, current.end_at, MeetingClearField.END_AT)
    timezone_name = (
        current.timezone_name if request.timezone_name is None else request.timezone_name
    )
    status = current.status if request.status is None else MeetingStatus(request.status)
    location_text = patched(
        request.location_text, current.location_text, MeetingClearField.LOCATION_TEXT
    )
    virtual_meeting_url = patched(
        request.virtual_meeting_url,
        current.virtual_meeting_url,
        MeetingClearField.VIRTUAL_MEETING_URL,
    )
    description = patched(request.description, current.description, MeetingClearField.DESCRIPTION)
    project_id = patched(request.project_id, current.project_id, MeetingClearField.PROJECT_ID)
    meeting_series_id: str | None
    if request.detach_series:
        meeting_series_id = None
    elif request.meeting_series_id is not None:
        meeting_series_id = request.meeting_series_id
    else:
        meeting_series_id = current.meeting_series_id

    # The resulting schedule, not only the supplied pair, must be ordered: a
    # later start alone can overtake the stored end.
    validate_meeting_time_range(start_at, end_at)

    if status is current.status:
        cancelled_at = current.cancelled_at
    elif status is MeetingStatus.CANCELLED:
        cancelled_at = at
    else:
        cancelled_at = None

    record = MeetingRecord(
        meeting_id=current.meeting_id,
        meeting_series_id=meeting_series_id,
        title=title,
        start_at=start_at,
        end_at=end_at,
        timezone_name=timezone_name,
        status=status,
        cancelled_at=cancelled_at,
        location_text=location_text,
        virtual_meeting_url=virtual_meeting_url,
        description=description,
        project_id=project_id,
        version=current.version,
        created_at=current.created_at,
        updated_at=current.updated_at,
    )
    # A typed comparison over explicitly spelled fields (WP-RE-05 MT3, R3).
    # `cancelled_at` moves exactly when `status` enters or leaves CANCELLED, so
    # it never makes a patch material on its own, but it is named when it moves.
    before: dict[str, object] = {
        "title": current.title,
        "start_at": current.start_at,
        "end_at": current.end_at,
        "timezone_name": current.timezone_name,
        "status": current.status,
        "cancelled_at": current.cancelled_at,
        "location_text": current.location_text,
        "virtual_meeting_url": current.virtual_meeting_url,
        "description": current.description,
        "project_id": current.project_id,
        "meeting_series_id": current.meeting_series_id,
    }
    after: dict[str, object] = {
        "title": title,
        "start_at": start_at,
        "end_at": end_at,
        "timezone_name": timezone_name,
        "status": status,
        "cancelled_at": cancelled_at,
        "location_text": location_text,
        "virtual_meeting_url": virtual_meeting_url,
        "description": description,
        "project_id": project_id,
        "meeting_series_id": meeting_series_id,
    }
    return record, field_set(*(name for name, value in after.items() if before[name] != value))


def _attachment_delta(
    current: MeetingView, request: MeetingUpdateRequest
) -> tuple[tuple[str, ...], tuple[MeetingAttachmentRecord, ...]]:
    """The attachment ids to retire and the relations to insert.

    Adding a document that is already actively attached is a refused
    duplicate, never silently ignored; removing an attachment id that is not
    active on this Meeting (absent, retired or foreign) is not found (section
    35.9). The resulting active set stays within 50.
    """
    active_documents = {attachment.document_id for attachment in current.attachments}
    active_ids = {attachment.attachment_id for attachment in current.attachments}
    if any(document_id in active_documents for document_id in request.attachment_add_document_ids):
        raise MeetingInvalidRequestError(MeetingErrorField.DOCUMENT_ID)
    if any(attachment_id not in active_ids for attachment_id in request.attachment_remove_ids):
        raise MeetingNotFoundError(MeetingErrorField.ATTACHMENT_ID)
    remaining = (
        len(current.attachments)
        - len(request.attachment_remove_ids)
        + len(request.attachment_add_document_ids)
    )
    if remaining > MAX_MEETING_ATTACHMENTS:
        raise MeetingInvalidRequestError(MeetingErrorField.DOCUMENT_ID)
    return (
        tuple(sorted(request.attachment_remove_ids)),
        _attachment_records(request.attachment_add_document_ids),
    )


def _note_body(current: MeetingView, request: MeetingUpdateRequest) -> str | None:
    """The new note body, or `None` when the note does not change.

    Append always changes it (separator plus a nonblank chunk). Replace with a
    body whose content hash equals the current head's is a no-op (section
    34.12/35.9).
    """
    if request.notes_mode is None or request.notes_markdown is None:
        return None
    head = current.notes
    if request.notes_mode is MeetingNotesMode.APPEND:
        return compose_appended_note(
            None if head is None else head.body_markdown, request.notes_markdown
        )
    body = validate_meeting_notes_markdown(request.notes_markdown)
    if head is not None and note_content_sha256(head.body_markdown) == note_content_sha256(body):
        return None
    return body


def _prep_body(head: MeetingPrepVersionRecord | None, request: MeetingUpdateRequest) -> str | None:
    """The new prep body, or `None` when the prep does not change (ADR-020 C2).

    Replace only: a sent body is the whole new version, and one whose content
    hash equals the current head's is a no-op, exactly as a note `replace`.
    """
    if request.prep_markdown is None:
        return None
    body = validate_meeting_prep_markdown(request.prep_markdown)
    if head is not None and head.content_sha256 == note_content_sha256(body):
        return None
    return body
