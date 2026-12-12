"""Owner-invoked advisory review on stock Ollama for material claims."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from math import isfinite
from time import monotonic

from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    LocalReviewEffects,
    LocalReviewRequest,
    ReviewExecution,
    SealedReviewResult,
    execute_local_review,
    review_evidence_digest,
)
from my_pa.contracts.local_model import (
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedJudgeResult,
    RoutedModelProvenance,
)
from my_pa.domain.modeling.local_model_policy import Role, RoutePolicy, SourceScope
from my_pa.domain.modeling.local_model_reconciliation import Disposition, Reason, Reconciliation
from my_pa.infrastructure.local_model.ollama import OllamaLocalModel


def run_stock_advisory_review(
    request: LocalReviewRequest,
    policy: RoutePolicy,
    model: OllamaLocalModel,
    *,
    read_current_source: Callable[[str, SourceScope], CurrentReviewSource | None],
    decode: Callable[[Mapping[str, object]], CitedVerdict],
    reserve_batch: Callable[[float], AbstractContextManager[None]],
) -> Reconciliation:
    """Compare qualified roles over owner-authorized evidence in one manual batch.

    Supply the stock adapter configured with this route policy and reserve the
    batch through the current host budget. Each validated role result is sealed
    in memory and contributes to the advisory comparison.
    """
    unavailable = Reconciliation(Disposition.UNAVAILABLE, Reason.ATTEMPT_UNAVAILABLE, True)
    deadline = request.deadline
    if type(deadline) is not float or not isfinite(deadline) or deadline <= monotonic():
        return unavailable
    dispatch_allowed = True
    sealed_roles: dict[Role, SealedReviewResult] = {}

    @contextmanager
    def invoke(execution: ReviewExecution, wire: RoutedJudgeRequest) -> Iterator[RoutedJudgeResult]:
        nonlocal dispatch_allowed
        if not dispatch_allowed:
            raise LocalModelUnavailable("stock_advisory_batch_interrupted")
        principal = request.principal
        principal_id = principal.principal_id
        if not execution.identity.matches_principal(principal_id):
            raise LocalModelUnavailable("stock_advisory_scope_unavailable")
        source = read_current_source(principal_id, wire.route.source)
        if (
            type(source) is not CurrentReviewSource
            or not source.matches_principal(principal_id)
            or source.source != wire.route.source
            or source.authorization_sha256 != wire.authorization_sha256
            or review_evidence_digest(source.units) != wire.route.evidence_digest
            or monotonic() >= wire.deadline
        ):
            raise LocalModelUnavailable("stock_advisory_scope_unavailable")

        def authorize_dispatch() -> bool:
            return (
                read_current_source(principal_id, wire.route.source) == source
                and monotonic() < wire.deadline
            )

        dispatch_allowed = False
        result = model.judge_routed(
            wire,
            current_authorization_sha256=source.authorization_sha256,
            authorize_dispatch=authorize_dispatch,
        )
        if result.provenance is not RoutedModelProvenance.STOCK_OBSERVED:
            raise LocalModelUnavailable("stock_advisory_provenance_unavailable")
        dispatch_allowed = True
        yield result

    def seal(execution: ReviewExecution, result: SealedReviewResult) -> bool:
        role = execution.identity.role
        if role in sealed_roles or result.result_key != execution.keys.result_key:
            return False
        sealed_roles[role] = result
        return True

    effects = LocalReviewEffects(read_current_source, lambda _: None, invoke, seal, decode)
    result = unavailable
    try:
        with reserve_batch(deadline):
            result = execute_local_review(request, policy, effects)
    except Exception:
        return unavailable
    return result
