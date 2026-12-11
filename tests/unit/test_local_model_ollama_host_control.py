"""Exercise the actual owner-local OS interlock without a model or network."""

from __future__ import annotations

import multiprocessing
import os
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from my_pa.domain.modeling.local_model_admission import Capacity
from my_pa.domain.modeling.local_model_policy import ObservedModel
from my_pa.infrastructure.local_model.ollama_artifacts import OllamaControlError
from my_pa.infrastructure.local_model.ollama_controlled import ControlledOllama, OllamaHostLease
from my_pa.infrastructure.local_model.ollama_host_control import OllamaOwnerControl, ServingHost
from my_pa.infrastructure.persistence.local_model_admission import (
    AdmissionLease,
    BrokerStatus,
    DrainRecoveryTarget,
    RuntimeDrainKind,
    SqlLocalModelAdmissionBroker,
    VerifiedDrainRecovery,
)
from tests.unit.test_local_model_ollama_controlled import _Case
from tests.unit.test_local_model_ollama_controlled import _Fixture as _ProviderFixture
from tests.unit.test_local_model_ollama_controlled import fixture_store as fixture_store
from tests.unit.test_local_model_ollama_controlled import simulated_read_only as simulated_read_only

_ORIGIN = "https://fixture.internal"
_TAG = "synthetic:fixture"
_MODEL = ObservedModel("a" * 64, "0.24.0", True)
_TARGET = DrainRecoveryTarget(
    AdmissionLease(
        "fixture-host",
        "request-a",
        "fixture-consumer",
        "f" * 32,
        300,
        290,
        Capacity(slots=1, memory_bytes=1, compute_ms=2, requests=1),
    ),
    "b" * 64,
    "c" * 64,
)


class _Fixture:
    def __init__(self, directory: Path, host: ServingHost) -> None:
        self.directory = directory
        self.host = host
        self.protection_exits: list[bool] = []
        self.proof_enabled = True
        self.issue_operator = "fixture-operator"
        self.change_binding: Callable[[OllamaHostLease], OllamaHostLease] = lambda lease: lease
        self.control = self.new_control()

    def new_control(self) -> OllamaOwnerControl:
        return OllamaOwnerControl(
            self.directory,
            self.host,
            protect_runtime=self.protect,
            prove_drain=self.prove,
        )

    @contextmanager
    def protect(
        self,
        target: DrainRecoveryTarget,
        origin: str,
        tag: str,
        expected: ObservedModel,
        deadline: float,
        may_have_submitted: Callable[[], bool],
    ) -> Iterator[OllamaHostLease]:
        assert target == _TARGET
        assert (origin, tag, expected) == (_ORIGIN, _TAG, _MODEL)
        lease = OllamaHostLease(
            origin,
            self.host.address,
            self.host.certificate_sha256,
            self.host.model_root,
            tag,
            expected.digest,
            target.runtime_incarnation_sha256,
            deadline,
            True,
            True,
            True,
        )
        try:
            yield self.change_binding(lease)
        finally:
            self.protection_exits.append(may_have_submitted())

    @contextmanager
    def prove(
        self, *, target: DrainRecoveryTarget, recovery_id: str, deadline: float
    ) -> Iterator[VerifiedDrainRecovery | None]:
        assert time.monotonic() < deadline
        yield (
            VerifiedDrainRecovery(
                target,
                recovery_id,
                self.issue_operator,
                "e" * 64,
                RuntimeDrainKind.FENCED_ABSENCE,
                time.monotonic(),
            )
            if self.proof_enabled
            else None
        )


@pytest.fixture
def owner_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Fixture:
    base = tmp_path.resolve()
    directory = base / "control"
    directory.mkdir(mode=0o700)
    model = base / "models"
    model.mkdir()
    host = ServingHost(_TARGET.lease.host_id, _ORIGIN, "192.0.2.11", "d" * 64, model)

    def read_only(fd: int) -> SimpleNamespace:
        assert os.fstat(fd).st_ino == model.stat().st_ino
        return SimpleNamespace(f_flag=os.ST_RDONLY)

    monkeypatch.setattr(os, "fstatvfs", read_only)
    fixture = _Fixture(directory, host)
    fixture.control.initialize()
    return fixture


def _deadline() -> float:
    return time.monotonic() + 5


def _acquire(
    control: OllamaOwnerControl, submitted: bool
) -> AbstractContextManager[OllamaHostLease]:
    return control.bind(_TARGET)(_ORIGIN, _TAG, _MODEL, _deadline(), lambda: submitted)


def test_non_submission_releases_but_submitted_exit_persists_across_new_instance(
    owner_fixture: _Fixture,
) -> None:
    with (
        _acquire(owner_fixture.control, False),
        pytest.raises(OllamaControlError, match="ollama_owner_busy"),
        _acquire(owner_fixture.new_control(), False),
    ):
        pytest.fail("second controller entered the same host")
    with _acquire(owner_fixture.new_control(), True):
        pass
    assert owner_fixture.protection_exits == [False, True]
    assert b"f" * 32 not in (owner_fixture.directory / "dispatch.state").read_bytes()
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
        _acquire(owner_fixture.new_control(), False),
    ):
        pytest.fail("a context exit released possible POST")


def _crash_while_interlock_held(directory: Path, host: ServingHost) -> None:
    control = _Fixture(directory, host).control
    with (
        patch.object(os, "fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)),
        _acquire(control, False),
    ):
        os._exit(17)


def test_crash_before_exit_keeps_the_prearmed_hold(owner_fixture: _Fixture) -> None:
    # A fresh child inherits no lock or open descriptor and only writes fixture files.
    child = multiprocessing.get_context("spawn").Process(
        target=_crash_while_interlock_held, args=(owner_fixture.directory, owner_fixture.host)
    )
    child.start()
    try:
        child.join(timeout=10)
        assert child.exitcode == 17
    finally:
        if child.is_alive():
            child.terminate()
            child.join(timeout=5)
        child.close()
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
        _acquire(owner_fixture.new_control(), False),
    ):
        pytest.fail("a crash released the prearmed hold")


@pytest.mark.parametrize(
    "tamper", ["loose-directory", "loose-lock", "missing-state", "symlink-state"]
)
def test_owner_path_and_state_tamper_denied(owner_fixture: _Fixture, tamper: str) -> None:
    directory = owner_fixture.directory
    if tamper == "loose-directory":
        directory.chmod(0o755)
    elif tamper == "loose-lock":
        (directory / "dispatch.lock").chmod(0o640)
    elif tamper == "missing-state":
        (directory / "dispatch.state").unlink()
    else:
        (directory / "dispatch.state").unlink()
        alternate = directory / "alternate"
        alternate.write_bytes(b"-\n")
        (directory / "dispatch.state").symlink_to(alternate)
    with pytest.raises(OllamaControlError), _acquire(owner_fixture.control, False):
        pytest.fail("tampered guard permitted serving")
    assert not owner_fixture.protection_exits


def test_directory_under_unrelated_uid_is_untrusted(
    owner_fixture: _Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = owner_fixture.directory.parent.stat()
    actual_fstat = os.fstat
    unrelated_uid = os.geteuid() + 1

    def spoof_parent_owner(fd: int) -> os.stat_result:
        descriptor_stat = actual_fstat(fd)
        if (descriptor_stat.st_dev, descriptor_stat.st_ino) != (parent.st_dev, parent.st_ino):
            return descriptor_stat
        fields = list(descriptor_stat)
        fields[0] = 0o40755
        fields[4] = unrelated_uid
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", spoof_parent_owner)
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_path_untrusted"),
        _acquire(owner_fixture.control, False),
    ):
        pytest.fail("an unrelated owner could replace a trusted directory path")


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda lease: replace(lease, local_egress_enforced=False), id="egress"),
        pytest.param(lambda lease: replace(lease, listener_and_runners_bound=False), id="runner"),
        pytest.param(lambda lease: replace(lease, incarnation_sha256="0" * 64), id="incarnation"),
        pytest.param(lambda lease: replace(lease, model_digest="0" * 64), id="model"),
        pytest.param(lambda lease: replace(lease, origin="https://different.invalid"), id="origin"),
    ],
)
def test_external_attestation_must_match_exact_runtime(
    owner_fixture: _Fixture, change: Callable[[OllamaHostLease], OllamaHostLease]
) -> None:
    owner_fixture.change_binding = change
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_lease_unverified"),
        _acquire(owner_fixture.control, False),
    ):
        pytest.fail("mismatched site proof permitted serving")


def test_writable_model_store_does_not_pass_positive_platform_proof(
    owner_fixture: _Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_flag=0))
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_store_writable"),
        _acquire(owner_fixture.control, False),
    ):
        pytest.fail("a writable store passed")
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
        _acquire(owner_fixture.new_control(), False),
    ):
        pytest.fail("a failed preflight erased a durable hold")


def test_unconfigured_runtime_fails_closed(owner_fixture: _Fixture) -> None:
    unconfigured = OllamaOwnerControl(owner_fixture.directory, owner_fixture.host)
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_unconfigured"),
        _acquire(unconfigured, False),
    ):
        pytest.fail("OS lock alone permitted serving")
    with _acquire(owner_fixture.control, False):
        pass


def test_verified_owner_drain_does_not_clear_failed_or_wrong_settlement(
    owner_fixture: _Fixture,
) -> None:
    control = owner_fixture.control
    with _acquire(control, True):
        pass
    wrong = replace(_TARGET, lease=replace(_TARGET.lease, fence="1" * 32))
    publisher = Mock(return_value=BrokerStatus.BUSY)
    result = control.settle_drained(
        wrong, completion_id="finish-a", deadline=_deadline(), settle=publisher
    )
    assert result is BrokerStatus.RECOVERY_UNVERIFIED
    publisher.assert_not_called()
    result = control.settle_drained(
        _TARGET, completion_id="finish-a", deadline=_deadline(), settle=publisher
    )
    assert result is BrokerStatus.BUSY
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
        _acquire(control, False),
    ):
        pytest.fail("uncommitted settlement allowed redispatch")
    publisher.return_value = BrokerStatus.DRAINED
    result = control.settle_drained(
        _TARGET, completion_id="finish-a", deadline=_deadline(), settle=publisher
    )
    assert result is BrokerStatus.DRAINED
    publisher.assert_called_with(_TARGET)
    assert (owner_fixture.directory / "dispatch.state").read_bytes().endswith(b":r\n")
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_attempt_settled"),
        _acquire(owner_fixture.new_control(), False),
    ):
        pytest.fail("a settled completion reached the matching owner protector again")


def test_recovery_requires_verified_exact_replay_and_durable_broker_success(
    owner_fixture: _Fixture,
) -> None:
    control = owner_fixture.control
    with _acquire(control, True):
        pass
    broker = Mock(spec=SqlLocalModelAdmissionBroker)
    broker.recover_uncertain.return_value = BrokerStatus.RECOVERED
    with pytest.raises(OllamaControlError, match="ollama_owner_recovery_host_held"):
        control.recover_uncertain(broker, _TARGET, recovery_id="recover-a", deadline=_deadline())
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
        _acquire(control, False),
    ):
        pytest.fail("broker status alone erased an unverified hold")

    def _recover(_: AdmissionLease, *, recovery_id: str, deadline: float) -> BrokerStatus:
        with control.verify_recovery(
            target=_TARGET, recovery_id=recovery_id, deadline=deadline
        ) as proof:
            return broker.expected if proof is not None else BrokerStatus.RECOVERY_UNVERIFIED

    broker.recover_uncertain.side_effect = _recover
    broker.expected = BrokerStatus.BUSY
    deadline = _deadline()
    assert (
        control.recover_uncertain(broker, _TARGET, recovery_id="recover-a", deadline=deadline)
        is BrokerStatus.BUSY
    )
    broker.expected = BrokerStatus.RECOVERY_REPLAYED
    assert (
        control.recover_uncertain(broker, _TARGET, recovery_id="recover-b", deadline=_deadline())
        is BrokerStatus.RECOVERY_UNVERIFIED
    )
    owner_fixture.proof_enabled = False
    assert (
        control.recover_uncertain(broker, _TARGET, recovery_id="recover-a", deadline=deadline)
        is BrokerStatus.RECOVERY_UNVERIFIED
    )
    owner_fixture.proof_enabled = True
    assert (
        control.recover_uncertain(broker, _TARGET, recovery_id="recover-a", deadline=deadline)
        is BrokerStatus.RECOVERY_REPLAYED
    )
    assert (owner_fixture.directory / "dispatch.state").read_bytes().endswith(b":r\n")
    assert (
        control.recover_uncertain(broker, _TARGET, recovery_id="recover-a", deadline=deadline)
        is BrokerStatus.RECOVERY_REPLAYED
    )
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_attempt_settled"),
        _acquire(owner_fixture.new_control(), False),
    ):
        pytest.fail("a recovered attempt reached the matching owner protector again")


@pytest.mark.usefixtures("simulated_read_only")
def test_prepared_provider_connects_real_submission_signal_to_the_native_fence(
    fixture_store: _ProviderFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fixture = fixture_store
    case = _Case(monkeypatch, fixture)
    case.chat_ready()
    lease = fixture.lease
    directory = tmp_path.resolve() / "owner-route"
    directory.mkdir(mode=0o700)
    target = replace(_TARGET, runtime_incarnation_sha256=lease.incarnation_sha256)
    host = ServingHost(
        target.lease.host_id,
        lease.origin,
        lease.address,
        lease.certificate_sha256,
        lease.model_root,
    )
    monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))

    def protect(
        actual: DrainRecoveryTarget,
        origin: str,
        tag: str,
        model: ObservedModel,
        deadline: float,
        submitted: Callable[[], bool],
    ) -> AbstractContextManager[OllamaHostLease]:
        assert actual == target
        assert (directory / "dispatch.state").read_bytes().endswith(b":-\n")
        return case._acquire(origin, tag, model, deadline, submitted)

    control = OllamaOwnerControl(directory, host, protect_runtime=protect)
    control.initialize()
    provider = ControlledOllama(
        origin=host.origin,
        address=host.address,
        certificate_sha256=host.certificate_sha256,
        model_root=host.model_root,
        acquire_host_control=control.bind(target),
    )
    with provider.prepare(tag=lease.tag, expected=case.model, valid_until=_deadline()) as prepare:
        raw = case.serve(prepare)
    assert b"private reasoning" not in raw
    assert case.released == 1 and case.protection_active
    with (
        pytest.raises(OllamaControlError, match="ollama_owner_runtime_held"),
        provider.prepare(tag=lease.tag, expected=case.model, valid_until=_deadline()),
    ):
        pytest.fail("successful HTTP completion released the native fence")
