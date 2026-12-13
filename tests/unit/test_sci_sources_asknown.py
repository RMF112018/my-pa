"""SCI-WP02: the pure as-known-at selection for one project-report snapshot (ADR-025 d7).

The timeline the DB tier also builds, in memory: snapshot P first seen on day 1
with derivation A under binding revision R1; a binding correction R2 and the
re-derivation B on day 3 (same-day offsets around both instants); a retiring
revision R3 on day 4. Plus the fail-closed cases: unknown first-seen time
(censored), malformed chains, another Project, a naive cutoff.

Every identifier here is synthetic.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta, timezone

import pytest

from my_pa.domain.common.time import NaiveDatetimeError
from my_pa.domain.project_reports.model import BindingState, DerivationState
from my_pa.domain.sci_sources.asknown import (
    AsKnownAvailable,
    AsKnownUnavailable,
    BindingRevisionFact,
    DerivationFact,
    SnapshotHistory,
    UnavailableReason,
    as_known_at,
    chain_member_at,
)

PROJECT = "prj_synasknown01"
OTHER = "prj_synasknown02"
DAY1 = datetime(2026, 11, 2, tzinfo=UTC)
DAY2 = DAY1 + timedelta(days=1)
DAY3 = DAY1 + timedelta(days=2)
DAY4 = DAY1 + timedelta(days=3)

R1 = BindingRevisionFact("prbrv_r1", None, DAY1 + timedelta(hours=8), PROJECT, BindingState.ACTIVE)
R2 = BindingRevisionFact(
    "prbrv_r2", "prbrv_r1", DAY3 + timedelta(hours=10), PROJECT, BindingState.ACTIVE
)
R3 = BindingRevisionFact(
    "prbrv_r3", "prbrv_r2", DAY4 + timedelta(hours=8), PROJECT, BindingState.RETIRED
)
A = DerivationFact(
    "prder_a", None, DAY1 + timedelta(hours=9), "prbrv_r1", PROJECT, DerivationState.CLASSIFIED
)
B = DerivationFact(
    "prder_b",
    "prder_a",
    DAY3 + timedelta(hours=10, seconds=5),
    "prbrv_r2",
    PROJECT,
    DerivationState.CLASSIFIED,
)
P = SnapshotHistory(
    snapshot_id="insnp_p",
    ingest_source_id="insrc_p",
    first_seen_at=DAY1 + timedelta(hours=9),
    derivations=(B, A),  # any order: the chain, not the input, decides
    binding_revisions=(R3, R1, R2),
)


def _selected(result: object) -> tuple[str, str, str]:
    assert isinstance(result, AsKnownAvailable), result
    return (result.derivation_id, result.derivation_binding_revision_id, result.binding_revision_id)


def _reason(result: object) -> UnavailableReason:
    assert isinstance(result, AsKnownUnavailable), result
    return result.reason


@pytest.mark.parametrize(
    ("cutoff", "expected"),
    [
        (DAY1 + timedelta(hours=12), ("prder_a", "prbrv_r1", "prbrv_r1")),
        (DAY2 + timedelta(hours=12), ("prder_a", "prbrv_r1", "prbrv_r1")),
        # Day 3, same day, before the correction.
        (DAY3 + timedelta(hours=9), ("prder_a", "prbrv_r1", "prbrv_r1")),
        # Exactly at the correction: R2 is in force (inclusive), B not yet derived.
        (DAY3 + timedelta(hours=10), ("prder_a", "prbrv_r1", "prbrv_r2")),
        # One microsecond before B, then exactly at B (inclusive), then later that day.
        (B.derived_at - timedelta(microseconds=1), ("prder_a", "prbrv_r1", "prbrv_r2")),
        (B.derived_at, ("prder_b", "prbrv_r2", "prbrv_r2")),
        (DAY3 + timedelta(hours=12), ("prder_b", "prbrv_r2", "prbrv_r2")),
        # Just before the retirement on day 4.
        (R3.recorded_at - timedelta(microseconds=1), ("prder_b", "prbrv_r2", "prbrv_r2")),
    ],
)
def test_the_timeline_selects_by_derived_at_and_recorded_at(
    cutoff: datetime, expected: tuple[str, str, str]
) -> None:
    assert _selected(as_known_at(P, cutoff, project_id=PROJECT)) == expected


def test_before_day_one_the_snapshot_was_not_yet_seen() -> None:
    assert _reason(as_known_at(P, DAY1, project_id=PROJECT)) is UnavailableReason.NOT_YET_SEEN
    assert P.first_seen_at is not None
    just_before = P.first_seen_at - timedelta(microseconds=1)
    assert _reason(as_known_at(P, just_before, project_id=PROJECT)) is (
        UnavailableReason.NOT_YET_SEEN
    )


def test_first_seen_is_inclusive() -> None:
    assert P.first_seen_at is not None
    assert _selected(as_known_at(P, P.first_seen_at, project_id=PROJECT))[0] == "prder_a"


def test_from_the_retirement_the_snapshot_is_revoked() -> None:
    for cutoff in (R3.recorded_at, DAY4 + timedelta(hours=12), DAY4 + timedelta(days=30)):
        assert _reason(as_known_at(P, cutoff, project_id=PROJECT)) is (
            UnavailableReason.BINDING_RETIRED_AT_CUTOFF
        )


def test_an_unknown_first_seen_time_is_censored_not_guessed() -> None:
    unknown = dataclasses.replace(P, first_seen_at=None)
    for cutoff in (DAY1, DAY2, DAY4 + timedelta(days=1)):
        assert _reason(as_known_at(unknown, cutoff, project_id=PROJECT)) is (
            UnavailableReason.FIRST_SEEN_UNKNOWN
        )


def test_seen_but_not_yet_derived_or_bound() -> None:
    early = dataclasses.replace(P, first_seen_at=DAY1)
    cutoff = DAY1 + timedelta(hours=8, minutes=30)  # R1 in force, A not yet derived
    assert _reason(as_known_at(early, cutoff, project_id=PROJECT)) is (
        UnavailableReason.NO_DERIVATION_AT_CUTOFF
    )
    cutoff = DAY1 + timedelta(hours=7)  # seen, but no revision recorded yet
    assert _reason(as_known_at(early, cutoff, project_id=PROJECT)) is (
        UnavailableReason.NO_BINDING_AT_CUTOFF
    )


def test_another_project_is_never_answered() -> None:
    assert _reason(as_known_at(P, DAY2, project_id=OTHER)) is (
        UnavailableReason.NOT_BOUND_TO_PROJECT_AT_CUTOFF
    )


def test_a_derivation_written_for_another_project_is_not_answered() -> None:
    moved = dataclasses.replace(A, project_id=OTHER)
    history = dataclasses.replace(P, derivations=(moved, B))
    assert _reason(as_known_at(history, DAY2, project_id=PROJECT)) is (
        UnavailableReason.NOT_BOUND_TO_PROJECT_AT_CUTOFF
    )


@pytest.mark.parametrize(
    "history",
    [
        # Two first derivations.
        dataclasses.replace(
            P, derivations=(A, dataclasses.replace(B, supersedes_derivation_id=None))
        ),
        # A derivation superseding one outside the chain.
        dataclasses.replace(
            P, derivations=(A, dataclasses.replace(B, supersedes_derivation_id="x"))
        ),
        # Time running backwards along the chain.
        dataclasses.replace(
            P, derivations=(A, dataclasses.replace(B, derived_at=A.derived_at - timedelta(1)))
        ),
        # A duplicated identifier.
        dataclasses.replace(P, derivations=(A, A)),
        # Two revisions superseding the same one.
        dataclasses.replace(
            P,
            binding_revisions=(R1, R2, dataclasses.replace(R3, supersedes_revision_id="prbrv_r1")),
        ),
        # A revision chain with no first member (a cycle).
        dataclasses.replace(
            P,
            binding_revisions=(dataclasses.replace(R1, supersedes_revision_id="prbrv_r2"), R2),
        ),
    ],
    ids=[
        "two-first-derivations",
        "dangling-derivation",
        "derivation-time-backwards",
        "duplicate-derivation",
        "revision-superseded-twice",
        "revision-cycle",
    ],
)
def test_a_malformed_history_fails_closed(history: SnapshotHistory) -> None:
    assert _reason(as_known_at(history, DAY3 + timedelta(hours=12), project_id=PROJECT)) is (
        UnavailableReason.HISTORY_INCONSISTENT
    )


def test_equal_timestamps_follow_chain_order() -> None:
    """A successor stamped at the same instant as its predecessor wins at that instant."""
    same = dataclasses.replace(B, derived_at=A.derived_at)
    history = dataclasses.replace(P, derivations=(same, A))
    assert _selected(as_known_at(history, A.derived_at, project_id=PROJECT))[0] == "prder_b"


def test_the_cutoff_offset_is_respected_and_a_naive_cutoff_is_refused() -> None:
    eastern = timezone(timedelta(hours=-5))
    # 04:30 at -05:00 is 09:30 UTC on day 3: before the correction.
    local = datetime(2026, 11, 4, 4, 30, tzinfo=eastern)
    assert _selected(as_known_at(P, local, project_id=PROJECT))[0] == "prder_a"
    with pytest.raises(NaiveDatetimeError):
        as_known_at(P, datetime(2026, 11, 4, 12), project_id=PROJECT)


def test_chain_member_at_is_the_last_member_at_or_before() -> None:
    ordered = (1, 2, 3)
    stamps = {1: DAY1, 2: DAY2, 3: DAY3}
    assert chain_member_at(ordered, DAY1 - timedelta(1), stamps.__getitem__) is None
    assert chain_member_at(ordered, DAY2, stamps.__getitem__) == 2
    assert chain_member_at(ordered, DAY4, stamps.__getitem__) == 3
