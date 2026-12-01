"""The mail status projection: recompute, restatus, verify and the sweep (WP-MS2, D0 section 4).

`domain.communications.mail_status` (`mail_status_v1`) is the one reference;
this module reads its stored inputs, runs it and writes its output to the
three status tables, only where a row's result or inputs digest moved.

**What is recomputed, and when** (D0 section 4):

* **a snapshot** (`recompute_touched`, from the ingest's `apply`, inside the
  snapshot's transaction): the conversations of every message the snapshot
  observed -- `out_of_window` and supplementary observations included -- and
  the conversations of the messages those messages' `in_reply_to` and
  `references` name (Q11, one lookup statement);
* **the signals backfill and the text rederive** (`communications_rederive`):
  the same, for the messages whose signals or text they wrote, in their
  transaction;
* **a self-set change**: every recompute first reads the self set (one
  statement) and, when its fingerprint differs from the state row's, updates
  the state row; only the conversations at hand are recomputed, every other
  row is then `stale` until the sweep or `restatus` reaches it;
* **the sweep** (`CommunicationsRestatus.sweep`, the worker's post-step after
  the poll, under `COMMS_INGEST_LOCK_KEY`): at most `SWEEP_LIMIT` due keys per
  run; **`restatus`** (the operator CLI) the same with its own bound.

A key is due when one of its messages has no status row or a row whose rule
version or self fingerprint is not current. When a run leaves no key due, the
state row records the full pass (`full_pass_rule_version`), so reads stop
answering `not_computed`.

**`--verify`** recomputes every key and compares it with what is stored, field
by field (all but `computed_at`), writing nothing: the production determinism
proof (D0 section 3). **Stage B** (the automated senders) is never written: the
stored rows are the same whichever writer computed them (ruling Q10).

Every batch of keys is its own transaction; a failed batch rolls back alone
(`batches_failed`). Counts are closed names and integers; nothing here logs.

**Serialized** (WP-MS3 C1, ruling I-2). Every transaction that recomputes or
writes status rows takes the Principal's status writer lock
(`CommunicationsRepository.lock_status_writers`, a transaction-scoped advisory
lock) before it reads a tip or a fact: the ingest's snapshot apply, the
signals and text rederive, the restatus state, batch, verify and full-pass
transactions (so the sweep), and the override write. Order: the poll's session
`COMMS_INGEST_LOCK_KEY` (its own connection), then this lock, then row locks.
Only the override write bounds its wait; the reads take no lock.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final

from my_pa.contracts.ports import (
    CommunicationConversationStatusRecord,
    CommunicationMessageStatusRecord,
    CommunicationsRepository,
    CommunicationStatusFactsRecord,
    CommunicationStatusOverrideEventRecord,
    CommunicationStatusSignalRecord,
    CommunicationStatusStateRecord,
    UnitOfWork,
)
from my_pa.domain.common.time import utc_now
from my_pa.domain.communications.mail_status import (
    RULE_VERSION,
    ConversationStatus,
    MailStatus,
    MessageFacts,
    MessageStatus,
    OverrideFact,
    SelfSet,
    SignalObservation,
    compute_conversation,
    forward_note_text,
    inputs_sha256,
    message_id_token,
)

__all__ = [
    "DEFAULT_RESTATUS_LIMIT",
    "MAX_RESTATUS_LIMIT",
    "RESTATUS_COUNT_KEYS",
    "SELF_ADDRESS_LIMIT",
    "STATUS_BATCH",
    "SWEEP_LIMIT",
    "CommunicationsRestatus",
    "RestatusReport",
    "StatusKey",
    "active_overrides",
    "current_self",
    "recompute_keys",
    "recompute_touched",
]

#: The self set reads at most this many owner addresses (the meeting-context bound).
SELF_ADDRESS_LIMIT: Final = 20
#: Keys recomputed per transaction.
STATUS_BATCH: Final = 200
#: The worker's post-step recomputes at most this many keys per run (D0 section 4).
SWEEP_LIMIT: Final = 2_000
DEFAULT_RESTATUS_LIMIT: Final = 20_000
MAX_RESTATUS_LIMIT: Final = 1_000_000
#: Every key a restatus (or sweep) report carries, always all of them.
RESTATUS_COUNT_KEYS: Final = (
    "keys_checked",
    "keys_deferred",
    "keys_recomputed",
    "messages_written",
    "conversations_written",
    "rows_unchanged",
    "batches_failed",
    "verify_mismatches",
    "full_pass_recorded",
    "self_changed",
)

#: `(conversation_id, None)`, or `(None, message_id)` for a message without a conversation.
type StatusKey = tuple[str | None, str | None]


@dataclass(frozen=True, slots=True)
class RestatusReport:
    dry_run: bool
    verify: bool
    #: Whether the run reached every key it was asked about (`keys_deferred` is 0).
    complete: bool
    rule_version: str
    self_state: str
    counts: Mapping[str, int]


# --- facts -------------------------------------------------------------------------------


def current_self(repository: CommunicationsRepository, principal_id: str) -> SelfSet:
    """The self set under `self_from_sent_lane_v3` (one statement)."""
    owner = repository.context_self_addresses(principal_id, limit=SELF_ADDRESS_LIMIT)
    return SelfSet.of(owner.addresses, verified=owner.verified)


#: `snapshot_id -> (window start, window end)` for a snapshot whose window is not stored yet.
type PendingWindows = Mapping[str, tuple[datetime, datetime]]


class StatusFactsError(Exception):
    """A signal row's snapshot has no stored or pending window (never expected)."""


def _signal(record: CommunicationStatusSignalRecord, pending: PendingWindows) -> SignalObservation:
    s = record.signals
    start, end = record.window_start, record.window_end
    if start is None or end is None:
        if record.snapshot_id not in pending:
            raise StatusFactsError("a signal row's snapshot has no window")
        start, end = pending[record.snapshot_id]
    return SignalObservation(
        item_id=record.item_id,
        item_modified_utc=s.item_modified_utc,
        window_end=end,
        window_start=start,
        file_sha256=record.file_sha256,
        record_ordinal=record.record_ordinal,
        flag_status=s.flag_status if s.flag_state == "present" else None,
        flag_start_utc=s.flag_start_utc,
        flag_due_utc=s.flag_due_utc,
        flag_completed_utc=s.flag_completed_utc,
        last_verb=s.last_verb if s.last_verb_state == "present" else None,
        last_verb_utc=s.last_verb_utc,
        conversation_index_hex=s.conversation_index_hex,
        in_reply_to=s.in_reply_to,
        references=s.references,
    )


def _facts(
    record: CommunicationStatusFactsRecord,
    signals: Sequence[CommunicationStatusSignalRecord],
    pending: PendingWindows,
) -> MessageFacts:
    pointer = next(
        (
            s.signals
            for s in signals
            if (s.snapshot_id, s.record_ordinal)
            == (record.text_snapshot_id, record.text_record_ordinal)
        ),
        None,
    )
    participants = record.participants
    return MessageFacts(
        message_id=record.message_id,
        conversation_id=record.conversation_id,
        message_time=record.message_time,
        internet_message_id=(
            record.identity_value if record.identity_kind == "provider_returned" else None
        ),
        subject=record.subject,
        sender_address=record.sender_address,
        from_addresses=tuple(participants.get("from", ())),
        sender_addresses=tuple(participants.get("sender", ())),
        sent_lane=record.sent_lane,
        sent_sender_addresses=tuple(record.sent_participants.get("sender", ())),
        sent_from_addresses=tuple(record.sent_participants.get("from", ())),
        to_addresses=tuple(participants.get("to", ())),
        cc_addresses=tuple(participants.get("cc", ())),
        bcc_addresses=tuple(participants.get("bcc", ())),
        note=forward_note_text(
            record.search_text,
            record.search_text_basis,
            record.search_text_flags,
            None if pointer is None else pointer.unique_body_new_only,
        ),
        signals=tuple(_signal(s, pending) for s in signals),
    )


def _own_token(record: CommunicationStatusFactsRecord) -> str | None:
    if record.identity_kind != "provider_returned":
        return None
    return message_id_token(record.identity_value)


def _link_tokens(facts: MessageFacts) -> frozenset[str]:
    return frozenset(
        token
        for signal in facts.signals
        for value in (signal.in_reply_to, *signal.references)
        if (token := message_id_token(value)) is not None
    )


def _key(conversation_id: str | None, message_id: str) -> StatusKey:
    return (conversation_id, None) if conversation_id is not None else (None, message_id)


# --- one batch ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Computed:
    messages: tuple[CommunicationMessageStatusRecord, ...]
    conversation: CommunicationConversationStatusRecord | None


def _message_row(
    status: MessageStatus, self_set: SelfSet, digest: str, now: datetime
) -> CommunicationMessageStatusRecord:
    client = status.client
    override = status.override
    return CommunicationMessageStatusRecord(
        message_id=status.message_id,
        conversation_id=status.conversation_id,
        rule_version=RULE_VERSION,
        status=status.status.value,
        basis=status.basis.value,
        reasons=status.reasons,
        evidence_message_ids=status.evidence_message_ids,
        automation_sensitive=status.automation_sensitive,
        outlook_last_verb=client.last_verb,
        outlook_last_verb_utc=client.last_verb_utc,
        outlook_flag_status=client.flag_status,
        outlook_flag_start_utc=client.flag_start_utc,
        outlook_flag_due_utc=client.flag_due_utc,
        outlook_flag_completed_utc=client.flag_completed_utc,
        self_fingerprint=self_set.fingerprint,
        inputs_sha256=digest,
        computed_at=now,
        active_override_event_id=None if override is None else override.event_id,
        active_override_recorded_at=None if override is None else override.recorded_at,
        newer_activity_since_override=status.newer_activity_since_override,
    )


def _conversation_row(
    conversation: ConversationStatus, self_set: SelfSet, digest: str, now: datetime
) -> CommunicationConversationStatusRecord:
    override = conversation.override
    return CommunicationConversationStatusRecord(
        conversation_id=conversation.conversation_id,
        rule_version=RULE_VERSION,
        status=conversation.status.value,
        basis=conversation.basis.value,
        reasons=conversation.reasons,
        evidence_message_ids=conversation.evidence_message_ids,
        latest_message_id=conversation.latest_message_id,
        latest_message_time=conversation.latest_message_time,
        self_fingerprint=self_set.fingerprint,
        inputs_sha256=digest,
        computed_at=now,
        active_override_event_id=None if override is None else override.event_id,
        active_override_recorded_at=None if override is None else override.recorded_at,
        newer_activity_since_override=conversation.newer_activity_since_override,
    )


def active_overrides(
    tips: Iterable[CommunicationStatusOverrideEventRecord],
) -> tuple[dict[str, OverrideFact], dict[str, OverrideFact]]:
    """`(by message_id, by conversation_id)`: the chain tips that are a `set` (ruling Q5)."""
    messages: dict[str, OverrideFact] = {}
    conversations: dict[str, OverrideFact] = {}
    for tip in tips:
        if tip.action != "set" or tip.status is None:
            continue
        fact = OverrideFact(tip.event_id, MailStatus(tip.status), tip.recorded_at)
        (messages if tip.target_kind == "message" else conversations)[tip.target_key] = fact
    return messages, conversations


def _same(
    a: CommunicationMessageStatusRecord | CommunicationConversationStatusRecord | None,
    b: CommunicationMessageStatusRecord | CommunicationConversationStatusRecord,
) -> bool:
    """Equal in every field but `computed_at`."""
    if a is None or type(a) is not type(b):
        return False
    return replace(a, computed_at=b.computed_at) == b


def compute_keys(
    repository: CommunicationsRepository,
    principal_id: str,
    keys: Iterable[StatusKey],
    self_set: SelfSet,
    now: datetime,
    pending: PendingWindows | None = None,
) -> tuple[_Computed, ...]:
    """The projection of `keys` from the stored facts (writes nothing)."""
    keys = sorted(set(keys), key=lambda k: k[0] or k[1] or "")
    conversation_ids = sorted({c for c, _ in keys if c is not None})
    lone = sorted({m for c, m in keys if c is None and m is not None})
    if not conversation_ids and not lone:
        return ()
    members = repository.list_status_facts(
        principal_id, conversation_ids=conversation_ids, message_ids=lone
    )
    member_ids = {m.message_id for m in members}
    tokens = sorted({t for m in members if (t := _own_token(m)) is not None})
    linking = repository.list_messages_linking_to(principal_id, tokens) if tokens else ()
    extra_ids = sorted(set(linking) - member_ids)
    extra = repository.list_status_facts(principal_id, message_ids=extra_ids) if extra_ids else ()
    records = {m.message_id: m for m in (*members, *extra)}
    signals: dict[str, list[CommunicationStatusSignalRecord]] = {}
    for signal in repository.list_status_signals(principal_id, sorted(records)):
        signals.setdefault(signal.message_id, []).append(signal)
    facts = {
        message_id: _facts(record, signals.get(message_id, ()), pending or {})
        for message_id, record in records.items()
    }
    groups: dict[StatusKey, list[MessageFacts]] = {}
    for member in members:
        groups.setdefault(_key(member.conversation_id, member.message_id), []).append(
            facts[member.message_id]
        )
    linked_candidates = [facts[m] for m in sorted(set(linking))]
    # WP-MS3 (precedence step 1): the active overrides of the members and their
    # conversations, one statement.
    message_overrides, conversation_overrides = active_overrides(
        repository.list_status_override_tips(
            principal_id,
            message_ids=sorted(member_ids),
            conversation_ids=sorted({c for c in (m.conversation_id for m in members) if c}),
        )
    )
    computed: list[_Computed] = []
    for key in sorted(groups, key=lambda k: k[0] or k[1] or ""):
        group = groups[key]
        group_ids = {m.message_id for m in group}
        group_tokens = {
            t for m in group if (t := message_id_token(m.internet_message_id)) is not None
        }
        linked = [
            m
            for m in linked_candidates
            if m.message_id not in group_ids
            and self_set.authored(m)
            and not _link_tokens(m).isdisjoint(group_tokens)
        ]
        own = {m: message_overrides[m] for m in sorted(group_ids) if m in message_overrides}
        whole = None if key[0] is None else conversation_overrides.get(key[0])
        statuses, conversation = compute_conversation(
            group, linked, self_set, message_overrides=own, conversation_override=whole
        )
        digest = inputs_sha256(
            group, linked, self_set, message_overrides=own, conversation_override=whole
        )
        computed.append(
            _Computed(
                messages=tuple(_message_row(s, self_set, digest, now) for s in statuses),
                conversation=None
                if conversation is None
                else _conversation_row(conversation, self_set, digest, now),
            )
        )
    return tuple(computed)


def _write(
    repository: CommunicationsRepository,
    principal_id: str,
    computed: Sequence[_Computed],
    counts: Counter[str],
) -> None:
    rows = [row for c in computed for row in c.messages]
    conversations = [c.conversation for c in computed if c.conversation is not None]
    stored = {
        r.message_id: r
        for r in repository.list_message_statuses(principal_id, [r.message_id for r in rows])
    }
    stored_conversations = {
        r.conversation_id: r
        for r in repository.list_conversation_statuses(
            principal_id, [c.conversation_id for c in conversations]
        )
    }
    changed = [r for r in rows if not _same(stored.get(r.message_id), r)]
    changed_conversations = [
        c for c in conversations if not _same(stored_conversations.get(c.conversation_id), c)
    ]
    counts["messages_written"] += repository.upsert_message_statuses(principal_id, changed)
    counts["conversations_written"] += repository.upsert_conversation_statuses(
        principal_id, changed_conversations
    )
    counts["rows_unchanged"] += (len(rows) - len(changed)) + (
        len(conversations) - len(changed_conversations)
    )


def _mismatches(
    repository: CommunicationsRepository, principal_id: str, computed: Sequence[_Computed]
) -> int:
    rows = [row for c in computed for row in c.messages]
    conversations = [c.conversation for c in computed if c.conversation is not None]
    stored = {
        r.message_id: r
        for r in repository.list_message_statuses(principal_id, [r.message_id for r in rows])
    }
    stored_conversations = {
        r.conversation_id: r
        for r in repository.list_conversation_statuses(
            principal_id, [c.conversation_id for c in conversations]
        )
    }
    return sum(not _same(stored.get(r.message_id), r) for r in rows) + sum(
        not _same(stored_conversations.get(c.conversation_id), c) for c in conversations
    )


def _refresh_state(
    repository: CommunicationsRepository,
    principal_id: str,
    self_set: SelfSet,
    now: datetime,
    *,
    full_pass: bool = False,
) -> bool:
    """Bring the state row to `self_set` and the current rule; whether the self set changed."""
    state = repository.get_status_state(principal_id)
    full_pass_rule = (
        RULE_VERSION if full_pass else (state.full_pass_rule_version if state else None)
    )
    wanted = CommunicationStatusStateRecord(
        rule_version=RULE_VERSION,
        self_fingerprint=self_set.fingerprint,
        self_state=self_set.state.value,
        full_pass_rule_version=full_pass_rule,
        updated_at=now,
    )
    if state is not None and (
        state.rule_version,
        state.self_fingerprint,
        state.self_state,
        state.full_pass_rule_version,
    ) == (
        wanted.rule_version,
        wanted.self_fingerprint,
        wanted.self_state,
        wanted.full_pass_rule_version,
    ):
        return False
    repository.put_status_state(principal_id, wanted)
    return state is None or state.self_fingerprint != wanted.self_fingerprint


def affected_keys(
    repository: CommunicationsRepository,
    principal_id: str,
    touched: Iterable[tuple[str, str | None]],
) -> set[StatusKey]:
    """The keys of the touched `(message_id, conversation_id)` and the messages they name (Q11)."""
    pairs = sorted(set(touched), key=lambda pair: pair[0])
    keys = {_key(conversation_id, message_id) for message_id, conversation_id in pairs}
    if not pairs:
        return keys
    tokens = {
        token
        for signal in repository.list_status_signals(principal_id, [m for m, _ in pairs])
        for value in (signal.signals.in_reply_to, *signal.signals.references)
        if (token := message_id_token(value)) is not None
    }
    if tokens:
        keys |= {
            _key(conversation_id, message_id)
            for message_id, conversation_id in repository.list_message_keys_by_message_id(
                principal_id, sorted(tokens)
            )
        }
    return keys


def recompute_keys(
    unit: UnitOfWork,
    principal_id: str,
    keys: Iterable[StatusKey],
    *,
    now: datetime,
) -> Counter[str]:
    """Recompute exactly `keys` inside the caller's transaction (the override write, D0 section 4).

    An override changes only its target's status, so no linked conversation
    (Q11) is recomputed with it.
    """
    repository = unit.communications
    counts: Counter[str] = Counter()
    self_set = current_self(repository, principal_id)
    if _refresh_state(repository, principal_id, self_set, now):
        counts["self_changed"] += 1
    wanted = set(keys)
    counts["keys_recomputed"] += len(wanted)
    _write(
        repository,
        principal_id,
        compute_keys(repository, principal_id, wanted, self_set, now),
        counts,
    )
    return counts


def recompute_touched(
    unit: UnitOfWork,
    principal_id: str,
    touched: Iterable[tuple[str, str | None]],
    *,
    now: datetime | None = None,
    pending: PendingWindows | None = None,
) -> Counter[str]:
    """Recompute the conversations a write touched, inside the caller's transaction.

    `pending` names the window of the snapshot being applied, whose coverage
    row the lifecycle stores after the consumer's rows.
    """
    repository = unit.communications
    moment = utc_now() if now is None else now
    counts: Counter[str] = Counter()
    self_set = current_self(repository, principal_id)
    if _refresh_state(repository, principal_id, self_set, moment):
        counts["self_changed"] += 1
    keys = affected_keys(repository, principal_id, touched)
    counts["keys_recomputed"] += len(keys)
    _write(
        repository,
        principal_id,
        compute_keys(repository, principal_id, keys, self_set, moment, pending),
        counts,
    )
    return counts


# --- restatus, verify and the sweep ---------------------------------------------------------


def _batches(keys: Sequence[StatusKey], size: int) -> Iterable[Sequence[StatusKey]]:
    for start in range(0, len(keys), size):
        yield keys[start : start + size]


class CommunicationsRestatus:
    """The bounded restatus, its verify, and the worker's sweep (module docstring)."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._clock = clock

    def sweep(self, principal_id: str, *, limit: int = SWEEP_LIMIT) -> RestatusReport:
        """The post-poll sweep: at most `limit` due keys (the caller holds the poll lock)."""
        return self.restatus(principal_id, limit=limit)

    def restatus(
        self,
        principal_id: str,
        *,
        limit: int | None = None,
        dry_run: bool = False,
        verify: bool = False,
    ) -> RestatusReport:
        """Recompute (or, with `verify`, compare) the due keys.

        `limit` bounds the keys of one run: `DEFAULT_RESTATUS_LIMIT` when `None`,
        except under `verify`, where `None` means every key (paged by
        `STATUS_BATCH`, no cap) and an explicit `limit` that leaves keys
        unchecked reports them in `keys_deferred` with `complete` false.
        """
        if limit is not None and (type(limit) is not int or not 1 <= limit <= MAX_RESTATUS_LIMIT):
            raise ValueError("a restatus limit is an integer in [1, MAX_RESTATUS_LIMIT]")
        counts: Counter[str] = Counter(dict.fromkeys(RESTATUS_COUNT_KEYS, 0))
        now = self._clock()
        if verify and not dry_run:
            return self._verify(principal_id, limit, counts, now)
        bound = DEFAULT_RESTATUS_LIMIT if limit is None else limit
        with self._unit_of_work() as unit:
            repository = unit.communications
            if not dry_run:
                # WP-MS3 C1 (ruling I-2): the status writer lock first (no bound).
                repository.lock_status_writers(principal_id)
            self_set = current_self(repository, principal_id)
            if dry_run:
                total = repository.count_status_due(
                    principal_id,
                    rule_version=RULE_VERSION,
                    self_fingerprint=self_set.fingerprint,
                    every=verify,
                )
                checked = total if verify and limit is None else min(total, bound)
                counts["keys_checked"] = checked
                counts["keys_deferred"] = total - checked
                return self._report(dry_run=True, verify=verify, self_set=self_set, counts=counts)
            if _refresh_state(repository, principal_id, self_set, now):
                counts["self_changed"] += 1
            keys = repository.list_status_due(
                principal_id,
                rule_version=RULE_VERSION,
                self_fingerprint=self_set.fingerprint,
                limit=bound,
            )
            total = repository.count_status_due(
                principal_id, rule_version=RULE_VERSION, self_fingerprint=self_set.fingerprint
            )
        counts["keys_checked"] = len(keys)
        counts["keys_deferred"] = max(total - len(keys), 0)
        for batch in _batches(keys, STATUS_BATCH):
            local: Counter[str] = Counter()
            try:
                with self._unit_of_work() as unit:
                    repository = unit.communications
                    repository.lock_status_writers(principal_id)
                    computed = compute_keys(repository, principal_id, batch, self_set, now)
                    local["keys_recomputed"] += len(batch)
                    _write(repository, principal_id, computed, local)
            except Exception:  # this batch rolls back; the run continues
                counts["batches_failed"] += 1
                continue
            counts.update(local)
        if not counts["batches_failed"]:
            with self._unit_of_work() as unit:
                repository = unit.communications
                repository.lock_status_writers(principal_id)
                remaining = repository.count_status_due(
                    principal_id, rule_version=RULE_VERSION, self_fingerprint=self_set.fingerprint
                )
                state = repository.get_status_state(principal_id)
                if remaining == 0 and (
                    state is None or state.full_pass_rule_version != RULE_VERSION
                ):
                    _refresh_state(repository, principal_id, self_set, now, full_pass=True)
                    counts["full_pass_recorded"] = 1
        return self._report(dry_run=False, verify=False, self_set=self_set, counts=counts)

    def _verify(
        self, principal_id: str, limit: int | None, counts: Counter[str], now: datetime
    ) -> RestatusReport:
        """Every key (or the first `limit`), a page of `STATUS_BATCH` per transaction."""
        with self._unit_of_work() as unit:
            repository = unit.communications
            self_set = current_self(repository, principal_id)
            total = repository.count_status_due(
                principal_id,
                rule_version=RULE_VERSION,
                self_fingerprint=self_set.fingerprint,
                every=True,
            )
        after: str | None = None
        while limit is None or counts["keys_checked"] < limit:
            left = None if limit is None else limit - counts["keys_checked"]
            size = STATUS_BATCH if left is None else min(STATUS_BATCH, left)
            with self._unit_of_work() as unit:
                page = unit.communications.list_status_due(
                    principal_id,
                    rule_version=RULE_VERSION,
                    self_fingerprint=self_set.fingerprint,
                    every=True,
                    after=after,
                    limit=size,
                )
            if not page:
                break
            counts["keys_checked"] += len(page)
            after = page[-1][0] or page[-1][1]
            try:
                with self._unit_of_work() as unit:
                    repository = unit.communications
                    # The verify compares under the lock too, so no override write
                    # lands between its recompute and the stored rows it reads.
                    repository.lock_status_writers(principal_id)
                    computed = compute_keys(repository, principal_id, page, self_set, now)
                    mismatches = _mismatches(repository, principal_id, computed)
            except Exception:  # this batch rolls back; the run continues
                counts["batches_failed"] += 1
            else:
                counts["verify_mismatches"] += mismatches
            if len(page) < size:
                break
        counts["keys_deferred"] = 0 if limit is None else max(total - counts["keys_checked"], 0)
        return self._report(dry_run=False, verify=True, self_set=self_set, counts=counts)

    @staticmethod
    def _report(
        *, dry_run: bool, verify: bool, self_set: SelfSet, counts: Counter[str]
    ) -> RestatusReport:
        return RestatusReport(
            dry_run=dry_run,
            verify=verify,
            complete=counts["keys_deferred"] == 0,
            rule_version=RULE_VERSION,
            self_state=self_set.state.value,
            counts=dict(sorted(counts.items())),
        )
