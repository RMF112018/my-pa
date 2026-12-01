"""Deterministic email status `mail_status_v1` (pure, standard library only, clock-free).

D0 sections 1 and 3 as ruled (Q4, Q7, Q8, Q10-Q13). Every input is a stored
fact: the message's canonical time, participants and Message-ID, its stored
forward-note text, and the collector 2.1 signal rows of its observations. No
clock is read and no setting is baked in: the automated senders are applied
at read time (`finalize_message`, `finalize_conversation`; stage B, Q10).

**Vocabulary** (closed): `MailStatus`; **basis** (closed, Q8): `StatusBasis`.
Every status carries closed `StatusReason` codes (at most 12) and evidence
message ids (at most 10).

**Self set.** `self_from_sent_lane_v3` (the existing owner read, WP-SELFADDR).
A message's **acting address** is its `sender` participant when it has one,
else its `from` (`MessageFacts.acting_addresses`): mail the owner sends on
behalf of a colleague (`from` the colleague, `sender` the owner) is the
owner's; the colleague's own mail (`sender` = `from` = the colleague, or no
`sender`) is not. A message with a `sent` observation takes its acting
address only from the participants a `sent` observation contributed (`sender`,
else `from`, else its `from`; R1 F1), so a list echo's bounce `sender` merged
into the owner's own post is never the author. Owner-authored means an acting
address of the message is in the set (case-folded). An empty
set is `unknown`: every status is `unknown/self_unknown`. An unverified set
(`derived_unverified`) adds `self_unverified` to every status.

**Since.** B is since A when `B.time > A.time` strictly; a threaded link also
admits equal times. Ties between candidates go to the later `(time,
message_id)` (latest) or the earlier one (a forward match).

**Current signals.** Per mailbox item, the signal observation with the greatest
`(item_modified_utc NULLS FIRST, window end, window start, file SHA-256,
lowest ordinal)` is current, so arrival order never matters. Per message: the
flag is `flagged` when any item's current flag is, else `complete` when any
is; the last action is the latest-timed recognised verb across the items'
current signals (`unrecognized` only when no recognised one exists). The
threading facts (`in_reply_to`, `references`) are the union over every signal
observation; the conversation index is the greatest-key one present.

**Inbound message A** (no acting address in the self set); the first match decides:

1. override (WP-MS3, ruling Q5): the message's active override (`OverrideFact`,
   the tip of its chain when that is a `set`) decides, basis `override`, until
   it is cleared; it is never `automation_sensitive`, so stage B leaves it;
2. flag `flagged` -> waiting_on_me; `complete` -> no_action_needed (the mail client's);
3. last action: 102/103 -> replied; 104 -> forwarded_* by the matched forward
   message's note (`forward_message_not_captured` when none); 108 and any
   other code fall through with a reason;
4. threaded: the latest owner message linked to A (`in_reply_to`, `references`,
   or a conversation-index child in A's conversation) at or after A's time;
   FW/Fwd prefix -> forwarded_* by its note, else replied;
5. inferred: the latest owner message of A's conversation since A; FW/Fwd ->
   forwarded_*, RE or no prefix -> replied;
6. no response: no acting address (no `sender`, no `from`) -> unknown; the
   owner on To -> waiting_on_me (and `automation_sensitive`, for stage B); CC-
   or BCC-only -> no_action_needed; not addressed (a distribution list) ->
   unknown (Q4).

**Owner-authored message S:** an active override as above; then the flag as
above (Q7, literal); a forward (FW/Fwd prefix, or the matched forward message
of a verb-104 message of its conversation) -> forwarded_* by its own note;
otherwise waiting_on_others when no non-owner message of the conversation is
since S, else no_action_needed.

**Conversation:** the conversation's active override, when one is set (WP-MS3,
ruling Q5; basis `override`, evidence the latest message); otherwise
waiting_on_me when any message is (evidence: those, newest first); otherwise
the status of the latest message by `(time, message_id)`. A message with no
conversation is its own conversation.

**Newer activity since an override** (ruling Q5) is a comparison of stored
facts, never the clock: a message of the target's conversation (the message
itself when it has none) whose canonical time is strictly after the override
event's `recorded_at`. The override still decides; the flag only says that
mail arrived or was sent after the owner set it.

The forward-matched message (verb 104): an owner message threaded to A at or
after A's time (an FW/Fwd one first, then any; the earliest), else an owner
FW/Fwd message of A's conversation within 300 s of the verb time (the earliest).
An owner message whose subject starts with a reply prefix (`REPLY_SUBJECT_PREFIXES`:
RE or AW, any case, optionally repeated) is never a forward candidate (WP-MS2 C1
F7, contract section 0.8): with no other candidate A stays `forwarded`
(`forward_message_not_captured`) and the reply keeps its owner-reply status.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from my_pa.domain.communications.forward_keywords import (
    FORWARD_KEYWORDS_VERSION,
    ForwardClass,
    classify_forward_note,
)

__all__ = [
    "FORWARD_MATCH_SECONDS",
    "MAX_EVIDENCE",
    "MAX_OVERRIDE_REASON_CHARACTERS",
    "MAX_REASONS",
    "REPLY_SUBJECT_PREFIXES",
    "RULE_VERSION",
    "SELF_RULE",
    "SETTABLE_STATUSES",
    "VERB_NAMES",
    "ClientState",
    "ConversationStatus",
    "FinalStatus",
    "MailStatus",
    "MessageFacts",
    "MessageStatus",
    "OverrideAction",
    "OverrideFact",
    "OverrideTarget",
    "SelfSet",
    "SelfState",
    "SignalObservation",
    "StatusBasis",
    "StatusReason",
    "client_state_of",
    "compute_conversation",
    "conversation_decider",
    "finalize_conversation",
    "finalize_message",
    "forward_note_text",
    "inputs_sha256",
    "message_id_token",
    "newer_activity_since",
]

RULE_VERSION: Final = "mail_status_v1"
SELF_RULE: Final = "self_from_sent_lane_v3"
MAX_REASONS: Final = 12
MAX_EVIDENCE: Final = 10
#: A verb-104 message's same-conversation forward is within this many seconds of the verb.
FORWARD_MATCH_SECONDS: Final = 300

#: ClientState's last-verb codes the rule names (the contract's; any other is unrecognized).
VERB_NAMES: Final = {102: "reply", 103: "reply_all", 104: "forward", 108: "reply_to_folder"}


class MailStatus(StrEnum):
    REPLIED = "replied"
    FORWARDED_FOR_ACTION = "forwarded_for_action"
    FORWARDED_FOR_REFERENCE = "forwarded_for_reference"
    FORWARDED = "forwarded"
    WAITING_ON_ME = "waiting_on_me"
    WAITING_ON_OTHERS = "waiting_on_others"
    NO_ACTION_NEEDED = "no_action_needed"
    UNKNOWN = "unknown"


#: The statuses an override may set (ruling Q15: never `unknown`), in vocabulary order.
SETTABLE_STATUSES: Final = tuple(
    status for status in MailStatus if status is not MailStatus.UNKNOWN
)


class StatusBasis(StrEnum):
    #: The basis value the operator decisions and ruling Q8 name; the one provider
    #: word the domain carries (`test_communications_source_scope`).
    MAIL_CLIENT = "outlook"
    THREADED = "threaded"
    INFERRED = "inferred"
    OVERRIDE = "override"


class SelfState(StrEnum):
    DERIVED = "derived"
    DERIVED_UNVERIFIED = "derived_unverified"
    UNKNOWN = "unknown"


class StatusReason(StrEnum):
    """Every reason code a status can carry (closed; published in the contract)."""

    FLAG_FLAGGED = "flag_flagged"
    FLAG_COMPLETE = "flag_complete"
    VERB_REPLY = "verb_reply"
    VERB_REPLY_ALL = "verb_reply_all"
    VERB_FORWARD = "verb_forward"
    VERB_REPLY_TO_FOLDER_IGNORED = "verb_reply_to_folder_ignored"
    VERB_UNRECOGNIZED = "verb_unrecognized"
    VERB_TIME_ABSENT = "verb_time_absent"
    FORWARD_MESSAGE_NOT_CAPTURED = "forward_message_not_captured"
    THREADED_IN_REPLY_TO = "threaded_in_reply_to"
    THREADED_REFERENCES = "threaded_references"
    THREADED_CONVERSATION_INDEX = "threaded_conversation_index"
    INFERRED_REPLY_PREFIX = "inferred_reply_prefix"
    INFERRED_DEFAULT_REPLY = "inferred_default_reply"
    INFERRED_FORWARD_PREFIX = "inferred_forward_prefix"
    KEYWORD_FOR_ACTION = "keyword_for_action"
    KEYWORD_FOR_REFERENCE = "keyword_for_reference"
    KEYWORD_TIE_ACTION_WINS = "keyword_tie_action_wins"
    KEYWORD_NONE = "keyword_none"
    FORWARD_NOTE_UNAVAILABLE = "forward_note_unavailable"
    OWNER_ON_TO = "owner_on_to"
    OWNER_CC_ONLY = "owner_cc_only"
    OWNER_BCC_ONLY = "owner_bcc_only"
    OWNER_NOT_ADDRESSED = "owner_not_addressed"
    NO_RESPONSE = "no_response"
    SENDER_ABSENT = "sender_absent"
    OWNER_AUTHORED = "owner_authored"
    OWNER_FORWARD_PREFIX = "owner_forward_prefix"
    OWNER_FORWARD_VERB = "owner_forward_verb"
    NO_REPLY_SINCE = "no_reply_since"
    SUPERSEDED_BY_LATER_MESSAGE = "superseded_by_later_message"
    SELF_UNVERIFIED = "self_unverified"
    SELF_UNKNOWN = "self_unknown"
    AUTOMATED_SENDER = "automated_sender"
    COVERAGE_INCOMPLETE_SINCE = "coverage_incomplete_since"
    OUTSIDE_COVERAGE = "outside_coverage"


# --- inputs ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SelfSet:
    """The owner's addresses (case-folded) under `self_from_sent_lane_v3`."""

    addresses: frozenset[str]
    state: SelfState

    @staticmethod
    def of(addresses: Iterable[str], *, verified: bool) -> SelfSet:
        keys = frozenset(address.strip().casefold() for address in addresses)
        if not keys:
            return SelfSet(frozenset(), SelfState.UNKNOWN)
        return SelfSet(keys, SelfState.DERIVED if verified else SelfState.DERIVED_UNVERIFIED)

    @property
    def fingerprint(self) -> str:
        """SHA-256 of the rule, the state and the sorted addresses (the stale test)."""
        document = {"addresses": sorted(self.addresses), "rule": SELF_RULE, "state": self.state}
        return _digest(document)

    def authored(self, message: MessageFacts) -> bool:
        """Whether the owner wrote `message`: one of its acting addresses is in the set."""
        return not _keys(message.acting_addresses).isdisjoint(self.addresses)


@dataclass(frozen=True, slots=True)
class SignalObservation:
    """One observation's stored signals, with what orders it within its mailbox item."""

    item_id: str
    item_modified_utc: datetime | None
    window_end: datetime
    window_start: datetime
    file_sha256: str
    record_ordinal: int
    flag_status: str | None = None
    flag_start_utc: datetime | None = None
    flag_due_utc: datetime | None = None
    flag_completed_utc: datetime | None = None
    last_verb: int | None = None
    last_verb_utc: datetime | None = None
    conversation_index_hex: str | None = None
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[bool, datetime | None, datetime, datetime, str, int]:
        """Newest wins: `item_modified_utc` NULLS FIRST, then the window, then lowest ordinal."""
        return (
            self.item_modified_utc is not None,
            self.item_modified_utc,
            self.window_end,
            self.window_start,
            self.file_sha256,
            -self.record_ordinal,
        )


@dataclass(frozen=True, slots=True)
class MessageFacts:
    """The stored facts of one message the rule reads.

    `internet_message_id` is the stored Message-ID (`None` for a provider-id-only
    message). `note` is the forward-note text to scan (`forward_note_text`), or
    `None` when the note cannot be separated from the forwarded content.
    `sender_address` is the stored first `from` address (stage B's automated
    sender); `sender_addresses` are the `sender` participants, which make the
    acting address (`acting_addresses`) when present.

    `sent_lane` is whether the message has a `sent` observation;
    `sent_sender_addresses` and `sent_from_addresses` are its `sender` and
    `from` participants a `sent` observation first contributed (R1 F1). A
    sent-lane message's acting address comes from those first, because the
    participants merge across observations: the inbox echo of the owner's own
    list post adds the list's bounce address as a `sender`, which never wrote
    the message.
    """

    message_id: str
    conversation_id: str | None
    message_time: datetime
    internet_message_id: str | None
    subject: str | None
    sender_address: str | None
    from_addresses: tuple[str, ...] = ()
    to_addresses: tuple[str, ...] = ()
    cc_addresses: tuple[str, ...] = ()
    bcc_addresses: tuple[str, ...] = ()
    note: str | None = None
    signals: tuple[SignalObservation, ...] = ()
    sender_addresses: tuple[str, ...] = ()
    sent_lane: bool = False
    sent_sender_addresses: tuple[str, ...] = ()
    sent_from_addresses: tuple[str, ...] = ()

    @property
    def acting_addresses(self) -> tuple[str, ...]:
        """Who wrote the message (`self_from_sent_lane_v3`'s rule, R1 F1).

        A sent-lane message: the `sender` a sent observation contributed, else
        the `from` one contributed, else its `from` (v2). Any other message: its
        `sender` addresses when present, else its `from`.
        """
        if self.sent_lane:
            return self.sent_sender_addresses or self.sent_from_addresses or self.from_addresses
        return self.sender_addresses or self.from_addresses

    def canonical(self) -> dict[str, object]:
        """The facts as one canonical document (the `inputs_sha256` input)."""
        return {
            "bcc": sorted(_keys(self.bcc_addresses)),
            "cc": sorted(_keys(self.cc_addresses)),
            "conversation_id": self.conversation_id,
            "from": sorted(_keys(self.from_addresses)),
            "internet_message_id": self.internet_message_id,
            "message_id": self.message_id,
            "message_time": self.message_time.isoformat(),
            "note_sha256": None
            if self.note is None
            else hashlib.sha256(self.note.encode()).hexdigest(),
            "acting": sorted(_keys(self.acting_addresses)),
            "sender": sorted(_keys(self.sender_addresses)),
            "sender_address": self.sender_address,
            "signals": sorted(
                (_signal_document(signal) for signal in self.signals),
                key=lambda document: json.dumps(document, sort_keys=True),
            ),
            "subject_prefix": _prefix(self.subject),
            "to": sorted(_keys(self.to_addresses)),
        }


class OverrideTarget(StrEnum):
    """What an override event names (D0 section 3, "Migration C")."""

    MESSAGE = "message"
    CONVERSATION = "conversation"


class OverrideAction(StrEnum):
    SET = "set"
    CLEAR = "clear"


#: An override's reason holds 1 to this many code points (the `normalize_reason` precedent).
MAX_OVERRIDE_REASON_CHARACTERS: Final = 500


@dataclass(frozen=True, slots=True)
class OverrideFact:
    """A target's active override: the tip of its event chain, when that is a `set`.

    `recorded_at` is the stored time the event was recorded (a fact, not a
    clock reading of this rule). Never `unknown` (ruling Q15).
    """

    event_id: str
    status: MailStatus
    recorded_at: datetime

    def __post_init__(self) -> None:
        if MailStatus(self.status) is MailStatus.UNKNOWN:
            raise ValueError("an override never sets unknown")

    def canonical(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "recorded_at": self.recorded_at.isoformat(),
            "status": MailStatus(self.status).value,
        }


def newer_activity_since(override: OverrideFact | None, times: Iterable[datetime]) -> bool:
    """Whether any of `times` is strictly after the override's `recorded_at` (stored facts)."""
    if override is None:
        return False
    return any(moment > override.recorded_at for moment in times)


# --- outputs -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClientState:
    """The message's current mail-client facts (verb and flag), as the read returns them."""

    last_verb: int | None = None
    last_verb_utc: datetime | None = None
    flag_status: str | None = None
    flag_start_utc: datetime | None = None
    flag_due_utc: datetime | None = None
    flag_completed_utc: datetime | None = None

    @property
    def verb_name(self) -> str | None:
        if self.last_verb is None:
            return None
        return VERB_NAMES.get(self.last_verb, "unrecognized")


@dataclass(frozen=True, slots=True)
class MessageStatus:
    """One message's stored (stage A) status."""

    message_id: str
    conversation_id: str | None
    status: MailStatus
    basis: StatusBasis
    reasons: tuple[str, ...]
    evidence_message_ids: tuple[str, ...]
    automation_sensitive: bool
    client: ClientState = field(default_factory=ClientState)
    #: WP-MS3: the active override that decided this status, if any.
    override: OverrideFact | None = None
    newer_activity_since_override: bool = False


@dataclass(frozen=True, slots=True)
class ConversationStatus:
    """One conversation's stored (stage A) status."""

    conversation_id: str
    status: MailStatus
    basis: StatusBasis
    reasons: tuple[str, ...]
    evidence_message_ids: tuple[str, ...]
    latest_message_id: str
    latest_message_time: datetime
    #: WP-MS3: the conversation's active override, if any.
    override: OverrideFact | None = None
    newer_activity_since_override: bool = False


@dataclass(frozen=True, slots=True)
class FinalStatus:
    """A status after stage B (the automated senders), as the reads return it."""

    status: MailStatus
    basis: StatusBasis
    reasons: tuple[str, ...]
    evidence_message_ids: tuple[str, ...]


# --- helpers -----------------------------------------------------------------------------

_PREFIX: Final = re.compile(r"^\s*(re|fw|fwd)\s*:")
#: A subject starting with one of these (any case, then `:`, optionally repeated) is a
#: reply, never a verb-104 forward candidate (WP-MS2 C1 F7).
REPLY_SUBJECT_PREFIXES: Final = ("re", "aw")
_REPLY_SUBJECT: Final = re.compile(
    r"^\s*(?:(?:" + "|".join(REPLY_SUBJECT_PREFIXES) + r")\s*:\s*)+", re.IGNORECASE
)


def _digest(document: object) -> str:
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _keys(addresses: Iterable[str]) -> frozenset[str]:
    return frozenset(address.strip().casefold() for address in addresses)


def _prefix(subject: str | None) -> str | None:
    """`re` or `fw` (Fwd too) for the subject's first prefix, else `None`."""
    if subject is None:
        return None
    found = _PREFIX.match(subject.casefold())
    if found is None:
        return None
    return "re" if found.group(1) == "re" else "fw"


def _reply_subject(subject: str | None) -> bool:
    return subject is not None and _REPLY_SUBJECT.match(subject) is not None


def _when(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _signal_document(signal: SignalObservation) -> dict[str, object]:
    return {
        "conversation_index_hex": signal.conversation_index_hex,
        "file_sha256": signal.file_sha256,
        "flag_completed_utc": _when(signal.flag_completed_utc),
        "flag_due_utc": _when(signal.flag_due_utc),
        "flag_start_utc": _when(signal.flag_start_utc),
        "flag_status": signal.flag_status,
        "in_reply_to": signal.in_reply_to,
        "item_id": signal.item_id,
        "item_modified_utc": _when(signal.item_modified_utc),
        "last_verb": signal.last_verb,
        "last_verb_utc": _when(signal.last_verb_utc),
        "record_ordinal": signal.record_ordinal,
        "references": list(signal.references),
        "window_end": signal.window_end.isoformat(),
        "window_start": signal.window_start.isoformat(),
    }


def message_id_token(value: str | None) -> str | None:
    """The Message-ID compare token: trimmed, one surrounding `<...>` pair stripped."""
    if value is None:
        return None
    token = value.strip()
    if len(token) >= 2 and token.startswith("<") and token.endswith(">"):
        token = token[1:-1].strip()
    return token or None


def forward_note_text(
    search_text: str | None,
    basis: str,
    flags: Sequence[str],
    pointer_new_only: bool | None,
) -> str | None:
    """The text a forward note is read from, or `None` (D0 section 2, "Text scanned").

    The stored derived text when it is the provider's new-only body
    (`unique_body` basis), when the text pointer's signals declare the
    collector's new-only `unique_body`, or when a quoted chain was found and
    cut (`quoted_chain_removed`); otherwise the note cannot be told from the
    forwarded content.
    """
    if search_text is None:
        return None
    if basis == "unique_body" or pointer_new_only is True:
        return search_text
    if "quoted_chain_removed" in flags:
        return search_text
    return None


def _dedupe(values: Iterable[str], cap: int) -> tuple[str, ...]:
    seen: list[str] = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return tuple(seen[:cap])


def _latest(messages: Iterable[MessageFacts]) -> MessageFacts | None:
    return max(messages, key=lambda m: (m.message_time, m.message_id), default=None)


def _earliest(messages: Iterable[MessageFacts]) -> MessageFacts | None:
    return min(messages, key=lambda m: (m.message_time, m.message_id), default=None)


# --- per-message derived facts ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Derived:
    flag: str | None
    verb: int | None
    verb_utc: datetime | None
    client: ClientState
    in_reply_to: frozenset[str]
    references: frozenset[str]
    conversation_index: str | None


def _current(signals: Sequence[SignalObservation]) -> list[SignalObservation]:
    by_item: dict[str, SignalObservation] = {}
    for signal in signals:
        held = by_item.get(signal.item_id)
        if held is None or signal.key > held.key:
            by_item[signal.item_id] = signal
    return [by_item[item] for item in sorted(by_item)]


def client_state_of(facts: MessageFacts) -> ClientState:
    return _derive(facts).client


def _verb_key(signal: SignalObservation) -> tuple[bool, datetime | None, str]:
    return (signal.last_verb_utc is not None, signal.last_verb_utc, signal.item_id)


def _derive(facts: MessageFacts) -> _Derived:
    current = _current(facts.signals)
    flagged = [s for s in current if s.flag_status == "flagged"]
    complete = [s for s in current if s.flag_status == "complete"]
    unflagged = [s for s in current if s.flag_status == "not_flagged"]
    deciding = flagged or complete or unflagged
    flag_signal = max(deciding, key=lambda s: s.key) if deciding else None
    with_verb = [s for s in current if s.last_verb is not None]
    recognised = [s for s in with_verb if s.last_verb in VERB_NAMES]
    verb_signal = max(recognised or with_verb, key=_verb_key) if with_verb else None
    indexed = [s for s in facts.signals if s.conversation_index_hex is not None]
    index_signal = max(indexed, key=lambda s: (s.key, s.item_id)) if indexed else None
    client = ClientState(
        last_verb=None if verb_signal is None else verb_signal.last_verb,
        last_verb_utc=None if verb_signal is None else verb_signal.last_verb_utc,
        flag_status=None if flag_signal is None else flag_signal.flag_status,
        flag_start_utc=None if flag_signal is None else flag_signal.flag_start_utc,
        flag_due_utc=None if flag_signal is None else flag_signal.flag_due_utc,
        flag_completed_utc=None if flag_signal is None else flag_signal.flag_completed_utc,
    )
    return _Derived(
        flag="flagged" if flagged else "complete" if complete else None,
        verb=client.last_verb,
        verb_utc=client.last_verb_utc,
        client=client,
        in_reply_to=frozenset(
            token for s in facts.signals if (token := message_id_token(s.in_reply_to)) is not None
        ),
        references=frozenset(
            token
            for s in facts.signals
            for reference in s.references
            if (token := message_id_token(reference)) is not None
        ),
        conversation_index=None if index_signal is None else index_signal.conversation_index_hex,
    )


# --- the rule ----------------------------------------------------------------------------


def _forward(note: str | None) -> tuple[MailStatus, list[str]]:
    if note is None:
        return MailStatus.FORWARDED, [StatusReason.FORWARD_NOTE_UNAVAILABLE]
    match = classify_forward_note(note)
    if match.forward_class is ForwardClass.FOR_ACTION:
        reasons = [StatusReason.KEYWORD_FOR_ACTION.value]
        if match.tie:
            reasons.append(StatusReason.KEYWORD_TIE_ACTION_WINS)
        return MailStatus.FORWARDED_FOR_ACTION, reasons
    if match.forward_class is ForwardClass.FOR_REFERENCE:
        return MailStatus.FORWARDED_FOR_REFERENCE, [StatusReason.KEYWORD_FOR_REFERENCE]
    return MailStatus.FORWARDED, [StatusReason.KEYWORD_NONE]


type _Result = tuple[MailStatus, StatusBasis, list[str], list[str]]


class _Scope:
    """One conversation's messages, the linked owner messages and the self set."""

    def __init__(
        self,
        members: Sequence[MessageFacts],
        linked: Sequence[MessageFacts],
        self_set: SelfSet,
        overrides: Mapping[str, OverrideFact] | None = None,
    ) -> None:
        self.self_set = self_set
        self.overrides: Mapping[str, OverrideFact] = overrides or {}
        self.members = sorted(members, key=lambda m: (m.message_time, m.message_id))
        member_ids = {m.message_id for m in self.members}
        everyone = [*self.members, *(m for m in linked if m.message_id not in member_ids)]
        self.derived = {m.message_id: _derive(m) for m in everyone}
        self.owners = [m for m in everyone if self.owner(m)]

    def owner(self, message: MessageFacts) -> bool:
        return self.self_set.authored(message)

    def link_kind(self, b: MessageFacts, a: MessageFacts) -> str | None:
        """How owner message `b` is threaded to `a`, or `None`."""
        if b.message_id == a.message_id:
            return None
        token = message_id_token(a.internet_message_id)
        derived_b = self.derived[b.message_id]
        if token is not None and token in derived_b.in_reply_to:
            return StatusReason.THREADED_IN_REPLY_TO
        if token is not None and token in derived_b.references:
            return StatusReason.THREADED_REFERENCES
        index_a = self.derived[a.message_id].conversation_index
        index_b = derived_b.conversation_index
        if (
            index_a is not None
            and index_b is not None
            and a.conversation_id is not None
            and a.conversation_id == b.conversation_id
            and len(index_b) > len(index_a)
            and index_b.startswith(index_a)
        ):
            return StatusReason.THREADED_CONVERSATION_INDEX
        return None

    def forward_target(self, a: MessageFacts, verb_utc: datetime | None) -> MessageFacts | None:
        """The owner message a verb-104 message was forwarded as (module docstring)."""
        candidates = [b for b in self.owners if not _reply_subject(b.subject)]
        threaded = [
            b
            for b in candidates
            if self.link_kind(b, a) is not None and b.message_time >= a.message_time
        ]
        if threaded:
            forwards = [b for b in threaded if _prefix(b.subject) == "fw"]
            return _earliest(forwards or threaded)
        if verb_utc is None or a.conversation_id is None:
            return None
        window = timedelta(seconds=FORWARD_MATCH_SECONDS)
        return _earliest(
            b
            for b in candidates
            if b.conversation_id == a.conversation_id
            and b.message_id != a.message_id
            and _prefix(b.subject) == "fw"
            and abs(b.message_time - verb_utc) <= window
        )

    # --- the two precedences --------------------------------------------------------

    def status(self, message: MessageFacts) -> MessageStatus:
        derived = self.derived[message.message_id]
        override = self.overrides.get(message.message_id)
        if override is not None:
            # 1. override (ruling Q5): wins until cleared, whoever authored the message.
            return MessageStatus(
                message_id=message.message_id,
                conversation_id=message.conversation_id,
                status=MailStatus(override.status),
                basis=StatusBasis.OVERRIDE,
                reasons=(),
                evidence_message_ids=(message.message_id,),
                automation_sensitive=False,
                client=derived.client,
                override=override,
                newer_activity_since_override=newer_activity_since(
                    override, (m.message_time for m in self.members)
                ),
            )
        result: _Result
        if self.self_set.state is SelfState.UNKNOWN:
            result = (MailStatus.UNKNOWN, StatusBasis.INFERRED, [StatusReason.SELF_UNKNOWN], [])
            sensitive = False
        elif self.owner(message):
            result, sensitive = self._owner(message, derived), False
        else:
            result, sensitive = self._inbound(message, derived)
        status, basis, reasons, evidence = result
        if self.self_set.state is SelfState.DERIVED_UNVERIFIED:
            reasons = [*reasons, StatusReason.SELF_UNVERIFIED]
        return MessageStatus(
            message_id=message.message_id,
            conversation_id=message.conversation_id,
            status=status,
            basis=basis,
            reasons=_dedupe((str(r) for r in reasons), MAX_REASONS),
            evidence_message_ids=_dedupe([message.message_id, *evidence], MAX_EVIDENCE),
            automation_sensitive=sensitive,
            client=derived.client,
        )

    def _inbound(
        self, a: MessageFacts, derived: _Derived
    ) -> tuple[tuple[MailStatus, StatusBasis, list[str], list[str]], bool]:
        # 1. override: `status` (above).
        # 2. the flag.
        if derived.flag == "flagged":
            return (
                MailStatus.WAITING_ON_ME,
                StatusBasis.MAIL_CLIENT,
                [StatusReason.FLAG_FLAGGED],
                [],
            ), False
        if derived.flag == "complete":
            return (
                (
                    MailStatus.NO_ACTION_NEEDED,
                    StatusBasis.MAIL_CLIENT,
                    [StatusReason.FLAG_COMPLETE],
                    [],
                ),
                False,
            )
        # 3. the last action.
        carried: list[str] = []
        verb = derived.verb
        if verb is not None:
            if derived.verb_utc is None:
                carried.append(StatusReason.VERB_TIME_ABSENT)
            if verb == 102:
                return (
                    MailStatus.REPLIED,
                    StatusBasis.MAIL_CLIENT,
                    [StatusReason.VERB_REPLY, *carried],
                    [],
                ), False
            if verb == 103:
                return (
                    (
                        MailStatus.REPLIED,
                        StatusBasis.MAIL_CLIENT,
                        [StatusReason.VERB_REPLY_ALL, *carried],
                        [],
                    ),
                    False,
                )
            if verb == 104:
                target = self.forward_target(a, derived.verb_utc)
                if target is None:
                    reasons = [
                        StatusReason.VERB_FORWARD,
                        *carried,
                        StatusReason.FORWARD_MESSAGE_NOT_CAPTURED,
                    ]
                    return (MailStatus.FORWARDED, StatusBasis.MAIL_CLIENT, reasons, []), False
                status, note_reasons = _forward(target.note)
                reasons = [StatusReason.VERB_FORWARD, *carried, *note_reasons]
                return (status, StatusBasis.MAIL_CLIENT, reasons, [target.message_id]), False
            carried.append(
                StatusReason.VERB_REPLY_TO_FOLDER_IGNORED
                if verb == 108
                else StatusReason.VERB_UNRECOGNIZED
            )
        # 4. threaded.
        threaded = [
            (b, link)
            for b in self.owners
            if (link := self.link_kind(b, a)) is not None and b.message_time >= a.message_time
        ]
        if threaded:
            b, link = max(threaded, key=lambda pair: (pair[0].message_time, pair[0].message_id))
            if _prefix(b.subject) == "fw":
                status, note_reasons = _forward(b.note)
                return (
                    status,
                    StatusBasis.THREADED,
                    [link, *note_reasons, *carried],
                    [b.message_id],
                ), False
            return (
                MailStatus.REPLIED,
                StatusBasis.THREADED,
                [link, *carried],
                [b.message_id],
            ), False
        # 5. inferred.
        if a.conversation_id is not None:
            later = _latest(
                b
                for b in self.owners
                if b.conversation_id == a.conversation_id and b.message_time > a.message_time
            )
            if later is not None:
                prefix = _prefix(later.subject)
                if prefix == "fw":
                    status, note_reasons = _forward(later.note)
                    reasons = [StatusReason.INFERRED_FORWARD_PREFIX, *note_reasons, *carried]
                    return (status, StatusBasis.INFERRED, reasons, [later.message_id]), False
                reason = (
                    StatusReason.INFERRED_REPLY_PREFIX
                    if prefix == "re"
                    else StatusReason.INFERRED_DEFAULT_REPLY
                )
                return (
                    MailStatus.REPLIED,
                    StatusBasis.INFERRED,
                    [reason, *carried],
                    [later.message_id],
                ), False
        # 6. no response.
        if not a.acting_addresses:
            return (
                MailStatus.UNKNOWN,
                StatusBasis.INFERRED,
                [StatusReason.SENDER_ABSENT, *carried],
                [],
            ), False
        own = self.self_set.addresses
        if not _keys(a.to_addresses).isdisjoint(own):
            reasons = [StatusReason.OWNER_ON_TO, StatusReason.NO_RESPONSE, *carried]
            return (MailStatus.WAITING_ON_ME, StatusBasis.INFERRED, reasons, []), True
        if not _keys(a.cc_addresses).isdisjoint(own):
            reasons = [StatusReason.OWNER_CC_ONLY, StatusReason.NO_RESPONSE, *carried]
            return (MailStatus.NO_ACTION_NEEDED, StatusBasis.INFERRED, reasons, []), False
        if not _keys(a.bcc_addresses).isdisjoint(own):
            reasons = [StatusReason.OWNER_BCC_ONLY, StatusReason.NO_RESPONSE, *carried]
            return (MailStatus.NO_ACTION_NEEDED, StatusBasis.INFERRED, reasons, []), False
        reasons = [StatusReason.OWNER_NOT_ADDRESSED, *carried]
        return (MailStatus.UNKNOWN, StatusBasis.INFERRED, reasons, []), False

    def _forwarded_by_verb(self, s: MessageFacts) -> bool:
        """Whether `s` is the forward message matched to a verb-104 message of its conversation."""
        if s.conversation_id is None:
            return False
        for a in self.members:
            if a.message_id == s.message_id or self.owner(a):
                continue
            derived = self.derived[a.message_id]
            if derived.verb != 104:
                continue
            target = self.forward_target(a, derived.verb_utc)
            if target is not None and target.message_id == s.message_id:
                return True
        return False

    def _owner(
        self, s: MessageFacts, derived: _Derived
    ) -> tuple[MailStatus, StatusBasis, list[str], list[str]]:
        authored = StatusReason.OWNER_AUTHORED
        # 1. override: `status` (above).
        if derived.flag == "flagged":
            return (
                MailStatus.WAITING_ON_ME,
                StatusBasis.MAIL_CLIENT,
                [StatusReason.FLAG_FLAGGED, authored],
                [],
            )
        if derived.flag == "complete":
            return (
                MailStatus.NO_ACTION_NEEDED,
                StatusBasis.MAIL_CLIENT,
                [StatusReason.FLAG_COMPLETE, authored],
                [],
            )
        if _prefix(s.subject) == "fw":
            status, note_reasons = _forward(s.note)
            return (
                status,
                StatusBasis.INFERRED,
                [authored, StatusReason.OWNER_FORWARD_PREFIX, *note_reasons],
                [],
            )
        if self._forwarded_by_verb(s):
            status, note_reasons = _forward(s.note)
            return (
                status,
                StatusBasis.MAIL_CLIENT,
                [authored, StatusReason.OWNER_FORWARD_VERB, *note_reasons],
                [],
            )
        later = _latest(
            m
            for m in self.members
            if m.conversation_id == s.conversation_id
            and not self.owner(m)
            and m.message_time > s.message_time
        )
        if later is None:
            return (
                MailStatus.WAITING_ON_OTHERS,
                StatusBasis.INFERRED,
                [authored, StatusReason.NO_REPLY_SINCE],
                [],
            )
        return (
            MailStatus.NO_ACTION_NEEDED,
            StatusBasis.INFERRED,
            [authored, StatusReason.SUPERSEDED_BY_LATER_MESSAGE],
            [later.message_id],
        )


def compute_conversation(
    members: Sequence[MessageFacts],
    linked: Sequence[MessageFacts],
    self_set: SelfSet,
    *,
    message_overrides: Mapping[str, OverrideFact] | None = None,
    conversation_override: OverrideFact | None = None,
) -> tuple[tuple[MessageStatus, ...], ConversationStatus | None]:
    """Every member's status and the conversation's (stage A).

    `members` are the conversation's messages (or the one message with no
    conversation, which then has no conversation status); `linked` are the
    owner messages of other conversations threaded to a member (Q11).
    `message_overrides` maps a member's id to its active override and
    `conversation_override` is the conversation's (WP-MS3, precedence step 1).
    """
    if not members:
        return (), None
    conversation_ids = {m.conversation_id for m in members}
    if len(conversation_ids) != 1 or (None in conversation_ids and len(members) != 1):
        raise ValueError("one conversation's messages, or one message without a conversation")
    member_ids = {m.message_id for m in members}
    overrides = dict(message_overrides or {})
    if not set(overrides) <= member_ids:
        raise ValueError("a message override names a member")
    scope = _Scope(members, linked, self_set, overrides)
    statuses = tuple(scope.status(message) for message in scope.members)
    conversation_id = members[0].conversation_id
    if conversation_id is None:
        if conversation_override is not None:
            raise ValueError("a message without a conversation has no conversation override")
        return statuses, None
    latest = scope.members[-1]
    if conversation_override is not None:
        return statuses, ConversationStatus(
            conversation_id=conversation_id,
            status=MailStatus(conversation_override.status),
            basis=StatusBasis.OVERRIDE,
            reasons=(),
            evidence_message_ids=(latest.message_id,),
            latest_message_id=latest.message_id,
            latest_message_time=latest.message_time,
            override=conversation_override,
            newer_activity_since_override=newer_activity_since(
                conversation_override, (m.message_time for m in scope.members)
            ),
        )
    times = {m.message_id: m.message_time for m in scope.members}
    final = finalize_conversation(
        [(s, times[s.message_id], None) for s in statuses], automated=frozenset()
    )
    return statuses, ConversationStatus(
        conversation_id=conversation_id,
        status=final.status,
        basis=final.basis,
        reasons=final.reasons,
        evidence_message_ids=final.evidence_message_ids,
        latest_message_id=latest.message_id,
        latest_message_time=latest.message_time,
    )


def inputs_sha256(
    members: Sequence[MessageFacts],
    linked: Sequence[MessageFacts],
    self_set: SelfSet,
    *,
    message_overrides: Mapping[str, OverrideFact] | None = None,
    conversation_override: OverrideFact | None = None,
) -> str:
    """The digest of a conversation's canonical facts, the self set and the versions.

    WP-MS3: the active overrides are inputs too. The `overrides` member is
    present only when one is, so the digest of an override-free conversation
    is byte-identical to the WP-MS2 digest (no stored row moves on deploy).
    """
    member_ids = {m.message_id for m in members}
    linked_documents = sorted(
        (m.canonical() for m in linked if m.message_id not in member_ids),
        key=lambda d: str(d["message_id"]),
    )
    member_documents = sorted((m.canonical() for m in members), key=lambda d: str(d["message_id"]))
    document: dict[str, object] = {
        "forward_keywords": FORWARD_KEYWORDS_VERSION,
        "linked": linked_documents,
        "members": member_documents,
        "rule": RULE_VERSION,
        "self": self_set.fingerprint,
    }
    messages = message_overrides or {}
    if messages or conversation_override is not None:
        document["overrides"] = {
            "conversation": None
            if conversation_override is None
            else conversation_override.canonical(),
            "messages": {
                message_id: messages[message_id].canonical() for message_id in sorted(messages)
            },
        }
    return _digest(document)


# --- stage B (Q10): the automated senders, at read time ---------------------------------


def finalize_message(
    status: MailStatus | str,
    basis: StatusBasis | str,
    reasons: Sequence[str],
    evidence: Sequence[str],
    *,
    automation_sensitive: bool,
    sender_address: str | None,
    automated: frozenset[str],
) -> FinalStatus:
    """A stored message status after stage B: an automated sender's waiting is no action."""
    if (
        MailStatus(status) is MailStatus.WAITING_ON_ME
        and automation_sensitive
        and sender_address is not None
        and sender_address in automated
    ):
        return FinalStatus(
            MailStatus.NO_ACTION_NEEDED,
            StatusBasis(basis),
            _dedupe([*reasons, StatusReason.AUTOMATED_SENDER.value], MAX_REASONS),
            tuple(evidence),
        )
    return FinalStatus(MailStatus(status), StatusBasis(basis), tuple(reasons), tuple(evidence))


def finalize_conversation(
    members: Sequence[tuple[MessageStatus, datetime, str | None]],
    *,
    automated: frozenset[str],
    override: FinalStatus | None = None,
) -> FinalStatus:
    """A conversation's status from its members' `(status, time, sender)` after stage B.

    The conversation's active override (WP-MS3, precedence step 1), when given,
    is the answer as stored: stage B never reaches it. Otherwise waiting on me
    when any member still is (evidence: those, newest first, the basis and
    reasons of the newest); otherwise the latest member's.
    """
    if not members:
        raise ValueError("a conversation has a member")
    if override is not None:
        return override
    return _decide_conversation(members, automated)[0]


def conversation_decider(
    members: Sequence[tuple[MessageStatus, datetime, str | None]],
    *,
    automated: frozenset[str],
) -> str:
    """The member whose final status an override-free conversation takes (WP-MS3 C1, N-2).

    The newest member still waiting on me, else the latest member: the one
    `finalize_conversation` answers the basis and reasons of, so a
    conversation decided by a member's message override can name that event.
    """
    if not members:
        raise ValueError("a conversation has a member")
    return _decide_conversation(members, automated)[1]


def _decide_conversation(
    members: Sequence[tuple[MessageStatus, datetime, str | None]],
    automated: frozenset[str],
) -> tuple[FinalStatus, str]:
    finals = [
        (
            finalize_message(
                s.status,
                s.basis,
                s.reasons,
                s.evidence_message_ids,
                automation_sensitive=s.automation_sensitive,
                sender_address=sender,
                automated=automated,
            ),
            at,
            s.message_id,
        )
        for s, at, sender in members
    ]
    finals.sort(key=lambda entry: (entry[1], entry[2]), reverse=True)
    waiting = [entry for entry in finals if entry[0].status is MailStatus.WAITING_ON_ME]
    if waiting:
        newest = waiting[0][0]
        return (
            FinalStatus(
                MailStatus.WAITING_ON_ME,
                newest.basis,
                newest.reasons,
                _dedupe((message_id for _, _, message_id in waiting), MAX_EVIDENCE),
            ),
            waiting[0][2],
        )
    return finals[0][0], finals[0][2]
