"""Synthetic metadata tests for paired constraint relevance admission."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from hashlib import sha256

import pytest

from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_policy import SourceKind
from tests.evaluation.local_model_constraint_corpus import (
    ConstraintPair,
    PairBlocker,
    PairEndpoint,
    freeze_constraint_corpus,
    pair_id,
    select_constraint_corpus,
)
from tests.evaluation.local_model_corpus import (
    CorpusRules,
    LabelReceipt,
    ReviewStage,
    SourceEvidence,
    VerifiedProcessingGrant,
)

pytestmark = pytest.mark.evaluation


def _hash(label: str) -> str:
    return sha256(label.encode()).hexdigest()


_HELD = date(2026, 12, 1)
_TUNE = date(2026, 11, 1)
_RULES = CorpusRules(
    "constraint-relevance",
    _hash("rubric"),
    ("relevant", "irrelevant"),
    _HELD,
    "fixture-review-principal",
    _hash("exact-processing-scope"),
)


def _pair(
    name: str,
    *,
    when: date = _HELD,
    constraint: str = "",
    thread: str = "",
) -> ConstraintPair:
    return ConstraintPair(
        PairEndpoint(
            SourceEvidence(
                SourceKind.CONSTRAINT,
                Classification.SYNTHETIC_TEST,
                "c:" + name,
                "revision:1",
                _hash("constraint " + name),
                "status:1",
            ),
            constraint or "lineage:" + name,
            when,
        ),
        PairEndpoint(
            SourceEvidence(
                SourceKind.COMMUNICATION,
                Classification.SYNTHETIC_TEST,
                "message:" + name,
                "v1",
                _hash("message " + name),
                "paragraph:1",
            ),
            thread or "thread:" + name,
            when,
        ),
    )


def _grants(*pairs: ConstraintPair) -> tuple[VerifiedProcessingGrant, ...]:
    return tuple(
        VerifiedProcessingGrant(
            source,
            _RULES.processor_id,
            _RULES.processing_scope_sha256,
            _hash("receipt:" + source.source_ref + source.locator),
        )
        for source in dict.fromkeys(
            endpoint.evidence
            for pair in pairs
            for endpoint in (pair.constraint, pair.correspondence)
            if endpoint is not None
        )
    )


def _verify(rules: CorpusRules, role: SourceKind, grant: VerifiedProcessingGrant) -> bool:
    return (
        rules.task == "constraint-relevance"
        and grant.source.kind is role
        and grant.authorization_receipt_sha256
        == _hash("receipt:" + grant.source.source_ref + grant.source.locator)
    )


def test_two_exact_current_grants_and_pair_bound_blind_review() -> None:
    pair = _pair("paired")
    chosen = select_constraint_corpus(
        _RULES, (pair,), owner_grants=_grants(pair), verify_grant=_verify
    )
    (selected,) = chosen.pairs
    receipt = LabelReceipt(
        chosen.digest,
        _RULES.rubric_sha256,
        selected.case.candidate.case_id,
        "independent-human-fixture",
        ReviewStage.INDEPENDENT,
        "irrelevant",
        _hash("review"),
    )
    frozen = freeze_constraint_corpus(
        chosen,
        (receipt,),
        expected_selection_sha256=chosen.digest,
        verify_grant=_verify,
        verify_review=lambda verified, row: (
            verified == selected
            and row == receipt
            and row.selection_sha256 == chosen.digest
            and verified.constraint_grant.source.kind is SourceKind.CONSTRAINT
            and verified.correspondence_grant.source.kind is SourceKind.COMMUNICATION
        ),
    )
    assert frozen.corpus.adjudicated[0].reviews == (receipt,)
    assert frozen.corpus.synthetic_held_out_cases[0].expected == "irrelevant"
    assert frozen.corpus.source_backed_held_out_cases == ()
    assert chosen.blocker_counts == ()


@pytest.mark.parametrize("stale_field", ["version", "content_sha256", "locator"])
def test_one_stale_endpoint_excludes_only_the_pair(stale_field: str) -> None:
    stale = _pair("stale")
    fresh = _pair("fresh")
    left, right, *fresh_grants = _grants(stale, fresh)
    match stale_field:
        case "version":
            old_source = replace(right.source, version="superseded")
        case "content_sha256":
            old_source = replace(right.source, content_sha256=_hash("superseded"))
        case _:
            old_source = replace(right.source, locator="superseded")
    old_right = replace(right, source=old_source)
    selected = select_constraint_corpus(
        _RULES,
        (stale, fresh),
        owner_grants=(left, old_right, *fresh_grants),
        verify_grant=lambda *_: True,
    )
    assert tuple(item.constraint for item in selected.pairs) == (fresh.constraint,)
    assert selected.blocked_pairs == 1
    assert selected.blocker_counts == ((PairBlocker.NO_CURRENT_CORRESPONDENCE_GRANT, 1),)


@pytest.mark.parametrize("field", ["processor_id", "processing_scope_sha256"])
def test_conjunctive_principal_and_scope_binding(field: str) -> None:
    pair = _pair("rights")
    left, right = _grants(pair)
    rejected = (
        replace(left, processor_id="other")
        if field == "processor_id"
        else replace(left, processing_scope_sha256=_hash("other"))
    )
    selection = select_constraint_corpus(
        _RULES,
        (pair,),
        owner_grants=(rejected, right),
        verify_grant=lambda *_: True,
    )
    assert selection.pairs == ()
    assert selection.blocker_counts == ((PairBlocker.NO_CURRENT_CONSTRAINT_GRANT, 1),)


def test_ungranted_bridge_joins_constraint_lineage_to_correspondence_thread() -> None:
    tune = _pair("tune", when=_TUNE, constraint="lineage:shared")
    bridge = _pair("bridge", constraint="lineage:shared", thread="thread:shared")
    held = _pair("held", thread="thread:shared")
    distinct = _pair("distinct")
    items = (tune, bridge, held, distinct)
    grants = _grants(tune, held, distinct)
    expected = select_constraint_corpus(_RULES, items, owner_grants=grants, verify_grant=_verify)
    reordered = select_constraint_corpus(
        _RULES, items[::-1], owner_grants=grants[::-1], verify_grant=_verify
    )
    assert expected == reordered
    assert expected.digest == reordered.digest
    assert tuple(item.constraint for item in expected.pairs) == (distinct.constraint,)
    assert expected.blocked_pairs == 3
    assert dict(expected.blocker_counts) == {
        PairBlocker.FAMILY_CROSSES_CUTOFF: 3,
        PairBlocker.NO_CURRENT_CONSTRAINT_GRANT: 1,
        PairBlocker.NO_CURRENT_CORRESPONDENCE_GRANT: 1,
    }


def test_missing_role_has_count_and_pair_dates_cannot_straddle_cutoff() -> None:
    pair = _pair("straddle")
    assert pair.constraint is not None
    straddle = replace(pair, constraint=replace(pair.constraint, source_date=_TUNE))
    missing = replace(_pair("missing"), correspondence=None)
    chosen = select_constraint_corpus(
        _RULES,
        (straddle, missing),
        owner_grants=_grants(straddle),
        verify_grant=_verify,
    )
    assert chosen.pairs == ()
    assert chosen.blocked_pairs == 2
    assert dict(chosen.blocker_counts) == {
        PairBlocker.INCOMPLETE_OR_INVALID: 1,
        PairBlocker.FAMILY_CROSSES_CUTOFF: 1,
    }


def test_role_reuse_cannot_inflate_denominator_and_grant_receipts_are_distinct() -> None:
    pair = _pair("dup")
    left, right = _grants(pair)
    assert pair.constraint is not None and pair.correspondence is not None
    with pytest.raises(ValueError, match="Both exact source roles"):
        pair_id(pair.correspondence, pair.constraint)
    with pytest.raises(ValueError, match="Duplicate exact"):
        select_constraint_corpus(
            _RULES, (pair, pair), owner_grants=(left, right), verify_grant=_verify
        )
    chosen = select_constraint_corpus(
        _RULES,
        (pair,),
        verify_grant=lambda *_: True,
        owner_grants=(
            left,
            replace(right, authorization_receipt_sha256=left.authorization_receipt_sha256),
        ),
    )
    assert chosen.pairs == ()
    assert chosen.blocker_counts == ((PairBlocker.NON_DISTINCT_GRANTS, 1),)


def test_freeze_rejects_revoked_grants_and_tampered_pair_receipts() -> None:
    pair = _pair("freeze")
    selection = select_constraint_corpus(
        _RULES, (pair,), owner_grants=_grants(pair), verify_grant=_verify
    )
    with pytest.raises(ValueError, match="Both current"):
        freeze_constraint_corpus(
            selection,
            (),
            expected_selection_sha256=selection.digest,
            verify_grant=lambda _, role, __: role is SourceKind.CONSTRAINT,
            verify_review=lambda *_: True,
        )

    (accepted,) = selection.pairs
    tampered = replace(
        selection,
        pairs=(
            replace(
                accepted,
                constraint_grant=replace(
                    accepted.constraint_grant,
                    authorization_receipt_sha256=_hash("substituted"),
                ),
            ),
        ),
    )
    with pytest.raises(ValueError, match="Paired source inventory"):
        freeze_constraint_corpus(
            tampered,
            (),
            expected_selection_sha256=selection.digest,
            verify_grant=lambda *_: True,
            verify_review=lambda *_: True,
        )


def test_label_for_different_pair_contract_cannot_be_replayed() -> None:
    pair = _pair("review")
    accepted = select_constraint_corpus(
        _RULES, (pair,), owner_grants=_grants(pair), verify_grant=_verify
    )
    receipt = LabelReceipt(
        _hash("other-selection"),
        _RULES.rubric_sha256,
        accepted.pairs[0].case.candidate.case_id,
        "reviewer",
        ReviewStage.INDEPENDENT,
        "relevant",
        _hash("review"),
    )
    with pytest.raises(ValueError, match="Review does not bind"):
        freeze_constraint_corpus(
            accepted,
            (receipt,),
            expected_selection_sha256=accepted.digest,
            verify_grant=_verify,
            verify_review=lambda *_: True,
        )


def test_grant_verifier_checks_task_and_unverified_labels_do_not_freeze() -> None:
    pair = _pair("task")
    wrong_task = select_constraint_corpus(
        replace(_RULES, task="other-task"),
        (pair,),
        owner_grants=_grants(pair),
        verify_grant=_verify,
    )
    assert wrong_task.blocked_pairs == 1
    assert dict(wrong_task.blocker_counts) == {
        PairBlocker.NO_CURRENT_CONSTRAINT_GRANT: 1,
        PairBlocker.NO_CURRENT_CORRESPONDENCE_GRANT: 1,
    }
    accepted = select_constraint_corpus(
        _RULES,
        (pair,),
        owner_grants=_grants(pair),
        verify_grant=_verify,
    )
    receipt = LabelReceipt(
        accepted.digest,
        _RULES.rubric_sha256,
        accepted.pairs[0].case.candidate.case_id,
        "reviewer",
        ReviewStage.INDEPENDENT,
        "relevant",
        _hash("review"),
    )
    with pytest.raises(ValueError, match="authority or independence"):
        freeze_constraint_corpus(
            accepted,
            (receipt,),
            expected_selection_sha256=accepted.digest,
            verify_grant=_verify,
            verify_review=lambda *_: False,
        )
