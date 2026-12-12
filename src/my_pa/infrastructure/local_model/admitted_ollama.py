"""Execute one owner-authorized, already admitted typed Ollama request."""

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
    RoutedEmbedRequest,
    RoutedEmbedResult,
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
    _ROUTED_MAX_BATCH,
    _ROUTED_MAX_TEXT_BYTES,
    _ROUTED_MAX_VECTOR_DIMENSIONS,
    DEFAULT_MAX_EMBED_CHARS,
    OllamaLocalModel,
    OllamaServingIdentity,
    PinnedOllamaResponse,
    PinOllamaModel,
    _bounded_text_bytes,
    _bounded_tuple,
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

_STOCK_ROUTER_PREFIX = "stock-observed-v1-"

ReadOwnerScope = Callable[
    [Connection, ExecutionIdentity, RoutedJudgeRequest], CurrentExecutionScope | None
]
ReadEmbeddingOwnerScope = Callable[
    [Connection, ExecutionIdentity, RoutedEmbedRequest], CurrentExecutionScope | None
]
_ScopeReader = Callable[[Connection], CurrentExecutionScope | None]
_Settle = Callable[[Callable[[Connection], DomainResultReference]], Reason | BrokerStatus]


@dataclass(frozen=True, slots=True)
class AdmittedJudgment:
    """The actual routed result and its one-shot, in-scope settlement capability."""

    output: RoutedJudgeResult = field(repr=False)
    settle: _Settle = field(repr=False)


@dataclass(frozen=True, slots=True)
class AdmittedEmbedding:
    """The incumbent's output and its one-shot, in-scope settlement capability."""

    output: RoutedEmbedResult = field(repr=False)
    settle: _Settle = field(repr=False)


@dataclass(frozen=True, slots=True)
class EmbeddingExecutionDigests:
    """The three input/output contract digests carried by ExecutionIdentity."""

    payload_sha256: str
    prompt_sha256: str
    schema_sha256: str


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _check_embedding_texts(texts: tuple[str, ...], bound: int) -> None:
    if not _bounded_tuple(texts, _ROUTED_MAX_BATCH) or (
        sum(_bounded_text_bytes(text, bound) for text in texts) > _ROUTED_MAX_TEXT_BYTES
    ):
        raise LocalModelUnavailable("admitted_ollama_input_bound")


def _embedding_digests(texts: tuple[str, ...], dimensions: int) -> EmbeddingExecutionDigests:
    return EmbeddingExecutionDigests(
        _canonical_digest(texts),
        _canonical_digest({"operation": "ollama-embedding-v1", "prompt": None}),
        _canonical_digest(
            {"dimensions": dimensions, "normalization": "l2", "order": "input", "truncate": False}
        ),
    )


def _valid_dimensions(value: object) -> bool:
    return type(value) is int and 0 < value <= _ROUTED_MAX_VECTOR_DIMENSIONS


def embedding_execution_digests(
    texts: tuple[str, ...], *, dimensions: int
) -> EmbeddingExecutionDigests:
    """Bind ordered bounded inputs and the incumbent embedding space contract."""
    if not _valid_dimensions(dimensions):
        raise ValueError("admitted_ollama_embedding_dimensions_invalid")
    _check_embedding_texts(texts, DEFAULT_MAX_EMBED_CHARS)
    return _embedding_digests(texts, dimensions)


def _validate_judgment(
    policy: RoutePolicy,
    outputs: Mapping[ProfileKey, RoutedOutputContract],
    identity: ExecutionIdentity,
    request: RoutedJudgeRequest,
    attempt_id: str,
) -> str:
    remaining(request.deadline)
    profile = policy.profiles.get(request.route.profile.task)
    if profile is None:
        raise LocalModelUnavailable("admitted_ollama_profile_missing")
    text_bound = min(profile.context_tokens - profile.output_tokens, _ROUTED_MAX_TEXT_BYTES)
    text_bytes = _bounded_text_bytes(request.system, text_bound)
    if text_bytes + _bounded_text_bytes(request.user, text_bound) > text_bound:
        raise LocalModelUnavailable("admitted_ollama_input_bound")
    route = policy.decide(request.route)
    selected = route.reviewer if request.role is Role.INDEPENDENT else route.selected
    output = outputs.get(request.route.profile)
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
        or policy.observed.get(identity.qualified.model.tag) != identity.observed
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


def _owned_deadline(
    broker: SqlLocalModelAdmissionBroker,
    connection: Connection,
    target: DrainRecoveryTarget,
    *,
    stock_claimed: bool,
) -> float:
    lease = target.lease
    columns = _REQUESTS.c
    anchored = monotonic()
    current = _now_ms(connection)
    row = (
        connection.execute(
            select(_REQUESTS).where(
                broker._owned(lease),
                columns.state == _State.RESERVED,
                columns.stock_dispatch_claimed.is_(stock_claimed),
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
    broker: SqlLocalModelAdmissionBroker,
    target: DrainRecoveryTarget,
    identity: ExecutionIdentity,
    read_scope: _ScopeReader,
    verify_domain_result: Callable[[Connection, DomainResultReference], bool],
    deadline: float,
    *,
    stock_claimed: bool = False,
) -> tuple[float, bool]:
    remaining(deadline)
    with broker._transaction() as connection:
        if not _recovery_read_committed(connection, deadline):
            raise LocalModelUnavailable("admitted_ollama_broker_isolation")
        owned_deadline = _owned_deadline(broker, connection, target, stock_claimed=stock_claimed)
        cached = find_completed_local_model_result(
            connection,
            identity,
            attempt_id=target.lease.request_id,
            read_current_scope=read_scope,
            verify_domain_result=verify_domain_result,
        )
        owned_deadline = min(
            owned_deadline, _owned_deadline(broker, connection, target, stock_claimed=stock_claimed)
        )
    deadline = min(deadline, owned_deadline)
    remaining(deadline)
    return deadline, cached is not None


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
        incumbent_embedding_dimensions: int | None = None,
    ) -> None:
        if incumbent_embedding_dimensions is not None and not _valid_dimensions(
            incumbent_embedding_dimensions
        ):
            raise ValueError("admitted_ollama_embedding_dimensions_invalid")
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
        self._embedding_dimensions = incumbent_embedding_dimensions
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

    def _validate_embedding(
        self, identity: ExecutionIdentity, request: RoutedEmbedRequest, attempt_id: str
    ) -> str:
        remaining(request.deadline)
        dims = self._embedding_dimensions
        profile = self._policy.profiles.get(Task.EMBEDDING)
        if dims is None or profile is None:
            raise LocalModelUnavailable("admitted_ollama_embedding_unconfigured")
        _check_embedding_texts(
            request.texts,
            min(DEFAULT_MAX_EMBED_CHARS, profile.context_tokens, _ROUTED_MAX_TEXT_BYTES),
        )
        expected = _embedding_digests(request.texts, dims)
        route = self._policy.decide(request.route)
        tag = self._policy.incumbent_embedding_tag
        if (
            identity.mode is not Mode.ACTIVE
            or request.route.profile.task is not Task.EMBEDDING
            or identity.request != request.route
            or identity.role is not Role.EMBEDDING
            or request.authorization_sha256 != identity.authorization_sha256
            or route.status is not Status.ROUTED
            or route.selected != identity.qualified
            or identity.qualified.model.tag != tag
            or identity.qualified.model.digest != self._policy.incumbent_embedding_digest
            or self._policy.observed.get(tag) != identity.observed
            or identity.prompt_sha256 != expected.prompt_sha256
            or identity.schema_sha256 != expected.schema_sha256
            or identity.payload_sha256 != expected.payload_sha256
        ):
            raise LocalModelUnavailable("admitted_ollama_identity_mismatch")
        return derive_execution_keys(
            identity,
            current_authorization_sha256=request.authorization_sha256,
            attempt_id=attempt_id,
        ).attempt_key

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

        def execute(adapter: OllamaLocalModel, deadline: float) -> RoutedJudgeResult:
            return adapter.judge_routed(
                replace(request, deadline=deadline),
                current_authorization_sha256=identity.authorization_sha256,
            )

        with self._invoke(
            lease,
            identity,
            attempt_id=attempt_id,
            runtime_incarnation_sha256=runtime_incarnation_sha256,
            completion_id=completion_id,
            caller_deadline=request.deadline,
            verify_intent=lambda: _validate_judgment(
                self._policy, self._outputs, identity, request, attempt_id
            ),
            read_scope=lambda connection: read_owner_scope(connection, identity, request),
            verify_domain_result=verify_domain_result,
            execute=execute,
        ) as (output, settle):
            yield AdmittedJudgment(output, settle)

    @contextmanager
    def invoke_admitted_embedding(
        self,
        lease: AdmissionLease,
        identity: ExecutionIdentity,
        request: RoutedEmbedRequest,
        *,
        attempt_id: str,
        runtime_incarnation_sha256: str,
        completion_id: str,
        read_owner_scope: ReadEmbeddingOwnerScope,
        verify_domain_result: Callable[[Connection, DomainResultReference], bool],
    ) -> Iterator[AdmittedEmbedding]:
        """Yield the exact incumbent's ordered vectors, with no index side effect.

        Settlement requires the same independently verified drain and current
        owner-domain receipt as an admitted judgment. The configured dimension
        must come from the established incumbent embedding space.
        """

        def execute(adapter: OllamaLocalModel, deadline: float) -> RoutedEmbedResult:
            typed = adapter.embed_routed(
                replace(request, deadline=deadline),
                current_authorization_sha256=identity.authorization_sha256,
            )
            result = typed.result
            if (
                result.dims != self._embedding_dimensions
                or result.model != identity.qualified.model.tag
                or result.runtime_version != identity.observed.runtime
                or typed.qualification != identity.qualified.qualification
                or result.truncated != (False,) * len(request.texts)
            ):
                raise LocalModelUnavailable("admitted_ollama_embedding_space_mismatch")
            return typed

        with self._invoke(
            lease,
            identity,
            attempt_id=attempt_id,
            runtime_incarnation_sha256=runtime_incarnation_sha256,
            completion_id=completion_id,
            caller_deadline=request.deadline,
            verify_intent=lambda: self._validate_embedding(identity, request, attempt_id),
            read_scope=lambda connection: read_owner_scope(connection, identity, request),
            verify_domain_result=verify_domain_result,
            execute=execute,
        ) as (output, settle):
            yield AdmittedEmbedding(output, settle)

    @contextmanager
    def _invoke[Output](
        self,
        lease: AdmissionLease,
        identity: ExecutionIdentity,
        *,
        attempt_id: str,
        runtime_incarnation_sha256: str,
        completion_id: str,
        caller_deadline: float,
        verify_intent: Callable[[], str],
        read_scope: _ScopeReader,
        verify_domain_result: Callable[[Connection, DomainResultReference], bool],
        execute: Callable[[OllamaLocalModel, float], Output],
    ) -> Iterator[tuple[Output, _Settle]]:
        if (
            lease.request_id != attempt_id
            or lease.host_id != self._host.host_id
            or identity.router_revision.startswith(_STOCK_ROUTER_PREFIX)
        ):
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
            intent = verify_intent()
            target = DrainRecoveryTarget(lease, intent, runtime_incarnation_sha256)
            deadline, reused = _current_deadline(
                self._broker, target, identity, read_scope, verify_domain_result, caller_deadline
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
                        current_deadline, reused = _current_deadline(
                            self._broker,
                            target,
                            identity,
                            read_scope,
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
                    output = execute(adapter, deadline)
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
                        scope = read_scope(connection)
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
            yield output, settle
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
