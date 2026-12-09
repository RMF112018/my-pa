"""WP-ELR-1: the entity link pass and how the cycle worker runs it.

The pass respects its source and time budgets, counts a failing store call and
goes on, writes nothing on a pass with nothing stale, and reports closed counts
only. The step is composed only with its own switch (never needing the local
model), under its own lock and interval, and a failing pass is one closed line,
never a failed step. The settings default off with the documented budget.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.entity_links import (
    REPORT_COUNTS,
    EntityLinkPass,
    EntityLinkReport,
    EntityLinkSettings,
    EntityLinkStore,
)
from my_pa.bootstrap.entity_links import ENTITY_LINKS_LOCK_KEY
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.domain.search.entity_links import (
    DirectoryEntry,
    KeyKind,
    KindCoverage,
    Link,
    SourceInput,
    StaleSource,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind as Kind
from my_pa.infrastructure.jobs.cycle_scheduler import (
    PREP_EXTRACTION_LOCK_KEY,
    VECTOR_INDEX_LOCK_KEY,
)

PRINCIPAL: Final = "prn_workerlinks0001"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"
NOW: Final = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
JO: Final = "ent_josample000001"


class _Store:
    """An in-memory link store: one stale list, one mention set per source."""

    def __init__(self, stale: list[StaleSource], *, fail_on: frozenset[str] = frozenset()) -> None:
        self.stale = stale
        self.fail_on = fail_on
        self.limits: list[int] = []
        self.replaced: list[str] = []
        self.sweeps = 0
        self.batches: list[int] = []
        self.single_loads = 0

    def directory(self, principal_id: str) -> list[DirectoryEntry]:
        if "directory" in self.fail_on:
            raise RuntimeError("private detail")
        return [DirectoryEntry(JO, "person", "active", KeyKind.EMAIL, "jo@example.test")]

    def crowded_organizations(self, principal_id: str, minimum: int) -> frozenset[str]:
        return frozenset()

    def stale_sources(
        self, principal_id: str, digests: Mapping[Kind, str], limit: int
    ) -> list[StaleSource]:
        self.limits.append(limit)
        return self.stale[:limit]

    def load_many(self, principal_id: str, sources: Sequence[StaleSource]) -> list[SourceInput]:
        self.batches.append(len(sources))
        found = [self._input(principal_id, source) for source in sources]
        self.single_loads -= len(sources)
        return found

    def load(self, principal_id: str, source: StaleSource) -> SourceInput:
        return self._input(principal_id, source)

    def _input(self, principal_id: str, source: StaleSource) -> SourceInput:
        self.single_loads += 1
        if source.source_id in self.fail_on:
            raise RuntimeError("private detail")
        return SourceInput(
            principal_id,
            source.kind,
            source.source_id,
            source.link_version,
            records=({"field": "from", "address": "jo@example.test"},),
        )

    def replace(
        self,
        principal_id: str,
        source: StaleSource,
        digest: str,
        wanted: Sequence[Link],
        now: datetime,
    ) -> tuple[int, int]:
        self.replaced.append(source.source_id)
        return len(wanted), 0

    def sweep(self, principal_id: str) -> int:
        if "sweep" in self.fail_on:
            raise RuntimeError("private detail")
        self.sweeps += 1
        return 2

    def coverage(self, principal_id: str) -> list[KindCoverage]:
        return []


def _sessions(store: _Store) -> object:
    @contextmanager
    def session() -> Iterator[EntityLinkStore]:
        yield store

    return session


def _stale(count: int) -> list[StaleSource]:
    return [
        StaleSource(Kind.COMMUNICATION_MESSAGE, f"cmsg_worker{index:08d}", "v:p1")
        for index in range(count)
    ]


def _pass(
    store: _Store, *, max_sources: int = 2000, ticks: list[float] | None = None
) -> EntityLinkPass:
    clock = iter(ticks) if ticks is not None else None
    return EntityLinkPass(
        sessions=_sessions(store),  # type: ignore[arg-type]
        settings=EntityLinkSettings(max_sources=max_sources, max_seconds=10.0),
        clock=lambda: NOW,
        monotonic=(lambda: next(clock)) if clock is not None else (lambda: 0.0),
    )


def test_a_pass_resolves_each_stale_source_and_reports_closed_counts() -> None:
    store = _Store(_stale(3))
    report = _pass(store).run(PRINCIPAL)
    assert store.replaced == [s.source_id for s in _stale(3)]
    assert report.counts["sources_seen"] == 3
    assert report.counts["sources_linked"] == 3
    assert report.counts["links_written"] == 3
    assert report.counts["links_removed"] == 2
    assert set(report.counts) <= set(REPORT_COUNTS)
    assert all(isinstance(value, int) for value in report.counts.values())


def test_the_source_budget_is_the_listing_limit() -> None:
    store = _Store(_stale(5))
    report = _pass(store, max_sources=2).run(PRINCIPAL)
    assert store.limits == [2]
    assert report.counts["sources_seen"] == 2


def test_the_time_budget_defers_the_rest_to_the_next_pass() -> None:
    store = _Store(_stale(4))
    # started at 0; the first two sources start at 1 and 5, the third at 11 (> 10 s).
    report = _pass(store, ticks=[0.0, 1.0, 5.0, 11.0]).run(PRINCIPAL)
    assert report.counts["sources_seen"] == 2
    assert report.counts["deferred"] == 2
    assert store.sweeps == 1


def test_a_failing_source_is_counted_and_the_pass_goes_on() -> None:
    stale = _stale(3)
    store = _Store(stale, fail_on=frozenset({stale[1].source_id}))
    report = _pass(store).run(PRINCIPAL)
    assert report.counts["source_failed"] == 1
    assert report.counts["sources_linked"] == 2
    assert store.replaced == [stale[0].source_id, stale[2].source_id]


def test_inputs_are_prefetched_in_batches_and_a_failing_batch_reads_each_source() -> None:
    from my_pa.application.entity_links import LOAD_BATCH

    store = _Store(_stale(LOAD_BATCH + 5))
    report = _pass(store).run(PRINCIPAL)
    assert store.batches == [LOAD_BATCH, 5]
    assert store.single_loads == 0
    assert report.counts["sources_linked"] == LOAD_BATCH + 5

    stale = _stale(3)
    failing = _Store(stale, fail_on=frozenset({stale[1].source_id}))
    report = _pass(failing).run(PRINCIPAL)
    # The batch read failed as a whole; each source was then read on its own.
    assert failing.batches == [3]
    assert report.counts["source_failed"] == 1
    assert failing.replaced == [stale[0].source_id, stale[2].source_id]


def test_a_failing_lookup_or_sweep_is_counted_and_never_raises() -> None:
    lookup = _pass(_Store(_stale(1), fail_on=frozenset({"directory"}))).run(PRINCIPAL)
    assert lookup.counts["lookup_failed"] == 1
    assert lookup.counts["sources_seen"] == 0
    swept = _pass(_Store(_stale(1), fail_on=frozenset({"sweep"}))).run(PRINCIPAL)
    assert swept.counts["sweep_failed"] == 1
    assert swept.counts["sources_seen"] == 1


def test_a_pass_with_nothing_stale_writes_nothing() -> None:
    store = _Store([])
    report = _pass(store).run(PRINCIPAL)
    assert store.replaced == []
    assert report.counts["links_written"] == 0


# --- the worker step -------------------------------------------------------------


class _Links:
    def __init__(self, outcome: EntityLinkReport | Exception) -> None:
        self.outcome = outcome

    def run(self, principal_id: str) -> EntityLinkReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_a_step_run_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    links = _Links(EntityLinkReport({"sources_seen": 2, "links_written": 1}))
    assert worker._run_entity_links(links, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {"event": "entity_links.run", "counts": {"links_written": 1, "sources_seen": 2}}
    ]


def test_a_failing_run_is_one_closed_line_and_still_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    links = _Links(RuntimeError("private detail"))
    assert worker._run_entity_links(links, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [{"event": "entity_links.run", "counts": {"run_failed": 1}}]


def _settings(**values: object) -> Settings:
    return Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]


def test_the_switch_off_composes_nothing() -> None:
    assert worker.entity_links_steps(_settings(), None, PRINCIPAL) == []  # type: ignore[arg-type]


def test_the_step_runs_on_its_own_switch_lock_and_interval_without_the_model() -> None:
    on = _settings(entity_links_enabled=True, entity_links_interval_seconds=1200)
    assert on.local_model_enabled is False
    [step] = worker.entity_links_steps(on, None, PRINCIPAL)  # type: ignore[arg-type]
    assert step.name == "entity_links"
    assert step.lock_key == ENTITY_LINKS_LOCK_KEY
    assert ENTITY_LINKS_LOCK_KEY not in {VECTOR_INDEX_LOCK_KEY, PREP_EXTRACTION_LOCK_KEY}
    assert step.interval_seconds == 1200


def test_the_settings_default_off_with_the_documented_budget() -> None:
    fields = Settings.model_fields
    assert fields["entity_links_enabled"].default is False
    assert fields["entity_links_interval_seconds"].default == 900
    assert fields["entity_links_max_sources"].default == 2000
    assert fields["entity_links_max_seconds"].default == 120


@pytest.mark.parametrize(
    "values",
    [
        {"entity_links_interval_seconds": 10},
        {"entity_links_max_sources": 0},
        {"entity_links_max_seconds": 0},
    ],
)
def test_bad_settings_are_refused(values: dict[str, object]) -> None:
    with pytest.raises((SettingsError, ValidationError)):
        _settings(**values)
