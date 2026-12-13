"""SCI-WP02: the per-family capability declaration (ADR-025 decision 7; SCI-SR-F002).

Current-state and point-in-time support are declared separately; only project
reports have an implemented point-in-time adapter; every other family, and an
undeclared one, answers `HISTORICAL_VERSION_UNAVAILABLE` with its reason.
"""

from __future__ import annotations

import dataclasses

import pytest

from my_pa.domain.identity.operation import Capability
from my_pa.domain.sci_sources.capabilities import (
    HISTORICAL_VERSION_UNAVAILABLE,
    SOURCE_FAMILIES,
    CurrentStateSupport,
    PointInTimeSupport,
    SourceFamily,
    capability_of,
    point_in_time_support,
)

#: The ADR-025 decision 7 families and their point-in-time state, restated.
EXPECTED_POINT_IN_TIME = {
    "project_reports": "adapter_implemented",
    "communications": "clock_unmapped",
    "pdi": "clock_unmapped",
    "semantic_search": "current_only",
    "lineage": "native_history_unadapted",
    "meeting_notes": "native_history_unadapted",
    "capture": "native_history_unadapted",
    "schedule": "native_history_unadapted",
}


def test_every_family_is_declared_once_with_both_supports_separately() -> None:
    assert {family.value for family in SOURCE_FAMILIES} == set(EXPECTED_POINT_IN_TIME)
    for family, declared in SOURCE_FAMILIES.items():
        assert declared.family is family
        assert {field.name for field in dataclasses.fields(declared)} == {
            "family",
            "current_state",
            "current_read",
            "point_in_time",
        }
        assert declared.current_state is CurrentStateSupport.NATIVE_CURRENT_READ
        assert isinstance(declared.current_read, Capability)
        assert declared.point_in_time.value == EXPECTED_POINT_IN_TIME[family.value]


def test_current_state_does_not_imply_point_in_time() -> None:
    """Every family has a current read; only one has a historical adapter."""
    current = {f for f, d in SOURCE_FAMILIES.items() if d.current_state}
    historical = {f for f in SourceFamily if point_in_time_support(f).available}
    assert current == set(SourceFamily)
    assert historical == {SourceFamily.PROJECT_REPORTS}


def test_project_reports_is_point_in_time_available() -> None:
    answer = point_in_time_support("project_reports")
    assert (answer.available, answer.code, answer.reason) == (True, None, "adapter_implemented")
    declared = capability_of("project_reports")
    assert declared is not None
    assert declared.current_read is Capability.PROJECT_REPORTS_QUERY


@pytest.mark.parametrize(
    "family", sorted(set(EXPECTED_POINT_IN_TIME) - {"project_reports"}), ids=str
)
def test_an_unadapted_family_answers_historical_version_unavailable(family: str) -> None:
    answer = point_in_time_support(family)
    assert answer.available is False
    assert answer.code == HISTORICAL_VERSION_UNAVAILABLE == "HISTORICAL_VERSION_UNAVAILABLE"
    assert answer.reason == EXPECTED_POINT_IN_TIME[family]


@pytest.mark.parametrize("family", ["", "mail", "PROJECT_REPORTS", "record_events"])
def test_an_undeclared_family_fails_closed(family: str) -> None:
    assert capability_of(family) is None
    answer = point_in_time_support(family)
    assert (answer.available, answer.code, answer.reason) == (
        False,
        HISTORICAL_VERSION_UNAVAILABLE,
        "undeclared_family",
    )


def test_the_point_in_time_vocabulary_is_closed() -> None:
    assert {state.value for state in PointInTimeSupport} == set(EXPECTED_POINT_IN_TIME.values())
