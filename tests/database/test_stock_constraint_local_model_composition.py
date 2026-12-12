"""Exercise stock constraint admission and owner receipts on private PostgreSQL."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from time import monotonic
from typing import cast
from urllib.parse import urlsplit
from urllib.request import OpenerDirector, Request

import pytest
from sqlalchemy import Connection, Engine, event, func, insert, select, update
from sqlalchemy.pool import QueuePool

from my_pa.application.constraint_semantic_signals import ConstraintReviewPlan, ConstraintReviewSeed
from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    SealedReviewResult,
    execute_local_review,
)
from my_pa.bootstrap.constraint_local_model import (
    ConstraintHostAdmission,
    ConstraintPairGrant,
    ConstraintReviewOwner,
    ConstraintReviewProfile,
    constraint_review_receipt_digest,
    stock_constraint_review_resolver,
)
from my_pa.contracts.local_model import RoutedModelProvenance, RoutedOutputContract
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    Capacity,
    ConsumerLimit,
    HostState,
    Lane,
)
from my_pa.domain.modeling.local_model_evidence import EvidenceCitation
from my_pa.domain.modeling.local_model_policy import Task
from my_pa.domain.modeling.local_model_reconciliation import Disposition, Verdict
from my_pa.infrastructure.local_model.ollama_stock import StockOllamaTransport
from my_pa.infrastructure.persistence.local_model_admission import _lock_key
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    _RECEIPTS,
    DomainResultReference,
)
from tests.contract.test_local_model_execution import _policy
from tests.database.local_model_constraint_fixtures import (
    _CONSTRAINTS,
    _GRANTS,
    _MESSAGES,
    _SEALS,
    _seed,
)
from tests.database.local_model_constraint_fixtures import (
    broker_engine as broker_engine,
)
from tests.database.local_model_constraint_fixtures import (
    composition_engine as composition_engine,
)
from tests.database.test_local_model_admission_broker import _WINDOW
from tests.unit.test_local_model_ollama_stock import _ORIGIN, _Response
from tests.unit.test_local_model_typed_adapter import _response

pytestmark = pytest.mark.database


@pytest.mark.parametrize(
    "scenario",
    [
        "reusable",
        "revoked-at-release",
        "owner-write-mismatch",
        "no-processing-grant",
        "wrong-owner-principal",
        "unauthenticated-owner-principal",
    ],
)
def test_stock_constraint_review_owner_scope_and_atomic_reuse(
    composition_engine: Engine, scenario: str
) -> None:
    engine = composition_engine
    with engine.begin() as connection:
        approval = _seed(connection, "stock-" + scenario)
    seed = approval.binding.seed
    if scenario == "wrong-owner-principal":
        approval = replace(
            approval,
            principal=Principal("prn_OtherOwner", PrincipalKind.OPERATOR, authenticated=True),
        )
    elif scenario == "unauthenticated-owner-principal":
        approval = replace(approval, principal=replace(approval.principal, authenticated=False))
    host_id = "stock-constraint-" + scenario
    policy = _policy()
    task = policy.profiles[Task.SUBSTANTIVE_JUDGMENT]
    posts: list[tuple[str, list[dict[str, object]]]] = []
    stock_requests: list[str] = []
    sealed: dict[str, SealedReviewResult] = {}

    class StockFixture:
        def open(self, request: Request, *, timeout: float) -> _Response:
            assert timeout > 0
            assert cast(QueuePool, engine.pool).checkedout() == 0
            path = urlsplit(request.full_url).path
            stock_requests.append(path)
            if path == "/api/version":
                reply: dict[str, object] = {"version": "0.24.0"}
            elif path == "/api/status":
                reply = {"cloud": {"disabled": True}}
            elif path == "/api/tags":
                if scenario == "revoked-at-release":
                    with engine.begin() as connection:
                        connection.execute(
                            _GRANTS.delete().where(_GRANTS.c.principal == seed.principal_id)
                        )
                reply = {
                    "models": [
                        {
                            "name": model.tag,
                            "model": model.tag,
                            "digest": model.digest,
                            "details": {"quantization_level": model.quantization},
                        }
                        for model in policy.allowed_models.values()
                    ]
                }
            else:
                assert path == "/api/chat" and request.data is not None
                with engine.begin() as connection:
                    assert connection.scalar(
                        select(func.pg_try_advisory_xact_lock(_lock_key(host_id)))
                    )
                    for table, key in (
                        (_MESSAGES, _MESSAGES.c.message_id == seed.message_id),
                        (_CONSTRAINTS, _CONSTRAINTS.c.constraint_id == seed.constraint_id),
                    ):
                        assert connection.execute(
                            select(table).where(key).with_for_update(nowait=True)
                        ).one()
                wire = json.loads(request.data)
                posts.append((wire["model"], wire["messages"]))
                return _Response(_response(wire["model"], '{"affirmed":true}'))
            return _Response(json.dumps(reply).encode())

    def grant(
        connection: Connection, requested: ConstraintReviewSeed
    ) -> ConstraintPairGrant | None:
        assert requested == seed
        active = connection.scalar(
            select(_GRANTS.c.principal)
            .where(_GRANTS.c.principal == requested.principal_id)
            .with_for_update(read=True, nowait=True)
        )
        return approval if active is not None else None

    def read(
        connection: Connection, requested: ConstraintReviewSeed, reference: DomainResultReference
    ) -> SealedReviewResult | None:
        assert connection.in_transaction() and requested == seed
        digest = connection.scalar(
            select(_SEALS.c.digest).where(_SEALS.c.result_id == reference.result_id)
        )
        return sealed.get(reference.result_id) if digest == reference.content_sha256 else None

    def write(
        connection: Connection, requested: ConstraintReviewSeed, result: SealedReviewResult
    ) -> DomainResultReference:
        assert connection.in_transaction() and requested == seed
        assert result.provenance is RoutedModelProvenance.STOCK_OBSERVED
        result_id = "stock:" + result.attempt.attempt_id
        digest = constraint_review_receipt_digest(result)
        connection.execute(insert(_SEALS).values(result_id=result_id, digest=digest))
        sealed[result_id] = result
        return DomainResultReference(
            result_id, "0" * 64 if scenario == "owner-write-mismatch" else digest
        )

    def decode(source: CurrentReviewSource, result: Mapping[str, object]) -> CitedVerdict:
        assert result == {"affirmed": True}
        return CitedVerdict(
            "constraint",
            Verdict.AFFIRMED,
            (EvidenceCitation("message", source.units[0].identity, 0, 9, "Synthetic"),),
        )

    output = RoutedOutputContract(
        task.output_contract,
        task.validator,
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"affirmed": {"type": "boolean"}},
            "required": ["affirmed"],
        },
        lambda _request, result: result == {"affirmed": True},
    )
    budget = Capacity(1, 1000, 10, 4096)

    def resolver() -> Callable[[ConstraintReviewSeed, float], ConstraintReviewPlan | None]:
        return stock_constraint_review_resolver(
            engine,
            StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, StockFixture())),
            owner=ConstraintReviewOwner(grant, read, write),
            profile=ConstraintReviewProfile(
                policy,
                task.key,
                output,
                ("p-v1", "Judge independently using the current evidence."),
                ("r-v1", "Review independently using the current evidence."),
                "normal-v1",
                "chunk-v1",
                "router-v1",
                decode,
            ),
            admission_policy=AdmissionPolicy(
                "stock-constraint-budget",
                budget,
                Capacity(0, 0, 0, 0),
                2,
                (ConsumerLimit("constraint", Lane.BACKGROUND, budget),),
            ),
            consumer_id="constraint",
            read_host=lambda _request, _deadline: ConstraintHostAdmission(
                "f" * 64, HostState.READY, 4096, 0
            ),
            host_id=host_id,
            window_ms=_WINDOW,
            timeout_s=3.0,
        )

    if scenario == "no-processing-grant":
        with engine.begin() as connection:
            connection.execute(_GRANTS.delete().where(_GRANTS.c.principal == seed.principal_id))

    if scenario in {
        "no-processing-grant",
        "wrong-owner-principal",
        "unauthenticated-owner-principal",
    }:
        authority_queries: list[str] = []

        def record_sql(
            _connection: object, _cursor: object, statement: str, *_rest: object
        ) -> None:
            authority_queries.append(statement)

        event.listen(engine, "before_cursor_execute", record_sql)
        try:
            assert resolver()(seed, monotonic() + 20) is None
        finally:
            event.remove(engine, "before_cursor_execute", record_sql)
        assert len(authority_queries) == 1 and _GRANTS.name in authority_queries[0]
        assert not stock_requests and not sealed
        return

    plan = resolver()(seed, monotonic() + 20)
    assert plan is not None
    assert plan.request.router_revision.startswith("stock-observed-v1-")
    result = execute_local_review(plan.request, plan.policy, plan.effects)

    if scenario == "reusable":
        assert result.disposition is Disposition.AGREEMENT
        assert [tag for tag, _ in posts] == [task.primary, task.independent]
        primary_messages, independent_messages = posts[0][1], posts[1][1]
        assert primary_messages[0] != independent_messages[0]
        assert primary_messages[1:] == independent_messages[1:]
        assert len(sealed) == 2
        # Construct a fresh transport, broker and resolver. Both roles must be
        # served by the exact owner ledger and durable receipts, with no POST.
        replay = resolver()(seed, monotonic() + 20)
        assert replay is not None
        assert execute_local_review(replay.request, replay.policy, replay.effects) == result
        assert len(posts) == 2

        # Even a matching owner digest and receipt must not allow a stock
        # cache entry whose recovered seal omitted the provenance field.
        with engine.begin() as connection:
            for result_id, result_seal in sealed.items():
                legacy = replace(result_seal, provenance=RoutedModelProvenance.UNSPECIFIED)
                legacy_digest = constraint_review_receipt_digest(legacy)
                sealed[result_id] = legacy
                connection.execute(
                    update(_SEALS)
                    .where(_SEALS.c.result_id == result_id)
                    .values(digest=legacy_digest)
                )
                connection.execute(
                    update(_RECEIPTS)
                    .where(_RECEIPTS.c.domain_result_id == result_id)
                    .values(domain_result_sha256=legacy_digest)
                )
        missing = resolver()(seed, monotonic() + 20)
        assert missing is not None
        refused = execute_local_review(missing.request, missing.policy, missing.effects)
        assert refused.disposition is Disposition.UNAVAILABLE
        assert len(posts) == 2
    elif scenario == "revoked-at-release":
        assert result.disposition is Disposition.STALE
        assert not posts and not sealed
        assert resolver()(seed, monotonic() + 20) is None
    else:
        assert result.disposition is Disposition.UNAVAILABLE
        assert posts and sealed

    expected = 2 if scenario == "reusable" else 0
    with engine.begin() as connection:
        assert (
            connection.scalar(
                select(func.count())
                .select_from(_RECEIPTS)
                .where(_RECEIPTS.c.principal_id == seed.principal_id)
            )
            == expected
        )
        assert (
            connection.scalar(
                select(func.count()).select_from(_SEALS).where(_SEALS.c.result_id.in_(sealed))
            )
            == expected
        )
