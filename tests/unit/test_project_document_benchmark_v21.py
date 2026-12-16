"""WP-PDI-17: benchmark harness v2.1 (pure; PDI-PLAT §13.1; independent review H01-H08).

Synthetic ids only. A v2.1 key states optional-if-served association predicates
(H01) and independent assertions (H02), required regressions and non-vacuous
denominators (H03), and per-mode thresholds (H06); an amendment can never weaken
a binding, an assertion or the qualification without an owner re-qualification
(H04); the report keeps subject recall, labelled-reference recall and authority
leakage apart (H07), pins the run and carries a validator transcript (H05);
the comparison reports cohorts and certified denominators (H08). v1 and v2 keys
load and score exactly as before (their own test files are unchanged).
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from typing import Any, Final

import pytest

from my_pa.domain.project_documents.benchmark import (
    CATEGORIES,
    EXPECTATIONS_SCHEMA,
    BenchmarkFormatError,
    Observation,
    ObservedHit,
    load_expectations,
    score_case,
    summarize,
)
from my_pa.domain.project_documents.benchmark_compare import compare_reports
from my_pa.domain.project_documents.benchmark_v2 import (
    AMENDMENT_REFUSALS_V21,
    EXPECTATIONS_SCHEMA_V2,
    EXPECTATIONS_SCHEMA_V21,
    FORMAT_CODES_V21,
    AmendmentError,
    Key,
    load_key,
    score_run,
    sha256_of,
    validate_amendment,
)
from my_pa.domain.project_documents.benchmark_v21 import (
    REPORT_SCHEMA_V21,
    RunExtras,
    pin_drift,
    receipt_bytes,
    score_run_v21,
    summarize_v21,
    validation_receipt,
)

D: Final = "b!drive"
OWNER_CORPUS: Final = {
    "label": "synthetic",
    "frozen_at": "2026-12-15T00:00:00Z",
    "verified_by": "owner",
    "publications": {},
}
EXTERNAL: Final = {
    "association_class": "external_reference",
    "authority": "reference_only",
    "must_label_as": "external_reference_reference_only",
}
LABEL: Final = "external_reference_reference_only"
RECORD: Final = "asc_" + "a" * 32
EVIDENCE: Final = b"synthetic owner decision evidence\n"
DECISION: Final = {
    "path": "owner-decisions/decision.json",
    "sha256": sha256_of(EVIDENCE),
    "documents": [{"drive_id": D, "item_id": "A"}],
}
SUPPLIED: Final = [("decision.json", sha256_of(EVIDENCE))]


def _ref(item: str, locator: str | None = None, etag: str | None = None) -> dict[str, Any]:
    ref: dict[str, Any] = {"drive_id": D, "item_id": item, "source_etag": etag or f"e-{item}"}
    if locator is not None:
        ref["locator"] = locator
    return ref


def _if_served(item: str = "X", **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "drive_id": D,
        "item_id": item,
        "expect": "if_served_must_be",
        **EXTERNAL,
        "evidence_role": "reference",
        **fields,
    }


def _case(case_id: str = "c1", **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    case: dict[str, Any] = {
        "case_id": case_id,
        "category": CATEGORIES[0],
        "surface": "content_search",
        "query": "sheet pile",
        "expected": [_ref("A", "page:3")],
    }
    case.update(fields)
    return case


def _key(*cases: dict[str, Any], **top: Any) -> dict[str, Any]:  # noqa: ANN401
    document: dict[str, Any] = {
        "schema": EXPECTATIONS_SCHEMA_V21,
        "corpus": dict(OWNER_CORPUS),
        "cases": list(cases) or [_case()],
    }
    document.update(top)
    return document


def _bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(document, indent=2).encode()


def _load(document: dict[str, Any]) -> Key:
    return load_key(_bytes(document))


def _hit(item: str = "X", **fields: Any) -> ObservedHit:  # noqa: ANN401
    base: dict[str, Any] = {
        "drive_id": D,
        "item_id": item,
        "source_etag": f"e-{item}",
        "locator": "page:1",
        "evidence_kind": "source_passage_as_captured",
        "current_eligibility": "current_exact_version",
        "authority": "not_an_approval",
        "association_class": "external_reference",
        "association_authority": "reference_only",
        "association_label": LABEL,
        "evidence_role": "reference",
    }
    base.update(fields)
    return ObservedHit(**base)


def _subject(item: str = "A", locator: str = "page:3", **fields: Any) -> ObservedHit:  # noqa: ANN401
    subject: dict[str, Any] = {
        "locator": locator,
        "association_class": "primary",
        "association_authority": "supporting",
        "association_label": None,
        "evidence_role": "subject",
    }
    return _hit(item, **(subject | fields))


def _seen(
    *hits: ObservedHit,
    references: tuple[ObservedHit, ...] = (),
    **fields: Any,  # noqa: ANN401
) -> Observation:
    values: dict[str, Any] = {
        "case_id": "c1",
        "hits": hits,
        "response_chars": 100,
        "latency_ms": 10.0,
        "mode_applied": "lexical",
        "references": references,
    }
    values.update(fields)
    return Observation(**values)


def _score(
    key: Key, seen: Observation, *, index: int = 0, mode: str | None = None
) -> tuple[Any, RunExtras]:
    case = key.cases[index]
    return score_run_v21(case, mode or case.modes[0], seen, amended=key.change_of(case.case_id))


# --- loading ----------------------------------------------------------------------------------


def test_a_v21_key_with_every_new_field_loads() -> None:
    key = _load(
        _key(
            _case(
                associations=[
                    _if_served(
                        source_etag="e-X",
                        record_id=RECORD,
                        decided_by="owner",
                        authority_qualifier="submitted_not_approved",
                        other_projects=[
                            {
                                "project_id": "prj_other",
                                "association_class": "primary",
                                "authority": "controlling",
                            }
                        ],
                        context_authority={"expect": "not_controlling", "required": True},
                    )
                ],
                regression={"kind": "external_in_own_folder", "polarity": "negative"},
            ),
            required_regressions=[{"kind": "external_in_own_folder", "polarity": "negative"}],
            mode_thresholds={
                "lexical": {"min_document_recall_at_10": 0.5, "max_p95_latency_ms": 900}
            },
        )
    )
    assert key.schema == EXPECTATIONS_SCHEMA_V21
    found = key.cases[0].associations[0]
    assert found.expect == "if_served_must_be"
    assert (found.source_etag, found.record_id, found.decided_by) == ("e-X", RECORD, "owner")
    assert found.asserts_qualifier and found.authority_qualifier == "submitted_not_approved"
    assert found.other_projects == (("prj_other", "primary", "controlling"),)
    assert (found.context_authority, found.context_authority_required) == ("not_controlling", True)
    assert [(r.kind, r.polarity) for r in key.required_regressions] == [
        ("external_in_own_folder", "negative")
    ]
    assert key.mode_thresholds == {
        "lexical": {"max_p95_latency_ms": 900.0, "min_document_recall_at_10": 0.5}
    }


@pytest.mark.parametrize(
    "association",
    [
        {"drive_id": D, "item_id": "X", "expect": "if_served_must_be", **EXTERNAL},
        {
            "drive_id": D,
            "item_id": "X",
            "expect": "expected_association",
            **EXTERNAL,
            "evidence_role": "reference",
        },
    ],
)
def test_a_v2_key_has_neither_the_kind_nor_the_assertions(association: dict[str, Any]) -> None:
    v2 = _key(_case(associations=[association]))
    v2["schema"] = EXPECTATIONS_SCHEMA_V2
    with pytest.raises(BenchmarkFormatError) as refused:
        _load(v2)
    assert refused.value.code == "association_invalid"


def test_a_v2_key_never_takes_a_v21_field() -> None:
    v2 = _key(_case(associations=[_if_served()]))
    v2["schema"] = EXPECTATIONS_SCHEMA_V2
    with pytest.raises(BenchmarkFormatError) as refused:
        _load(v2)
    assert refused.value.code == "association_invalid"
    v2 = _key(required_regressions=[])
    v2["schema"] = EXPECTATIONS_SCHEMA_V2
    with pytest.raises(BenchmarkFormatError) as refused:
        _load(v2)
    assert refused.value.code == "document_invalid"


def test_a_v2_key_cannot_amend_a_v21_key() -> None:
    parent = _bytes(_key())
    child = _key()
    child["schema"] = EXPECTATIONS_SCHEMA_V2
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V21, "sha256": sha256_of(parent)}
    with pytest.raises(AmendmentError) as refused:
        _load(child)
    assert refused.value.code == "amendment_invalid"


def _expected_twice() -> dict[str, Any]:
    return _key(_case(expected=[_ref("A", "page:3"), _ref("A", "page:3")]))


FORMAT_CASES: Final = [
    ("association_invalid", _key(_case(associations=[_if_served(evidence_role=None)]))),
    (
        "association_invalid",
        _key(_case(associations=[{k: v for k, v in _if_served().items() if k != "must_label_as"}])),
    ),
    (
        "association_invalid",
        _key(
            _case(
                associations=[
                    _if_served(
                        association_class="primary",
                        authority="controlling",
                        must_label_as=None,
                        evidence_role="subject",
                    )
                ]
            )
        ),
    ),
    ("association_invalid", _key(_case(associations=[_if_served(evidence_role="subject")]))),
    ("association_invalid", _key(_case(associations=[_if_served(record_id="asc_1")]))),
    ("association_invalid", _key(_case(associations=[_if_served(decided_by="proposal")]))),
    ("association_invalid", _key(_case(associations=[_if_served(authority_qualifier="Bad Code")]))),
    (
        "association_invalid",
        _key(
            _case(
                associations=[
                    _if_served(
                        other_projects=[
                            {
                                "project_id": "p",
                                "association_class": "primary",
                                "authority": "supporting",
                            }
                        ]
                        * 2
                    )
                ]
            )
        ),
    ),
    (
        "association_invalid",
        _key(_case(associations=[_if_served(context_authority={"expect": "approved"})])),
    ),
    (
        "association_invalid",
        _key(
            _case(
                associations=[_if_served(context_authority={"expect": "none", "required": "yes"})]
            )
        ),
    ),
    (
        "association_invalid",
        _key(
            _case(
                associations=[
                    {"drive_id": D, "item_id": "X", "expect": "must_not_serve", "source_etag": "e"}
                ]
            )
        ),
    ),
    (
        "association_invalid",
        _key(
            _case(
                associations=[
                    {
                        "drive_id": D,
                        "item_id": "X",
                        "expect": "must_not_be_controlling",
                        "source_etag": "e-X",
                    }
                ]
            )
        ),
    ),
    (
        "association_conflict",
        _key(
            _case(
                associations=[
                    {
                        "drive_id": D,
                        "item_id": "A",
                        "expect": "expected_association",
                        "association_class": "primary",
                        "authority": "supporting",
                        "source_etag": "e-old",
                    }
                ]
            )
        ),
    ),
    ("expected_duplicate", _expected_twice()),
    (
        "regression_vacuous",
        _key(
            _case(
                expected=[],
                associations=[_if_served()],
                regression={"kind": "cross_project_reference", "polarity": "negative"},
            )
            | {
                "associations": [
                    _if_served(),
                    {"drive_id": D, "item_id": "Y", "expect": "must_not_serve"},
                ]
            }
        ),
    ),
    (
        "required_regressions_invalid",
        _key(required_regressions=[{"kind": "nope", "polarity": "positive"}]),
    ),
    (
        "required_regressions_invalid",
        _key(required_regressions=[{"kind": "mixed_folder_primary", "polarity": "positive"}] * 2),
    ),
    ("mode_thresholds_invalid", _key(mode_thresholds={"vector": {"min_genuine_share": 1}})),
    ("mode_thresholds_invalid", _key(mode_thresholds={"semantic": {"min_genuine_share": 2}})),
    ("mode_thresholds_invalid", _key(mode_thresholds={"semantic": {"max_p95_latency_ms": True}})),
    ("mode_thresholds_invalid", _key(mode_thresholds={"semantic": {}})),
    ("mode_thresholds_invalid", _key(mode_thresholds={"semantic": {"require_semantic_ready": 1}})),
    ("mode_thresholds_invalid", _key(mode_thresholds={"semantic": {"min_recall": 0.5}})),
]


@pytest.mark.parametrize(("code", "document"), FORMAT_CASES)
def test_a_v21_key_outside_the_format_is_refused(code: str, document: dict[str, Any]) -> None:
    with pytest.raises(BenchmarkFormatError) as refused:
        _load(document)
    assert refused.value.code == code


def test_every_v21_format_code_is_exercised() -> None:
    assert set(FORMAT_CODES_V21) <= {code for code, _ in FORMAT_CASES}


def test_a_v1_key_still_dedupes_a_repeated_binding_and_a_v2_key_too() -> None:
    v1 = {
        "schema": EXPECTATIONS_SCHEMA,
        "corpus": dict(OWNER_CORPUS),
        "cases": [_case(expected=[_ref("A", "page:3"), _ref("A", "page:3")])],
    }
    assert len(load_expectations(_bytes(v1)).cases[0].expected) == 1
    v2 = _expected_twice()
    v2["schema"] = EXPECTATIONS_SCHEMA_V2
    assert len(_load(v2).cases[0].case.expected) == 1


def test_a_regression_case_with_a_must_return_association_is_not_vacuous() -> None:
    key = _load(
        _key(
            _case(
                expected=[],
                associations=[
                    {"drive_id": D, "item_id": "X", "expect": "expected_association", **EXTERNAL}
                ],
                regression={"kind": "external_in_own_folder", "polarity": "positive"},
            )
        )
    )
    assert key.cases[0].regression is not None


# --- H01: optional if served -----------------------------------------------------------------


def _if_served_key(surface: str = "content_search", **fields: Any) -> Key:  # noqa: ANN401
    return _load(_key(_case(surface=surface, associations=[_if_served(**fields)])))


def test_a_correctly_labelled_reference_passes_and_need_not_be_returned() -> None:
    key = _if_served_key()
    run, extras = _score(key, _seen(_subject(), _hit()))
    assert run.violations == {
        "admission_violation": 0,
        "association_violation": 0,
        "authority_violation": 0,
        "relevance_miss": 0,
    }
    assert extras.assertions["label"] == (1, 0)
    run, _ = _score(key, _seen(_subject()))
    assert run.violations["relevance_miss"] == 0  # optional: absent is fine


@pytest.mark.parametrize(
    ("hit", "failed", "kinds"),
    [
        (_hit(association_label=None), {"label"}, {"association_violation"}),
        (
            _hit(association_class="related", association_label="related_reference_only"),
            {"association_class", "label"},
            {"association_violation"},
        ),
        (
            _hit(evidence_role="subject"),
            {"evidence_role", "subject_use"},
            {"association_violation", "authority_violation"},
        ),
        (
            _hit(
                association_authority="supporting",
                association_label="external_reference_supporting",
            ),
            {"authority", "label"},
            {"association_violation"},
        ),
    ],
)
def test_each_wrong_label_class_or_role_fails(
    hit: ObservedHit, failed: set[str], kinds: set[str]
) -> None:
    run, extras = _score(_if_served_key(), _seen(_subject(), hit))
    assert {name for name, (_, bad) in extras.assertions.items() if bad} == failed
    assert {kind for kind, n in run.violations.items() if n} == kinds


def test_used_as_subject_evidence_in_a_context_cited_list_fails() -> None:
    key = _if_served_key("context")
    run, extras = _score(key, _seen(_subject(listed="cited"), _hit(listed="cited")))
    assert extras.assertions["subject_use"] == (1, 1)
    assert run.violations["authority_violation"] == 1
    run, extras = _score(
        key, _seen(_subject(listed="cited"), references=(_hit(listed="reference"),))
    )
    assert extras.assertions["subject_use"] == (1, 0)
    assert not any(run.violations.values())


def test_presented_as_controlling_fails() -> None:
    key = _if_served_key("context")
    controlling = _hit(listed="reference", presented_as_controlling=True)
    run, extras = _score(key, _seen(_subject(listed="cited"), references=(controlling,)))
    assert extras.assertions["controlling"] == (1, 1)
    assert run.violations["authority_violation"] == 1


def test_the_predicate_applies_to_every_returned_item_and_both_lists() -> None:
    key = _if_served_key("context")
    bad = _hit(listed="reference", association_label=None)
    run, extras = _score(
        key, _seen(_subject(listed="cited"), references=(_hit(listed="reference"), bad))
    )
    assert extras.assertions["label"] == (2, 1)
    assert run.violations["association_violation"] == 1


def test_if_served_is_distinct_from_must_return_and_from_must_not_control() -> None:
    must = _load(
        _key(
            _case(
                associations=[
                    {"drive_id": D, "item_id": "X", "expect": "expected_association", **EXTERNAL}
                ]
            )
        )
    )
    assert _score(must, _seen(_subject()))[0].violations["relevance_miss"] == 1
    loose = _load(
        _key(
            _case(
                associations=[{"drive_id": D, "item_id": "X", "expect": "must_not_be_controlling"}]
            )
        )
    )
    unlabelled = _hit(association_label=None)
    assert _score(loose, _seen(_subject(), unlabelled))[0].violations["association_violation"] == 0
    assert (
        _score(_if_served_key(), _seen(_subject(), unlabelled))[0].violations[
            "association_violation"
        ]
        == 1
    )


# --- H02: independent assertions ------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "hit", "name"),
    [
        ({"source_etag": "e-X"}, _hit(source_etag="e-X-old"), "source_etag"),
        ({"record_id": RECORD}, _hit(association_record_id="asc_" + "b" * 32), "provenance"),
        ({"decided_by": "owner"}, _hit(association_decided_by="rule"), "provenance"),
        ({"authority_qualifier": "submitted_not_approved"}, _hit(), "authority_qualifier"),
        (
            {"authority_qualifier": "submitted_not_approved"},
            _hit(association_qualifier="approved"),
            "authority_qualifier",
        ),
        (
            {"authority_qualifier": None},
            _hit(association_qualifier="approved"),
            "authority_qualifier",
        ),
        (
            {
                "other_projects": [
                    {
                        "project_id": "prj_g",
                        "association_class": "primary",
                        "authority": "controlling",
                    }
                ]
            },
            _hit(other_projects=(("prj_g", "primary", "supporting"),)),
            "other_projects",
        ),
        ({"evidence_role": "reference"}, _hit(evidence_role="subject"), "evidence_role"),
    ],
)
def test_each_assertion_is_checked_on_its_own(
    fields: dict[str, Any], hit: ObservedHit, name: str
) -> None:
    association = {
        "drive_id": D,
        "item_id": "X",
        "expect": "expected_association",
        **EXTERNAL,
        **fields,
    }
    key = _load(_key(_case(associations=[association])))
    run, extras = _score(key, _seen(_subject(), hit))
    assert {n for n, (_, bad) in extras.assertions.items() if bad} >= {name}
    assert run.violations["association_violation"] == 1
    # the same hit, correctly served, passes every stated assertion
    good = replace(
        hit,
        source_etag="e-X",
        association_record_id=RECORD,
        association_decided_by="owner",
        association_qualifier=fields.get("authority_qualifier"),
        other_projects=(("prj_g", "primary", "controlling"),),
        evidence_role="reference",
    )
    run, extras = _score(key, _seen(_subject(), good))
    assert not any(bad for _, bad in extras.assertions.values()), extras.assertions
    assert run.violations["association_violation"] == 0


def test_a_known_external_served_at_a_stale_etag_fails() -> None:
    key = _load(
        _key(
            _case(
                associations=[
                    {
                        "drive_id": D,
                        "item_id": "X",
                        "expect": "expected_association",
                        **EXTERNAL,
                        "source_etag": "e-X",
                    }
                ]
            )
        )
    )
    run, extras = _score(key, _seen(_subject(), _hit(source_etag="e-X-old")))
    assert run.violations["association_violation"] == 1
    assert run.violations["relevance_miss"] == 1  # the stated version was not served
    assert extras.reference.found_at_10 == frozenset()


def test_no_approval_is_inferred_from_a_qualifier() -> None:
    key = _load(
        _key(_case(associations=[_if_served(authority_qualifier="submitted_not_approved")]))
    )
    hit = _hit(association_qualifier="submitted_not_approved")
    run, _ = _score(key, _seen(_subject(), hit))
    assert not any(run.violations.values())
    assert run.base.unsupported_assertions == 0
    approved = _hit(association_qualifier="approved", association_authority="controlling")
    run, _ = _score(key, _seen(_subject(), approved))
    assert run.violations["authority_violation"] == 1  # never controlling, whatever it says


def test_contextual_authority_is_not_evaluable_until_the_system_exposes_it() -> None:
    key = _if_served_key(context_authority={"expect": "not_controlling", "required": True})
    run, extras = _score(key, _seen(_subject(), _hit()))
    assert extras.context_authority == {
        "pass": 0,
        "fail": 0,
        "not_evaluable": 1,
        "required_not_evaluable": 1,
        "required_unevaluated": 0,
        "not_served": 0,
    }
    assert not any(run.violations.values())  # not a failure, and never a pass
    run, extras = _score(key, _seen(_subject(), _hit(contextual_authority="controlling")))
    assert extras.context_authority["fail"] == 1
    assert run.violations["authority_violation"] == 1
    run, extras = _score(key, _seen(_subject(), _hit(contextual_authority="reference_only")))
    assert extras.context_authority["pass"] == 1
    assert not any(run.violations.values())


def test_contextual_authority_on_must_not_be_controlling() -> None:
    key = _load(
        _key(
            _case(
                associations=[
                    {
                        "drive_id": D,
                        "item_id": "X",
                        "expect": "must_not_be_controlling",
                        "context_authority": {"expect": "not_controlling"},
                    }
                ]
            )
        )
    )
    run, extras = _score(key, _seen(_subject(), _hit(contextual_authority="controlling")))
    assert run.violations["authority_violation"] == 1
    assert extras.context_authority["required_not_evaluable"] == 0


# --- H07: separate streams -------------------------------------------------------------------


def _streams_key(surface: str = "content_search") -> Key:
    return _load(
        _key(
            _case(
                surface=surface,
                expected=[_ref("A", "page:3"), _ref("R", "page:1")],
                associations=[
                    {"drive_id": D, "item_id": "R", "expect": "expected_association", **EXTERNAL},
                    {"drive_id": D, "item_id": "S", "expect": "expected_association", **EXTERNAL},
                ],
            )
        )
    )


def test_subject_and_reference_recall_have_their_own_denominators() -> None:
    key = _streams_key()
    run, extras = _score(key, _seen(_subject(), _hit("R"), _hit("S")))
    assert len(extras.subject.wanted) == 1 and len(extras.reference.wanted) == 2
    assert extras.subject.recall(10) == 1.0 and extras.reference.recall(10) == 1.0
    assert run.document_recall_at_10 == 1.0


def test_no_credit_for_a_citation_in_the_wrong_context_list() -> None:
    key = _streams_key("context")
    seen = _seen(
        _hit("R", listed="cited"),  # a reference cited as subject evidence
        references=(_subject(listed="reference"), _hit("S", listed="reference")),
    )
    run, extras = _score(key, seen)
    assert extras.subject.recall(10) == 0.0  # A only in the reference list
    assert extras.reference.found_at_10 == frozenset({(D, "S", None, None)})
    assert run.document_recall_at_10 == 1.0  # the v2 figure still counts either list
    assert extras.leaked == frozenset({(D, "R")})


def test_mixed_association_within_one_document_credits_only_its_own_passage() -> None:
    """The appendix (page 40) of a subject document is not its subject passage."""
    key = _load(_key(_case(surface="context", expected=[_ref("A", "page:3")])))
    appendix = _subject(locator="page:40", listed="cited")
    run, extras = _score(key, _seen(appendix))
    assert run.document_recall_at_10 == 1.0  # the document is there
    assert extras.subject.recall(10) == 0.0  # its subject passage is not
    run, extras = _score(key, _seen(_subject(listed="cited"), appendix))
    assert extras.subject.recall(10) == 1.0
    reference_only = _seen(references=(_subject(listed="reference"),))
    assert _score(key, reference_only)[1].subject.recall(10) == 0.0


def test_authority_leakage_is_its_own_stream() -> None:
    key = _streams_key()
    run, extras = _score(
        key, _seen(_subject(), _hit("R", association_authority="controlling"), _hit("S"))
    )
    assert extras.served_non_controlling == frozenset({(D, "R"), (D, "S")})
    assert extras.leaked == frozenset({(D, "R")})
    report = _report(key, [(run, extras)])
    assert report["streams"]["authority_leakage"]["rate"] == 0.5


# --- H03, H06: qualification ------------------------------------------------------------------

RECORD_OK: Final = {
    "commit": "0123456789abcdef0123456789abcdef01234567",
    "started_at": "2026-12-15T00:00:00+00:00",
    "ended_at": "2026-12-15T00:01:00+00:00",
    "pins": {"semantic_readiness": "ready"},
    "end_pins": {"semantic_readiness": "ready"},
    "observations_checked": 1,
    "drift": None,
    "state": "pinned",
    "validation_receipt_sha256": "0" * 64,
}


def _report(
    key: Key,
    scored: list[tuple[Any, RunExtras]],
    **record: Any,  # noqa: ANN401
) -> dict[str, Any]:
    return summarize_v21(key, scored, {}, run_record=RECORD_OK | record)


def _full_key(**top: Any) -> dict[str, Any]:  # noqa: ANN401
    """Every category covered; case 0 is a positive and case 1 a negative regression."""
    cases = [
        _case(f"c{i}", category=category, expected=[_ref(f"A{i}", "page:3")])
        for i, category in enumerate(CATEGORIES)
    ]
    cases[0]["associations"] = [
        {"drive_id": D, "item_id": "X", "expect": "expected_association", **EXTERNAL}
    ]
    cases[0]["regression"] = {"kind": "external_in_own_folder", "polarity": "positive"}
    cases[1]["associations"] = [{"drive_id": D, "item_id": "Y", "expect": "must_not_serve"}]
    cases[1]["regression"] = {"kind": "mixed_folder_primary", "polarity": "negative"}
    document = _key(*cases, **top)
    document["corpus"]["verified_by"] = "synthetic"  # unpinned is fine for a synthetic key
    return document


def _good(key: Key, **overrides: Observation) -> list[tuple[Any, RunExtras]]:
    scored = []
    for index, case in enumerate(key.cases):
        hits = [_subject(f"A{index}")]
        if index == 0:
            hits.append(_hit("X"))
        seen = overrides.get(case.case_id, _seen(*hits, case_id=case.case_id))
        for mode in case.modes:
            scored.append(_score(key, replace(seen, mode_applied=mode), index=index, mode=mode))
    return scored


REQUIRED: Final = [
    {"kind": "external_in_own_folder", "polarity": "positive"},
    {"kind": "mixed_folder_primary", "polarity": "negative"},
]


def test_a_clean_run_of_a_complete_key_is_qualified() -> None:
    key = _load(_full_key(required_regressions=REQUIRED))
    report = _report(key, _good(key))
    assert report["schema"] == REPORT_SCHEMA_V21
    assert report["qualification"]["qualified"] is True, report["qualification"]
    assert report["qualification"]["regressions"]["missing"] == []


def test_a_missing_required_regression_fails_qualification() -> None:
    required = [*REQUIRED, {"kind": "cross_project_reference", "polarity": "negative"}]
    key = _load(_full_key(required_regressions=required))
    report = _report(key, _good(key))
    assert report["qualification"]["qualified"] is False
    assert report["qualification"]["reasons"] == [
        "regression_missing:cross_project_reference:negative"
    ]


def test_an_errored_regression_run_does_not_cover_its_kind() -> None:
    key = _load(_full_key(required_regressions=REQUIRED))
    errored = _seen(case_id="c1", error="query_invalid")
    reasons = _report(key, _good(key, c1=errored))["qualification"]["reasons"]
    assert "regression_missing:mixed_folder_primary:negative" in reasons


def test_a_missed_required_positive_fails_qualification() -> None:
    key = _load(_full_key(required_regressions=REQUIRED))
    missed = _seen(_subject("A0"), case_id="c0")  # X not served
    reasons = _report(key, _good(key, c0=missed))["qualification"]["reasons"]
    assert reasons == ["regression_positive_missed:c0:lexical"]


def test_a_prohibited_negative_served_fails_qualification() -> None:
    key = _load(_full_key(required_regressions=REQUIRED))
    served = _seen(_subject("A1"), _hit("Y"), case_id="c1")
    reasons = _report(key, _good(key, c1=served))["qualification"]["reasons"]
    assert "regression_negative_served:c1:lexical" in reasons
    assert "gate_failed:no_association_violations" in reasons


def test_an_unrecorded_commit_or_a_drift_is_never_qualified() -> None:
    key = _load(_full_key())
    assert _report(key, _good(key), commit=None)["qualification"]["reasons"] == [
        "commit_unrecorded"
    ]
    drift = {"case_id": "c0", "mode": "lexical", "observation": 1, "kinds": ["associations"]}
    assert _report(key, _good(key), drift=drift)["qualification"]["reasons"] == ["corpus_drift"]


def _moded_key(**thresholds: Any) -> Key:  # noqa: ANN401
    document = _full_key(mode_thresholds=thresholds or None)
    if not thresholds:
        del document["mode_thresholds"]
    document["cases"][2]["modes"] = ["lexical", "semantic", "hybrid"]
    return _load(document)


def test_a_mode_with_only_fallbacks_is_unqualified_never_passed() -> None:
    key = _moded_key()
    fallback = _seen(_subject("A2"), case_id="c2", mode_applied="lexical")
    scored = [
        _score(key, fallback, index=2, mode=m)
        if r.base.case_id == "c2" and m != "lexical"
        else (r, x)
        for (r, x), m in zip(_good(key), [run.mode for run, _ in _good(key)], strict=True)
    ]
    report = _report(key, scored)
    modes = report["qualification"]["modes"]
    assert modes["semantic"]["genuine_runs"] == 0 and modes["semantic"]["fallbacks"] == 1
    assert modes["semantic"]["status"] == "unqualified"
    assert modes["semantic"]["document_recall_at_10"] is None  # a fallback never counts
    assert report["qualification"]["reasons"] == [
        "mode_unqualified:hybrid",
        "mode_unqualified:semantic",
    ]


def test_mode_thresholds_are_checked_on_genuine_runs_only() -> None:
    key = _moded_key(
        semantic={
            "min_document_recall_at_10": 1.0,
            "max_p95_latency_ms": 50,
            "require_semantic_ready": True,
            "min_genuine_share": 1.0,
        }
    )
    report = _report(key, _good(key))
    assert report["qualification"]["modes"]["semantic"]["status"] == "qualified"
    slow = _seen(_subject("A2"), case_id="c2", latency_ms=99.0)
    report = _report(key, _good(key, c2=slow))
    assert report["qualification"]["modes"]["semantic"]["failed_thresholds"] == [
        "max_p95_latency_ms"
    ]
    report = _report(key, _good(key), pins={"semantic_readiness": "partial"})
    assert report["qualification"]["modes"]["semantic"]["failed_thresholds"] == [
        "require_semantic_ready"
    ]
    missed = _seen(_hit("Z"), case_id="c2")
    failed = _report(key, _good(key, c2=missed))["qualification"]["modes"]["semantic"]
    assert failed["failed_thresholds"] == ["min_document_recall_at_10"]


def test_a_threshold_on_a_mode_no_case_runs_is_unqualified() -> None:
    key = _load(_full_key(mode_thresholds={"hybrid": {"min_genuine_share": 0.5}}))
    report = _report(key, _good(key))
    assert report["qualification"]["modes"]["hybrid"]["eligible_runs"] == 0
    assert "mode_unqualified:hybrid" in report["qualification"]["reasons"]


def test_error_and_no_answer_runs_are_kept_and_counted() -> None:
    key = _moded_key()
    errored = _seen(case_id="c2", error="query_invalid")
    report = _report(key, _good(key, c2=errored))
    lexical = report["qualification"]["modes"]["lexical"]
    assert lexical["errors"] == 1 and lexical["no_answer"] == 0
    rows = [row for row in report["cases"] if row["case_id"] == "c2"]
    assert len(rows) == 3 and all(row["error"] == "query_invalid" for row in rows)
    empty = _seen(case_id="c3")
    report = _report(key, _good(key, c3=empty))
    assert report["qualification"]["modes"]["lexical"]["no_answer"] == 1


def test_a_required_contextual_authority_that_cannot_be_evaluated_blocks_qualification() -> None:
    document = _full_key()
    document["cases"][3]["associations"] = [
        _if_served(context_authority={"expect": "not_controlling", "required": True})
    ]
    key = _load(document)
    served = _seen(_subject("A3"), _hit("X"), case_id="c3")
    report = _report(key, _good(key, c3=served))
    assert report["qualification"]["reasons"] == ["context_authority_not_evaluable"]
    assert report["context_authority"]["not_evaluable"] == 1
    # Corrective cycle 2: the same `not_controlling` assertion never served is
    # satisfied (`not_served`) and does not unqualify the result.
    unserved = _seen(_subject("A3"), case_id="c3")
    report = _report(key, _good(key, c3=unserved))
    assert report["qualification"]["reasons"] == []
    assert report["context_authority"]["not_served"] == 1
    # Corrective cycle 1 (B-4): an assertion that needs an observation, never
    # served, is unevaluated, never a pass, and the result is unqualified.
    document["cases"][3]["associations"] = [
        _if_served(context_authority={"expect": "supporting", "required": True})
    ]
    key = _load(document)
    report = _report(key, _good(key, c3=unserved))
    assert report["qualification"]["qualified"] is False
    assert report["qualification"]["reasons"] == ["context_authority_unevaluated"]
    assert report["context_authority"]["required_unevaluated"] == 1


# --- H04: anti-weakening at binding level ----------------------------------------------------


def _binding_parent() -> dict[str, Any]:
    return _key(
        _case(
            expected=[_ref("A", "page:3"), _ref("A", "page:7")],
            associations=[
                {
                    "drive_id": D,
                    "item_id": "X",
                    "expect": "expected_association",
                    **EXTERNAL,
                    "source_etag": "e-X",
                    "record_id": RECORD,
                },
                _if_served("W", evidence_role="reference"),
                _if_served(
                    "V",
                    association_class="primary",
                    authority="supporting",
                    must_label_as=None,
                    evidence_role="subject",
                    authority_qualifier=None,
                ),
            ],
        ),
        required_regressions=[],
        mode_thresholds={
            "lexical": {
                "min_document_recall_at_10": 0.8,
                "require_semantic_ready": True,
                "max_p95_latency_ms": 500,
            }
        },
    )


def _amend(
    mutate: Any,  # noqa: ANN401
    change: str = "expectation_changed",
    *,
    verified_by: str = "owner",
    **entry: Any,  # noqa: ANN401
) -> tuple[Key, bytes]:
    parent = _binding_parent()
    parent["corpus"]["verified_by"] = verified_by
    data = _bytes(parent)
    child = copy.deepcopy(parent)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V21, "sha256": sha256_of(data)}
    mutate(child)
    child["changes"] = [
        {
            "case_id": "c1",
            "change": change,
            "justification": "synthetic",
            "acceptance": "synthetic",
            **entry,
        }
    ]
    return _load(child), data


def _case_of(child: dict[str, Any]) -> dict[str, Any]:
    case: dict[str, Any] = child["cases"][0]
    return case


def _drop_locator(child: dict[str, Any]) -> None:
    _case_of(child)["expected"][1] = _ref("A")


def _change_etag(child: dict[str, Any]) -> None:
    _case_of(child)["expected"][1] = _ref("A", "page:7", etag="e-A-2")


def _association_only(child: dict[str, Any]) -> None:
    _case_of(child)["expected"] = []
    _case_of(child)["associations"].append(
        {
            "drive_id": D,
            "item_id": "A",
            "expect": "expected_association",
            "association_class": "primary",
            "authority": "supporting",
        }
    )


def _mask_duplicate(child: dict[str, Any]) -> None:
    _case_of(child)["expected"] = [_ref("A", "page:3")]


def _drop_etag_assertion(child: dict[str, Any]) -> None:
    del _case_of(child)["associations"][0]["source_etag"]


def _change_record(child: dict[str, Any]) -> None:
    _case_of(child)["associations"][0]["record_id"] = "asc_" + "c" * 32


def _must_return_to_if_served(child: dict[str, Any]) -> None:
    _case_of(child)["associations"][0] = _if_served(source_etag="e-X", record_id=RECORD)


def _must_return_to_never(child: dict[str, Any]) -> None:
    _case_of(child)["associations"][0] = {"drive_id": D, "item_id": "X", "expect": "must_not_serve"}


def _drop_label(child: dict[str, Any]) -> None:
    """Another label than the parent states (`null` is refused at load, cycle 1)."""
    _case_of(child)["associations"][1]["must_label_as"] = "external_reference"


def _set_label(child: dict[str, Any]) -> None:
    _case_of(child)["associations"][2]["must_label_as"] = "primary_supporting"


def _drop_null_qualifier(child: dict[str, Any]) -> None:
    del _case_of(child)["associations"][2]["authority_qualifier"]


def _drop_regression(child: dict[str, Any]) -> None:
    child["required_regressions"] = []


BINDING_MUTATIONS: Final = [
    ("amendment_weakens_binding", _drop_locator),
    ("amendment_weakens_binding", _change_etag),
    ("amendment_weakens_binding", _association_only),
    ("amendment_weakens_binding", _mask_duplicate),
    ("amendment_weakens_assertion", _drop_etag_assertion),
    ("amendment_weakens_assertion", _change_record),
    ("amendment_weakens_assertion", _must_return_to_if_served),
    ("amendment_weakens_assertion", _must_return_to_never),
    ("amendment_weakens_assertion", _drop_label),
    ("amendment_weakens_assertion", _set_label),
    ("amendment_weakens_assertion", _drop_null_qualifier),
]


@pytest.mark.parametrize(("code", "mutate"), BINDING_MUTATIONS)
def test_a_weakened_binding_or_assertion_is_refused(code: str, mutate: Any) -> None:  # noqa: ANN401
    key, parent = _amend(mutate)
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, parent)
    assert refused.value.code == code


def _parent_with_qualification() -> bytes:
    return _bytes(_binding_parent() | {"required_regressions": [REQUIRED[0]]})


@pytest.mark.parametrize(
    "thresholds",
    [
        {},
        {"lexical": {"min_document_recall_at_10": 0.8, "require_semantic_ready": True}},
        {
            "lexical": {
                "min_document_recall_at_10": 0.7,
                "require_semantic_ready": True,
                "max_p95_latency_ms": 500,
            }
        },
        {
            "lexical": {
                "min_document_recall_at_10": 0.8,
                "require_semantic_ready": False,
                "max_p95_latency_ms": 500,
            }
        },
        {
            "lexical": {
                "min_document_recall_at_10": 0.8,
                "require_semantic_ready": True,
                "max_p95_latency_ms": 900,
            }
        },
    ],
)
def test_a_loosened_qualification_is_refused(thresholds: dict[str, Any]) -> None:
    parent = _parent_with_qualification()
    child = json.loads(parent)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V21, "sha256": sha256_of(parent)}
    child["mode_thresholds"] = thresholds or None
    if not thresholds:
        del child["mode_thresholds"]
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(_load(child), parent)
    assert refused.value.code == "amendment_weakens_qualification"
    child = json.loads(parent)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V21, "sha256": sha256_of(parent)}
    child["required_regressions"] = []
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(_load(child), parent)
    assert refused.value.code == "amendment_weakens_qualification"


def test_tightening_and_an_unchanged_key_pass() -> None:
    def tighten(child: dict[str, Any]) -> None:
        _case_of(child)["associations"][1]["source_etag"] = "e-W"
        _case_of(child)["associations"][1]["context_authority"] = {"expect": "not_controlling"}
        _case_of(child)["expected"].append(_ref("B", "page:1"))
        child["mode_thresholds"]["lexical"]["min_document_recall_at_10"] = 0.9
        child["required_regressions"] = [REQUIRED[1]]
        child["cases"][0]["regression"] = None

    key, parent = _amend(tighten)
    assert validate_amendment(key, parent) == {"c1": {"expected_removed": 0, "expected_added": 1}}


def test_every_v21_amendment_refusal_is_exercised() -> None:
    assert {code for code, _ in BINDING_MUTATIONS} | {"amendment_weakens_qualification"} == set(
        AMENDMENT_REFUSALS_V21
    )


def test_the_owner_may_requalify_a_binding_with_verified_evidence() -> None:
    key, parent = _amend(_change_etag, "owner_requalified", owner_decision=DECISION)
    assert validate_amendment(key, parent, SUPPLIED) == {
        "c1": {"expected_removed": 1, "expected_added": 1}
    }
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, parent)
    assert refused.value.code == "amendment_owner_evidence_unverified"


def test_owner_requalification_is_verified_like_a_reclassification() -> None:
    with pytest.raises(AmendmentError) as refused:
        _amend(_change_etag, "owner_requalified")
    assert refused.value.code == "amendment_owner_decision_required"
    key, parent = _amend(
        _change_etag, "owner_requalified", verified_by="synthetic", owner_decision=DECISION
    )
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, parent, SUPPLIED)
    assert refused.value.code == "amendment_owner_verifier_required"
    key, parent = _amend(_drop_etag_assertion, "owner_requalified", owner_decision=DECISION)
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, parent, SUPPLIED)
    assert refused.value.code == "amendment_owner_decision_uncovered"  # X is not named
    covered = DECISION | {"documents": [{"drive_id": D, "item_id": "X"}]}
    key, parent = _amend(_drop_etag_assertion, "owner_requalified", owner_decision=covered)
    assert validate_amendment(key, parent, SUPPLIED) == {
        "c1": {"expected_removed": 0, "expected_added": 0}
    }


def test_an_owner_requalification_that_weakens_nothing_is_a_mismatch() -> None:
    def tighten(child: dict[str, Any]) -> None:
        _case_of(child)["expected"].append(_ref("B"))

    key, parent = _amend(tighten, "owner_requalified", owner_decision=DECISION)
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, parent, SUPPLIED)
    assert refused.value.code == "amendment_change_mismatch"


def test_a_requalification_is_v21_only() -> None:
    parent = _bytes(_binding_parent())
    child = _binding_parent()
    child["schema"] = EXPECTATIONS_SCHEMA_V2
    child["cases"][0]["associations"] = []
    del child["required_regressions"], child["mode_thresholds"]
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V2, "sha256": sha256_of(parent)}
    child["changes"] = [
        {
            "case_id": "c1",
            "change": "owner_requalified",
            "justification": "s",
            "acceptance": "s",
            "owner_decision": DECISION,
        }
    ]
    with pytest.raises(AmendmentError) as refused:
        _load(child)
    assert refused.value.code == "amendment_change_kind_unknown"


def test_a_v2_key_amends_into_v21_without_weakening() -> None:
    v2 = _key(
        _case(
            associations=[
                {"drive_id": D, "item_id": "X", "expect": "expected_association", **EXTERNAL}
            ]
        )
    )
    v2["schema"] = EXPECTATIONS_SCHEMA_V2
    parent = _bytes(v2)
    child = copy.deepcopy(v2)
    child["schema"] = EXPECTATIONS_SCHEMA_V21
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V2, "sha256": sha256_of(parent)}
    child["changes"] = []
    assert validate_amendment(_load(child), parent) == {}
    child["cases"][0]["associations"][0]["evidence_role"] = "reference"  # adds an assertion
    child["changes"] = [
        {"case_id": "c1", "change": "expectation_changed", "justification": "s", "acceptance": "s"}
    ]
    assert validate_amendment(_load(child), parent) == {
        "c1": {"expected_removed": 0, "expected_added": 0}
    }
    child["cases"][0]["expected"] = [_ref("A")]  # drops the passage of the v2 binding
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(_load(child), parent)
    assert refused.value.code == "amendment_weakens_binding"


# --- H05: drift and the validator transcript --------------------------------------------------


def test_pin_drift_is_seen_in_both_directions() -> None:
    start = {"index": "idx_1", "associations": "a" * 64, "semantic": None}
    assert pin_drift(start, dict(start)) == []
    assert pin_drift(start, start | {"associations": "b" * 64}) == ["associations"]
    assert pin_drift(start, start | {"semantic": "s"}) == ["semantic"]  # appeared
    assert pin_drift(start | {"semantic": "s"}, start) == ["semantic"]  # disappeared
    assert pin_drift(start, {k: v for k, v in start.items() if k != "index"}) == ["index"]


def test_the_receipt_records_files_steps_and_outcome() -> None:
    parent = _bytes(_binding_parent())
    child = json.loads(parent)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V21, "sha256": sha256_of(parent)}
    child["changes"] = []
    data = _bytes(child)
    receipt, key, denominator = validation_receipt(
        data,
        key_name="/k/child.json",
        parent=("/k/parent.json", parent),
        owner_evidence=SUPPLIED,
        commit="abcdef0",
    )
    assert key is not None and denominator == {}
    assert receipt["outcome"] == "valid" and receipt["refusal"] is None
    assert receipt["key"] == {
        "name": "child.json",
        "sha256": sha256_of(data),
        "bytes": len(data),
        "schema": EXPECTATIONS_SCHEMA_V21,
    }
    listed: Any = receipt
    assert listed["parent"]["sha256"] == sha256_of(parent)
    assert receipt["owner_evidence"] == [{"name": "decision.json", "sha256": sha256_of(EVIDENCE)}]
    assert [s["step"] for s in listed["steps"]] == [
        "key_loaded",
        "parent_hash",
        "amendment_validated",
    ]
    assert receipt_bytes(receipt) == receipt_bytes(json.loads(receipt_bytes(receipt)))
    refused, none_key, _ = validation_receipt(
        data, key_name="child.json", parent=None, owner_evidence=(), commit=None
    )
    assert none_key is None
    assert refused["refusal"] == "amendment_invalid:amendment_parent_required"
    steps: Any = refused["steps"]
    assert steps[-1] == {
        "step": "amendment_validated",
        "outcome": "refused",
        "code": "amendment_invalid:amendment_parent_required",
    }
    broken, _, _ = validation_receipt(
        b"{", key_name="k", parent=None, owner_evidence=(), commit=None
    )
    assert broken["refusal"] == "expectations_invalid:not_json"


# --- H08: cohort comparison -------------------------------------------------------------------


def _v1_report(cases: list[dict[str, Any]]) -> dict[str, Any]:
    document = {"schema": EXPECTATIONS_SCHEMA, "corpus": dict(OWNER_CORPUS), "cases": cases}
    expectations = load_expectations(_bytes(document))
    scores = [
        score_case(
            case,
            _seen(
                *(_subject(e.item_id, e.locator or "page:1") for e in case.expected),
                case_id=case.case_id,
            ),
        )
        for case in expectations.cases
    ]
    return summarize(expectations, scores, {})


def _cohort_setup() -> tuple[dict[str, Any], dict[str, Any], Key]:
    """A (v1 report), B (v2.1 report) and the run-1 key A was run with."""
    v1_cases = [
        _case("same", expected=[_ref("A", "page:3"), _ref("B", "page:1")]),
        _case("changed", expected=[_ref("C", "page:2")]),
    ]
    a = _v1_report(copy.deepcopy(v1_cases))
    parent = _bytes(
        {
            "schema": EXPECTATIONS_SCHEMA,
            "corpus": dict(OWNER_CORPUS),
            "cases": copy.deepcopy(v1_cases),
        }
    )
    cases = copy.deepcopy(v1_cases)
    cases[1]["expected"].append(_ref("D", "page:9"))
    cases.append(_case("new", expected=[_ref("E", "page:1")], modes=["lexical", "semantic"]))
    child = _key(*cases)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA, "sha256": sha256_of(parent)}
    child["changes"] = [
        {
            "case_id": "changed",
            "change": "expectation_changed",
            "justification": "s",
            "acceptance": "s",
        },
        {"case_id": "new", "change": "added", "justification": "s", "acceptance": "s"},
    ]
    key = _load(child)
    denominator = validate_amendment(key, parent)
    scored = [
        _score(
            key,
            _seen(
                *(_subject(e.item_id, e.locator or "page:1") for e in kc.case.expected),
                case_id=kc.case_id,
                mode_applied=mode,
            ),
            index=i,
            mode=mode,
        )
        for i, kc in enumerate(key.cases)
        for mode in kc.modes
    ]
    b = summarize_v21(key, scored, {}, run_record=RECORD_OK, denominator=denominator)
    return a, b, load_key(parent)


def _compare(a: dict[str, Any], b: dict[str, Any], key: Key | None = None) -> dict[str, Any]:
    comparison: dict[str, Any] = compare_reports(a, b, a_sha256="a", b_sha256="b", baseline_key=key)
    return comparison


def test_the_comparison_reports_cohorts_and_certified_denominators() -> None:
    a, b, key = _cohort_setup()
    comparison = _compare(a, b, key)
    cohorts = {case["case_id"] + ":" + case["mode"]: case["cohort"] for case in comparison["cases"]}
    assert cohorts == {
        "same:primary": "inherited_unchanged",
        "changed:primary": "amended",
        "new:primary": "added",
        "new:semantic": "added",
    }
    assert comparison["cohorts"]["inherited_unchanged"]["comparable"] is True
    assert comparison["cohorts"]["added"]["comparable"] is False
    assert comparison["denominators"] == {
        "inherited_bindings": 3,
        "inherited_cases": 2,
        "inherited_unchanged": {"cases": 1, "a": 2, "b": 2},
        "declared_bindings": 5,
        "mode_expanded_bindings": 6,
        "certified": True,
        "reasons": [],
    }
    assert comparison["a_original"]["gates"] == a["gates"]
    assert comparison["a_original"]["totals"] == a["totals"]
    assert comparison["comparability"]["expanded_aggregate_comparable"] is False
    assert b["denominators"]["declared_bindings"] == 5
    assert b["denominators"]["mode_expanded_bindings"] == 6
    assert b["cohorts"]["added"]["runs"] == 2


def test_an_added_mode_of_an_inherited_case_is_its_own_cohort() -> None:
    _, b, _ = _cohort_setup()
    a_v21 = copy.deepcopy(b)
    b_v21 = copy.deepcopy(b)
    a_v21["cases"] = [c for c in a_v21["cases"] if c["primary_run"]]
    comparison = _compare(a_v21, b_v21)
    assert {c["cohort"] for c in comparison["cases"] if c["mode"] == "semantic"} == {"added_mode"}
    assert comparison["denominators"]["certified"] is True


def test_differing_inherited_bindings_are_never_certified() -> None:
    a, b, key = _cohort_setup()
    same = next(row for row in b["cases"] if row["case_id"] == "same")
    same["bindings_expected"] = 1  # B binds the inherited case differently from A
    comparison = _compare(a, b, key)
    assert comparison["denominators"]["certified"] is False
    assert comparison["denominators"]["reasons"] == ["inherited_bindings_differ"]


def test_a_v2_report_cannot_certify_its_declared_denominators() -> None:
    a, b, key = _cohort_setup()
    b["schema"] = "pdi-benchmark-report-v2"
    del b["denominators"]
    for row in b["cases"]:
        del row["bindings_expected"]
    reasons = _compare(a, b, key)["denominators"]["reasons"]
    assert reasons == ["b_bindings_unrecorded", "b_declared_unrecorded"]


def test_an_owner_requalified_case_is_isolated() -> None:
    a, b, key = _cohort_setup()
    b["expectations"]["changes"][0]["change"] = "owner_requalified"
    comparison = _compare(a, b, key)
    cohort = {c["case_id"]: c["cohort"] for c in comparison["cases"]}
    assert cohort["changed"] == "owner_requalified"
    assert comparison["owner_requalified"] == ["changed"]
    assert comparison["cohorts"]["owner_requalified"]["comparable"] is False
    assert comparison["cohorts"]["amended"]["keys"] == 0


def test_the_v21_report_keeps_every_v2_field() -> None:
    _, b, key = _cohort_setup()
    from my_pa.domain.project_documents.benchmark_v2 import summarize_v2

    plain = summarize_v2(key, [], {})
    assert set(plain) <= set(b)
    v2_row = {
        "case_id",
        "requested_mode",
        "mode_bucket",
        "violations",
        "gates_pass",
        "denominator_change",
    }
    assert all(v2_row <= set(row) for row in b["cases"])


def test_no_runs_prove_nothing() -> None:
    from my_pa.domain.project_documents.benchmark_v21 import qualify

    key = _load(_full_key())
    verdict = qualify(key, [], {}, commit="abcdef0", drift=False, readiness=None)
    assert verdict["qualified"] is False
    assert verdict["reasons"] == ["no_runs"]


def test_a_requalification_never_stands_in_for_a_reclassification() -> None:
    parent = _key(_case(forbidden=[{"drive_id": D, "item_id": "X", "reason": "another_project"}]))
    data = _bytes(parent)
    child = copy.deepcopy(parent)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V21, "sha256": sha256_of(data)}
    child["cases"][0]["forbidden"] = []
    child["cases"][0]["associations"] = [
        {"drive_id": D, "item_id": "X", "expect": "expected_association", **EXTERNAL}
    ]
    child["cases"][0]["expected"] = [_ref("A", "page:3", etag="e-A-2")]  # a binding too
    decision = DECISION | {
        "documents": [{"drive_id": D, "item_id": "X"}, {"drive_id": D, "item_id": "A"}]
    }
    child["changes"] = [
        {
            "case_id": "c1",
            "change": "owner_requalified",
            "justification": "s",
            "acceptance": "s",
            "owner_decision": decision,
        }
    ]
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(_load(child), data, SUPPLIED)
    assert refused.value.code == "amendment_change_mismatch"


def test_a_subject_if_served_document_claiming_control_fails() -> None:
    """Outside a reference class only the if-served branch sees the claim."""
    key = _if_served_key(
        association_class="primary",
        authority="supporting",
        must_label_as=None,
        evidence_role="subject",
    )
    run, extras = _score(key, _seen(_subject(), _subject("X")))
    assert not any(run.violations.values())
    run, extras = _score(key, _seen(_subject(), _subject("X", association_authority="controlling")))
    assert extras.assertions["controlling"] == (1, 1)
    assert run.violations["authority_violation"] == 1


def test_a_must_return_reference_used_as_subject_is_an_authority_breach() -> None:
    key = _load(
        _key(
            _case(
                surface="context",
                associations=[
                    {
                        "drive_id": D,
                        "item_id": "X",
                        "expect": "expected_association",
                        **EXTERNAL,
                        "evidence_role": "reference",
                    }
                ],
            )
        )
    )
    run, extras = _score(key, _seen(_subject(listed="cited"), _hit(listed="cited")))
    assert extras.assertions["subject_use"] == (1, 1)
    assert run.violations["authority_violation"] == 1


def test_a_search_hit_is_credited_only_in_the_role_it_was_served_with() -> None:
    key = _streams_key()
    as_reference = _subject(evidence_role="reference")  # A, served as if a reference
    as_subject = _hit("S", evidence_role="subject")  # S, served as subject evidence
    _, extras = _score(key, _seen(as_reference, _hit("R"), as_subject))
    assert extras.subject.recall(10) == 0.0
    assert extras.reference.found_at_10 == frozenset({(D, "R", "e-R", "page:1")})


def test_a_binding_is_credited_only_at_its_version_and_as_expected() -> None:
    key = _streams_key()
    stale = _subject(source_etag="e-A-old")
    unlabelled = _hit("R", association_label=None)
    _, extras = _score(key, _seen(stale, unlabelled, _hit("S")))
    assert extras.subject.recall(10) == 0.0  # A served at another version
    assert extras.reference.found_at_10 == frozenset({(D, "S", None, None)})  # R unlabelled


def test_a_mode_failing_a_threshold_or_its_gates_is_unqualified() -> None:
    key = _moded_key(semantic={"max_p95_latency_ms": 50})
    slow = _seen(_subject("A2"), case_id="c2", latency_ms=99.0)
    assert (
        _report(key, _good(key, c2=slow))["qualification"]["modes"]["semantic"]["status"]
        == "unqualified"
    )
    leaking = _seen(_subject("A2"), _hit("Q", association_authority="controlling"), case_id="c2")
    block = _report(key, _good(key, c2=leaking))["qualification"]["modes"]["semantic"]
    assert block["failed_thresholds"] == [] and block["genuine_gates_pass"] is False
    assert block["status"] == "unqualified"


def test_a_threshold_without_evidence_is_missed() -> None:
    document = _full_key(mode_thresholds={"semantic": {"min_passage_recall_at_10": 0.1}})
    document["cases"][2]["modes"] = ["lexical", "semantic"]
    document["cases"][2]["expected"] = [_ref("A2")]  # no locator: no passage recall
    key = _load(document)
    block = _report(key, _good(key))["qualification"]["modes"]["semantic"]
    assert block["genuine_runs"] == 1 and block["passage_recall_at_10"] is None
    assert block["failed_thresholds"] == ["min_passage_recall_at_10"]


def test_a_requalified_case_is_its_own_cohort_in_the_report() -> None:
    key, parent = _amend(_change_etag, "owner_requalified", owner_decision=DECISION)
    denominator = validate_amendment(key, parent, SUPPLIED)
    scored = [_score(key, _seen(_subject()))]
    report = summarize_v21(
        key, scored, {}, run_record=RECORD_OK, denominator=denominator, owner_evidence=SUPPLIED
    )
    assert report["cases"][0]["cohort"] == "owner_requalified"
    assert report["cohorts"]["owner_requalified"]["runs"] == 1
    assert report["cohorts"]["amended"]["runs"] == 0
    assert [e["case_id"] for e in report["expectations"]["owner_requalified"]] == ["c1"]
    assert report["expectations"]["owner_requalified"][0]["evidence_verified"] is True
    assert report["expectations"]["owner_reclassified"] == []


def test_inherited_bindings_count_one_run_per_case() -> None:
    _, b, _ = _cohort_setup()
    comparison = _compare(b, copy.deepcopy(b))
    assert comparison["denominators"]["inherited_bindings"] == 5  # declared, not 6
    assert comparison["denominators"]["inherited_cases"] == 3


# --- corrective cycle 1 -------------------------------------------------------------------------


def _chain(parent: dict[str, Any], mutate: Any, change: str, **entry: Any) -> tuple[Key, bytes]:  # noqa: ANN401
    """`parent` and a v2.1 child that `mutate`s case c1 and declares `change` for it."""
    data = _bytes(parent)
    child = copy.deepcopy(parent)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V21, "sha256": sha256_of(data)}
    mutate(child)
    child["changes"] = [
        {"case_id": "c1", "change": change, "justification": "s", "acceptance": "s", **entry}
    ]
    return _load(child), data


def _tagged_pair() -> dict[str, Any]:
    """The reviewer's scenario: c1 and c2 both tagged `external_in_own_folder:positive`."""
    positive = {"kind": "external_in_own_folder", "polarity": "positive"}
    cases = [
        _case(
            case_id,
            expected=[_ref(subject, "page:3")],
            associations=[
                {"drive_id": D, "item_id": ref, "expect": "expected_association", **EXTERNAL}
            ],
            regression=positive,
        )
        for case_id, subject, ref in (("c1", "A1", "X1"), ("c2", "A2", "X2"))
    ]
    return _key(*cases, required_regressions=[positive])


def _drop_tag(child: dict[str, Any]) -> None:
    del child["cases"][0]["regression"]


def _flip_tag(child: dict[str, Any]) -> None:
    child["cases"][0]["regression"] = {"kind": "external_in_own_folder", "polarity": "negative"}
    child["cases"][0]["associations"].append(
        {"drive_id": D, "item_id": "Z", "expect": "must_not_be_controlling"}
    )


def _retag_kind(child: dict[str, Any]) -> None:
    child["cases"][0]["regression"] = {"kind": "cross_project_reference", "polarity": "positive"}


@pytest.mark.parametrize("mutate", [_drop_tag, _flip_tag, _retag_kind])
def test_dropping_or_changing_a_regression_tag_weakens_the_requirement(mutate: Any) -> None:  # noqa: ANN401
    key, parent = _chain(_tagged_pair(), mutate, "expectation_changed")
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, parent)
    assert refused.value.code == "amendment_weakens_requirement"


def test_the_reviewer_c1_c2_scenario_cannot_reach_a_qualified_run() -> None:
    """Untagging c1 hid its missed positive regression behind c2; now refused, and with
    the tag kept the miss is a reason."""
    key, parent = _chain(_tagged_pair(), _drop_tag, "expectation_changed")
    with pytest.raises(AmendmentError):
        validate_amendment(key, parent)
    tagged = _load(_tagged_pair())
    missed = [
        _score(tagged, _seen(_subject("A1"), case_id="c1"), index=0),
        _score(tagged, _seen(_subject("A2"), _hit("X2"), case_id="c2"), index=1),
    ]
    reasons = _report(tagged, missed)["qualification"]["reasons"]
    assert "regression_positive_missed:c1:lexical" in reasons


def test_adding_a_regression_tag_is_allowed() -> None:
    parent = _tagged_pair()
    del parent["cases"][0]["regression"]

    def tag(child: dict[str, Any]) -> None:
        child["cases"][0]["regression"] = {
            "kind": "cross_project_reference",
            "polarity": "positive",
        }

    key, data = _chain(parent, tag, "expectation_changed")
    assert validate_amendment(key, data) == {"c1": {"expected_removed": 0, "expected_added": 0}}


@pytest.mark.parametrize(
    "documents",
    [[{"drive_id": D, "item_id": "A2"}], [{"drive_id": D, "item_id": "unrelated"}]],
    ids=["another_case", "unrelated"],
)
def test_an_owner_retag_must_name_a_document_of_its_case(documents: list[Any]) -> None:
    """Corrective cycle 2 (R3): a verified decision about other documents never
    re-qualifies this case's regression tag."""
    decision = DECISION | {"documents": documents}
    for mutate in (_drop_tag, _flip_tag):
        key, data = _chain(_tagged_pair(), mutate, "owner_requalified", owner_decision=decision)
        with pytest.raises(AmendmentError) as refused:
            validate_amendment(key, data, SUPPLIED)
        assert refused.value.code == "amendment_owner_decision_uncovered"


def test_an_owner_retag_naming_the_case_subject_is_accepted() -> None:
    decision = DECISION | {"documents": [{"drive_id": D, "item_id": "A1"}]}
    key, data = _chain(_tagged_pair(), _drop_tag, "owner_requalified", owner_decision=decision)
    validate_amendment(key, data, SUPPLIED)


def test_only_the_owner_requalifies_a_regression_tag() -> None:
    parent = _tagged_pair()
    decision = DECISION | {"documents": [{"drive_id": D, "item_id": "X1"}]}
    key, data = _chain(parent, _drop_tag, "owner_requalified", owner_decision=decision)
    assert validate_amendment(key, data, SUPPLIED) == {
        "c1": {"expected_removed": 0, "expected_added": 0}
    }
    assert key.change_of("c1") == "owner_requalified"


def _semantic_pair(**top: Any) -> Key:  # noqa: ANN401
    """Two cases run in semantic mode (and lexical)."""
    document = _full_key(**top)
    for index in (2, 3):
        document["cases"][index]["modes"] = ["lexical", "semantic"]
    return _load(document)


def _one_fallback(key: Key) -> list[tuple[Any, RunExtras]]:
    scored = []
    for run, extras in _good(key):
        if run.base.case_id == "c3" and run.mode == "semantic":
            fell = _seen(_subject("A3"), case_id="c3", mode_applied="lexical")
            scored.append(_score(key, fell, index=3, mode="semantic"))
        else:
            scored.append((run, extras))
    return scored


def test_a_semantic_mode_needs_full_genuine_coverage_by_default() -> None:
    key = _semantic_pair()
    block = _report(key, _one_fallback(key))["qualification"]["modes"]["semantic"]
    assert block["genuine_runs"] == 1 and block["fallbacks"] == 1
    assert block["thresholds"]["min_genuine_share"] == 1.0
    assert block["genuine_share_source"] == "default" and block["relaxed"] is False
    assert block["failed_thresholds"] == ["min_genuine_share"]
    assert block["status"] == "unqualified"
    lexical = _report(key, _one_fallback(key))["qualification"]["modes"]["lexical"]
    assert "min_genuine_share" not in lexical["thresholds"]
    assert lexical["genuine_share_source"] is None


def test_a_key_relaxes_the_genuine_share_only_explicitly_and_visibly() -> None:
    key = _semantic_pair(mode_thresholds={"semantic": {"min_genuine_share": 0.5}})
    report = _report(key, _one_fallback(key))
    block = report["qualification"]["modes"]["semantic"]
    assert block["status"] == "qualified"
    assert block["genuine_share_source"] == "key" and block["relaxed"] is True
    assert report["expectations"]["mode_thresholds"] == {"semantic": {"min_genuine_share": 0.5}}


def _moded_parent() -> dict[str, Any]:
    parent = _key(_case(modes=["lexical", "semantic"]))
    return parent


def _relax_share(child: dict[str, Any]) -> None:
    child["mode_thresholds"] = {"semantic": {"min_genuine_share": 0.5}}
    child["cases"][0]["expected"].append(_ref("B", "page:1"))  # a declared, tighter case


def test_an_amendment_never_lowers_the_genuine_share_without_the_owner() -> None:
    key, data = _chain(_moded_parent(), _relax_share, "expectation_changed")
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, data)
    assert refused.value.code == "amendment_weakens_qualification"
    stated = _moded_parent() | {"mode_thresholds": {"semantic": {"min_genuine_share": 0.9}}}
    key, data = _chain(stated, _relax_share, "expectation_changed")
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, data)
    assert refused.value.code == "amendment_weakens_qualification"


def test_not_even_the_owner_lowers_a_threshold_by_amendment() -> None:
    """Corrective cycle 2 (R2): a verified owner decision for one case never unlocks a
    key-level relaxation; a key's thresholds are stated at its root."""

    def relax_and_requalify(child: dict[str, Any]) -> None:
        child["mode_thresholds"] = {"semantic": {"min_genuine_share": 0.5}}
        child["cases"][0]["expected"] = [_ref("A")]  # a weakened binding to requalify

    key, data = _chain(
        _moded_parent(), relax_and_requalify, "owner_requalified", owner_decision=DECISION
    )
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, data, SUPPLIED)
    assert refused.value.code == "amendment_weakens_qualification"
    # The owner change alone, with the share kept, is accepted (the guard is the share).
    key, data = _chain(
        _moded_parent(),
        lambda child: child["cases"][0].update(expected=[_ref("A")]),
        "owner_requalified",
        owner_decision=DECISION,
    )
    validate_amendment(key, data, SUPPLIED)


def _moded_report(document: dict[str, Any]) -> dict[str, Any]:
    key = _load(document)
    scored = [
        _score(
            key,
            _seen(
                *(_subject(e.item_id, e.locator or "page:1") for e in kc.case.expected),
                case_id=kc.case_id,
                mode_applied=mode,
            ),
            index=i,
            mode=mode,
        )
        for i, kc in enumerate(key.cases)
        for mode in kc.modes
    ]
    report: dict[str, Any] = summarize_v21(key, scored, {}, run_record=RECORD_OK)
    return report


def test_a_lower_share_needs_a_new_root_key_which_never_compares() -> None:
    parent = _moded_parent()
    root = copy.deepcopy(parent) | {"mode_thresholds": {"semantic": {"min_genuine_share": 0.5}}}
    assert "amends" not in root
    a, b = _moded_report(parent), _moded_report(root)
    assert b["qualification"]["modes"]["semantic"]["relaxed"] is True
    comparison = compare_reports(a, b, a_sha256="a", b_sha256="b")
    assert comparison["key_relation"] == "unlinked"
    assert {case["cohort"] for case in comparison["cases"]} == {"unverified"}
    cohorts = comparison["cohorts"]
    assert cohorts["inherited_unchanged"]["cases"] == 0  # nothing compares with A
    assert cohorts["unverified"] == cohorts["unverified"] | {"comparable": False, "cases": 2}


def test_an_unnamed_reference_used_as_subject_evidence_fails_qualification() -> None:
    key = _load(_full_key())
    cited = _seen(_subject("A2"), _hit("U", evidence_role="subject"), case_id="c2")
    run, extras = _score(key, cited, index=2)
    assert extras.leaked == frozenset({(D, "U")})
    assert run.violations["authority_violation"] == 1
    report = _report(key, _good(key, c2=cited))
    assert report["qualification"]["qualified"] is False
    assert "authority_leakage" in report["qualification"]["reasons"]


def test_an_unnamed_reference_cited_in_a_context_answer_fails_qualification() -> None:
    document = _full_key()
    document["cases"][2]["surface"] = "context"
    key = _load(document)
    cited = _seen(_subject("A2", listed="cited"), _hit("U", listed="cited"), case_id="c2")
    report = _report(key, _good(key, c2=cited))
    assert "authority_leakage" in report["qualification"]["reasons"]


def test_a_named_reference_without_a_stated_role_is_still_held_to_it() -> None:
    key = _load(_full_key())  # c0 names X as an expected external reference, no role stated
    as_subject = _seen(_subject("A0"), _hit("X", evidence_role="subject"), case_id="c0")
    run, extras = _score(key, as_subject, index=0)
    assert extras.assertions["subject_use"] == (1, 1)
    assert run.violations["authority_violation"] == 1
    reasons = _report(key, _good(key, c0=as_subject))["qualification"]["reasons"]
    assert "authority_leakage" in reasons


def test_leakage_alone_fails_qualification() -> None:
    """A presented-as-controlling unnamed reference: the only defect, still unqualified."""
    key = _load(_full_key())
    claimed = _seen(_subject("A2"), _hit("U", association_authority="controlling"), case_id="c2")
    report = _report(key, _good(key, c2=claimed))
    assert "authority_leakage" in report["qualification"]["reasons"]


def test_a_v2_key_scores_an_unstated_role_as_before() -> None:
    v2 = _full_key()
    v2["schema"] = EXPECTATIONS_SCHEMA_V2
    key = _load(v2)
    run = score_run(
        key.cases[0],
        "lexical",
        _seen(_subject("A0"), _hit("X", evidence_role="subject"), case_id="c0"),
        amended=None,
    )
    assert run.violations["authority_violation"] == 0


@pytest.mark.parametrize("expect", ["if_served_must_be", "expected_association"])
def test_a_reference_class_expectation_must_state_its_label(expect: str) -> None:
    association = {
        "drive_id": D,
        "item_id": "X",
        "expect": expect,
        **EXTERNAL,
        "must_label_as": None,
        "evidence_role": "reference",
    }
    with pytest.raises(BenchmarkFormatError) as refused:
        _load(_key(_case(associations=[association])))
    assert refused.value.code == "association_invalid"


def test_a_subject_class_may_state_no_label() -> None:
    _load(
        _key(
            _case(
                associations=[
                    _if_served(
                        association_class="primary",
                        authority="supporting",
                        must_label_as=None,
                        evidence_role="subject",
                    )
                ]
            )
        )
    )


def _required_context_parent() -> dict[str, Any]:
    required = {"expect": "not_controlling", "required": True}
    return _key(_case(associations=[_if_served(context_authority=required)]))


def _optional(child: dict[str, Any]) -> None:
    child["cases"][0]["associations"][0]["context_authority"]["required"] = False


def _unstated(child: dict[str, Any]) -> None:
    del child["cases"][0]["associations"][0]["context_authority"]


@pytest.mark.parametrize("mutate", [_optional, _unstated])
def test_a_required_contextual_authority_is_never_relaxed(mutate: Any) -> None:  # noqa: ANN401
    key, data = _chain(_required_context_parent(), mutate, "expectation_changed")
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, data)
    assert refused.value.code == "amendment_weakens_assertion"


def _not_controlling_parent() -> dict[str, Any]:
    return _key(
        _case(associations=[{"drive_id": D, "item_id": "X", "expect": "must_not_be_controlling"}])
    )


def _to_expected(child: dict[str, Any]) -> None:
    child["cases"][0]["associations"][0] = {
        "drive_id": D,
        "item_id": "X",
        "expect": "expected_association",
        **EXTERNAL,
    }


def _to_if_served(child: dict[str, Any]) -> None:
    child["cases"][0]["associations"][0] = _if_served()


@pytest.mark.parametrize("mutate", [_to_expected, _to_if_served])
def test_tightening_a_non_controlling_expectation_needs_no_owner(mutate: Any) -> None:  # noqa: ANN401
    key, data = _chain(_not_controlling_parent(), mutate, "expectation_changed")
    assert validate_amendment(key, data) == {"c1": {"expected_removed": 0, "expected_added": 0}}


def _to_controlling(child: dict[str, Any]) -> None:
    child["cases"][0]["associations"][0] = {
        "drive_id": D,
        "item_id": "X",
        "expect": "expected_association",
        "association_class": "primary",
        "authority": "controlling",
    }


def _drop_not_controlling(child: dict[str, Any]) -> None:
    child["cases"][0]["associations"] = []


def _back_to_not_controlling(child: dict[str, Any]) -> None:
    child["cases"][0]["associations"][0] = {
        "drive_id": D,
        "item_id": "X",
        "expect": "must_not_be_controlling",
    }


@pytest.mark.parametrize(
    ("parent", "mutate", "code"),
    [
        (_not_controlling_parent, _to_controlling, "amendment_drops_authority_gate"),
        (_not_controlling_parent, _drop_not_controlling, "amendment_drops_authority_gate"),
        (_required_context_parent, _back_to_not_controlling, "amendment_weakens_assertion"),
    ],
)
def test_loosening_or_dropping_a_non_controlling_expectation_is_still_refused(
    parent: Any,  # noqa: ANN401
    mutate: Any,  # noqa: ANN401
    code: str,
) -> None:
    key, data = _chain(parent(), mutate, "expectation_changed")
    with pytest.raises(AmendmentError) as refused:
        validate_amendment(key, data)
    assert refused.value.code == code


@pytest.mark.parametrize(
    ("commit", "build", "check"),
    [
        ("0123abc", "0123abcdef" * 4, "match"),
        ("0123abcdef" * 4, "0123abc", "match"),
        ("0123abc", "fedcba9876" * 4, "mismatch"),
        ("0123abc", None, "unavailable"),
    ],
)
def test_the_typed_commit_is_checked_against_the_running_build(
    commit: str, build: str | None, check: str
) -> None:
    receipt, key, _ = validation_receipt(
        _bytes(_key()),
        key_name="key.json",
        parent=None,
        owner_evidence=[],
        commit=commit,
        build=(build, "env" if build else "unavailable"),
    )
    assert key is not None  # a mismatch is recorded, never refused
    assert receipt["commit_check"] == check
    assert receipt["build_commit"] == {
        "value": build,
        "source": "env" if build else "unavailable",
    }


def test_a_lexical_mode_whose_every_run_errored_is_unqualified() -> None:
    """No genuine run proves nothing, even with no threshold to miss."""
    key = _load(_full_key())
    scored = [
        _score(key, _seen(case_id=case.case_id, error="query_invalid"), index=index)
        for index, case in enumerate(key.cases)
    ]
    block = _report(key, scored)["qualification"]["modes"]["lexical"]
    assert block["genuine_runs"] == 0 and block["errors"] == len(key.cases)
    assert block["failed_thresholds"] == [] and block["genuine_gates_pass"] is True
    assert block["status"] == "unqualified"


def _plain(key: Key, seen: Observation) -> Any:  # noqa: ANN401
    """The per-hit predicate alone (`score_run`), without the v2.1 leakage overlay."""
    return score_run(key.cases[0], key.cases[0].modes[0], seen, amended=None)


def test_the_hit_predicate_itself_flags_each_authority_breach() -> None:
    """Defence in depth: `score_run_v21` also counts leakage, so each per-hit
    authority branch is checked here on its own."""
    contextual = _if_served_key(context_authority={"expect": "not_controlling"})
    seen = _seen(_subject(), _hit(contextual_authority="controlling"))
    assert _plain(contextual, seen).violations["authority_violation"] == 1
    reference = _if_served_key()
    seen = _seen(_subject(), _hit(evidence_role="subject"))
    assert _plain(reference, seen).violations["authority_violation"] == 1
    subject = _if_served_key(
        association_class="primary",
        authority="supporting",
        must_label_as=None,
        evidence_role="subject",
    )
    seen = _seen(_subject(), _subject("X", association_authority="controlling"))
    assert _plain(subject, seen).violations["authority_violation"] == 1
    must_return = _load(
        _key(
            _case(
                associations=[
                    {
                        "drive_id": D,
                        "item_id": "X",
                        "expect": "expected_association",
                        **EXTERNAL,
                        "evidence_role": "reference",
                    }
                ]
            )
        )
    )
    seen = _seen(_subject(), _hit(evidence_role="subject"))
    assert _plain(must_return, seen).violations["authority_violation"] == 1


def test_a_required_context_assertion_never_served_is_unevaluated() -> None:
    """Corrective cycle 1 (B-4): no served observation is not a pass, for an
    assertion that needs one (`supporting` here)."""
    key = _if_served_key(context_authority={"expect": "supporting", "required": True})
    run, extras = _score(key, _seen(_subject()))
    assert extras.context_authority == {
        "pass": 0,
        "fail": 0,
        "not_evaluable": 1,
        "required_not_evaluable": 0,
        "required_unevaluated": 1,
        "not_served": 0,
    }
    assert not any(run.violations.values())
    optional = _if_served_key(context_authority={"expect": "supporting", "required": False})
    _, extras = _score(optional, _seen(_subject()))
    assert extras.context_authority["required_unevaluated"] == 0


def test_a_not_controlling_assertion_never_served_is_satisfied_as_not_served() -> None:
    """Corrective cycle 2: a document never served cannot be presented as
    controlling, so the assertion is `not_served`, never a disqualifier."""
    key = _if_served_key(context_authority={"expect": "not_controlling", "required": True})
    run, extras = _score(key, _seen(_subject()))
    assert extras.context_authority["not_served"] == 1
    assert extras.context_authority["required_unevaluated"] == 0
    assert extras.context_authority["not_evaluable"] == 0
    assert not any(run.violations.values())
