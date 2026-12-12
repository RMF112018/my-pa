"""Offline admission decisions consumed inside a broker's reservation transaction.

The caller must read one authoritative snapshot, evaluate it with this policy,
and conditionally reserve the selected capacity before releasing that snapshot.
This module does not enqueue, reserve, expire, or release work.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

_ID: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
_MAX_INTEGER: Final = (1 << 63) - 1


class Lane(StrEnum):
    INTERACTIVE = "interactive"
    BACKGROUND = "background"


class HostState(StrEnum):
    READY = "ready"
    UNAVAILABLE = "unavailable"
    PRESSURED = "pressured"
    DRAIN_UNCERTAIN = "drain_uncertain"


class Reason(StrEnum):
    ADMIT = "admit"
    EMPTY = "empty"
    NO_ELIGIBLE_REQUEST = "no_eligible_request"
    INVALID_SNAPSHOT = "invalid_snapshot"
    POLICY_CHANGED = "policy_changed"
    BACKPRESSURE = "backpressure"
    HOST_UNAVAILABLE = "host_unavailable"
    HOST_PRESSURE = "host_pressure"
    DRAIN_UNCERTAIN = "drain_uncertain"
    UNKNOWN_CONSUMER = "unknown_consumer"
    DEADLINE = "deadline"
    CONSUMER_LIMIT = "consumer_limit"
    GLOBAL_LIMIT = "global_limit"
    INTERACTIVE_RESERVE = "interactive_reserve"


@dataclass(frozen=True, slots=True)
class Capacity:
    slots: int
    compute_ms: int
    requests: int
    memory_bytes: int

    def _values(self) -> tuple[int, int, int, int]:
        return self.slots, self.compute_ms, self.requests, self.memory_bytes

    def _plus(self, other: Capacity) -> Capacity:
        return Capacity(*(a + b for a, b in zip(self._values(), other._values(), strict=True)))

    def _remaining(self, used: Capacity) -> Capacity:
        return Capacity(
            *(max(a - b, 0) for a, b in zip(self._values(), used._values(), strict=True))
        )

    def _fits(self, cap: Capacity) -> bool:
        return all(a <= b for a, b in zip(self._values(), cap._values(), strict=True))


@dataclass(frozen=True, slots=True)
class ConsumerLimit:
    consumer_id: str
    lane: Lane
    capacity: Capacity


@dataclass(frozen=True, slots=True)
class AdmissionPolicy:
    """Policy capacity covers the host and every consumer under this broker.

    Its memory cap bounds summed active reservations, independently of the
    snapshot's observed incremental headroom.
    """

    revision: str
    total: Capacity
    interactive_reserve: Capacity
    queue_limit: int
    consumers: tuple[ConsumerLimit, ...]


@dataclass(frozen=True, slots=True)
class WindowUsage:
    """Charged work plus outstanding full reservations in the current budget window."""

    consumer_id: str
    compute_ms: int
    requests: int


@dataclass(frozen=True, slots=True)
class Reservation:
    request_id: str
    consumer_id: str
    expires_at_ms: int
    capacity: Capacity
    drain_confirmed: bool = False


@dataclass(frozen=True, slots=True)
class PendingRequest:
    request_id: str
    consumer_id: str
    queued_at_ms: int
    deadline_ms: int
    attempt_ms: int
    max_attempts: int
    setup_ms: int
    peak_memory_bytes: int

    @property
    def required(self) -> Capacity:
        # Attempts, including bounded retries, share one window and deadline.
        return Capacity(
            1,
            self.setup_ms + self.attempt_ms * self.max_attempts,
            self.max_attempts,
            self.peak_memory_bytes,
        )


@dataclass(frozen=True, slots=True)
class HostSnapshot:
    """Fresh state read under the broker transaction's scheduling authority.

    Available memory is current incremental headroom after model residency,
    active use and host pressure. Window usage includes each active reservation
    once. Reservation rows represent the current slots, not lease history.
    Persist the last granted lane with the next reservation for fairness.
    """

    policy_revision: str
    now_ms: int
    state: HostState
    available_memory_bytes: int
    usage: tuple[WindowUsage, ...]
    reservations: tuple[Reservation, ...]
    pending: tuple[PendingRequest, ...]
    last_granted_lane: Lane | None


@dataclass(frozen=True, slots=True)
class Limitation:
    request_id: str
    reason: Reason


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    reason: Reason
    selected: PendingRequest | None = None
    reserve: Capacity | None = None
    limitations: tuple[Limitation, ...] = ()


_ZERO: Final = Capacity(0, 0, 0, 0)


def _is_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _bounded_int(value: object, lower: int = 0) -> bool:
    return type(value) is int and lower <= value <= _MAX_INTEGER


def _typed(value: object, kind: type[object]) -> bool:
    return isinstance(value, kind)


def _rows(value: object, kind: type[object]) -> bool:
    return isinstance(value, tuple) and all(_typed(row, kind) for row in value)


def _valid_capacity(value: object) -> bool:
    return isinstance(value, Capacity) and all(_bounded_int(field) for field in value._values())


def _valid_policy(policy: AdmissionPolicy) -> bool:
    return (
        _is_id(policy.revision)
        and _valid_capacity(policy.total)
        and _valid_capacity(policy.interactive_reserve)
        and policy.interactive_reserve._fits(policy.total)
        and _bounded_int(policy.queue_limit)
        and _rows(policy.consumers, ConsumerLimit)
        and all(
            _is_id(consumer.consumer_id)
            and _typed(consumer.lane, Lane)
            and _valid_capacity(consumer.capacity)
            for consumer in policy.consumers
        )
        and len({consumer.consumer_id for consumer in policy.consumers}) == len(policy.consumers)
    )


def _valid_request(request: PendingRequest, *, now_ms: int) -> bool:
    return (
        _is_id(request.request_id)
        and _is_id(request.consumer_id)
        and _bounded_int(request.queued_at_ms)
        and _bounded_int(request.deadline_ms)
        and request.queued_at_ms <= now_ms
        and request.deadline_ms >= request.queued_at_ms
        and _bounded_int(request.attempt_ms, 1)
        and _bounded_int(request.max_attempts, 1)
        and _bounded_int(request.setup_ms)
        and _bounded_int(request.peak_memory_bytes, 1)
        and _valid_capacity(request.required)
    )


def _valid_snapshot(snapshot: HostSnapshot, consumer_ids: set[str]) -> bool:
    return (
        _is_id(snapshot.policy_revision)
        and _bounded_int(snapshot.now_ms)
        and _typed(snapshot.state, HostState)
        and _bounded_int(snapshot.available_memory_bytes)
        and (snapshot.last_granted_lane is None or _typed(snapshot.last_granted_lane, Lane))
        and _rows(snapshot.usage, WindowUsage)
        and all(
            _is_id(use.consumer_id) and _bounded_int(use.compute_ms) and _bounded_int(use.requests)
            for use in snapshot.usage
        )
        and len(snapshot.usage) == len(consumer_ids)
        and {use.consumer_id for use in snapshot.usage} == consumer_ids
        and _rows(snapshot.reservations, Reservation)
        and all(
            _is_id(lease.request_id)
            and _is_id(lease.consumer_id)
            and lease.consumer_id in consumer_ids
            and _bounded_int(lease.expires_at_ms)
            and _typed(lease.drain_confirmed, bool)
            and _valid_capacity(lease.capacity)
            and lease.capacity.slots == 1
            and min(lease.capacity.compute_ms, lease.capacity.requests, lease.capacity.memory_bytes)
            > 0
            for lease in snapshot.reservations
        )
        and _rows(snapshot.pending, PendingRequest)
        and all(_valid_request(request, now_ms=snapshot.now_ms) for request in snapshot.pending)
        and len(
            {
                *[row.request_id for row in snapshot.pending],
                *[row.request_id for row in snapshot.reservations],
            }
        )
        == len(snapshot.pending) + len(snapshot.reservations)
    )


def _limits(
    usage: tuple[WindowUsage, ...], reservations: tuple[Reservation, ...]
) -> dict[str, Capacity] | None:
    """Use window counters once. Active leases separately occupy slots and memory."""
    active = {use.consumer_id: _ZERO for use in usage}
    for lease in reservations:
        active[lease.consumer_id] = active[lease.consumer_id]._plus(lease.capacity)
    used: dict[str, Capacity] = {}
    for use in usage:
        held = active[use.consumer_id]
        if use.compute_ms < held.compute_ms or use.requests < held.requests:
            return None
        used[use.consumer_id] = Capacity(
            held.slots, use.compute_ms, use.requests, held.memory_bytes
        )
    return used


def _request_limit(
    request: PendingRequest,
    snapshot: HostSnapshot,
    consumer: ConsumerLimit,
    consumer_used: Capacity,
    global_cap: Capacity,
    open_reserve: Capacity,
) -> Reason | None:
    need = request.required
    if need.compute_ms > request.deadline_ms - snapshot.now_ms:
        return Reason.DEADLINE
    if not need._fits(consumer.capacity._remaining(consumer_used)):
        return Reason.CONSUMER_LIMIT
    if not need._fits(global_cap):
        return Reason.GLOBAL_LIMIT
    if consumer.lane is Lane.BACKGROUND and not need._fits(global_cap._remaining(open_reserve)):
        return Reason.INTERACTIVE_RESERVE
    return None


def _choose(eligible: dict[Lane, PendingRequest], last: Lane | None) -> PendingRequest:
    # With both lanes eligible, give foreground the first turn, then alternate.
    first = Lane.BACKGROUND if last is Lane.INTERACTIVE else Lane.INTERACTIVE
    second = Lane.INTERACTIVE if first is Lane.BACKGROUND else Lane.BACKGROUND
    return eligible[first] if first in eligible else eligible[second]


def decide_local_model_admission(
    policy: AdmissionPolicy, snapshot: HostSnapshot
) -> AdmissionDecision:
    """Return at most one recommendation from an exact policy-revision snapshot.

    Caller clocks, measurements, limits, pending order timestamps, and grant
    history must come from the broker. A drained lease occupies no active slots
    or memory. Expiry alone cannot rule out a model request still running.
    """
    if not _typed(policy, AdmissionPolicy) or not _typed(snapshot, HostSnapshot):
        return AdmissionDecision(Reason.INVALID_SNAPSHOT)
    if (
        not _valid_policy(policy)
        or not _typed(snapshot.pending, tuple)
        or not _typed(snapshot.reservations, tuple)
        or len(snapshot.reservations) > policy.total.slots
    ):
        return AdmissionDecision(Reason.INVALID_SNAPSHOT)
    if len(snapshot.pending) > policy.queue_limit:
        return AdmissionDecision(Reason.BACKPRESSURE)
    consumers = {consumer.consumer_id: consumer for consumer in policy.consumers}
    if not _valid_snapshot(snapshot, set(consumers)):
        return AdmissionDecision(Reason.INVALID_SNAPSHOT)
    if snapshot.policy_revision != policy.revision:
        return AdmissionDecision(Reason.POLICY_CHANGED)
    if snapshot.state is not HostState.READY:
        blocked = {
            HostState.UNAVAILABLE: Reason.HOST_UNAVAILABLE,
            HostState.PRESSURED: Reason.HOST_PRESSURE,
            HostState.DRAIN_UNCERTAIN: Reason.DRAIN_UNCERTAIN,
        }
        return AdmissionDecision(blocked[snapshot.state])
    held = tuple(lease for lease in snapshot.reservations if not lease.drain_confirmed)
    if any(lease.expires_at_ms <= snapshot.now_ms for lease in held):
        return AdmissionDecision(Reason.DRAIN_UNCERTAIN)
    used = _limits(snapshot.usage, held)
    if used is None:
        return AdmissionDecision(Reason.INVALID_SNAPSHOT)
    overall, interactive = _ZERO, _ZERO
    for consumer_id, capacity in used.items():
        overall = overall._plus(capacity)
        if consumers[consumer_id].lane is Lane.INTERACTIVE:
            interactive = interactive._plus(capacity)
    free = policy.total._remaining(overall)
    available = Capacity(
        free.slots,
        free.compute_ms,
        free.requests,
        min(free.memory_bytes, snapshot.available_memory_bytes),
    )
    open_reserve = policy.interactive_reserve._remaining(interactive)
    eligible: dict[Lane, PendingRequest] = {}
    limitations: list[Limitation] = []
    for request in sorted(snapshot.pending, key=lambda row: (row.queued_at_ms, row.request_id)):
        consumer = consumers.get(request.consumer_id)
        if consumer is None:
            limitations.append(Limitation(request.request_id, Reason.UNKNOWN_CONSUMER))
            continue
        limitation = _request_limit(
            request, snapshot, consumer, used[request.consumer_id], available, open_reserve
        )
        if limitation is None:
            eligible.setdefault(consumer.lane, request)
        else:
            limitations.append(Limitation(request.request_id, limitation))
    if not eligible:
        return AdmissionDecision(
            Reason.NO_ELIGIBLE_REQUEST if snapshot.pending else Reason.EMPTY,
            limitations=tuple(limitations),
        )
    selected = _choose(eligible, snapshot.last_granted_lane)
    return AdmissionDecision(Reason.ADMIT, selected, selected.required, tuple(limitations))
