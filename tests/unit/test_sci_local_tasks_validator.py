"""SCI-WP08 slice 1: candidate validation (SCI-T045).

Positive acceptance (stamped `candidate`, canonical order, deterministic digest)
and the adverse set: invented evidence, authority claims, floats, unknown and
duplicate keys, version mismatch, enums, spans, counts, basis points, duplicate
items and the local-only leak tripwire. Synthetic candidates only; no model.
"""

from __future__ import annotations

import json

import pytest

from my_pa.domain.sci_local_tasks.contracts import TaskContract
from my_pa.domain.sci_local_tasks.envelope import (
    EvidenceHandle,
    TaskEnvelope,
    TextInput,
    build_task_envelope,
)
from my_pa.domain.sci_local_tasks.registry import contract_for
from my_pa.domain.sci_local_tasks.validator import (
    AcceptedCandidate,
    CandidateValidation,
    validate_candidate,
    validate_candidate_text,
)
from my_pa.domain.sci_local_tasks.vocabulary import (
    AUTHORITY_CLAIM_KEYS,
    MAX_CANDIDATE_CHARACTERS,
    Decision,
    EpistemicClass,
    FieldClassification,
    RejectionReason,
)

R = RejectionReason
CLOUD = FieldClassification.CLOUD_ELIGIBLE
LOCAL = FieldClassification.LOCAL_ONLY
RELATION = contract_for("relation_proposal", 1)
ENTITY = contract_for("entity_disambiguation", 1)
SPANS = contract_for("evidence_span_extraction", 1)
SUMMARY = contract_for("situation_summary_candidate", 1)
CLASSIFY = contract_for("classification_candidate", 1)

HANDLES = (EvidenceHandle("ev_a", 120), EvidenceHandle("ev_b", 40), EvidenceHandle("ev_c", 9))
LOCAL_TEXT = "synthetic local excerpt: crane pick for level four slipped two working days"


def _envelope(contract: TaskContract = RELATION, texts: tuple[TextInput, ...] = ()) -> TaskEnvelope:
    return build_task_envelope(contract, HANDLES, texts)


def _relation(**overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "from_handle": "ev_a",
        "to_handle": "ev_b",
        "relation_type": "depends_on",
        "evidence_handles": ["ev_c", "ev_a"],
        "confidence_bp": 7_250,
    }
    item.update(overrides)
    return item


def _doc(*items: object, **top: object) -> dict[str, object]:
    document: dict[str, object] = {
        "task_kind": "relation_proposal",
        "contract_version": 1,
        "items": list(items),
    }
    document.update(top)
    return document


def _reasons(result: CandidateValidation) -> set[RejectionReason]:
    assert result.decision is Decision.REJECTED
    assert result.candidate is None
    return set(result.reasons)


def _accepted(result: CandidateValidation) -> AcceptedCandidate:
    assert result.decision is Decision.ACCEPTED, result.reasons
    assert result.candidate is not None
    return result.candidate


def test_a_conforming_relation_candidate_is_accepted_as_candidate() -> None:
    envelope = _envelope()
    candidate = _accepted(validate_candidate(RELATION, envelope, _doc(_relation())))
    assert candidate.epistemic_class is EpistemicClass.CANDIDATE
    assert [member.value for member in EpistemicClass] == ["candidate"]
    assert candidate.contract_digest == RELATION.digest
    assert candidate.envelope_digest == envelope.digest
    assert [json.loads(item) for item in candidate.items] == [
        {
            "confidence_bp": 7_250,
            "evidence_handles": ["ev_a", "ev_c"],
            "from_handle": "ev_a",
            "relation_type": "depends_on",
            "to_handle": "ev_b",
        }
    ]


def test_an_empty_item_list_is_an_accepted_empty_candidate() -> None:
    assert _accepted(validate_candidate(RELATION, _envelope(), _doc())).items == ()


def test_acceptance_is_deterministic_and_order_independent() -> None:
    envelope = _envelope()
    first = _relation()
    second = _relation(to_handle="ev_c", relation_type="blocks", evidence_handles=["ev_b"])
    one = _accepted(validate_candidate(RELATION, envelope, _doc(first, second)))
    two = _accepted(validate_candidate(RELATION, envelope, _doc(second, first)))
    assert one == two
    assert one.items == tuple(sorted(one.items))


def test_text_and_parsed_forms_agree() -> None:
    envelope = _envelope()
    document = _doc(_relation())
    assert validate_candidate_text(RELATION, envelope, json.dumps(document)) == (
        validate_candidate(RELATION, envelope, document)
    )


def test_an_invented_evidence_handle_is_rejected() -> None:
    envelope = _envelope()
    assert _reasons(
        validate_candidate(RELATION, envelope, _doc(_relation(evidence_handles=["ev_a", "ev_z"])))
    ) == {R.INVENTED_EVIDENCE}
    assert _reasons(validate_candidate(RELATION, envelope, _doc(_relation(to_handle="ev_q")))) == {
        R.INVENTED_EVIDENCE
    }


@pytest.mark.parametrize("key", sorted(AUTHORITY_CLAIM_KEYS))
def test_an_authority_claim_at_any_depth_is_rejected(key: str) -> None:
    envelope = _envelope()
    assert _reasons(validate_candidate(RELATION, envelope, _doc(_relation(**{key: True})))) == {
        R.AUTHORITY_CLAIM
    }
    top = _doc(_relation())
    top[key] = "yes"
    assert _reasons(validate_candidate(RELATION, envelope, top)) == {R.AUTHORITY_CLAIM}


def test_an_authority_claim_inside_a_span_is_rejected() -> None:
    envelope = _envelope(SPANS)
    item = {
        "span": {"handle": "ev_a", "start_cp": 0, "end_cp": 10, "confirmed": True},
        "span_role": "risk_statement",
        "confidence_bp": 5_000,
    }
    document = {"task_kind": "evidence_span_extraction", "contract_version": 1, "items": [item]}
    assert R.AUTHORITY_CLAIM in _reasons(validate_candidate(SPANS, envelope, document))


@pytest.mark.parametrize("text", ["0.72", "7250.0", "1e3", "NaN", "Infinity", "-Infinity"])
def test_a_float_confidence_in_text_is_rejected(text: str) -> None:
    raw = json.dumps(_doc(_relation(confidence_bp="__X__"))).replace('"__X__"', text)
    assert _reasons(validate_candidate_text(RELATION, _envelope(), raw)) == {R.FLOAT_VALUE}


def test_a_float_anywhere_in_a_parsed_document_is_rejected() -> None:
    envelope = _envelope()
    assert _reasons(validate_candidate(RELATION, envelope, _doc(_relation(confidence_bp=0.5)))) == {
        R.FLOAT_VALUE
    }
    assert R.FLOAT_VALUE in _reasons(
        validate_candidate(RELATION, envelope, _doc(_relation(), contract_version=1.0))
    )


@pytest.mark.parametrize("value", [-1, 10_001, 1 << 70])
def test_basis_points_outside_0_to_10000_are_rejected(value: int) -> None:
    assert _reasons(
        validate_candidate(RELATION, _envelope(), _doc(_relation(confidence_bp=value)))
    ) == {R.BASIS_POINTS_OUT_OF_RANGE}


@pytest.mark.parametrize("value", [0, 10_000])
def test_basis_points_bounds_are_inclusive(value: int) -> None:
    _accepted(validate_candidate(RELATION, _envelope(), _doc(_relation(confidence_bp=value))))


@pytest.mark.parametrize("value", [True, "7250", None, [7250]])
def test_basis_points_must_be_an_integer(value: object) -> None:
    assert _reasons(
        validate_candidate(RELATION, _envelope(), _doc(_relation(confidence_bp=value)))
    ) == {R.WRONG_TYPE}


def test_unknown_and_missing_keys_are_rejected() -> None:
    envelope = _envelope()
    assert _reasons(validate_candidate(RELATION, envelope, _doc(_relation(note="x")))) == {
        R.UNKNOWN_KEY
    }
    assert _reasons(validate_candidate(RELATION, envelope, _doc(_relation(), extra=1))) == {
        R.UNKNOWN_KEY
    }
    item = _relation()
    del item["confidence_bp"]
    assert _reasons(validate_candidate(RELATION, envelope, _doc(item))) == {R.MISSING_KEY}
    top = _doc(_relation())
    del top["items"]
    assert R.MISSING_KEY in _reasons(validate_candidate(RELATION, envelope, top))


def test_a_duplicate_json_key_is_rejected() -> None:
    raw = '{"task_kind":"relation_proposal","contract_version":1,"contract_version":1,"items":[]}'
    assert _reasons(validate_candidate_text(RELATION, _envelope(), raw)) == {R.DUPLICATE_KEY}


@pytest.mark.parametrize("raw", ["", "{", "[1,", "not json", b"{}"])
def test_malformed_text_is_rejected(raw: object) -> None:
    assert _reasons(validate_candidate_text(RELATION, _envelope(), raw)) == {R.MALFORMED_JSON}


def test_deep_nesting_is_rejected_not_crashed() -> None:
    raw = "[" * 5_000 + "]" * 5_000
    assert _reasons(validate_candidate_text(RELATION, _envelope(), raw)) <= {
        R.MALFORMED_JSON,
        R.NOT_AN_OBJECT,
    }
    nested: object = []
    for _ in range(20):
        nested = [nested]
    assert R.WRONG_TYPE in _reasons(
        validate_candidate(RELATION, _envelope(), _doc(_relation(evidence_handles=nested)))
    )


def test_an_oversized_candidate_is_rejected_unparsed() -> None:
    raw = " " * (MAX_CANDIDATE_CHARACTERS + 1)
    assert _reasons(validate_candidate_text(RELATION, _envelope(), raw)) == {R.OVERSIZED_CANDIDATE}


@pytest.mark.parametrize("document", [[], "x", 1, None])
def test_a_non_object_is_rejected(document: object) -> None:
    assert _reasons(validate_candidate(RELATION, _envelope(), document)) == {R.NOT_AN_OBJECT}


@pytest.mark.parametrize(
    "top",
    [
        {"contract_version": 2},
        {"contract_version": "1"},
        {"contract_version": True},
        {"task_kind": "entity_disambiguation"},
        {"task_kind": "RELATION_PROPOSAL"},
    ],
)
def test_a_contract_or_version_mismatch_is_rejected(top: dict[str, object]) -> None:
    assert _reasons(validate_candidate(RELATION, _envelope(), _doc(_relation(), **top))) == {
        R.CONTRACT_MISMATCH
    }


def test_an_envelope_built_for_another_contract_is_rejected() -> None:
    assert R.CONTRACT_MISMATCH in _reasons(
        validate_candidate(RELATION, _envelope(CLASSIFY), _doc(_relation()))
    )


def test_enum_violations_are_rejected() -> None:
    envelope = _envelope()
    for value in ("causes", "Depends_On", "confirmed"):
        assert _reasons(
            validate_candidate(RELATION, envelope, _doc(_relation(relation_type=value)))
        ) == {R.ENUM_VIOLATION}
    assert _reasons(validate_candidate(RELATION, envelope, _doc(_relation(relation_type=3)))) == {
        R.WRONG_TYPE
    }


def test_item_count_is_bounded() -> None:
    envelope = _envelope()
    items = [
        _relation(confidence_bp=index, relation_type=kind, to_handle=to)
        for index, (kind, to) in enumerate(
            (kind, to)
            for kind in ("depends_on", "blocks", "supersedes", "same_subject", "related_context")
            for to in ("ev_a", "ev_b", "ev_c", "ev_a")
        )
    ]
    assert len(items) > RELATION.output_schema.max_items
    assert R.COUNT_EXCEEDED in _reasons(validate_candidate(RELATION, envelope, _doc(*items)))


def test_evidence_handle_count_is_bounded_and_required() -> None:
    envelope = _envelope()
    assert _reasons(
        validate_candidate(RELATION, envelope, _doc(_relation(evidence_handles=[])))
    ) == {R.COUNT_BELOW_MINIMUM}
    assert _reasons(
        validate_candidate(RELATION, envelope, _doc(_relation(evidence_handles=["ev_a"] * 9)))
    ) == {R.COUNT_EXCEEDED}


def test_duplicate_handles_collapse_under_a_collapse_contract() -> None:
    candidate = _accepted(
        validate_candidate(
            RELATION, _envelope(), _doc(_relation(evidence_handles=["ev_c", "ev_a", "ev_c"]))
        )
    )
    assert json.loads(candidate.items[0])["evidence_handles"] == ["ev_a", "ev_c"]


def test_identical_items_collapse_under_a_collapse_contract() -> None:
    envelope = _envelope()
    once = _accepted(validate_candidate(RELATION, envelope, _doc(_relation())))
    twice = _accepted(validate_candidate(RELATION, envelope, _doc(_relation(), _relation())))
    assert once == twice


def test_conflicting_items_with_one_identity_are_always_rejected() -> None:
    assert _reasons(
        validate_candidate(RELATION, _envelope(), _doc(_relation(), _relation(confidence_bp=1_000)))
    ) == {R.DUPLICATE_ITEM}


def _entity(**overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "mention_handle": "ev_a",
        "candidate_handle": "ev_b",
        "match": "same_entity",
        "evidence_handles": ["ev_a", "ev_b"],
        "confidence_bp": 6_000,
    }
    item.update(overrides)
    return item


def _entity_doc(*items: object) -> dict[str, object]:
    return {"task_kind": "entity_disambiguation", "contract_version": 1, "items": list(items)}


def test_a_reject_contract_rejects_identical_items_and_handles() -> None:
    envelope = _envelope(ENTITY)
    _accepted(validate_candidate(ENTITY, envelope, _entity_doc(_entity())))
    assert _reasons(validate_candidate(ENTITY, envelope, _entity_doc(_entity(), _entity()))) == {
        R.DUPLICATE_ITEM
    }
    assert _reasons(
        validate_candidate(
            ENTITY, envelope, _entity_doc(_entity(evidence_handles=["ev_a", "ev_a"]))
        )
    ) == {R.DUPLICATE_ITEM}


def _span_doc(start: object, end: object, handle: object = "ev_b") -> dict[str, object]:
    item = {
        "span": {"handle": handle, "start_cp": start, "end_cp": end},
        "span_role": "date_commitment",
        "confidence_bp": 9_000,
    }
    return {"task_kind": "evidence_span_extraction", "contract_version": 1, "items": [item]}


def test_a_span_inside_its_handle_extent_is_accepted() -> None:
    envelope = _envelope(SPANS)
    _accepted(validate_candidate(SPANS, envelope, _span_doc(0, 40)))
    _accepted(validate_candidate(SPANS, envelope, _span_doc(39, 40)))


@pytest.mark.parametrize(("start", "end"), [(0, 41), (-1, 5), (5, 5), (6, 5)])
def test_a_span_outside_its_bounds_is_rejected(start: int, end: int) -> None:
    assert _reasons(validate_candidate(SPANS, _envelope(SPANS), _span_doc(start, end))) == {
        R.SPAN_OUT_OF_BOUNDS
    }


def test_span_handle_and_types_are_checked() -> None:
    envelope = _envelope(SPANS)
    assert _reasons(validate_candidate(SPANS, envelope, _span_doc(0, 4, "ev_z"))) == {
        R.INVENTED_EVIDENCE
    }
    assert _reasons(validate_candidate(SPANS, envelope, _span_doc(0.0, 4))) == {R.FLOAT_VALUE}
    assert _reasons(validate_candidate(SPANS, envelope, _span_doc("0", 4))) == {R.WRONG_TYPE}


def _summary_doc(summary: object) -> dict[str, object]:
    item = {
        "summary": summary,
        "question_family": "outcome_risk",
        "evidence_handles": ["ev_a"],
        "confidence_bp": 4_000,
    }
    return {"task_kind": "situation_summary_candidate", "contract_version": 1, "items": [item]}


def _summary_envelope() -> TaskEnvelope:
    return _envelope(
        SUMMARY,
        (
            TextInput("question", "synthetic: will level four finish on time?", CLOUD),
            TextInput("local_excerpt", LOCAL_TEXT, LOCAL),
        ),
    )


def test_a_neutral_summary_is_accepted() -> None:
    _accepted(
        validate_candidate(
            SUMMARY, _summary_envelope(), _summary_doc("Level four finish is at risk.")
        )
    )


def test_local_only_text_copied_into_a_cloud_eligible_output_is_a_classification_violation() -> (
    None
):
    leaked = "Risk: " + LOCAL_TEXT[10:50] + "."
    assert _reasons(validate_candidate(SUMMARY, _summary_envelope(), _summary_doc(leaked))) == {
        R.CLASSIFICATION_VIOLATION
    }
    # Fewer than the window's consecutive code points is below the tripwire.
    short = "Risk-" + LOCAL_TEXT[10:41] + "-"
    _accepted(validate_candidate(SUMMARY, _summary_envelope(), _summary_doc(short)))


@pytest.mark.parametrize("summary", ["", "   ", "x" * 601])
def test_output_text_is_bounded(summary: str) -> None:
    assert _reasons(validate_candidate(SUMMARY, _summary_envelope(), _summary_doc(summary))) == {
        R.TEXT_OUT_OF_BOUNDS
    }


def test_reasons_are_sorted_unique_and_complete() -> None:
    document = _doc(
        _relation(evidence_handles=["ev_z"], confidence_bp=0.5, approved=True, extra=1),
        contract_version=2,
    )
    result = validate_candidate(RELATION, _envelope(), document)
    assert result.reasons == tuple(sorted(set(result.reasons), key=lambda reason: reason.value))
    assert set(result.reasons) == {
        R.AUTHORITY_CLAIM,
        R.CONTRACT_MISMATCH,
        R.FLOAT_VALUE,
        R.INVENTED_EVIDENCE,
        R.UNKNOWN_KEY,
    }


def test_classification_candidate_collapses_identical_and_rejects_conflicting_labels() -> None:
    envelope = _envelope(CLASSIFY)
    item = {"subject_handle": "ev_a", "label": "schedule", "evidence_handles": ["ev_a"]}
    item["confidence_bp"] = 8_000

    def doc(*items: object) -> dict[str, object]:
        return {
            "task_kind": "classification_candidate",
            "contract_version": 1,
            "items": list(items),
        }

    assert len(_accepted(validate_candidate(CLASSIFY, envelope, doc(item, item))).items) == 1
    assert _reasons(
        validate_candidate(CLASSIFY, envelope, doc(item, {**item, "label": "cost"}))
    ) == {R.DUPLICATE_ITEM}


def test_a_validation_result_cannot_be_both_accepted_and_reasoned() -> None:
    accepted = _accepted(validate_candidate(RELATION, _envelope(), _doc()))
    with pytest.raises(ValueError):
        CandidateValidation(Decision.REJECTED, (), accepted)
    with pytest.raises(ValueError):
        CandidateValidation(Decision.ACCEPTED, (R.UNKNOWN_KEY,), accepted)
    with pytest.raises(ValueError):
        CandidateValidation(Decision.ACCEPTED, (), None)
    with pytest.raises(ValueError):
        AcceptedCandidate("fact", accepted.task_kind, "", "", (), "")  # type: ignore[arg-type]


def test_nothing_in_the_package_promotes_a_candidate() -> None:
    import my_pa.domain.sci_local_tasks.validator as validator

    public = set(validator.__all__)
    assert not {name for name in public if "promot" in name or "approve" in name}
    assert not hasattr(AcceptedCandidate, "promote")
