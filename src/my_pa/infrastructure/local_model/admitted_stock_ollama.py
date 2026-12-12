"""Durable fenced judgment on the owner's configured stock Ollama route."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from math import isfinite
from threading import current_thread
from time import monotonic

from sqlalchemy import Connection, select

from my_pa.contracts.local_model import (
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
    ProfileKey,
    Role,
    RoutePolicy,
    Status,
    Task,
)
from my_pa.infrastructure.local_model.ollama import (
    _ROUTED_MAX_TEXT_BYTES,
    OllamaLocalModel,
    _bounded_text_bytes,
    _encode_output_schema,
    _strict_object,
)
from my_pa.infrastructure.local_model.ollama_stock import (
    StockOllamaTransport,
    _StockSubmission,
    _SubmissionState,
)
from my_pa.infrastructure.persistence.local_model_admission import (
    _REQUESTS,
    AdmissionLease,
    BrokerStatus,
    DrainRecoveryTarget,
    SqlLocalModelAdmissionBroker,
    _matches_digest,
    _matches_id,
    _now_ms,
    _pending,
    _recovery_read_committed,
    _State,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    CurrentExecutionScope,
    DomainResultReference,
    find_completed_local_model_result,
    settle_local_model_result,
)


def _require_deadline(deadline: float) -> None:
    if not isfinite(deadline) or monotonic() >= deadline:
        raise LocalModelUnavailable("routed_deadline")


_STOCK_ROUTER_PREFIX = "stock-observed-v1-"

ReadOwnerScope = Callable[
    [Connection, ExecutionIdentity, RoutedJudgeRequest], CurrentExecutionScope | None
]
_ScopeReader = Callable[[Connection], CurrentExecutionScope | None]
_Settle = Callable[[Callable[[Connection], DomainResultReference]], Reason | BrokerStatus]


@dataclass(frozen=True, slots=True)
class AdmittedJudgment:
    """The actual routed result and its one-shot, in-scope settlement capability."""

    output: RoutedJudgeResult = field(repr=False)
    settle: _Settle = field(repr=False)


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _validate_judgment(
    policy: RoutePolicy,
    outputs: Mapping[ProfileKey, RoutedOutputContract],
    identity: ExecutionIdentity,
    request: RoutedJudgeRequest,
    attempt_id: str,
) -> str:
    _require_deadline(request.deadline)
    profile = policy.profiles.get(request.route.profile.task)
    if profile is None:
        raise LocalModelUnavailable("admitted_ollama_profile_missing")
    text_bound = min(profile.context_tokens - profile.output_tokens, _ROUTED_MAX_TEXT_BYTES)
    text_bytes = _bounded_text_bytes(request.system, text_bound)
    if text_bytes + _bounded_text_bytes(request.user, text_bound) > text_bound:
        raise LocalModelUnavailable("admitted_ollama_input_bound")
    route = policy.decide(route_request=request.route)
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
                columns.stock_dispatch_claimed.is_(True),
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
) -> tuple[float, bool]:
    _require_deadline(deadline)
    with broker._transaction() as connection:
        if not _recovery_read_committed(connection, deadline):
            raise LocalModelUnavailable("admitted_ollama_broker_isolation")
        owned_deadline = _owned_deadline(broker, connection, target)
        cached = find_completed_local_model_result(
            connection,
            identity,
            attempt_id=target.lease.request_id,
            read_current_scope=read_scope,
            verify_domain_result=verify_domain_result,
        )
        owned_deadline = min(owned_deadline, _owned_deadline(broker, connection, target))
    deadline = min(deadline, owned_deadline)
    _require_deadline(deadline)
    return deadline, cached is not None


class AdmittedStockOllama:
    """Use one durable reservation for one observed-stock typed text judgment.

    A complete matching terminal stock response settles this request, without
    asserting that the model is unloaded or attesting the runtime process.
    A possibly submitted request without that response remains fenced.
    """

    def __init__(
        self,
        broker: SqlLocalModelAdmissionBroker,
        transport: StockOllamaTransport,
        *,
        policy: RoutePolicy,
        outputs: Mapping[ProfileKey, RoutedOutputContract],
        timeout_s: float,
    ) -> None:
        if not isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("stock_ollama_invalid_timeout")
        self._broker = broker
        self._transport = transport
        self._policy = policy
        self._outputs = {
            profile: replace(
                contract,
                schema=_strict_object(_encode_output_schema(contract), "routed_schema_invalid"),
            )
            for profile, contract in outputs.items()
        }
        self._adapter = OllamaLocalModel(
            base_url=transport.origin,
            embed_model=policy.incumbent_embedding_tag,
            judge_model=policy.incumbent_primary_tag,
            timeout_s=timeout_s,
            routed_policy=policy,
            routed_outputs=self._outputs,
            stock_transport=transport,
        )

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
        """Yield one validated output and its atomic, one-shot receipt writer."""
        if (
            lease.request_id != attempt_id
            or not identity.router_revision.startswith(_STOCK_ROUTER_PREFIX)
            or not _matches_digest(runtime_incarnation_sha256)
            or not _matches_id(completion_id)
        ):
            raise LocalModelUnavailable("stock_ollama_lease_mismatch")
        intent = _validate_judgment(self._policy, self._outputs, identity, request, attempt_id)
        target = DrainRecoveryTarget(lease, intent, runtime_incarnation_sha256)
        deadline = request.deadline
        if not self._broker._claim_stock_dispatch(target, deadline=deadline):
            raise LocalModelUnavailable("stock_ollama_dispatch_claim_lost")

        submission: _StockSubmission | None = None
        acknowledged = False
        reused = False
        settlement_open = False
        settlement_attempted = False
        local_thread = current_thread()

        def read_scope(connection: Connection) -> CurrentExecutionScope | None:
            return read_owner_scope(connection, identity, request)

        def refresh() -> float:
            nonlocal reused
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
            return current_deadline

        def authorize_dispatch() -> bool:
            _require_deadline(refresh())
            return True

        def settle(
            write_domain_result: Callable[[Connection], DomainResultReference],
        ) -> Reason | BrokerStatus:
            nonlocal acknowledged, settlement_attempted
            if not settlement_open or settlement_attempted or current_thread() is not local_thread:
                raise LocalModelUnavailable("stock_ollama_settlement_closed")
            settlement_attempted = True
            wrote_result = False

            def current_scope(connection: Connection) -> CurrentExecutionScope | None:
                if not _recovery_read_committed(connection, deadline):
                    raise LocalModelUnavailable("stock_ollama_broker_isolation")
                scope = read_scope(connection)
                if not connection.in_transaction():
                    raise LocalModelUnavailable("stock_ollama_transaction_closed")
                return scope

            def write(connection: Connection) -> DomainResultReference:
                nonlocal wrote_result
                result = write_domain_result(connection)
                wrote_result = True
                return result

            _require_deadline(deadline)
            result = settle_local_model_result(
                self._broker,
                lease,
                identity,
                read_current_scope=current_scope,
                write_domain_result=write,
                verify_domain_result=verify_domain_result,
            )
            acknowledged = result in (BrokerStatus.DRAINED, BrokerStatus.REPLAYED)
            if result is BrokerStatus.DRAINED and not wrote_result:
                return BrokerStatus.REPLAYED
            return result

        try:
            deadline = min(deadline, refresh())
            with self._transport._track_chat_submission(identity.qualified.model.tag) as tracked:
                submission = tracked
                output = self._adapter.judge_routed(
                    replace(request, deadline=deadline),
                    current_authorization_sha256=identity.authorization_sha256,
                    authorize_dispatch=authorize_dispatch,
                )
            if tracked.state is not _SubmissionState.TERMINAL:
                raise LocalModelUnavailable("stock_ollama_execution_uncertain")
            _require_deadline(deadline)
            settlement_open = True
            yield AdmittedJudgment(output, settle)
        except Exception:
            reason = "admitted_ollama_result_reused" if reused else "admitted_ollama_unavailable"
            raise LocalModelUnavailable(reason) from None
        finally:
            settlement_open = False
            if not acknowledged:
                # A denied dispatch or a complete terminal response cannot
                # represent outstanding stock work. A partial response can.
                with suppress(Exception):
                    self._broker.settle(
                        lease,
                        confirmed_drained=(
                            submission is None
                            or submission.state is not _SubmissionState.POSSIBLY_SUBMITTED
                        ),
                    )
