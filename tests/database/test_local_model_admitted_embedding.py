"""Exercise the incumbent embedding lane against the shared private broker."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import Connection, Engine, func, insert, select, update
from sqlalchemy.pool import QueuePool

from my_pa.contracts.local_model import LocalModelUnavailable, RoutedEmbedRequest
from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import ObservedModel, QualifiedModel, Role, Task
from my_pa.infrastructure.local_model.admitted_ollama import (
    AdmittedOllama,
    embedding_execution_digests,
)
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
)
from tests.database.test_local_model_admission_broker import (
    _WINDOW,
    _broker_row,
    _policy,
    _request,
    _reserve,
)
from tests.database.test_local_model_admitted_ollama import (
    _SOURCE,
)
from tests.database.test_local_model_admitted_ollama import (
    broker_engine as broker_engine,
)
from tests.database.test_local_model_admitted_ollama import (
    receipt_engine as receipt_engine,
)
from tests.database.test_local_model_admitted_ollama import (
    source_engine as source_engine,
)
from tests.database.test_local_model_execution_receipts import _owns, _scope, _store
from tests.unit.test_local_model_execution_identity import _identity
from tests.unit.test_local_model_ollama_controlled import (
    _Case,
    _Fixture,
    _inventories,
    _Reply,
    _wire,
    _Writer,
)
from tests.unit.test_local_model_ollama_controlled import fixture_store as fixture_store
from tests.unit.test_local_model_ollama_controlled import simulated_read_only as simulated_read_only
from tests.unit.test_local_model_typed_adapter import _AUTH, _EMBEDDER, _config

pytestmark = pytest.mark.database
_TEXTS = ("first bounded synthetic input", "second bounded synthetic input")
_DIMS = 2


@pytest.mark.usefixtures("simulated_read_only")
@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "wrong-order",
        "wrong-space",
        "wrong-model",
        "wrong-fence",
        "unconfigured-space",
        "missing-owner",
        "revoked-before-post",
        "wrong-vector-dimension",
        "missing-drain",
        "revoked-before-settlement",
    ],
)
def test_admitted_incumbent_embedding_preserves_space_and_receipt(
    scenario: str,
    source_engine: Engine,
    fixture_store: _Fixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _Case(monkeypatch, fixture_store)
    installed = fixture_store.lease
    host = ServingHost(
        f"admitted-embedding-{scenario}",
        installed.origin,
        installed.address,
        installed.certificate_sha256,
        installed.model_root,
    )
    state_root = tmp_path.resolve() / "embedding-control"
    state_root.mkdir(mode=0o700)
    monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    old_write = _Writer.drain

    async def guarded_write(writer: _Writer) -> None:
        assert cast(QueuePool, source_engine.pool).checkedout() == 0
        with source_engine.begin() as connection:
            assert connection.scalar(
                select(func.pg_try_advisory_xact_lock(_lock_key(host.host_id)))
            )
        await old_write(writer)
        deny = (
            scenario == "revoked-before-post" and writer.contents.startswith(b"GET /api/tags ")
        ) or (scenario == "revoked-before-settlement" and writer.contents.startswith(b"POST "))
        if deny:
            with source_engine.begin() as connection:
                connection.execute(
                    update(_SOURCE)
                    .where(_SOURCE.c.principal == identity.principal_id)
                    .values(current_authorization="0" * 64)
                )

    monkeypatch.setattr(_Writer, "drain", guarded_write)
    output_vectors = (
        [[3, 4, 0], [0, 0, 1]] if scenario == "wrong-vector-dimension" else [[3, 4], [0, 2]]
    )
    fixture.peer.replies = [
        *_inventories(installed.model_digest),
        _Reply(_wire({"model": installed.tag + ":local", "embeddings": output_vectors})),
    ]
    registered = replace(_EMBEDDER, tag=installed.tag, digest=installed.model_digest)
    policy_base, route = _config(Task.EMBEDDING)
    qualification = replace(
        next(item for item in policy_base.qualifications if item.role is Role.EMBEDDING),
        model_digest=registered.digest,
    )
    policy = replace(
        policy_base,
        allowed_models={registered.tag: registered},
        observed={registered.tag: fixture.model},
        qualifications=(qualification,),
        incumbent_embedding_tag=registered.tag,
        incumbent_embedding_digest=registered.digest,
    )
    selected = policy.decide(route).selected
    assert selected == QualifiedModel(registered, qualification)
    assert selected is not None
    dimensions = 3 if scenario == "wrong-space" else _DIMS
    digests = embedding_execution_digests(_TEXTS, dimensions=dimensions)
    identity = replace(
        _identity(),
        principal_id=f"prn_Embedding{scenario.replace('-', '')}",
        request=route,
        authorization_sha256=_AUTH,
        role=Role.EMBEDDING,
        qualified=selected,
        observed=fixture.model,
        prompt_sha256=digests.prompt_sha256,
        schema_sha256=digests.schema_sha256,
        payload_sha256=digests.payload_sha256,
    )
    if scenario == "wrong-model":
        different = "7" * 64
        identity = replace(
            identity,
            qualified=QualifiedModel(
                replace(registered, digest=different),
                replace(qualification, model_digest=different),
            ),
            observed=replace(fixture.model, digest=different),
        )
    with source_engine.begin() as connection:
        connection.execute(
            insert(_SOURCE).values(
                principal=identity.principal_id,
                current_authorization=_AUTH,
                evidence=route.evidence_digest,
                payload=identity.payload_sha256,
            )
        )
    request = RoutedEmbedRequest(
        route,
        _AUTH,
        monotonic() + 30,
        _TEXTS[::-1] if scenario == "wrong-order" else _TEXTS,
    )
    allow_drain = scenario != "missing-drain"

    @contextmanager
    def protect(
        target: DrainRecoveryTarget,
        origin: str,
        tag: str,
        model: ObservedModel,
        deadline: float,
        submitted: Callable[[], bool],
    ) -> Iterator[OllamaHostLease]:
        assert cast(QueuePool, source_engine.pool).checkedout() == 0
        assert target == DrainRecoveryTarget(lease, keys.attempt_key, installed.incarnation_sha256)
        with fixture._acquire(origin, tag, model, deadline, submitted) as protected:
            yield protected

    @contextmanager
    def prove(
        *, target: DrainRecoveryTarget, recovery_id: str, deadline: float
    ) -> Iterator[VerifiedDrainRecovery | None]:
        assert cast(QueuePool, source_engine.pool).checkedout() == 0
        assert monotonic() < deadline
        assert target == DrainRecoveryTarget(lease, keys.attempt_key, installed.incarnation_sha256)
        if not allow_drain:
            yield None
            return
        yield VerifiedDrainRecovery(
            target,
            recovery_id,
            "embedding-fixture-operator",
            "e" * 64,
            RuntimeDrainKind.FENCED_ABSENCE,
            monotonic(),
        )
        if fixture.drain_pending:
            fixture.confirm_synthetic_drain()

    owner = OllamaOwnerControl(
        state_root,
        host,
        protect_runtime=None if scenario == "missing-owner" else protect,
        prove_drain=prove,
    )
    owner.initialize()
    broker = SqlLocalModelAdmissionBroker(
        source_engine,
        host_id=host.host_id,
        window_ms=_WINDOW,
        verify_recovery=owner.verify_recovery,
    )
    admitted = AdmittedOllama(
        broker,
        owner,
        host,
        policy=policy,
        outputs={},
        timeout_s=3,
        incumbent_embedding_dimensions=None if scenario == "unconfigured-space" else _DIMS,
    )
    admission_policy = _policy()
    attempt_id = "embedding-attempt-1"
    keys = derive_execution_keys(
        identity, current_authorization_sha256=_AUTH, attempt_id=attempt_id
    )

    def reserve(request_id: str, intent: str) -> AdmissionLease:
        pending = _request(source_engine, request_id)
        assert (
            broker.enqueue(admission_policy, pending, intent_sha256=intent) is BrokerStatus.ENQUEUED
        )
        reserved = _reserve(
            broker,
            admission_policy,
            request_id,
            intent_sha256=intent,
            runtime_incarnation_sha256=installed.incarnation_sha256,
        )
        assert reserved.status is Reason.ADMIT and reserved.lease is not None
        return reserved.lease

    lease = reserve(attempt_id, keys.attempt_key)
    writes = 0

    def read_scope(
        connection: Connection,
        exact: ExecutionIdentity,
        proposed: RoutedEmbedRequest,
    ) -> CurrentExecutionScope | None:
        assert connection.in_transaction() and exact == identity
        row = (
            connection.execute(
                select(_SOURCE)
                .where(_SOURCE.c.principal == exact.principal_id)
                .with_for_update(read=True)
            )
            .mappings()
            .one()
        )
        current = embedding_execution_digests(proposed.texts, dimensions=_DIMS)
        if (
            row["current_authorization"] != proposed.authorization_sha256
            or row["evidence"] != proposed.route.evidence_digest
            or row["payload"] != current.payload_sha256
        ):
            return None
        return _scope(exact)

    def store_opaque_receipt(connection: Connection) -> DomainResultReference:
        nonlocal writes
        writes += 1
        return _store(connection, identity, f"opaque-embedding-{scenario}")

    def execute(active: AdmissionLease) -> Reason | BrokerStatus:
        with admitted.invoke_admitted_embedding(
            replace(active, fence="0" * 32) if scenario == "wrong-fence" else active,
            identity,
            request,
            attempt_id=active.request_id,
            runtime_incarnation_sha256=installed.incarnation_sha256,
            completion_id="embedding-fixture-completion",
            read_owner_scope=read_scope,
            verify_domain_result=_owns(identity),
        ) as ready:
            assert ready.output.qualification == qualification
            result = ready.output.result
            assert result.model == installed.tag and result.runtime_version == fixture.model.runtime
            assert result.dims == _DIMS and result.truncated == (False, False)
            assert result.vectors[0] == pytest.approx((0.6, 0.8))
            assert result.vectors[1] == pytest.approx((0, 1))
            settled = ready.settle(store_opaque_receipt)
            with pytest.raises(LocalModelUnavailable, match="settlement_closed"):
                ready.settle(store_opaque_receipt)
        return settled

    if scenario == "success":
        assert execute(lease) is BrokerStatus.DRAINED
        with pytest.raises(LocalModelUnavailable):
            execute(lease)
        alternate = "embedding-attempt-2"
        retry = derive_execution_keys(
            identity, current_authorization_sha256=_AUTH, attempt_id=alternate
        )
        with pytest.raises(LocalModelUnavailable, match="result_reused"):
            execute(reserve(alternate, retry.attempt_key))
        assert writes == 1
        posted = [raw for raw in fixture.peer.requests if raw.startswith(b"POST ")]
        assert len(posted) == 1 and posted[0].startswith(b"POST /api/embed ")
        body = json.loads(posted[0].split(b"\r\n\r\n", 1)[1])
        assert body["model"] == installed.tag + ":local"
        assert body["input"] == list(_TEXTS) and body["truncate"] is False
        with source_engine.begin() as connection:
            assert connection.scalars(
                select(_RECEIPTS.c.attempt_key).where(_RECEIPTS.c.result_key == keys.result_key)
            ).all() == [keys.attempt_key]
        return

    if scenario in ("wrong-vector-dimension", "missing-drain", "revoked-before-settlement"):
        if scenario == "missing-drain":
            assert execute(lease) is BrokerStatus.RECOVERY_UNVERIFIED
        elif scenario == "revoked-before-settlement":
            assert execute(lease) is BrokerStatus.FENCE_LOST
        else:
            with pytest.raises(LocalModelUnavailable):
                execute(lease)
        assert len([raw for raw in fixture.peer.requests if raw.startswith(b"POST ")]) == 1
        assert _broker_row(source_engine, lease)["state"] == "uncertain"
        target = DrainRecoveryTarget(lease, keys.attempt_key, installed.incarnation_sha256)
        if scenario == "missing-drain":
            assert (
                owner.recover_uncertain(
                    broker,
                    target,
                    recovery_id="embedding-recovery",
                    deadline=monotonic() + 3,
                )
                is BrokerStatus.RECOVERY_UNVERIFIED
            )
            allow_drain = True
        assert (
            owner.recover_uncertain(
                broker,
                target,
                recovery_id="embedding-recovery",
                deadline=monotonic() + 3,
            )
            is BrokerStatus.RECOVERED
        )
        assert not _broker_row(source_engine, lease)["publication_completed"]
    else:
        with pytest.raises(LocalModelUnavailable):
            execute(lease)
        assert not any(raw.startswith(b"POST ") for raw in fixture.peer.requests)
        assert _broker_row(source_engine, lease)["state"] == "reserved"
        assert (state_root / "dispatch.state").read_bytes() == b"-\n"
    assert not writes
