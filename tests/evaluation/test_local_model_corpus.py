"""Synthetic-only R02 corpus metadata regression tests."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date

import pytest

from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_policy import SourceKind
from tests.evaluation.local_model_corpus import (
    CandidateCase,
    CorpusRules,
    ExclusionReason,
    LabelReceipt,
    ReviewStage,
    SelectedCase,
    SourceEvidence,
    Split,
    VerifiedProcessingGrant,
    freeze_corpus,
    select_corpus,
)
from tests.evaluation.local_model_harness import ReviewerChallenge

pytestmark = pytest.mark.evaluation


def _hash(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


_RULES = CorpusRules(
    "classification",
    _hash("rubric-bytes"),
    ("relevant", "absent"),
    date(2026, 6, 1),
    "fixture-processor",
    _hash("authorized-local-labeling-scope"),
)

_CUTOFF = _RULES.held_out_start
_EARLIER = date(2026, 5, 1)


def _candidate(
    name: str,
    *,
    when: date = _CUTOFF,
    family: tuple[str, ...] = (),
) -> CandidateCase:
    return CandidateCase(
        case_id=name,
        evidence=SourceEvidence(
            SourceKind.COMMUNICATION,
            Classification.SYNTHETIC_TEST,
            f"source:{name}",
            "v1",
            _hash(f"fixture-content-{name}"),
            "paragraph:1",
        ),
        family_refs=family or (f"family:{name}",),
        source_date=when,
        expected_cold=True,
    )


def _grant(item: CandidateCase) -> VerifiedProcessingGrant:
    return VerifiedProcessingGrant(
        item.evidence,
        _RULES.processor_id,
        _RULES.processing_scope_sha256,
        _hash(f"authorized-exact:{item.case_id}:{item.evidence.content_sha256}"),
    )


def _receipt(
    selection_sha256: str,
    case_id: str,
    reviewer: str,
    *,
    label: str = "relevant",
    stage: ReviewStage = ReviewStage.INDEPENDENT,
) -> LabelReceipt:
    return LabelReceipt(
        selection_sha256,
        _RULES.rubric_sha256,
        case_id,
        reviewer,
        stage,
        label,
        _hash(f"review-evidence:{case_id}:{reviewer}:{label}:{stage.value}"),
    )


def test_family_membership_is_transitive_before_eligibility_and_cutoff() -> None:
    old = _candidate("older", when=_EARLIER, family=("thread:1",))
    bridge = _candidate("bridge", family=("family:2", "thread:1"))
    newer = _candidate("newer", family=("family:2",))
    tune = _candidate("only-tune", when=_EARLIER)
    held = _candidate("only-held", family=("thread:3", "family:3"))
    rows = (old, bridge, newer, tune, held)
    grants = tuple(_grant(item) for item in (old, newer, tune, held))

    selection = select_corpus(_RULES, rows, verified_grants=grants)
    reversed_selection = select_corpus(
        replace(_RULES, labels=tuple(reversed(_RULES.labels))),
        tuple(
            replace(case, family_refs=tuple(reversed(case.family_refs))) for case in reversed(rows)
        ),
        verified_grants=tuple(reversed(grants)),
    )
    assert selection == reversed_selection
    assert selection.digest == reversed_selection.digest
    assert {item.candidate.case_id: item.split for item in selection.cases} == {
        "only-held": Split.HELD_OUT,
        "only-tune": Split.TUNE,
    }
    assert {item.case_id: item.reason for item in selection.exclusions} == {
        "bridge": ExclusionReason.NO_CURRENT_GRANT,
        "newer": ExclusionReason.FAMILY_CROSSES_CUTOFF,
        "older": ExclusionReason.FAMILY_CROSSES_CUTOFF,
    }


@pytest.mark.parametrize("repeat", ["source", "content"])
def test_repeated_source_or_content_cannot_cross_cutoff(repeat: str) -> None:
    old = _candidate("old-copy", when=_EARLIER)
    new = _candidate("new-copy")
    if repeat == "source":
        evidence = replace(new.evidence, source_ref=old.evidence.source_ref, version="v2")
    else:
        evidence = replace(new.evidence, content_sha256=old.evidence.content_sha256)
    new = replace(new, evidence=evidence)
    selection = select_corpus(_RULES, (old, new), verified_grants=(_grant(old), _grant(new)))
    assert selection.cases == ()
    assert {item.reason for item in selection.exclusions} == {ExclusionReason.FAMILY_CROSSES_CUTOFF}


_ELIGIBLE_FIXTURE = _candidate("eligible")


@pytest.mark.parametrize(
    "evidence",
    [
        replace(_ELIGIBLE_FIXTURE.evidence, version="v2"),
        replace(_ELIGIBLE_FIXTURE.evidence, content_sha256="a" * 64),
        replace(_ELIGIBLE_FIXTURE.evidence, locator="paragraph:2"),
    ],
)
def test_exact_processing_grant_cannot_cross_version_hash_or_locator(
    evidence: SourceEvidence,
) -> None:
    row = _ELIGIBLE_FIXTURE
    changed = replace(row, evidence=evidence)
    selection = select_corpus(_RULES, (changed,), verified_grants=(_grant(row),))
    assert selection.cases == ()
    assert selection.exclusions[0].reason is ExclusionReason.NO_CURRENT_GRANT


def test_wrong_processor_or_scope_and_synthetic_as_real_are_rejected() -> None:
    case = _candidate("synthetic")
    wrong_grant = replace(_grant(case), processor_id="another-processor")
    with pytest.raises(ValueError, match="different processor or scope"):
        select_corpus(_RULES, (case,), verified_grants=(wrong_grant,))
    with pytest.raises(ValueError, match="Synthetic source cannot be a real"):
        select_corpus(
            _RULES,
            (replace(case, challenge=ReviewerChallenge.REAL),),
            verified_grants=(_grant(case),),
        )


def test_verified_freeze_projects_rubric_and_challenge_with_disjoint_synthetic_denominator() -> (
    None
):
    tune = _candidate("tune", when=_EARLIER)
    seeded = replace(_candidate("seeded"), challenge=ReviewerChallenge.SEEDED, material=True)
    source_backed_fixture = _candidate("mock-real-source-metadata")
    source_backed_fixture = replace(
        source_backed_fixture,
        evidence=replace(
            source_backed_fixture.evidence, classification=Classification.PRIVATE_LOCAL
        ),
        challenge=ReviewerChallenge.REAL,
        material=True,
    )
    rows = (tune, seeded, source_backed_fixture)
    selection = select_corpus(_RULES, rows, verified_grants=tuple(_grant(case) for case in rows))
    receipts = tuple(
        _receipt(
            selection.digest,
            case.case_id,
            reviewer,
            stage=stage,
            label=label,
        )
        for case in rows
        for reviewer, stage, label in (
            (
                ("reviewer-1", ReviewStage.INDEPENDENT, "relevant"),
                ("reviewer-2", ReviewStage.INDEPENDENT, "absent"),
                ("resolver-3", ReviewStage.ADJUDICATION, "absent"),
            )
            if case is seeded
            else (
                ("reviewer-1", ReviewStage.INDEPENDENT, "relevant"),
                ("reviewer-2", ReviewStage.INDEPENDENT, "relevant"),
            )
        )
    )
    verified_receipts = frozenset(receipts)

    def verify(case: SelectedCase, receipt: LabelReceipt) -> bool:
        return receipt in verified_receipts and case.candidate.case_id == receipt.case_id

    corpus = freeze_corpus(
        selection, receipts, expected_selection_sha256=selection.digest, verify_review=verify
    )
    reordered = freeze_corpus(
        selection,
        tuple(reversed(receipts)),
        expected_selection_sha256=selection.digest,
        verify_review=verify,
    )
    assert corpus == reordered
    assert corpus.digest == reordered.digest
    (synthetic,) = corpus.synthetic_held_out_cases
    (source_backed,) = corpus.source_backed_held_out_cases
    assert (synthetic.case_id, synthetic.expected, synthetic.challenge) == (
        "seeded",
        "absent",
        ReviewerChallenge.SEEDED,
    )
    assert (source_backed.case_id, source_backed.challenge) == (
        "mock-real-source-metadata",
        ReviewerChallenge.REAL,
    )
    assert set(corpus.tune_groups).isdisjoint({synthetic.source_group, source_backed.source_group})


def test_freeze_rejects_changed_selection_and_self_asserted_label() -> None:
    case = _candidate("only-case")
    selection = select_corpus(_RULES, (case,), verified_grants=(_grant(case),))
    receipt = _receipt(selection.digest, case.case_id, "reviewer-1")
    with pytest.raises(ValueError, match="no longer matches"):
        freeze_corpus(
            replace(selection, rules=replace(_RULES, rubric_sha256=_hash("new rubric"))),
            (receipt,),
            expected_selection_sha256=selection.digest,
            verify_review=lambda *_: False,
        )
    with pytest.raises(ValueError, match="authority or independence is unverified"):
        freeze_corpus(
            selection,
            (receipt,),
            expected_selection_sha256=selection.digest,
            verify_review=lambda *_: False,
        )


def test_one_verified_independent_review_can_freeze_an_undisputed_label() -> None:
    case = _candidate("reviewed")
    selection = select_corpus(_RULES, (case,), verified_grants=(_grant(case),))
    receipt = _receipt(selection.digest, case.case_id, "independent-reviewer")
    corpus = freeze_corpus(
        selection,
        (receipt,),
        expected_selection_sha256=selection.digest,
        verify_review=lambda _, review: review == receipt,
    )
    assert corpus.synthetic_held_out_cases[0].expected == receipt.label
    assert corpus.source_backed_held_out_cases == ()


def test_duplicate_actor_and_unresolved_disagreement_fail_closed() -> None:
    case = _candidate("disputed")
    selection = select_corpus(_RULES, (case,), verified_grants=(_grant(case),))
    first = _receipt(selection.digest, case.case_id, "reviewer-1")
    duplicate = _receipt(selection.digest, case.case_id, "reviewer-1", label="absent")
    second = _receipt(selection.digest, case.case_id, "reviewer-2", label="absent")
    with pytest.raises(ValueError, match="no actor reuse"):
        freeze_corpus(
            selection,
            (first, duplicate),
            expected_selection_sha256=selection.digest,
            verify_review=lambda *_: True,
        )
    with pytest.raises(ValueError, match="distinct authorized adjudicator"):
        freeze_corpus(
            selection,
            (first, second),
            expected_selection_sha256=selection.digest,
            verify_review=lambda *_: True,
        )
    reused_actor = _receipt(
        selection.digest, case.case_id, "reviewer-2", stage=ReviewStage.ADJUDICATION
    )
    with pytest.raises(ValueError, match="no actor reuse"):
        freeze_corpus(
            selection,
            (first, second, reused_actor),
            expected_selection_sha256=selection.digest,
            verify_review=lambda *_: True,
        )


def test_label_receipt_cannot_be_rebound_to_changed_rubric_or_unknown_case() -> None:
    case = _candidate("case")
    selection = select_corpus(_RULES, (case,), verified_grants=(_grant(case),))
    receipt = _receipt(selection.digest, case.case_id, "reviewer-1")
    for changed_receipt in (
        replace(receipt, rubric_sha256=_hash("wrong-rubric")),
        replace(receipt, case_id="different-case"),
        replace(receipt, label="unapproved-label"),
    ):
        with pytest.raises(ValueError, match="does not bind"):
            freeze_corpus(
                selection,
                (changed_receipt,),
                expected_selection_sha256=selection.digest,
                verify_review=lambda *_: True,
            )
