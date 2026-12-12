"""Deterministic reconciliation of synthetic, previously validated verdicts."""

from __future__ import annotations

from dataclasses import replace

import pytest

from my_pa.domain.modeling.local_model_reconciliation import (
    AttemptRole,
    AttemptState,
    ClaimVerdict,
    Disposition,
    Reason,
    ReviewAttempt,
    ReviewScope,
    Verdict,
    reconcile_local_model_review,
)

_SCOPE = ReviewScope("a" * 64, "b" * 64, "typed-criteria:v1", frozenset({"page:2", "page:3"}))
_AFFIRMED = ClaimVerdict("claim:1", Verdict.AFFIRMED, frozenset({"page:2", "page:3"}))
_REFUTED = replace(_AFFIRMED, verdict=Verdict.REFUTED)
_PRIMARY = ReviewAttempt(
    "attempt:p", AttemptRole.PRIMARY, "gpt-oss", "c" * 64, _SCOPE, AttemptState.COMPLETE
)
_INDEPENDENT = ReviewAttempt(
    "attempt:i", AttemptRole.INDEPENDENT, "qwen", "d" * 64, _SCOPE, AttemptState.COMPLETE
)


def test_agreement_matches_canonical_claim_order_and_retains_exact_refs() -> None:
    second = replace(_REFUTED, claim_id="claim:2")
    primary = replace(_PRIMARY, verdicts=(_AFFIRMED, second))
    independent = replace(_INDEPENDENT, verdicts=(second, _AFFIRMED))
    result = reconcile_local_model_review(
        primary, independent, current_scope=_SCOPE, review_required=True
    )
    assert result == reconcile_local_model_review(
        replace(primary, verdicts=primary.verdicts[::-1]),
        replace(independent, verdicts=independent.verdicts[::-1]),
        current_scope=_SCOPE,
        review_required=True,
    )
    assert result.disposition is Disposition.AGREEMENT
    assert result.reason is Reason.EQUIVALENT_VERDICTS
    assert (result.primary_attempt_id, result.independent_attempt_id) == ("attempt:p", "attempt:i")
    assert [claim.claim_id for claim in result.claims] == ["claim:1", "claim:2"]
    assert result.claims[0].primary_evidence_refs == ("page:2", "page:3")
    assert result.claims[0].independent_evidence_refs == ("page:2", "page:3")
    assert not result.needs_escalation


def test_material_conflict_takes_precedence_and_keeps_other_disagreement_visible() -> None:
    unsupported = ClaimVerdict("claim:2", Verdict.UNSUPPORTED, frozenset())
    result = reconcile_local_model_review(
        replace(_PRIMARY, verdicts=(_AFFIRMED, unsupported)),
        replace(_INDEPENDENT, verdicts=(_REFUTED,)),
        current_scope=_SCOPE,
        review_required=True,
        material_claim_ids=frozenset({"claim:1"}),
    )
    assert result.disposition is Disposition.CONFLICT
    assert result.reason is Reason.MATERIAL_CONFLICT
    assert [claim.disposition for claim in result.claims] == [
        Disposition.CONFLICT,
        Disposition.UNSUPPORTED,
    ]
    assert result.needs_escalation


@pytest.mark.parametrize(
    ("primary_claims", "independent_claims", "disposition", "reason"),
    [
        (
            (_AFFIRMED, replace(_AFFIRMED, claim_id="claim:2")),
            (_AFFIRMED,),
            Disposition.PARTIAL_AGREEMENT,
            Reason.SOME_VERDICTS_MISSING,
        ),
        ((_AFFIRMED,), (), Disposition.ONE_SIDED, Reason.SOME_VERDICTS_MISSING),
        ((), (), Disposition.UNSUPPORTED, Reason.INSUFFICIENT_EVIDENCE),
        (
            (_AFFIRMED,),
            (replace(_AFFIRMED, evidence_refs=frozenset({"page:2"})),),
            Disposition.EVIDENCE_MISMATCH,
            Reason.CLAIM_EVIDENCE_DIFFERS,
        ),
        (
            (_AFFIRMED,),
            (replace(_AFFIRMED, verdict=Verdict.UNSUPPORTED),),
            Disposition.UNSUPPORTED,
            Reason.INSUFFICIENT_EVIDENCE,
        ),
    ],
)
def test_unresolved_complete_attempts(
    primary_claims: tuple[ClaimVerdict, ...],
    independent_claims: tuple[ClaimVerdict, ...],
    disposition: Disposition,
    reason: Reason,
) -> None:
    result = reconcile_local_model_review(
        replace(_PRIMARY, verdicts=primary_claims),
        replace(_INDEPENDENT, verdicts=independent_claims),
        current_scope=_SCOPE,
        review_required=True,
    )
    assert (result.disposition, result.reason) == (disposition, reason)
    assert result.needs_escalation


def test_missing_material_claim_cannot_be_hidden_by_other_agreement() -> None:
    result = reconcile_local_model_review(
        replace(_PRIMARY, verdicts=(_AFFIRMED,)),
        replace(_INDEPENDENT, verdicts=(_AFFIRMED,)),
        current_scope=_SCOPE,
        review_required=True,
        material_claim_ids=frozenset({"claim:2"}),
    )
    assert result.disposition is Disposition.UNSUPPORTED
    assert result.claims[1].claim_id == "claim:2"
    assert result.claims[1].disposition is Disposition.UNSUPPORTED
    assert result.needs_escalation


@pytest.mark.parametrize(
    ("state", "reason", "pending"),
    [
        (AttemptState.PENDING, Reason.ATTEMPT_PENDING, True),
        (AttemptState.TIMED_OUT, Reason.ATTEMPT_TIMED_OUT, True),
        (AttemptState.UNAVAILABLE, Reason.ATTEMPT_UNAVAILABLE, False),
    ],
)
def test_incomplete_review_keeps_pending_and_blocks_claim_disclosure(
    state: AttemptState, reason: Reason, pending: bool
) -> None:
    result = reconcile_local_model_review(
        replace(_PRIMARY, verdicts=(_AFFIRMED,)),
        replace(_INDEPENDENT, state=state),
        current_scope=_SCOPE,
        review_required=True,
    )
    assert (result.disposition, result.reason) == (Disposition.ONE_SIDED, reason)
    assert result.pending is pending
    assert not result.claims
    assert result.needs_escalation


def test_no_attempt_and_not_applicable_are_distinct() -> None:
    unavailable = reconcile_local_model_review(
        None, None, current_scope=_SCOPE, review_required=True
    )
    assert unavailable.disposition is Disposition.UNAVAILABLE
    assert unavailable.reason is Reason.ATTEMPT_UNAVAILABLE
    assert unavailable.needs_escalation
    not_applicable = reconcile_local_model_review(
        None, None, current_scope=_SCOPE, review_required=False
    )
    assert not_applicable.disposition is Disposition.NOT_APPLICABLE
    assert not_applicable.reason is Reason.REVIEW_NOT_REQUIRED
    assert not not_applicable.needs_escalation


@pytest.mark.parametrize(
    ("current_scope", "disposition", "reason"),
    [
        (
            replace(_SCOPE, authorization_digest="e" * 64),
            Disposition.STALE,
            Reason.AUTHORIZED_SCOPE_CHANGED,
        ),
        (
            replace(_SCOPE, source_versions_digest="e" * 64),
            Disposition.STALE,
            Reason.SOURCE_OR_CRITERIA_CHANGED,
        ),
        (
            replace(_SCOPE, comparison_profile="typed-criteria:v2"),
            Disposition.STALE,
            Reason.SOURCE_OR_CRITERIA_CHANGED,
        ),
        (
            replace(_SCOPE, evidence_refs=frozenset({"page:2"})),
            Disposition.EVIDENCE_MISMATCH,
            Reason.INPUT_EVIDENCE_DIFFERS,
        ),
    ],
)
def test_changed_scope_withholds_attempt_and_claim_references(
    current_scope: ReviewScope, disposition: Disposition, reason: Reason
) -> None:
    result = reconcile_local_model_review(
        replace(_PRIMARY, verdicts=(_AFFIRMED,)),
        replace(_INDEPENDENT, verdicts=(_AFFIRMED,)),
        current_scope=current_scope,
        review_required=True,
    )
    assert (result.disposition, result.reason) == (disposition, reason)
    assert not result.claims
    assert result.primary_attempt_id is None
    assert result.independent_attempt_id is None
    assert result.needs_escalation


@pytest.mark.parametrize(
    "independent",
    [
        replace(_INDEPENDENT, attempt_id=_PRIMARY.attempt_id),
        replace(_INDEPENDENT, model_family=_PRIMARY.model_family),
        replace(_INDEPENDENT, model_digest=_PRIMARY.model_digest),
    ],
)
def test_same_attempt_family_or_digest_cannot_be_independent(independent: ReviewAttempt) -> None:
    result = reconcile_local_model_review(
        _PRIMARY, independent, current_scope=_SCOPE, review_required=True
    )
    assert result.disposition is Disposition.UNAVAILABLE
    assert result.reason is Reason.ATTEMPTS_NOT_INDEPENDENT
    assert result.needs_escalation


def test_invalid_evidence_and_attempt_metadata_fail_closed() -> None:
    with pytest.raises(ValueError, match="outside the authorized"):
        replace(_PRIMARY, verdicts=(replace(_AFFIRMED, evidence_refs=frozenset({"page:4"})),))
    with pytest.raises(ValueError, match="duplicate normalized claims"):
        replace(_PRIMARY, verdicts=(_AFFIRMED, _REFUTED))
    with pytest.raises(ValueError, match="unfinished attempts"):
        replace(_PRIMARY, state=AttemptState.PENDING, verdicts=(_AFFIRMED,))
    with pytest.raises(ValueError, match="claims require evidence"):
        replace(_AFFIRMED, evidence_refs=frozenset())
    with pytest.raises(ValueError, match="requires primary and independent roles"):
        reconcile_local_model_review(
            _INDEPENDENT, _PRIMARY, current_scope=_SCOPE, review_required=True
        )
