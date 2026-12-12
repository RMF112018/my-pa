"""Real transaction and fencing checks in a private Unix-only PostgreSQL cluster."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic

import pytest
from sqlalchemy import (
    URL,
    Connection,
    Engine,
    RowMapping,
    create_engine,
    event,
    func,
    select,
    update,
)
from sqlalchemy.exc import DBAPIError

from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    Capacity,
    ConsumerLimit,
    HostState,
    Lane,
    PendingRequest,
    Reason,
)
from my_pa.infrastructure.persistence import local_model_admission
from my_pa.infrastructure.persistence.local_model_admission import (
    _REQUESTS,
    AdmissionLease,
    BrokerStatus,
    DrainRecoveryTarget,
    ReservationResult,
    RuntimeDrainKind,
    SqlLocalModelAdmissionBroker,
    VerifiedDrainRecovery,
    VerifyDrainRecovery,
    _lock_key,
    _now_ms,
)

pytestmark = pytest.mark.database
_BIN = Path("/opt/homebrew/Cellar/postgresql@15/15.15_1/bin")
_WINDOW = 86_400_000
_HOST = "isolated-fixture-host"
_INTENT = "a" * 64
_RUNTIME = "b" * 64
_EVIDENCE = "c" * 64


@pytest.fixture(scope="module")
def broker_engine() -> Iterator[Engine]:
    initdb, pg_ctl = _BIN / "initdb", _BIN / "pg_ctl"
    if not initdb.is_file() or not pg_ctl.is_file():
        pytest.skip("isolated broker test requires the approved local PostgreSQL binaries")
    # The repository test harness sets PGTZ. It cannot identify a host or credential.
    if any(name.startswith("PG") and name != "PGTZ" for name in os.environ):
        pytest.skip("isolated broker test must run without libpq environment options")
    with TemporaryDirectory(prefix="lmo-broker-test-", dir="/private/tmp") as directory:
        root = Path(directory).resolve()
        data, socket = root / "data", root / "socket"
        socket.mkdir(mode=0o700)
        passfile = root / "fixture-only-empty-passfile"
        passfile.touch(mode=0o600, exist_ok=False)
        # Do not inherit ANY libpq/service/user configuration.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(root), "LANG": "C", "LC_ALL": "C"}
        subprocess.run(  # noqa: S603 - pinned local binary, private data directory
            [
                str(initdb),
                "-D",
                str(data),
                "-U",
                "lmo_fixture",
                "-A",
                "trust",
                "--no-locale",
                "--encoding=UTF8",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=30,
        )
        try:
            subprocess.run(  # noqa: S603 - pinned local binary, private socket, no TCP
                [
                    str(pg_ctl),
                    "-D",
                    str(data),
                    "-l",
                    "/dev/null",
                    "-o",
                    f"-c listen_addresses='' -c unix_socket_directories={socket}",
                    "-w",
                    "start",
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                check=True,
                timeout=25,
            )
            engine = create_engine(
                URL.create(
                    "postgresql+psycopg",
                    username="lmo_fixture",
                    database="postgres",
                    query={
                        "host": str(socket),
                        "port": "5432",
                        "connect_timeout": "3",
                        "sslmode": "disable",
                        "gssencmode": "disable",
                        "passfile": str(passfile),
                    },
                )
            )
            try:
                with engine.begin() as connection:
                    assert connection.scalar(select(func.current_database())) == "postgres"
                    assert connection.scalar(select(func.inet_server_addr())) is None
                    assert connection.exec_driver_sql("SHOW listen_addresses").scalar_one() == ""
                    actual_data = connection.exec_driver_sql("SHOW data_directory").scalar_one()
                    actual_socket = connection.exec_driver_sql(
                        "SHOW unix_socket_directories"
                    ).scalar_one()
                    assert Path(actual_data).resolve() == data
                    assert Path(actual_socket).resolve() == socket
                    connection.exec_driver_sql("CREATE SCHEMA knowledge")
                    _REQUESTS.metadata.create_all(connection)
                yield engine
            finally:
                engine.dispose()
        finally:
            stopped = subprocess.run(  # noqa: S603 - stop only the fixture's PGDATA
                [str(pg_ctl), "-D", str(data), "-m", "fast", "-w", "stop"],
                env=env,
                stdout=subprocess.DEVNULL,
                timeout=25,
                check=False,
            )
            assert stopped.returncode == 0


def _policy(
    *, slots: int = 1, compute: int = 60, attempts: int = 10, queue: int = 4
) -> AdmissionPolicy:
    max_consumer = Capacity(slots, compute, attempts, 400)
    return AdmissionPolicy(
        "policy-1",
        max_consumer,
        Capacity(0, 0, 0, 0),
        queue,
        (
            ConsumerLimit("embedding", Lane.INTERACTIVE, max_consumer),
            ConsumerLimit("prep", Lane.BACKGROUND, max_consumer),
        ),
    )


def _request(
    engine: Engine, request_id: str, *, consumer: str = "prep", max_attempts: int = 2
) -> PendingRequest:
    with engine.connect() as connection:
        now = _now_ms(connection)
    return PendingRequest(request_id, consumer, 0, now + 100_000, 10, max_attempts, 0, 80)


def _reserve(
    broker: SqlLocalModelAdmissionBroker,
    policy: AdmissionPolicy,
    request_id: str,
    *,
    lease_ms: int = 30_000,
    intent_sha256: str = _INTENT,
    runtime_incarnation_sha256: str | None = None,
) -> ReservationResult:
    return broker.reserve(
        policy,
        request_id=request_id,
        intent_sha256=intent_sha256,
        state=HostState.READY,
        available_memory_bytes=400,
        lease_ms=lease_ms,
        runtime_incarnation_sha256=runtime_incarnation_sha256,
    )


def _admit(
    broker: SqlLocalModelAdmissionBroker, policy: AdmissionPolicy, request_id: str
) -> AdmissionLease:
    result = _reserve(broker, policy, request_id)
    assert result.status is Reason.ADMIT
    assert result.lease is not None
    return result.lease


def test_exact_intent_replay_and_durable_charge(broker_engine: Engine) -> None:
    broker = SqlLocalModelAdmissionBroker(
        broker_engine, host_id=f"{_HOST}-replay", window_ms=_WINDOW
    )
    policy = _policy(compute=20, attempts=2)
    request = _request(broker_engine, "request-one")
    assert broker.enqueue(policy, request, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert broker.enqueue(policy, request, intent_sha256=_INTENT) is BrokerStatus.REPLAYED
    assert broker.enqueue(policy, request, intent_sha256="b" * 64) is BrokerStatus.CONFLICT
    assert (
        broker.enqueue(policy, replace(request, max_attempts=1), intent_sha256=_INTENT)
        is BrokerStatus.CONFLICT
    )
    assert (
        _reserve(broker, policy, request.request_id, intent_sha256="b" * 64).status
        is BrokerStatus.CONFLICT
    )
    lease = _admit(broker, policy, request.request_id)
    assert lease.deadline_ms == request.deadline_ms
    assert lease.capacity == Capacity(1, 20, 2, 80)
    assert (
        broker.settle(replace(lease, fence="0" * 32), confirmed_drained=True)
        is BrokerStatus.FENCE_LOST
    )
    assert _reserve(broker, policy, request.request_id).status is Reason.EMPTY
    start = Barrier(2)

    def finish() -> Reason | BrokerStatus:
        start.wait(timeout=5)
        return broker.settle(lease, confirmed_drained=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(finish), pool.submit(finish)
        statuses = [first.result(timeout=8), second.result(timeout=8)]
    assert statuses.count(BrokerStatus.DRAINED) == 1
    assert set(statuses) <= {BrokerStatus.DRAINED, BrokerStatus.REPLAYED, BrokerStatus.BUSY}
    assert broker.settle(lease, confirmed_drained=True) is BrokerStatus.REPLAYED
    reopened = SqlLocalModelAdmissionBroker(
        broker_engine, host_id=f"{_HOST}-replay", window_ms=_WINDOW
    )
    assert reopened.enqueue(policy, request, intent_sha256=_INTENT) is BrokerStatus.REPLAYED
    assert _reserve(reopened, policy, request.request_id).status is Reason.EMPTY
    later = _request(broker_engine, "request-two", consumer="embedding")
    assert reopened.enqueue(policy, later, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert _reserve(reopened, policy, later.request_id).status is Reason.NO_ELIGIBLE_REQUEST


def test_lock_is_transaction_scoped_and_concurrent_grants_do_not_overbook(
    broker_engine: Engine,
) -> None:
    host = f"{_HOST}-contention"
    broker = SqlLocalModelAdmissionBroker(broker_engine, host_id=host, window_ms=_WINDOW)
    policy = _policy()
    request_a = _request(broker_engine, "request-a")
    request_b = _request(broker_engine, "request-b", consumer="embedding")
    with broker_engine.begin() as connection:
        acquired = connection.scalar(select(func.pg_try_advisory_xact_lock(_lock_key(host))))
        assert acquired is True
        assert broker.enqueue(policy, request_a, intent_sha256=_INTENT) is BrokerStatus.BUSY
        assert _reserve(broker, policy, request_a.request_id).status is BrokerStatus.BUSY
    assert broker.enqueue(policy, request_a, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert broker.enqueue(policy, request_b, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert _reserve(broker, policy, request_a.request_id).status is BrokerStatus.WAIT_TURN
    start = Barrier(2)

    def contend(request_id: str) -> ReservationResult:
        start.wait(timeout=5)
        return _reserve(broker, policy, request_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(contend, request_a.request_id)
        second = pool.submit(contend, request_b.request_id)
        background, foreground = first.result(timeout=8), second.result(timeout=8)
    assert sum(result.status is Reason.ADMIT for result in (background, foreground)) <= 1
    if foreground.status is Reason.ADMIT:
        assert background.status in {
            BrokerStatus.BUSY,
            BrokerStatus.WAIT_TURN,
            Reason.NO_ELIGIBLE_REQUEST,
        }
        lease = foreground.lease
        assert lease is not None
    else:
        # The background caller can hold the try-lock long enough for the
        # foreground caller to return BUSY, then yield to that same caller.
        assert background.status is BrokerStatus.WAIT_TURN
        assert foreground.status is BrokerStatus.BUSY
        lease = _admit(broker, policy, request_b.request_id)
    assert lease.request_id == request_b.request_id
    with broker_engine.begin() as connection:
        assert connection.scalar(select(func.pg_try_advisory_xact_lock(_lock_key(host)))) is True
        grants = connection.execute(
            select(_REQUESTS.c.request_id, _REQUESTS.c.state).where(
                _REQUESTS.c.host_id == host, _REQUESTS.c.grant_order.is_not(None)
            )
        ).all()
        assert len(grants) == 1
        assert grants[0].request_id == request_b.request_id
        assert grants[0].state == "reserved"
    assert _reserve(broker, policy, request_a.request_id).status is Reason.NO_ELIGIBLE_REQUEST


def test_queue_cap_and_exact_replay_are_serialized(broker_engine: Engine) -> None:
    broker = SqlLocalModelAdmissionBroker(
        broker_engine, host_id=f"{_HOST}-queue", window_ms=_WINDOW
    )
    policy = _policy(queue=1)
    request = _request(broker_engine, "request-a")
    start = Barrier(2)

    def enqueue() -> Reason | BrokerStatus:
        start.wait(timeout=5)
        return broker.enqueue(policy, request, intent_sha256=_INTENT)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(enqueue), pool.submit(enqueue)
        statuses = [first.result(timeout=8), second.result(timeout=8)]
    assert statuses.count(BrokerStatus.ENQUEUED) == 1
    assert set(statuses) <= {BrokerStatus.ENQUEUED, BrokerStatus.REPLAYED, BrokerStatus.BUSY}
    assert broker.enqueue(policy, request, intent_sha256=_INTENT) is BrokerStatus.REPLAYED
    next_work = _request(broker_engine, "request-b")
    assert broker.enqueue(policy, next_work, intent_sha256=_INTENT) is Reason.BACKPRESSURE


@pytest.mark.parametrize("notify_uncertainty", [False, True])
def test_unknown_drain_blocks_new_work_and_expired_fence_cannot_release(
    broker_engine: Engine,
    notify_uncertainty: bool,
) -> None:
    host = f"{_HOST}-uncertain-{notify_uncertainty}"
    broker = SqlLocalModelAdmissionBroker(broker_engine, host_id=host, window_ms=_WINDOW)
    policy = _policy(slots=2)
    first = _request(broker_engine, "uncertain")
    assert broker.enqueue(policy, first, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    lease = _admit(broker, policy, first.request_id)
    second = _request(broker_engine, "waiting")
    assert broker.enqueue(policy, second, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    if notify_uncertainty:
        assert broker.settle(lease, confirmed_drained=False) is Reason.DRAIN_UNCERTAIN
        assert _reserve(broker, policy, second.request_id).status is Reason.DRAIN_UNCERTAIN

    with broker_engine.begin() as connection:
        now = _now_ms(connection)
        connection.execute(
            update(_REQUESTS)
            .where(_REQUESTS.c.host_id == host, _REQUESTS.c.request_id == lease.request_id)
            .values(queued_at_ms=now - 11, granted_at_ms=now - 10, expires_at_ms=now - 1)
        )
    assert (
        broker.settle(replace(lease, expires_at_ms=now - 1), confirmed_drained=True)
        is BrokerStatus.FENCE_LOST
    )
    assert _reserve(broker, policy, second.request_id).status is Reason.DRAIN_UNCERTAIN


def test_cross_window_lease_charge_survives_confirmed_drain(broker_engine: Engine) -> None:
    host = f"{_HOST}-rollover"
    broker = SqlLocalModelAdmissionBroker(broker_engine, host_id=host, window_ms=_WINDOW)
    policy = _policy(slots=2, compute=40, attempts=4)
    older = _request(broker_engine, "older")
    assert broker.enqueue(policy, older, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    older_lease = _admit(broker, policy, older.request_id)
    with broker_engine.begin() as connection:
        now = _now_ms(connection)
        floor = now - now % _WINDOW
        connection.execute(
            update(_REQUESTS)
            .where(_REQUESTS.c.host_id == host, _REQUESTS.c.request_id == older.request_id)
            .values(queued_at_ms=floor - 2, granted_at_ms=floor - 1)
        )
    current = _request(broker_engine, "current", consumer="embedding")
    assert broker.enqueue(policy, current, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    current_lease = _admit(broker, policy, current.request_id)
    assert broker.settle(older_lease, confirmed_drained=True) is BrokerStatus.DRAINED
    assert broker.settle(current_lease, confirmed_drained=True) is BrokerStatus.DRAINED
    waiting = _request(broker_engine, "waiting")
    assert broker.enqueue(policy, waiting, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert _reserve(broker, policy, waiting.request_id).status is Reason.NO_ELIGIBLE_REQUEST
    changed_window = SqlLocalModelAdmissionBroker(
        broker_engine, host_id=host, window_ms=_WINDOW // 2
    )
    assert _reserve(changed_window, policy, waiting.request_id).status is Reason.POLICY_CHANGED

    # Move both completed charges to the closed window in the fixture only.
    with broker_engine.begin() as connection:
        connection.execute(
            update(_REQUESTS)
            .where(
                _REQUESTS.c.host_id == host,
                _REQUESTS.c.request_id.in_((older.request_id, current.request_id)),
            )
            .values(queued_at_ms=floor - 3, granted_at_ms=floor - 2, drained_at_ms=floor - 1)
        )
    assert _admit(broker, policy, waiting.request_id).request_id == waiting.request_id


def test_conflicting_policy_for_same_host_cannot_change_cap(broker_engine: Engine) -> None:
    broker = SqlLocalModelAdmissionBroker(
        broker_engine, host_id=f"{_HOST}-policy", window_ms=_WINDOW
    )
    policy = _policy(compute=20)
    request = _request(broker_engine, "pending")
    assert broker.enqueue(policy, request, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert (
        _reserve(broker, _policy(compute=100), request.request_id).status is Reason.POLICY_CHANGED
    )
    changed_revision = replace(policy, revision="policy-2")
    assert _reserve(broker, changed_revision, request.request_id).status is Reason.POLICY_CHANGED
    reordered = replace(policy, consumers=policy.consumers[::-1])
    assert _admit(broker, reordered, request.request_id).request_id == request.request_id


def test_verified_drain_before_expiry_can_clear_uncertainty(broker_engine: Engine) -> None:
    broker = SqlLocalModelAdmissionBroker(
        broker_engine, host_id=f"{_HOST}-confirmed", window_ms=_WINDOW
    )
    policy = _policy(slots=2, compute=40, attempts=4)
    first = _request(broker_engine, "first")
    waiting = _request(broker_engine, "waiting")
    assert broker.enqueue(policy, first, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    lease = _admit(broker, policy, first.request_id)
    assert broker.enqueue(policy, waiting, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert broker.settle(lease, confirmed_drained=False) is Reason.DRAIN_UNCERTAIN
    assert _reserve(broker, policy, waiting.request_id).status is Reason.DRAIN_UNCERTAIN
    assert broker.settle(lease, confirmed_drained=True) is BrokerStatus.DRAINED
    assert _admit(broker, policy, waiting.request_id).request_id == waiting.request_id


def _recovery_case(
    engine: Engine,
    suffix: str,
    verify: VerifyDrainRecovery | None,
    *,
    runtime: str | None = _RUNTIME,
    uncertain: bool = True,
) -> tuple[SqlLocalModelAdmissionBroker, AdmissionPolicy, AdmissionLease]:
    broker = SqlLocalModelAdmissionBroker(
        engine, host_id=f"{_HOST}-recovery-{suffix}", window_ms=_WINDOW, verify_recovery=verify
    )
    policy = _policy(slots=2, compute=40, attempts=4)
    first = _request(engine, "original")
    waiting = _request(engine, "waiting", consumer="embedding")
    assert broker.enqueue(policy, first, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    lease = _reserve(broker, policy, first.request_id, runtime_incarnation_sha256=runtime).lease
    assert lease is not None
    assert broker.enqueue(policy, waiting, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    if uncertain:
        assert broker.settle(lease, confirmed_drained=False) is Reason.DRAIN_UNCERTAIN
    return broker, policy, lease


def _proof(target: DrainRecoveryTarget, recovery_id: str) -> VerifiedDrainRecovery:
    return VerifiedDrainRecovery(
        target,
        recovery_id,
        "operator-fixture",
        _EVIDENCE,
        RuntimeDrainKind.FENCED_ABSENCE,
        monotonic(),
    )


def _broker_row(engine: Engine, lease: AdmissionLease) -> RowMapping:
    with engine.connect() as connection:
        return (
            connection.execute(
                select(_REQUESTS).where(
                    _REQUESTS.c.host_id == lease.host_id,
                    _REQUESTS.c.request_id == lease.request_id,
                )
            )
            .mappings()
            .one()
        )


def _expire_lease(
    engine: Engine, lease: AdmissionLease, *, crossing_window: bool
) -> AdmissionLease:
    with engine.begin() as connection:
        now = _now_ms(connection)
        prior = now - now % _WINDOW if crossing_window else now
        connection.execute(
            update(_REQUESTS)
            .where(_REQUESTS.c.host_id == lease.host_id, _REQUESTS.c.request_id == lease.request_id)
            .values(queued_at_ms=prior - 11, granted_at_ms=prior - 10, expires_at_ms=prior - 1)
        )
    return replace(lease, expires_at_ms=prior - 1)


@pytest.mark.parametrize("expired", [False, True])
def test_authorized_recovery_holds_proof_through_cas_and_cannot_publish(
    broker_engine: Engine,
    expired: bool,
) -> None:
    verified: list[DrainRecoveryTarget] = []

    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        assert monotonic() < deadline
        # External verification is outside any transaction holding the host lock.
        with broker_engine.begin() as connection:
            assert (
                connection.scalar(
                    select(func.pg_try_advisory_xact_lock(_lock_key(target.lease.host_id)))
                )
                is True
            )
        assert target.intent_sha256 == _INTENT and target.runtime_incarnation_sha256 == _RUNTIME
        verified.append(target)
        yield _proof(target, recovery_id)
        assert _broker_row(broker_engine, target.lease)["recovery_id"] == recovery_id

    broker, policy, lease = _recovery_case(
        broker_engine,
        f"valid-{expired}",
        verify,
        uncertain=not expired,
    )
    if expired:
        lease = _expire_lease(broker_engine, lease, crossing_window=True)
    assert _reserve(broker, policy, "waiting").status is Reason.DRAIN_UNCERTAIN
    assert (
        broker.recover_uncertain(
            lease,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERED
    )
    original = _broker_row(broker_engine, lease)
    assert original["state"] == "drained" and not original["publication_completed"]
    assert original["recovery_operator_id"] == "operator-fixture"
    assert original["recovery_evidence_sha256"] == _EVIDENCE
    assert original["recovery_kind"] == RuntimeDrainKind.FENCED_ABSENCE
    assert original["compute_ms"] == 20 and original["max_attempts"] == 2

    assert (
        broker.recover_uncertain(
            lease,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERY_REPLAYED
    )
    assert len(verified) == 2  # Replays still need a current operator and proof.
    assert _broker_row(broker_engine, lease) == original
    assert broker.settle(lease, confirmed_drained=True) is BrokerStatus.FENCE_LOST
    assert (
        broker.settle_completed(
            lease,
            intent_sha256=_INTENT,
            publish=lambda _: pytest.fail("recovered fence published"),
        )
        is BrokerStatus.NOT_PUBLISHED
    )
    assert _reserve(broker, policy, "original").status is BrokerStatus.WAIT_TURN
    _admit(broker, policy, "waiting")
    next_work = _request(broker_engine, "next")
    assert broker.enqueue(policy, next_work, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    assert _reserve(broker, policy, "next").status is Reason.NO_ELIGIBLE_REQUEST


def test_recovery_rejects_live_bound_and_held_unbound_leases(broker_engine: Engine) -> None:
    calls: list[DrainRecoveryTarget] = []

    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        calls.append(target)
        yield _proof(target, recovery_id)

    live, _, active = _recovery_case(broker_engine, "live", verify, uncertain=False)
    assert (
        live.recover_uncertain(
            active,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERY_NOT_REQUIRED
    )
    assert live.settle(active, confirmed_drained=True) is BrokerStatus.DRAINED
    assert (
        live.recover_uncertain(
            active,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERY_NOT_REQUIRED
    )

    unbound, policy, held = _recovery_case(broker_engine, "unbound", verify, runtime=None)
    assert (
        unbound.recover_uncertain(
            held,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERY_UNVERIFIED
    )
    assert _reserve(unbound, policy, "waiting").status is Reason.DRAIN_UNCERTAIN
    absent, policy, held = _recovery_case(broker_engine, "no-verifier", None)
    assert (
        absent.recover_uncertain(
            held,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERY_UNVERIFIED
    )
    assert _reserve(absent, policy, "waiting").status is Reason.DRAIN_UNCERTAIN
    assert calls == []


@pytest.mark.parametrize(
    "fault",
    [
        "unauthorized",
        "stale",
        "wrong-intent",
        "wrong-runtime",
        "wrong-fence",
        "invalid-audit",
        "late",
    ],
)
def test_recovery_requires_current_proof_for_exact_original_lease(
    broker_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery | None]:
        proof = _proof(target, recovery_id)
        invalid_targets = {
            "wrong-intent": replace(target, intent_sha256="0" * 64),
            "wrong-runtime": replace(target, runtime_incarnation_sha256="0" * 64),
            "wrong-fence": replace(target, lease=replace(target.lease, fence="0" * 32)),
        }
        if fault in invalid_targets:
            proof = replace(proof, target=invalid_targets[fault])
        if fault == "stale":
            proof = replace(proof, verified_at=proof.verified_at - 1)
        if fault == "invalid-audit":
            proof = replace(proof, operator_id="", evidence_sha256="invalid")
        if fault == "late":
            monkeypatch.setattr(local_model_admission, "monotonic", lambda: deadline)
        yield None if fault == "unauthorized" else proof

    broker, policy, lease = _recovery_case(broker_engine, fault, verify)
    expected = Reason.DEADLINE if fault == "late" else BrokerStatus.RECOVERY_UNVERIFIED
    assert (
        broker.recover_uncertain(
            lease,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is expected
    )
    assert _broker_row(broker_engine, lease)["recovery_id"] is None
    assert _reserve(broker, policy, "waiting").status is Reason.DRAIN_UNCERTAIN


def test_recovery_deadline_after_write_rolls_back(
    broker_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(local_model_admission, "monotonic", lambda: clock[0])

    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        yield replace(_proof(target, recovery_id), verified_at=clock[0])

    def expire_after_update(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if statement.startswith("UPDATE") and "recovery_evidence_sha256=" in statement:
            clock[0] = 110.0

    broker, policy, lease = _recovery_case(broker_engine, "commit-expired", verify)
    event.listen(broker_engine, "after_cursor_execute", expire_after_update)
    try:
        assert (
            broker.recover_uncertain(
                lease,
                recovery_id="proof-1",
                deadline=110.0,
            )
            is Reason.DEADLINE
        )
    finally:
        event.remove(broker_engine, "after_cursor_execute", expire_after_update)
    assert clock[0] == 110.0
    assert _broker_row(broker_engine, lease)["recovery_id"] is None
    assert _reserve(broker, policy, "waiting").status is Reason.DRAIN_UNCERTAIN


def test_recovery_row_contention_does_not_hold_the_host_lock(broker_engine: Engine) -> None:
    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        yield _proof(target, recovery_id)

    broker, policy, lease = _recovery_case(broker_engine, "row-contention", verify)
    with ThreadPoolExecutor(max_workers=1) as executor, broker_engine.begin() as blocker:
        blocker.execute(
            select(_REQUESTS.c.request_id)
            .where(
                _REQUESTS.c.host_id == lease.host_id,
                _REQUESTS.c.request_id == lease.request_id,
            )
            .with_for_update()
        ).scalar_one()
        recovering = executor.submit(
            broker.recover_uncertain,
            lease,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        assert recovering.result(timeout=3) is BrokerStatus.BUSY
        # The external row remains locked, but the host must not stay busy.
        assert _reserve(broker, policy, "waiting").status is Reason.DRAIN_UNCERTAIN
        assert _broker_row(broker_engine, lease)["recovery_id"] is None
    with broker_engine.connect() as connection:
        assert connection.exec_driver_sql("SHOW statement_timeout").scalar_one() == "0"
        assert connection.exec_driver_sql("SHOW lock_timeout").scalar_one() == "0"
    assert (
        broker.recover_uncertain(
            lease,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERED
    )


@pytest.mark.parametrize("phase", ["target", "write"])
def test_recovery_rejects_unexpected_transaction_isolation(
    broker_engine: Engine, phase: str
) -> None:
    verifying = False
    observed: list[str] = []

    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        nonlocal verifying
        assert phase == "write"
        verifying = True
        try:
            yield _proof(target, recovery_id)
        finally:
            verifying = False

    def change_isolation(connection: Connection) -> None:
        if (phase == "write") == verifying:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            observed.append(connection.exec_driver_sql("SHOW transaction_isolation").scalar_one())

    broker, policy, lease = _recovery_case(broker_engine, f"isolation-{phase}", verify)
    event.listen(broker_engine, "begin", change_isolation)
    try:
        assert (
            broker.recover_uncertain(
                lease,
                recovery_id="proof-1",
                deadline=monotonic() + 10,
            )
            is Reason.INVALID_SNAPSHOT
        )
    finally:
        event.remove(broker_engine, "begin", change_isolation)
    assert observed == ["repeatable read"]
    assert _broker_row(broker_engine, lease)["recovery_id"] is None
    assert _reserve(broker, policy, "waiting").status is Reason.DRAIN_UNCERTAIN


def test_recovery_bounds_postgresql_statement_wait_to_deadline(broker_engine: Engine) -> None:
    cancelled: list[str] = []

    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        yield _proof(target, recovery_id)

    def delay_target_query(
        connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if (
            not statement.startswith("SELECT")
            or "FROM knowledge.local_model_admission_requests" not in statement
        ):
            return
        try:
            connection.execute(select(func.pg_sleep(5)))
        except DBAPIError as error:
            assert getattr(error.orig, "sqlstate", None) == "57014"
            cancelled.append("target")
            raise

    broker, policy, lease = _recovery_case(broker_engine, "statement-timeout", verify)
    event.listen(broker_engine, "before_cursor_execute", delay_target_query)
    try:
        assert (
            broker.recover_uncertain(lease, recovery_id="proof-1", deadline=monotonic() + 1)
            is Reason.DEADLINE
        )
    finally:
        event.remove(broker_engine, "before_cursor_execute", delay_target_query)
    assert cancelled == ["target"]
    assert _broker_row(broker_engine, lease)["recovery_id"] is None
    assert _reserve(broker, policy, "waiting").status is Reason.DRAIN_UNCERTAIN


def test_recovery_operation_cannot_release_another_request(broker_engine: Engine) -> None:
    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        yield _proof(target, recovery_id)

    broker, policy, original = _recovery_case(broker_engine, "operation-scope", verify)
    assert (
        broker.recover_uncertain(
            original,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERED
    )
    second = _reserve(broker, policy, "waiting", runtime_incarnation_sha256=_RUNTIME).lease
    assert second is not None
    assert broker.settle(second, confirmed_drained=False) is Reason.DRAIN_UNCERTAIN
    assert (
        broker.recover_uncertain(
            second,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.CONFLICT
    )
    assert _broker_row(broker_engine, second)["recovery_id"] is None


def test_recovery_cas_loses_to_a_concurrently_settled_lease(broker_engine: Engine) -> None:
    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        assert broker.settle(target.lease, confirmed_drained=True) is BrokerStatus.DRAINED
        yield _proof(target, recovery_id)

    broker, _, lease = _recovery_case(broker_engine, "settled-first", verify)
    assert (
        broker.recover_uncertain(
            lease,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.RECOVERY_NOT_REQUIRED
    )
    assert _broker_row(broker_engine, lease)["recovery_id"] is None


def test_competing_recoveries_do_not_overwrite_audit(broker_engine: Engine) -> None:
    verifying = Barrier(2)

    @contextmanager
    def verify(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        if recovery_id != "conflict":
            verifying.wait(timeout=5)
        yield _proof(target, recovery_id)

    broker, _, lease = _recovery_case(broker_engine, "competing", verify)

    def recover() -> BrokerStatus | Reason:
        return broker.recover_uncertain(
            lease,
            recovery_id="proof-1",
            deadline=monotonic() + 10,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(recover)
        second = pool.submit(recover)
        outcomes = (first.result(timeout=8), second.result(timeout=8))
    assert outcomes.count(BrokerStatus.RECOVERED) == 1
    assert set(outcomes) <= {
        BrokerStatus.RECOVERED,
        BrokerStatus.RECOVERY_REPLAYED,
        BrokerStatus.BUSY,
    }
    original = _broker_row(broker_engine, lease)
    assert (
        broker.recover_uncertain(
            lease,
            recovery_id="conflict",
            deadline=monotonic() + 10,
        )
        is BrokerStatus.CONFLICT
    )
    assert _broker_row(broker_engine, lease) == original
