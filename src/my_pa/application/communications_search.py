"""The communications reads: search, read (and thread view), coverage (WP4-S4).

Contract sections 9, 13, 14, 16 and 17; WP4 rulings D7-D9, D4-final, R6-R13.
This module is the service half. Its MCP wiring (capabilities, policy, the
`MY_PA_COMMUNICATIONS_ENABLED` switch, SafeDetail rendering, ChatLLM) is
WP4-S5; here every method takes the authenticated Principal's capture-plane
identifier (server-derived, section 17) and, for the cursors, the caller's
grant set (`None` for a local caller).

**Search** (`search`):

* the request is normalized and bounded exactly as section 16
  (`invalid_request` with one SafeDetail field token otherwise);
* every `identifiers[]` item must name exactly one identifier under the read
  version (ruling R11), and the identifiers found in the non-negated query
  text are merged into the requested set (R6), at most 20 in all;
* the text criterion is `websearch_to_tsquery('english', q)` over the stored
  `search_document`, plus, when the `english` query keeps fewer nodes than the
  `simple` one (a stop-word name), the on-the-fly `simple` match with the
  greater rank (ruling D4-final; the answer says `text_fallback:
  "simple_stopwords"`); quoted phrases are confirmed by exact substring
  within the subject or within the text, never across the two; a negated
  term or phrase (`-word`, `-"..."`) excludes a message in every tier, an
  identifier match included (WP4-R2 G4, G5);
* a query with no searchable term under either configuration drops the text
  criterion and says `query_state: "no_searchable_terms"`; no query and no
  identifiers is a browse by time (R8);
* the order is section 14 exactly (tier, rank, participant overlap, time, id);
  collapse by conversation keeps each conversation's best message and the
  keyset is applied after it (D9);
* each result carries its lanes with their verification (the `folder_role`
  filter is a lane claim, R7), and the answer carries the versions and the
  coverage of the queried range (D8, R13).

**Read** (`read`): up to 25 message ids, or one conversation's messages 25 per
page in time order with a cursor (R12). Unknown and foreign ids are both
`not_found`, indistinguishably (the reads are scoped to the Principal). Text is
the stored derived `search_text`, at most 20,000 characters per message and
200,000 per answer; a withheld or truncated body has none, and no raw body is
stored to return.

**Coverage** (`coverage`): section 9 for a range of at most 366 days, over
every communications source of the Principal or one named source.

Cursors are `my_pa.domain.communications.cursor` tokens: malformed is
`invalid_request` / `cursor`; another request's or Principal's is `conflict` /
`cursor`; a changed grant set answers `scope_changed_restart_required` with
nothing else.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final
from urllib.parse import quote

from my_pa.application.communications_ingest import communications_source_ids, coverage_facts
from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.contracts.ports import (
    CommunicationConversationStatusRecord,
    CommunicationMessageRecord,
    CommunicationMessageStatusRecord,
    CommunicationObservationRecord,
    CommunicationProjection,
    CommunicationSearchQuery,
    CommunicationSearchRow,
    CommunicationStatusSummary,
    CommunicationStatusViewRecord,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.common.time import format_rfc3339, utc_now
from my_pa.domain.communications.availability import (
    Eligibility,
    SnapshotClocks,
    complete_through,
    eligibility,
    stages,
)
from my_pa.domain.communications.corpus import Interval
from my_pa.domain.communications.coverage import (
    CoverageSummary,
    RangeState,
    range_coverage,
    summarize_coverage,
)
from my_pa.domain.communications.cursor import (
    MAX_CURSOR_CHARACTERS,
    CommunicationsCursor,
    ContextPosition,
    CursorMalformedError,
    SearchPosition,
    ThreadPosition,
    cursor_binding,
    decode_cursor,
    encode_cursor,
    grant_digest,
    instant_token,
    scope_digest,
    search_position,
    thread_position,
)
from my_pa.domain.communications.diagnostics import ReasonCode
from my_pa.domain.communications.forward_keywords import FORWARD_KEYWORDS_VERSION
from my_pa.domain.communications.identifiers import (
    IDENTIFIER_VERSION,
    IdentifierKind,
    TechnicalIdentifier,
    extract_identifiers,
    normalize_identifier_query,
)
from my_pa.domain.communications.mail_status import (
    RULE_VERSION,
    VERB_NAMES,
    FinalStatus,
    MailStatus,
    StatusReason,
    conversation_decider,
    finalize_conversation,
    finalize_message,
)
from my_pa.domain.communications.mail_status import (
    MessageStatus as StoredMessageStatus,
)
from my_pa.domain.communications.mail_status import (
    StatusBasis as StoredBasis,
)
from my_pa.domain.communications.model import FolderRole
from my_pa.domain.communications.search_query import (
    negated_text,
    quoted_phrases,
    unnegated_text,
)

__all__ = [
    "COLLAPSE_MODES",
    "COMMUNICATIONS_COVERAGE",
    "COMMUNICATIONS_READ",
    "COMMUNICATIONS_SEARCH",
    "DEFAULT_SEARCH_LIMIT",
    "FOLDER_ROLES",
    "MAX_ANSWER_TEXT_CHARACTERS",
    "MAX_CONVERSATION_ID_CHARACTERS",
    "MAX_COVERAGE_DAYS",
    "MAX_CURSOR_CHARACTERS",
    "MAX_MESSAGE_TEXT_CHARACTERS",
    "MAX_QUERY_CHARACTERS",
    "MAX_READ_IDS",
    "MAX_SEARCH_LIMIT",
    "MAX_STATUS_FILTER",
    "MAX_TERMS",
    "OUTLOOK_OPEN_URL_BASE",
    "OUTLOOK_OPEN_URL_SUFFIX",
    "PARTICIPANT_MODES",
    "SCOPE_CHANGED_RESTART_REQUIRED",
    "SNIPPET_CHARACTERS",
    "STATUSES",
    "STATUS_NOT_COMPUTED",
    "STATUS_PARTIAL_STALE",
    "STATUS_READY",
    "TEXT_FALLBACK_SIMPLE_STOPWORDS",
    "THREAD_PAGE_SIZE",
    "CommunicationsReads",
    "CoverageAnswer",
    "CoverageRequest",
    "Lane",
    "LaneState",
    "MessageCoverage",
    "ParticipantView",
    "RangeCoverageView",
    "ReadAnswer",
    "ReadMessage",
    "ReadRequest",
    "SearchAnswer",
    "SearchRequest",
    "SearchResult",
    "StatusPart",
    "StatusState",
    "StatusView",
    "Versions",
    "check_coverage_request",
    "check_read_request",
    "coverage_payload",
    "message_statuses",
    "normalize_search",
    "outlook_open_url",
    "override_status_payload",
    "read_payload",
    "search_payload",
    "status_state_of",
    "status_view_payload",
]

COMMUNICATIONS_SEARCH: Final = "communications.search"
COMMUNICATIONS_READ: Final = "communications.read"
COMMUNICATIONS_COVERAGE: Final = "communications.coverage"

# --- section 16 bounds -------------------------------------------------------------------
MAX_QUERY_CHARACTERS: Final = 512
#: At most this many identifiers (requested plus found in the query) or participants.
MAX_TERMS: Final = 20
DEFAULT_SEARCH_LIMIT: Final = 20
MAX_SEARCH_LIMIT: Final = 50
SNIPPET_CHARACTERS: Final = 300
MAX_CONVERSATION_ID_CHARACTERS: Final = 2048
MAX_ADDRESS_CHARACTERS: Final = 320
MAX_READ_IDS: Final = 25
THREAD_PAGE_SIZE: Final = 25
MAX_MESSAGE_TEXT_CHARACTERS: Final = 20_000
MAX_ANSWER_TEXT_CHARACTERS: Final = 200_000
MAX_COVERAGE_DAYS: Final = 366
#: A coverage block lists at most this many gaps (and intervals), plus the totals.
MAX_COVERAGE_ITEMS: Final = 20

TEXT_FALLBACK_SIMPLE_STOPWORDS: Final = "simple_stopwords"
NO_SEARCHABLE_TERMS: Final = "no_searchable_terms"
SCOPE_CHANGED_RESTART_REQUIRED: Final = "scope_changed_restart_required"
#: Why a read message carries no text.
TEXT_NOT_REQUESTED: Final = "not_requested"
TEXT_NONE: Final = "no_text"
TEXT_ANSWER_CAP: Final = "answer_cap"
#: A message was readable before the cutoff, but the text it had then was replaced since.
HISTORICAL_VERSION_UNAVAILABLE: Final = "HISTORICAL_VERSION_UNAVAILABLE"
_NO_TEXT_BODY_STATES: Final = frozenset({"withheld", "truncated"})
PARTICIPANT_MODES: Final = ("any", "all")
COLLAPSE_MODES: Final = ("conversation", "none")
FOLDER_ROLES: Final = tuple(role.value for role in FolderRole)
#: WP-MS2 (D0 section 5): a search filters on 1 to 8 distinct final statuses.
STATUSES: Final = tuple(status.value for status in MailStatus)
MAX_STATUS_FILTER: Final = 8
#: `status_state`: no full pass yet (statuses null), some rows stale, or ready.
STATUS_NOT_COMPUTED: Final = "not_computed"
STATUS_PARTIAL_STALE: Final = "partial_stale"
STATUS_READY: Final = "ready"
_ADDRESS: Final = re.compile(r"\A[^\s@]+@[^\s@]+\Z")
#: WP-OPENURL: a read message's `open_url` is the Outlook on the web item link
#: `OUTLOOK_OPEN_URL_BASE` + the chosen item's id in EWS form, percent-encoded
#: whole (`quote(id, safe="")`) + `OUTLOOK_OPEN_URL_SUFFIX`. This is the shape
#: Microsoft Graph answers as a message's `webLink`. Neither desktop Outlook nor
#: Outlook for iOS has a link that opens one message, so the operator chose the
#: web client. WP-OPENURL-OWA: the first form (`/mail/deeplink/read/<REST id>`)
#: opened the inbox, not the message; the operator click-tested this form on a
#: production message and it opened that message (2026-12-01).
OUTLOOK_OPEN_URL_BASE: Final = "https://outlook.office365.com/owa/?ItemID="
OUTLOOK_OPEN_URL_SUFFIX: Final = "&exvsurl=1&viewmodel=ReadMessageItem"
#: A REST item id is URL-safe base64; its EWS form is standard base64 (RFC 4648
#: section 5 to section 4): `-` becomes `/` and `_` becomes `+`.
_REST_TO_EWS: Final = str.maketrans("-_", "/+")
#: An Exchange REST item id: the `AAMk` or `AQMk` prefix, then URL-safe base64
#: (`-` and `_`, never `+` or `/`), with `=` padding at the end only. Any other id
#: (a synthetic fixture's, another provider's) has no link.
_EXCHANGE_REST_ID: Final = re.compile(r"\A(?:AAMk|AQMk)[A-Za-z0-9_-]*={0,2}\Z")


# --- requests ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SearchRequest:
    query: str | None = None
    identifiers: Sequence[str] = ()
    participants: Sequence[str] = ()
    participant_mode: str = "any"
    from_utc: datetime | None = None
    to_utc: datetime | None = None
    folder_role: str | None = None
    conversation_id: str | None = None
    collapse: str = "conversation"
    limit: int = DEFAULT_SEARCH_LIMIT
    cursor: str | None = None
    #: WP-MS2: keep only conversations whose final status is one of these.
    status: Sequence[str] = ()
    known_before: datetime | None = None


@dataclass(frozen=True, slots=True)
class ReadRequest:
    message_ids: Sequence[str] = ()
    conversation_id: str | None = None
    include_text: bool = True
    cursor: str | None = None
    known_before: datetime | None = None


@dataclass(frozen=True, slots=True)
class CoverageRequest:
    from_utc: datetime
    to_utc: datetime
    source: str | None = None
    known_before: datetime | None = None


# --- answers -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Withheld:
    """A message the reader could not have read, as it is stored, before its cutoff."""

    message_id: str
    #: `after_cutoff`, `unproven` or `HISTORICAL_VERSION_UNAVAILABLE`.
    reason: str
    #: The original export records proven readable before the cutoff that carry it: each
    #: snapshot's file digest and the record's ordinal in that file.
    exports: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class AsKnown:
    """What an answer with `known_before` leaves out, and what that rests on."""

    before: datetime
    #: Stored batches by whether they were readable before the cutoff.
    batches: Mapping[str, int]
    #: The batches of which nobody knows whether they were readable before the cutoff: left
    #: out, and named, so that a reader can say so. The newest ones when there are many.
    unproven: tuple[str, ...] = ()
    withheld: tuple[Withheld, ...] = ()
    #: Search, first page only: messages of the range whose earlier text is no longer held.
    text_unavailable: int | None = None
    #: Read, and a search's own page: messages whose text is now stored from a later copy.
    #: A copy readable before the cutoff named the same body by digest; whether it also
    #: showed the text (an export may withhold a body) is not stored.
    text_by_digest: tuple[str, ...] = ()
    #: Coverage: the last covered second reached from the range's start without a gap.
    complete_through: datetime | None = None
    #: Coverage: the stage delays of the batches readable before the cutoff, latest last.
    delays: tuple[SnapshotClocks, ...] = ()


@dataclass(frozen=True, slots=True)
class Lane:
    """An observed lane of a message; an unverified one is a claim (ADR-022 decision 6)."""

    folder_role: str
    lane_verification: str


@dataclass(frozen=True, slots=True)
class Flags:
    identity_conflict: bool
    participants_reconciled: bool
    participants_disagreed: bool
    source_unavailable: bool
    search_text_flags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Versions:
    """D8: what the answer was derived and matched with."""

    search_text_versions: tuple[str, ...]
    identifier_version: str
    #: Messages whose identifier rows are not (yet) of `identifier_version`.
    identifier_version_pending: int
    #: WP-MS2: the status rule, the forward keyword list and how many automated
    #: senders stage B applied (a count, never an address).
    status_rule: str = RULE_VERSION
    forward_keywords: str = FORWARD_KEYWORDS_VERSION
    automated_senders_count: int = 0


@dataclass(frozen=True, slots=True)
class OverridePart:
    """The active override that decided a status level (WP-MS3, D0 section 5).

    `reason` (the owner's annotation) is answered by `communications.read`
    only, never by a search.
    """

    event_id: str
    status: str
    recorded_at: datetime
    newer_activity_since_override: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class StatusPart:
    """One level of a status after stage B (D0 section 5); `override` since WP-MS3."""

    status: str
    basis: str
    reasons: tuple[str, ...]
    evidence_message_ids: tuple[str, ...]
    stale: bool
    override: OverridePart | None = None


@dataclass(frozen=True, slots=True)
class StatusView:
    """A message's status and its conversation's (the message's own when it has none)."""

    conversation: StatusPart | None
    message: StatusPart | None


@dataclass(frozen=True, slots=True)
class OutlookView:
    """The message's current client facts: its last action and its follow-up flag."""

    last_verb: int | None
    last_verb_utc: datetime | None
    flag_status: str | None
    flag_start_utc: datetime | None
    flag_due_utc: datetime | None
    flag_completed_utc: datetime | None


@dataclass(frozen=True, slots=True)
class StatusState:
    """`ready`, `not_computed` or `partial_stale`, with how many messages lack a current row."""

    state: str
    stale: int


@dataclass(frozen=True, slots=True)
class LaneState:
    key_kind: str
    role: str
    lane: str
    latest_state: str
    latest_authorized: bool | None


@dataclass(frozen=True, slots=True)
class RangeCoverageView:
    """Coverage of a range (section 9); `start`/`end` `None` when nothing bounds it."""

    state: str
    start: datetime | None
    end: datetime | None
    intervals: tuple[Interval, ...]
    intervals_total: int
    gaps: tuple[Interval, ...]
    gaps_total: int
    freshness_seconds: int | None
    earliest_covered: datetime | None
    latest_covered: datetime | None
    snapshot_count: int
    lanes: tuple[LaneState, ...]


@dataclass(frozen=True, slots=True)
class SearchResult:
    message_id: str
    message_time: datetime
    subject: str | None
    sender_address: str | None
    conversation_id: str | None
    conversation_hits: int
    has_attachments: bool | None
    body_state: str
    tier: int
    rank: int
    participant_overlap: int
    matched_identifier_kinds: tuple[str, ...]
    snippet: str | None
    search_text_version: str
    flags: Flags
    lanes: tuple[Lane, ...]
    status: StatusView | None = None


@dataclass(frozen=True, slots=True)
class SearchAnswer:
    results: tuple[SearchResult, ...]
    next_cursor: str | None
    #: `scope_changed_restart_required` when the cursor's grants changed.
    cursor_state: str | None
    #: `no_searchable_terms` when the query has no term under either configuration.
    query_state: str | None
    #: `simple_stopwords` when the D4-final fallback applied.
    text_fallback: str | None
    #: The identifiers matched: requested and found in the query, normalized.
    identifiers: tuple[str, ...]
    versions: Versions
    coverage: RangeCoverageView
    status_state: StatusState = StatusState(STATUS_NOT_COMPUTED, 0)
    as_known: AsKnown | None = None


@dataclass(frozen=True, slots=True)
class ParticipantSource:
    observation_id: str
    folder_role: str
    lane_verification: str


@dataclass(frozen=True, slots=True)
class ParticipantView:
    field: str
    address: str
    #: Ruling M7: the observations (and their lanes) whose participants carry it.
    sources: tuple[ParticipantSource, ...]


@dataclass(frozen=True, slots=True)
class ObservationSummary:
    count: int
    by_classification: Mapping[str, int]
    by_folder_role: Mapping[str, int]
    by_lane_verification: Mapping[str, int]
    #: The times of the observation the text pointer names.
    selected_utc: datetime | None
    received_utc: datetime | None
    sent_utc: datetime | None


@dataclass(frozen=True, slots=True)
class MessageCoverage:
    """D8: the declared window and states of the message's text snapshot."""

    snapshot_id: str
    start: datetime | None
    end: datetime | None
    coverage_state: str | None
    lanes: tuple[Mapping[str, object], ...]


@dataclass(frozen=True, slots=True)
class ReadMessage:
    message_id: str
    message_time: datetime
    message_time_basis: str
    subject: str | None
    sender_address: str | None
    conversation_id: str | None
    has_attachments: bool | None
    body_state: str
    content_type: str
    body_utf8_bytes: int
    flags: Flags
    participants: tuple[ParticipantView, ...]
    observations: ObservationSummary
    text_snapshot_id: str
    text_record_ordinal: int
    first_snapshot_id: str
    latest_snapshot_id: str
    coverage: MessageCoverage
    identifiers: tuple[str, ...]
    search_text_version: str
    search_text: str | None
    truncated: bool
    text_omitted: str | None
    status: StatusView | None = None
    outlook: OutlookView | None = None
    #: WP-OPENURL: the Outlook on the web link to the message's chosen item, or None.
    open_url: str | None = None


@dataclass(frozen=True, slots=True)
class ReadAnswer:
    messages: tuple[ReadMessage, ...]
    not_found: tuple[str, ...]
    next_cursor: str | None
    cursor_state: str | None
    identifier_version: str
    status_state: StatusState = StatusState(STATUS_NOT_COMPUTED, 0)
    automated_senders_count: int = 0
    as_known: AsKnown | None = None


@dataclass(frozen=True, slots=True)
class CoverageAnswer:
    source: str | None
    coverage: RangeCoverageView
    as_known: AsKnown | None = None


# --- normalization -----------------------------------------------------------------------


def _instant(value: object, detail: SafeDetail) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None or value.microsecond:
        raise InvalidRequestError(detail)
    return value


def _choice(value: object, choices: Sequence[str], detail: SafeDetail) -> str:
    if not isinstance(value, str) or value not in choices:
        raise InvalidRequestError(detail, allowed_values={detail: choices})
    return value


def _strings(value: object, detail: SafeDetail) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise InvalidRequestError(detail)
    if len(value) > MAX_TERMS or not all(isinstance(item, str) for item in value):
        raise InvalidRequestError(detail)
    return tuple(value)


def _conversation_id(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_CONVERSATION_ID_CHARACTERS
    ):
        raise InvalidRequestError(SafeDetail.CONVERSATION_ID)
    return value


def _known_before(value: object) -> datetime | None:
    """The cutoff, at full precision: the comparison is strict, so a microsecond counts."""
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise InvalidRequestError(SafeDetail.KNOWN_BEFORE)
    return value


@dataclass(frozen=True, slots=True)
class _Search:
    query: str | None
    identifiers: tuple[TechnicalIdentifier, ...]
    participants: tuple[str, ...]
    participant_mode: str
    from_utc: datetime | None
    to_utc: datetime | None
    folder_role: str | None
    conversation_id: str | None
    collapse: str
    limit: int
    statuses: tuple[str, ...] = ()
    known_before: datetime | None = None

    def document(self) -> dict[str, object]:
        """The request without cursor and limit, as the binding covers it.

        WP-MS2: the status filter and the status rule are bound too, so a cursor
        never continues under another filter or rule.
        """
        return {
            "collapse": self.collapse,
            "conversation_id": self.conversation_id,
            "folder_role": self.folder_role,
            "from_utc": None if self.from_utc is None else instant_token(self.from_utc),
            "identifiers": [identifier.normalized for identifier in self.identifiers],
            "participant_mode": self.participant_mode,
            "participants": list(self.participants),
            "query": self.query,
            "status": list(self.statuses),
            "status_rule": RULE_VERSION,
            "to_utc": None if self.to_utc is None else instant_token(self.to_utc),
            **_bound_cutoff(self.known_before),
        }


def _bound_cutoff(known_before: datetime | None) -> dict[str, object]:
    """The cutoff in a cursor's binding; nothing without one, so earlier cursors still bind."""
    return {} if known_before is None else {"known_before": known_before.isoformat()}


def normalize_search(request: SearchRequest, identifier_version: str | None) -> _Search:
    """Section 16 bounds and the R6/R11 identifier rules; `invalid_request` otherwise.

    With `identifier_version` `None` (the command's shape check, before the
    configured read version is known) the identifier items are checked as
    strings only: none is normalized and nothing is merged from the query.
    """
    raw: object = request.query  # typed by the dataclass, checked as received
    query: str | None = None
    if raw is not None:
        if not isinstance(raw, str) or len(raw) > MAX_QUERY_CHARACTERS:
            raise InvalidRequestError(SafeDetail.QUERY)
        query = raw.strip() or None
    requested: set[TechnicalIdentifier] = set()
    for item in _strings(request.identifiers, SafeDetail.IDENTIFIERS):
        if identifier_version is None:
            continue
        identifier = normalize_identifier_query(item, version=identifier_version)
        if identifier is None:  # R11: zero or several identifiers
            raise InvalidRequestError(SafeDetail.IDENTIFIERS)
        requested.add(identifier)
    if query is not None and identifier_version is not None:  # R6: the query's, too
        requested.update(extract_identifiers(unnegated_text(query), version=identifier_version))
    if len(requested) > MAX_TERMS:
        raise InvalidRequestError(SafeDetail.IDENTIFIERS)
    participants: set[str] = set()
    for item in _strings(request.participants, SafeDetail.PARTICIPANTS):
        address = item.strip().lower()
        if len(address) > MAX_ADDRESS_CHARACTERS or _ADDRESS.fullmatch(address) is None:
            raise InvalidRequestError(SafeDetail.PARTICIPANTS)
        participants.add(address)
    mode = _choice(request.participant_mode, PARTICIPANT_MODES, SafeDetail.PARTICIPANT_MODE)
    from_utc = _instant(request.from_utc, SafeDetail.FROM_UTC)
    to_utc = _instant(request.to_utc, SafeDetail.TO_UTC)
    if from_utc is not None and to_utc is not None and from_utc > to_utc:
        raise InvalidRequestError(SafeDetail.TO_UTC)
    folder_role = None
    if request.folder_role is not None:
        folder_role = _choice(request.folder_role, FOLDER_ROLES, SafeDetail.FOLDER_ROLE)
    conversation_id = _conversation_id(request.conversation_id)
    collapse = _choice(request.collapse, COLLAPSE_MODES, SafeDetail.COLLAPSE)
    if conversation_id is not None:  # one conversation: nothing to collapse
        collapse = "none"
    limit = request.limit
    if type(limit) is not int or not 1 <= limit <= MAX_SEARCH_LIMIT:
        raise InvalidRequestError(SafeDetail.LIMIT)
    if request.cursor is not None and not isinstance(request.cursor, str):
        raise InvalidRequestError(SafeDetail.CURSOR)
    statuses = _statuses(request.status)
    known_before = _known_before(request.known_before)
    if known_before is not None and statuses:
        # A status is derived from every message held now, later ones included.
        raise InvalidRequestError(SafeDetail.STATUS)
    return _Search(
        query=query,
        identifiers=tuple(sorted(requested)),
        participants=tuple(sorted(participants)),
        participant_mode=mode,
        from_utc=from_utc,
        to_utc=to_utc,
        folder_role=folder_role,
        conversation_id=conversation_id,
        collapse=collapse,
        limit=limit,
        statuses=statuses,
        known_before=known_before,
    )


def _statuses(value: object) -> tuple[str, ...]:
    """WP-MS2: 0 (no filter) or 1 to 8 distinct status values; `invalid_request` otherwise."""
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise InvalidRequestError(SafeDetail.STATUS)
    items = tuple(value)
    if len(items) > MAX_STATUS_FILTER or len(set(items)) != len(items):
        raise InvalidRequestError(SafeDetail.STATUS)
    for item in items:
        if not isinstance(item, str) or item not in STATUSES:
            raise InvalidRequestError(
                SafeDetail.STATUS, allowed_values={SafeDetail.STATUS: STATUSES}
            )
    return tuple(sorted(items))


def check_read_request(request: ReadRequest) -> tuple[str | None, tuple[str, ...]]:
    """Section 16 shape of a read: the conversation, or the deduplicated ids.

    Exactly one of `message_ids` and `conversation_id`; a cursor only with a
    conversation; `invalid_request` with one SafeDetail field token otherwise.
    """
    if type(request.include_text) is not bool:
        raise InvalidRequestError(SafeDetail.INCLUDE_TEXT)
    _known_before(request.known_before)
    conversation_id = _conversation_id(request.conversation_id)
    ids: object = request.message_ids
    has_ids = not (isinstance(ids, Sequence) and not isinstance(ids, str) and len(ids) == 0)
    if (conversation_id is None) == (not has_ids):  # exactly one of the two
        raise InvalidRequestError(
            SafeDetail.MESSAGE_IDS if conversation_id is None else SafeDetail.CONVERSATION_ID
        )
    if conversation_id is not None:
        if request.cursor is not None and not isinstance(request.cursor, str):
            raise InvalidRequestError(SafeDetail.CURSOR)
        return conversation_id, ()
    if request.cursor is not None:
        raise InvalidRequestError(SafeDetail.CURSOR)
    return None, _message_ids(request.message_ids)


def check_coverage_request(request: CoverageRequest) -> tuple[datetime, datetime, str | None]:
    """Section 16 shape of a coverage read: the range (at most 366 days) and the source."""
    start = _instant(request.from_utc, SafeDetail.FROM_UTC)
    end = _instant(request.to_utc, SafeDetail.TO_UTC)
    if start is None:
        raise InvalidRequestError(SafeDetail.FROM_UTC)
    if end is None or end < start or end - start > timedelta(days=MAX_COVERAGE_DAYS):
        raise InvalidRequestError(SafeDetail.TO_UTC)
    _known_before(request.known_before)
    source = request.source
    if source is not None:
        try:
            validate_identifier(source, IdKind.INGEST_SOURCE)
        except InvalidIdentifierError:
            raise InvalidRequestError(SafeDetail.SOURCE) from None
    return start, end, source


def _message_ids(value: object) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise InvalidRequestError(SafeDetail.MESSAGE_IDS)
    if not 1 <= len(value) <= MAX_READ_IDS:
        raise InvalidRequestError(SafeDetail.MESSAGE_IDS)
    ids: list[str] = []
    for item in value:
        try:
            validate_identifier(item, IdKind.COMMUNICATION_MESSAGE)
        except InvalidIdentifierError:
            raise InvalidRequestError(SafeDetail.MESSAGE_IDS) from None
        if item not in ids:
            ids.append(item)
    return tuple(ids)


# --- coverage ----------------------------------------------------------------------------


def _lane_states(summary: CoverageSummary) -> tuple[LaneState, ...]:
    return tuple(
        LaneState(
            key_kind=lane.key_kind,
            role=lane.role,
            lane=lane.lane,
            latest_state=lane.latest_state,
            latest_authorized=lane.latest_authorized,
        )
        for lane in summary.lanes
    )


def range_view(
    summary: CoverageSummary, start: datetime | None, end: datetime | None
) -> RangeCoverageView:
    """`[start, end]` over the summary; a missing bound is the covered edge (R13)."""
    earliest = summary.intervals[0].start if summary.intervals else None
    start = start if start is not None else earliest
    end = end if end is not None else summary.latest_covered
    intervals: tuple[Interval, ...] = ()
    gaps: tuple[Interval, ...] = ()
    state = RangeState.NONE.value
    if start is not None and end is not None and start <= end:
        measured = range_coverage(summary.intervals, start=start, end=end)
        state, gaps = measured.state.value, measured.gaps
        intervals = tuple(
            Interval(max(i.start, measured.start), min(i.end, measured.end))
            for i in summary.intervals
            if i.end >= measured.start and i.start <= measured.end
        )
    return RangeCoverageView(
        state=state,
        start=start,
        end=end,
        intervals=intervals[:MAX_COVERAGE_ITEMS],
        intervals_total=len(intervals),
        gaps=gaps[:MAX_COVERAGE_ITEMS],
        gaps_total=len(gaps),
        freshness_seconds=summary.freshness_seconds,
        earliest_covered=earliest,
        latest_covered=summary.latest_covered,
        snapshot_count=summary.snapshots,
        lanes=_lane_states(summary),
    )


# --- the service -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Cutoff:
    """The stored batches against one reader's cutoff (`domain.communications.availability`)."""

    before: datetime
    clocks: Mapping[str, SnapshotClocks]

    def of(self, snapshot_id: str) -> Eligibility:
        return eligibility(self.clocks.get(snapshot_id), self.before)

    @property
    def proven(self) -> tuple[str, ...]:
        """What may be used. A batch committed after the clocks were read is not on it."""
        return tuple(s for s in sorted(self.clocks) if self.of(s) is Eligibility.BEFORE)

    def by_digest(self, texts: Iterable[tuple[str, str]]) -> tuple[str, ...]:
        """Of `(message, batch of its stored text)`, the messages whose batch was not readable
        before the cutoff."""
        return tuple(
            message_id
            for message_id, snapshot_id in texts
            if self.of(snapshot_id) is not Eligibility.BEFORE
        )

    def as_known(self, **found: object) -> AsKnown:
        batches = _counted(self.of(s).value for s in self.clocks)
        unproven = sorted(
            (c for s, c in self.clocks.items() if self.of(s) is Eligibility.UNPROVEN),
            key=lambda clocks: (clocks.first_seen_at, clocks.snapshot_id),
        )
        named = tuple(clocks.snapshot_id for clocks in unproven[-MAX_COVERAGE_ITEMS:])
        return replace(AsKnown(self.before, batches, named), **found)  # type: ignore[arg-type]


def _record_of(
    observations: Iterable[CommunicationObservationRecord], text: CommunicationProjection
) -> CommunicationObservationRecord | None:
    """The observation of the record a stored text comes from."""
    source = (text.text_snapshot_id, text.text_record_ordinal)
    return next((o for o in observations if (o.snapshot_id, o.record_ordinal) == source), None)


def _same_body(one: CommunicationObservationRecord, other: CommunicationObservationRecord) -> bool:
    """As `CommunicationsRepository.list_text_known` compares two copies."""
    cut = ReasonCode.BODY_TRUNCATED.value
    return (one.body_sha256, one.unique_body_sha256, cut in one.reasons) == (
        other.body_sha256,
        other.unique_body_sha256,
        cut in other.reasons,
    )


class CommunicationsReads:
    """The three reads (module docstring)."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], AbstractContextManager[UnitOfWork]],
        identifier_version: str = IDENTIFIER_VERSION,
        clock: Callable[[], datetime] = utc_now,
        automated_senders: Sequence[str] = (),
    ) -> None:
        self._unit_of_work = unit_of_work
        self._identifier_version = identifier_version
        self._clock = clock
        #: `MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS`, parsed (case-folded ASCII):
        #: stage B of the status at read time (ruling Q10), never stored.
        self._automated = tuple(sorted({a.casefold() for a in automated_senders}))

    # --- cursors --------------------------------------------------------------------------

    def _cursor(
        self,
        token: str | None,
        *,
        parse: Callable[[object], SearchPosition | ThreadPosition],
        binding: str,
        scope: str,
    ) -> SearchPosition | ThreadPosition | bool | None:
        """The position after which to continue; `False` when the scope changed."""
        if token is None:
            return None
        try:
            cursor = decode_cursor(token, parse)
        except CursorMalformedError:
            raise InvalidRequestError(SafeDetail.CURSOR) from None
        if cursor.binding != binding:
            raise ConflictError(SafeDetail.CURSOR)
        if cursor.scope != scope:
            return False
        position = cursor.position
        if isinstance(position, ContextPosition):  # pragma: no cover - `parse` never yields one
            raise InvalidRequestError(SafeDetail.CURSOR)
        return position

    @staticmethod
    def _scope(grants: Iterable[tuple[str, str | None]] | None) -> str:
        return scope_digest(grant_digest(grants))

    def _coverage(
        self, unit: UnitOfWork, principal_id: str, cutoff: _Cutoff | None
    ) -> CoverageSummary:
        sources = communications_source_ids(unit, principal_id)
        return self._summary(unit, principal_id, sources, cutoff)

    def _summary(
        self, unit: UnitOfWork, principal_id: str, sources: Sequence[str], cutoff: _Cutoff | None
    ) -> CoverageSummary:
        only = None if cutoff is None else cutoff.proven
        return summarize_coverage(
            coverage_facts(unit, principal_id, sources, only=only),
            now=self._clock() if cutoff is None else cutoff.before,
        )

    @staticmethod
    def _cutoff(
        unit: UnitOfWork,
        principal_id: str,
        known_before: datetime | None,
        sources: Sequence[str] | None = None,
    ) -> _Cutoff | None:
        if known_before is None:
            return None
        if sources is None:
            sources = communications_source_ids(unit, principal_id)
        found = unit.ingestion.list_snapshot_clocks(principal_id, sources)
        return _Cutoff(known_before, {clocks.snapshot_id: clocks for clocks in found})

    def _versions(self, unit: UnitOfWork, principal_id: str) -> Versions:
        repository = unit.communications
        return Versions(
            search_text_versions=repository.list_search_text_versions(principal_id),
            identifier_version=self._identifier_version,
            identifier_version_pending=repository.count_identifier_version_pending(
                principal_id, self._identifier_version
            ),
            automated_senders_count=len(self._automated),
        )

    # --- search ---------------------------------------------------------------------------

    def search(
        self,
        principal_id: str,
        request: SearchRequest,
        *,
        grants: Iterable[tuple[str, str | None]] | None = None,
    ) -> SearchAnswer:
        normalized = normalize_search(request, self._identifier_version)
        binding = cursor_binding(
            capability=COMMUNICATIONS_SEARCH,
            principal_id=principal_id,
            request=normalized.document(),
            identifier_version=self._identifier_version,
        )
        scope = self._scope(grants)
        after = self._cursor(request.cursor, parse=search_position, binding=binding, scope=scope)
        with self._unit_of_work() as unit:
            repository = unit.communications
            versions = self._versions(unit, principal_id)
            cutoff = self._cutoff(unit, principal_id, normalized.known_before)
            only = None if cutoff is None else cutoff.proven
            summary = self._coverage(unit, principal_id, cutoff)
            coverage = range_view(summary, normalized.from_utc, normalized.to_utc)
            identifiers = tuple(identifier.normalized for identifier in normalized.identifiers)
            status_summary = repository.status_summary(principal_id, rule_version=RULE_VERSION)
            state = status_state_of(status_summary)
            if after is False or (normalized.statuses and state.state == STATUS_NOT_COMPUTED):
                # A status filter before the first full pass matches nothing (D0 section 5).
                return SearchAnswer(
                    results=(),
                    next_cursor=None,
                    cursor_state=SCOPE_CHANGED_RESTART_REQUIRED if after is False else None,
                    query_state=None,
                    text_fallback=None,
                    identifiers=identifiers,
                    versions=versions,
                    coverage=coverage,
                    status_state=state,
                )
            query, query_state, fallback, english_terms = normalized.query, None, False, False
            if query is not None:
                shape = repository.search_query_shape(query)
                if shape.simple_nodes == 0:  # R8: flag, do not refuse
                    query, query_state = None, NO_SEARCHABLE_TERMS
                else:
                    english_terms = shape.english_nodes > 0
                    # D4-final: `english` dropped a lexeme `simple` keeps.
                    fallback = shape.english_nodes < shape.simple_nodes
            position = after if isinstance(after, SearchPosition) else None
            rows = repository.search_messages(
                principal_id,
                CommunicationSearchQuery(
                    query=query,
                    english_terms=english_terms,
                    text_fallback=fallback,
                    phrases=quoted_phrases(query) if query is not None else (),
                    excluded=(negated_text(query) or None) if query is not None else None,
                    identifiers=tuple(
                        (identifier.kind.value, identifier.value)
                        for identifier in normalized.identifiers
                    ),
                    identifier_version=self._identifier_version,
                    participants=normalized.participants,
                    participants_all=normalized.participant_mode == "all",
                    from_utc=normalized.from_utc,
                    to_utc=normalized.to_utc,
                    folder_role=normalized.folder_role,
                    conversation_id=normalized.conversation_id,
                    collapse=normalized.collapse == "conversation",
                    statuses=normalized.statuses,
                    automated_senders=self._automated,
                    only_snapshots=only,
                    after=None
                    if position is None
                    else (
                        position.tier,
                        position.rank,
                        position.overlap,
                        position.message_time,
                        position.message_id,
                    ),
                    limit=normalized.limit + 1,
                ),
            )
            page = rows[: normalized.limit]
            lanes = repository.list_message_lanes(
                principal_id, [row.message_id for row in page], only=only
            )
            as_known = None
            if cutoff is not None and position is not None:
                as_known = cutoff.as_known()
            elif cutoff is not None:
                as_known = cutoff.as_known(
                    text_unavailable=repository.count_text_replaced(
                        principal_id,
                        cutoff.proven,
                        from_utc=normalized.from_utc,
                        to_utc=normalized.to_utc,
                    )
                )
            if as_known is not None and cutoff is not None and page:
                ids = [row.message_id for row in page]
                origin = repository.text_snapshots(principal_id, ids)
                texts = cutoff.by_digest((one, origin[one]) for one in ids)
                as_known = replace(as_known, text_by_digest=texts)
            statuses = self._statuses(
                repository.list_status_views(principal_id, [row.message_id for row in page])
                if page and state.state != STATUS_NOT_COMPUTED and cutoff is None
                else (),
                status_summary,
                summary,
            )
        next_cursor = None
        if len(rows) > normalized.limit and page:
            last = page[-1]
            next_cursor = encode_cursor(
                CommunicationsCursor(
                    binding=binding,
                    scope=scope,
                    position=SearchPosition(
                        last.tier, last.rank, last.overlap, last.message_time, last.message_id
                    ),
                )
            )
        return SearchAnswer(
            results=tuple(
                _result(row, lanes.get(row.message_id, ()), statuses.get(row.message_id))
                for row in page
            ),
            next_cursor=next_cursor,
            cursor_state=None,
            query_state=query_state,
            text_fallback=TEXT_FALLBACK_SIMPLE_STOPWORDS if fallback else None,
            identifiers=identifiers,
            versions=versions,
            coverage=coverage,
            status_state=state,
            as_known=as_known,
        )

    # --- status (WP-MS2, D0 section 5) ---------------------------------------------------

    def _statuses(
        self,
        views: Sequence[CommunicationStatusViewRecord],
        status_summary: CommunicationStatusSummary,
        coverage: CoverageSummary | None,
        *,
        with_reasons: bool = False,
    ) -> dict[str, tuple[StatusView, OutlookView]]:
        """`message_statuses` under this service's automated senders (stage B)."""
        return message_statuses(
            views,
            status_summary,
            coverage,
            automated=frozenset(self._automated),
            with_reasons=with_reasons,
        )

    # --- read -----------------------------------------------------------------------------

    def read(
        self,
        principal_id: str,
        request: ReadRequest,
        *,
        grants: Iterable[tuple[str, str | None]] | None = None,
    ) -> ReadAnswer:
        conversation_id, message_ids = check_read_request(request)
        if conversation_id is None:
            return self._read_ids(principal_id, message_ids, request)
        return self._read_thread(principal_id, conversation_id, request, grants)

    def _read_ids(
        self, principal_id: str, message_ids: tuple[str, ...], request: ReadRequest
    ) -> ReadAnswer:
        with self._unit_of_work() as unit:
            # Scoped to the Principal: a foreign id is absent exactly as an unknown one.
            found = {
                message.message_id: message
                for message in unit.communications.list_messages(principal_id, message_ids)
            }
            ordered = [found[message_id] for message_id in message_ids if message_id in found]
            cutoff = self._cutoff(unit, principal_id, request.known_before)
            known, as_known = self._known(unit, principal_id, ordered, cutoff)
            messages, state = self._assemble(
                unit, principal_id, known, request.include_text, cutoff
            )
        return ReadAnswer(
            messages=messages,
            not_found=tuple(message_id for message_id in message_ids if message_id not in found),
            next_cursor=None,
            cursor_state=None,
            identifier_version=self._identifier_version,
            status_state=state,
            automated_senders_count=len(self._automated),
            as_known=as_known,
        )

    def _read_thread(
        self,
        principal_id: str,
        conversation_id: str,
        request: ReadRequest,
        grants: Iterable[tuple[str, str | None]] | None,
    ) -> ReadAnswer:
        binding = cursor_binding(
            capability=COMMUNICATIONS_READ,
            principal_id=principal_id,
            request={
                "conversation_id": conversation_id,
                "include_text": request.include_text,
                **_bound_cutoff(request.known_before),
            },
            identifier_version=self._identifier_version,
        )
        scope = self._scope(grants)
        after = self._cursor(request.cursor, parse=thread_position, binding=binding, scope=scope)
        if after is False:
            return ReadAnswer(
                messages=(),
                not_found=(),
                next_cursor=None,
                cursor_state=SCOPE_CHANGED_RESTART_REQUIRED,
                identifier_version=self._identifier_version,
                automated_senders_count=len(self._automated),
            )
        position = after if isinstance(after, ThreadPosition) else None
        with self._unit_of_work() as unit:
            rows = unit.communications.list_conversation_page(
                principal_id,
                conversation_id,
                after=None if position is None else (position.message_time, position.message_id),
                limit=THREAD_PAGE_SIZE + 1,
            )
            page = rows[:THREAD_PAGE_SIZE]
            cutoff = self._cutoff(unit, principal_id, request.known_before)
            known, as_known = self._known(unit, principal_id, page, cutoff)
            messages, state = self._assemble(
                unit, principal_id, known, request.include_text, cutoff
            )
        next_cursor = None
        if len(rows) > THREAD_PAGE_SIZE:
            last = page[-1]
            next_cursor = encode_cursor(
                CommunicationsCursor(
                    binding=binding,
                    scope=scope,
                    position=ThreadPosition(last.message_time, last.message_id),
                )
            )
        not_found = (conversation_id,) if not rows and position is None else ()
        return ReadAnswer(
            messages=messages,
            not_found=not_found,
            next_cursor=next_cursor,
            cursor_state=None,
            identifier_version=self._identifier_version,
            status_state=state,
            automated_senders_count=len(self._automated),
            as_known=as_known,
        )

    @staticmethod
    def _known(
        unit: UnitOfWork,
        principal_id: str,
        messages: Sequence[CommunicationMessageRecord],
        cutoff: _Cutoff | None,
    ) -> tuple[Sequence[CommunicationMessageRecord], AsKnown | None]:
        """The messages readable, as stored, before the cutoff; every other one withheld.

        A message's own columns come from the snapshot that created it, which must have been
        readable, and its text must be proven by one that was (`list_text_known`). When an
        earlier text was replaced, the records of the original exports that carry it are named.
        """
        if cutoff is None:
            return messages, None
        proven = unit.communications.list_text_known(
            principal_id, [message.message_id for message in messages], cutoff.proven
        )
        known: list[CommunicationMessageRecord] = []
        withheld: list[Withheld] = []
        for message in messages:
            first = cutoff.of(message.first_snapshot_id)
            if first is Eligibility.BEFORE and message.message_id in proven:
                known.append(message)
                continue
            seen = unit.communications.list_observations(principal_id, message.message_id)
            exports = sorted(
                (snapshot.file_sha256, observation.record_ordinal)
                for observation in seen
                if cutoff.of(observation.snapshot_id) is Eligibility.BEFORE
                and (snapshot := unit.ingestion.get_snapshot(principal_id, observation.snapshot_id))
                is not None
            )
            states = {cutoff.of(observation.snapshot_id) for observation in seen}
            reason = Eligibility.AFTER.value
            if exports:
                reason = HISTORICAL_VERSION_UNAVAILABLE
            elif Eligibility.UNPROVEN in states or not states:
                reason = Eligibility.UNPROVEN.value
            withheld.append(Withheld(message.message_id, reason, tuple(exports)))
        return known, cutoff.as_known(
            withheld=tuple(withheld),
            text_by_digest=cutoff.by_digest(
                (message.message_id, message.projection.text_snapshot_id) for message in known
            ),
        )

    def _assemble(
        self,
        unit: UnitOfWork,
        principal_id: str,
        messages: Sequence[CommunicationMessageRecord],
        include_text: bool,
        cutoff: _Cutoff | None = None,
    ) -> tuple[tuple[ReadMessage, ...], StatusState]:
        repository = unit.communications
        status_summary = repository.status_summary(principal_id, rule_version=RULE_VERSION)
        state = status_state_of(status_summary)
        # The read loads no coverage summary, so the coverage reasons are the
        # search's alone (D0 section 5: at most 2 extra statements).
        statuses = self._statuses(
            repository.list_status_views(principal_id, [m.message_id for m in messages])
            if messages and state.state != STATUS_NOT_COMPUTED and cutoff is None
            else (),
            status_summary,
            None,
            with_reasons=True,
        )
        # WP-OPENURL: one statement per read, whatever the page size (none when empty).
        provider_ids = repository.list_open_provider_ids(
            principal_id, [m.message_id for m in messages]
        )
        windows: dict[str, MessageCoverage] = {}
        budget = MAX_ANSWER_TEXT_CHARACTERS
        assembled: list[ReadMessage] = []
        for message in messages:
            projection = message.projection
            observations = repository.list_observations(principal_id, message.message_id)
            latest_snapshot_id = message.latest_snapshot_id
            pointed = _record_of(observations, projection)
            if cutoff is not None:
                observations = tuple(
                    o for o in observations if cutoff.of(o.snapshot_id) is Eligibility.BEFORE
                )
                if pointed is not None and pointed not in observations:
                    # The copy that proves the text (`_known`), never the later one.
                    pointed = next((o for o in observations if _same_body(o, pointed)), None)
                if cutoff.of(latest_snapshot_id) is not Eligibility.BEFORE:
                    latest_snapshot_id = (
                        projection.text_snapshot_id if pointed is None else pointed.snapshot_id
                    )
            participants = tuple(
                ParticipantView(
                    field=participant.field,
                    address=participant.address,
                    sources=tuple(
                        ParticipantSource(
                            observation.observation_id,
                            observation.folder_role,
                            observation.lane_verification,
                        )
                        for observation in observations
                        if participant.address
                        in observation.participants.get(participant.field, ())
                    ),
                )
                for participant in repository.list_participants(principal_id, message.message_id)
                if cutoff is None
                or any(
                    participant.address in observation.participants.get(participant.field, ())
                    for observation in observations
                )
            )
            snapshot_id, ordinal = projection.text_snapshot_id, projection.text_record_ordinal
            if pointed is not None:
                snapshot_id, ordinal = pointed.snapshot_id, pointed.record_ordinal
            if snapshot_id not in windows:
                window = unit.ingestion.get_coverage_window(principal_id, snapshot_id)
                windows[snapshot_id] = MessageCoverage(
                    snapshot_id=snapshot_id,
                    start=None if window is None else window.start_utc,
                    end=None if window is None else window.end_utc,
                    coverage_state=None if window is None else window.coverage_state,
                    lanes=() if window is None else tuple(window.lane_states),
                )
            identifiers = tuple(
                sorted(
                    TechnicalIdentifier(IdentifierKind(row.kind), row.value).normalized
                    for row in repository.list_identifiers(principal_id, message.message_id)
                    if row.extractor_version == self._identifier_version
                )
            )
            text, truncated, omitted = None, False, None
            if not include_text:
                omitted = TEXT_NOT_REQUESTED
            elif projection.body_state in _NO_TEXT_BODY_STATES or projection.search_text is None:
                omitted = TEXT_NONE  # a withheld body is never returned (section 13)
            else:
                text = projection.search_text[:MAX_MESSAGE_TEXT_CHARACTERS]
                truncated = len(projection.search_text) > MAX_MESSAGE_TEXT_CHARACTERS
                if len(text) > budget:
                    text, truncated, omitted = None, False, TEXT_ANSWER_CAP
                else:
                    budget -= len(text)
            assembled.append(
                ReadMessage(
                    message_id=message.message_id,
                    message_time=message.message_time,
                    message_time_basis=message.message_time_basis,
                    subject=message.subject,
                    sender_address=message.sender_address,
                    conversation_id=message.conversation_id,
                    has_attachments=message.has_attachments,
                    body_state=projection.body_state,
                    content_type=projection.content_type,
                    body_utf8_bytes=projection.body_utf8_bytes,
                    flags=Flags(
                        identity_conflict=message.identity_conflict,
                        participants_reconciled=message.participants_reconciled,
                        participants_disagreed=message.participants_disagreed,
                        source_unavailable=message.source_unavailable,
                        search_text_flags=projection.search_text_flags,
                    ),
                    participants=participants,
                    observations=ObservationSummary(
                        count=len(observations),
                        by_classification=_counted(o.classification for o in observations),
                        by_folder_role=_counted(o.folder_role for o in observations),
                        by_lane_verification=_counted(o.lane_verification for o in observations),
                        selected_utc=None if pointed is None else pointed.selected_utc,
                        received_utc=None if pointed is None else pointed.received_utc,
                        sent_utc=None if pointed is None else pointed.sent_utc,
                    ),
                    text_snapshot_id=snapshot_id,
                    text_record_ordinal=ordinal,
                    first_snapshot_id=message.first_snapshot_id,
                    latest_snapshot_id=latest_snapshot_id,
                    coverage=windows[snapshot_id],
                    identifiers=identifiers,
                    search_text_version=projection.search_text_version,
                    search_text=text,
                    truncated=truncated,
                    text_omitted=omitted,
                    status=status[0] if (status := statuses.get(message.message_id)) else None,
                    outlook=status[1] if status else None,
                    open_url=outlook_open_url(provider_ids.get(message.message_id)),
                )
            )
        return tuple(assembled), state

    # --- coverage -------------------------------------------------------------------------

    def status_view(
        self, principal_id: str, message_id: str
    ) -> tuple[StatusView | None, StatusState]:
        """One message's status levels as `communications.read` answers them (WP-MS3).

        The override writes answer the effective status with it: the state row
        and the status join, the reasons included (the owner's own).
        """
        with self._unit_of_work() as unit:
            repository = unit.communications
            status_summary = repository.status_summary(principal_id, rule_version=RULE_VERSION)
            state = status_state_of(status_summary)
            statuses = self._statuses(
                repository.list_status_views(principal_id, [message_id]),
                status_summary,
                None,
                with_reasons=True,
            )
        found = statuses.get(message_id)
        return (None if found is None else found[0]), state

    def coverage(self, principal_id: str, request: CoverageRequest) -> CoverageAnswer:
        start, end, source = check_coverage_request(request)
        with self._unit_of_work() as unit:
            sources = communications_source_ids(unit, principal_id)
            if source is not None:
                if source not in sources:  # unknown and foreign alike
                    raise NotFoundError(SafeDetail.SOURCE)
                sources = (source,)
            cutoff = self._cutoff(unit, principal_id, request.known_before, sources)
            summary = self._summary(unit, principal_id, sources, cutoff)
        as_known = None
        if cutoff is not None:
            delays = sorted(
                (
                    clocks
                    for clocks in cutoff.clocks.values()
                    if clocks.window_end is None or clocks.window_end >= start
                ),
                key=lambda clocks: (clocks.first_seen_at, clocks.snapshot_id),
            )
            as_known = cutoff.as_known(
                complete_through=complete_through(summary.intervals, start),
                delays=tuple(delays[-MAX_COVERAGE_ITEMS:]),
            )
        return CoverageAnswer(
            source=source, coverage=range_view(summary, start, end), as_known=as_known
        )


def message_statuses(
    views: Sequence[CommunicationStatusViewRecord],
    status_summary: CommunicationStatusSummary,
    coverage: CoverageSummary | None,
    *,
    automated: frozenset[str],
    with_reasons: bool = False,
    only: Collection[str] | None = None,
) -> dict[str, tuple[StatusView, OutlookView]]:
    """Per message: its status after stage B (and, on a search, the coverage reasons).

    The one builder of every answered status part: `communications.search`,
    `communications.read`, the override writes and, since WP-MCS,
    `meetings.context.read` (which answers a search's parts: `coverage` given,
    no reasons) all call it.

    WP-MS3: a level decided by an override carries it (`override`), with the
    owner's reason only `with_reasons` (`communications.read`); a
    conversation override is answered as stored, stage B never reaching it.
    A conversation whose basis is `override` through a member's message
    override names that member's event (C1, N-2), from the same rows.

    WP-MCS C1 (F-1): with `only`, the parts of those messages alone (every
    row still a member of its conversation's facts), so a context does not
    build the parts of the members it does not answer; each answered part is
    the one built without it.
    """
    fingerprint = None if status_summary.state is None else status_summary.state.self_fingerprint
    members: dict[str, list[CommunicationStatusViewRecord]] = {}
    for view in views:
        if view.status.conversation_id is not None:
            members.setdefault(view.status.conversation_id, []).append(view)
    answers: dict[str, tuple[StatusView, OutlookView]] = {}
    for view in views:
        row = view.status
        if only is not None and row.message_id not in only:
            continue
        stale = row.rule_version != RULE_VERSION or row.self_fingerprint != fingerprint
        final = finalize_message(
            row.status,
            row.basis,
            row.reasons,
            row.evidence_message_ids,
            automation_sensitive=row.automation_sensitive,
            sender_address=view.sender_address,
            automated=automated,
        )
        message = _part(
            final,
            stale,
            view.message_time,
            coverage,
            _override_part(row, view.override_reason if with_reasons else None),
        )
        conversation: StatusPart | None = message
        if row.conversation_id is not None:
            stored = view.conversation
            if stored is None:
                conversation = None
            else:
                group = members.get(row.conversation_id, [])
                facts = [(_stored(v.status), v.message_time, v.sender_address) for v in group]
                whole = finalize_conversation(
                    facts,
                    automated=automated,
                    override=None
                    if stored.active_override_event_id is None
                    else FinalStatus(
                        MailStatus(stored.status),
                        StoredBasis(stored.basis),
                        stored.reasons,
                        stored.evidence_message_ids,
                    ),
                )
                decided = _override_part(
                    stored,
                    view.conversation_override_reason if with_reasons else None,
                )
                if decided is None and whole.basis is StoredBasis.OVERRIDE:
                    # N-2: a member's message override decided the conversation;
                    # name that event (its row is in the same statement's answer).
                    decider = conversation_decider(facts, automated=automated)
                    member = next((v for v in group if v.status.message_id == decider), None)
                    if member is not None:
                        decided = _override_part(
                            member.status,
                            member.override_reason if with_reasons else None,
                        )
                conversation = _part(
                    whole,
                    stored.rule_version != RULE_VERSION or stored.self_fingerprint != fingerprint,
                    stored.latest_message_time,
                    coverage,
                    decided,
                )
        answers[row.message_id] = (
            StatusView(conversation=conversation, message=message),
            OutlookView(
                last_verb=row.outlook_last_verb,
                last_verb_utc=row.outlook_last_verb_utc,
                flag_status=row.outlook_flag_status,
                flag_start_utc=row.outlook_flag_start_utc,
                flag_due_utc=row.outlook_flag_due_utc,
                flag_completed_utc=row.outlook_flag_completed_utc,
            ),
        )
    return answers


def _counted(values: Iterable[str]) -> Mapping[str, int]:
    return dict(sorted(Counter(values).items()))


def status_state_of(summary: CommunicationStatusSummary) -> StatusState:
    state = summary.state
    if state is None or state.full_pass_rule_version is None:
        return StatusState(STATUS_NOT_COMPUTED, summary.stale)
    if state.full_pass_rule_version != RULE_VERSION or summary.stale:
        return StatusState(STATUS_PARTIAL_STALE, summary.stale)
    return StatusState(STATUS_READY, 0)


def _stored(row: CommunicationMessageStatusRecord) -> StoredMessageStatus:
    return StoredMessageStatus(
        message_id=row.message_id,
        conversation_id=row.conversation_id,
        status=MailStatus(row.status),
        basis=StoredBasis(row.basis),
        reasons=row.reasons,
        evidence_message_ids=row.evidence_message_ids,
        automation_sensitive=row.automation_sensitive,
    )


def _override_part(
    row: CommunicationMessageStatusRecord | CommunicationConversationStatusRecord,
    reason: str | None,
) -> OverridePart | None:
    if row.active_override_event_id is None or row.active_override_recorded_at is None:
        return None
    return OverridePart(
        event_id=row.active_override_event_id,
        status=row.status,
        recorded_at=row.active_override_recorded_at,
        newer_activity_since_override=row.newer_activity_since_override,
        reason=reason,
    )


def _part(
    final: object,
    stale: bool,
    at: datetime,
    coverage: CoverageSummary | None,
    override: OverridePart | None = None,
) -> StatusPart:
    """A final status as answered; on a search, with the read-time coverage reasons.

    A level an override decided carries no read-time coverage reason: the
    owner stated it, nothing was inferred over the coverage (WP-MS3).
    """

    assert isinstance(final, FinalStatus)  # noqa: S101 - the two finalizers' type
    reasons = list(final.reasons)
    if coverage is not None and override is None:
        # Coverage is stored at whole-second precision: window bounds are floored to
        # their second at parse (`evidence_v2`, `WINDOW_RESOLUTION`) and an interval
        # covers each of its seconds inclusively, so an instant is compared as the
        # second it falls in (the first and the last covered second are covered).
        moment = at.replace(microsecond=0)
        earliest = coverage.intervals[0].start if coverage.intervals else None
        if earliest is None or moment < earliest:
            reasons.append(StatusReason.OUTSIDE_COVERAGE.value)
        if final.status is MailStatus.WAITING_ON_OTHERS:
            latest = coverage.latest_covered
            if (
                latest is None
                or latest < moment
                or range_coverage(coverage.intervals, start=moment, end=latest).state
                is not RangeState.COMPLETE
            ):
                reasons.append(StatusReason.COVERAGE_INCOMPLETE_SINCE.value)
    return StatusPart(
        status=final.status.value,
        basis=final.basis.value,
        reasons=tuple(dict.fromkeys(reasons)),
        evidence_message_ids=final.evidence_message_ids,
        stale=stale,
        override=override,
    )


def _result(
    row: CommunicationSearchRow,
    lanes: Sequence[tuple[str, str]],
    status: tuple[StatusView, OutlookView] | None = None,
) -> SearchResult:
    no_text = row.body_state in _NO_TEXT_BODY_STATES
    return SearchResult(
        message_id=row.message_id,
        message_time=row.message_time,
        subject=row.subject,
        sender_address=row.sender_address,
        conversation_id=row.conversation_id,
        conversation_hits=row.conversation_hits,
        has_attachments=row.has_attachments,
        body_state=row.body_state,
        tier=row.tier,
        rank=row.rank,
        participant_overlap=row.overlap,
        matched_identifier_kinds=row.matched_identifier_kinds,
        # A withheld or truncated body has no text; never a snippet of one.
        snippet=None if no_text or row.snippet is None else row.snippet[:SNIPPET_CHARACTERS],
        search_text_version=row.search_text_version,
        flags=Flags(
            identity_conflict=row.identity_conflict,
            participants_reconciled=row.participants_reconciled,
            participants_disagreed=row.participants_disagreed,
            source_unavailable=row.source_unavailable,
            search_text_flags=row.search_text_flags,
        ),
        lanes=tuple(Lane(role, verification) for role, verification in lanes),
        status=None if status is None else status[0],
    )


# --- answers as payloads (WP4-S5) ----------------------------------------------------------
#
# What the 3 `communications.*` reads answer on every transport. Instants are RFC 3339
# UTC; every answer states its versions and coverage (ruling D8), the cursor
# state (C2: `scope_changed_restart_required` is an answer, not a refusal) and,
# for a search, the D4-final `text_fallback` and the R8 `query_state`. Derived
# text only: a withheld or truncated body has `snippet`/`search_text` null and
# no raw body exists to render (R-OP-3).


def _when(value: datetime | None) -> str | None:
    return None if value is None else format_rfc3339(value)


def _interval(interval: Interval) -> dict[str, object]:
    return {"start": format_rfc3339(interval.start), "end": format_rfc3339(interval.end)}


def _flags(flags: Flags) -> dict[str, object]:
    return {
        "identity_conflict": flags.identity_conflict,
        "participants_reconciled": flags.participants_reconciled,
        "participants_disagreed": flags.participants_disagreed,
        "source_unavailable": flags.source_unavailable,
        "search_text_flags": list(flags.search_text_flags),
    }


def _status_part(part: StatusPart | None) -> dict[str, object] | None:
    if part is None:
        return None
    return {
        "status": part.status,
        "basis": part.basis,
        "reasons": list(part.reasons),
        "evidence_message_ids": list(part.evidence_message_ids),
        "stale": part.stale,
        "override": _override_payload(part.override),
    }


def _override_payload(override: OverridePart | None) -> dict[str, object] | None:
    if override is None:
        return None
    payload: dict[str, object] = {
        "event_id": override.event_id,
        "status": override.status,
        "recorded_at": _when(override.recorded_at),
        "newer_activity_since_override": override.newer_activity_since_override,
    }
    if override.reason is not None:
        payload["reason"] = override.reason
    return payload


def status_view_payload(view: StatusView | None) -> dict[str, object] | None:
    if view is None:
        return None
    return {"conversation": _status_part(view.conversation), "message": _status_part(view.message)}


def _outlook(view: OutlookView | None) -> dict[str, object] | None:
    if view is None:
        return None
    return {
        "last_action": None
        if view.last_verb is None
        else {
            "verb": VERB_NAMES.get(view.last_verb, "unrecognized"),
            "at": _when(view.last_verb_utc),
        },
        "flag": None
        if view.flag_status is None
        else {
            "status": view.flag_status,
            "start": _when(view.flag_start_utc),
            "due": _when(view.flag_due_utc),
            "completed": _when(view.flag_completed_utc),
        },
    }


def outlook_open_url(provider_id: str | None) -> str | None:
    """The Outlook on the web link that opens the item, or None (WP-OPENURL).

    None when there is no item or its id is not an Exchange REST id
    (`_EXCHANGE_REST_ID`), so a synthetic or other-provider id never yields a
    broken link. The REST id is turned into its EWS form (`-` to `/`, `_` to
    `+`) and percent-encoded whole: `/` becomes `%2F`, `+` becomes `%2B` and
    `=` padding becomes `%3D` (WP-OPENURL-OWA).
    """
    if provider_id is None or _EXCHANGE_REST_ID.fullmatch(provider_id) is None:
        return None
    ews_id = provider_id.translate(_REST_TO_EWS)
    return OUTLOOK_OPEN_URL_BASE + quote(ews_id, safe="") + OUTLOOK_OPEN_URL_SUFFIX


def _range_coverage(view: RangeCoverageView) -> dict[str, object]:
    return {
        "state": view.state,
        "start": _when(view.start),
        "end": _when(view.end),
        "intervals": [_interval(interval) for interval in view.intervals],
        "intervals_total": view.intervals_total,
        "gaps": [_interval(gap) for gap in view.gaps],
        "gaps_total": view.gaps_total,
        "freshness_seconds": view.freshness_seconds,
        "earliest_covered": _when(view.earliest_covered),
        "latest_covered": _when(view.latest_covered),
        "snapshot_count": view.snapshot_count,
        "lanes": [
            {
                "key_kind": lane.key_kind,
                "role": lane.role,
                "lane": lane.lane,
                "latest_state": lane.latest_state,
                "latest_authorized": lane.latest_authorized,
            }
            for lane in view.lanes
        ],
    }


#: What an answer with a cutoff still says as it stands now: no earlier state is stored.
_AS_OF_NOW: Final = ("flags", "identifiers", "search_text_version")


def _as_known(found: AsKnown | None, **parts: object) -> dict[str, object]:
    """The `as_known` block of an answer with a cutoff; nothing at all without one."""
    if found is None:
        return {}
    return {
        "as_known": {
            "before": found.before.isoformat(),
            "batches": dict(found.batches),
            "unproven_batches": list(found.unproven),
            **parts,
        }
    }


def _delay(clocks: SnapshotClocks, before: datetime) -> dict[str, object]:
    measured = stages(clocks)
    return {
        "snapshot_id": clocks.snapshot_id,
        "eligibility": eligibility(clocks, before).value,
        "window_end": _when(clocks.window_end),
        "first_seen": clocks.first_seen_at.isoformat(),
        "recorded": None if clocks.recorded_at is None else clocks.recorded_at.isoformat(),
        "proven_readable": None if clocks.proven_at is None else clocks.proven_at.isoformat(),
        "seconds": {
            "window_end_to_seen": measured.window_end_to_seen,
            "seen_to_recorded": measured.seen_to_recorded,
            "recorded_to_proven": measured.recorded_to_proven,
        },
        "not_recorded": ["export_finalized", "export_durable"],
    }


def search_payload(answer: SearchAnswer) -> dict[str, object]:
    """What `communications.search` answers."""
    found = answer.as_known
    return {
        "results": [
            {
                "message_id": result.message_id,
                "message_time": format_rfc3339(result.message_time),
                "subject": result.subject,
                "sender_address": result.sender_address,
                "conversation_id": result.conversation_id,
                "conversation_hits": result.conversation_hits,
                "has_attachments": result.has_attachments,
                "body_state": result.body_state,
                "tier": result.tier,
                "rank": result.rank,
                "participant_overlap": result.participant_overlap,
                "matched_identifier_kinds": list(result.matched_identifier_kinds),
                "snippet": result.snippet,
                "search_text_version": result.search_text_version,
                "flags": _flags(result.flags),
                "lanes": [
                    {"folder_role": lane.folder_role, "lane_verification": lane.lane_verification}
                    for lane in result.lanes
                ],
                "status": status_view_payload(result.status),
            }
            for result in answer.results
        ],
        "next_cursor": answer.next_cursor,
        "cursor_state": answer.cursor_state,
        "query_state": answer.query_state,
        "text_fallback": answer.text_fallback,
        "identifiers": list(answer.identifiers),
        "versions": {
            "search_text_versions": list(answer.versions.search_text_versions),
            "identifier_version": answer.versions.identifier_version,
            "identifier_version_pending": answer.versions.identifier_version_pending,
            "status_rule": answer.versions.status_rule,
            "forward_keywords": answer.versions.forward_keywords,
            "automated_senders_count": answer.versions.automated_senders_count,
        },
        "coverage": _range_coverage(answer.coverage),
        "status_state": answer.status_state.state,
        "status_stale": answer.status_state.stale,
        **_as_known(
            found,
            text_unavailable=None if found is None else found.text_unavailable,
            text_by_digest=[] if found is None else list(found.text_by_digest),
            as_of_now=list(_AS_OF_NOW),
        ),
    }


def _read_message(message: ReadMessage) -> dict[str, object]:
    observations = message.observations
    coverage = message.coverage
    return {
        "message_id": message.message_id,
        "message_time": format_rfc3339(message.message_time),
        "message_time_basis": message.message_time_basis,
        "subject": message.subject,
        "sender_address": message.sender_address,
        "conversation_id": message.conversation_id,
        "has_attachments": message.has_attachments,
        "body_state": message.body_state,
        "content_type": message.content_type,
        "body_utf8_bytes": message.body_utf8_bytes,
        "flags": _flags(message.flags),
        "participants": [
            {
                "field": participant.field,
                "address": participant.address,
                "sources": [
                    {
                        "observation_id": source.observation_id,
                        "folder_role": source.folder_role,
                        "lane_verification": source.lane_verification,
                    }
                    for source in participant.sources
                ],
            }
            for participant in message.participants
        ],
        "observations": {
            "count": observations.count,
            "by_classification": dict(observations.by_classification),
            "by_folder_role": dict(observations.by_folder_role),
            "by_lane_verification": dict(observations.by_lane_verification),
            "selected_utc": _when(observations.selected_utc),
            "received_utc": _when(observations.received_utc),
            "sent_utc": _when(observations.sent_utc),
        },
        "source_pointer": {
            "text_snapshot_id": message.text_snapshot_id,
            "text_record_ordinal": message.text_record_ordinal,
            "first_snapshot_id": message.first_snapshot_id,
            "latest_snapshot_id": message.latest_snapshot_id,
        },
        "coverage": {
            "snapshot_id": coverage.snapshot_id,
            "start": _when(coverage.start),
            "end": _when(coverage.end),
            "coverage_state": coverage.coverage_state,
            "lanes": [dict(lane) for lane in coverage.lanes],
        },
        "identifiers": list(message.identifiers),
        "search_text_version": message.search_text_version,
        "search_text": message.search_text,
        "truncated": message.truncated,
        "text_omitted": message.text_omitted,
        "status": status_view_payload(message.status),
        "outlook": _outlook(message.outlook),
        "open_url": message.open_url,
    }


def read_payload(answer: ReadAnswer) -> dict[str, object]:
    """What `communications.read` answers (a batch, or one conversation page)."""
    return {
        "messages": [_read_message(message) for message in answer.messages],
        "not_found": list(answer.not_found),
        "next_cursor": answer.next_cursor,
        "cursor_state": answer.cursor_state,
        "identifier_version": answer.identifier_version,
        "status_state": answer.status_state.state,
        "status_stale": answer.status_state.stale,
        "status_versions": {
            "status_rule": RULE_VERSION,
            "forward_keywords": FORWARD_KEYWORDS_VERSION,
            "automated_senders_count": answer.automated_senders_count,
        },
        **_as_known(
            answer.as_known,
            as_of_now=list(_AS_OF_NOW),
            text_by_digest=[] if answer.as_known is None else list(answer.as_known.text_by_digest),
            withheld=[
                {
                    "message_id": one.message_id,
                    "reason": one.reason,
                    "exports": [
                        {"file_sha256": digest, "record_ordinal": ordinal}
                        for digest, ordinal in one.exports
                    ],
                }
                for one in (() if answer.as_known is None else answer.as_known.withheld)
            ],
        ),
    }


def override_status_payload(
    *,
    outcome: str,
    target_kind: str,
    target: str,
    event: Mapping[str, object] | None,
    view: StatusView | None,
    state: StatusState,
) -> dict[str, object]:
    """What `communications.status.set_override` and `.clear_override` answer (WP-MS3).

    The target level's effective status (`status`: the conversation's for a
    conversation target, the message's for a message target) and both levels.
    """
    level = None
    if view is not None:
        level = view.conversation if target_kind == "conversation" else view.message
    return {
        "outcome": outcome,
        "target": {"kind": target_kind, f"{target_kind}_id": target},
        "event": None if event is None else dict(event),
        "status": _status_part(level),
        "statuses": status_view_payload(view),
        "status_state": state.state,
        "status_stale": state.stale,
        "status_versions": {
            "status_rule": RULE_VERSION,
            "forward_keywords": FORWARD_KEYWORDS_VERSION,
        },
    }


def coverage_payload(answer: CoverageAnswer) -> dict[str, object]:
    """What `communications.coverage` answers."""
    found = answer.as_known
    return {
        "source": answer.source,
        "coverage": _range_coverage(answer.coverage),
        **_as_known(
            found,
            complete_through=None if found is None else _when(found.complete_through),
            batch_delays=[]
            if found is None
            else [_delay(clocks, found.before) for clocks in found.delays],
        ),
    }
