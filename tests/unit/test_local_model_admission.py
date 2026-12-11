"""Synthetic, offline reservation-decision examples without a broker or clock."""

from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    Capacity,
    ConsumerLimit,
    HostSnapshot,
    HostState,
    Lane,
    Limitation,
    PendingRequest,
    Reason,
    Reservation,
    WindowUsage,
    decide_local_model_admission,
)

_CAPACITY = Capacity(4, 1_000, 12, 1_000)
_POLICY = AdmissionPolicy(
    "spec-v1",
    _CAPACITY,
    Capacity(1, 100, 2, 100),
    5,
    (
        ConsumerLimit("search", Lane.INTERACTIVE, _CAPACITY),
        ConsumerLimit("prep", Lane.BACKGROUND, _CAPACITY),
        ConsumerLimit("standup", Lane.BACKGROUND, _CAPACITY),
    ),
)
_NO_USAGE = (WindowUsage("search", 0, 0), WindowUsage("prep", 0, 0), WindowUsage("standup", 0, 0))
_HOST = HostSnapshot(_POLICY.revision, 100, HostState.READY, 1_000, _NO_USAGE, (), (), None)
_REQUEST = PendingRequest("req", "prep", 80, 300, 25, 2, 5, 50)


def test_reserves_retry_cost_and_model_setup_once() -> None:
    decision = decide_local_model_admission(_POLICY, replace(_HOST, pending=(_REQUEST,)))
    assert decision.reason is Reason.ADMIT
    assert decision.selected == _REQUEST
    assert decision.reserve == Capacity(1, 55, 2, 50)
    assert decision.limitations == ()


def test_aggregate_window_charges_cross_consumers_without_double_charging_lease() -> None:
    held = Reservation("prior", "prep", 800, Capacity(1, 100, 3, 20))
    exact = replace(
        _HOST,
        usage=(
            WindowUsage("search", 100, 2),
            WindowUsage("prep", 700, 6),
            WindowUsage("standup", 145, 2),
        ),
        reservations=(held,),
        pending=(_REQUEST,),
    )
    assert decide_local_model_admission(_POLICY, exact).reason is Reason.ADMIT
    over = replace(exact, usage=(*exact.usage[:2], WindowUsage("standup", 146, 2)))
    decision = decide_local_model_admission(_POLICY, over)
    assert decision.reason is Reason.NO_ELIGIBLE_REQUEST
    assert decision.limitations == (Limitation("req", Reason.GLOBAL_LIMIT),)


def test_per_consumer_limit_is_independent_of_global_capacity() -> None:
    narrow_prep = replace(_POLICY.consumers[1], capacity=Capacity(4, 100, 5, 1_000))
    policy = replace(_POLICY, consumers=(_POLICY.consumers[0], narrow_prep, _POLICY.consumers[2]))
    snapshot = replace(
        _HOST, usage=(_NO_USAGE[0], WindowUsage("prep", 46, 0), _NO_USAGE[2]), pending=(_REQUEST,)
    )
    result = decide_local_model_admission(policy, snapshot)
    assert result.reason is Reason.NO_ELIGIBLE_REQUEST
    assert result.limitations == (Limitation("req", Reason.CONSUMER_LIMIT),)


@pytest.mark.parametrize(
    ("total", "reserve"),
    [
        (Capacity(1, 1_000, 12, 1_000), Capacity(1, 0, 0, 0)),
        (Capacity(4, 100, 12, 1_000), Capacity(0, 50, 0, 0)),
        (Capacity(4, 1_000, 3, 1_000), Capacity(0, 0, 2, 0)),
        (Capacity(4, 1_000, 12, 99), Capacity(0, 0, 0, 50)),
    ],
)
def test_background_preserves_interactive_headroom(total: Capacity, reserve: Capacity) -> None:
    policy = replace(_POLICY, total=total, interactive_reserve=reserve)
    foreground = replace(_REQUEST, consumer_id="search", request_id="foreground")
    result = decide_local_model_admission(policy, replace(_HOST, pending=(_REQUEST, foreground)))
    assert result.selected == foreground
    assert result.limitations == (Limitation("req", Reason.INTERACTIVE_RESERVE),)


def test_already_reserved_interactive_capacity_is_not_reserved_twice() -> None:
    lease = Reservation("search:prior", "search", 200, Capacity(1, 100, 2, 100))
    snapshot = replace(
        _HOST,
        usage=(WindowUsage("search", 100, 2), *_NO_USAGE[1:]),
        reservations=(lease,),
        pending=(_REQUEST,),
    )
    policy = replace(_POLICY, total=Capacity(2, 155, 4, 150))
    assert decide_local_model_admission(policy, snapshot).reason is Reason.ADMIT


def test_interactive_deadline_is_exact_and_includes_retries_and_setup() -> None:
    request = replace(_REQUEST, consumer_id="search", deadline_ms=154)
    snapshot = replace(_HOST, pending=(request,))
    result = decide_local_model_admission(_POLICY, snapshot)
    assert result.limitations == (Limitation("req", Reason.DEADLINE),)
    at_limit = replace(snapshot, pending=(replace(request, deadline_ms=155),))
    assert decide_local_model_admission(_POLICY, at_limit).reason is Reason.ADMIT


def test_observed_memory_headroom_is_a_hard_bound() -> None:
    snapshot = replace(
        _HOST, pending=(replace(_REQUEST, consumer_id="search"),), available_memory_bytes=49
    )
    result = decide_local_model_admission(_POLICY, snapshot)
    assert result.limitations == (Limitation("req", Reason.GLOBAL_LIMIT),)


def test_expired_uncertain_lease_holds_until_drain_is_confirmed() -> None:
    held = Reservation("other", "prep", 100, Capacity(1, 10, 1, 100))
    snapshot = replace(
        _HOST,
        usage=(_NO_USAGE[0], WindowUsage("prep", 10, 1), _NO_USAGE[2]),
        reservations=(held,),
        pending=(_REQUEST,),
    )
    policy = replace(
        _POLICY, total=Capacity(1, 1_000, 12, 100), interactive_reserve=Capacity(0, 0, 0, 0)
    )
    assert decide_local_model_admission(policy, snapshot).reason is Reason.DRAIN_UNCERTAIN
    active = replace(snapshot, reservations=(replace(held, expires_at_ms=200),))
    assert decide_local_model_admission(policy, active).limitations == (
        Limitation("req", Reason.GLOBAL_LIMIT),
    )
    released = replace(snapshot, reservations=(replace(held, drain_confirmed=True),))
    assert decide_local_model_admission(policy, released).reason is Reason.ADMIT


def test_confirmed_drain_does_not_erase_window_usage() -> None:
    held = Reservation("other", "prep", 100, Capacity(1, 950, 8, 100), drain_confirmed=True)
    snapshot = replace(
        _HOST,
        usage=(_NO_USAGE[0], WindowUsage("prep", 950, 8), _NO_USAGE[2]),
        reservations=(held,),
        pending=(replace(_REQUEST, consumer_id="search"),),
    )
    result = decide_local_model_admission(_POLICY, snapshot)
    assert result.limitations == (Limitation("req", Reason.GLOBAL_LIMIT),)


def test_lane_rotation_and_fifo_with_deterministic_ties() -> None:
    foreground = replace(_REQUEST, request_id="mark", consumer_id="search")
    backlog = (
        replace(_REQUEST, request_id="later", queued_at_ms=90),
        replace(_REQUEST, request_id="zz"),
        replace(_REQUEST, request_id="aa", consumer_id="standup"),
    )
    snapshot = replace(_HOST, pending=(foreground, *backlog))
    assert decide_local_model_admission(_POLICY, snapshot).selected == foreground
    next_turn = replace(snapshot, last_granted_lane=Lane.INTERACTIVE)
    assert decide_local_model_admission(_POLICY, next_turn).selected == backlog[2]
    reverse = replace(next_turn, pending=tuple(reversed(next_turn.pending)))
    assert decide_local_model_admission(_POLICY, reverse).selected == backlog[2]
    alternate = replace(snapshot, last_granted_lane=Lane.BACKGROUND)
    assert decide_local_model_admission(_POLICY, alternate).selected == foreground


def test_holds_known_overfull_queue_and_identifies_unknown_consumer() -> None:
    request = replace(_REQUEST, consumer_id="unknown")
    snapshot = replace(_HOST, pending=(request,))
    decision = decide_local_model_admission(_POLICY, snapshot)
    assert decision.limitations == (Limitation("req", Reason.UNKNOWN_CONSUMER),)
    assert (
        decide_local_model_admission(replace(_POLICY, queue_limit=0), snapshot).reason
        is Reason.BACKPRESSURE
    )


@pytest.mark.parametrize(
    "snapshot",
    [
        replace(_HOST, usage=(_NO_USAGE[0], _NO_USAGE[0], _NO_USAGE[1])),
        replace(_HOST, pending=(replace(_REQUEST, queued_at_ms=101),)),
        replace(_HOST, pending=(replace(_REQUEST, max_attempts=0),)),
        replace(_HOST, pending=(replace(_REQUEST, attempt_ms=2**62, max_attempts=5),)),
        replace(_HOST, pending=(_REQUEST, _REQUEST)),
        replace(_HOST, now_ms=cast(int, True)),
        replace(_HOST, state=cast(HostState, "ready")),
        replace(_HOST, reservations=(Reservation("active", "prep", 200, Capacity(1, 9, 1, 1)),)),
    ],
)
def test_inconsistent_or_malformed_snapshot_fails_closed(snapshot: HostSnapshot) -> None:
    assert decide_local_model_admission(_POLICY, snapshot).reason is Reason.INVALID_SNAPSHOT


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (HostState.UNAVAILABLE, Reason.HOST_UNAVAILABLE),
        (HostState.PRESSURED, Reason.HOST_PRESSURE),
        (HostState.DRAIN_UNCERTAIN, Reason.DRAIN_UNCERTAIN),
    ],
)
def test_host_state_holds_all_traffic(state: HostState, reason: Reason) -> None:
    snapshot = replace(_HOST, state=state, pending=(_REQUEST,))
    assert decide_local_model_admission(_POLICY, snapshot).reason is reason


def test_policy_revision_drift_and_empty_are_distinct() -> None:
    assert decide_local_model_admission(_POLICY, _HOST).reason is Reason.EMPTY
    snapshot = replace(_HOST, policy_revision="other", pending=(_REQUEST,))
    assert decide_local_model_admission(_POLICY, snapshot).reason is Reason.POLICY_CHANGED
