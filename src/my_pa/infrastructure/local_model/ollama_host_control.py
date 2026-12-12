"""Owner-local dispatch fencing for the controlled Ollama provider.

The state belongs on a local filesystem accessible only to the configured
service owner. It is an interlock, not the canonical admission/result ledger.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_policy import ObservedModel
from my_pa.infrastructure.local_model.ollama_artifacts import (
    OllamaControlError,
    remaining,
    valid_model,
)
from my_pa.infrastructure.local_model.ollama_controlled import OllamaHostLease
from my_pa.infrastructure.persistence.local_model_admission import (
    BrokerStatus,
    DrainRecoveryTarget,
    RuntimeDrainKind,
    SqlLocalModelAdmissionBroker,
    VerifiedDrainRecovery,
    VerifyDrainRecovery,
)

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
_HASH = re.compile(r"[a-f0-9]{64}")
_FENCE = re.compile(r"[a-f0-9]{32}")
_DIGEST_BYTES = rb"[a-f0-9]{64}"
_OPERATION_PROOF = _DIGEST_BYTES + rb":" + _DIGEST_BYTES
_RECORD = re.compile(
    _DIGEST_BYTES
    + rb":(?:-|c:"
    + _OPERATION_PROOF
    + rb":[pcdr]|r:"
    + _OPERATION_PROOF
    + rb"(?::"
    + _OPERATION_PROOF
    + rb")?:[pcr])\n"
)
_MAX_RECORD_BYTES = 329
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_LOCK = "dispatch.lock"
_STATE = "dispatch.state"
_IDLE = b"-\n"

AcquireHostControl = Callable[
    [str, str, ObservedModel, float, Callable[[], bool]],
    AbstractContextManager[OllamaHostLease],
]
ProtectRuntime = Callable[
    [DrainRecoveryTarget, str, str, ObservedModel, float, Callable[[], bool]],
    AbstractContextManager[OllamaHostLease],
]


@dataclass(frozen=True, slots=True, repr=False)
class ServingHost:
    host_id: str
    origin: str
    address: str
    certificate_sha256: str
    model_root: Path


def _sealed_directory(path: Path) -> int:
    """Open by descriptor without following aliases, including in the ancestry."""
    if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
        raise OllamaControlError("ollama_owner_path_invalid")
    fd = os.open("/", _DIRECTORY)
    try:
        for name in path.parts[1:]:
            ancestor = os.fstat(fd)
            trusted_owner = ancestor.st_uid in (0, os.geteuid())
            writable_by_others = ancestor.st_mode & 0o022
            sticky_root = ancestor.st_uid == 0 and ancestor.st_mode & stat.S_ISVTX
            if not trusted_owner or (writable_by_others and not sticky_root):
                raise OllamaControlError("ollama_owner_path_untrusted")
            child = os.open(name, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _owner_file(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise OllamaControlError("ollama_owner_state_untrusted")


def _load(directory: int) -> bytes:
    fd = os.open(_STATE, _READ, dir_fd=directory)
    try:
        _owner_file(fd)
        record = os.read(fd, _MAX_RECORD_BYTES + 1)
        if record != _IDLE and not _RECORD.fullmatch(record):
            raise OllamaControlError("ollama_owner_state_invalid")
        return record
    finally:
        os.close(fd)


def _store(directory: int, record: bytes) -> None:
    temporary = ".dispatch-" + uuid4().hex
    try:
        fd = os.open(temporary, _CREATE, 0o600, dir_fd=directory)
        try:
            _owner_file(fd)
            if os.write(fd, record) != len(record):
                raise OllamaControlError("ollama_owner_state_incomplete")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, _STATE, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def _fingerprint(target: DrainRecoveryTarget) -> bytes:
    data = json.dumps(asdict(target), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("ascii")).hexdigest().encode("ascii")


def _operation_key(recovery_id: str) -> bytes:
    return hashlib.sha256(recovery_id.encode("ascii")).hexdigest().encode("ascii")


def _operation_prefix(
    fingerprint: bytes, purpose: Literal["completion", "recovery"], operation_id: str
) -> bytes:
    tag = b"c" if purpose == "completion" else b"r"
    return fingerprint + b":" + tag + b":" + _operation_key(operation_id) + b":"


def _proof_key(proof: VerifiedDrainRecovery) -> bytes:
    data = json.dumps(
        [proof.operator_id, proof.evidence_sha256, proof.kind.value],
        separators=(",", ":"),
    )
    return hashlib.sha256(data.encode("ascii")).hexdigest().encode("ascii")


class OllamaOwnerControl:
    """Combine an owner runtime boundary with OS-locked, durable dispatch state.

    The platform protector must independently verify current broker ownership
    and enforce the attested listener, egress, model-store and runner invariants.
    It must retain those controls while a durable hold exists, even if this
    client dies. A cooperating file lock cannot establish either invariant.

    The independent drain verifier authenticates the current operator and
    proves the exact attempt ended and can never submit later. Stock Ollama
    inventory and an HTTP terminal message cannot provide that proof. Neither
    facility is implicitly configured by creating this control.
    """

    def __init__(
        self,
        directory: Path,
        host: ServingHost,
        *,
        protect_runtime: ProtectRuntime | None = None,
        prove_drain: VerifyDrainRecovery | None = None,
    ) -> None:
        self._directory = directory
        self._host = host
        self._protect_runtime = protect_runtime
        self._prove_drain = prove_drain

    @contextmanager
    def _locked(self, *, initialize: bool = False) -> Iterator[int]:
        try:
            directory = _sealed_directory(self._directory)
            try:
                info = os.fstat(directory)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise OllamaControlError("ollama_owner_directory_untrusted")
                flags = _CREATE if initialize else _READ
                lock = os.open(_LOCK, flags, 0o600, dir_fd=directory)
                try:
                    _owner_file(lock)
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise OllamaControlError("ollama_owner_busy") from None
                    opened = os.fstat(lock)
                    named = os.stat(_LOCK, dir_fd=directory, follow_symlinks=False)
                    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
                        raise OllamaControlError("ollama_owner_lock_changed")
                    yield directory
                finally:
                    os.close(lock)
            finally:
                os.close(directory)
        except OSError:
            raise OllamaControlError("ollama_owner_io_failed") from None

    def initialize(self) -> None:
        """Set up an empty dedicated control directory once before any serving."""
        with self._locked(initialize=True) as directory:
            try:
                os.stat(_STATE, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                _store(directory, _IDLE)
            else:
                raise OllamaControlError("ollama_owner_state_already_exists")

    def _match_target(self, target: DrainRecoveryTarget) -> bytes:
        if (
            target.lease.host_id != self._host.host_id
            or not _NAME.fullmatch(target.lease.host_id)
            or not _NAME.fullmatch(target.lease.request_id)
            or not _NAME.fullmatch(target.lease.consumer_id)
            or not _FENCE.fullmatch(target.lease.fence)
            or not _HASH.fullmatch(target.intent_sha256)
            or not _HASH.fullmatch(target.runtime_incarnation_sha256)
        ):
            raise OllamaControlError("ollama_owner_target_invalid")
        return _fingerprint(target)

    def bind(self, target: DrainRecoveryTarget) -> AcquireHostControl:
        """Bind the existing ControlledOllama callback to one exact broker attempt."""
        fingerprint = self._match_target(target)

        @contextmanager
        def acquire(
            origin: str,
            tag: str,
            expected: ObservedModel,
            deadline: float,
            may_have_submitted: Callable[[], bool],
        ) -> Iterator[OllamaHostLease]:
            with self._locked() as directory:
                if origin != self._host.origin or self._protect_runtime is None:
                    raise OllamaControlError("ollama_owner_unconfigured")
                state = _load(directory)
                if state != _IDLE and not state.endswith(b":r\n"):
                    raise OllamaControlError("ollama_owner_runtime_held")
                if state.startswith(fingerprint + b":"):
                    raise OllamaControlError("ollama_owner_attempt_settled")
                if (
                    not expected.local
                    or expected.runtime != "0.24.0"
                    or not valid_model(tag, expected.digest)
                ):
                    raise OllamaControlError("ollama_owner_model_unverified")
                remaining(deadline)
                _store(directory, fingerprint + b":-\n")
                with self._protect_runtime(
                    target,
                    origin,
                    tag,
                    expected,
                    deadline,
                    may_have_submitted,
                ) as lease:
                    self._verify_lease(lease, target, tag, expected, deadline)
                    yield lease
                # Setup, failed cleanup, interruption and process death leave
                # the prearmed hold behind. True or ambiguous submission does too.
                if may_have_submitted() is False:
                    _store(directory, state)

        return acquire

    def _verify_lease(
        self,
        lease: OllamaHostLease,
        target: DrainRecoveryTarget,
        tag: str,
        expected: ObservedModel,
        deadline: float,
    ) -> None:
        host = self._host
        if (
            type(lease) is not OllamaHostLease
            or lease.origin != host.origin
            or lease.address != host.address
            or lease.certificate_sha256 != host.certificate_sha256
            or not _HASH.fullmatch(host.certificate_sha256)
            or lease.model_root != host.model_root
            or lease.tag != tag
            or lease.model_digest != expected.digest
            or lease.incarnation_sha256 != target.runtime_incarnation_sha256
            or lease.local_egress_enforced is not True
            or lease.backing_store_immutable is not True
            or lease.listener_and_runners_bound is not True
            or not deadline <= lease.valid_until < float("inf")
        ):
            raise OllamaControlError("ollama_owner_lease_unverified")
        model = _sealed_directory(host.model_root)
        try:
            if not os.fstatvfs(model).f_flag & os.ST_RDONLY:
                raise OllamaControlError("ollama_owner_store_writable")
        finally:
            os.close(model)
        remaining(deadline)

    @contextmanager
    def _verified(
        self,
        directory: int,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
        *,
        purpose: Literal["completion", "recovery"],
    ) -> Iterator[VerifiedDrainRecovery | None]:
        fingerprint = self._match_target(target)
        prior = _load(directory)
        if (
            self._prove_drain is None
            or not _NAME.fullmatch(recovery_id)
            or not prior.startswith(fingerprint + b":")
        ):
            yield None
            return
        operation = _operation_prefix(fingerprint, purpose, recovery_id)
        prearmed = fingerprint + b":-\n"
        completion = fingerprint + b":c:"
        denied = prior.startswith(completion) and prior.endswith(b":d\n")
        can_recover = denied and purpose == "recovery"
        same_operation = prior.startswith(operation) and not denied
        if prior != prearmed and not (same_operation or can_recover):
            yield None
            return
        remaining(deadline)
        started = time.monotonic()
        with self._prove_drain(target=target, recovery_id=recovery_id, deadline=deadline) as proof:
            remaining(deadline)
            if (
                type(proof) is not VerifiedDrainRecovery
                or proof.target != target
                or proof.recovery_id != recovery_id
                or not _NAME.fullmatch(proof.operator_id)
                or not _HASH.fullmatch(proof.evidence_sha256)
                or type(proof.kind) is not RuntimeDrainKind
                or not started <= proof.verified_at <= time.monotonic()
            ):
                yield None
                return
            proved = operation + _proof_key(proof)
            if can_recover:
                # Keep the denied completion's operation and proof digests in
                # the recovery record. No completion may reopen this attempt.
                proved += b":" + prior[len(completion) : -3]
            elif prior != prearmed:
                if not prior.startswith(proved + b":"):
                    yield None
                    return
                proved = prior[:-3]
            resolving = prior != proved + b":r\n"
            if resolving:
                _store(directory, proved + b":p\n")
            remaining(deadline)
            yield proof
        if resolving:
            # The broker can report committed even after a verifier cleanup
            # error. Only a positively completed owner scope allows release.
            remaining(deadline)
            _store(directory, proved + b":c\n")

    @contextmanager
    def verify_recovery(
        self, *, target: DrainRecoveryTarget, recovery_id: str, deadline: float
    ) -> Iterator[VerifiedDrainRecovery | None]:
        """Broker verifier. A durable proof marker remains if commit is ambiguous."""
        with (
            self._locked() as directory,
            self._verified(directory, target, recovery_id, deadline, purpose="recovery") as proof,
        ):
            yield proof

    def recover_uncertain(
        self,
        broker: SqlLocalModelAdmissionBroker,
        target: DrainRecoveryTarget,
        *,
        recovery_id: str,
        deadline: float,
    ) -> Reason | BrokerStatus:
        """Release the host hold only after the broker commits exact recovery."""
        fingerprint = self._match_target(target)
        if not _NAME.fullmatch(recovery_id):
            return BrokerStatus.RECOVERY_UNVERIFIED
        result = broker.recover_uncertain(target.lease, recovery_id=recovery_id, deadline=deadline)
        if result is BrokerStatus.RECOVERED or result is BrokerStatus.RECOVERY_REPLAYED:
            with self._locked() as directory:
                state = _load(directory)
                operation = _operation_prefix(fingerprint, "recovery", recovery_id)
                if state.startswith(operation):
                    if state.endswith(b":c\n"):
                        # Permit exact response-loss replay without retaining
                        # more than the latest completed local hold.
                        _store(directory, state[:-2] + b"r\n")
                    elif not state.endswith(b":r\n"):
                        raise OllamaControlError("ollama_owner_recovery_host_held")
                elif state.startswith(fingerprint + b":"):
                    raise OllamaControlError("ollama_owner_recovery_host_held")
        return result

    def settle_drained(
        self,
        target: DrainRecoveryTarget,
        *,
        completion_id: str,
        deadline: float,
        settle: Callable[[DrainRecoveryTarget], Reason | BrokerStatus],
    ) -> Reason | BrokerStatus:
        """Settle the exact attempt via the trusted, already-wired broker callback.

        The callback publishes only through the existing fenced receipt path
        and returns success after that transaction commits. The authenticated
        completion identity stays committed across both rollover and cleanup
        error. An exact replay can recheck the commitment but cannot publish
        a second result. Return FENCE_LOST only from the existing broker's
        definitive no-publication outcome for this exact lease and intent. A
        cleanly verified denial can proceed to independently authorized recovery;
        a transport/driver exception or unconfirmed cleanup cannot.
        """
        with self._locked() as directory:
            with self._verified(
                directory, target, completion_id, deadline, purpose="completion"
            ) as proof:
                if proof is None:
                    return BrokerStatus.RECOVERY_UNVERIFIED
                result = settle(target)
            completed = result is BrokerStatus.DRAINED or result is BrokerStatus.REPLAYED
            denied = result is BrokerStatus.FENCE_LOST
            if completed or denied:
                state = _load(directory)
                operation = _operation_prefix(
                    self._match_target(target), "completion", completion_id
                )
                if not state.startswith(operation):
                    raise OllamaControlError("ollama_owner_completion_host_held")
                if state.endswith(b":c\n"):
                    remaining(deadline)
                    _store(directory, state[:-2] + (b"d\n" if denied else b"r\n"))
                elif not state.endswith(b":r\n"):
                    raise OllamaControlError("ollama_owner_completion_host_held")
            return result
