"""Transactional receipt checks using only the broker's private PostgreSQL cluster."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from typing import Literal

import pytest
from sqlalchemy import (
    Column,
    Connection,
    Engine,
    MetaData,
    String,
    Table,
    func,
    insert,
    select,
    update,
)

from my_pa.contracts.local_model import (
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedOutputContract,
)
from my_pa.domain.modeling.local_model_admission import HostState, Reason
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import ObservedModel, Role, Task
from my_pa.infrastructure.local_model.ollama import (
    OllamaLocalModel,
    OllamaServingIdentity,
    PinnedOllamaResponse,
)
from my_pa.infrastructure.persistence.local_model_admission import (
    AdmissionLease,
    BrokerStatus,
    SqlLocalModelAdmissionBroker,
    _lock_key,
    _now_ms,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    _RECEIPTS,
    CurrentExecutionScope,
    DomainResultReference,
    ExecutionReceiptError,
    ReceiptRejection,
    find_completed_local_model_result,
    settle_local_model_result,
)
from my_pa.infrastructure.persistence.principal_scope import capture_context
from tests.database.test_local_model_admission_broker import _WINDOW, _policy, _request
from tests.database.test_local_model_admission_broker import broker_engine as broker_engine
from tests.unit.test_local_model_execution_identity import _identity
from tests.unit.test_local_model_typed_adapter import (
    _AUTH,
    _EMBEDDER,
    _JUDGE,
    _ORIGIN,
    _SCHEMA,
    _accepts,
    _config,
    _response,
)

pytestmark = pytest.mark.database
# Represents a source-domain result already owned by a consumer, not by LMO.
_DOMAIN = Table(
    "synthetic_owner_domain_results",
    MetaData(),
    Column("principal_id", String(128), primary_key=True),
    Column("result_id", String(128), primary_key=True),
    Column("digest", String(64), nullable=False),
)


@pytest.fixture(scope="module")
def receipt_engine(broker_engine: Engine) -> Engine:
    # The reused fixture verifies the private DB, PGDATA, Unix socket, and no TCP.
    with broker_engine.begin() as connection:
        _RECEIPTS.metadata.create_all(connection)
        _DOMAIN.metadata.create_all(connection)
    return broker_engine


def _scope(identity: ExecutionIdentity) -> CurrentExecutionScope:
    return CurrentExecutionScope(
        capture_context(identity.principal_id),
        identity.authorization_sha256,
        identity.request.evidence_digest,
        identity.request.profile,
        identity.role,
    )


def _reserve(
    engine: Engine,
    host: str,
    identity: ExecutionIdentity,
    attempt_id: str,
    *,
    lease_ms: int = 20_000,
    intent: str | None = None,
) -> tuple[SqlLocalModelAdmissionBroker, AdmissionLease]:
    broker = SqlLocalModelAdmissionBroker(engine, host_id=host, window_ms=_WINDOW)
    request = _request(engine, attempt_id)
    keys = derive_execution_keys(
        identity, current_authorization_sha256=identity.authorization_sha256, attempt_id=attempt_id
    )
    digest = keys.attempt_key if intent is None else intent
    assert broker.enqueue(_policy(), request, intent_sha256=digest) is BrokerStatus.ENQUEUED
    grant = broker.reserve(
        _policy(),
        request_id=attempt_id,
        intent_sha256=digest,
        state=HostState.READY,
        available_memory_bytes=400,
        lease_ms=lease_ms,
    )
    assert grant.status is Reason.ADMIT
    assert grant.lease is not None
    return broker, grant.lease


def _owns(identity: ExecutionIdentity) -> Callable[[Connection, DomainResultReference], bool]:
    def verify(connection: Connection, reference: DomainResultReference) -> bool:
        assert connection.in_transaction()
        return (
            connection.scalar(
                select(_DOMAIN.c.digest).where(
                    _DOMAIN.c.principal_id == identity.principal_id,
                    _DOMAIN.c.result_id == reference.result_id,
                )
            )
            == reference.content_sha256
        )

    return verify


def _store(
    connection: Connection, identity: ExecutionIdentity, label: str
) -> DomainResultReference:
    assert connection.in_transaction()
    ref = DomainResultReference(f"domain:{label}", "a" * 64)
    connection.execute(
        insert(_DOMAIN).values(
            principal_id=identity.principal_id, result_id=ref.result_id, digest=ref.content_sha256
        )
    )
    return ref


def _finish(
    broker: SqlLocalModelAdmissionBroker,
    lease: AdmissionLease,
    identity: ExecutionIdentity,
    writer: Callable[[Connection], DomainResultReference],
    *,
    read_current: Callable[[Connection], CurrentExecutionScope | None] | None = None,
) -> Reason | BrokerStatus:
    return settle_local_model_result(
        broker,
        lease,
        identity,
        read_current_scope=read_current if read_current is not None else lambda _: _scope(identity),
        verify_domain_result=_owns(identity),
        write_domain_result=writer,
    )


def _find(engine: Engine, identity: ExecutionIdentity) -> DomainResultReference | None:
    with engine.begin() as connection:
        return find_completed_local_model_result(
            connection,
            identity,
            attempt_id="lookup-attempt",
            read_current_scope=lambda _: _scope(identity),
            verify_domain_result=_owns(identity),
        )


def _never_write(_: Connection) -> DomainResultReference:
    pytest.fail("fenced or exact replay path must not call the domain writer")


@pytest.mark.parametrize("isolation", ["AUTOCOMMIT", "REPEATABLE READ"])
def test_completion_uses_real_short_transaction(receipt_engine: Engine, isolation: str) -> None:
    identity = replace(_identity(), payload_sha256="8" * 63 + str(len(isolation) % 10))
    host = f"isolation-{len(isolation)}"
    caller_engine = receipt_engine.execution_options(isolation_level=isolation)
    broker, lease = _reserve(caller_engine, host, identity, f"attempt-{len(isolation)}")

    def writer(connection: Connection) -> DomainResultReference:
        assert connection.get_isolation_level() == "READ COMMITTED"
        with receipt_engine.begin() as concurrent:
            assert (
                concurrent.scalar(select(func.pg_try_advisory_xact_lock(_lock_key(host)))) is False
            )
        return _store(connection, identity, host)

    assert _finish(broker, lease, identity, writer) is BrokerStatus.DRAINED
    assert _finish(broker, lease, identity, _never_write) is BrokerStatus.REPLAYED
    assert _find(receipt_engine, identity) == DomainResultReference(f"domain:{host}", "a" * 64)
    with receipt_engine.begin() as connection:
        assert connection.scalar(select(func.pg_try_advisory_xact_lock(_lock_key(host)))) is True


@pytest.mark.parametrize("failure", ["writer", "changed-scope", "changed-domain"])
def test_post_write_failure_rolls_back_both_receipt_and_drain(
    receipt_engine: Engine, failure: str
) -> None:
    identity = replace(_identity(), router_revision=f"router-{failure}")
    host = f"rollback-{failure}"
    broker, lease = _reserve(receipt_engine, host, identity, f"attempt-{failure}")
    scopes: list[Connection] = []

    def current(connection: Connection) -> CurrentExecutionScope | None:
        scopes.append(connection)
        if failure == "changed-scope" and len(scopes) > 1:
            return None
        return _scope(identity)

    def writer(connection: Connection) -> DomainResultReference:
        assert scopes == [connection]
        stored = _store(connection, identity, host)
        if failure == "writer":
            raise RuntimeError("synthetic failure after insertion")
        if failure == "changed-domain":
            return replace(stored, content_sha256="f" * 64)
        return stored

    with pytest.raises((ExecutionReceiptError, RuntimeError)):
        _finish(broker, lease, identity, writer, read_current=current)
    assert _find(receipt_engine, identity) is None
    with receipt_engine.begin() as connection:
        assert (
            connection.scalar(
                select(_DOMAIN.c.result_id).where(_DOMAIN.c.result_id == f"domain:{host}")
            )
            is None
        )
    assert (
        _finish(broker, lease, identity, lambda c: _store(c, identity, host))
        is BrokerStatus.DRAINED
    )


def test_wrong_intent_role_and_uncertain_lease_never_publish(receipt_engine: Engine) -> None:
    primary = replace(_identity(), router_revision="router-reject")
    reviewer = _identity(role=Role.INDEPENDENT)
    broker, lease = _reserve(receipt_engine, "fenced-role", primary, "attempt-correct")
    wrong_fence = replace(lease, fence="f" * 32)
    assert _finish(broker, wrong_fence, primary, _never_write) is BrokerStatus.FENCE_LOST
    assert _finish(broker, lease, reviewer, _never_write) is BrokerStatus.FENCE_LOST
    assert broker.settle(lease, confirmed_drained=False) is Reason.DRAIN_UNCERTAIN
    assert _finish(broker, lease, primary, _never_write) is BrokerStatus.FENCE_LOST
    assert _find(receipt_engine, primary) is None


def test_plain_drain_cannot_report_completed_publication_replay(receipt_engine: Engine) -> None:
    identity = replace(_identity(), router_revision="router-plain-drain")
    broker, lease = _reserve(receipt_engine, "plain-drain", identity, "attempt-plain-drain")
    assert broker.settle(lease, confirmed_drained=True) is BrokerStatus.DRAINED
    assert _finish(broker, lease, identity, _never_write) is BrokerStatus.NOT_PUBLISHED
    assert _find(receipt_engine, identity) is None


def test_expiry_during_publisher_rolls_back(receipt_engine: Engine) -> None:
    identity = replace(_identity(), router_revision="router-expiry")
    broker, lease = _reserve(receipt_engine, "expiry", identity, "attempt-expiry", lease_ms=500)

    def writer(connection: Connection) -> DomainResultReference:
        result = _store(connection, identity, "expiry")
        until_expiry = max(0, lease.expires_at_ms - _now_ms(connection))
        connection.execute(select(func.pg_sleep((until_expiry + 5) / 1000)))
        return result

    assert _finish(broker, lease, identity, writer) is BrokerStatus.FENCE_LOST
    assert _finish(broker, lease, identity, _never_write) is BrokerStatus.FENCE_LOST
    assert _find(receipt_engine, identity) is None
    with receipt_engine.begin() as connection:
        assert (
            connection.scalar(
                select(_DOMAIN.c.result_id).where(_DOMAIN.c.result_id == "domain:expiry")
            )
            is None
        )


def test_exact_reuse_checks_current_scope_and_domain_digest(receipt_engine: Engine) -> None:
    identity = replace(_identity(), router_revision="router-reuse")
    broker, lease = _reserve(receipt_engine, "reuse", identity, "attempt-reuse")
    other_owner = replace(_scope(identity), owner=capture_context("prn_OtherOwner9"))
    with pytest.raises(ExecutionReceiptError, match=ReceiptRejection.SCOPE_CHANGED.value):
        _finish(broker, lease, identity, _never_write, read_current=lambda _: other_owner)
    assert (
        _finish(broker, lease, identity, lambda c: _store(c, identity, "reuse"))
        is BrokerStatus.DRAINED
    )
    assert _find(receipt_engine, identity) == DomainResultReference("domain:reuse", "a" * 64)
    assert _find(receipt_engine, replace(identity, principal_id="prn_OtherOwner9")) is None
    assert _find(receipt_engine, replace(identity, payload_sha256="b" * 64)) is None
    assert _find(receipt_engine, _identity(role=Role.INDEPENDENT)) is None
    with receipt_engine.begin() as connection:
        for changed in (
            None,
            other_owner,
            replace(_scope(identity), evidence_sha256="c" * 64),
            replace(_scope(identity), role=Role.INDEPENDENT),
        ):

            def read_scope(
                _: Connection, scope: CurrentExecutionScope | None = changed
            ) -> CurrentExecutionScope | None:
                return scope

            with pytest.raises(ExecutionReceiptError, match=ReceiptRejection.SCOPE_CHANGED.value):
                find_completed_local_model_result(
                    connection,
                    identity,
                    attempt_id="lookup-attempt",
                    read_current_scope=read_scope,
                    verify_domain_result=_owns(identity),
                )
        connection.execute(
            update(_DOMAIN).where(_DOMAIN.c.result_id == "domain:reuse").values(digest="f" * 64)
        )
    assert _find(receipt_engine, identity) is None


def test_lookup_rechecks_current_scope_after_reference_verification(
    receipt_engine: Engine,
) -> None:
    identity = replace(_identity(), router_revision="router-lookup-race")
    broker, lease = _reserve(receipt_engine, "lookup-race", identity, "attempt-lookup-race")
    assert (
        _finish(broker, lease, identity, lambda c: _store(c, identity, "lookup-race"))
        is BrokerStatus.DRAINED
    )
    current: CurrentExecutionScope | None = _scope(identity)

    def verify(connection: Connection, reference: DomainResultReference) -> bool:
        nonlocal current
        assert _owns(identity)(connection, reference)
        current = None
        return True

    with (
        receipt_engine.begin() as connection,
        pytest.raises(ExecutionReceiptError, match=ReceiptRejection.SCOPE_CHANGED.value),
    ):
        find_completed_local_model_result(
            connection,
            identity,
            attempt_id="lookup-attempt",
            read_current_scope=lambda _: current,
            verify_domain_result=verify,
        )


def test_competing_hosts_invoke_same_logical_writer_once(receipt_engine: Engine) -> None:
    identity = replace(_identity(), router_revision="router-competition")
    first, lease_a = _reserve(receipt_engine, "race-a", identity, "attempt-race-a")
    second, lease_b = _reserve(receipt_engine, "race-b", identity, "attempt-race-b")
    entered, released = Event(), Event()

    def writer(connection: Connection) -> DomainResultReference:
        entered.set()
        assert released.wait(5)
        return _store(connection, identity, "race")

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(_finish, first, lease_a, identity, writer)
        try:
            assert entered.wait(5)
            assert _finish(second, lease_b, identity, _never_write) is BrokerStatus.BUSY
        finally:
            released.set()
        assert result.result(timeout=5) is BrokerStatus.DRAINED
    assert _finish(second, lease_b, identity, _never_write) is BrokerStatus.DRAINED
    assert _find(receipt_engine, identity) == DomainResultReference("domain:race", "a" * 64)


def _digest_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@pytest.mark.parametrize("verified", [True, False])
def test_typed_exchange_and_fenced_result_share_only_the_lease(
    receipt_engine: Engine, verified: bool
) -> None:
    host = f"routed-{int(verified)}"
    policy, route = _config(Task.SUBSTANTIVE_JUDGMENT)
    selected = policy.decide(route).selected
    assert selected is not None
    sent_messages = [
        {"role": "system", "content": "fixture"},
        {"role": "user", "content": "bound source"},
    ]
    identity = replace(
        _identity(),
        authorization_sha256=_AUTH,
        request=route,
        qualified=selected,
        observed=policy.observed[selected.model.tag],
        prompt_sha256=_digest_json(sent_messages[0]),
        schema_sha256=_digest_json(_SCHEMA),
        payload_sha256=_digest_json(sent_messages),
        router_revision=f"router-{host}",
    )
    broker, lease = _reserve(receipt_engine, host, identity, f"attempt-{host}")
    sent: list[bytes] = []

    def exchange(
        *,
        origin: str,
        endpoint: Literal["/api/chat", "/api/embed"],
        tag: str,
        expected: ObservedModel,
        deadline: float,
        response_limit: int,
        request_bytes: Callable[[OllamaServingIdentity], bytes],
    ) -> PinnedOllamaResponse:
        assert endpoint == "/api/chat" and tag == selected.model.tag and origin == _ORIGIN
        assert deadline > 10 and response_limit > 0
        with receipt_engine.begin() as other:
            # A durable lease stays active, but its reservation transaction has ended.
            assert other.scalar(select(func.pg_try_advisory_xact_lock(_lock_key(host)))) is True
        assertion = OllamaServingIdentity(origin, expected, cloud_disabled=verified)
        sent.append(request_bytes(assertion))
        return PinnedOllamaResponse(assertion, True, _response(tag))

    model = OllamaLocalModel(
        base_url=_ORIGIN,
        embed_model=_EMBEDDER.tag,
        judge_model=_JUDGE.tag,
        timeout_s=2.0,
        routed_policy=policy,
        routed_outputs={
            route.profile: RoutedOutputContract("wire-v1", "validator-v1", _SCHEMA, _accepts)
        },
        pin_model=exchange,
        clock=lambda: 10.0,
    )
    request = RoutedJudgeRequest(
        route, _AUTH, 11.0, Role.PRIMARY, "prompt-v1", "fixture", "bound source"
    )
    if not verified:
        with pytest.raises(LocalModelUnavailable, match="routed_serving_identity_mismatch"):
            model.judge_routed(request, current_authorization_sha256=_AUTH)
        assert sent == [] and _find(receipt_engine, identity) is None
        with receipt_engine.begin() as connection:
            assert (
                connection.scalar(
                    select(_DOMAIN.c.result_id).where(_DOMAIN.c.result_id == f"domain:{host}")
                )
                is None
            )
        return

    result = model.judge_routed(request, current_authorization_sha256=_AUTH)
    assert result.qualification == identity.qualified.qualification
    assert result.result.model == identity.qualified.model.tag
    assert result.result.runtime_version == identity.observed.runtime
    assert len(sent) == 1
    delivered = json.loads(sent[0])
    assert _digest_json(delivered["messages"][0]) == identity.prompt_sha256
    assert _digest_json(delivered["format"]) == identity.schema_sha256
    assert _digest_json(delivered["messages"]) == identity.payload_sha256
    assert result.result.output == {"status": "observed", "ref": "ref:bound"}

    def writer(connection: Connection) -> DomainResultReference:
        ref = DomainResultReference(f"domain:{host}", _digest_json(result.result.output))
        connection.execute(
            insert(_DOMAIN).values(
                principal_id=identity.principal_id,
                result_id=ref.result_id,
                digest=ref.content_sha256,
            )
        )
        return ref

    assert _finish(broker, lease, identity, writer) is BrokerStatus.DRAINED
    assert _finish(broker, lease, identity, _never_write) is BrokerStatus.REPLAYED
    assert _find(receipt_engine, identity) == DomainResultReference(
        f"domain:{host}", _digest_json(result.result.output)
    )
