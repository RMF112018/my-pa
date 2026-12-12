"""Fence stock dispatch and receipts using the verified private PostgreSQL fixture."""

from __future__ import annotations

import json
from dataclasses import replace
from time import monotonic
from typing import cast
from urllib.error import URLError
from urllib.request import OpenerDirector, Request

import pytest
from sqlalchemy import Connection, Engine
from sqlalchemy.pool import QueuePool

from my_pa.contracts.local_model import (
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedModelProvenance,
    RoutedOutputContract,
)
from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import Role, Task
from my_pa.infrastructure.local_model.admitted_ollama import _canonical_digest
from my_pa.infrastructure.local_model.admitted_stock_ollama import AdmittedStockOllama
from my_pa.infrastructure.local_model.ollama_stock import StockOllamaTransport
from my_pa.infrastructure.persistence.local_model_admission import (
    AdmissionLease,
    BrokerStatus,
    SqlLocalModelAdmissionBroker,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    CurrentExecutionScope,
    find_completed_local_model_result,
)
from tests.database.test_local_model_admission_broker import (
    _WINDOW,
    _broker_row,
    _policy,
    _request,
    _reserve,
)
from tests.database.test_local_model_admission_broker import broker_engine as broker_engine
from tests.database.test_local_model_execution_receipts import _owns, _scope, _store
from tests.database.test_local_model_execution_receipts import receipt_engine as receipt_engine
from tests.unit.test_local_model_execution_identity import _identity
from tests.unit.test_local_model_ollama_stock import _ORIGIN, _Response, _StockHTTP
from tests.unit.test_local_model_typed_adapter import _AUTH, _JUDGE, _SCHEMA, _accepts, _config

pytestmark = pytest.mark.database
_INCARNATION = "a" * 64


@pytest.mark.parametrize(
    ("scenario", "expected_state", "post_count"),
    [
        ("duplicate-owner", "drained", 1),
        ("preflight-revoked", "drained", 0),
        ("terminal-bad-field", "drained", 1),
        ("postflight-drift", "drained", 1),
        ("abandoned", "drained", 1),
        ("timeout", "uncertain", 1),
        ("incomplete", "uncertain", 1),
        ("revoked-after-response", "drained", 1),
    ],
)
def test_stock_dispatch_and_receipts_are_fenced(
    receipt_engine: Engine, scenario: str, expected_state: str, post_count: int
) -> None:
    policy, route = _config(Task.SUBSTANTIVE_JUDGMENT)
    wire = RoutedJudgeRequest(
        route, _AUTH, monotonic() + 12, Role.PRIMARY, "prompt-v1", "synthetic", "claim"
    )
    selected = policy.decide(route).selected
    assert selected is not None
    identity = replace(
        _identity(),
        principal_id=f"prn_Stock{scenario.replace('-', '')}",
        router_revision="stock-observed-v1-router-v1",
        request=route,
        authorization_sha256=_AUTH,
        qualified=selected,
        observed=policy.observed[_JUDGE.tag],
        prompt_sha256=_canonical_digest((wire.prompt_version, wire.system)),
        schema_sha256=_canonical_digest(_SCHEMA),
        payload_sha256=_canonical_digest(wire.user),
    )
    admission_policy = _policy()
    broker = SqlLocalModelAdmissionBroker(
        receipt_engine, host_id=f"stock-{scenario}", window_ms=_WINDOW
    )

    def reserve(attempt: str) -> AdmissionLease:
        keys = derive_execution_keys(
            identity, current_authorization_sha256=identity.authorization_sha256, attempt_id=attempt
        )
        request = _request(receipt_engine, attempt)
        assert (
            broker.enqueue(admission_policy, request, intent_sha256=keys.attempt_key)
            is BrokerStatus.ENQUEUED
        )
        grant = _reserve(
            broker,
            admission_policy,
            attempt,
            intent_sha256=keys.attempt_key,
            runtime_incarnation_sha256=_INCARNATION,
        )
        assert grant.status is Reason.ADMIT
        assert grant.lease is not None
        return grant.lease

    lease = reserve("attempt-1")
    rights = True

    def read_scope(
        connection: Connection,
        expected: ExecutionIdentity,
        bound: RoutedJudgeRequest,
    ) -> CurrentExecutionScope | None:
        assert connection.in_transaction() and expected == identity and bound == wire
        return _scope(identity) if rights else None

    class StockFixture(_StockHTTP):
        def open(self, request: Request, *, timeout: float) -> _Response:
            nonlocal rights
            assert cast(QueuePool, receipt_engine.pool).checkedout() == 0
            response = cast(_Response, super().open(request, timeout=0.5))
            assert timeout > 0
            if scenario == "preflight-revoked" and request.full_url.endswith("/api/tags"):
                rights = False
            if request.get_method() == "POST":
                if scenario == "duplicate-owner":
                    # A different adapter instance must not send or clear the first
                    # owner's active reservation. Locking one transport isn't enough.
                    with (
                        pytest.raises(LocalModelUnavailable, match="dispatch_claim_lost"),
                        invoke(other, lease),
                    ):
                        pytest.fail("same lease accepted twice")
                    assert _broker_row(receipt_engine, lease)["state"] == "reserved"
                if scenario == "revoked-after-response":
                    rights = False
                if scenario == "incomplete":
                    result = json.loads(response.getvalue())
                    result["done"] = False
                    return _Response(json.dumps(result).encode())
            return response

    def runner(http: StockFixture) -> AdmittedStockOllama:
        return AdmittedStockOllama(
            broker,
            StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, http)),
            policy=policy,
            outputs={
                route.profile: RoutedOutputContract("wire-v1", "validator-v1", _SCHEMA, _accepts)
            },
            timeout_s=4,
        )

    def invoke(adapter: AdmittedStockOllama, grant: AdmissionLease):  # noqa: ANN202
        return adapter.invoke_admitted(
            grant,
            identity,
            wire,
            attempt_id=grant.request_id,
            runtime_incarnation_sha256=_INCARNATION,
            completion_id="fixture-completion",
            read_owner_scope=read_scope,
            verify_domain_result=_owns(identity),
        )

    http = StockFixture()
    other_http = StockFixture()
    stock = runner(http)
    other = runner(other_http)
    match scenario:
        case "terminal-bad-field":
            http.chat_json = '{"status":"observed","ref":"ref:invented"}'
        case "postflight-drift":
            http.bad_metadata = "after_digest_drift"
        case "timeout":
            http.post_error = URLError(TimeoutError())

    if scenario in ("duplicate-owner", "abandoned"):
        with invoke(stock, lease) as result:
            assert result.output.provenance is RoutedModelProvenance.STOCK_OBSERVED
            if scenario == "duplicate-owner":
                assert (
                    result.settle(lambda conn: _store(conn, identity, "stock-result"))
                    is BrokerStatus.DRAINED
                )
    else:
        with pytest.raises(LocalModelUnavailable), invoke(stock, lease) as result:
            assert scenario == "revoked-after-response"
            result.settle(lambda conn: pytest.fail("revoked source reached publication"))

    row = _broker_row(receipt_engine, lease)
    assert row["state"] == expected_state
    assert row["stock_dispatch_claimed"]
    assert row["publication_completed"] == (scenario == "duplicate-owner")
    assert sum(method == "POST" for method, _, _ in http.calls) == post_count
    assert not other_http.calls

    if scenario == "duplicate-owner":
        with receipt_engine.begin() as connection:
            found = find_completed_local_model_result(
                connection,
                identity,
                attempt_id=lease.request_id,
                read_current_scope=lambda conn: read_scope(conn, identity, wire),
                verify_domain_result=_owns(identity),
            )
        assert found is not None
        again = reserve("attempt-2")
        with (
            pytest.raises(LocalModelUnavailable, match="result_reused"),
            invoke(other, again),
        ):
            pytest.fail("prior scoped result was not reused")
        assert _broker_row(receipt_engine, again)["state"] == "drained"
        assert not other_http.calls
