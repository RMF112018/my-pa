"""Private PostgreSQL proof of persisted owner authority and advisory role seals."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import cast
from urllib.parse import urlsplit
from urllib.request import OpenerDirector, Request

import pytest
from sqlalchemy import Connection, Engine, func, insert, select, update
from sqlalchemy.exc import DBAPIError

from my_pa.application.constraint_semantic_signals import ConstraintReviewSeed
from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    SealedReviewResult,
    execute_local_review,
)
from my_pa.bootstrap.constraint_local_model import (
    ConstraintHostAdmission,
    ConstraintPairGrant,
    ConstraintReviewProfile,
    _canonical,
    _source_pair,
    constraint_review_receipt_digest,
    persisted_constraint_review_owner,
    stock_constraint_review_resolver,
)
from my_pa.contracts.local_model import RoutedModelProvenance, RoutedOutputContract
from my_pa.domain.common.classification import Classification
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    Capacity,
    ConsumerLimit,
    HostState,
    Lane,
)
from my_pa.domain.modeling.local_model_evidence import EvidenceCitation
from my_pa.domain.modeling.local_model_policy import RoutePolicy, Task
from my_pa.domain.modeling.local_model_reconciliation import Disposition, Verdict
from my_pa.infrastructure.local_model.ollama_stock import StockOllamaTransport
from my_pa.infrastructure.persistence.constraint_local_model_owner import (
    _GRANTS,
    _LOCAL_PURPOSE,
    _OWNER_SCHEMA,
    _SEALS,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    _RECEIPTS,
    DomainResultReference,
    ExecutionReceiptError,
    ReceiptRejection,
)
from my_pa.infrastructure.persistence.principal_scope import capture_context, partition_criterion
from tests.contract.test_local_model_execution import _policy
from tests.database.local_model_constraint_fixtures import _CONSTRAINTS, _seed
from tests.database.local_model_constraint_fixtures import composition_engine as composition_engine
from tests.database.test_local_model_admission_broker import _WINDOW
from tests.database.test_local_model_admission_broker import broker_engine as broker_engine
from tests.unit.test_local_model_ollama_stock import _ORIGIN, _Response
from tests.unit.test_local_model_typed_adapter import _response

pytestmark = pytest.mark.database


@pytest.fixture(scope="module")
def owner_engine(composition_engine: Engine) -> Engine:
    with composition_engine.begin() as connection:
        _OWNER_SCHEMA.create_all(connection)
    return composition_engine


def _allow_exact_pair(connection: Connection, label: str) -> ConstraintPairGrant:
    approval = _seed(connection, label)
    seed = approval.binding.seed
    now = datetime.now(UTC)
    expires = now + timedelta(hours=1)
    # Direct inserts here represent already issued approvals on the isolated fixture.
    # The application store intentionally offers no routine that can issue one.
    connection.execute(
        insert(_GRANTS).values(
            principal_id=seed.principal_id,
            project_id=seed.project_id,
            message_id=seed.message_id,
            constraint_id=seed.constraint_id,
            scan_digest=seed.scan_digest,
            purpose=_LOCAL_PURPOSE,
            grant_revision="owner-r1",
            message_unit=asdict(approval.binding.message),
            constraint_unit=asdict(approval.binding.constraint),
            message_classification=Classification.SYNTHETIC_TEST.value,
            constraint_classification=Classification.SYNTHETIC_TEST.value,
            message_entitlement_sha256="a" * 64,
            constraint_entitlement_sha256="b" * 64,
            valid_from=now - timedelta(minutes=3),
            expires_at=expires,
            message_entitlement_expires_at=expires,
            constraint_entitlement_expires_at=expires,
        )
    )
    return approval


@pytest.mark.parametrize(
    "withdrawal",
    [
        "message_entitlement_revoked_at",
        "constraint_entitlement_revoked_at",
        "message_entitlement_expires_at",
        "expires_at",
    ],
)
def test_owner_scope_requires_current_exact_pair_and_both_permits(
    owner_engine: Engine, withdrawal: str
) -> None:
    tag = withdrawal.replace("_", "")
    with owner_engine.begin() as connection:
        approval = _allow_exact_pair(connection, "allow-" + tag)
        other = _allow_exact_pair(connection, "other-" + tag)
        no_approval = _seed(connection, "ungranted-" + tag)
        bare_owner = persisted_constraint_review_owner(no_approval.principal)
        assert bare_owner.read_grant(connection, no_approval.binding.seed) is None
        assert _source_pair(connection, no_approval.binding.seed, bare_owner) is None
        seed = approval.binding.seed
        owner = persisted_constraint_review_owner(approval.principal)
        foreign = persisted_constraint_review_owner(other.principal)

        initial = owner.read_grant(connection, seed)
        assert initial is not None
        assert initial.binding == approval.binding and initial.principal == approval.principal
        assert _source_pair(connection, seed, owner) is not None
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'Pacific/Auckland'")
        assert owner.read_grant(connection, seed) == initial
        assert (
            owner.read_grant(connection, replace(seed, project_id=other.binding.seed.project_id))
            is None
        )
        assert foreign.read_grant(connection, seed) is None
        assert owner.read_grant(connection, replace(seed, scan_digest="d" * 64)) is None

        # A still-current processing grant cannot substitute for changed exact
        # source bytes; the standard consumer must revalidate both authorities.
        constraint = _CONSTRAINTS.c
        connection.execute(
            update(_CONSTRAINTS)
            .where(constraint.constraint_id == seed.constraint_id)
            .values(version=5)
        )
        assert owner.read_grant(connection, seed) == initial
        assert _source_pair(connection, seed, owner) is None

        connection.execute(
            update(_GRANTS)
            .where(_GRANTS.c.message_id == seed.message_id)
            .values({withdrawal: datetime.now(UTC) - timedelta(seconds=1)})
        )
        assert owner.read_grant(connection, seed) is None
        assert foreign.read_grant(connection, other.binding.seed) is not None


class _LocalFixtureStock:
    def __init__(self, policy: RoutePolicy) -> None:
        self.policy = policy
        self.tags: list[str] = []

    def open(self, request: Request, *, timeout: float) -> _Response:
        assert timeout > 0
        path = urlsplit(request.full_url).path
        if path == "/api/version":
            reply: dict[str, object] = {"version": "0.24.0"}
        elif path == "/api/status":
            reply = {"cloud": {"disabled": True}}
        elif path == "/api/tags":
            reply = {
                "models": [
                    {
                        "name": model.tag,
                        "model": model.tag,
                        "digest": model.digest,
                        "details": {"quantization_level": model.quantization},
                    }
                    for model in self.policy.allowed_models.values()
                ]
            }
        else:
            assert path == "/api/chat" and request.data is not None
            wire = json.loads(request.data)
            self.tags.append(wire["model"])
            return _Response(_response(wire["model"], '{"affirmed":true}'))
        return _Response(json.dumps(reply).encode())


@pytest.mark.parametrize("reject_receipt", [False, True])
def test_stock_owner_role_seals_and_broker_receipt_are_atomic(
    owner_engine: Engine, reject_receipt: bool
) -> None:
    marker = "rollback" if reject_receipt else "durable"
    with owner_engine.begin() as connection:
        approval = _allow_exact_pair(connection, marker)
    seed = approval.binding.seed
    principal = approval.principal
    owner = persisted_constraint_review_owner(principal)
    configured = owner

    if reject_receipt:

        def wrong_reference(
            connection: Connection, requested: ConstraintReviewSeed, result: SealedReviewResult
        ) -> DomainResultReference:
            reference = owner.write(connection, requested, result)
            return DomainResultReference(reference.result_id, "0" * 64)

        configured = replace(owner, write=wrong_reference)

    policy = _policy()
    task = policy.profiles[Task.SUBSTANTIVE_JUDGMENT]
    http = _LocalFixtureStock(policy)
    transport = StockOllamaTransport(origin=_ORIGIN, opener=cast(OpenerDirector, http))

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
    resolve = stock_constraint_review_resolver(
        owner_engine,
        transport,
        owner=configured,
        profile=ConstraintReviewProfile(
            policy,
            task.key,
            output,
            ("p-v1", "Judge using the authorized synthetic evidence."),
            ("r-v1", "Review independently using the authorized synthetic evidence."),
            "normal-v1",
            "chunk-v1",
            "router-v1",
            decode,
        ),
        admission_policy=AdmissionPolicy(
            "stock-owner-store",
            budget,
            Capacity(0, 0, 0, 0),
            2,
            (ConsumerLimit("constraint", Lane.BACKGROUND, budget),),
        ),
        consumer_id="constraint",
        read_host=lambda _request, _deadline: ConstraintHostAdmission(
            "f" * 64, HostState.READY, 4096, 0
        ),
        host_id="stock-owner-store-" + marker,
        window_ms=_WINDOW,
        timeout_s=3.0,
    )
    plan = resolve(seed, monotonic() + 20)
    assert plan is not None
    result = execute_local_review(plan.request, plan.policy, plan.effects)
    context = capture_context(principal.principal_id)
    with owner_engine.begin() as connection:
        seals = (
            connection.execute(select(_SEALS).where(partition_criterion(_SEALS, context)))
            .mappings()
            .all()
        )
        receipts = (
            connection.execute(select(_RECEIPTS).where(partition_criterion(_RECEIPTS, context)))
            .mappings()
            .all()
        )
    if reject_receipt:
        assert result.disposition is Disposition.UNAVAILABLE
        assert http.tags
        assert not seals and not receipts
        return

    assert result.disposition is Disposition.AGREEMENT
    assert http.tags == [task.primary, task.independent]
    assert len(seals) == len(receipts) == 2
    assert {row["role"] for row in seals} == {"primary", "independent"}
    assert all(
        b'"stock_observed"' in row["seal"] and b'"quote"' not in row["seal"] for row in seals
    )
    ref = DomainResultReference(
        receipts[0]["domain_result_id"], receipts[0]["domain_result_sha256"]
    )
    with owner_engine.begin() as connection:
        sealed = owner.read(connection, seed, ref)
        assert sealed is not None
        assert owner.write(connection, seed, sealed) == ref
        legacy = replace(sealed, provenance=RoutedModelProvenance.UNSPECIFIED)
        old_fields = asdict(legacy)
        del old_fields["provenance"]
        assert (
            constraint_review_receipt_digest(legacy)
            == hashlib.sha256(_canonical(old_fields)).hexdigest()
        )
        conflict = replace(sealed, attempt=replace(sealed.attempt, model_digest="0" * 64))
        with pytest.raises(ExecutionReceiptError) as error:
            owner.write(connection, seed, conflict)
        assert error.value.reason is ReceiptRejection.DOMAIN_REFERENCE_INVALID
        assert owner.read(connection, seed, ref) == sealed

    repeated = resolve(seed, monotonic() + 20)
    assert repeated is not None
    assert execute_local_review(repeated.request, repeated.policy, repeated.effects) == result
    assert len(http.tags) == 2

    with owner_engine.begin() as connection:
        # Even when the opaque bytes and stored digest agree, extra untyped
        # fields may not cross the owner adapter's boundary.
        altered = asdict(sealed)
        altered["untyped_source_text"] = "synthetic excerpt"
        tampered = _canonical(altered)
        altered_ref = DomainResultReference(ref.result_id, hashlib.sha256(tampered).hexdigest())
        connection.execute(
            update(_SEALS)
            .where(
                partition_criterion(_SEALS, context),
                _SEALS.c.result_key == sealed.result_key,
            )
            .values(seal=tampered, seal_sha256=altered_ref.content_sha256)
        )
        assert owner.read(connection, seed, altered_ref) is None

        connection.execute(
            update(_GRANTS)
            .where(_GRANTS.c.message_id == seed.message_id)
            .values(constraint_entitlement_revoked_at=func.statement_timestamp())
        )
        assert owner.read(connection, seed, ref) is None
    assert resolve(seed, monotonic() + 20) is None


def test_dormant_owner_binding_requires_authenticated_principal() -> None:
    principal = Principal("prn_OwnerFixture", PrincipalKind.OPERATOR)
    with pytest.raises(ValueError, match="authenticated_owner"):
        persisted_constraint_review_owner(principal)


def test_current_processing_grant_is_locked_until_owner_transaction_finishes(
    owner_engine: Engine,
) -> None:
    with owner_engine.begin() as connection:
        approval = _allow_exact_pair(connection, "lock")
    seed = approval.binding.seed
    owner = persisted_constraint_review_owner(approval.principal)
    grant_row = _GRANTS.c.message_id == seed.message_id
    with owner_engine.begin() as connection:
        assert owner.read_grant(connection, seed) is not None
        with pytest.raises(DBAPIError) as blocked, owner_engine.begin() as concurrent:
            concurrent.execute(select(_GRANTS).where(grant_row).with_for_update(nowait=True))
        assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"

    with owner_engine.begin() as connection:
        connection.execute(
            update(_GRANTS)
            .where(grant_row)
            .values(message_entitlement_revoked_at=func.statement_timestamp())
        )
        assert owner.read_grant(connection, seed) is None
