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


@pytest.mark.parametrize("keep", ["constraint", "correspondence"])
@pytest.mark.parametrize("missing", ["absent", "invalid"])
def test_valid_endpoint_from_incomplete_pair_still_holds_cutoff(keep: str, missing: str) -> None:
    complete = _pair("held", constraint="lineage:joined", thread="thread:joined")
    tuning = _pair("tune", when=_TUNE, constraint="lineage:joined", thread="thread:joined")
    assert tuning.constraint is not None and tuning.correspondence is not None
    if keep == "constraint":
        source = tuning.correspondence
        invalid = replace(source, evidence=replace(source.evidence, locator="do not expose me"))
        partial = replace(tuning, correspondence=None if missing == "absent" else invalid)
    else:
        source = tuning.constraint
        invalid = replace(source, evidence=replace(source.evidence, locator="do not expose me"))
        partial = replace(tuning, constraint=None if missing == "absent" else invalid)
    chosen = select_constraint_corpus(
        _RULES,
        (complete, partial),
        owner_grants=_grants(complete),
        verify_grant=_verify,
    )
    assert chosen.pairs == ()
    assert chosen.selection.cases == ()
    assert "do not expose me" not in repr(chosen)
    assert chosen.blocked_pairs == 2
    assert dict(chosen.blocker_counts) == {
        PairBlocker.INCOMPLETE_OR_INVALID: 1,
        PairBlocker.FAMILY_CROSSES_CUTOFF: 1,
    }


def test_multiple_partial_endpoints_preserve_transitive_source_lineage() -> None:
    tuning = _pair("tune", when=_TUNE, constraint="lineage:early")
    early = _pair("early-hop", constraint="lineage:early")
    late = _pair("late-hop", constraint="lineage:late")
    held = _pair("held", constraint="lineage:late")
    unrelated = _pair("unrelated")
    assert early.constraint is not None and late.constraint is not None
    # Two isolated partial rows share an exact source across different owner
    # lineage identifiers; neither row has a grant or correspondence.
    late_constraint = replace(
        late.constraint,
        evidence=replace(late.constraint.evidence, source_ref=early.constraint.evidence.source_ref),
    )
    rows = (
        replace(tuning, correspondence=None),
        replace(early, correspondence=None),
        replace(late, constraint=late_constraint, correspondence=None),
        held,
        unrelated,
    )
    grants = _grants(held, unrelated)
    selected = select_constraint_corpus(_RULES, rows, owner_grants=grants, verify_grant=_verify)
    reversed_input = select_constraint_corpus(
        _RULES,
        rows[::-1],
        owner_grants=grants[::-1],
        verify_grant=_verify,
    )
    assert selected == reversed_input
    assert tuple(item.constraint for item in selected.pairs) == (unrelated.constraint,)
    assert selected.blocked_pairs == 4
    assert dict(selected.blocker_counts) == {
        PairBlocker.INCOMPLETE_OR_INVALID: 3,
        PairBlocker.FAMILY_CROSSES_CUTOFF: 1,
    }


@pytest.mark.parametrize("relation", ["lineage", "source", "content"])
def test_identifiable_undated_partial_holds_only_its_connected_family(relation: str) -> None:
    at_risk = _pair("at-risk")
    related = _pair("related", constraint="lineage:at-risk")
    safe = _pair("safe")
    known_same_side = replace(_pair("same-side", thread="thread:safe"), constraint=None)
    missing_identity = replace(_pair("missing-identity"), constraint=None, correspondence=None)
    unknown = _pair("unknown")
    assert at_risk.correspondence is not None and unknown.correspondence is not None
    endpoint = replace(unknown.correspondence, source_date=None)
    match relation:
        case "lineage":
            endpoint = replace(endpoint, family_ref=at_risk.correspondence.family_ref)
        case "source":
            endpoint = replace(
                endpoint,
                evidence=replace(
                    endpoint.evidence, source_ref=at_risk.correspondence.evidence.source_ref
                ),
            )
        case _:
            endpoint = replace(
                endpoint,
                evidence=replace(
                    endpoint.evidence, content_sha256=at_risk.correspondence.evidence.content_sha256
                ),
            )
    rows = (
        at_risk,
        related,
        safe,
        known_same_side,
        missing_identity,
        replace(unknown, constraint=None, correspondence=endpoint),
    )
    selected = select_constraint_corpus(
        _RULES,
        rows,
        owner_grants=_grants(at_risk, related, safe),
        verify_grant=_verify,
    )
    assert tuple(item.correspondence for item in selected.pairs) == (safe.correspondence,)
    assert selected.blocked_pairs == 5
    assert dict(selected.blocker_counts) == {
        PairBlocker.INCOMPLETE_OR_INVALID: 3,
        PairBlocker.FAMILY_CUTOFF_UNKNOWN: 2,
    }


def test_known_pairing_with_one_undated_role_holds_both_connected_families() -> None:
    linked_by_constraint = _pair("linked-constraint", constraint="lineage:undated")
    linked_by_thread = _pair("linked-thread", thread="thread:undated")
    incomplete = _pair("undated")
    assert incomplete.constraint is not None
    incomplete = replace(incomplete, constraint=replace(incomplete.constraint, source_date=None))
    grants = _grants(linked_by_constraint, linked_by_thread, incomplete)
    result = select_constraint_corpus(
        _RULES,
        (linked_by_constraint, linked_by_thread, incomplete),
        owner_grants=grants,
        verify_grant=_verify,
    )
    assert result.pairs == ()
    assert result.blocked_pairs == 3
    assert dict(result.blocker_counts) == {
        PairBlocker.INCOMPLETE_OR_INVALID: 1,
        PairBlocker.FAMILY_CUTOFF_UNKNOWN: 2,
    }
