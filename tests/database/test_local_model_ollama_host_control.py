"""Prove the owner interlock's composition with the real private broker."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Literal

import pytest
from sqlalchemy import Column, Connection, Engine, MetaData, String, Table, insert, select

from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_policy import ObservedModel
from my_pa.infrastructure.local_model.ollama_artifacts import OllamaControlError
from my_pa.infrastructure.local_model.ollama_controlled import OllamaHostLease
from my_pa.infrastructure.local_model.ollama_host_control import OllamaOwnerControl, ServingHost
from my_pa.infrastructure.persistence.local_model_admission import (
    BrokerStatus,
    DrainRecoveryTarget,
    RuntimeDrainKind,
    SqlLocalModelAdmissionBroker,
    VerifiedDrainRecovery,
)
from tests.database.test_local_model_admission_broker import (
    _INTENT,
    _WINDOW,
    _broker_row,
    _policy,
    _request,
    _reserve,
)
from tests.database.test_local_model_admission_broker import broker_engine as broker_engine

pytestmark = pytest.mark.database


@pytest.mark.parametrize(
    "purpose", ["recovery", "completion", "transition", "denial-cleanup", "callback-exception"]
)
def test_actual_broker_commit_and_verifier_cleanup_both_gate_release(
    broker_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    purpose: Literal[
        "recovery", "completion", "transition", "denial-cleanup", "callback-exception"
    ],
) -> None:
    directory = tmp_path.resolve() / "control"
    directory.mkdir(mode=0o700)
    host = ServingHost(
        f"native-control-{purpose}",
        "https://fixture.invalid",
        "192.0.2.4",
        "a" * 64,
        tmp_path.resolve(),
    )
    model = ObservedModel("b" * 64, "0.24.0", True)
    tag = "fixture:model"
    runtime = "c" * 64
    monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    cleanup_uncertain = True
    authorize = False
    operator = "fixture-operator"
    evidence = "d" * 64
    kind = RuntimeDrainKind.FENCED_ABSENCE

    @contextmanager
    def protect(
        target: DrainRecoveryTarget,
        origin: str,
        tag: str,
        expected: ObservedModel,
        deadline: float,
        submitted: Callable[[], bool],
    ) -> Iterator[OllamaHostLease]:
        yield OllamaHostLease(
            origin,
            host.address,
            host.certificate_sha256,
            host.model_root,
            tag,
            expected.digest,
            target.runtime_incarnation_sha256,
            deadline,
            True,
            True,
            True,
        )
        assert submitted()

    @contextmanager
    def prove(
        *, target: DrainRecoveryTarget, recovery_id: str, deadline: float
    ) -> Iterator[VerifiedDrainRecovery | None]:
        proof = VerifiedDrainRecovery(
            target,
            recovery_id,
            operator,
            evidence,
            kind,
            monotonic(),
        )
        yield proof if authorize else None
        if authorize and cleanup_uncertain:
            raise OllamaControlError("synthetic_cleanup_uncertain")

    owner = OllamaOwnerControl(directory, host, protect_runtime=protect, prove_drain=prove)
    owner.initialize()
    broker = SqlLocalModelAdmissionBroker(
        broker_engine,
        host_id=host.host_id,
        window_ms=_WINDOW,
        verify_recovery=owner.verify_recovery,
    )
    policy = _policy()
    request = _request(broker_engine, "current")
    assert broker.enqueue(policy, request, intent_sha256=_INTENT) is BrokerStatus.ENQUEUED
    outcome = _reserve(broker, policy, request.request_id, runtime_incarnation_sha256=runtime)
    assert outcome.status is Reason.ADMIT
    assert outcome.lease is not None
    target = DrainRecoveryTarget(outcome.lease, _INTENT, runtime)
    acquire = owner.bind(target)
    with acquire(host.origin, tag, model, monotonic() + 3, lambda: True):
        pass
    if purpose in ("transition", "denial-cleanup", "callback-exception"):
        authorize = True
        cleanup_uncertain = purpose == "denial-cleanup"
        callback_uncertain = purpose == "callback-exception"
        assert broker.settle(target.lease, confirmed_drained=False) is Reason.DRAIN_UNCERTAIN

        def must_not_publish(_: Connection) -> None:
            pytest.fail("an uncertain row may not publish")

        def finish(current: DrainRecoveryTarget) -> Reason | BrokerStatus:
            result = broker.settle_completed(
                current.lease, intent_sha256=current.intent_sha256, publish=must_not_publish
            )
            if callback_uncertain:
                raise OllamaControlError("synthetic_callback_response_lost")
            return result

        def complete_transition(operation: str = "completion-op") -> Reason | BrokerStatus:
            return owner.settle_drained(
                target, completion_id=operation, deadline=monotonic() + 3, settle=finish
            )

        def recover() -> Reason | BrokerStatus:
            return owner.recover_uncertain(
                broker, target, recovery_id="recovery-op", deadline=monotonic() + 3
            )

        if purpose != "transition":
            with pytest.raises(OllamaControlError, match="synthetic_"):
                complete_transition()
            assert recover() is BrokerStatus.RECOVERY_UNVERIFIED
            assert _broker_row(broker_engine, target.lease)["state"] == "uncertain"
            cleanup_uncertain = callback_uncertain = False
            assert complete_transition("alien-completion") is BrokerStatus.RECOVERY_UNVERIFIED

        assert complete_transition() is BrokerStatus.FENCE_LOST
        assert _broker_row(broker_engine, target.lease)["state"] == "uncertain"
        marker = directory / "dispatch.state"
        denied = marker.read_bytes().strip().split(b":")
        assert denied[1] == b"c" and denied[-1] == b"d"
        assert complete_transition() is BrokerStatus.RECOVERY_UNVERIFIED
        assert complete_transition("alien-completion") is BrokerStatus.RECOVERY_UNVERIFIED
        wrong = replace(target, intent_sha256="f" * 64)
        with owner.verify_recovery(
            target=wrong, recovery_id="recovery-op", deadline=monotonic() + 3
        ) as proof:
            assert proof is None
        with (
            pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
            acquire(host.origin, tag, model, monotonic() + 3, lambda: True),
        ):
            pytest.fail("a conclusive completion denial allowed redispatch")
        if purpose == "transition":
            cleanup_uncertain = True
            with pytest.raises(OllamaControlError, match="ollama_owner_recovery_host_held"):
                recover()
            assert marker.read_bytes().endswith(b":p\n")
            cleanup_uncertain = False
            assert recover() is BrokerStatus.RECOVERY_REPLAYED
        else:
            assert recover() is BrokerStatus.RECOVERED
        assert _broker_row(broker_engine, target.lease)["state"] == "drained"
        assert not _broker_row(broker_engine, target.lease)["publication_completed"]
        recovered = marker.read_bytes().strip().split(b":")
        assert recovered[1] == b"r" and recovered[-1] == b"r"
        assert recovered[-3:-1] == denied[2:4]
        assert recover() is BrokerStatus.RECOVERY_REPLAYED
        return
    if purpose == "completion":
        published = Table(
            "synthetic_native_publication", MetaData(), Column("id", String, primary_key=True)
        )
        with broker_engine.begin() as connection:
            published.create(connection)
        publication_count = 0
        settlement_count = 0

        def publish(connection: Connection) -> None:
            nonlocal publication_count
            publication_count += 1
            connection.execute(insert(published).values(id="once"))

        def settle(current: DrainRecoveryTarget) -> Reason | BrokerStatus:
            nonlocal settlement_count
            settlement_count += 1
            return broker.settle_completed(
                current.lease, intent_sha256=current.intent_sha256, publish=publish
            )

        def complete(operation_id: str = "operation") -> Reason | BrokerStatus:
            return owner.settle_drained(
                target, completion_id=operation_id, deadline=monotonic() + 3, settle=settle
            )

        assert complete() is BrokerStatus.RECOVERY_UNVERIFIED
        authorize = True
        with pytest.raises(OllamaControlError, match="synthetic_cleanup_uncertain"):
            complete()
        assert _broker_row(broker_engine, outcome.lease)["publication_completed"]
        with broker_engine.connect() as connection:
            assert connection.scalars(select(published.c.id)).all() == ["once"]
        assert publication_count == settlement_count == 1

        cleanup_uncertain = False
        assert complete("alien-operation") is BrokerStatus.RECOVERY_UNVERIFIED
        operator = "alien-operator"
        assert complete() is BrokerStatus.RECOVERY_UNVERIFIED
        operator = "fixture-operator"
        evidence = "e" * 64
        assert complete() is BrokerStatus.RECOVERY_UNVERIFIED
        evidence = "d" * 64
        kind = RuntimeDrainKind.RUNTIME_FINISHED
        assert complete() is BrokerStatus.RECOVERY_UNVERIFIED
        kind = RuntimeDrainKind.FENCED_ABSENCE
        with owner.verify_recovery(
            target=target, recovery_id="operation", deadline=monotonic() + 3
        ) as proof:
            assert proof is None
        assert publication_count == settlement_count == 1
        with (
            pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
            acquire(host.origin, tag, model, monotonic() + 3, lambda: True),
        ):
            pytest.fail("an alien completion replay released the native fence")

        assert complete() is BrokerStatus.REPLAYED
        assert publication_count == 1 and settlement_count == 2
        assert (directory / "dispatch.state").read_bytes().endswith(b":r\n")
        with broker_engine.connect() as connection:
            assert connection.scalars(select(published.c.id)).all() == ["once"]
        return

    assert broker.settle(outcome.lease, confirmed_drained=False) is Reason.DRAIN_UNCERTAIN
    assert (
        owner.recover_uncertain(
            broker,
            target,
            recovery_id="operation",
            deadline=monotonic() + 3,
        )
        is BrokerStatus.RECOVERY_UNVERIFIED
    )
    assert _broker_row(broker_engine, outcome.lease)["state"] == "uncertain"

    authorize = True
    with pytest.raises(OllamaControlError, match="ollama_owner_recovery_host_held"):
        owner.recover_uncertain(broker, target, recovery_id="operation", deadline=monotonic() + 3)
    assert _broker_row(broker_engine, outcome.lease)["state"] == "drained"
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
        acquire(host.origin, tag, model, monotonic() + 3, lambda: True),
    ):
        pytest.fail("an ambiguous controller cleanup released the native fence")

    cleanup_uncertain = False
    assert (
        owner.recover_uncertain(
            broker,
            target,
            recovery_id="operation",
            deadline=monotonic() + 3,
        )
        is BrokerStatus.RECOVERY_REPLAYED
    )
    assert (
        owner.recover_uncertain(
            broker,
            target,
            recovery_id="operation",
            deadline=monotonic() + 3,
        )
        is BrokerStatus.RECOVERY_REPLAYED
    )
    assert (directory / "dispatch.state").read_bytes().endswith(b":r\n")
