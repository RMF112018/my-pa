"""Synthetic cross-module LMO checks (supplemental T02 through T07).

These tests connect the offline value contracts. No model runs, and the
reservation recommendation does not implement a broker or review lifecycle.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    Capacity,
    ConsumerLimit,
    HostSnapshot,
    HostState,
    Lane,
    PendingRequest,
    WindowUsage,
    decide_local_model_admission,
)
from my_pa.domain.modeling.local_model_admission import (
    Reason as AdmissionReason,
)
from my_pa.domain.modeling.local_model_evidence import (
    AuthorizedEvidenceUnit,
    EvidenceCitation,
    EvidenceRejection,
    EvidenceUnitIdentity,
    EvidenceValidationError,
    validate_local_model_evidence,
)
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    ExecutionIdentityError,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    Modality,
    Mode,
    Model,
    ModelState,
    ObservedModel,
    ProfileKey,
    Qualification,
    Role,
    RoutePolicy,
    RouteRequest,
    SourceKind,
    SourceScope,
    Status,
    Task,
    TaskProfile,
    Think,
    Trigger,
)
from my_pa.domain.modeling.local_model_reconciliation import (
    AttemptRole,
    AttemptState,
    ClaimVerdict,
    Disposition,
    ReviewAttempt,
    ReviewScope,
    Verdict,
    reconcile_local_model_review,
)
from my_pa.domain.modeling.local_model_reconciliation import (
    Reason as ReviewReason,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


_PRINCIPAL = "prn_SyntheticScope1"
_AUTHORIZATION = _sha("prn_SyntheticScope1:meeting-fixture:read-v1")
_QUOTE = "Résumé status: open"
_IDENTITY = EvidenceUnitIdentity(
    source_id="meeting-fixture",
    version_id="transcript-v1",
    unit_id="section-1",
    locator="paragraph:1",
    content_sha256=_sha(_QUOTE),
)
_UNIT = AuthorizedEvidenceUnit("ref:1", _IDENTITY, _AUTHORIZATION, _QUOTE.encode())
_CITATION = EvidenceCitation("ref:1", _IDENTITY, 0, len(_QUOTE), _QUOTE)
_EVIDENCE = _sha(
    "|".join(
        (
            _UNIT.reference_id,
            _IDENTITY.source_id,
            _IDENTITY.version_id,
            _IDENTITY.unit_id,
            _IDENTITY.locator,
            _IDENTITY.content_sha256,
        )
    )
)
_PROFILE = ProfileKey(Task.SUBSTANTIVE_JUDGMENT, "status-v1", "policy-v1")
_SOURCE = SourceScope(SourceKind.MEETING, Classification.SYNTHETIC_TEST)
_REQUEST = RouteRequest(
    _PROFILE, _SOURCE, Authority.PERMITTED, _EVIDENCE, 1, 100, frozenset({Trigger.MATERIAL})
)
_RUNTIME = "0.16.0"
_PRIMARY = Model(
    tag="fixture-primary:v1",
    digest=_sha("primary model"),
    family="primary-family",
    quantization="q4",
    weight_bytes=1000,
    modalities=frozenset({Modality.TEXT}),
    supports_schema=True,
    thinking=frozenset({Think.OFF}),
    max_context_tokens=1024,
    max_output_tokens=256,
    runtimes=frozenset({_RUNTIME}),
    peak_memory_bytes=1000,
    compute_ms=20,
    state=ModelState.ENABLED,
)
_REVIEWER = replace(
    _PRIMARY,
    tag="fixture-reviewer:v1",
    digest=_sha("reviewer model"),
    family="reviewer-family",
    compute_ms=15,
)


def _route_policy(reviewer: Model = _REVIEWER) -> RoutePolicy:
    profile = TaskProfile(
        key=_PROFILE,
        sources=frozenset({_SOURCE}),
        output_contract="status-output-v1",
        validator="status-validator-v1",
        context_tokens=512,
        output_tokens=128,
        max_attempts=1,
        max_latency_ms=100,
        max_peak_memory_bytes=1000,
        min_evidence=1,
        mode=Mode.ACTIVE,
        primary=_PRIMARY.tag,
        independent=reviewer.tag,
    )
    return RoutePolicy(
        profiles={_PROFILE.task: profile},
        allowed_models={_PRIMARY.tag: _PRIMARY, reviewer.tag: reviewer},
        observed={
            model.tag: ObservedModel(model.digest, _RUNTIME, local=True)
            for model in (_PRIMARY, reviewer)
        },
        qualifications=(
            Qualification(
                _PROFILE, _SOURCE, Role.PRIMARY, _PRIMARY.digest, _RUNTIME, _sha("primary receipt")
            ),
            Qualification(
                _PROFILE,
                _SOURCE,
                Role.INDEPENDENT,
                reviewer.digest,
                _RUNTIME,
                _sha("review receipt"),
            ),
        ),
        incumbent_embedding_tag="fixture-embed:v1",
        incumbent_embedding_digest=_sha("unused embedding"),
        incumbent_primary_tag=_PRIMARY.tag,
        incumbent_primary_digest=_PRIMARY.digest,
    )


@pytest.mark.parametrize("source_is_current", [True, False], ids=["current", "changed-version"])
def test_authorized_evidence_connects_route_identity_and_conflict(source_is_current: bool) -> None:
    policy = _route_policy()
    route = policy.decide(_REQUEST)
    assert route.status is Status.ROUTED
    assert route.selected is not None and route.reviewer is not None
    assert route.selected.qualification.role is Role.PRIMARY
    assert route.reviewer.qualification.role is Role.INDEPENDENT
    assert route.selected.model.family != route.reviewer.model.family

    primary = route.selected.model
    request = PendingRequest(
        "primary-attempt", "judge", 10, 120, primary.compute_ms, 1, 0, primary.peak_memory_bytes
    )
    review = replace(
        request,
        request_id="review-attempt",
        queued_at_ms=11,
        attempt_ms=route.reviewer.model.compute_ms,
        peak_memory_bytes=route.reviewer.model.peak_memory_bytes,
    )
    capacity = Capacity(1, 50, 2, 1000)
    admission_policy = AdmissionPolicy(
        _PROFILE.policy_revision,
        capacity,
        Capacity(0, 0, 0, 0),
        2,
        (ConsumerLimit("judge", Lane.BACKGROUND, capacity),),
    )
    admission = decide_local_model_admission(
        admission_policy,
        HostSnapshot(
            _PROFILE.policy_revision,
            20,
            HostState.READY,
            capacity.memory_bytes,
            (WindowUsage("judge", 0, 0),),
            (),
            (review, request),
            None,
        ),
    )
    assert admission.reason is AdmissionReason.ADMIT
    assert admission.selected == request
    assert admission.reserve == Capacity(1, primary.compute_ms, 1, primary.peak_memory_bytes)

    (proof,) = validate_local_model_evidence(
        (_UNIT,), (_CITATION,), current_authorization_sha256=_AUTHORIZATION
    )
    assert (proof.identity, proof.start, proof.end) == (_IDENTITY, 0, len(_QUOTE))
    primary_identity = ExecutionIdentity(
        principal_id=_PRINCIPAL,
        authorization_sha256=proof.authorization_sha256,
        request=_REQUEST,
        mode=Mode.ACTIVE,
        role=route.selected.qualification.role,
        qualified=route.selected,
        observed=policy.observed[primary.tag],
        normalization_revision="norm-v1",
        chunking_revision="chunk-v1",
        router_revision="router-v1",
        prompt_sha256=_sha("synthetic status prompt"),
        schema_sha256=_sha("synthetic status schema"),
        payload_sha256=proof.identity.content_sha256,
    )
    review_identity = replace(
        primary_identity,
        role=route.reviewer.qualification.role,
        qualified=route.reviewer,
        observed=policy.observed[route.reviewer.model.tag],
    )
    primary_key = derive_execution_keys(
        primary_identity, current_authorization_sha256=_AUTHORIZATION, attempt_id=request.request_id
    )
    review_key = derive_execution_keys(
        review_identity, current_authorization_sha256=_AUTHORIZATION, attempt_id=review.request_id
    )
    assert primary_key.result_key != review_key.result_key
    assert primary_key.attempt_key != review_key.attempt_key
    with pytest.raises(ExecutionIdentityError, match=r"^authorization_mismatch$"):
        derive_execution_keys(
            review_identity,
            current_authorization_sha256=_sha("different authorization"),
            attempt_id=review.request_id,
        )

    refs = frozenset({proof.reference_id})
    scope = ReviewScope(proof.authorization_sha256, _EVIDENCE, _PROFILE.revision, refs)
    current_scope = (
        scope if source_is_current else replace(scope, source_versions_digest=_sha("transcript-v2"))
    )
    # Synthetic outcomes cite the same proof. The validator does not decide entailment.
    claim = ClaimVerdict("status:1", Verdict.AFFIRMED, refs)
    result = reconcile_local_model_review(
        ReviewAttempt(
            primary_key.attempt_key,
            AttemptRole.PRIMARY,
            primary.family,
            primary.digest,
            scope,
            AttemptState.COMPLETE,
            (claim,),
        ),
        ReviewAttempt(
            review_key.attempt_key,
            AttemptRole.INDEPENDENT,
            route.reviewer.model.family,
            route.reviewer.model.digest,
            scope,
            AttemptState.COMPLETE,
            (replace(claim, verdict=Verdict.REFUTED),),
        ),
        current_scope=current_scope,
        review_required=True,
        material_claim_ids=frozenset({claim.claim_id}),
    )
    assert result.needs_escalation
    if source_is_current:
        assert (result.disposition, result.reason) == (
            Disposition.CONFLICT,
            ReviewReason.MATERIAL_CONFLICT,
        )
        assert tuple(item.claim_id for item in result.claims) == (claim.claim_id,)
    else:
        assert (result.disposition, result.reason) == (
            Disposition.STALE,
            ReviewReason.SOURCE_OR_CRITERIA_CHANGED,
        )
        assert result.claims == ()


def test_mismatched_literal_yields_no_evidence_proof() -> None:
    with pytest.raises(EvidenceValidationError, match=EvidenceRejection.QUOTE_MISMATCH):
        validate_local_model_evidence(
            (_UNIT,),
            (replace(_CITATION, quote=_QUOTE.lower()),),
            current_authorization_sha256=_AUTHORIZATION,
        )


def test_same_model_family_leaves_material_review_pending() -> None:
    policy = _route_policy(replace(_REVIEWER, family=_PRIMARY.family))
    route = policy.decide(_REQUEST)
    assert route.status is Status.ROUTED and route.selected is not None
    assert route.selected.model == _PRIMARY
    assert not route.advisory
    assert route.reviewer is None
    assert route.review_pending
