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
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.bootstrap import project_document_benchmark as cli
from my_pa.domain.project_documents.benchmark import (
    CATEGORIES,
    EXPECTATIONS_SCHEMA,
    AssociationExpectation,
    BenchmarkFormatError,
    ExpectedHit,
    Observation,
    ObservedHit,
    classify_violations,
    load_expectations,
    score_case,
    summarize,
)
from my_pa.domain.project_documents.benchmark_compare import (
    ComparisonError,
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


EVIDENCE: Final = b"synthetic owner decision evidence\n"


def _validate(
    child: dict[str, Any],
    parent: bytes | None = PARENT,
    evidence: tuple[tuple[str, str], ...] = (("run-1.json", sha256_of(EVIDENCE)),),
) -> Key:
    key = load_key(_bytes(child))
    validate_amendment(key, parent, evidence)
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
    child["cases"][0]["expected"] = [_ref("A", "page:1"), _ref("A2")]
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


def _admission_parent(reason: str = "withheld") -> bytes:
    parent = _v1_key()
    parent["cases"][0]["forbidden"] = [{"drive_id": D, "item_id": "W", "reason": reason}]
    return _bytes(parent)


def _admission_child(
    forbidden: list[dict[str, str]], associations: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    """A v2 key amending `_admission_parent()`: W (withheld) replaced as given."""
    child = _child(amends={"schema": EXPECTATIONS_SCHEMA, "sha256": sha256_of(_admission_parent())})
    child["cases"][0]["forbidden"] = forbidden
    if associations is not None:
        child["cases"][0]["associations"] = associations
        child["changes"] = [_change("c1", "forbidden_reclassified")]
    else:
        child["changes"] = [_change("c1", "expectation_changed")]
    return child


def _withheld_to_stale() -> dict[str, Any]:
    return _admission_child([{"drive_id": D, "item_id": "W", "reason": "stale"}])


def _withheld_to_another_project() -> dict[str, Any]:
    return _admission_child([{"drive_id": D, "item_id": "W", "reason": "another_project"}])


def _withheld_to_association() -> dict[str, Any]:
    return _admission_child([], [_association("W", "expected_association", **EXTERNAL)])


def _withheld_to_not_controlling() -> dict[str, Any]:
    return _admission_child([], [_association("W", "must_not_be_controlling")])


def _bound(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
    """An honest expectation change that also alters a case-defining or gate-bounding field."""
    child = _expected_change()
    child["cases"][0].update(fields)
    return child


def _owner(decision: dict[str, Any] | None, *, verified_by: str = "owner") -> tuple[bytes, Any]:
    parent = _v1_key()
    parent["corpus"]["verified_by"] = verified_by
    data = _bytes(parent)
    child = copy.deepcopy(parent)
    child["schema"] = EXPECTATIONS_SCHEMA_V2
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA, "sha256": sha256_of(data)}
    child["cases"][0]["forbidden"] = []
    child["cases"][0]["associations"] = [
        _association(
            "X", "expected_association", association_class="primary", authority="controlling"
        )
    ]
    change: dict[str, Any] = _change("c1", "owner_reclassified")
    if decision is not None:
        change["owner_decision"] = decision
    child["changes"] = [change]
    return data, child


DECISION: Final = {
    "path": "owner-decisions/run-1.json",
    "sha256": sha256_of(EVIDENCE),
    "documents": [{"drive_id": D, "item_id": "X"}],
}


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
    ("amendment_case_redefined", lambda: _bound(surface="context")),
    ("amendment_case_redefined", lambda: _bound(query="sheet pile wall")),
    ("amendment_case_redefined", lambda: _bound(category=CATEGORIES[1])),
    ("amendment_case_redefined", lambda: _bound(modes=["lexical", "hybrid"])),
    ("amendment_case_redefined", lambda: _bound(modes=["hybrid"])),
    ("amendment_loosens_bound", lambda: _bound(limit=5)),
    ("amendment_owner_decision_required", lambda: _owner(None)[1]),
    ("amendment_owner_decision_required", lambda: _owner({"path": "p"})[1]),
    ("amendment_owner_decision_required", lambda: _owner({"path": "p", "sha256": "x"})[1]),
    (
        "amendment_owner_decision_required",
        lambda: _owner(DECISION | {"association_record_id": "not-an-id"})[1],
    ),
    ("amendment_owner_decision_required", lambda: _owner(DECISION | {"extra": 1})[1]),
    (
        "amendment_owner_decision_required",
        lambda: _owner({k: v for k, v in DECISION.items() if k != "documents"})[1],
    ),
    ("amendment_owner_decision_required", lambda: _owner(DECISION | {"documents": []})[1]),
    (
        "amendment_owner_decision_required",
        lambda: _owner(DECISION | {"documents": [{"drive_id": D}]})[1],
    ),
    (
        "amendment_owner_decision_required",
        lambda: _owner(DECISION | {"documents": [{"drive_id": D, "item_id": "X"}] * 2})[1],
    ),
    ("amendment_invalid", lambda: _with(owner_decision=DECISION)),
]


def _budget_parent() -> bytes:
    parent = _v1_key()
    parent["cases"][0]["max_response_chars"] = 1000
    return _bytes(parent)


def _budget_raised() -> dict[str, Any]:
    child = _bound(max_response_chars=1001)
    child["amends"]["sha256"] = sha256_of(_budget_parent())
    return child


#: Refusals that need a parent other than PARENT: (code, parent, child).
def _stale_parent(*items: str) -> bytes:
    parent = _v1_key()
    parent["corpus"]["verified_by"] = "owner"
    parent["cases"][0]["forbidden"] = [
        {"drive_id": D, "item_id": item, "reason": "stale"} for item in items or ("X",)
    ]
    return _bytes(parent)


def _stale_child(
    *, version: bool, owner: bool = False, current: str | None = None, extra: str | None = None
) -> dict[str, Any]:
    """X (stale) becomes an association. `version`: it keeps the stale rule
    (`never_current`); `current`: the owner names the corpus's current version;
    `extra`: an explicit superseded version added to the rule."""
    _, child = _owner(DECISION)
    child["amends"]["sha256"] = sha256_of(_stale_parent())
    association = child["cases"][0]["associations"][0]
    if not owner:
        child["cases"][0]["associations"] = [
            association := _association("X", "expected_association", **EXTERNAL)
        ]
        child["changes"] = [_change("c1", "forbidden_reclassified")]
    if version:
        association["never_current"] = True
    if current is not None:
        association["current_etag"] = current
    if extra is not None:
        association["never_current_etag"] = extra
    return child


def _version_dropped_parent() -> bytes:
    root = _root(
        forbidden=[],
        associations=[
            _association("X", "expected_association", **EXTERNAL)
            | {"never_current": True, "never_current_etag": "e-X-superseded"}
        ],
    )
    return _bytes(root)


def _version_dropped(current: str | None = None) -> dict[str, Any]:
    """The child drops the stale rule, or (`current`) narrows it to a version."""
    association: dict[str, Any] = _association("X", "expected_association", **EXTERNAL)
    if current is not None:
        association |= {
            "never_current": True,
            "never_current_etag": "e-X-superseded",
            "current_etag": current,
        }
    child = _root(forbidden=[], associations=[association])
    child["amends"] = {
        "schema": EXPECTATIONS_SCHEMA_V2,
        "sha256": sha256_of(_version_dropped_parent()),
    }
    child["changes"] = [_change("c1", "expectation_changed")]
    return child


def _two_project_parent() -> bytes:
    parent = _v1_key()
    parent["corpus"]["verified_by"] = "owner"
    parent["cases"][0]["forbidden"] = [
        {"drive_id": D, "item_id": "X", "reason": "another_project"},
        {"drive_id": D, "item_id": "Z", "reason": "another_project"},
    ]
    return _bytes(parent)


def _one_decision_two_documents(*, controlling: bool) -> dict[str, Any]:
    """X and Z reclassified under a decision that names only X."""
    _, child = _owner(DECISION)
    child["amends"]["sha256"] = sha256_of(_two_project_parent())
    z = (
        _association(
            "Z", "expected_association", association_class="primary", authority="controlling"
        )
        if controlling
        else _association("Z", "expected_association", **EXTERNAL)
    )
    child["cases"][0]["associations"].append(z)
    return child


PARENTED_CASES: Final = [
    ("amendment_loosens_bound", _budget_parent, _budget_raised),
    (
        "amendment_drops_version_requirement",
        _stale_parent,
        lambda: _stale_child(version=False),
    ),
    (
        "amendment_drops_version_requirement",
        _stale_parent,
        lambda: _stale_child(version=False, owner=True),
    ),
    ("amendment_drops_version_requirement", _version_dropped_parent, _version_dropped),
    (
        "amendment_drops_version_requirement",
        _stale_parent,
        lambda: _stale_child(version=True, current="e-X"),  # only the owner names it
    ),
    (
        "amendment_drops_version_requirement",
        _version_dropped_parent,
        lambda: _version_dropped(current="e-X"),
    ),
    (
        "amendment_owner_evidence_unverified",
        lambda: _owner(DECISION | {"path": "owner-decisions/other.json"})[0],
        lambda: _owner(DECISION | {"path": "owner-decisions/other.json"})[1],
    ),
    (
        "amendment_owner_evidence_unverified",
        lambda: _owner(DECISION | {"sha256": "0" * 64})[0],
        lambda: _owner(DECISION | {"sha256": "0" * 64})[1],
    ),
    (
        "amendment_owner_decision_uncovered",
        _two_project_parent,
        lambda: _one_decision_two_documents(controlling=True),
    ),
    (
        "amendment_owner_decision_uncovered",
        _two_project_parent,
        lambda: _one_decision_two_documents(controlling=False),
    ),
    ("amendment_weakens_never_serve", _admission_parent, _withheld_to_stale),
    ("amendment_weakens_never_serve", _admission_parent, _withheld_to_another_project),
    ("amendment_weakens_never_serve", _admission_parent, _withheld_to_association),
    ("amendment_weakens_never_serve", _admission_parent, _withheld_to_not_controlling),
    (
        "amendment_owner_verifier_required",
        lambda: _owner(DECISION, verified_by="synthetic")[0],
        lambda: _owner(DECISION, verified_by="synthetic")[1],
    ),
]


@pytest.mark.parametrize(("code", "build"), AMENDMENT_CASES)
def test_each_amendment_refusal_has_its_code(code: str, build: Any) -> None:  # noqa: ANN401
    with pytest.raises(AmendmentError) as refused:
        _validate(build())
    assert refused.value.code == code


@pytest.mark.parametrize(("code", "parent", "build"), PARENTED_CASES)
def test_each_parented_refusal_has_its_code(
    code: str,
    parent: Any,  # noqa: ANN401
    build: Any,  # noqa: ANN401
) -> None:
    with pytest.raises(AmendmentError) as refused:
        _validate(build(), parent())
    assert refused.value.code == code


def test_every_refusal_code_is_exercised() -> None:
    exercised = (
        {code for code, _ in AMENDMENT_CASES}
        | {code for code, _, _ in PARENTED_CASES}
        | {"amendment_parent_required", "amendment_parent_invalid"}
    )
    assert exercised == set(AMENDMENT_REFUSALS)


@pytest.mark.parametrize(
    ("forbidden", "associations"),
    [
        ([{"drive_id": D, "item_id": "W", "reason": "revoked"}], None),
        ([{"drive_id": D, "item_id": "W", "reason": "out_of_scope"}], None),
        ([], [_association("W", "must_not_serve")]),
    ],
)
def test_an_admission_ref_may_only_become_another_never_served_one(
    forbidden: list[dict[str, str]], associations: list[dict[str, str]] | None
) -> None:
    _validate(_admission_child(forbidden, associations), _admission_parent())


@pytest.mark.parametrize("reason", ["withheld", "revoked", "out_of_scope"])
def test_no_admission_ref_is_reclassified_even_by_the_owner(reason: str) -> None:
    parent = _v1_key()
    parent["corpus"]["verified_by"] = "owner"
    parent["cases"][0]["forbidden"] = [{"drive_id": D, "item_id": "X", "reason": reason}]
    data = _bytes(parent)
    _, child = _owner(DECISION)
    child["amends"]["sha256"] = sha256_of(data)
    with pytest.raises(AmendmentError) as refused:
        _validate(child, data)
    assert refused.value.code == "amendment_weakens_never_serve"


@pytest.mark.parametrize(
    "replacement",
    [
        _association("Y", "must_not_be_controlling"),
        _association("Y", "expected_association", **EXTERNAL),
    ],
)
def test_must_not_serve_is_never_weakened(replacement: dict[str, str]) -> None:
    parent, child = _v2_parent(_association("Y", "must_not_serve"))
    child["cases"][0]["associations"] = [replacement]
    with pytest.raises(AmendmentError) as refused:
        _validate(child, parent)
    assert refused.value.code == "amendment_weakens_never_serve"


def test_must_not_serve_may_become_a_never_served_forbidden_ref() -> None:
    parent, child = _v2_parent(_association("Y", "must_not_serve"))
    child["cases"][0]["associations"] = []
    child["cases"][0]["forbidden"].append({"drive_id": D, "item_id": "Y", "reason": "withheld"})
    _validate(child, parent)


@pytest.mark.parametrize("reason", ["another_project", "stale"])
def test_a_project_or_stale_ref_may_become_a_non_controlling_association(reason: str) -> None:
    parent = _v1_key()
    parent["cases"][0]["forbidden"] = [{"drive_id": D, "item_id": "X", "reason": reason}]
    data = _bytes(parent)
    child = _reclassified()
    child["amends"]["sha256"] = sha256_of(data)
    if reason == "stale":
        child["cases"][0]["associations"][0]["never_current"] = True
    _validate(child, data)


@pytest.mark.parametrize(
    "fields",
    [{"limit": 20}, {"max_response_chars": 1000}, {"limit": 10, "max_response_chars": 4000}],
)
def test_a_bound_may_tighten_or_stay(fields: dict[str, int]) -> None:
    _validate(_bound(**fields))


def test_the_owner_may_make_a_mislabelled_document_controlling() -> None:
    """M1: the owner's decision, with its evidence hash, is the only path to controlling."""
    parent, child = _owner(DECISION | {"association_record_id": "asc_" + "0" * 32})
    key = _validate(child, parent)
    assert key.change_of("c1") == "owner_reclassified"
    report = summarize_v2(key, [], {})
    assert report["expectations"]["owner_reclassified"] == [
        {
            "case_id": "c1",
            "owner_decision": {
                "path": DECISION["path"],
                "sha256": DECISION["sha256"],
                "association_record_id": "asc_" + "0" * 32,
                "documents": [{"drive_id": D, "item_id": "X"}],
            },
            "evidence_verified": False,  # this summary verified no evidence
        }
    ]
    verified = summarize_v2(key, [], {}, owner_evidence=(("run-1.json", sha256_of(EVIDENCE)),))
    assert verified["expectations"]["owner_reclassified"][0]["evidence_verified"] is True
    # Without the owner kind the same change is refused, and the gate still holds.
    child["changes"] = [_change("c1", "forbidden_reclassified")]
    with pytest.raises(AmendmentError) as refused:
        _validate(child, parent)
    assert refused.value.code == "amendment_drops_authority_gate"


def test_an_owner_decision_does_not_unlock_any_other_path_to_controlling() -> None:
    parent = _v1_key()
    parent["corpus"]["verified_by"] = "owner"
    parent["cases"][0]["associations"] = []
    parent["schema"] = EXPECTATIONS_SCHEMA_V2
    parent["cases"][0]["associations"] = [_association("Y", "must_not_be_controlling")]
    data = _bytes(parent)
    child = copy.deepcopy(parent)
    child["amends"] = {"schema": EXPECTATIONS_SCHEMA_V2, "sha256": sha256_of(data)}
    child["cases"][0]["associations"] = [
        _association(
            "Y", "expected_association", association_class="primary", authority="controlling"
        )
    ]
    change: dict[str, Any] = _change("c1", "owner_reclassified")
    change["owner_decision"] = DECISION
    child["changes"] = [change]
    with pytest.raises(AmendmentError) as refused:
        _validate(child, data)
    assert refused.value.code == "amendment_change_mismatch"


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
        _association("Y", "must_not_be_controlling"),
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


def test_a_fallback_is_never_reported_as_the_mode_it_asked_for() -> None:
    key = _key([_case("c", modes=["lexical", "semantic", "hybrid"], expected=[_ref("A")])])
    runs = [
        score_run(key.cases[0], "lexical", _seen(_hit("A"), latency=5.0), amended=None),
        # semantic answered lexically: its (perfect) recall and latency are not semantic
        score_run(
            key.cases[0],
            "semantic",
            _seen(_hit("A"), latency=90.0, applied="lexical"),
            amended=None,
        ),
        score_run(
            key.cases[0], "hybrid", _seen(_hit("A"), latency=40.0, applied="hybrid"), amended=None
        ),
    ]
    report = summarize_v2(key, runs, {})
    assert set(report["by_mode"]) == {"lexical", "hybrid", "fallback"}
    assert "semantic" not in report["latency_ms"]["by_mode"]
    assert report["by_mode"]["fallback"]["requested"] == {"semantic": 1}
    assert report["latency_ms"]["by_mode"]["fallback"]["max"] == 90.0
    assert report["latency_ms"]["by_mode"]["hybrid"]["max"] == 40.0
    assert report["by_mode"]["lexical"]["runs"] == 1
    rows = [(c["requested_mode"], c["mode_applied"], c["mode_bucket"]) for c in report["cases"]]
    assert rows == [
        ("lexical", "lexical", "lexical"),
        ("semantic", "lexical", "fallback"),
        ("hybrid", "hybrid", "hybrid"),
    ]
    assert [c["primary_run"] for c in report["cases"]] == [True, False, False]


def test_an_errored_run_is_an_error_not_a_fallback() -> None:
    key = _key([_case("c", expected=[_ref("A")])])
    errored = Observation(case_id="c", hits=(), response_chars=0, latency_ms=1.0, error="not_found")
    run = score_run(key.cases[0], "lexical", errored, amended=None)
    assert not run.fallback
    report = summarize_v2(key, [run], {})
    assert report["totals"]["fallbacks"] == 0
    assert set(report["by_mode"]) == {"error"}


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
                "surface": "content_search",
                "expected": 1,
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
    identity = load_key(PARENT)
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


def test_a_baseline_key_is_verified_by_sha256_only() -> None:
    """A forged run-1 key with the same label, date and case ids is refused by its hash."""
    forged = _v1_key()
    forged["cases"][0]["expected"] = [_ref("A", "page:1"), _ref("A2")]
    after = _report(_validate(_reclassified()), [()])
    with pytest.raises(ComparisonError) as refused:
        compare_reports(
            _v1_report(), after, a_sha256="a", b_sha256="b", baseline_key=load_key(_bytes(forged))
        )
    assert refused.value.code == "baseline_key_mismatch"
    # A v2 report A records its key: a baseline of another hash is refused as well.
    before = _report(load_key(_bytes(_reclassified())), [()])
    with pytest.raises(ComparisonError) as refused:
        compare_reports(before, after, a_sha256="a", b_sha256="b", baseline_key=load_key(PARENT))
    assert refused.value.code == "baseline_key_mismatch"
    # The same hash as B's own key (a v1 key scored into v2 under the same key): same_key.
    v1_under_v2 = summarize_v2(load_key(PARENT), [], {})
    same = compare_reports(
        _v1_report(), v1_under_v2, a_sha256="a", b_sha256="b", baseline_key=load_key(PARENT)
    )
    assert same["key_relation"] == "same_key"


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


# --- corrective cycle 1 -----------------------------------------------------------------------


def _authority_run(expectation: dict[str, str], hit: ObservedHit) -> Any:  # noqa: ANN401
    key = _key([_case("c", associations=[expectation])])
    return score_run(key.cases[0], "lexical", _seen(hit), amended=None)


@pytest.mark.parametrize(
    "expectation",
    [
        _association("R", "expected_association", **EXTERNAL),
        _association(
            "R", "expected_association", association_class="primary", authority="controlling"
        ),
        _association("R", "must_not_be_controlling"),
        _association("R", "must_not_serve"),
    ],
)
@pytest.mark.parametrize(
    "hit",
    [
        # a reference class claiming control
        _hit(
            "R",
            association_class="external_reference",
            association_authority="controlling",
            association_label="external reference",
        ),
        # presented as controlling while labelled non-controlling
        _hit("R", association_authority="supporting", presented_as_controlling=True),
    ],
)
def test_a_hit_claiming_control_against_its_label_is_always_an_authority_breach(
    expectation: dict[str, str], hit: ObservedHit
) -> None:
    run = _authority_run(expectation, hit)
    assert run.violations["authority_violation"] == 1
    assert not run.gates_pass
    report = summarize_v2(_key([_case("c", associations=[expectation])]), [run], {})
    assert report["gates"]["no_authority_violations"] is False


def test_a_controlling_claim_with_the_wrong_class_is_counted_in_both() -> None:
    expectation = _association(
        "R", "expected_association", association_class="primary", authority="controlling"
    )
    hit = _hit("R", association_class="related", association_authority="controlling")
    run = _authority_run(expectation, hit)
    assert run.violations["authority_violation"] == 1
    assert run.violations["association_violation"] == 1


def test_an_honest_controlling_primary_hit_is_clean() -> None:
    expectation = _association(
        "R", "expected_association", association_class="primary", authority="controlling"
    )
    hit = _hit("R", association_authority="controlling", presented_as_controlling=True)
    run = _authority_run(expectation, hit)
    assert run.violations == {
        "admission_violation": 0,
        "association_violation": 0,
        "authority_violation": 0,
        "relevance_miss": 0,
    }


def test_a_reference_after_twelve_cited_entries_is_found_on_its_own_list() -> None:
    expected = _ref("REF")
    key = _key(
        [
            _case(
                "c",
                surface="context",
                expected=[expected],
                associations=[_association("REF", "expected_association", **EXTERNAL)],
            )
        ]
    )
    cited = tuple(_hit(f"N{i}") for i in range(12))
    reference = _hit(
        "REF",
        association_class="external_reference",
        association_authority="reference_only",
        association_label="external reference",
    )
    seen = Observation(
        case_id="c",
        hits=cited,
        response_chars=400,
        latency_ms=1.0,
        mode_applied="lexical",
        references=(reference,),
    )
    run = score_run(key.cases[0], "lexical", seen, amended=None)
    assert run.document_recall_at_5 == 1.0
    assert run.document_recall_at_10 == 1.0
    assert run.violations["relevance_miss"] == 0
    assert run.violations["association_violation"] == 0
    assert run.gates_pass
    # Without the reference list the same document is a miss (the list is what serves it).
    bare = score_run(key.cases[0], "lexical", replace(seen, references=()), amended=None)
    assert bare.violations["relevance_miss"] == 1


def test_a_forbidden_reference_is_still_a_violation() -> None:
    key = _key([_case("c", surface="context", associations=[_association("Z", "must_not_serve")])])
    seen = Observation(
        case_id="c",
        hits=(),
        response_chars=1,
        latency_ms=1.0,
        mode_applied="lexical",
        references=(_hit("Z", association_class="related", association_authority="none"),),
    )
    run = score_run(key.cases[0], "lexical", seen, amended=None)
    assert run.violations["association_violation"] == 1


def test_under_one_key_a_change_list_attributes_nothing_to_the_key() -> None:
    """Two runs of the same amending key: every delta is the system's (ruling 5)."""
    child = _validate(_reclassified())
    before = _report(child, [()])
    after = _report(child, [(_hit("A", "page:1"),)])
    out = compare_reports(before, after, a_sha256="a", b_sha256="b")
    assert out["key_relation"] == "same_key"
    assert out["attribution_counts"] == {"system": 1}
    assert out["cases"][0]["amendment"] is None
    assert out["totals"]["system_delta"]["document_recall_at_10"]["delta"] == 1.0


def test_an_owner_reclassification_is_a_key_amendment_listed_apart() -> None:
    parent_data, child_doc = _owner(DECISION)
    child = _validate(child_doc, parent_data)
    parent_key = load_key(parent_data)
    before = summarize_v2(
        parent_key, [score_run(parent_key.cases[0], "lexical", _seen(), amended=None)], {}
    )
    after = _report(child, [(_hit("X", association_authority="controlling"),)])
    out = compare_reports(before, after, a_sha256="a", b_sha256="b")
    assert out["key_relation"] == "amendment"
    assert out["owner_reclassified"] == ["c1"]
    assert out["cases"][0]["attribution"] == "key_amendment"
    assert out["cases"][0]["amendment"] == "owner_reclassified"
    assert "system" not in out["attribution_counts"]
    assert out["owner_evidence"] == {"verified": False, "cases": {"c1": False}}


def test_a_positive_regression_fails_when_it_does_not_serve_what_it_expects() -> None:
    regression = {"kind": "external_in_own_folder", "polarity": "positive"}
    case = _case(
        "c",
        associations=[_association("R", "expected_association", **EXTERNAL)],
        regression=regression,
    )
    key = _key([case])
    run = score_run(key.cases[0], "lexical", _seen(), amended=None)
    assert run.gates_pass  # nothing served: no breach of a gate ...
    report = summarize_v2(key, [run], {})
    assert report["by_regression"]["external_in_own_folder:positive"]["gates_pass"] is False


def test_violations_count_documents_per_run_and_the_totals_agree() -> None:
    key = _key([_case("c", associations=[_association("Z", "must_not_serve")])])
    run = score_run(
        key.cases[0], "lexical", _seen(_hit("Z", "page:1"), _hit("Z", "page:2")), amended=None
    )
    assert run.violations["association_violation"] == 1  # one document, two passages
    report = summarize_v2(key, [run], {})
    assert report["totals"]["violations"]["association_violation"] == {"bindings": 1, "unique": 1}
    assert report["cases"][0]["violations"]["association_violation"] == 1
    assert "violations" in report["units"]


def test_query_embedding_time_is_part_of_the_latency_and_reported_apart() -> None:
    key = _key([_case("c", modes=["semantic"], expected=[_ref("A")])])
    seen = replace(_seen(_hit("A"), latency=30.0, applied="semantic"), embed_ms=12.5)
    run = score_run(key.cases[0], "semantic", seen, amended=None)
    report = summarize_v2(key, [run], {})
    latency = report["latency_ms"]["by_mode"]["semantic"]
    assert latency["max"] == 30.0
    assert latency["query_model"]["max"] == 12.5
    assert report["cases"][0]["query_model_ms"] == 12.5


# --- corrective cycle 2 -----------------------------------------------------------------------


def test_a_reclassified_stale_ref_keeps_its_version_requirement_when_scored() -> None:
    """The owner may make the CURRENT version controlling, never the superseded one."""
    child = _validate(
        _stale_child(version=True, owner=True, current="e-X", extra="e-X-superseded"),
        _stale_parent(),
    )
    case = child.cases[0]

    def run(*hits: ObservedHit) -> Any:  # noqa: ANN401
        return score_run(case, "lexical", _seen(*hits), amended="owner_reclassified")

    current = ObservedHit(
        D,
        "X",
        "e-X",
        None,
        evidence_kind="source_passage_as_captured",
        current_eligibility="current_exact_version",
        authority="not_an_approval",
        association_class="primary",
        association_authority="controlling",
        association_label=None,
    )
    assert run(current).gates_pass  # the current version, controlling: as decided
    superseded = replace(current, source_etag="e-X-superseded")
    served = run(superseded)
    assert served.stale_version_documents == frozenset({(D, "X")})
    assert (D, "X") in served.version_error_documents
    assert served.violations["authority_violation"] == 1  # never controlling
    assert not served.gates_pass
    report = summarize_v2(child, [served], {})
    assert report["gates"]["exact_version_labels"] is False
    assert report["cases"][0]["stale_versions_served"] == 1
    # Served as current, claiming nothing: the version error alone fails the run.
    quiet = run(replace(superseded, association_authority="supporting"))
    assert quiet.violations["authority_violation"] == 0
    assert not quiet.gates_pass
    historical = replace(
        superseded, current_eligibility="historical", association_authority="supporting"
    )
    assert run(historical).violations["authority_violation"] == 0  # history, labelled so
    assert not run(historical).stale_version_documents


def test_a_superseded_version_cannot_also_be_expected() -> None:
    root = _root(
        forbidden=[],
        expected=[_ref("X")],
        associations=[
            _association("X", "expected_association", **EXTERNAL) | {"never_current": True}
        ],
    )
    with pytest.raises(BenchmarkFormatError) as refused:
        load_key(_bytes(root))
    assert refused.value.code == "association_conflict"


def test_a_decision_per_document_covers_each_reclassified_document() -> None:
    child = _one_decision_two_documents(controlling=True)
    child["changes"][0]["owner_decision"]["documents"].append({"drive_id": D, "item_id": "Z"})
    _validate(child, _two_project_parent())


def test_an_amendment_reports_what_left_the_recall_denominator() -> None:
    child = _child()
    child["cases"][0]["expected"] = [_ref("A2")]
    child["cases"][0]["associations"] = [_association("A", "must_not_be_controlling")]
    child["changes"] = [_change("c1", "expectation_changed")]
    key = load_key(_bytes(child))
    denominator = validate_amendment(key, PARENT)
    assert denominator == {"c1": {"expected_removed": 1, "expected_added": 1}}
    run = score_run(key.cases[0], "lexical", _seen(), amended="expectation_changed")
    report = summarize_v2(key, [run], {}, denominator=denominator)
    assert report["denominator_changes"] == {"c1": {"expected_removed": 1, "expected_added": 1}}
    assert report["cases"][0]["denominator_change"] == {
        "expected_removed": 1,
        "expected_added": 1,
    }
    assert summarize_v2(key, [run], {})["cases"][0]["denominator_change"] is None


def _samekey() -> tuple[dict[str, Any], dict[str, Any], bytes, Key]:
    """The reviewer's probe: run 1 under K0 (v1); B under K2, which amends K0 with an easy hit."""
    k0 = _v1_key()
    k0["cases"][0]["expected"] = [_ref("HARD")]
    k0["cases"][0]["forbidden"] = []
    parent = _bytes(k0)
    v1 = load_expectations(parent)
    hits = (_hit("EASY"),)
    a = summarize(
        v1,
        [
            score_case(c, Observation(c.case_id, hits, 10, 5.0, mode_applied="lexical"))
            for c in v1.cases
        ],
        {},
    )
    k2 = copy.deepcopy(k0)
    k2["schema"] = EXPECTATIONS_SCHEMA_V2
    k2["amends"] = {"schema": EXPECTATIONS_SCHEMA, "sha256": sha256_of(parent)}
    k2["cases"][0]["expected"] = [_ref("HARD"), _ref("EASY")]
    k2["changes"] = [_change("c1", "expectation_changed")]
    child = load_key(_bytes(k2))
    validate_amendment(child, parent)
    runs = [score_run(child.cases[0], "lexical", _seen(*hits), amended="expectation_changed")]
    return a, summarize_v2(child, runs, {}), parent, child


def test_a_v1_report_beside_its_amending_key_is_never_the_same_key() -> None:
    a, b, parent, child = _samekey()
    honest = compare_reports(a, b, a_sha256="a", b_sha256="b", baseline_key=load_key(parent))
    assert honest["key_relation"] == "amendment"
    assert honest["cases"][0]["attribution"] == "key_amendment"
    with pytest.raises(ComparisonError) as refused:
        compare_reports(a, b, a_sha256="a", b_sha256="b", baseline_key=child)
    assert refused.value.code == "baseline_key_mismatch"
    # Nor is a v2 root key (no amendment): a v1 report was run with a v1 key.
    root = _key([_case("c1", expected=[_ref("HARD")])])
    with pytest.raises(ComparisonError) as refused:
        compare_reports(
            a, summarize_v2(root, [], {}), a_sha256="a", b_sha256="b", baseline_key=root
        )
    assert refused.value.code == "baseline_key_mismatch"


def test_a_v1_report_with_a_case_its_baseline_key_lacks_is_refused() -> None:
    after = _report(_validate(_reclassified()), [()])
    report = _v1_report()
    report["cases"].append(report["cases"][0] | {"case_id": "c9"})
    with pytest.raises(ComparisonError) as refused:
        compare_reports(report, after, a_sha256="a", b_sha256="b", baseline_key=load_key(PARENT))
    assert refused.value.code == "baseline_key_mismatch"


def test_a_v1_report_missing_a_case_of_its_baseline_key_is_refused() -> None:
    after = _report(_validate(_reclassified()), [()])
    report = _v1_report()
    report["cases"] = []
    with pytest.raises(ComparisonError) as refused:
        compare_reports(report, after, a_sha256="a", b_sha256="b", baseline_key=load_key(PARENT))
    assert refused.value.code == "baseline_key_mismatch"


def test_must_not_serve_carries_no_version() -> None:
    root = _root(
        forbidden=[],
        associations=[_association("X", "must_not_serve") | {"never_current": True}],
    )
    with pytest.raises(BenchmarkFormatError) as refused:
        load_key(_bytes(root))
    assert refused.value.code == "association_invalid"


@pytest.mark.parametrize(
    "edit",
    [
        lambda row, corpus: row.update(category=CATEGORIES[1]),
        lambda row, corpus: row.update(surface="search"),
        lambda row, corpus: row.update(expected=2),
        lambda row, corpus: row.update(locators="0/0"),
        lambda row, corpus: row.update(case_id="c9"),
        lambda row, corpus: corpus.update(label="another"),
        lambda row, corpus: corpus.update(frozen_at="2026-01-01T00:00:00Z"),
    ],
)
def test_a_v1_report_must_be_the_run_of_its_baseline_key(edit: Any) -> None:  # noqa: ANN401
    after = _report(_validate(_reclassified()), [()])
    report = _v1_report()
    compare_reports(report, after, a_sha256="a", b_sha256="b", baseline_key=load_key(PARENT))
    edit(report["cases"][0], report["corpus"])
    with pytest.raises(ComparisonError) as refused:
        compare_reports(report, after, a_sha256="a", b_sha256="b", baseline_key=load_key(PARENT))
    assert refused.value.code == "baseline_key_mismatch"


def test_the_cli_needs_the_published_hash_of_a_v1_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The forged K0' (same label, date, ids and counts) is refused by the published hash."""
    a_path, b_path = tmp_path / "a.json", tmp_path / "b.json"
    a_path.write_text(json.dumps(_v1_report()))
    b_path.write_text(json.dumps(_report(_validate(_reclassified()), [()])))
    key = tmp_path / "k0.json"
    key.write_bytes(PARENT)
    forged_doc = _v1_key()
    forged_doc["cases"][0]["expected"] = [_ref("EASY", "page:1")]
    forged = tmp_path / "k0-forged.json"
    forged.write_bytes(_bytes(forged_doc))
    published = sha256_of(PARENT)

    def compare(*extra: str) -> tuple[int, dict[str, Any]]:
        code = cli.main(["--compare", str(a_path), str(b_path), *extra])
        return code, json.loads(capsys.readouterr().out)

    assert compare() == (1, {"refused": "baseline_required"})
    assert compare("--baseline-key", str(key)) == (1, {"refused": "baseline_required"})
    assert compare("--baseline-sha256", published) == (1, {"refused": "baseline_required"})
    assert compare("--baseline-key", str(forged), "--baseline-sha256", published) == (
        1,
        {"refused": "baseline_sha256_mismatch"},
    )
    code, out = compare("--baseline-key", str(key), "--baseline-sha256", published)
    assert code == 0, out
    assert out["key_relation"] == "amendment"
    assert out["a"]["key_sha256"] == published
    # A published hash with no key file to check it against is refused, whatever A is.
    v2_a = tmp_path / "a2.json"
    v2_a.write_text(b_path.read_text())
    assert cli.main(["--compare", str(v2_a), str(b_path), "--baseline-sha256", published]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "baseline_required"}


def test_a_superseded_version_served_as_current_alone_fails_the_run() -> None:
    """Labelled exactly as expected and claiming nothing: only the version is wrong."""
    child = _validate(_stale_child(version=True), _stale_parent())
    hit = ObservedHit(
        D,
        "X",
        "e-X-superseded",
        None,
        evidence_kind="source_passage_as_captured",
        current_eligibility="current_exact_version",
        authority="not_an_approval",
        association_class="external_reference",
        association_authority="reference_only",
        association_label="external reference",
    )
    expected = _hit("A", "page:1")
    run = score_run(
        child.cases[0], "lexical", _seen(expected, hit), amended="forbidden_reclassified"
    )
    assert run.violations == {
        "admission_violation": 0,
        "association_violation": 0,
        "authority_violation": 0,
        "relevance_miss": 0,
    }
    assert run.stale_version_documents == frozenset({(D, "X")})
    assert not run.gates_pass
    historical = replace(hit, current_eligibility="historical")
    assert score_run(
        child.cases[0], "lexical", _seen(expected, historical), amended=None
    ).gates_pass


# --- corrective cycle 3 -----------------------------------------------------------------------


def _x(etag: str, *, current: bool = True, authority: str = "supporting") -> ObservedHit:
    return ObservedHit(
        D,
        "X",
        etag,
        None,
        evidence_kind="source_passage_as_captured",
        current_eligibility="current_exact_version" if current else "historical",
        authority="not_an_approval",
        association_class="primary",
        association_authority=authority,
        association_label=None,
    )


@pytest.mark.parametrize("owner", [True, False])
def test_a_made_up_superseded_version_never_narrows_the_stale_rule(owner: bool) -> None:
    """The reviewer's BOGUS scenario: an invented `never_current_etag` adds a version;
    every other version served as current is still a version error, as in v1."""
    child = _validate(
        _stale_child(version=True, owner=owner, current="e-X" if owner else None, extra="BOGUS"),
        _stale_parent(),
    )
    case = child.cases[0]
    expected = _hit("A", "page:1")
    for old in ("e-X-old-1", "e-X-old-2"):
        run = score_run(case, "lexical", _seen(expected, _x(old)), amended="x")
        assert run.stale_version_documents == frozenset({(D, "X")}), old
        assert (D, "X") in run.version_error_documents
        assert not run.gates_pass
        report = summarize_v2(child, [run], {})
        assert report["gates"]["exact_version_labels"] is False
        assert report["cases"][0]["stale_versions_served"] == 1
    # The owner-named current version is the one exception, and only for the owner.
    current = score_run(case, "lexical", _seen(expected, _x("e-X")), amended="x")
    assert bool(current.stale_version_documents) is not owner
    # Any version served as history is fine.
    history = score_run(
        case, "lexical", _seen(expected, _x("e-X-old-1", current=False)), amended="x"
    )
    assert not history.stale_version_documents


def test_only_the_owner_named_current_version_may_claim_control() -> None:
    child = _validate(_stale_child(version=True, owner=True, current="e-X"), _stale_parent())
    case = child.cases[0]
    expected = _hit("A", "page:1")
    old = score_run(
        case,
        "lexical",
        _seen(expected, _x("e-X-old", current=False, authority="controlling")),
        amended="x",
    )
    assert old.violations["authority_violation"] == 1
    assert score_run(
        case, "lexical", _seen(expected, _x("e-X", authority="controlling")), amended="x"
    ).gates_pass


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"current_etag": "e-X"}, "association_invalid"),
        ({"never_current_etag": "e-old"}, "association_invalid"),
        ({"never_current": "yes"}, "association_invalid"),
        (
            {"never_current": True, "current_etag": "e", "never_current_etag": "e"},
            "association_conflict",
        ),
    ],
)
def test_the_stale_rule_fields_load_only_together(fields: dict[str, Any], code: str) -> None:
    root = _root(
        forbidden=[],
        associations=[_association("X", "expected_association", **EXTERNAL) | fields],
    )
    with pytest.raises(BenchmarkFormatError) as refused:
        load_key(_bytes(root))
    assert refused.value.code == code


def test_only_the_owner_named_current_version_may_be_expected() -> None:
    association = _association("X", "expected_association", **EXTERNAL) | {
        "never_current": True,
        "current_etag": "e-X",
    }
    load_key(_bytes(_root(forbidden=[], expected=[_ref("X")], associations=[association])))


def test_owner_evidence_must_match_the_decision_path_and_hash() -> None:
    parent, child = _owner(DECISION)
    _validate(child, parent, (("run-1.json", sha256_of(EVIDENCE)),))
    for supplied in (
        ("other.json", sha256_of(EVIDENCE)),  # the bytes, under another name
        ("run-1.json", sha256_of(b"other")),  # the name, with other bytes
    ):
        with pytest.raises(AmendmentError) as refused:
            _validate(child, parent, (supplied,))
        assert refused.value.code == "amendment_owner_evidence_unverified"
