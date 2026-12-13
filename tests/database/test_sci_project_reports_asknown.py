"""SCI-WP02 slice 1: the project-reports as-known-at adapter on PostgreSQL (ADR-025 d7).

The `database` tier, on a disposable head-migrated clone. One synthetic
Project and one RFI export folder, built through the real WP3P path
(`tests.unit.project_report_reads_scene`) under a controlled clock:

* day 1: binding revision R1, then snapshot P first seen and derived (A);
* day 3: a binding correction R2, then the re-derivation sweep writes B
  superseding A (the same-day offset: cutoffs before R2, between R2 and B,
  exactly at B, and later that day);
* day 4: a retiring revision R3 (the revocation), pointer moved, source
  disabled, as `bindings apply` does.

The adapter (`project_reports_as_known_at`, on a `READ ONLY` connection) is
asked at a pre-day-1 cutoff and on days 1 to 4. `project_reports.query` is
asked before and after the adapter runs and answers identically, still from
the current derivation B (also after the retirement). Every statement the
adapter sends is a SELECT, and the current-reads backstop stays installed.

Every identifier, folder, number and text here is synthetic.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from sqlalchemy import Engine, event

from my_pa.application.project_reports_reads import (
    ProjectReportReads,
    QueryRequest,
    query_payload,
)
from my_pa.bootstrap.sci_project_reports_asknown import project_reports_as_known_at
from my_pa.contracts.ports import ProjectReportBindingRecord
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_reports.model import BindingReason, BindingState
from my_pa.domain.sci_sources.asknown import (
    AsKnown,
    AsKnownAvailable,
    AsKnownUnavailable,
    UnavailableReason,
)
from my_pa.domain.source.registry import issue_identifier
from tests.database.project_report_reads_backstop import Backstop, current_derivations_backstop
from tests.unit.project_report_reads_scene import (
    RFI_ROWS_EARLIER,
    ReadsScene,
    database_scene,
    rfi_export,
)

pytestmark = pytest.mark.database

PROJECT: Final = ("asknown", "prj_synasknown0001", "SYN-7901")
EXPORT: Final = "20261101-qxasknown.csv"
DAY1: Final = datetime(2026, 11, 2, tzinfo=UTC)
DAY2: Final = DAY1 + timedelta(days=1)
DAY3: Final = DAY1 + timedelta(days=2)
DAY4: Final = DAY1 + timedelta(days=3)
QUERY_NOW: Final = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _current_derivations_backstop() -> Iterator[Backstop]:
    with current_derivations_backstop() as seen:
        yield seen


@dataclasses.dataclass
class Timeline:
    scene: ReadsScene
    engine: Engine
    project_id: str


def _at(scene: ReadsScene, instant: datetime) -> None:
    scene.clock.now = instant


def _retire(scene: ReadsScene, key: str) -> None:
    """The retire `bindings apply` writes: a `retired` revision, the pointer, the source off."""
    prior = scene._revision(key)
    revision = dataclasses.replace(
        prior,
        binding_revision_id=issue_identifier(IdKind.PROJECT_REPORT_BINDING_REVISION),
        state=BindingState.RETIRED,
        recorded_at=scene.clock(),
        change_set_sha256="2" * 64,
        reason_code=BindingReason.RETIRE,
        supersedes_revision_id=prior.binding_revision_id,
    )
    with scene.unit() as unit:
        unit.project_reports.insert_binding_revision(scene.principal, revision)
        unit.project_reports.move_binding(
            scene.principal,
            ProjectReportBindingRecord(
                ingest_source_id=prior.ingest_source_id,
                binding_revision_id=revision.binding_revision_id,
                project_id=prior.project_id,
                state=BindingState.RETIRED,
            ),
        )
        unit.ingestion.set_source_enabled(scene.principal, prior.ingest_source_id, False)


def _query(scene: ReadsScene, project_id: str) -> tuple[dict[str, object], list[str]]:
    """`project_reports.query`'s payload, and the derivations its versions came from."""
    reads = ProjectReportReads(unit_of_work=scene.unit, clock=lambda: QUERY_NOW)
    answer = reads.query(scene.principal, QueryRequest(project_id, "rfis"))
    return query_payload(answer), [block.record.derivation_id for block in answer.versions]


@pytest.fixture
def timeline(migrated_engine: Engine) -> Timeline:
    scene = database_scene(migrated_engine)
    key, project_id, number = PROJECT
    _at(scene, DAY1 + timedelta(hours=8))
    scene.bind(key, project_id, number)
    _at(scene, DAY1 + timedelta(hours=9))
    scene.ingest(key, EXPORT, rfi_export(RFI_ROWS_EARLIER))
    _at(scene, DAY3 + timedelta(hours=10))
    scene.correct(key)
    _at(scene, DAY3 + timedelta(hours=10, minutes=30))
    scene.rederive()
    return Timeline(scene, migrated_engine, project_id)


class _Statements:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def __call__(self, _c: object, _k: object, statement: str, *_rest: object) -> None:
        self.sent.append(statement)


def _ask(timeline: Timeline, cutoff: datetime, seen: _Statements) -> AsKnown:
    adapter = project_reports_as_known_at(timeline.engine)
    event.listen(Engine, "before_cursor_execute", seen)
    try:
        answer = adapter.as_known_at(
            timeline.scene.principal, project_id=timeline.project_id, cutoff=cutoff
        )
    finally:
        event.remove(Engine, "before_cursor_execute", seen)
    assert answer.project_id == timeline.project_id
    assert len(answer.snapshots) == 1
    return answer.snapshots[0]


def _history(timeline: Timeline) -> tuple[AsKnownAvailable, AsKnownAvailable]:
    """A and B, as the adapter itself reports them (their stored instants)."""
    seen = _Statements()
    a = _ask(timeline, DAY2, seen)
    b = _ask(timeline, DAY3 + timedelta(hours=23), seen)
    assert isinstance(a, AsKnownAvailable) and isinstance(b, AsKnownAvailable)
    return a, b


def test_the_fixture_timeline_lands_on_the_intended_days(timeline: Timeline) -> None:
    a, b = _history(timeline)
    assert DAY1 + timedelta(hours=9) <= a.first_seen_at < DAY1 + timedelta(hours=10)
    assert DAY1 + timedelta(hours=9) <= a.derived_at < DAY1 + timedelta(hours=10)
    assert DAY1 + timedelta(hours=8) <= a.binding_recorded_at < DAY1 + timedelta(hours=9)
    assert DAY3 + timedelta(hours=10) <= b.binding_recorded_at < DAY3 + timedelta(minutes=630)
    assert DAY3 + timedelta(minutes=630) <= b.derived_at < DAY3 + timedelta(hours=11)
    assert a.snapshot_id == b.snapshot_id
    assert a.derivation_id != b.derivation_id
    assert a.derivation_binding_revision_id == a.binding_revision_id
    assert b.derivation_binding_revision_id == b.binding_revision_id != a.binding_revision_id


def test_as_known_at_days_one_to_four_and_before(timeline: Timeline) -> None:
    a, b = _history(timeline)
    seen = _Statements()
    query_before = _query(timeline.scene, timeline.project_id)

    def selected(cutoff: datetime) -> tuple[str, str, str]:
        result = _ask(timeline, cutoff, seen)
        assert isinstance(result, AsKnownAvailable), (cutoff, result)
        return (
            result.derivation_id,
            result.derivation_binding_revision_id,
            result.binding_revision_id,
        )

    def reason(cutoff: datetime) -> UnavailableReason:
        result = _ask(timeline, cutoff, seen)
        assert isinstance(result, AsKnownUnavailable), (cutoff, result)
        return result.reason

    r1, r2 = a.binding_revision_id, b.binding_revision_id
    # Before day 1: not yet seen (also just before the first-seen instant).
    assert reason(DAY1) is UnavailableReason.NOT_YET_SEEN
    assert reason(a.first_seen_at - timedelta(microseconds=1)) is UnavailableReason.NOT_YET_SEEN
    # Days 1 and 2: A under R1.
    assert selected(DAY1 + timedelta(hours=12)) == (a.derivation_id, r1, r1)
    assert selected(DAY2 + timedelta(hours=12)) == (a.derivation_id, r1, r1)
    # Day 3, the same-day offsets.
    assert selected(DAY3 + timedelta(hours=9)) == (a.derivation_id, r1, r1)
    assert selected(b.binding_recorded_at) == (a.derivation_id, r1, r2)
    assert selected(b.derived_at - timedelta(microseconds=1)) == (a.derivation_id, r1, r2)
    assert selected(b.derived_at) == (b.derivation_id, r2, r2)
    assert selected(DAY3 + timedelta(hours=12)) == (b.derivation_id, r2, r2)
    # Day 4 before the retirement: still B.
    assert selected(DAY4 + timedelta(hours=7)) == (b.derivation_id, r2, r2)

    # `project_reports.query` is unchanged by the adapter, and answers the current B.
    query_after = _query(timeline.scene, timeline.project_id)
    assert query_after == query_before
    assert query_after[1] == [b.derivation_id]
    assert query_after[0]["rows"]

    # Day 4: the retirement (the revocation).
    _at(timeline.scene, DAY4 + timedelta(hours=8))
    _retire(timeline.scene, PROJECT[0])
    query_retired = _query(timeline.scene, timeline.project_id)
    assert reason(DAY4 + timedelta(hours=12)) is UnavailableReason.BINDING_RETIRED_AT_CUTOFF
    assert reason(DAY4 + timedelta(days=30)) is UnavailableReason.BINDING_RETIRED_AT_CUTOFF
    # Earlier cutoffs are unaffected by the later retirement.
    assert selected(DAY2 + timedelta(hours=12)) == (a.derivation_id, r1, r1)
    assert selected(DAY3 + timedelta(hours=12)) == (b.derivation_id, r2, r2)
    # The current read still answers B for a retired binding (its semantics, unchanged),
    # and asking the adapter again changes nothing.
    assert _query(timeline.scene, timeline.project_id) == query_retired
    assert query_retired[1] == [b.derivation_id]

    # Every statement the adapter sent is a read.
    assert seen.sent
    assert all(s.lstrip().upper().startswith("SELECT") for s in seen.sent), seen.sent


def test_another_project_and_an_unbound_one_answer_nothing(timeline: Timeline) -> None:
    other = dataclasses.replace(timeline, project_id="prj_synasknown0099")
    adapter = project_reports_as_known_at(timeline.engine)
    answer = adapter.as_known_at(timeline.scene.principal, project_id=other.project_id, cutoff=DAY4)
    assert answer.snapshots == ()


def test_another_principal_sees_nothing(timeline: Timeline) -> None:
    adapter = project_reports_as_known_at(timeline.engine)
    foreign = issue_identifier(IdKind.PRINCIPAL)
    answer = adapter.as_known_at(foreign, project_id=timeline.project_id, cutoff=DAY4)
    assert answer.snapshots == ()


def test_a_naive_cutoff_is_refused(timeline: Timeline) -> None:
    adapter = project_reports_as_known_at(timeline.engine)
    with pytest.raises(ValueError, match="timezone-aware"):
        adapter.as_known_at(
            timeline.scene.principal, project_id=timeline.project_id, cutoff=datetime(2026, 11, 3)
        )
