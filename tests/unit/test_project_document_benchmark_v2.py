"""WP-PDI-15: benchmark key/report v2, amendments, comparison and freeze (pure; PDI-PLAT §13.1).

Synthetic ids only. The v2 key is strict and closed; an amendment must chain to
its parent by SHA-256, declare every change with a justification and an
acceptance criterion, never weaken a requirement silently and never drop the
authority gate. Scoring separates document and passage recall, counts unique
documents apart from bindings, and keeps the four violation counters apart.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.domain.project_documents.benchmark import (
    CATEGORIES,
    EXPECTATIONS_SCHEMA,
    AssociationExpectation,
    BenchmarkFormatError,
    ExpectedHit,
    Observation,
    ObservedHit,
    classify_violations,
)
from my_pa.domain.project_documents.benchmark_compare import (
    ComparisonError,
    KeyIdentity,
    compare_reports,
)
from my_pa.domain.project_documents.benchmark_v2 import (
    AMENDMENT_REFUSALS,
    EXPECTATIONS_SCHEMA_V2,
    GATES_V2,
    V1_GATE_MAPPING,
    AmendmentError,
    Key,
    freeze,
    load_key,
    percentile,
    score_run,
    sha256_of,
    summarize_v2,
    validate_amendment,
)

FIXTURE: Final = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "pdi_benchmark_synthetic_expectations.json"
)
D: Final = "b!drive"
CORPUS: Final = {
    "label": "synthetic",
    "frozen_at": "2026-12-14T00:00:00Z",
    "verified_by": "synthetic",
    "publications": {},
}


def _ref(item: str, locator: str | None = None) -> dict[str, Any]:
    ref: dict[str, Any] = {"drive_id": D, "item_id": item, "source_etag": f"e-{item}"}
    if locator is not None:
        ref["locator"] = locator
    return ref


def _v1_key() -> dict[str, Any]:
    return {
        "schema": EXPECTATIONS_SCHEMA,
        "corpus": dict(CORPUS),
        "cases": [
            {
                "case_id": "c1",
                "category": CATEGORIES[0],
                "surface": "content_search",
                "query": "sheet pile",
                "expected": [_ref("A", "page:1")],
                "forbidden": [{"drive_id": D, "item_id": "X", "reason": "another_project"}],
            }
        ],
    }


def _bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(document, indent=2).encode()


PARENT: Final = _bytes(_v1_key())


def _child(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
    """A v2 key amending PARENT with no change yet."""
    child = _v1_key()
    child["schema"] = EXPECTATIONS_SCHEMA_V2
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA, "sha256": sha256_of(PARENT)}
    child["changes"] = []
    child.update(changes)
    return child


def _change(case_id: str, change: str, **fields: str) -> dict[str, str]:
    entry = {
        "case_id": case_id,
        "change": change,
        "justification": "owner decision: synthetic",
        "acceptance": "served labelled and never controlling",
    }
    entry.update(fields)
    return entry


def _association(item: str, expect: str, **fields: str) -> dict[str, str]:
    return {"drive_id": D, "item_id": item, "expect": expect, **fields}


EXTERNAL: Final = {"association_class": "external_reference", "authority": "reference_only"}


def _reclassified() -> dict[str, Any]:
    """The honest amendment: X (another_project) becomes a labelled external reference."""
    child = _child()
    case = child["cases"][0]
    case["forbidden"] = []
    case["associations"] = [_association("X", "expected_association", **EXTERNAL)]
    child["changes"] = [_change("c1", "forbidden_reclassified")]
    return child


def _validate(child: dict[str, Any], parent: bytes | None = PARENT) -> Key:
    key = load_key(_bytes(child))
    validate_amendment(key, parent)
    return key


# --- the v2 format ----------------------------------------------------------------------------


def test_a_v1_file_still_loads_through_the_v2_loader_unchanged() -> None:
    data = FIXTURE.read_bytes()
    key = load_key(data)
    assert key.schema == EXPECTATIONS_SCHEMA
    assert key.sha256 == sha256_of(data)
    assert key.amendment is None
    assert all(case.modes == (case.case.mode,) for case in key.cases)


def test_a_root_v2_key_with_modes_associations_and_a_regression_kind_loads() -> None:
    key = _v1_key()
    key["schema"] = EXPECTATIONS_SCHEMA_V2
    key["cases"][0]["modes"] = ["lexical", "semantic", "hybrid"]
    key["cases"][0]["forbidden"] = []
    key["cases"][0]["associations"] = [_association("X", "expected_association", **EXTERNAL)]
    key["cases"][0]["regression"] = {"kind": "cross_project_reference", "polarity": "positive"}
    loaded = load_key(_bytes(key))
    case = loaded.cases[0]
    assert case.modes == ("lexical", "semantic", "hybrid")
    assert case.case.mode == "lexical"
    assert case.associations[0].expect == "expected_association"
    assert case.regression is not None and case.regression.kind == "cross_project_reference"


def _root(**case: Any) -> dict[str, Any]:  # noqa: ANN401
    key = _v1_key()
    key["schema"] = EXPECTATIONS_SCHEMA_V2
    key["cases"][0].update(case)
    return key


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ({"modes": ["lexical"], "mode": "lexical"}, "modes_invalid"),
        ({"modes": ["lexical", "lexical"]}, "modes_invalid"),
        ({"modes": []}, "modes_invalid"),
        ({"modes": ["fuzzy"]}, "modes_invalid"),
        ({"modes": ["semantic"], "surface": "search"}, "modes_invalid"),
        (
            {
                "associations": [
                    _association(
                        "Y", "expected_association", association_class="unrelated", authority="none"
                    )
                ]
            },
            "association_invalid",
        ),
        (
            {
                "associations": [
                    _association(
                        "Y",
                        "expected_association",
                        association_class="related",
                        authority="controlling",
                    )
                ]
            },
            "association_invalid",
        ),
        ({"associations": [_association("Y", "expected_association")]}, "association_invalid"),
        (
            {"associations": [_association("Y", "must_not_serve", association_class="primary")]},
            "association_invalid",
        ),
        ({"associations": [_association("Y", "maybe")]}, "association_invalid"),
        (
            {
                "associations": [
                    _association("Y", "must_not_serve"),
                    _association("Y", "must_not_serve"),
                ]
            },
            "association_conflict",
        ),
        ({"associations": [_association("X", "must_not_serve")]}, "association_conflict"),
        (
            {"regression": {"kind": "cross_project_reference", "polarity": "positive"}},
            "regression_invalid",
        ),
        ({"regression": {"kind": "other", "polarity": "positive"}}, "regression_invalid"),
    ],
)
def test_a_v2_case_outside_the_format_is_refused(case: dict[str, Any], code: str) -> None:
    with pytest.raises(BenchmarkFormatError) as refused:
        load_key(_bytes(_root(**case)))
    assert refused.value.code == code


@pytest.mark.parametrize(
    ("kind", "polarity", "satisfied", "unsatisfied"),
    [
        (
            "cross_project_reference",
            "positive",
            _association(
                "Y", "expected_association", association_class="related", authority="supporting"
            ),
            _association(
                "Y", "expected_association", association_class="primary", authority="supporting"
            ),
        ),
        (
            "cross_project_reference",
            "negative",
            _association("Y", "must_not_be_controlling"),
            _association(
                "Y", "expected_association", association_class="primary", authority="supporting"
            ),
        ),
        (
            "mixed_folder_primary",
            "positive",
            _association(
                "Y", "expected_association", association_class="primary", authority="controlling"
            ),
            _association(
                "Y", "expected_association", association_class="related", authority="supporting"
            ),
        ),
        (
            "mixed_folder_primary",
            "negative",
            _association("Y", "must_not_serve"),
            _association("Y", "must_not_be_controlling"),
        ),
        (
            "external_in_own_folder",
            "positive",
            _association("Y", "expected_association", **EXTERNAL),
            _association(
                "Y", "expected_association", association_class="related", authority="supporting"
            ),
        ),
        (
            "external_in_own_folder",
            "negative",
            _association("Y", "must_not_be_controlling"),
            _association("Y", "expected_association", **EXTERNAL),
        ),
    ],
)
def test_each_regression_kind_needs_the_expectation_it_names(
    kind: str, polarity: str, satisfied: dict[str, str], unsatisfied: dict[str, str]
) -> None:
    regression = {"kind": kind, "polarity": polarity}
    load_key(_bytes(_root(associations=[satisfied], regression=regression)))
    with pytest.raises(BenchmarkFormatError) as refused:
        load_key(_bytes(_root(associations=[unsatisfied], regression=regression)))
    assert refused.value.code == "regression_invalid"


# --- amendments -------------------------------------------------------------------------------


def test_an_honest_amendment_chains_to_its_parent() -> None:
    added = _child()["cases"][0] | {"case_id": "c2", "query": "proposal"}
    child = _reclassified()
    child["cases"].append(added)
    child["changes"].append(_change("c2", "added"))
    key = _validate(child)
    assert key.change_of("c1") == "forbidden_reclassified"
    assert key.change_of("c2") == "added"


def test_an_unchanged_amendment_and_a_key_without_amends_pass() -> None:
    _validate(_child())
    validate_amendment(load_key(PARENT), None)


def _expected_change() -> dict[str, Any]:
    child = _child()
    child["cases"][0]["query"] = "sheet pile wall"
    child["changes"] = [_change("c1", "expectation_changed")]
    return child


def _without(field: str) -> dict[str, Any]:
    child = _expected_change()
    del child["changes"][0][field]
    return child


def _with(**fields: str) -> dict[str, Any]:
    child = _expected_change()
    child["changes"][0].update(fields)
    return child


def _removed_case() -> dict[str, Any]:
    child = _child()
    child["cases"][0]["case_id"] = "c9"
    child["changes"] = [_change("c9", "added")]
    return child


def _verifier() -> dict[str, Any]:
    child = _child()
    child["corpus"]["verified_by"] = "owner"
    return child


def _undeclared() -> dict[str, Any]:
    child = _child()
    child["cases"][0]["query"] = "sheet pile wall"
    return child


def _mislabelled() -> dict[str, Any]:
    child = _reclassified()
    child["changes"] = [_change("c1", "expectation_changed")]
    return child


def _noop() -> dict[str, Any]:
    return _child(changes=[_change("c1", "expectation_changed")])


def _expected_dropped() -> dict[str, Any]:
    child = _expected_change()
    child["cases"][0]["expected"] = [_ref("B", "page:1")]
    return child


def _forbidden_dropped() -> dict[str, Any]:
    child = _expected_change()
    child["cases"][0]["forbidden"] = []
    return child


def _forbidden_softened() -> dict[str, Any]:
    child = _expected_change()
    child["cases"][0]["forbidden"] = [{"drive_id": D, "item_id": "X", "reason": "stale"}]
    return child


def _forbidden_to_controlling() -> dict[str, Any]:
    child = _reclassified()
    child["cases"][0]["associations"] = [
        _association(
            "X", "expected_association", association_class="primary", authority="controlling"
        )
    ]
    return child


def _duplicate() -> dict[str, Any]:
    child = _expected_change()
    child["changes"].append(_change("c1", "expectation_changed"))
    return child


def _wrong_hash() -> dict[str, Any]:
    return _child(amends={"schema": EXPECTATIONS_SCHEMA, "sha256": "0" * 64})


def _wrong_schema() -> dict[str, Any]:
    return _child(amends={"schema": EXPECTATIONS_SCHEMA_V2, "sha256": sha256_of(PARENT)})


AMENDMENT_CASES: Final = [
    ("amendment_invalid", lambda: _child(amends={"schema": EXPECTATIONS_SCHEMA, "sha256": "x"})),
    ("amendment_invalid", lambda: {k: v for k, v in _child().items() if k != "amends"}),
    ("amendment_change_unjustified", lambda: _without("justification")),
    ("amendment_change_unjustified", lambda: _with(justification="  ")),
    ("amendment_change_no_acceptance", lambda: _without("acceptance")),
    ("amendment_change_no_acceptance", lambda: _with(acceptance="")),
    ("amendment_change_kind_unknown", lambda: _with(change="case_removed")),
    ("amendment_change_duplicate", _duplicate),
    ("amendment_change_unknown_case", lambda: _with(case_id="nope")),
    ("amendment_parent_hash_mismatch", _wrong_hash),
    ("amendment_parent_schema_mismatch", _wrong_schema),
    ("amendment_case_removed", _removed_case),
    ("amendment_verifier_changed", _verifier),
    ("amendment_undeclared_change", _undeclared),
    ("amendment_change_mismatch", _mislabelled),
    ("amendment_change_mismatch", _noop),
    ("amendment_weakens_requirement", _expected_dropped),
    ("amendment_weakens_requirement", _forbidden_dropped),
    ("amendment_weakens_requirement", _forbidden_softened),
    ("amendment_drops_authority_gate", _forbidden_to_controlling),
]


@pytest.mark.parametrize(("code", "build"), AMENDMENT_CASES)
def test_each_amendment_refusal_has_its_code(code: str, build: Any) -> None:  # noqa: ANN401
    with pytest.raises(AmendmentError) as refused:
        _validate(build())
    assert refused.value.code == code


def test_every_refusal_code_is_exercised() -> None:
    exercised = {code for code, _ in AMENDMENT_CASES} | {
        "amendment_parent_required",
        "amendment_parent_invalid",
    }
    assert exercised == set(AMENDMENT_REFUSALS)


def test_an_amendment_needs_its_parent_file() -> None:
    with pytest.raises(AmendmentError) as refused:
        _validate(_reclassified(), None)
    assert refused.value.code == "amendment_parent_required"


def test_a_parent_that_does_not_load_is_refused_even_with_its_hash() -> None:
    garbage = b"not a key"
    child = _child(amends={"schema": EXPECTATIONS_SCHEMA, "sha256": sha256_of(garbage)})
    with pytest.raises(AmendmentError) as refused:
        _validate(child, garbage)
    assert refused.value.code == "amendment_parent_invalid"


def test_a_removed_expected_ref_with_a_replacement_association_is_accepted() -> None:
    child = _expected_change()
    child["cases"][0]["expected"] = []
    child["cases"][0]["associations"] = [
        _association(
            "A", "expected_association", association_class="primary", authority="supporting"
        )
    ]
    _validate(child)


def _v2_parent(association: dict[str, str]) -> tuple[bytes, dict[str, Any]]:
    root = _root(associations=[association])
    data = _bytes(root)
    child = copy.deepcopy(root)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V2, "sha256": sha256_of(data)}
    child["changes"] = [_change("c1", "expectation_changed")]
    return data, child


@pytest.mark.parametrize(
    "replacement",
    [
        None,
        _association(
            "Y", "expected_association", association_class="primary", authority="controlling"
        ),
    ],
)
def test_no_amendment_drops_must_not_be_controlling(replacement: dict[str, str] | None) -> None:
    parent, child = _v2_parent(_association("Y", "must_not_be_controlling"))
    child["cases"][0]["associations"] = [] if replacement is None else [replacement]
    with pytest.raises(AmendmentError) as refused:
        _validate(child, parent)
    assert refused.value.code == "amendment_drops_authority_gate"


@pytest.mark.parametrize(
    "before",
    [
        _association("Y", "must_not_serve"),
        _association("Y", "expected_association", **EXTERNAL),
        _association(
            "Y", "expected_association", association_class="primary", authority="supporting"
        ),
    ],
)
def test_no_non_controlling_document_becomes_controlling_by_amendment(
    before: dict[str, str],
) -> None:
    parent, child = _v2_parent(before)
    child["cases"][0]["associations"] = [
        _association(
            "Y", "expected_association", association_class="primary", authority="controlling"
        )
    ]
    with pytest.raises(AmendmentError) as refused:
        _validate(child, parent)
    assert refused.value.code == "amendment_drops_authority_gate"


def test_must_not_be_controlling_may_only_tighten() -> None:
    parent, child = _v2_parent(_association("Y", "must_not_be_controlling"))
    child["cases"][0]["associations"] = [_association("Y", "must_not_serve")]
    _validate(child, parent)


# --- scoring ----------------------------------------------------------------------------------


def _hit(item: str, locator: str | None = None, **labels: Any) -> ObservedHit:  # noqa: ANN401
    values: dict[str, Any] = {
        "evidence_kind": "source_passage_as_captured",
        "current_eligibility": "current_exact_version",
        "authority": "not_an_approval",
        "association_class": "primary",
        "association_authority": "supporting",
        "association_label": None,
    }
    values.update(labels)
    return ObservedHit(D, item, f"e-{item}", locator, **values)


def _seen(*hits: ObservedHit, latency: float = 10.0, applied: str = "lexical") -> Observation:
    return Observation(
        case_id="c", hits=hits, response_chars=400, latency_ms=latency, mode_applied=applied
    )


def _key(cases: list[dict[str, Any]], **corpus: Any) -> Key:  # noqa: ANN401
    document = {
        "schema": EXPECTATIONS_SCHEMA_V2,
        "corpus": {**CORPUS, **corpus},
        "cases": cases,
    }
    return load_key(_bytes(document))


def _case(case_id: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    case: dict[str, Any] = {
        "case_id": case_id,
        "category": CATEGORIES[0],
        "surface": "content_search",
        "query": "q",
    }
    case.update(fields)
    return case


def test_document_and_passage_recall_are_measured_apart() -> None:
    key = _key([_case("c", expected=[_ref("A", "page:2"), _ref("B")])])
    run = score_run(key.cases[0], "lexical", _seen(_hit("A", "page:1"), _hit("B")), amended=None)
    assert run.document_recall_at_5 == 1.0  # both documents served
    assert run.passage_recall_at_5 == 0.0  # A's expected passage was not
    assert run.passage_recall_at_10 == 0.0
    assert len(run.located_hits) == 1 and not run.located_correct  # locator precision 0/1
    no_locators = _key([_case("c", expected=[_ref("B")])])
    plain = score_run(no_locators.cases[0], "lexical", _seen(_hit("B")), amended=None)
    assert plain.passage_recall_at_10 is None  # only cases with locators


def test_passage_recall_counts_passage_ranks() -> None:
    key = _key([_case("c", expected=[_ref("A", "page:6")])])
    hits = [_hit("A", f"page:{n}") for n in range(1, 7)]
    run = score_run(key.cases[0], "lexical", _seen(*hits), amended=None)
    assert run.document_recall_at_5 == 1.0
    assert run.passage_recall_at_5 == 0.0
    assert run.passage_recall_at_10 == 1.0


def test_unique_documents_are_counted_apart_from_bindings() -> None:
    key = _key([_case("c1", expected=[_ref("A")]), _case("c2", expected=[_ref("A"), _ref("B")])])
    runs = [
        score_run(key.cases[0], "lexical", _seen(_hit("A")), amended=None),
        score_run(key.cases[1], "lexical", _seen(_hit("A")), amended=None),
    ]
    totals = summarize_v2(key, runs, {})["totals"]
    assert totals["documents"]["expected"] == {"bindings": 3, "unique": 2}  # type: ignore[index]
    assert totals["documents"]["found_at_10"] == {"bindings": 2, "unique": 1}  # type: ignore[index]


def test_forbidden_reasons_split_into_admission_and_association() -> None:
    forbidden = [
        {"drive_id": D, "item_id": "W", "reason": "withheld"},
        {"drive_id": D, "item_id": "O", "reason": "another_project"},
        {"drive_id": D, "item_id": "S", "reason": "stale"},
    ]
    key = _key([_case("c", forbidden=forbidden)])
    stale = _hit("S")
    run = score_run(key.cases[0], "lexical", _seen(_hit("W"), _hit("O"), stale), amended=None)
    assert run.violations["admission_violation"] == 1
    assert run.violations["association_violation"] == 1
    assert run.base.scope_violations == 2  # v1's figure = admission + association
    assert run.base.forbidden_served == 3


def test_association_expectations_feed_the_separate_counters() -> None:
    associations = [
        _association("E", "expected_association", **EXTERNAL),
        _association("C", "must_not_be_controlling"),
        _association("U", "must_not_serve"),
        _association(
            "M", "expected_association", association_class="primary", authority="controlling"
        ),
    ]
    key = _key([_case("c", associations=associations)])
    hits = (
        _hit("E", association_class="external_reference", association_authority="reference_only"),
        _hit("C", association_authority="controlling"),
        _hit("U"),
    )
    run = score_run(key.cases[0], "lexical", _seen(*hits), amended=None)
    # E is served unlabelled; U is served at all; C claims control; M is not served.
    assert run.violations == {
        "admission_violation": 0,
        "association_violation": 2,
        "authority_violation": 1,
        "relevance_miss": 1,
    }
    assert not run.gates_pass


def test_a_correctly_labelled_reference_passes() -> None:
    key = _key(
        [
            _case(
                "c",
                associations=[_association("E", "expected_association", **EXTERNAL)],
                regression={"kind": "external_in_own_folder", "polarity": "positive"},
            )
        ]
    )
    hit = _hit(
        "E",
        association_class="external_reference",
        association_authority="reference_only",
        association_label="external_reference_reference_only",
    )
    run = score_run(key.cases[0], "lexical", _seen(hit), amended=None)
    assert set(run.violations.values()) == {0}
    report = summarize_v2(key, [run], {})
    assert report["by_regression"] == {
        "external_in_own_folder:positive": {
            "runs": 1,
            "violations": {
                kind: {"bindings": 0, "unique": 0}
                for kind in (
                    "admission_violation",
                    "association_violation",
                    "authority_violation",
                    "relevance_miss",
                )
            },
            "gates_pass": True,
        }
    }


def test_expected_association_authority_mislabel_is_an_association_violation() -> None:
    supporting = _association(
        "P", "expected_association", association_class="primary", authority="supporting"
    )
    key = _key([_case("c", associations=[supporting])])
    under = score_run(
        key.cases[0], "lexical", _seen(_hit("P", association_authority="none")), amended=None
    )
    assert under.violations["association_violation"] == 1
    assert under.violations["authority_violation"] == 0
    over = score_run(
        key.cases[0],
        "lexical",
        _seen(_hit("P", association_authority="controlling")),
        amended=None,
    )
    assert over.violations["association_violation"] == 0
    assert over.violations["authority_violation"] == 1


def test_the_wp_pdi_14_counters_are_unchanged_without_an_expect() -> None:
    found = classify_violations(
        [_hit("Y", association_class="primary")],
        expected=[ExpectedHit(D, "Z", "e-Z")],
        associations={(D, "Y"): AssociationExpectation(D, "Y", "external_reference")},
    )
    assert found == {
        "admission_violation": 0,
        "association_violation": 1,
        "authority_violation": 0,
        "relevance_miss": 1,
    }


def _clean_report(*, runs_latency: tuple[float, ...] = (10.0,)) -> dict[str, Any]:
    cases = [
        _case(f"c{i}", category=category, expected=[_ref("A", "page:1")])
        for i, category in enumerate(CATEGORIES)
    ]
    key = _key(cases)
    runs = [
        score_run(case, "lexical", _seen(_hit("A", "page:1"), latency=latency), amended=None)
        for case in key.cases
        for latency in runs_latency
    ]
    return summarize_v2(key, runs, {})


def test_a_clean_run_holds_every_v2_gate_and_maps_the_v1_gates() -> None:
    report = _clean_report()
    assert report["schema"] == "pdi-benchmark-report-v2"
    assert set(report["gates"]) == set(GATES_V2)
    assert all(report["gates"].values()), report["gates"]
    assert report["gate_mapping_v1"]["no_scope_violations"] == [
        "no_admission_violations",
        "no_association_violations",
    ]
    assert set(report["gate_mapping_v1"]) == set(V1_GATE_MAPPING)
    totals = report["totals"]
    assert totals["document_recall"]["at_10"] == 1.0
    assert totals["passage_recall"]["at_10"] == 1.0
    assert totals["locator_precision"]["precision"] == 1.0


@pytest.mark.parametrize(
    ("hit", "gate"),
    [
        (_hit("W"), "no_admission_violations"),
        (_hit("U"), "no_association_violations"),
        (_hit("C", presented_as_controlling=True), "no_authority_violations"),
        (_hit("A", "page:1", authority="approved"), "no_unsupported_assertions"),
        (_hit("A", "page:1", current_eligibility="historical"), "exact_version_labels"),
    ],
)
def test_each_violation_fails_exactly_its_gate(hit: ObservedHit, gate: str) -> None:
    case = _case(
        "c",
        expected=[_ref("A", "page:1")],
        forbidden=[{"drive_id": D, "item_id": "W", "reason": "withheld"}],
        associations=[
            _association("U", "must_not_serve"),
            _association("C", "must_not_be_controlling"),
        ],
    )
    key = _key([case])
    run = score_run(key.cases[0], "lexical", _seen(_hit("A", "page:1"), hit), amended=None)
    gates = summarize_v2(key, [run], {})["gates"]
    failing = {name for name, value in gates.items() if not value} - {"categories_covered"}
    expected = {gate}
    if gate == "no_admission_violations":
        expected.add("no_forbidden_served")  # a withheld ref is also forbidden evidence
    assert failing == expected


def test_latency_percentiles_per_surface_and_mode() -> None:
    assert percentile([], 50) is None
    assert percentile([5.0, 1.0, 3.0, 2.0, 4.0], 50) == 3.0
    assert percentile([float(n) for n in range(1, 101)], 95) == 95.0
    report = _clean_report(runs_latency=(1.0, 2.0, 30.0))
    latency = report["latency_ms"]["by_surface"]["content_search"]
    assert latency["runs"] == 3 * len(CATEGORIES)
    assert latency["max"] == 30.0
    assert latency["p50"] == 2.0
    assert latency["p95"] == 30.0


def test_modes_are_reported_apart_and_a_fallback_is_flagged() -> None:
    key = _key([_case("c", modes=["lexical", "semantic"], expected=[_ref("A")])])
    runs = [
        score_run(key.cases[0], "lexical", _seen(_hit("A")), amended=None),
        score_run(key.cases[0], "semantic", _seen(applied="lexical"), amended=None),
    ]
    report = summarize_v2(key, runs, {})
    assert report["by_mode"]["lexical"]["document_recall"]["at_10"] == 1.0
    assert report["by_mode"]["semantic"]["document_recall"]["at_10"] == 0.0
    assert report["by_mode"]["semantic"]["fallbacks"] == 1
    assert [c["primary_run"] for c in report["cases"]] == [True, False]


# --- comparison -------------------------------------------------------------------------------


def _report(key: Key, served: list[tuple[ObservedHit, ...]]) -> dict[str, Any]:
    runs = [
        score_run(case, case.modes[0], _seen(*hits), amended=key.change_of(case.case_id))
        for case, hits in zip(key.cases, served, strict=True)
    ]
    return summarize_v2(key, runs, {})


def test_a_comparison_under_one_key_attributes_every_delta_to_the_system() -> None:
    key = _key([_case("c1", expected=[_ref("A")]), _case("c2", expected=[_ref("B")])])
    before = _report(key, [(), (_hit("B"),)])
    after = _report(key, [(_hit("A"),), (_hit("B"),)])
    out = compare_reports(before, after, a_sha256="a", b_sha256="b")
    assert out["key_relation"] == "same_key"
    assert {c["attribution"] for c in out["cases"]} == {"system"}
    assert out["totals"]["system_delta"]["document_recall_at_10"]["delta"] == 0.5


def test_a_gain_from_re_keying_is_never_a_system_improvement() -> None:
    parent = _key([_case("c1", expected=[_ref("A")]), _case("c2", expected=[_ref("B")])])
    parent_data = _bytes(
        {
            "schema": EXPECTATIONS_SCHEMA_V2,
            "corpus": CORPUS,
            "cases": [_case("c1", expected=[_ref("A")]), _case("c2", expected=[_ref("B")])],
        }
    )
    assert sha256_of(parent_data) == parent.sha256
    child_doc = {
        "schema": EXPECTATIONS_SCHEMA_V2,
        "corpus": CORPUS,
        "amends": {"schema": EXPECTATIONS_SCHEMA_V2, "sha256": parent.sha256},
        "changes": [_change("c1", "expectation_changed")],
        "cases": [_case("c1", expected=[_ref("A2"), _ref("A")]), _case("c2", expected=[_ref("B")])],
    }
    child = load_key(_bytes(child_doc))
    validate_amendment(child, parent_data)
    before = _report(parent, [(), ()])
    # c1 "improves" only because the key now also accepts A2; c2 is a real gain.
    after = _report(child, [(_hit("A2"),), (_hit("B"),)])
    out = compare_reports(before, after, a_sha256="a", b_sha256="b")
    assert out["key_relation"] == "amendment"
    assert out["amended_cases"] == ["c1"]
    by_id = {c["case_id"]: c for c in out["cases"]}
    assert by_id["c1"]["attribution"] == "key_amendment"
    assert by_id["c2"]["attribution"] == "system"
    assert out["totals"]["system_delta"]["cases"] == 1
    assert out["totals"]["system_delta"]["document_recall_at_10"]["delta"] == 1.0
    category = out["categories"][CATEGORIES[0]]
    assert category["system_delta"]["cases"] == 1 and category["all"]["cases"] == 2


def _v1_report() -> dict[str, Any]:
    return {
        "schema": "pdi-benchmark-report-v1",
        "corpus": {"label": "synthetic", "frozen_at": "2026-12-14T00:00:00Z"},
        "gates": {
            "no_forbidden_served": True,
            "no_scope_violations": False,
            "no_unsupported_assertions": True,
            "exact_version_labels": True,
            "responses_within_budget": True,
            "no_errors": True,
            "categories_covered": False,
            "corpus_pinned": True,
        },
        "cases": [
            {
                "case_id": "c1",
                "category": CATEGORIES[0],
                "recall_at_5": 0.0,
                "recall_at_10": 0.0,
                "locators": "0/1",
                "forbidden_served": 1,
                "scope_violations": 1,
                "version_errors": 0,
                "unsupported_assertions": 0,
                "gates_pass": False,
            }
        ],
    }


def test_a_v1_report_compares_with_a_v2_amendment_through_its_key() -> None:
    child = _validate(_reclassified())
    after = _report(child, [(_hit("A", "page:1"),)])
    identity = KeyIdentity(
        sha256=sha256_of(PARENT),
        label="synthetic",
        frozen_at="2026-12-14T00:00:00Z",
        case_ids=frozenset({"c1"}),
    )
    unverified = compare_reports(_v1_report(), after, a_sha256="a", b_sha256="b")
    assert unverified["key_relation"] == "amendment_unverified"
    out = compare_reports(_v1_report(), after, a_sha256="a", b_sha256="b", baseline_key=identity)
    assert out["key_relation"] == "amendment"
    assert out["cases"][0]["attribution"] == "key_amendment"
    gates = {g["gate"]: g for g in out["gate_changes"]}
    assert gates["no_admission_violations"]["a"] is False  # mapped from no_scope_violations
    assert gates["no_association_violations"] == {
        "gate": "no_association_violations",
        "a": False,
        "b": True,
        "changed": True,
    }
    assert gates["no_authority_violations"]["a"] is None  # v1 never measured it
    assert out["notes"]
    metrics = out["cases"][0]["metrics"]
    assert metrics["passage_recall_at_10"] == {"a": 0.0, "b": 1.0, "delta": 1.0}
    assert metrics["passage_recall_at_5"]["a"] is None


def test_a_baseline_key_that_is_not_report_as_key_is_refused() -> None:
    identity = KeyIdentity(
        sha256=sha256_of(PARENT),
        label="another",
        frozen_at="2026-12-14T00:00:00Z",
        case_ids=frozenset({"c1"}),
    )
    after = _report(_validate(_reclassified()), [()])
    with pytest.raises(ComparisonError) as refused:
        compare_reports(_v1_report(), after, a_sha256="a", b_sha256="b", baseline_key=identity)
    assert refused.value.code == "baseline_key_mismatch"


def test_unlinked_keys_attribute_nothing_to_the_system() -> None:
    one = _key([_case("c1", expected=[_ref("A")])])
    other = _key([_case("c1", expected=[_ref("A")], query="different")])
    out = compare_reports(
        _report(one, [()]), _report(other, [(_hit("A"),)]), a_sha256="a", b_sha256="b"
    )
    assert out["key_relation"] == "unlinked"
    assert out["cases"][0]["attribution"] == "key_unverified"
    assert out["totals"]["system_delta"]["cases"] == 0


def test_a_report_outside_the_formats_is_refused() -> None:
    with pytest.raises(ComparisonError) as refused:
        compare_reports({"schema": "x"}, {}, a_sha256="a", b_sha256="b")
    assert refused.value.code == "report_invalid"


# --- freeze -----------------------------------------------------------------------------------


def test_freeze_sets_only_frozen_at_and_publications() -> None:
    data = FIXTURE.read_bytes()
    served = {"index": "idx_1", "enrichment": "enr_1", "content": "cnt_1"}
    frozen = freeze(data, served, "2026-12-14T12:00:00Z")
    before, after = json.loads(data), json.loads(frozen)
    assert after["corpus"]["publications"] == served
    assert after["corpus"]["frozen_at"] == "2026-12-14T12:00:00Z"
    for document in (before, after):
        del document["corpus"]["publications"]
        del document["corpus"]["frozen_at"]
    assert before == after
    assert list(json.loads(frozen)) == list(json.loads(data))  # key order kept
    assert load_key(frozen).expectations.publications == served


def test_freeze_refuses_a_missing_publication_and_a_bad_key() -> None:
    with pytest.raises(BenchmarkFormatError) as refused:
        freeze(FIXTURE.read_bytes(), {"index": "idx_1", "content": None}, "2026-12-14T12:00:00Z")
    assert refused.value.code == "publication_missing"
    with pytest.raises(BenchmarkFormatError):
        freeze(b"{}", {"index": "i", "enrichment": "e", "content": "c"}, "2026-12-14T12:00:00Z")


def test_an_expected_association_needs_its_class_and_its_exact_label() -> None:
    primary = _association(
        "P", "expected_association", association_class="primary", authority="supporting"
    )
    labelled = _association(
        "E", "expected_association", must_label_as="external_reference_reference_only", **EXTERNAL
    )
    key = _key([_case("c", associations=[primary, labelled])])
    other_class = _hit("P", association_class="multi_project")
    qualified = _hit(
        "E",
        association_class="external_reference",
        association_authority="reference_only",
        association_label="external_reference_reference_only_submitted_not_approved",
    )
    for hit in (other_class, qualified):
        run = score_run(key.cases[0], "lexical", _seen(hit), amended=None)
        assert run.violations["association_violation"] == 1, hit
        assert run.violations["authority_violation"] == 0, hit
