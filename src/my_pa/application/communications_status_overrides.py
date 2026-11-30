"""The owner's mail status overrides: set and clear (WP-MS3, D0 section 6).

`communications.status.set_override` and `communications.status.clear_override`
append one event to a target's override chain
(`knowledge.communication_status_override_events`, migration C) and recompute
the target's conversation in the same transaction, so the answer carries the
effective status. ADR-022 (amended, Manager ruling Q1): an owner-authored
override is a product annotation; no evidence row is touched.

**Target.** Exactly one of `message_id` (a `cmsg_` id) and `conversation_id`;
an unknown and a foreign target are alike `not_found` (a conversation needs at
least one of the Principal's messages).

**The chain.** A target's events form one chain: the first has no
predecessor, every later one names the event it supersedes. The active
override is the chain tip when it is a `set` (ruling Q5: it wins until
cleared). Compare-and-swap without mutation: the one-successor unique and the
one-head unique refuse a writer that lost the race, which is answered
`conflict` `override` (retryable; nothing was written).

**Outcomes** (ruling Q15):

* `set` -- an event was appended; `unchanged` -- the active override already
  has that status (no event, whatever the reason says);
* `cleared` -- a `clear` was appended; `not_set` -- no active override (no
  event);
* `replayed` -- the key names an event whose request digest is this
  request's: the original event, nothing written; the same key with another
  digest is `conflict` `idempotency_key`.

**The key is bound to the chain tip** (WP-MS3 C1, ruling I-1). The stored
`idempotency_key` is `chain_idempotency_key(caller_key, tip)`: the SHA-256 of
the caller's key and the target's current tip event id (`"none"` for a target
with no chain), for every caller alike (the remote stamped key and an explicit
one). So an identical request against the same tip is one request (a
concurrent duplicate loses `ON CONFLICT` and replays), any intervening write
makes a new request (a re-set after a clear applies), and a retry after its
own success reads its own event as the tip and answers `unchanged` (set) or
`not_set` (clear) truthfully. Reusing one explicit key against a different tip
is a new request, not a key conflict (accepted, ruling I-1.4).

**Serialized** (ruling I-2): the write first takes the Principal's status
writer lock (`lock_status_writers`) with a bounded wait of
`OVERRIDE_LOCK_TIMEOUT_MS`; when it expires the answer is the retryable
`conflict` `override` and nothing is written. Every other projection writer
takes the same lock (without a bound) before it reads a tip or a fact, so no
recompute works from a tip an override write has since moved.

An override never sets `unknown`. The request digest is the SHA-256 of the
canonical `{capability, target_kind, target, status, reason}` (the reason as
normalized); the key is not part of it.

**Audit.** The invocation's ordinary `audit_events` row (capability,
purpose, outcome) and the event row share the correlation id. Nothing here
logs; an error names a closed field token only.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.application.communications_status import StatusKey, recompute_keys
from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.contracts.ports import CommunicationStatusOverrideEventRecord, UnitOfWork
from my_pa.domain.capture.lifecycle import CaptureLifecycleReasonError, normalize_reason
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.communications.mail_status import (
    MAX_OVERRIDE_REASON_CHARACTERS,
    SETTABLE_STATUSES,
    OverrideAction,
    OverrideTarget,
)
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "COMMUNICATIONS_STATUS_CLEAR_OVERRIDE",
    "COMMUNICATIONS_STATUS_SET_OVERRIDE",
    "MAX_OVERRIDE_CONVERSATION_ID_CHARACTERS",
    "MAX_OVERRIDE_REASON_CHARACTERS",
    "OVERRIDE_LOCK_TIMEOUT_MS",
    "SETTABLE_STATUS_VALUES",
    "OverrideAction",
    "OverrideAnswer",
    "OverrideOutcome",
    "OverrideRequest",
    "apply_override",
    "chain_idempotency_key",
    "check_override_request",
    "lock_timed_out",
    "override_request_sha256",
]

COMMUNICATIONS_STATUS_SET_OVERRIDE: Final = "communications.status.set_override"
COMMUNICATIONS_STATUS_CLEAR_OVERRIDE: Final = "communications.status.clear_override"
#: The 7 statuses an override may set (never `unknown`, ruling Q15).
SETTABLE_STATUS_VALUES: Final = tuple(status.value for status in SETTABLE_STATUSES)
#: A conversation id is at most this long (the read's bound).
MAX_OVERRIDE_CONVERSATION_ID_CHARACTERS: Final = 2048
_MAX_KEY_CHARACTERS: Final = 128
#: The override write's bounded wait for the Principal's status writer lock
#: (ruling I-2): an ingest snapshot, a rederive group or a restatus batch holds
#: it for one transaction; past this the write answers `conflict` `override`.
OVERRIDE_LOCK_TIMEOUT_MS: Final = 5_000
#: SQLSTATE `lock_not_available`: a `lock_timeout` expired.
_LOCK_NOT_AVAILABLE: Final = "55P03"
#: The tip of a target with no chain, in `chain_idempotency_key`.
_NO_TIP: Final = "none"


class OverrideOutcome(StrEnum):
    SET = "set"
    UNCHANGED = "unchanged"
    CLEARED = "cleared"
    NOT_SET = "not_set"
    REPLAYED = "replayed"


@dataclass(frozen=True, slots=True)
class OverrideRequest:
    """One set (`status` given) or clear (`status` `None`) as a transport stated it."""

    action: OverrideAction
    message_id: str | None
    conversation_id: str | None
    status: str | None
    reason: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class _Checked:
    action: OverrideAction
    kind: OverrideTarget
    target: str
    status: str | None
    reason: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class OverrideAnswer:
    """What a set or clear did, and the target's effective status key."""

    outcome: OverrideOutcome
    target_kind: OverrideTarget
    target: str
    #: The event written (`set`, `cleared`) or replayed (`replayed`); else `None`.
    event: CommunicationStatusOverrideEventRecord | None
    #: A message of the target, to read its effective status by.
    message_id: str
    conversation_id: str | None


def _identifier(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidRequestError(SafeDetail.MESSAGE_ID)
    try:
        return validate_identifier(value, IdKind.COMMUNICATION_MESSAGE)
    except InvalidIdentifierError:
        raise InvalidRequestError(SafeDetail.MESSAGE_ID) from None


def _conversation(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_OVERRIDE_CONVERSATION_ID_CHARACTERS
    ):
        raise InvalidRequestError(SafeDetail.CONVERSATION_ID)
    return value


def check_override_request(request: OverrideRequest) -> _Checked:
    """D0 section 6 validation; `invalid_request` with one field token otherwise."""
    if (request.message_id is None) == (request.conversation_id is None):
        raise InvalidRequestError(SafeDetail.TARGET)
    if request.message_id is not None:
        kind, target = OverrideTarget.MESSAGE, _identifier(request.message_id)
    else:
        kind, target = OverrideTarget.CONVERSATION, _conversation(request.conversation_id)
    status = request.status
    if request.action is OverrideAction.SET:
        if not isinstance(status, str) or status not in SETTABLE_STATUS_VALUES:
            raise InvalidRequestError(SafeDetail.STATUS)
    elif status is not None:  # pragma: no cover - the clear command has no status field
        raise InvalidRequestError(SafeDetail.STATUS)
    try:
        reason = normalize_reason(request.reason)
    except CaptureLifecycleReasonError:
        raise InvalidRequestError(SafeDetail.REASON) from None
    if len(reason) > MAX_OVERRIDE_REASON_CHARACTERS:  # pragma: no cover - the same bound
        raise InvalidRequestError(SafeDetail.REASON)
    key: object = request.idempotency_key  # what a transport sent, checked not assumed
    if not isinstance(key, str) or not key or len(key) > _MAX_KEY_CHARACTERS:
        raise InvalidRequestError(SafeDetail.IDEMPOTENCY_KEY)
    return _Checked(request.action, kind, target, status, reason, key)


def override_request_sha256(checked: _Checked) -> str:
    """The normalized request digest (the key is not part of it)."""
    capability = (
        COMMUNICATIONS_STATUS_SET_OVERRIDE
        if checked.action is OverrideAction.SET
        else COMMUNICATIONS_STATUS_CLEAR_OVERRIDE
    )
    document = {
        "capability": capability,
        "reason": checked.reason,
        "status": checked.status,
        "target": checked.target,
        "target_kind": checked.kind.value,
    }
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def chain_idempotency_key(caller_key: str, tip_event_id: str | None) -> str:
    """The stored key: the caller's key bound to the target's current tip (ruling I-1).

    The SHA-256 (hex, 64 characters) of the canonical JSON array
    `[caller_key, tip_event_id or "none"]`: injective (an event id is a `csov_`
    id, never `"none"`), applied to every caller alike.
    """
    encoded = json.dumps(
        [caller_key, _NO_TIP if tip_event_id is None else tip_event_id],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _replay(
    prior: CommunicationStatusOverrideEventRecord,
    digest: str,
    checked: _Checked,
    message_id: str,
    conversation_id: str | None,
) -> OverrideAnswer:
    if prior.request_sha256 != digest:
        raise ConflictError(SafeDetail.IDEMPOTENCY_KEY)
    return OverrideAnswer(
        outcome=OverrideOutcome.REPLAYED,
        target_kind=checked.kind,
        target=checked.target,
        event=prior,
        message_id=message_id,
        conversation_id=conversation_id,
    )


def lock_timed_out(error: BaseException) -> bool:
    """Whether `error` or anything on its cause/context chain is a `lock_timeout` expiry.

    SQLSTATE 55P03 (`lock_not_available`), duck-typed like
    `contracts.ports.is_transaction_conflict` so this layer imports no driver: a
    SQLAlchemy `DBAPIError` exposes the driver exception as `.orig`, which
    carries `.sqlstate`. Cycle-safe.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        for candidate in (getattr(current, "orig", None), current):
            if getattr(candidate, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
                return True
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return False


def apply_override(
    unit: UnitOfWork,
    principal_id: str,
    request: OverrideRequest,
    *,
    now: datetime,
    correlation_id: str,
    issue_id: Callable[[IdKind], str] = issue_identifier,
) -> OverrideAnswer:
    """Set or clear one override inside the caller's transaction (module docstring).

    The bounded `lock_timeout` the writer lock sets is transaction-local, so it
    also bounds every later lock wait in this transaction (a row lock the
    recompute or the append's foreign key meets, WP-MS3 C2 N-b). An expiry
    anywhere here is the same retryable `conflict` `override`: the caller's
    unit of work rolls back, so nothing is written.
    """
    try:
        return _apply_override(
            unit,
            principal_id,
            request,
            now=now,
            correlation_id=correlation_id,
            issue_id=issue_id,
        )
    except Exception as error:
        if not lock_timed_out(error):
            raise
    # Only a lock timeout reaches here. Raised outside the handler, so the driver
    # error (its statement and parameters) is not kept in `__context__`.
    raise ConflictError(SafeDetail.OVERRIDE)


def _apply_override(
    unit: UnitOfWork,
    principal_id: str,
    request: OverrideRequest,
    *,
    now: datetime,
    correlation_id: str,
    issue_id: Callable[[IdKind], str],
) -> OverrideAnswer:
    checked = check_override_request(request)
    repository = unit.communications
    # Ruling I-2: the status writer lock before any tip or fact read, bounded.
    if not repository.lock_status_writers(principal_id, timeout_ms=OVERRIDE_LOCK_TIMEOUT_MS):
        raise ConflictError(SafeDetail.OVERRIDE)
    found = repository.find_status_target(
        principal_id,
        message_id=checked.target if checked.kind is OverrideTarget.MESSAGE else None,
        conversation_id=checked.target if checked.kind is OverrideTarget.CONVERSATION else None,
    )
    if found is None:
        raise NotFoundError(
            SafeDetail.MESSAGE_ID
            if checked.kind is OverrideTarget.MESSAGE
            else SafeDetail.CONVERSATION_ID
        )
    message_id, conversation_id = found
    digest = override_request_sha256(checked)
    tips = repository.list_status_override_tips(
        principal_id,
        message_ids=(checked.target,) if checked.kind is OverrideTarget.MESSAGE else (),
        conversation_ids=(checked.target,) if checked.kind is OverrideTarget.CONVERSATION else (),
    )
    tip = tips[0] if tips else None
    active = tip if tip is not None and tip.action == OverrideAction.SET.value else None
    # Ruling I-1: the key is bound to the tip just read, for every caller. No
    # event can already hold it: one that did would supersede this tip. So the
    # one arbiter of a duplicate is the append's unique (below).
    stored_key = chain_idempotency_key(
        checked.idempotency_key, None if tip is None else tip.event_id
    )

    def answer(
        outcome: OverrideOutcome, event: CommunicationStatusOverrideEventRecord | None
    ) -> OverrideAnswer:
        return OverrideAnswer(
            outcome=outcome,
            target_kind=checked.kind,
            target=checked.target,
            event=event,
            message_id=message_id,
            conversation_id=conversation_id,
        )

    if checked.action is OverrideAction.SET:
        if active is not None and active.status == checked.status:
            return answer(OverrideOutcome.UNCHANGED, None)
    elif active is None:
        return answer(OverrideOutcome.NOT_SET, None)
    event = CommunicationStatusOverrideEventRecord(
        event_id=issue_id(IdKind.COMMUNICATION_STATUS_OVERRIDE_EVENT),
        target_kind=checked.kind.value,
        message_id=checked.target if checked.kind is OverrideTarget.MESSAGE else None,
        conversation_id=checked.target if checked.kind is OverrideTarget.CONVERSATION else None,
        action=checked.action.value,
        status=checked.status,
        reason=checked.reason,
        idempotency_key=stored_key,
        request_sha256=digest,
        supersedes_event_id=None if tip is None else tip.event_id,
        correlation_id=correlation_id,
        recorded_at=now,
    )
    if not repository.append_status_override_event(principal_id, event):
        # Another event holds this stored key (a duplicate against the same tip:
        # a replay or a key conflict), or a concurrent writer won the chain (the
        # compare-and-swap; the retry reads the new tip).
        raced = repository.get_status_override_by_key(principal_id, stored_key)
        if raced is not None:
            return _replay(raced, digest, checked, message_id, conversation_id)
        raise ConflictError(SafeDetail.OVERRIDE)
    key: StatusKey = (conversation_id, None) if conversation_id is not None else (None, message_id)
    recompute_keys(unit, principal_id, [key], now=now)
    return answer(
        OverrideOutcome.SET if checked.action is OverrideAction.SET else OverrideOutcome.CLEARED,
        event,
    )
