"""SCI-WP07 slice 1: scope, authorization, availability, version and as-of admission (SCI-T042).

Authorization and eligibility apply before ranking to every lane. A denied
candidate leaves no trace. All data is synthetic and invented.
"""

from __future__ import annotations

import pytest

from my_pa.domain.sci_retrieval.facts import RetrievalInputError
from my_pa.domain.sci_retrieval.scope import admit, admits, in_scope
from tests.unit.sci_retrieval_scene import FOREIGN, HOME, OTHER, cand, query

YES = {"requested": True, "authorized": True}
REQUESTED_ONLY = {"requested": True, "authorized": False}
AUTHORIZED_ONLY = {"requested": False, "authorized": True}


def ids(items: tuple[object, ...]) -> list[str]:
    return [item.source_id for item in items]  # type: ignore[attr-defined]


def test_the_target_project_is_in_scope() -> None:
    assert admits(cand(project=HOME), query())


@pytest.mark.parametrize(
    ("grants", "cross", "expected"),
    [
        ([HOME, OTHER], {"requested": False, "authorized": False}, False),
        ([HOME, OTHER], REQUESTED_ONLY, False),
        ([HOME, OTHER], AUTHORIZED_ONLY, False),
        ([HOME, OTHER], YES, True),
        ([HOME], YES, False),  # authorized cross-project, but the project is not granted
    ],
)
def test_cross_project_needs_request_authorization_and_grant(
    grants: list[str], cross: dict[str, bool], expected: bool
) -> None:
    assert admits(cand(project=OTHER), query(grants=grants, cross_project=cross)) is expected


@pytest.mark.parametrize(
    ("unknown", "expected"),
    [
        ({"requested": False, "authorized": False}, False),
        (REQUESTED_ONLY, False),
        (AUTHORIZED_ONLY, False),
        (YES, True),
    ],
)
def test_unknown_scope_needs_request_and_authorization(
    unknown: dict[str, bool], expected: bool
) -> None:
    assert admits(cand(project="unknown"), query(unknown_scope=unknown)) is expected


def test_an_ungranted_target_project_admits_nothing() -> None:
    denied = query(project=FOREIGN, grants=[HOME], cross_project=YES, unknown_scope=YES)
    pool = [cand("a", project=FOREIGN), cand("b", project=HOME), cand("c", project="unknown")]
    assert not any(in_scope(item, denied) for item in pool)
    assert admit(pool, denied) == ()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("current", True),
        ("staged", False),
        ("superseded", False),
        ("withdrawn", False),
        ("unknown", False),
    ],
)
def test_only_current_passages_are_admitted(status: str, expected: bool) -> None:
    assert admits(cand(status=status), query()) is expected


@pytest.mark.parametrize(
    ("indexed", "available", "expected"),
    [
        ("2027-02-01T00:00", "2027-02-01T00:00", True),  # at the cutoff is visible
        ("2027-02-01T00:01", "2027-01-01T00:00", False),  # indexed one minute later
        ("2027-01-01T00:00", "2027-02-01T00:01", False),  # available one minute later
        ("2027-01-31T23:59", "2027-01-31T23:59", True),
    ],
)
def test_the_as_of_cutoff_hides_later_indexed_or_available_passages(
    indexed: str, available: str, expected: bool
) -> None:
    item = cand(indexed_at=indexed, available_from=available)
    assert admits(item, query(as_of="2027-02-01T00:00")) is expected


def test_a_historical_cutoff_cannot_see_a_later_indexed_passage() -> None:
    early = cand("doc-old", indexed_at="2027-01-05T00:00", available_from="2027-01-05T00:00")
    late = cand("doc-new", indexed_at="2027-01-20T00:00", available_from="2027-01-05T00:00")
    assert ids(admit([late, early], query(as_of="2027-01-15T00:00"))) == ["doc-old"]
    assert ids(admit([late, early], query(as_of="2027-01-25T00:00"))) == ["doc-new", "doc-old"]


def test_kind_role_method_and_version_filters_apply() -> None:
    q = query(
        kinds=["document"],
        roles=["owner"],
        methods=["exact"],
        version_pins=[{"source_id": "doc-1", "version": "v2"}],
    )
    assert admits(cand("doc-1", role="owner", method="exact", version="v2"), q)
    assert not admits(cand("doc-1", role="owner", method="exact", version="v1"), q)
    assert admits(cand("doc-2", role="owner", method="exact", version="v9"), q)  # not pinned
    assert not admits(cand("doc-2", role="engineer", method="exact"), q)
    assert not admits(cand("doc-2", role="owner", method="lexical"), q)
    assert not admits(cand("doc-2", role="owner", method="exact", source_kind="email"), q)


def test_admission_is_canonical_deduplicated_and_order_independent() -> None:
    a = cand("b-doc", method="vector", score=3)
    b = cand("a-doc", method="lexical", score=5)
    c = cand("a-doc", method="exact", score=1)
    forward = admit([a, b, c, a], query())
    assert forward == admit([c, a, b], query())
    assert [(item.source_id, item.method.value) for item in forward] == [
        ("a-doc", "exact"),
        ("a-doc", "lexical"),
        ("b-doc", "vector"),
    ]


def test_admission_carries_no_trace_of_denied_items() -> None:
    allowed = [cand("doc-1"), cand("doc-2", method="vector")]
    denied = [
        cand("doc-x", project=OTHER),
        cand("doc-y", project="unknown"),
        cand("doc-1", project=FOREIGN, locator="p9"),
        cand("doc-z", status="staged"),
    ]
    q = query(grants=[HOME, OTHER])
    assert admit(allowed + denied, q) == admit(allowed, q)


def test_non_candidates_are_refused() -> None:
    with pytest.raises(RetrievalInputError) as raised:
        admit([{"source_id": "x"}], query())  # type: ignore[list-item]
    assert raised.value.code == "candidate_invalid"
