"""Manually execute one owner-authorized, already admitted typed judgment."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from threading import current_thread
from time import monotonic
from typing import Literal

from sqlalchemy import Connection, select

from my_pa.contracts.local_model import (
    LocalModelError,
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedJudgeResult,
    RoutedOutputContract,
)
from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import (
    Mode,
    ObservedModel,
    ProfileKey,
    Role,
    RoutePolicy,
    Status,
    Task,
)
from my_pa.infrastructure.local_model.ollama import (
    _ROUTED_MAX_TEXT_BYTES,
    OllamaLocalModel,
    OllamaServingIdentity,
    PinnedOllamaResponse,
    PinOllamaModel,
    _bounded_text_bytes,
    _encode_output_schema,
    _strict_object,
)
from my_pa.infrastructure.local_model.ollama_artifacts import remaining
from my_pa.infrastructure.local_model.ollama_controlled import ControlledOllama, OllamaHostLease
from my_pa.infrastructure.local_model.ollama_host_control import (
    _NAME,
    OllamaOwnerControl,
    ServingHost,
)
from my_pa.infrastructure.persistence.local_model_admission import (
    _REQUESTS,
    AdmissionLease,
    BrokerStatus,
    DrainRecoveryTarget,
    SqlLocalModelAdmissionBroker,
    _now_ms,
    _pending,
    _recovery_read_committed,
    _State,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    CurrentExecutionScope,
    DomainResultReference,
    ExecutionReceiptError,
    ReceiptRejection,
    _verify_current,
    find_completed_local_model_result,
    settle_local_model_result,
)

ReadOwnerScope = Callable[
    [Connection, ExecutionIdentity, RoutedJudgeRequest], CurrentExecutionScope | None
]


@dataclass(frozen=True, slots=True)
class AdmittedJudgment:
    """The actual routed result and its one-shot, in-scope settlement capability."""

    output: RoutedJudgeResult = field(repr=False)
    settle: Callable[[Callable[[Connection], DomainResultReference]], Reason | BrokerStatus] = (
        field(repr=False)
    )


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


class AdmittedOllama:
    """Compose native Ollama and canonical broker/receipt actions without wiring a caller.

    Use only with the actual broker and owner controller for the fixed host.
    The controller must independently enforce current broker ownership and the
    local listener, egress, immutable store and protected-drain constraints.
    Positive evidence is never inferred from Ollama responses or hashes alone.

    The owner scope reader must verify processing rights and the complete
    proposed text against exact source versions and evidence on its supplied
    short transaction. It must not perform external I/O. The existing fenced
    receipt writer must use the publication transaction with the owner's grant
    and source/version locks retained through its commit.
    """

    def __init__(
        self,
        broker: SqlLocalModelAdmissionBroker,
        owner: OllamaOwnerControl,
        host: ServingHost,
        *,
        policy: RoutePolicy,
        outputs: Mapping[ProfileKey, RoutedOutputContract],
        timeout_s: float,
    ) -> None:
        if broker._host_id != host.host_id:
            raise ValueError("admitted_ollama_host_mismatch")
        self._broker = broker
        self._owner = owner
        self._host = host
        self._policy = policy
        self._outputs = {
            profile: replace(
                contract,
                schema=_strict_object(_encode_output_schema(contract), "routed_schema_invalid"),
            )
            for profile, contract in outputs.items()
        }
        self._timeout_s = timeout_s
        self._preparation_target: ContextVar[DrainRecoveryTarget | None] = ContextVar(
            "admitted_ollama_preparation", default=None
        )
        self._transport = ControlledOllama(
            origin=host.origin,
            address=host.address,
            certificate_sha256=host.certificate_sha256,
            model_root=host.model_root,
            acquire_host_control=self._acquire,
        )

    @contextmanager
    def _acquire(
        self,
        origin: str,
        tag: str,
        expected: ObservedModel,
        deadline: float,
        may_have_submitted: Callable[[], bool],
    ) -> Iterator[OllamaHostLease]:
        target = self._preparation_target.get()
        if target is None:
            raise LocalModelUnavailable("admitted_ollama_owner_scope_missing")
        bound = self._owner.bind(target)
        with bound(origin, tag, expected, deadline, may_have_submitted) as owner_lease:
            self._preparation_target.set(None)
            yield owner_lease

    @contextmanager
    def _prepare(
        self, target: DrainRecoveryTarget, identity: ExecutionIdentity, deadline: float
    ) -> Iterator[PinOllamaModel]:
        with ExitStack() as scope:
            token = self._preparation_target.set(target)
            try:
                prepared = scope.enter_context(
                    self._transport.prepare(
                        tag=identity.qualified.model.tag,
                        expected=identity.observed,
                        valid_until=deadline,
                    )
                )
            finally:
                self._preparation_target.reset(token)
            yield prepared

    def _validate(
        self, identity: ExecutionIdentity, request: RoutedJudgeRequest, attempt_id: str
    ) -> str:
        remaining(request.deadline)
        profile = self._policy.profiles.get(request.route.profile.task)
        if profile is None:
            raise LocalModelUnavailable("admitted_ollama_profile_missing")
        text_bound = min(profile.context_tokens - profile.output_tokens, _ROUTED_MAX_TEXT_BYTES)
        text_bytes = _bounded_text_bytes(request.system, text_bound)
        if text_bytes + _bounded_text_bytes(request.user, text_bound) > text_bound:
            raise LocalModelUnavailable("admitted_ollama_input_bound")
        route = self._policy.decide(request.route)
        selected = route.reviewer if request.role is Role.INDEPENDENT else route.selected
        output = self._outputs.get(request.route.profile)
        if (
            identity.mode is not Mode.ACTIVE
            or identity.request != request.route
            or request.role is not identity.role
            or request.role is Role.EMBEDDING
            or request.route.profile.task is Task.VISUAL_OBSERVATION
            or request.image is not None
            or request.authorization_sha256 != identity.authorization_sha256
            or route.status is not Status.ROUTED
            or selected != identity.qualified
            or self._policy.observed.get(identity.qualified.model.tag) != identity.observed
            or output is None
            or _canonical_digest(dict(output.schema)) != identity.schema_sha256
            or _canonical_digest((request.prompt_version, request.system)) != identity.prompt_sha256
            or _canonical_digest(request.user) != identity.payload_sha256
        ):
            raise LocalModelUnavailable("admitted_ollama_identity_mismatch")
        return derive_execution_keys(
            identity,
            current_authorization_sha256=request.authorization_sha256,
            attempt_id=attempt_id,
        ).attempt_key

    def _owned_deadline(self, connection: Connection, target: DrainRecoveryTarget) -> float:
        lease = target.lease
        columns = _REQUESTS.c
        anchored = monotonic()
        current = _now_ms(connection)
        row = (
            connection.execute(
                select(_REQUESTS).where(
                    self._broker._owned(lease),
                    columns.state == _State.RESERVED,
                    columns.intent_sha256 == target.intent_sha256,
                    columns.runtime_incarnation_sha256 == target.runtime_incarnation_sha256,
                    columns.deadline_ms > current,
                    columns.expires_at_ms > current,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None or _pending(row).required != lease.capacity:
            raise LocalModelUnavailable("admitted_ollama_lease_mismatch")
        return anchored + (min(lease.expires_at_ms, lease.deadline_ms) - current) / 1000

    def _current_deadline(
        self,
        target: DrainRecoveryTarget,
        identity: ExecutionIdentity,
        request: RoutedJudgeRequest,
        read_owner_scope: ReadOwnerScope,
        verify_domain_result: Callable[[Connection, DomainResultReference], bool],
        deadline: float,
    ) -> tuple[float, bool]:
        remaining(deadline)
        with self._broker._transaction() as connection:
            if not _recovery_read_committed(connection, deadline):
                raise LocalModelUnavailable("admitted_ollama_broker_isolation")
            owned_deadline = self._owned_deadline(connection, target)
            cached = find_completed_local_model_result(
                connection,
                identity,
                attempt_id=target.lease.request_id,
                read_current_scope=lambda active: read_owner_scope(active, identity, request),
                verify_domain_result=verify_domain_result,
            )
            owned_deadline = min(owned_deadline, self._owned_deadline(connection, target))
        deadline = min(deadline, owned_deadline)
        remaining(deadline)
        return deadline, cached is not None

    @contextmanager
    def invoke_admitted(
        self,
        lease: AdmissionLease,
        identity: ExecutionIdentity,
        request: RoutedJudgeRequest,
        *,
        attempt_id: str,
        runtime_incarnation_sha256: str,
        completion_id: str,
        read_owner_scope: ReadOwnerScope,
        verify_domain_result: Callable[[Connection, DomainResultReference], bool],
    ) -> Iterator[AdmittedJudgment]:
        """Yield one typed text judgment after closing the native prepare scope.

        The caller can validate and seal it before calling its in-scope
        settlement capability. An abandoned or ambiguous submitted attempt
        stays held for independently verified recovery. Check authorized
        receipt reuse before reserving; a reuse observed here denies dispatch
        without creating or releasing a reservation. Visual inputs have a
        separate owner binding and are outside this text composition.
        """
        if lease.request_id != attempt_id or lease.host_id != self._host.host_id:
            raise LocalModelUnavailable("admitted_ollama_lease_mismatch")
        if not _NAME.fullmatch(completion_id):
            raise LocalModelUnavailable("admitted_ollama_completion_invalid")
        possibly_submitted = False
        reused = False
        acknowledged = False
        settlement_open = False
        settlement_attempted = False
        thread = current_thread()
        try:
            intent = self._validate(identity, request, attempt_id)
            target = DrainRecoveryTarget(lease, intent, runtime_incarnation_sha256)
            deadline, reused = self._current_deadline(
                target, identity, request, read_owner_scope, verify_domain_result, request.deadline
            )
            if reused:
                raise LocalModelUnavailable("admitted_ollama_result_reused")
            with self._prepare(target, identity, deadline) as prepared:

                def pin(
                    *,
                    origin: str,
                    endpoint: Literal["/api/chat", "/api/embed"],
                    tag: str,
                    expected: ObservedModel,
                    deadline: float,
                    response_limit: int,
                    request_bytes: Callable[[OllamaServingIdentity], bytes],
                ) -> PinnedOllamaResponse:
                    def release(serving: OllamaServingIdentity) -> bytes:
                        nonlocal possibly_submitted, reused
                        current_deadline, reused = self._current_deadline(
                            target,
                            identity,
                            request,
                            read_owner_scope,
                            verify_domain_result,
                            deadline,
                        )
                        if reused:
                            raise LocalModelUnavailable("admitted_ollama_result_reused")
                        data = request_bytes(serving)
                        remaining(current_deadline)
                        possibly_submitted = True
                        return data

                    return prepared(
                        origin=origin,
                        endpoint=endpoint,
                        tag=tag,
                        expected=expected,
                        deadline=deadline,
                        response_limit=response_limit,
                        request_bytes=release,
                    )

                adapter = OllamaLocalModel(
                    base_url=self._host.origin,
                    embed_model=self._policy.incumbent_embedding_tag,
                    judge_model=self._policy.incumbent_primary_tag,
                    timeout_s=self._timeout_s,
                    routed_policy=self._policy,
                    routed_outputs=self._outputs,
                    pin_model=pin,
                )
                try:
                    output = adapter.judge_routed(
                        replace(request, deadline=deadline),
                        current_authorization_sha256=identity.authorization_sha256,
                    )
                except LocalModelError:
                    output = None
            if reused:
                raise LocalModelUnavailable("admitted_ollama_result_reused")
            if output is None:
                raise LocalModelUnavailable("admitted_ollama_result_unavailable")
            remaining(deadline)

            def settle(
                write_domain_result: Callable[[Connection], DomainResultReference],
            ) -> Reason | BrokerStatus:
                nonlocal acknowledged, settlement_attempted
                if not settlement_open or settlement_attempted or current_thread() is not thread:
                    raise LocalModelUnavailable("admitted_ollama_settlement_closed")
                settlement_attempted = True
                wrote_result = False

                def publish(current: DrainRecoveryTarget) -> Reason | BrokerStatus:
                    remaining(deadline)
                    scope_denial: ExecutionReceiptError | None = None

                    def current_scope(connection: Connection) -> CurrentExecutionScope | None:
                        nonlocal scope_denial
                        if not _recovery_read_committed(connection, deadline):
                            raise LocalModelUnavailable("admitted_ollama_broker_isolation")
                        scope = read_owner_scope(connection, identity, request)
                        if not connection.in_transaction():
                            raise LocalModelUnavailable("admitted_ollama_transaction_closed")
                        try:
                            _verify_current(identity, scope)
                        except ExecutionReceiptError as error:
                            scope_denial = error
                            raise
                        return scope

                    def write(connection: Connection) -> DomainResultReference:
                        nonlocal wrote_result
                        reference = write_domain_result(connection)
                        wrote_result = True
                        return reference

                    try:
                        return settle_local_model_result(
                            self._broker,
                            current.lease,
                            identity,
                            read_current_scope=current_scope,
                            write_domain_result=write,
                            verify_domain_result=verify_domain_result,
                        )
                    except ExecutionReceiptError as error:
                        if error is scope_denial and error.reason is ReceiptRejection.SCOPE_CHANGED:
                            # The exact owner-scope denial escaped the broker's
                            # transaction. Nothing from this settlement committed.
                            return BrokerStatus.FENCE_LOST
                        raise

                try:
                    result = self._owner.settle_drained(
                        target, completion_id=completion_id, deadline=deadline, settle=publish
                    )
                except Exception:
                    raise LocalModelUnavailable("admitted_ollama_settlement_unavailable") from None
                acknowledged = result is BrokerStatus.DRAINED or result is BrokerStatus.REPLAYED
                if result is BrokerStatus.DRAINED and not wrote_result:
                    # The broker settled this lease against a current prior
                    # receipt. Its output cannot stand for the sealed winner.
                    return BrokerStatus.REPLAYED
                return result

            settlement_open = True
            yield AdmittedJudgment(output, settle)
        except Exception:
            reason = "admitted_ollama_result_reused" if reused else "admitted_ollama_unavailable"
            raise LocalModelUnavailable(reason) from None
        finally:
            settlement_open = False
            if possibly_submitted and not acknowledged:
                self._record_uncertain(lease)

    def _record_uncertain(self, lease: AdmissionLease) -> None:
        # The independently durable native hold stays active if the DB is unavailable.
        with suppress(Exception):
            self._broker.settle(lease, confirmed_drained=False)
