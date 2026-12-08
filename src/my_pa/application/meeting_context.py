"""`meetings.context.read`: the communications context of a batch of Meetings (WP5-S3).

The service half of the WP5 design (sections 3.1-3.11; Manager rulings D3-D8,
D9, D11-D14, A-3). Its MCP wiring (the capability, the policy, the
`MY_PA_COMMUNICATIONS_ENABLED` gate, ChatLLM) is S5. This module answers the
Meeting core, the provider binding state, the communications section and the
`pulse` section (S4). It never reads a project-report table itself: the
`pulse` section is composed from the batched project-report facade
(`ProjectReportReads.context_summaries`, ruling D7), which reads every version
through `project_report_current_derivations`.

**Set-based.** A batch costs 15 statements plus one per communications source,
constant in the number of Meetings (1 to `MAX_CONTEXT_MEETINGS`): the seven of
`read_context_inputs`, the two version reads, the coverage reads (one plus one
per source), the self addresses, the C9 bridge, (WP-RANK) the one title-term
frequency statement for every term of the batch (skipped when no Meeting has a
title term; every count here includes it), the one candidate statement
for every Meeting and the lanes of the returned messages (both skipped when
nothing is asked or nothing is returned); and (WP-MCS) the mail status, 1 or
2 more by its state (WP-MCS C1, F-2). Computed (a full pass recorded): the
state row, which also answers the final conversation status of every matched
conversation, and the status join of the returned messages (skipped when
none is returned): 17 plus one per source. A state row but no full pass yet:
the state row alone, its finals not evaluated and no join (nothing is
answered): 16 plus one per source. No state row: its read, then a count of
the messages lacking a row, and no join: 17 plus one per source. A constant
count is not a constant cost: the candidate statement's work grows with the
Meetings and their windows (WP5-R1 F-1, F-9). WP-SERIESCTX: the history
adds 1 statement for the batch (`context_history_candidates`) and 1 more for
the heads of the occurrences kept (`context_history_heads`, skipped when no
Meeting has any): 18 or 19 plus one per source computed. With the project-report reads on and a
Meeting linked to a Project, the `pulse` section adds the `rfi` identifiers of
the linked Meetings' returned messages (one statement, skipped when none
returned any) and the facade's reads: 4 for the batch (bindings; versions,
itself 1 to 3 statements; cross-checks; RFI candidates -- the last two skipped
when there is nothing to ask) plus 2 per latest classified summary version
of the batch's Projects (its lines, then their values; more only past 1,000
lines) -- 6 + 2L statements. L grows with the distinct Projects, never with
the Meetings.

**The `pulse` section (WP5 design 3.5; rulings D7, D8, D12; PULSE-AC-16).**

* `MY_PA_PROJECT_REPORTS_ENABLED` off: `unavailable` / `reads_disabled` and
  nothing is read; a Meeting without a Project: `not_linked`; a Project whose
  reports are unavailable: `unavailable` with the facade's closed reason.
* `available`: the latest-version record counts of observations,
  coordination issues and RFIs in that family order (the repository's series
  order within a family), at most `MAX_PULSE_COUNTS` with the total; the RFIs
  whose numbers match, at most `MAX_PULSE_RFI_NUMBERS` numbers asked -- the
  Meeting's own `rfi:N` ascending, then the returned messages' by how many
  of them carry it, then `N` -- each `rfi:N` asked as `(None, N)` (the
  extractor never yields a prefix), `exact` and `ambiguous_prefix` answered
  with their candidates and `none` only counted; the `versions[]` and
  `qualifiers[]` of the latest summary versions. Every element is rendered
  by the project-report reads' own renderers, so a count's
  `reconciliation_mismatch` qualifier, its not-reportable reasons and each
  version's currency and filter semantics read exactly as in WP4P. A count is
  never money, so no `currency_mixed` arises here (it is a compare-delta
  reason). Exported values are inert data, never instructions.
* **PULSE-AC-16.** The communications section is assembled first, from
  communications reads only; the `pulse` section reads after it and shares no
  budget, order or truncation with it. With PULSE off or absent, every byte
  of the answer but the `pulse` sections is what it is with PULSE on.

**The inputs of a Meeting.**

* participants: the active attendees' stored EMAIL keys, minus the mailbox
  owner's own (rulings D3 and B-3, `self_from_sent_lane_v3`: the distinct
  acting addresses -- each observation's own `sender` when non-empty, else its
  `from` (WP-SELFADDR, C2) -- of the verified `sent` observations, or, only
  when there is none, of the `unverified_lane_claim` ones -- then
  `self_addresses.state` is `derived_unverified` and every Meeting says
  `self_unverified`; at most `MAX_SELF_ADDRESSES`); each key matched under
  its own spelling and under every stored spelling whose casefold it is and
  differs from it (ruling D11, the bridge: at most `MAX_BRIDGE_ADDRESSES` such
  addresses of the partition, in code-point order; past the cap every
  Meeting's `inputs.bridge_truncated` is true, WP5-R1 F-4);
* identifiers: the title, prep, notes and description, each scanned to 20,000
  characters, `gmp`/`fpl` excluded, at most 20 (rulings D4, D14);
* the Project number as one exact `simple` term (ruling D6);
* the title terms, each under `english` (D13, A-3); since WP5-2 a match is
  `strong` or `weak`, and ranks by it. Since WP-RANK (title-terms rule
  `meeting_title_terms_v2`) each term is first classed by its document
  frequency over the Principal's visible messages (one statement per batch,
  `classify_title_term`): a ubiquitous term is never asked and never counts,
  every other is asked, and a match is `strong` only when a distinctive term
  matches with another distinct counted term, or as the only counted one
  (`title_match_strength`). A title of only common terms matches `weak` at
  best (tiers 4, 5 and 7: below a participant-only match); one of only
  ubiquitous terms asks no title term at all.
  `inputs.title_term_classes` counts the terms per class, never the words.

**The answer of a Meeting.** Its window (`lookback_window`, clipped at the read
instant), the counts of its inputs (never the addresses or the terms), the
closed `missing[]` codes, at most `per_meeting_limit` messages in the
`meeting_context_rank_v2` order (WP5-2: a listed automated sender's messages
last, then the seven tiers; `versions.ranking_rule`, `automated_senders_count`)
collapsed by conversation, each with its `matched_by` reasons, `title_match`,
`automated`, its matched
attendees and identifiers, a plain 300-character snippet of the derived text
(never a raw body; `null` for a withheld or truncated one, ruling D8) and its
lanes, and the coverage of the window with its gaps.

**Mail status (WP-MCS; resolves WP-MAILSTATUS ruling Q14).** Each returned
message carries `status`, exactly the part `communications.search` answers for
it: built by the same `message_statuses` (stage B under the configured
automated senders, the search's read-time coverage reasons, an override's
event but never its reason). Each Meeting's `status_summary` counts the final
conversation statuses of its whole matched set, not only the page (by the
search status filter's stage-B expression, `_final_conversation_status`,
whose parity with the Python finalizer the search proves), and says
`truncated_waiting_on_me` when a waiting conversation was cut. The answer
states `status_state` (`ready`, `partial_stale`, `not_computed`, as a search
does) and `versions.status_rule`. Ranking and selection are unchanged: the
same messages, in the same order, only fields added.

**History (WP-SERIESCTX, rule `meeting_history_v1`; Manager ruling of
2026-12-01, option A).** Each Meeting's `history`: its earlier occurrences
(`select_history`: the series' and, for every Meeting, the past Meetings with
its normalized title sharing a non-self attendee; not cancelled; at most 180
days before it and begun before the read instant), newest first, at most 3,
with `occurrences_total`, `truncated` and the strongest `basis`. Each
occurrence answers its id, title and start, its `basis`, and its current prep
and note heads **as metadata only**: the prep's version id and number, and the
note head exactly as `meetings.notes.versions` lists it (id, number, the
version it supersedes, character count, recorded instant, `is_current`).
**The D2 boundary, amended by that ruling:** this capability runs under
`communications_read` only, so it answers Meeting metadata (titles, times,
attendees, version identifiers and counts) and never note, prep or
description text; a body is read with `meetings.read` (the current note head,
under `meeting_read`). Reports cannot target a Meeting (the closed
`AssociationTargetKind`), so the history carries none.

**Paging (WP-CTXPAGE).** Each Meeting's communications section answers
`next_cursor`: non-null exactly when matched representatives remain after its
page (`truncated`). A cursor is bound to one Meeting, so a batch answer hands
out one per cut Meeting and each continues with that Meeting alone
(`meeting_ids` of exactly one, `cursor`; `per_meeting_limit` is the page size
and may change between pages). The token (`domain/communications/cursor.py`,
`ContextPosition`) carries the last emitted message's key in the
`meeting_context_rank_v2` order and the first page's read instant:

* *Order.* `_context_order` is already total -- its last key, the message id
  (binary), is unique per Meeting after the collapse -- so no tie-breaker is
  added and no first page changes. A continuation page seeks strictly after the
  key (`_context_after`), after the collapse: a conversation is one
  representative row, so it is never split across pages. It costs what the
  first page costs (the whole matched set is ranked for `matched_total` and
  the status summary either way), never more.
* *Freezing (corrective cycle 1, B-1).* Every page reads the first page's
  window (the read instant is in the token, clamped to no later than the
  server's now: a client can recompute `b`, so the instant is not trusted to
  widen the window). And a continuation page admits only messages first
  stored at or before that instant (their first snapshot's `first_seen_at`;
  every message has one: `first_snapshot_id` is NOT NULL), **before** the
  collapse. So mail stored after page 1 -- a new message, or a reply into a
  conversation not yet emitted -- never joins the set, never replaces a
  representative and never moves a conversation ahead of the cursor: the pages
  together are page 1's matched set (`MeetingContextCandidateQuery.seen_by`).
* *What is not frozen* (stated to clients; corrective cycle 2, Manager
  rulings D-1 and D-2):

  - a change to a message already stored -- its participants reconciled, its
    body re-screened, or its search text re-derived while a re-derivation is
    running (`s` holds the *set* of search-text versions, so it restarts only
    when that set changes, not as each row converts) -- can still re-rank it
    between pages, so a conversation may then repeat or be missed;
  - mail whose ingest transaction was still in progress while page 1 was read
    (typically a few seconds: the snapshot's `first_seen_at` is stamped when
    the transaction starts, the messages commit at its end) is admitted on a
    later page although page 1 never saw it, and can, rarely, become a pending
    conversation's representative ahead of the cursor, so that conversation is
    skipped. No snapshot-visibility check is made (ruled out: text only).

  A client that needs certainty re-reads from page 1. A changed Meeting, a
  changed identifier version or a new search-text version is not this case:
  it is in `b` or `s` and restarts.
* *Binding.* `b`: the capability, the Principal, the Meeting id, the lookback,
  the read instant, the rule versions (address, title terms, ranking, status,
  self address), the identifier version and the automated senders: another
  answers `conflict` / `cursor`. `s`: the grants on `meetings.context.read`
  and the digest of the Meeting's resolved candidate inputs (its keys with
  their bridged spellings, identifiers, counted and distinctive title terms,
  Project number and window) and of the Principal's search-text versions (a
  re-derivation re-ranks): a change answers `page.cursor_state`
  `scope_changed_restart_required` with no message, `matched_total` and
  `status_summary` null, and the client restarts without the cursor.
  Malformed is `invalid_request` / `cursor`. The token carries no secret: a
  client that recomputes `b` can mint one, but only over its own partition.
* *A continuation page* answers the Meeting core, attendees, provider binding
  and the communications section as a first page (`matched_total` and
  `status_summary` over the frozen matched set; `truncated`: more remain
  after this page; `status_summary.truncated_waiting_on_me`: a waiting
  conversation remains after this page, so it is false on the last), with
  `pulse` and `history` null and `page.continuation` true; neither is read.
  A continuation page that finds nothing after the cursor answers
  `matched_total` and `status_summary` null (unknown, never "nothing
  matched").

**Errors.** A malformed request is `invalid_request` with one SafeDetail token
naming the field and the rule (WP5-2 V2-3: `meeting_ids_count`,
`meeting_ids_format`, `lookback_days_range`, `per_meeting_limit_range`;
WP-CTXPAGE: `cursor`, `cursor_requires_single_meeting`; the MCP
boundary adds `meeting_ids_duplicate`). An unknown and a foreign
Meeting are both listed in `not_found`, indistinguishably, and never fail the
batch; there is no per-Meeting authorization beyond the Principal partition.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.application.communications_ingest import communications_source_ids, coverage_facts
from my_pa.application.communications_search import (
    SCOPE_CHANGED_RESTART_REQUIRED,
    SNIPPET_CHARACTERS,
    STATUS_NOT_COMPUTED,
    Flags,
    Lane,
    RangeCoverageView,
    StatusState,
    StatusView,
    _range_coverage,
    message_statuses,
    range_view,
    status_state_of,
    status_view_payload,
)
from my_pa.application.errors import ConflictError, InvalidRequestError, SafeDetail
from my_pa.application.project_reports_reads import (
    MAX_RFI_NUMBERS,
    RFI_NONE,
    ContextSummary,
    MeasureEntry,
    ProjectReportReads,
    ProjectSummary,
    RfiNumberMatch,
    measure_entry_payload,
    qualifier_values,
    rfi_match_payload,
    version_block_payload,
)
from my_pa.contracts.ports import (
    MeetingContextCandidateInput,
    MeetingContextCandidateQuery,
    MeetingContextCandidateRow,
    MeetingContextInput,
    MeetingHistoryPrep,
    TitleTermFrequencies,
    UnitOfWork,
)
from my_pa.contracts.v1.meetings import MeetingNoteVersionEntry, MeetingProviderBindingView
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.common.time import format_rfc3339, utc_now
from my_pa.domain.communications.addresses import (
    ADDRESS_RULE,
    address_match_key,
    bridge_addresses,
    bridge_pattern,
)
from my_pa.domain.communications.coverage import summarize_coverage
from my_pa.domain.communications.cursor import (
    MAX_CURSOR_CHARACTERS,
    MEETING_CONTEXT_READS,
    CommunicationsCursor,
    ContextPosition,
    CursorMalformedError,
    context_position,
    cursor_binding,
    decode_cursor,
    encode_cursor,
    grant_digest,
    instant_token,
    scope_digest,
)
from my_pa.domain.communications.identifiers import (
    IDENTIFIER_VERSION,
    IdentifierKind,
    TechnicalIdentifier,
)
from my_pa.domain.communications.mail_status import RULE_VERSION, MailStatus
from my_pa.domain.meeting.context import (
    COUNTED_TERM_CLASSES,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_PER_MEETING_LIMIT,
    HISTORY_RULE,
    MAX_CONTEXT_MEETINGS,
    MAX_LOOKBACK_DAYS,
    MAX_PER_MEETING_LIMIT,
    RANKING_RULE,
    TITLE_TERMS_RULE,
    ContextText,
    ContextTextSource,
    ContextWindow,
    HistoryBasis,
    HistoryTarget,
    PastOccurrence,
    TitleMatch,
    TitleTermClass,
    classify_title_term,
    history_window,
    lookback_window,
    normalized_meeting_title,
    select_context_identifiers,
    select_history,
    title_terms,
)
from my_pa.domain.project_reports.model import RecordFamily

__all__ = [
    "CONTEXT_TIERS",
    "MAX_BRIDGE_ADDRESSES",
    "MAX_PULSE_COUNTS",
    "MAX_PULSE_RFI_NUMBERS",
    "MAX_SELF_ADDRESSES",
    "MEETINGS_CONTEXT_READ",
    "NO_HISTORY",
    "PULSE_READS_DISABLED",
    "RECALL_NOTES",
    "SELF_ADDRESS_RULE",
    "CommunicationsContext",
    "ContextAttendee",
    "ContextInputs",
    "ContextMessage",
    "ContextPage",
    "ContextState",
    "ContextStatusSummary",
    "ContextTitleTermClasses",
    "HistoryOccurrence",
    "MatchReason",
    "MeetingContext",
    "MeetingContextAnswer",
    "MeetingContextReads",
    "MeetingContextRequest",
    "MeetingHistory",
    "MissingInput",
    "ProjectNumberUse",
    "ProviderBindingState",
    "PulseContext",
    "PulseRfi",
    "PulseState",
    "RfiSource",
    "RfisReason",
    "SelfAddressState",
    "check_context_request",
    "context_payload",
    "pulse_rfi_numbers",
]

MEETINGS_CONTEXT_READ: Final = "meetings.context.read"

#: Rulings D3 and B-3: the owner's addresses are evidence-derived, verified
#: sent lanes first, at most this many.
SELF_ADDRESS_RULE: Final = "self_from_sent_lane_v3"
MAX_SELF_ADDRESSES: Final = 20
#: Ruling D11: the bridge reads at most this many stored addresses that need it.
MAX_BRIDGE_ADDRESSES: Final = 1000
#: What the identifier inputs cannot recall, stated on every answer (WP4P report 2.12).
RECALL_NOTES: Final = ("rfi_prefixed_number_unrecognized", "identifier_recall_bounded_by_extractor")
_NO_TEXT_BODY_STATES: Final = frozenset({"withheld", "truncated"})
#: A message's `tier` (ranking `meeting_context_rank_v2`, WP5-2 V2-1; the
#: candidate statement's CASE): 1 a participant and an identifier or the Project
#: number, 2 a participant and a strong title match, 3 an identifier or the
#: number and a strong title match, 4 participants only (a weak title match
#: besides), 5 an identifier or the number only (a weak title match besides),
#: 6 a strong title match only, 7 a weak title match only. The published text
#: states each. (v1, ruling D5, had four: 1, 2 the identifier or number only,
#: 3 participants only, 4 title terms only.)
CONTEXT_TIERS: Final = (1, 2, 3, 4, 5, 6, 7)
#: The `pulse` section's bounds (PULSE plan section 10): at most this many
#: counts and this many RFI numbers asked per Meeting.
MAX_PULSE_COUNTS: Final = 5
MAX_PULSE_RFI_NUMBERS: Final = MAX_RFI_NUMBERS
#: WP-MCS: the answer's `status_state` before any status is computed.
NOT_COMPUTED: Final = StatusState(STATUS_NOT_COMPUTED, 0)
#: The family order of the `pulse` counts (WP5 design 3.5).
_PULSE_FAMILIES: Final = (
    RecordFamily.OBSERVATIONS,
    RecordFamily.COORDINATION_ISSUES,
    RecordFamily.RFIS,
)


class ContextState(StrEnum):
    """The communications section's state: something was asked, or nothing could be."""

    OK = "ok"
    NO_INPUTS = "no_inputs"


class MissingInput(StrEnum):
    """Why a Meeting's context is thinner than it could be (closed, in this order)."""

    NO_ATTENDEE_ADDRESS = "no_attendee_address"
    ONLY_SELF_ATTENDEES = "only_self_attendees"
    NO_IDENTIFIERS = "no_identifiers"
    NO_TITLE_TERMS = "no_title_terms"
    NO_PROJECT = "no_project"
    PROJECT_WITHOUT_NUMBER = "project_without_number"
    PROVIDER_UNBOUND = "provider_unbound"
    SELF_UNKNOWN = "self_unknown"
    SELF_UNVERIFIED = "self_unverified"


class MatchReason(StrEnum):
    """Why a message is in a Meeting's context (closed, in this order)."""

    PARTICIPANTS = "participants"
    IDENTIFIERS = "identifiers"
    PROJECT_NUMBER = "project_number"
    TITLE_TERMS = "title_terms"


class ProjectNumberUse(StrEnum):
    USED = "used"
    ABSENT = "absent"
    NO_PROJECT = "no_project"


class ProviderBindingState(StrEnum):
    BOUND = "bound"
    UNBOUND = "unbound"
    NO_PROVIDER_EVENT = "no_provider_event"


class PulseState(StrEnum):
    """The `pulse` section's state (WP5 design 3.5)."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    NOT_LINKED = "not_linked"


class RfisReason(StrEnum):
    """Why an available `pulse` lists no RFI although numbers were asked (WP5-2 V2-3)."""

    #: The Project has no current classified RFI-family report version.
    NO_RFI_REPORT = "no_rfi_report"
    #: It has one, and none of the asked numbers is in it.
    NO_MATCH = "no_match"


class RfiSource(StrEnum):
    """Where a `pulse` RFI number came from: the Meeting's own text, or its messages."""

    MEETING = "meeting"
    COMMUNICATIONS = "communications"


class SelfAddressState(StrEnum):
    """Ruling B-3: from verified sent lanes, from unverified ones only, or none."""

    DERIVED = "derived"
    DERIVED_UNVERIFIED = "derived_unverified"
    UNKNOWN = "unknown"


# --- the request -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MeetingContextRequest:
    meeting_ids: Sequence[str] = ()
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    per_meeting_limit: int = DEFAULT_PER_MEETING_LIMIT
    #: WP-CTXPAGE: a Meeting's `next_cursor`, with exactly that one Meeting.
    cursor: str | None = None


def check_context_request(request: MeetingContextRequest) -> tuple[tuple[str, ...], int, int]:
    """The deduplicated ids (first occurrence kept) and the two bounds; `invalid_request` else.

    WP-CTXPAGE: a cursor is a string of at most `MAX_CURSOR_CHARACTERS`
    (`cursor`) and only with exactly one Meeting id
    (`cursor_requires_single_meeting`); its content is checked by the read.
    """
    value: object = request.meeting_ids
    # WP5-2 V2-3: one token per error, naming the field and the rule it broke.
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise InvalidRequestError(SafeDetail.MEETING_IDS_FORMAT)
    if not 1 <= len(value) <= MAX_CONTEXT_MEETINGS:
        raise InvalidRequestError(SafeDetail.MEETING_IDS_COUNT)
    ids: list[str] = []
    for item in value:
        try:
            validate_identifier(item, IdKind.MEETING)
        except InvalidIdentifierError:
            raise InvalidRequestError(SafeDetail.MEETING_IDS_FORMAT) from None
        if item not in ids:
            ids.append(item)
    lookback: object = request.lookback_days
    if type(lookback) is not int or not 1 <= lookback <= MAX_LOOKBACK_DAYS:
        raise InvalidRequestError(SafeDetail.LOOKBACK_DAYS_RANGE)
    limit: object = request.per_meeting_limit
    if type(limit) is not int or not 1 <= limit <= MAX_PER_MEETING_LIMIT:
        raise InvalidRequestError(SafeDetail.PER_MEETING_LIMIT_RANGE)
    cursor: object = request.cursor
    if cursor is not None:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR_CHARACTERS:
            raise InvalidRequestError(SafeDetail.CURSOR)
        if len(value) != 1:
            raise InvalidRequestError(SafeDetail.CURSOR_REQUIRES_SINGLE_MEETING)
    return tuple(ids), lookback, limit


# --- the answer --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContextAttendee:
    attendee_id: str
    display_name: str | None
    email: str | None
    entity_id: str | None
    is_organizer: bool
    response_status: str
    #: The attendee's key is one of the owner's derived addresses (ruling D3).
    is_self: bool


@dataclass(frozen=True, slots=True)
class ContextIdentifierInput:
    identifier: str
    sources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ContextTitleTermClasses:
    """WP-RANK: how many of a Meeting's title terms are in each rarity class; never the words.

    The four sum to `ContextInputs.title_terms`. Only `distinctive` and
    `common` terms are asked; a `strong` title match needs a distinctive one.
    """

    distinctive: int = 0
    common: int = 0
    ubiquitous: int = 0
    absent: int = 0


@dataclass(frozen=True, slots=True)
class ContextInputs:
    """Counts of what a Meeting asked with; never the addresses or the terms."""

    attendee_keys: int
    attendees_without_address: int
    self_attendees: int
    identifiers: tuple[ContextIdentifierInput, ...]
    identifier_scan_truncated: bool
    #: The bridge statement found more than `MAX_BRIDGE_ADDRESSES` addresses (F-4).
    bridge_truncated: bool
    title_terms: int
    project_number: ProjectNumberUse
    #: WP-RANK (title-terms rule v2): the title terms counted by rarity class.
    title_term_classes: ContextTitleTermClasses = ContextTitleTermClasses()


@dataclass(frozen=True, slots=True)
class ContextMessage:
    message_id: str
    message_time: datetime
    subject: str | None
    sender_address: str | None
    conversation_id: str | None
    conversation_hits: int
    has_attachments: bool | None
    body_state: str
    tier: int
    participant_overlap: int
    rank: int
    matched_by: tuple[MatchReason, ...]
    matched_attendee_ids: tuple[str, ...]
    matched_identifiers: tuple[str, ...]
    snippet: str | None
    search_text_version: str
    flags: Flags
    lanes: tuple[Lane, ...]
    #: V2-1: the title match strength (`none` without a title match).
    title_match: TitleMatch = TitleMatch.NONE
    #: V2-2: the sender is a listed automated sender; the message sorts last.
    automated: bool = False
    #: WP-MCS: the message's and its conversation's status, exactly the part
    #: `communications.search` answers for it (`message_statuses`); `None`
    #: before the first full pass or without a stored row.
    status: StatusView | None = None


@dataclass(frozen=True, slots=True)
class ContextStatusSummary:
    """WP-MCS: the final conversation statuses of a Meeting's whole matched set.

    Over every matched conversation (a message without one is its own), not
    only the returned page: `conversations_total` is `matched_total`;
    `by_status` counts them by their conversation part's status (every
    `mail_status_v1` value, zero included); `without_status` those with no
    stored row; `stale` those whose part is stale. `truncated_waiting_on_me`:
    a `waiting_on_me` conversation is not among the returned messages.
    """

    conversations_total: int
    by_status: Mapping[str, int]
    without_status: int
    stale: int
    waiting_on_me_conversations_total: int
    truncated_waiting_on_me: bool


@dataclass(frozen=True, slots=True)
class CommunicationsContext:
    state: ContextState
    window: ContextWindow
    inputs: ContextInputs
    missing: tuple[MissingInput, ...]
    #: WP-CTXPAGE: `None` on a continuation page that read nothing (a restart,
    #: or nothing found after the cursor): unknown, never "nothing matched".
    matched_total: int | None
    truncated: bool
    messages: tuple[ContextMessage, ...]
    coverage: RangeCoverageView
    #: WP-MCS: `None` while `status_state` is `not_computed`.
    status_summary: ContextStatusSummary | None = None
    #: WP-CTXPAGE: the token for the page after this one; `None` when none remains.
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class PulseRfi:
    match: RfiNumberMatch
    source: RfiSource


@dataclass(frozen=True, slots=True)
class PulseContext:
    """A Meeting's `pulse` section; the fields past `project_id` are `available` only."""

    state: PulseState
    reason: str | None = None
    project_id: str | None = None
    #: What the facade answered for the Project (its versions and qualifiers).
    summary: ProjectSummary | None = None
    counts: tuple[MeasureEntry, ...] = ()
    counts_total: int = 0
    rfis: tuple[PulseRfi, ...] = ()
    #: Distinct RFI numbers found for the Meeting before the cap (asked or not).
    rfi_numbers_total: int = 0
    #: V2-3: why `rfis` is empty although numbers were asked; `None` otherwise.
    rfis_reason: RfisReason | None = None


#: The section with the project-report reads off: nothing is read (ruling D8).
PULSE_READS_DISABLED: Final = PulseContext(PulseState.UNAVAILABLE, reason="reads_disabled")


@dataclass(frozen=True, slots=True)
class HistoryOccurrence:
    """One earlier occurrence: metadata only, never note, prep or description text."""

    meeting_id: str
    title: str
    start_at: datetime
    basis: HistoryBasis
    prep: MeetingHistoryPrep | None
    note: MeetingNoteVersionEntry | None


@dataclass(frozen=True, slots=True)
class MeetingHistory:
    """A Meeting's `history` (WP-SERIESCTX; the module docstring's "History")."""

    basis: HistoryBasis
    occurrences: tuple[HistoryOccurrence, ...]
    occurrences_total: int
    truncated: bool


#: A Meeting with no earlier occurrence.
NO_HISTORY: Final = MeetingHistory(HistoryBasis.NONE, (), 0, False)


@dataclass(frozen=True, slots=True)
class MeetingContext:
    meeting: MeetingContextInput
    attendees: tuple[ContextAttendee, ...]
    provider_binding_state: ProviderBindingState
    provider_binding: MeetingProviderBindingView | None
    communications: CommunicationsContext
    #: WP-CTXPAGE: `None` on a continuation page (neither is read).
    pulse: PulseContext | None = PULSE_READS_DISABLED
    history: MeetingHistory | None = NO_HISTORY


@dataclass(frozen=True, slots=True)
class ContextVersions:
    search_text_versions: tuple[str, ...]
    identifier_version: str
    identifier_version_pending: int
    #: V2-2: how many automated sender addresses are configured (never which).
    automated_senders_count: int = 0


@dataclass(frozen=True, slots=True)
class SelfAddresses:
    state: SelfAddressState
    #: Distinct owner addresses of the tier used; `used` of them (at most 20) are excluded.
    count: int
    used: int


@dataclass(frozen=True, slots=True)
class ContextPage:
    """WP-CTXPAGE: whether this answer continues a cursor, and what became of it."""

    continuation: bool = False
    #: `scope_changed_restart_required` when the cursor's grants or the
    #: Meeting's resolved inputs changed: no message is answered; restart.
    cursor_state: str | None = None


@dataclass(frozen=True, slots=True)
class MeetingContextAnswer:
    meetings: tuple[MeetingContext, ...]
    not_found: tuple[str, ...]
    lookback_days: int
    per_meeting_limit: int
    versions: ContextVersions
    self_addresses: SelfAddresses
    #: WP-MCS: `communications.search`'s `status_state` (and its stale count).
    status_state: StatusState = NOT_COMPUTED
    page: ContextPage = ContextPage()


@dataclass(frozen=True, slots=True)
class _Continuation:
    """A decoded cursor whose binding matched: its scope and where to resume."""

    scope: str
    position: ContextPosition


# --- the per-Meeting plan (pure) ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Plan:
    """One Meeting's inputs, decided before the candidate statement."""

    meeting: MeetingContextInput
    window: ContextWindow
    attendees: tuple[ContextAttendee, ...]
    keys: tuple[str, ...]
    identifiers: tuple[TechnicalIdentifier, ...]
    inputs: ContextInputs
    missing: tuple[MissingInput, ...]
    terms: tuple[str, ...]
    project_number: str | None
    #: WP-RANK: each of `terms` classed by its rarity (`_classed`); empty before.
    classes: tuple[TitleTermClass, ...] = ()

    @property
    def counted_terms(self) -> tuple[str, ...]:
        """The terms asked (every class but ubiquitous), in title order."""
        return tuple(
            term
            for term, kind in zip(self.terms, self.classes, strict=True)
            if kind in COUNTED_TERM_CLASSES
        )

    @property
    def distinctive_terms(self) -> tuple[str, ...]:
        return tuple(
            term
            for term, kind in zip(self.terms, self.classes, strict=True)
            if kind is TitleTermClass.DISTINCTIVE
        )

    @property
    def asks(self) -> bool:
        return bool(self.keys or self.identifiers or self.terms or self.project_number)


def _plan(
    meeting: MeetingContextInput,
    *,
    lookback_days: int,
    now: datetime,
    self_keys: frozenset[str],
    self_state: SelfAddressState,
    bridge_truncated: bool,
    identifier_version: str,
) -> _Plan:
    attendees = tuple(
        ContextAttendee(
            attendee_id=attendee.attendee_id,
            display_name=attendee.display_name,
            email=attendee.email,
            entity_id=attendee.entity_id,
            is_organizer=attendee.is_organizer,
            response_status=attendee.response_status.value,
            is_self=attendee.email is not None and attendee.email in self_keys,
        )
        for attendee in meeting.attendees
    )
    with_address = [a for a in attendees if a.email is not None]
    keys = tuple(dict.fromkeys(a.email for a in with_address if not a.is_self and a.email))
    texts: dict[ContextTextSource, ContextText | None] = {
        ContextTextSource.TITLE: ContextText(meeting.title),
        ContextTextSource.PREP: meeting.prep,
        ContextTextSource.NOTES: meeting.note,
        ContextTextSource.DESCRIPTION: meeting.description,
    }
    selected = select_context_identifiers(texts, version=identifier_version)
    terms = title_terms(meeting.title)
    if meeting.project_id is None:
        number_use = ProjectNumberUse.NO_PROJECT
    elif meeting.project_number is None:
        number_use = ProjectNumberUse.ABSENT
    else:
        number_use = ProjectNumberUse.USED
    missing: list[MissingInput] = []
    if not with_address:
        missing.append(MissingInput.NO_ATTENDEE_ADDRESS)
    elif not keys:
        missing.append(MissingInput.ONLY_SELF_ATTENDEES)
    if not selected.identifiers:
        missing.append(MissingInput.NO_IDENTIFIERS)
    if not terms:
        missing.append(MissingInput.NO_TITLE_TERMS)
    if number_use is ProjectNumberUse.NO_PROJECT:
        missing.append(MissingInput.NO_PROJECT)
    elif number_use is ProjectNumberUse.ABSENT:
        missing.append(MissingInput.PROJECT_WITHOUT_NUMBER)
    if meeting.provider_binding is None:
        missing.append(MissingInput.PROVIDER_UNBOUND)
    if self_state is SelfAddressState.UNKNOWN:
        missing.append(MissingInput.SELF_UNKNOWN)
    elif self_state is SelfAddressState.DERIVED_UNVERIFIED:
        missing.append(MissingInput.SELF_UNVERIFIED)
    return _Plan(
        meeting=meeting,
        window=lookback_window(meeting.start_at, lookback_days, now),
        attendees=attendees,
        keys=keys,
        identifiers=tuple(found.identifier for found in selected.identifiers),
        inputs=ContextInputs(
            attendee_keys=len(keys),
            attendees_without_address=len(attendees) - len(with_address),
            self_attendees=sum(1 for a in attendees if a.is_self),
            identifiers=tuple(
                ContextIdentifierInput(
                    identifier=found.identifier.normalized,
                    sources=tuple(source.value for source in found.sources),
                )
                for found in selected.identifiers
            ),
            identifier_scan_truncated=selected.scan_truncated,
            bridge_truncated=bridge_truncated,
            title_terms=len(terms),
            project_number=number_use,
        ),
        missing=tuple(missing),
        terms=terms,
        project_number=meeting.project_number,
    )


def _classed(plan: _Plan, frequencies: TitleTermFrequencies) -> _Plan:
    """The plan with each title term classed by its rarity (WP-RANK, rule v2)."""
    classes = tuple(
        classify_title_term(frequencies.by_term[term], frequencies.total) for term in plan.terms
    )
    counted = Counter(classes)
    return replace(
        plan,
        classes=classes,
        inputs=replace(
            plan.inputs,
            title_term_classes=ContextTitleTermClasses(
                distinctive=counted[TitleTermClass.DISTINCTIVE],
                common=counted[TitleTermClass.COMMON],
                ubiquitous=counted[TitleTermClass.UBIQUITOUS],
                absent=counted[TitleTermClass.ABSENT],
            ),
        ),
    )


def _binding_state(meeting: MeetingContextInput) -> ProviderBindingState:
    if meeting.provider_binding is not None:
        return ProviderBindingState.BOUND
    if meeting.review_marked:
        return ProviderBindingState.NO_PROVIDER_EVENT
    return ProviderBindingState.UNBOUND


def _message(
    plan: _Plan,
    row: MeetingContextCandidateRow,
    lanes: Sequence[tuple[str, str]],
    status: StatusView | None = None,
) -> ContextMessage:
    reasons: list[MatchReason] = []
    if row.matched_keys:
        reasons.append(MatchReason.PARTICIPANTS)
    if row.matched_identifiers:
        reasons.append(MatchReason.IDENTIFIERS)
    if row.project_number_hit:
        reasons.append(MatchReason.PROJECT_NUMBER)
    if row.title_hit:
        reasons.append(MatchReason.TITLE_TERMS)
    keys = set(row.matched_keys)
    matched = {
        TechnicalIdentifier(IdentifierKind(kind), value) for kind, value in row.matched_identifiers
    }
    no_text = row.body_state in _NO_TEXT_BODY_STATES
    return ContextMessage(
        message_id=row.message_id,
        message_time=row.message_time,
        subject=row.subject,
        sender_address=row.sender_address,
        conversation_id=row.conversation_id,
        conversation_hits=row.conversation_hits,
        has_attachments=row.has_attachments,
        body_state=row.body_state,
        tier=row.tier,
        participant_overlap=row.overlap,
        rank=row.rank,
        matched_by=tuple(reasons),
        matched_attendee_ids=tuple(
            a.attendee_id for a in plan.attendees if not a.is_self and a.email in keys
        ),
        # In the Meeting's own input order (title, prep, notes, description).
        matched_identifiers=tuple(i.normalized for i in plan.identifiers if i in matched),
        # Ruling D8 and R-OP-3: never text of a withheld or truncated body.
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
        title_match=TitleMatch(row.title_match),
        automated=row.automated,
        status=status,
    )


def _status_summary(
    page: Sequence[MeetingContextCandidateRow], finals: Mapping[str, tuple[str, bool]]
) -> ContextStatusSummary:
    """A Meeting's status summary over its whole matched set (`ContextStatusSummary`).

    `finals`: per representative, its conversation's final status and that
    row's staleness (`status_summary(finals_of=...)`). Each matched
    conversation has exactly one representative, so counting the
    representatives counts the conversations.

    WP-CTXPAGE (corrective cycle 1, N-1): `truncated_waiting_on_me` is per
    page: a waiting conversation remains *after* this page. The page is the
    first of the representatives after the cursor (`after_message_ids` on a
    continuation, the whole set on a first page), so one remains exactly when
    fewer waiting ones are returned than wait after the cursor.
    """
    matched = page[0].matched_message_ids if page else ()
    following = matched
    if page and page[0].after_total is not None:
        following = page[0].after_message_ids
    # WP-MCS C1 (F-1): counted by value (a C loop over the matched set), not per id.
    counted = Counter(map(finals.get, matched))
    by_status = dict.fromkeys((status.value for status in MailStatus), 0)
    without, stale = 0, 0
    for found, count in counted.items():
        if found is None:
            without += count
            continue
        final, is_stale = found
        by_status[final] += count
        stale += count if is_stale else 0
    waiting = MailStatus.WAITING_ON_ME.value

    def waits(message_id: str) -> bool:
        return (finals.get(message_id) or ("", False))[0] == waiting

    # The page is the first of the representatives after the cursor, so a waiting
    # conversation remains exactly when fewer are returned than wait after it.
    returned_waiting = sum(1 for row in page if waits(row.message_id))
    truncated = sum(1 for m in following if waits(m)) > returned_waiting
    return ContextStatusSummary(
        conversations_total=len(matched),
        by_status=by_status,
        without_status=without,
        stale=stale,
        waiting_on_me_conversations_total=by_status[MailStatus.WAITING_ON_ME.value],
        truncated_waiting_on_me=truncated,
    )


# --- the pulse section (pure) ------------------------------------------------------------


def _rfi_number(value: str) -> int | None:
    """An `rfi` identifier value as the number it is (the extractor stores `str(int(n))`)."""
    return int(value) if value.isascii() and value.isdigit() else None


def pulse_rfi_numbers(
    own: Sequence[TechnicalIdentifier],
    messages: Sequence[str],
    identifiers_of: Mapping[str, Sequence[str]],
) -> tuple[tuple[tuple[int, RfiSource], ...], int]:
    """The RFI numbers a Meeting asks, at most `MAX_PULSE_RFI_NUMBERS`, and how many it found.

    The Meeting's own `rfi:N` first, ascending; then the `rfi:N` of its
    returned messages (`messages`, ids) that it does not name itself, by how
    many of those messages carry each (descending), then `N` ascending.
    """
    mine = sorted(
        {n for i in own if i.kind is IdentifierKind.RFI and (n := _rfi_number(i.value)) is not None}
    )
    carried: Counter[int] = Counter()
    for message_id in messages:
        for n in {_rfi_number(v) for v in identifiers_of.get(message_id, ())}:
            if n is not None and n not in mine:
                carried[n] += 1
    found = [(n, RfiSource.MEETING) for n in mine] + [
        (n, RfiSource.COMMUNICATIONS) for n in sorted(carried, key=lambda n: (-carried[n], n))
    ]
    return tuple(found[:MAX_PULSE_RFI_NUMBERS]), len(found)


def _pulse(
    summary: ContextSummary, numbers: Sequence[tuple[int, RfiSource]], found: int
) -> PulseContext:
    state = summary.availability
    if state.state != "available":
        return PulseContext(
            PulseState.UNAVAILABLE, reason=state.reason, project_id=summary.project_id
        )
    family_of = {
        block.record.snapshot_id: block.record.record_family for block in summary.summary.versions
    }
    ranked = sorted(
        summary.summary.counts,
        key=lambda entry: (
            _PULSE_FAMILIES.index(family)
            if (family := family_of.get(entry.version or "")) in _PULSE_FAMILIES
            else len(_PULSE_FAMILIES)
        ),
    )
    sources = dict(numbers)
    rfis = tuple(
        PulseRfi(match, sources[match.suffix]) for match in summary.rfis if match.state != RFI_NONE
    )
    reason = None
    if numbers and not rfis:
        reason = RfisReason.NO_MATCH if summary.rfi_report else RfisReason.NO_RFI_REPORT
    return PulseContext(
        PulseState.AVAILABLE,
        project_id=summary.project_id,
        summary=summary.summary,
        counts=tuple(ranked[:MAX_PULSE_COUNTS]),
        counts_total=len(ranked),
        rfis=rfis,
        rfi_numbers_total=found,
        rfis_reason=reason,
    )


def _inputs_digest(
    asked: MeetingContextCandidateInput | None, search_text_versions: Sequence[str] = ()
) -> str:
    """WP-CTXPAGE: SHA-256 of what one Meeting asks the candidate statement, ordinal aside.

    Everything that decides its candidate set and their order: a change
    re-ranks the set, so an open cursor restarts (`scope_changed_restart_required`).
    Corrective cycle 1 (N-3): the Principal's search-text versions too, since a
    re-derivation rewrites the documents the title rank reads.
    """
    document: dict[str, object] = {"search_text_versions": sorted(search_text_versions)}
    if asked is not None:
        document |= {
            "addresses": sorted([spelling, key] for spelling, key in asked.addresses),
            "distinctive_title_terms": list(asked.distinctive_title_terms),
            "identifiers": sorted([kind, value] for kind, value in asked.identifiers),
            "project_number": asked.project_number,
            "title_terms": list(asked.title_terms),
            "window_end": instant_token(asked.window_end),
            "window_start": instant_token(asked.window_start),
        }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


# --- the service -------------------------------------------------------------------------


class MeetingContextReads:
    """The communications context of a batch of Meetings (module docstring)."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], AbstractContextManager[UnitOfWork]],
        identifier_version: str = IDENTIFIER_VERSION,
        clock: Callable[[], datetime] = utc_now,
        project_reports_enabled: bool = False,
        automated_senders: Sequence[str] = (),
    ) -> None:
        self._unit_of_work = unit_of_work
        #: `MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS` (WP5-2 V2-2), already parsed
        #: (`parse_automated_senders`): case-folded, distinct; demoted, never hidden.
        self._automated_senders = tuple(sorted({a.casefold() for a in automated_senders}))
        self._identifier_version = identifier_version
        self._clock = clock
        #: `MY_PA_PROJECT_REPORTS_ENABLED` (ruling D8): off, no `pulse` read is made.
        self._project_reports_enabled = project_reports_enabled

    def read(
        self,
        principal_id: str,
        request: MeetingContextRequest,
        *,
        grants: Iterable[tuple[str, str | None]] | None = None,
    ) -> MeetingContextAnswer:
        """The answer; `grants` (the caller's, `None` for a local one) scope its cursors."""
        meeting_ids, lookback_days, limit = check_context_request(request)
        now = self._clock()
        continuation = None
        if request.cursor is not None:
            continuation = self._continuation(
                principal_id, meeting_ids[0], lookback_days, request.cursor
            )
        with self._unit_of_work() as unit:
            found = unit.meetings.read_context_inputs(principal_id, meeting_ids)
            return self._assemble(
                unit,
                principal_id,
                meeting_ids,
                found,
                lookback_days,
                limit,
                now,
                grants=grants,
                continuation=continuation,
            )

    # --- cursors (WP-CTXPAGE; the module docstring's "Paging") ----------------------------

    def _binding(
        self, principal_id: str, meeting_id: str, lookback_days: int, read_at: datetime
    ) -> str:
        """`b`: one Meeting's request, its frozen read instant and every rule that orders it."""
        return cursor_binding(
            capability=MEETINGS_CONTEXT_READ,
            principal_id=principal_id,
            request={
                "address_rule": ADDRESS_RULE,
                "automated_senders": list(self._automated_senders),
                "lookback_days": lookback_days,
                "meeting_id": meeting_id,
                "ranking_rule": RANKING_RULE,
                "read_at": instant_token(read_at),
                "self_address_rule": SELF_ADDRESS_RULE,
                "status_rule": RULE_VERSION,
                "title_terms_rule": TITLE_TERMS_RULE,
            },
            identifier_version=self._identifier_version,
        )

    def _continuation(
        self, principal_id: str, meeting_id: str, lookback_days: int, token: str
    ) -> _Continuation:
        """The decoded cursor; `invalid_request` / `cursor` or `conflict` / `cursor` else."""
        try:
            cursor = decode_cursor(token, context_position)
        except CursorMalformedError:
            raise InvalidRequestError(SafeDetail.CURSOR) from None
        position = cursor.position
        if not isinstance(position, ContextPosition):  # pragma: no cover - the parser's type
            raise InvalidRequestError(SafeDetail.CURSOR)
        if cursor.binding != self._binding(
            principal_id, meeting_id, lookback_days, position.read_at
        ):
            raise ConflictError(SafeDetail.CURSOR)
        return _Continuation(scope=cursor.scope, position=position)

    def read_inputs(
        self,
        principal_id: str,
        meetings: Sequence[MeetingContextInput],
        *,
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
        per_meeting_limit: int = DEFAULT_PER_MEETING_LIMIT,
    ) -> MeetingContextAnswer:
        """The same assembly over Meetings given, never read: the `MeetingContextInput` seam.

        `measure-context` (WP5-S6) times the capability's assembler over
        in-memory probe Meetings that are never persisted: everything after
        `read_context_inputs` is `read`'s own code, statement for statement.
        The bounds are `read`'s (`invalid_request` with the same tokens).
        """
        meeting_ids, lookback_days, limit = check_context_request(
            MeetingContextRequest(
                meeting_ids=tuple(meeting.meeting_id for meeting in meetings),
                lookback_days=lookback_days,
                per_meeting_limit=per_meeting_limit,
            )
        )
        found: dict[str, MeetingContextInput] = {}
        for meeting in meetings:
            found.setdefault(meeting.meeting_id, meeting)
        now = self._clock()
        with self._unit_of_work() as unit:
            return self._assemble(
                unit, principal_id, meeting_ids, tuple(found.values()), lookback_days, limit, now
            )

    def _assemble(
        self,
        unit: UnitOfWork,
        principal_id: str,
        meeting_ids: Sequence[str],
        found: Sequence[MeetingContextInput],
        lookback_days: int,
        limit: int,
        now: datetime,
        *,
        grants: Iterable[tuple[str, str | None]] | None = None,
        continuation: _Continuation | None = None,
    ) -> MeetingContextAnswer:
        """Everything after the Meeting inputs, inside the caller's unit of work.

        WP-CTXPAGE: a continuation reads the window of its first page (the
        cursor's read instant), never re-reads `pulse` or `history`, and
        resumes strictly after the cursor's key.
        """
        # The window's "now": the first page's read instant on every later page,
        # never later than this read's own now (N-6: a client can recompute `b`).
        # It needs no lower clamp: `lookback_window` never inverts a window.
        read_at = now if continuation is None else min(continuation.position.read_at, now)
        communications = unit.communications
        versions = ContextVersions(
            search_text_versions=communications.list_search_text_versions(principal_id),
            identifier_version=self._identifier_version,
            identifier_version_pending=communications.count_identifier_version_pending(
                principal_id, self._identifier_version
            ),
            automated_senders_count=len(self._automated_senders),
        )
        summary = summarize_coverage(
            coverage_facts(unit, principal_id, communications_source_ids(unit, principal_id)),
            now=now,
        )
        owner = communications.context_self_addresses(principal_id, limit=MAX_SELF_ADDRESSES)
        self_keys = frozenset(address_match_key(a) for a in owner.addresses)
        if not owner.addresses:
            self_state = SelfAddressState.UNKNOWN
        elif owner.verified:
            self_state = SelfAddressState.DERIVED
        else:
            self_state = SelfAddressState.DERIVED_UNVERIFIED
        # One more than the cap, so that a truncation is stated, never silent.
        stored = communications.bridge_participant_addresses(
            principal_id, pattern=bridge_pattern(), limit=MAX_BRIDGE_ADDRESSES + 1
        )
        bridge_truncated = len(stored) > MAX_BRIDGE_ADDRESSES
        plans = [
            _plan(
                meeting,
                lookback_days=lookback_days,
                now=read_at,
                self_keys=self_keys,
                self_state=self_state,
                bridge_truncated=bridge_truncated,
                identifier_version=self._identifier_version,
            )
            for meeting in found
        ]
        # WP-RANK: every title term of the batch classed by its rarity, in one
        # statement (skipped when no Meeting has a term).
        terms = sorted({term for plan in plans for term in plan.terms})
        if terms:
            frequencies = communications.title_term_frequencies(principal_id, terms)
            plans = [_classed(plan, frequencies) for plan in plans]
        bridged = bridge_addresses(
            stored[:MAX_BRIDGE_ADDRESSES], {key for plan in plans for key in plan.keys}
        )
        asked = [
            MeetingContextCandidateInput(
                ordinal=ordinal,
                window_start=plan.window.start,
                window_end=plan.window.end,
                addresses=tuple(
                    (spelling, key)
                    for key in plan.keys
                    for spelling in (key, *bridged.get(key, ()))
                ),
                identifiers=tuple((i.kind.value, i.value) for i in plan.identifiers),
                title_terms=plan.counted_terms,
                project_number=plan.project_number,
                distinctive_title_terms=plan.distinctive_terms,
            )
            for ordinal, plan in enumerate(plans)
            if plan.asks
        ]
        # WP-CTXPAGE `s`: the grants on this read and each Meeting's resolved inputs.
        held = grant_digest(grants, reads=MEETING_CONTEXT_READS)
        inputs_of = {meeting.ordinal: meeting for meeting in asked}
        scopes = [
            scope_digest(
                held,
                inputs=_inputs_digest(inputs_of.get(ordinal), versions.search_text_versions),
            )
            for ordinal in range(len(plans))
        ]
        cursor_state = None
        after = None
        if continuation is not None and plans:
            if scopes[0] != continuation.scope:
                cursor_state = SCOPE_CHANGED_RESTART_REQUIRED
                asked = []
            position = continuation.position
            after = (
                position.automated,
                position.tier,
                position.overlap,
                position.rank,
                position.message_time,
                position.message_id,
            )
        rows: tuple[MeetingContextCandidateRow, ...] = ()
        if asked:
            rows = communications.context_candidates(
                principal_id,
                MeetingContextCandidateQuery(
                    meetings=tuple(asked),
                    identifier_version=self._identifier_version,
                    limit=limit,
                    automated_senders=self._automated_senders,
                    after=after,
                    # B-1: a continuation admits only mail stored by page 1's instant.
                    seen_by=None if continuation is None else read_at,
                ),
            )
        lanes: Mapping[str, tuple[tuple[str, str], ...]] = {}
        if rows:
            lanes = communications.list_message_lanes(
                principal_id, sorted({row.message_id for row in rows})
            )
        by_ordinal: dict[int, list[MeetingContextCandidateRow]] = {}
        for row in rows:
            by_ordinal.setdefault(row.ordinal, []).append(row)
        pages = {ordinal: by_ordinal.get(ordinal, [])[:limit] for ordinal in range(len(plans))}
        # WP-MCS, at most 2 statements: the state row with the final conversation
        # status of every matched conversation (the search status filter's stage-B
        # expression, once per conversation, and only after a full pass: WP-MCS C1),
        # then, when computed, the returned messages' status parts by the search's
        # own builder (its coverage reasons, stage B, no override reason).
        returned = sorted({row.message_id for page in pages.values() for row in page})
        recorded = communications.status_summary(
            principal_id,
            rule_version=RULE_VERSION,
            finals_of={m for page in pages.values() if page for m in page[0].matched_message_ids}
            | set(returned),
            automated_senders=self._automated_senders,
        )
        status_state = status_state_of(recorded)
        computed = status_state.state != STATUS_NOT_COMPUTED
        statuses = message_statuses(
            communications.list_status_views(principal_id, returned)
            if returned and computed
            else (),
            recorded,
            summary,
            automated=frozenset(self._automated_senders),
            only=frozenset(returned),
        )
        # PULSE-AC-16: everything above is communications; the pulse reads follow.
        # WP-CTXPAGE: a continuation page reads neither (both null).
        pulse: Sequence[PulseContext | None] = [None] * len(plans)
        history: Sequence[MeetingHistory | None] = [None] * len(plans)
        if continuation is None:
            pulse = self._pulse(unit, principal_id, plans, pages)
            # WP-SERIESCTX: the Meeting-plane history, after both (1 or 2 statements).
            history = self._history(unit, principal_id, plans, now)
        contexts = []
        for ordinal, plan in enumerate(plans):
            mine = pages[ordinal]
            total = mine[0].matched_total if mine else 0
            # N-2: a continuation that read nothing knows no total.
            unknown = continuation is not None and not mine
            # On a continuation page, what follows the cursor; else the whole set.
            remaining = total
            if mine and mine[0].after_total is not None:
                remaining = mine[0].after_total
            next_cursor = None
            if remaining > len(mine):
                last = mine[-1]
                next_cursor = encode_cursor(
                    CommunicationsCursor(
                        binding=self._binding(
                            principal_id, plan.meeting.meeting_id, lookback_days, read_at
                        ),
                        scope=scopes[ordinal],
                        position=ContextPosition(
                            automated=last.automated,
                            tier=last.tier,
                            overlap=last.overlap,
                            rank=last.rank,
                            message_time=last.message_time,
                            message_id=last.message_id,
                            read_at=read_at,
                        ),
                    )
                )
            contexts.append(
                MeetingContext(
                    meeting=plan.meeting,
                    attendees=plan.attendees,
                    provider_binding_state=_binding_state(plan.meeting),
                    provider_binding=plan.meeting.provider_binding,
                    communications=CommunicationsContext(
                        state=ContextState.OK if plan.asks else ContextState.NO_INPUTS,
                        window=plan.window,
                        inputs=plan.inputs,
                        missing=plan.missing,
                        matched_total=None if unknown else total,
                        truncated=remaining > len(mine),
                        messages=tuple(
                            _message(
                                plan,
                                row,
                                lanes.get(row.message_id, ()),
                                status[0] if (status := statuses.get(row.message_id)) else None,
                            )
                            for row in mine
                        ),
                        coverage=range_view(summary, plan.window.start, plan.window.end),
                        status_summary=(
                            _status_summary(mine, recorded.finals)
                            if computed and not unknown
                            else None
                        ),
                        next_cursor=next_cursor,
                    ),
                    pulse=pulse[ordinal],
                    history=history[ordinal],
                )
            )
        present = {meeting.meeting_id for meeting in found}
        return MeetingContextAnswer(
            meetings=tuple(contexts),
            not_found=tuple(i for i in meeting_ids if i not in present),
            lookback_days=lookback_days,
            per_meeting_limit=limit,
            versions=versions,
            self_addresses=SelfAddresses(
                state=self_state,
                count=owner.total,
                used=len(owner.addresses),
            ),
            status_state=status_state,
            page=ContextPage(continuation=continuation is not None, cursor_state=cursor_state),
        )

    def _history(
        self, unit: UnitOfWork, principal_id: str, plans: Sequence[_Plan], now: datetime
    ) -> list[MeetingHistory]:
        """Each Meeting's history: one candidate statement, then one for the kept heads."""
        if not plans:
            return []
        targets = [
            HistoryTarget(
                meeting_id=plan.meeting.meeting_id,
                meeting_series_id=plan.meeting.meeting_series_id,
                title_key=normalized_meeting_title(plan.meeting.title),
                window=history_window(plan.meeting.start_at, now),
                # The owner attends every Meeting: only another attendee links two.
                entity_ids=frozenset(
                    a.entity_id for a in plan.attendees if a.entity_id and not a.is_self
                ),
                emails=frozenset(
                    a.email.casefold() for a in plan.attendees if a.email and not a.is_self
                ),
            )
            for plan in plans
        ]
        candidates: dict[int, list[PastOccurrence]] = {}
        for row in unit.meetings.context_history_candidates(principal_id, targets):
            candidates.setdefault(row.ordinal, []).append(row.occurrence)
        selections = [
            select_history(target, candidates.get(ordinal, ()))
            for ordinal, target in enumerate(targets)
        ]
        kept = sorted({o.meeting_id for chosen in selections for o, _ in chosen.occurrences})
        heads = (
            {h.meeting_id: h for h in unit.meetings.context_history_heads(principal_id, kept)}
            if kept
            else {}
        )
        answers = []
        for chosen in selections:
            occurrences = []
            for occurrence, basis in chosen.occurrences:
                head = heads.get(occurrence.meeting_id)
                occurrences.append(
                    HistoryOccurrence(
                        meeting_id=occurrence.meeting_id,
                        title=occurrence.title,
                        start_at=occurrence.start_at,
                        basis=basis,
                        prep=None if head is None else head.prep,
                        note=None if head is None else head.note,
                    )
                )
            answers.append(
                MeetingHistory(
                    basis=chosen.basis,
                    occurrences=tuple(occurrences),
                    occurrences_total=chosen.total,
                    truncated=chosen.truncated,
                )
            )
        return answers

    def _pulse(
        self,
        unit: UnitOfWork,
        principal_id: str,
        plans: Sequence[_Plan],
        pages: Mapping[int, Sequence[MeetingContextCandidateRow]],
    ) -> list[PulseContext]:
        """Each Meeting's `pulse` section, from one batched facade call (ruling D7)."""
        if not self._project_reports_enabled:
            return [PULSE_READS_DISABLED] * len(plans)
        linked = [ordinal for ordinal, plan in enumerate(plans) if plan.meeting.project_id]
        returned = sorted({row.message_id for ordinal in linked for row in pages[ordinal]})
        identifiers_of: Mapping[str, tuple[str, ...]] = {}
        if returned:
            identifiers_of = unit.communications.list_message_identifiers(
                principal_id,
                returned,
                kind=IdentifierKind.RFI.value,
                version=self._identifier_version,
            )
        asked = {
            ordinal: pulse_rfi_numbers(
                plans[ordinal].identifiers,
                [row.message_id for row in pages[ordinal]],
                identifiers_of,
            )
            for ordinal in linked
        }
        facade = ProjectReportReads(unit_of_work=lambda: nullcontext(unit), clock=self._clock)
        answered = facade.context_summaries(
            principal_id,
            [
                (
                    str(plans[ordinal].meeting.project_id),
                    [(None, n) for n, _source in asked[ordinal][0]],
                )
                for ordinal in linked
            ],
        )
        sections = [PulseContext(PulseState.NOT_LINKED)] * len(plans)
        for ordinal, summary in zip(linked, answered, strict=True):
            numbers, found = asked[ordinal]
            sections[ordinal] = _pulse(summary, numbers, found)
        return sections


# --- the answer as a payload ---------------------------------------------------------------
#
# Instants are RFC 3339 UTC. Subjects, snippets, titles and display names are
# untrusted data, returned verbatim as JSON strings. No description, note, prep
# or attachment text is rendered, and no address or term of the inputs (WP5 D2;
# the history renders version metadata only, by the WP-SERIESCTX ruling). The
# `pulse` section is rendered by the project-report reads' own renderers.


def _when(value: datetime | None) -> str | None:
    return None if value is None else format_rfc3339(value)


def _communications_payload(section: CommunicationsContext) -> dict[str, object]:
    inputs = section.inputs
    return {
        "state": section.state.value,
        "window": {
            "start": format_rfc3339(section.window.start),
            "end": format_rfc3339(section.window.end),
            "clipped_to_now": section.window.clipped_to_now,
        },
        "inputs": {
            "attendee_keys": inputs.attendee_keys,
            "attendees_without_address": inputs.attendees_without_address,
            "self_attendees": inputs.self_attendees,
            "identifiers": [
                {"identifier": found.identifier, "sources": list(found.sources)}
                for found in inputs.identifiers
            ],
            "identifier_scan_truncated": inputs.identifier_scan_truncated,
            "bridge_truncated": inputs.bridge_truncated,
            "title_terms": inputs.title_terms,
            "title_term_classes": {
                "distinctive": inputs.title_term_classes.distinctive,
                "common": inputs.title_term_classes.common,
                "ubiquitous": inputs.title_term_classes.ubiquitous,
                "absent": inputs.title_term_classes.absent,
            },
            "project_number": inputs.project_number.value,
        },
        "missing": [code.value for code in section.missing],
        "matched_total": section.matched_total,
        "truncated": section.truncated,
        "messages": [
            {
                "message_id": message.message_id,
                "message_time": format_rfc3339(message.message_time),
                "subject": message.subject,
                "sender_address": message.sender_address,
                "conversation_id": message.conversation_id,
                "conversation_hits": message.conversation_hits,
                "has_attachments": message.has_attachments,
                "body_state": message.body_state,
                "tier": message.tier,
                "participant_overlap": message.participant_overlap,
                "rank": message.rank,
                "matched_by": [reason.value for reason in message.matched_by],
                "title_match": message.title_match.value,
                "automated": message.automated,
                "matched_attendee_ids": list(message.matched_attendee_ids),
                "matched_identifiers": list(message.matched_identifiers),
                "snippet": message.snippet,
                "search_text_version": message.search_text_version,
                "flags": {
                    "identity_conflict": message.flags.identity_conflict,
                    "participants_reconciled": message.flags.participants_reconciled,
                    "participants_disagreed": message.flags.participants_disagreed,
                    "source_unavailable": message.flags.source_unavailable,
                    "search_text_flags": list(message.flags.search_text_flags),
                },
                "lanes": [
                    {"folder_role": lane.folder_role, "lane_verification": lane.lane_verification}
                    for lane in message.lanes
                ],
                "status": status_view_payload(message.status),
            }
            for message in section.messages
        ],
        "status_summary": _status_summary_payload(section.status_summary),
        "coverage": _range_coverage(section.coverage),
        "next_cursor": section.next_cursor,
    }


def _status_summary_payload(summary: ContextStatusSummary | None) -> dict[str, object] | None:
    if summary is None:
        return None
    return {
        "conversations_total": summary.conversations_total,
        "by_status": dict(summary.by_status),
        "without_status": summary.without_status,
        "stale": summary.stale,
        "waiting_on_me_conversations_total": summary.waiting_on_me_conversations_total,
        "truncated_waiting_on_me": summary.truncated_waiting_on_me,
    }


def _pulse_payload(section: PulseContext | None) -> dict[str, object] | None:
    if section is None:
        return None
    if section.state is PulseState.NOT_LINKED:
        return {"state": section.state.value}
    if section.state is PulseState.UNAVAILABLE:
        payload: dict[str, object] = {"state": section.state.value, "reason": section.reason}
        if section.project_id is not None:
            payload["project_id"] = section.project_id
        return payload
    summary = section.summary
    assert summary is not None  # noqa: S101 - `available` always carries its summary
    return {
        "state": section.state.value,
        "project_id": section.project_id,
        "counts": [measure_entry_payload(entry) for entry in section.counts],
        "counts_total": section.counts_total,
        "counts_truncated": section.counts_total > len(section.counts),
        "rfis": [
            {**rfi_match_payload(rfi.match), "source": rfi.source.value} for rfi in section.rfis
        ],
        "rfis_reason": None if section.rfis_reason is None else section.rfis_reason.value,
        "rfi_numbers_total": section.rfi_numbers_total,
        "rfi_numbers_truncated": section.rfi_numbers_total > MAX_PULSE_RFI_NUMBERS,
        "versions": [version_block_payload(block) for block in summary.versions],
        "qualifiers": qualifier_values(summary.qualifiers),
    }


def _history_payload(history: MeetingHistory | None) -> dict[str, object] | None:
    if history is None:
        return None
    return {
        "basis": history.basis.value,
        "occurrences": [
            {
                "meeting_id": occurrence.meeting_id,
                "title": occurrence.title,
                "start_at": format_rfc3339(occurrence.start_at),
                "basis": occurrence.basis.value,
                "prep": (
                    None
                    if occurrence.prep is None
                    else {
                        "prep_version_id": occurrence.prep.prep_version_id,
                        "version_number": occurrence.prep.version_number,
                    }
                ),
                "notes": (
                    None if occurrence.note is None else occurrence.note.model_dump(mode="json")
                ),
            }
            for occurrence in history.occurrences
        ],
        "occurrences_total": history.occurrences_total,
        "truncated": history.truncated,
    }


def _meeting_payload(context: MeetingContext) -> dict[str, object]:
    meeting = context.meeting
    return {
        "meeting": {
            "meeting_id": meeting.meeting_id,
            "title": meeting.title,
            "status": meeting.status.value,
            "start_at": format_rfc3339(meeting.start_at),
            "end_at": _when(meeting.end_at),
            "timezone_name": meeting.timezone_name,
            "meeting_series_id": meeting.meeting_series_id,
            "series_title": meeting.series_title,
            "project_id": meeting.project_id,
            "version": meeting.version,
            "attendees": [
                {
                    "attendee_id": attendee.attendee_id,
                    "display_name": attendee.display_name,
                    "email": attendee.email,
                    "entity_id": attendee.entity_id,
                    "is_organizer": attendee.is_organizer,
                    "response_status": attendee.response_status,
                    "is_self": attendee.is_self,
                }
                for attendee in context.attendees
            ],
        },
        "provider_binding": {
            "state": context.provider_binding_state.value,
            "binding": (
                None
                if context.provider_binding is None
                else context.provider_binding.model_dump(mode="json")
            ),
        },
        "communications": _communications_payload(context.communications),
        "pulse": _pulse_payload(context.pulse),
        "history": _history_payload(context.history),
    }


def context_payload(answer: MeetingContextAnswer) -> dict[str, object]:
    """What `meetings.context.read` answers."""
    return {
        "meetings": [_meeting_payload(context) for context in answer.meetings],
        "not_found": list(answer.not_found),
        "limits": {
            "lookback_days": answer.lookback_days,
            "per_meeting_limit": answer.per_meeting_limit,
        },
        "versions": {
            "search_text_versions": list(answer.versions.search_text_versions),
            "identifier_version": answer.versions.identifier_version,
            "identifier_version_pending": answer.versions.identifier_version_pending,
            "address_rule": ADDRESS_RULE,
            "title_terms_rule": TITLE_TERMS_RULE,
            "ranking_rule": RANKING_RULE,
            "status_rule": RULE_VERSION,
            "history_rule": HISTORY_RULE,
            "automated_senders_count": answer.versions.automated_senders_count,
            "recall_notes": list(RECALL_NOTES),
        },
        "self_addresses": {
            "state": answer.self_addresses.state.value,
            "rule": SELF_ADDRESS_RULE,
            "count": answer.self_addresses.count,
            "used": answer.self_addresses.used,
        },
        "status_state": answer.status_state.state,
        "status_stale": answer.status_state.stale,
        "page": {
            "continuation": answer.page.continuation,
            "cursor_state": answer.page.cursor_state,
        },
    }
