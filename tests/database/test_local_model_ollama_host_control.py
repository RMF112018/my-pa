"""Prove the owner interlock's composition with the real private broker."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine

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


def test_actual_broker_commit_and_verifier_cleanup_both_gate_release(
    broker_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path.resolve() / "control"
    directory.mkdir(mode=0o700)
    host = ServingHost(
        "native-control-integration",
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
            "fixture-operator",
            "d" * 64,
            RuntimeDrainKind.FENCED_ABSENCE,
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
