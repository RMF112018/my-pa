"""Real broker and receipt with a synthetic owner-controlled model exchange."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import cast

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
from sqlalchemy.pool import QueuePool

from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    LocalReviewEffects,
    LocalReviewRequest,
    ReviewExecution,
    ReviewPrompt,
    SealedReviewResult,
    execute_local_review,
    review_evidence_digest,
)
from my_pa.contracts.local_model import (
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedJudgeResult,
    RoutedOutputContract,
)
from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_evidence import EvidenceCitation
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import ObservedModel, Role, Task
from my_pa.domain.modeling.local_model_reconciliation import (
    AttemptRole,
    AttemptState,
    ClaimVerdict,
    Disposition,
    ReviewAttempt,
    ReviewScope,
    Verdict,
)
from my_pa.infrastructure.local_model.admitted_ollama import (
    AdmittedJudgment,
    AdmittedOllama,
    _canonical_digest,
)
from my_pa.infrastructure.local_model.ollama_artifacts import OllamaControlError
from my_pa.infrastructure.local_model.ollama_controlled import OllamaHostLease
from my_pa.infrastructure.local_model.ollama_host_control import OllamaOwnerControl, ServingHost
from my_pa.infrastructure.persistence.local_model_admission import (
    AdmissionLease,
    BrokerStatus,
    DrainRecoveryTarget,
    RuntimeDrainKind,
    SqlLocalModelAdmissionBroker,
    VerifiedDrainRecovery,
    _lock_key,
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
from tests.contract.test_local_model_execution import _unit
from tests.database.test_local_model_admission_broker import (
    _WINDOW,
    _broker_row,
    _expire_lease,
    _policy,
    _request,
    _reserve,
)
from tests.database.test_local_model_admission_broker import broker_engine as broker_engine
from tests.database.test_local_model_execution_receipts import _owns, _scope, _store
from tests.database.test_local_model_execution_receipts import receipt_engine as receipt_engine
from tests.unit.test_local_model_execution_identity import _identity
from tests.unit.test_local_model_ollama_controlled import (
    _Case,
    _chat_answer,
    _Fixture,
    _inventories,
    _Reply,
    _wire,
    _Writer,
)
from tests.unit.test_local_model_ollama_controlled import fixture_store as fixture_store
from tests.unit.test_local_model_ollama_controlled import simulated_read_only as simulated_read_only
from tests.unit.test_local_model_typed_adapter import _AUTH, _JUDGE, _SCHEMA, _config

pytestmark = pytest.mark.database
_SOURCE = Table(
    "synthetic_admitted_owner_sources",
    MetaData(),
    Column("principal", String, primary_key=True),
    Column("current_authorization", String, nullable=False),
    Column("evidence", String, nullable=False),
    Column("payload", String, nullable=False),
)


@pytest.fixture(scope="module")
def source_engine(receipt_engine: Engine) -> Engine:
    with receipt_engine.begin() as connection:
        _SOURCE.create(connection)
    return receipt_engine


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "receipt-race",
        "wrong-fence",
        "wrong-intent",
        "expired-lease",
        "wrong-incarnation",
        "wrong-attempt",
        "wrong-payload",
        "missing-host",
        "revoked-at-release",
        "missing-drain",
        "abandoned",
        "uncertain",
        "revoked-before-publish",
        "revoked-after-write",
        "revoked-cleanup-uncertain",
        "typed-writer-error",
        "unknown-writer-error",
    ],
)
def test_admitted_typed_judgment_keeps_rights_lease_and_publication_fenced(
    scenario: str,
    source_engine: Engine,
    fixture_store: _Fixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Case(monkeypatch, fixture_store)
    installed = fixture_store.lease
    host = ServingHost(
        f"admitted-{scenario}",
        installed.origin,
        installed.address,
        installed.certificate_sha256,
        installed.model_root,
    )
    directory = tmp_path.resolve() / "admitted-hold"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    old_drain = _Writer.drain

    async def checked_write(writer: _Writer) -> None:
        assert cast(QueuePool, source_engine.pool).checkedout() == 0
        with source_engine.begin() as connection:
            assert connection.scalar(
                select(func.pg_try_advisory_xact_lock(_lock_key(host.host_id)))
            )
        await old_drain(writer)
        if (scenario == "revoked-at-release" and writer.contents.startswith(b"GET /api/tags ")) or (
            scenario in ("revoked-before-publish", "revoked-cleanup-uncertain")
            and writer.contents.startswith(b"POST ")
        ):
            with source_engine.begin() as connection:
                connection.execute(
                    update(_SOURCE)
                    .where(_SOURCE.c.principal == identity.principal_id)
                    .values(current_authorization="0" * 64)
                )

    monkeypatch.setattr(_Writer, "drain", checked_write)
    judgment = {"status": "observed", "ref": "ref:bound"}
    answer = _chat_answer()
    answer["message"] = {"role": "assistant", "content": _wire(judgment).decode("ascii")}
    fake.peer.replies = [
        *_inventories(installed.model_digest),
        _Reply(b"no result" if scenario == "uncertain" else _wire(answer)),
    ]
    model = replace(_JUDGE, tag=installed.tag, digest=installed.model_digest)
    task = Task.SUBSTANTIVE_JUDGMENT
    stock, route = _config(task)
    primary = replace(stock.profiles[task], primary=model.tag)
    receipt = replace(
        next(item for item in stock.qualifications if item.role is Role.PRIMARY),
        model_digest=model.digest,
    )
    policy = replace(
        stock,
        profiles={task: primary},
        allowed_models={**stock.allowed_models, model.tag: model},
        observed={**stock.observed, model.tag: fake.model},
        qualifications=(
            receipt,
            *(
                qualified
                for qualified in stock.qualifications
                if qualified.role is Role.INDEPENDENT
            ),
        ),
        incumbent_primary_tag=model.tag,
        incumbent_primary_digest=model.digest,
    )
    principal = f"prn_Admitted{scenario.replace('-', '')}"
    unit = replace(_unit("claim", "v1", b"synthetic"), authorization_sha256=_AUTH)
    current_source = CurrentReviewSource(principal, _AUTH, route.source, (unit,))
    route = replace(route, evidence_digest=review_evidence_digest(current_source.units))
    selected = policy.decide(route).selected
    assert selected is not None
    wire = RoutedJudgeRequest(
        route,
        _AUTH,
        monotonic() + 30,
        Role.PRIMARY,
        "prompt-v1",
        "synthetic",
        '{"claim_reference":"claim","evidence":[{"reference":"claim","text":"synthetic"}]}',
    )
    identity = replace(
        _identity(),
        principal_id=principal,
        request=route,
        authorization_sha256=_AUTH,
        qualified=selected,
        observed=fake.model,
        prompt_sha256=_canonical_digest((wire.prompt_version, wire.system)),
        schema_sha256=_canonical_digest(_SCHEMA),
        payload_sha256=_canonical_digest(wire.user),
    )
    with source_engine.begin() as connection:
        connection.execute(
            insert(_SOURCE).values(
                principal=identity.principal_id,
                current_authorization=identity.authorization_sha256,
                evidence=identity.request.evidence_digest,
                payload=identity.payload_sha256,
            )
        )

    @contextmanager
    def protect(
        target: DrainRecoveryTarget,
        origin: str,
        tag: str,
        observed: ObservedModel,
        deadline: float,
        may_have_submitted: Callable[[], bool],
    ) -> Iterator[OllamaHostLease]:
        assert cast(QueuePool, source_engine.pool).checkedout() == 0
        assert target.lease.request_id == "admitted-attempt-1"
        assert target.runtime_incarnation_sha256 == installed.incarnation_sha256
        assert target.intent_sha256 == keys.attempt_key
        with fake._acquire(origin, tag, observed, deadline, may_have_submitted) as controlled:
            yield controlled

    @contextmanager
    def prove(
        *, target: DrainRecoveryTarget, recovery_id: str, deadline: float
    ) -> Iterator[VerifiedDrainRecovery | None]:
        assert cast(QueuePool, source_engine.pool).checkedout() == 0
        assert monotonic() < deadline
        assert fake.drain_pending or recovery_id == "owner-recovery"
        if scenario == "missing-drain":
            yield None
            return
        yield VerifiedDrainRecovery(
            target,
            recovery_id,
            "fixture-operator",
            "c" * 64,
            RuntimeDrainKind.FENCED_ABSENCE,
            monotonic(),
        )
        if scenario == "revoked-cleanup-uncertain" and recovery_id == "fixture-completion":
            raise OllamaControlError("fixture_verifier_cleanup_uncertain")
        if fake.drain_pending:
            fake.confirm_synthetic_drain()

    owner = OllamaOwnerControl(
        directory,
        host,
        protect_runtime=None if scenario == "missing-host" else protect,
        prove_drain=prove,
    )
    owner.initialize()
    broker = SqlLocalModelAdmissionBroker(
        source_engine,
        host_id=host.host_id,
        window_ms=_WINDOW,
        verify_recovery=owner.verify_recovery,
    )
    runner = AdmittedOllama(
        broker,
        owner,
        host,
        policy=policy,
        outputs={
            route.profile: RoutedOutputContract(
                "wire-v1",
                "validator-v1",
                _SCHEMA,
                lambda wire, answer: wire.route == route and answer == judgment,
            )
        },
        timeout_s=3,
    )
    attempt_id = "admitted-attempt-1"
    keys = derive_execution_keys(
        identity, current_authorization_sha256=identity.authorization_sha256, attempt_id=attempt_id
    )
    admission_policy = _policy()

    def reserve(request_id: str, intent: str) -> AdmissionLease:
        pending = _request(source_engine, request_id)
        assert (
            broker.enqueue(admission_policy, pending, intent_sha256=intent) is BrokerStatus.ENQUEUED
        )
        grant = _reserve(
            broker,
            admission_policy,
            pending.request_id,
            intent_sha256=intent,
            runtime_incarnation_sha256=installed.incarnation_sha256,
        )
        assert grant.status is Reason.ADMIT
        assert grant.lease is not None
        return grant.lease

    lease = reserve(attempt_id, "0" * 64 if scenario == "wrong-intent" else keys.attempt_key)
    if scenario == "expired-lease":
        lease = _expire_lease(source_engine, lease, crossing_window=False)
    publications = 0

    def read_current(
        connection: Connection, expected_identity: ExecutionIdentity, proposed: RoutedJudgeRequest
    ) -> CurrentExecutionScope | None:
        assert connection.in_transaction() and expected_identity == identity
        row = (
            connection.execute(
                select(_SOURCE)
                .where(_SOURCE.c.principal == identity.principal_id)
                .with_for_update(read=True)
            )
            .mappings()
            .one()
        )
        if (
            row["current_authorization"] != proposed.authorization_sha256
            or row["evidence"] != proposed.route.evidence_digest
            or row["payload"] != _canonical_digest(proposed.user)
        ):
            return None
        return _scope(identity)

    def publish(connection: Connection, result: RoutedJudgeResult) -> DomainResultReference:
        nonlocal publications
        assert connection.in_transaction()
        assert result.result.output == judgment and result.qualification == receipt
        assert result.result.runtime_version == fake.model.runtime
        assert result.result.input_truncated is False
        publications += 1
        stored = _store(connection, identity, f"once-{scenario}")
        if scenario == "revoked-after-write":
            connection.execute(
                update(_SOURCE)
                .where(_SOURCE.c.principal == identity.principal_id)
                .values(current_authorization="0" * 64)
            )
        elif scenario == "typed-writer-error":
            raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
        elif scenario == "unknown-writer-error":
            raise RuntimeError("fixture_writer_outcome_unknown")
        return stored

    def execute(active: AdmissionLease) -> Reason | BrokerStatus:
        with runner.invoke_admitted(
            replace(active, fence="0" * 32) if scenario == "wrong-fence" else active,
            identity,
            replace(wire, user="alien synthetic text") if scenario == "wrong-payload" else wire,
            attempt_id="other-attempt" if scenario == "wrong-attempt" else active.request_id,
            runtime_incarnation_sha256=(
                "0" * 64 if scenario == "wrong-incarnation" else installed.incarnation_sha256
            ),
            completion_id="fixture-completion",
            read_owner_scope=read_current,
            verify_domain_result=_owns(identity),
        ) as admitted:
            if scenario == "abandoned":
                return BrokerStatus.NOT_PUBLISHED
            written = admitted.settle(lambda connection: publish(connection, admitted.output))
            with pytest.raises(LocalModelUnavailable, match="admitted_ollama_settlement_closed"):
                admitted.settle(lambda connection: publish(connection, admitted.output))
        with pytest.raises(LocalModelUnavailable, match="admitted_ollama_settlement_closed"):
            admitted.settle(lambda connection: publish(connection, admitted.output))
        return written

    if scenario in ("success", "receipt-race"):
        active: AdmittedJudgment | None = None
        winning_id = "receipt-race-winner"
        winning_keys = derive_execution_keys(
            identity, current_authorization_sha256=_AUTH, attempt_id=winning_id
        )
        settlement_result: Reason | BrokerStatus | None = None

        @contextmanager
        def invoke(
            execution: ReviewExecution, request: RoutedJudgeRequest
        ) -> Iterator[RoutedJudgeResult]:
            nonlocal active
            assert execution.identity == identity and execution.keys == keys
            with runner.invoke_admitted(
                lease,
                execution.identity,
                request,
                attempt_id=execution.attempt_id,
                runtime_incarnation_sha256=installed.incarnation_sha256,
                completion_id="fixture-completion",
                read_owner_scope=read_current,
                verify_domain_result=_owns(identity),
            ) as admitted:
                active = admitted
                try:
                    yield admitted.output
                finally:
                    active = None

        def seal(execution: ReviewExecution, result: SealedReviewResult) -> bool:
            nonlocal settlement_result
            assert execution.keys == keys and result.result_key == keys.result_key
            assert result.attempt.model_digest == identity.observed.digest
            assert len(result.citation_proofs) == 1
            assert result.citation_proofs[0].identity == unit.identity
            assert active is not None
            if scenario == "receipt-race":
                assert any(raw.startswith(b"POST ") for raw in fake.peer.requests)
                winner = SqlLocalModelAdmissionBroker(
                    source_engine, host_id="admitted-receipt-race-other-host", window_ms=_WINDOW
                )
                assert (
                    winner.enqueue(
                        admission_policy,
                        _request(source_engine, winning_id),
                        intent_sha256=winning_keys.attempt_key,
                    )
                    is BrokerStatus.ENQUEUED
                )
                grant = _reserve(
                    winner,
                    admission_policy,
                    winning_id,
                    intent_sha256=winning_keys.attempt_key,
                    runtime_incarnation_sha256=installed.incarnation_sha256,
                )
                assert grant.lease is not None
                assert (
                    settle_local_model_result(
                        winner,
                        grant.lease,
                        identity,
                        read_current_scope=lambda connection: read_current(
                            connection, identity, wire
                        ),
                        write_domain_result=lambda connection: _store(
                            connection, identity, "prior-winner"
                        ),
                        verify_domain_result=_owns(identity),
                    )
                    is BrokerStatus.DRAINED
                )
            output = active.output
            settlement_result = active.settle(lambda connection: publish(connection, output))
            return settlement_result is BrokerStatus.DRAINED

        prompt = ReviewPrompt(wire.prompt_version, wire.system, attempt_id)
        plan = LocalReviewRequest(
            principal,
            _AUTH,
            route,
            wire.deadline,
            "claim",
            prompt,
            ReviewPrompt("review-v1", "independent", "review-attempt-1"),
            identity.schema_sha256,
            identity.normalization_revision,
            identity.chunking_revision,
            identity.router_revision,
        )
        review_scope = ReviewScope(
            _AUTH,
            route.evidence_digest,
            _canonical_digest((task.value, route.profile.revision, route.profile.policy_revision)),
            frozenset({"claim"}),
        )

        def lookup(execution: ReviewExecution) -> SealedReviewResult | None:
            if execution.identity.role is Role.PRIMARY:
                return None
            # Isolate the live composition under test to the primary role.
            # The separate review is a synthetic previously sealed owner fixture.
            reviewer = execution.identity.qualified.model
            prior = ReviewAttempt(
                execution.keys.attempt_key,
                AttemptRole.INDEPENDENT,
                reviewer.family,
                reviewer.digest,
                review_scope,
                AttemptState.COMPLETE,
                (ClaimVerdict("claim", Verdict.UNSUPPORTED, frozenset()),),
            )
            return SealedReviewResult(execution.keys.result_key, prior, ())

        effects = LocalReviewEffects(
            lambda _principal, _source: current_source,
            lookup,
            invoke,
            seal,
            lambda _: CitedVerdict(
                "claim",
                Verdict.AFFIRMED,
                (EvidenceCitation("claim", unit.identity, 0, 9, "synthetic"),),
            ),
        )
        result = execute_local_review(plan, policy, effects)
        assert _broker_row(source_engine, lease)["publication_completed"]
        if scenario == "receipt-race":
            assert result.disposition is Disposition.ONE_SIDED
            assert publications == 0
            assert result.primary_attempt_id is None
            assert settlement_result is BrokerStatus.REPLAYED
            with source_engine.begin() as connection:
                assert connection.scalars(
                    select(_RECEIPTS.c.attempt_key).where(_RECEIPTS.c.result_key == keys.result_key)
                ).all() == [winning_keys.attempt_key]
                assert find_completed_local_model_result(
                    connection,
                    identity,
                    attempt_id=attempt_id,
                    read_current_scope=lambda active: read_current(active, identity, wire),
                    verify_domain_result=_owns(identity),
                ) == DomainResultReference("domain:prior-winner", "a" * 64)
            assert len([raw for raw in fake.peer.requests if raw.startswith(b"POST ")]) == 1
            assert _broker_row(source_engine, lease)["state"] == "drained"
            return
        assert result.disposition is Disposition.UNSUPPORTED
        with pytest.raises(LocalModelUnavailable):
            execute(lease)
        alternate = "admitted-attempt-2"
        retry = derive_execution_keys(
            identity,
            current_authorization_sha256=identity.authorization_sha256,
            attempt_id=alternate,
        )
        with pytest.raises(LocalModelUnavailable, match="admitted_ollama_result_reused"):
            execute(reserve(alternate, retry.attempt_key))
        assert (
            len([raw for raw in fake.peer.requests if raw.startswith(b"POST ")])
            == publications
            == 1
        )
    elif scenario in (
        "missing-drain",
        "abandoned",
        "uncertain",
        "revoked-before-publish",
        "revoked-after-write",
        "revoked-cleanup-uncertain",
        "typed-writer-error",
        "unknown-writer-error",
    ):
        known_denial = scenario in ("revoked-before-publish", "revoked-after-write")
        if scenario == "missing-drain":
            assert execute(lease) is BrokerStatus.RECOVERY_UNVERIFIED
        elif scenario == "abandoned":
            assert execute(lease) is BrokerStatus.NOT_PUBLISHED
        elif known_denial:
            try:
                denied = execute(lease)
            except LocalModelUnavailable:
                denied = None
        else:
            with pytest.raises(LocalModelUnavailable):
                execute(lease)
        assert len([raw for raw in fake.peer.requests if raw.startswith(b"POST ")]) == 1
        assert _broker_row(source_engine, lease)["state"] == "uncertain"
        assert (directory / "dispatch.state").read_bytes() != b"-\n"
        with pytest.raises(LocalModelUnavailable):
            execute(lease)
        assert publications == int(
            scenario in ("revoked-after-write", "typed-writer-error", "unknown-writer-error")
        )
        with source_engine.begin() as connection:
            assert (
                connection.scalar(
                    select(_RECEIPTS.c.result_key).where(_RECEIPTS.c.result_key == keys.result_key)
                )
                is None
            )
            assert not _owns(identity)(
                connection, DomainResultReference(f"domain:once-{scenario}", "a" * 64)
            )
        if known_denial or scenario in (
            "revoked-cleanup-uncertain",
            "typed-writer-error",
            "unknown-writer-error",
        ):
            held = DrainRecoveryTarget(lease, keys.attempt_key, installed.incarnation_sha256)
            recovered = owner.recover_uncertain(
                broker, held, recovery_id="owner-recovery", deadline=monotonic() + 3
            )
            if known_denial:
                assert recovered is BrokerStatus.RECOVERED
                assert denied is BrokerStatus.FENCE_LOST
                assert _broker_row(source_engine, lease)["state"] == "drained"
                assert not _broker_row(source_engine, lease)["publication_completed"]
            else:
                assert recovered is BrokerStatus.RECOVERY_UNVERIFIED
                assert _broker_row(source_engine, lease)["state"] == "uncertain"
                assert (directory / "dispatch.state").read_bytes().endswith(b":p\n")
    else:
        with pytest.raises(LocalModelUnavailable):
            execute(lease)
        assert not any(raw.startswith(b"POST ") for raw in fake.peer.requests)
        assert _broker_row(source_engine, lease)["state"] == "reserved"
        assert (directory / "dispatch.state").read_bytes() == b"-\n"
        assert not publications
