"""Durable fenced judgment on the owner's configured stock Ollama route."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import replace
from math import isfinite
from threading import current_thread

from sqlalchemy import Connection

from my_pa.contracts.local_model import (
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedOutputContract,
)
from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_execution_identity import ExecutionIdentity
from my_pa.domain.modeling.local_model_policy import ProfileKey, RoutePolicy
from my_pa.infrastructure.local_model.admitted_ollama import (
    _STOCK_ROUTER_PREFIX,
    AdmittedJudgment,
    ReadOwnerScope,
    _current_deadline,
    _validate_judgment,
)
from my_pa.infrastructure.local_model.ollama import (
    OllamaLocalModel,
    _encode_output_schema,
    _strict_object,
)
from my_pa.infrastructure.local_model.ollama_artifacts import remaining
from my_pa.infrastructure.local_model.ollama_host_control import _NAME
from my_pa.infrastructure.local_model.ollama_stock import (
    StockOllamaTransport,
    _StockSubmission,
    _SubmissionState,
)
from my_pa.infrastructure.persistence.local_model_admission import (
    AdmissionLease,
    BrokerStatus,
    DrainRecoveryTarget,
    SqlLocalModelAdmissionBroker,
    _matches_digest,
    _recovery_read_committed,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    CurrentExecutionScope,
    DomainResultReference,
    settle_local_model_result,
)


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
            or not _NAME.fullmatch(completion_id)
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
                stock_claimed=True,
            )
            if reused:
                raise LocalModelUnavailable("admitted_ollama_result_reused")
            return current_deadline

        def authorize_dispatch() -> bool:
            remaining(refresh())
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

            remaining(deadline)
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
            remaining(deadline)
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
