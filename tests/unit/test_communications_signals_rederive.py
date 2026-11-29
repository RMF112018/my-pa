"""WP-MS1: `CommunicationsRederiver.rederive_signals`, the signals backfill, FAST tier.

Snapshots are ingested as a database before WP-MS1 holds them -- observations
but no signal or pass row (the ingest's signal write patched out) -- then the
backfill reads each file back through the in-memory `FakeStore`. Proved here:
the due rule (ingested communications snapshots without a pass row); the rows
equal to what the ingest itself writes; the observations untouched; the
limit, `snapshots_deferred` and resume; a rerun writing nothing; the dry run
writing nothing; a missing or changed file left due and unwritten (the SHA-256
check); a stored observation without its record writing nothing
(`snapshots_mismatch`); a failed write rolling back alone; a pass written
between the due read and the write (`snapshots_current`). Everything is
synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any, Final

import pytest

from my_pa.application import communications_ingest as ingest_module
from my_pa.application.communications_rederive import (
    SIGNALS_REDERIVE_COUNT_KEYS,
    CommunicationsRederiver,
    SignalsRederiveReport,
)
from my_pa.bootstrap.communications_ingest import parse_for_ingestion
from my_pa.contracts.ports import CommunicationSignalPassRecord
from my_pa.domain.common.time import utc_now
from my_pa.domain.communications.model import SIGNALS_VERSION
from my_pa.infrastructure.communications.evidence_v2 import MAX_PUBLICATION_BYTES
from tests.fixtures.communications_evidence import synthetic as s
from tests.unit.communications_ingest_fakes import unit_of_work_factory
from tests.unit.test_communications_ingest import DIRECTORY, P, Scene, at, day_window

NAMES: Final = ("20261117-comms.json", "20261118-comms.json", "20261119-comms.json")


def pub21(day: int, messages: list[dict[str, Any]]) -> bytes:
    return s.encode(s.publication(messages, day_window(day), version="2.1.0"))


def day_file(day: int) -> bytes:
    return pub21(
        day,
        [
            s.with_signals(s.message(day * 10, selected=at(day)), flag_status="flagged"),
            s.message(day * 10 + 1, selected=at(day, 13)),  # no signal key
            s.with_signals(
                s.message(day * 10 + 2, selected="2026-11-01T12:00:00Z"), supplementary=True
            ),
        ],
    )


class SignalsScene(Scene):
    def __init__(self) -> None:
        super().__init__()
        self.rederiver = CommunicationsRederiver(
            unit_of_work=unit_of_work_factory(self.world),
            stores=self._stores,
            parse=parse_for_ingestion,
            max_bytes=MAX_PUBLICATION_BYTES,
        )

    def ingest_before_ms1(self, name: str, data: bytes) -> None:
        """Ingest as a database before WP-MS1 did: observations, no signal or pass row."""
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ingest_module._Apply, "write_signals", lambda self: None)
            report = self.ingest(name, data)
        assert report.counts["snapshots_ingested"] == 1

    def run(self, **kwargs: object) -> SignalsRederiveReport:
        report = self.rederiver.rederive_signals(P, **kwargs)  # type: ignore[arg-type]
        assert set(report.counts) == set(SIGNALS_REDERIVE_COUNT_KEYS)
        assert report.signals_version == SIGNALS_VERSION
        return report

    def state(self) -> tuple[object, ...]:
        return (
            self.world.row_count(),
            len(self.world.writes),
            sorted(self.world.observations),
            sorted(self.world.messages),
        )

    def signal_shape(self) -> list[tuple[object, ...]]:
        ordinal = {
            o.observation_id: (o.snapshot_id, o.record_ordinal)
            for o in self.world.observations.values()
        }
        return sorted(
            (
                self.world.snapshots[(P, ordinal[r.observation_id][0])].file_sha256,
                ordinal[r.observation_id][1],
                r.flag_status,
                r.supplementary,
                r.last_verb,
            )
            for r in self.world.signals.values()
        )


@pytest.fixture
def scene() -> Iterator[SignalsScene]:
    built = SignalsScene()
    for day, name in zip((17, 18, 19), NAMES, strict=True):
        built.ingest_before_ms1(name, day_file(day))
    yield built


def test_seeding_leaves_observations_and_no_signal_rows(scene: SignalsScene) -> None:
    assert len(scene.world.observations) == 9
    assert scene.world.signals == {} and scene.world.signal_passes == {}


def test_the_backfill_writes_what_the_ingest_writes(scene: SignalsScene) -> None:
    observations = dict(scene.world.observations)
    report = scene.run()
    assert report.counts["snapshots_checked"] == 3
    assert report.counts["snapshots_backfilled"] == 3
    assert report.counts["observations_checked"] == 9
    assert report.counts["signal_rows_added"] == 6
    assert scene.world.observations == observations  # never touched
    assert len(scene.world.signal_passes) == 3
    direct = Scene()
    for day, name in zip((17, 18, 19), NAMES, strict=True):
        direct.ingest(name, day_file(day))
    expected = SignalsScene.signal_shape(direct)  # type: ignore[arg-type]
    assert scene.signal_shape() == expected
    # The out-of-window supplementary records are included.
    assert sum(1 for r in scene.world.signals.values() if r.supplementary) == 3


def test_a_rerun_writes_nothing(scene: SignalsScene) -> None:
    scene.run()
    before = scene.state()
    report = scene.run()
    assert report.counts["snapshots_checked"] == 0
    assert report.counts["signal_rows_added"] == 0
    assert scene.state() == before


def test_the_limit_defers_and_a_second_run_resumes(scene: SignalsScene) -> None:
    first = scene.run(limit=2)
    assert (first.counts["snapshots_checked"], first.counts["snapshots_deferred"]) == (2, 1)
    assert len(scene.world.signal_passes) == 2
    second = scene.run(limit=2)
    assert (second.counts["snapshots_checked"], second.counts["snapshots_deferred"]) == (1, 0)
    assert len(scene.world.signal_passes) == 3


def test_a_dry_run_counts_and_writes_nothing(scene: SignalsScene) -> None:
    before = scene.state()
    report = scene.run(dry_run=True)
    assert report.dry_run is True
    assert report.counts["snapshots_checked"] == 3
    assert report.counts["snapshots_backfilled"] == 0
    assert scene.state() == before


@pytest.mark.parametrize("damage", ["removed", "changed"])
def test_a_missing_or_changed_file_is_unavailable_and_stays_due(
    scene: SignalsScene, damage: str
) -> None:
    path = f"{DIRECTORY}/{NAMES[0]}"
    if damage == "removed":
        scene.store.remove(path)
    else:
        scene.store.put(path, day_file(17).replace(b"flagged", b"complete"))
    report = scene.run()
    assert report.counts["snapshots_unavailable"] == 1
    assert report.counts["snapshots_backfilled"] == 2
    again = scene.run()
    assert again.counts["snapshots_checked"] == 1
    assert again.counts["snapshots_unavailable"] == 1


def test_a_stored_observation_without_its_record_writes_nothing(scene: SignalsScene) -> None:
    key = next(iter(scene.world.observations))
    observation = scene.world.observations[key]
    scene.world.observations[key] = replace(observation, body_sha256="0" * 64)
    report = scene.run()
    assert report.counts["snapshots_mismatch"] == 1
    assert report.counts["snapshots_backfilled"] == 2
    assert not scene.world.signals.keys() & {
        (P, o.observation_id)
        for o in scene.world.observations.values()
        if o.snapshot_id == observation.snapshot_id
    }
    assert not any(
        p.snapshot_id == observation.snapshot_id for p in scene.world.signal_passes.values()
    )


def test_a_failed_write_rolls_back_that_snapshot_alone(scene: SignalsScene) -> None:
    scene.world.fail_on.add("insert_signal_pass")
    report = scene.run()
    assert report.counts["snapshots_failed"] == 1
    assert report.counts["snapshots_backfilled"] == 2
    assert len(scene.world.signal_passes) == 2
    assert len(scene.world.signals) == 4


def test_a_pass_written_after_the_due_read_is_current(scene: SignalsScene) -> None:
    rederiver = scene.rederiver
    original = rederiver._verified_bytes

    def late_pass(principal_id: str, snapshot_id: str) -> bytes:
        data = original(principal_id, snapshot_id)
        key = (principal_id, snapshot_id, SIGNALS_VERSION)
        scene.world.signal_passes.setdefault(
            key, CommunicationSignalPassRecord(snapshot_id, SIGNALS_VERSION, 0, utc_now())
        )
        return data

    rederiver._verified_bytes = late_pass  # type: ignore[method-assign]
    report = scene.run()
    assert report.counts["snapshots_current"] == 3
    assert scene.world.signals == {}


def test_only_ingested_communications_snapshots_are_due() -> None:
    built = SignalsScene()
    built.ingest("20261117-comms.json", b'{"schema": "something_else"}')
    report = built.run()
    assert report.counts["snapshots_checked"] == 0


def test_a_bad_limit_is_refused(scene: SignalsScene) -> None:
    for limit in (0, 20_001, True):
        with pytest.raises(ValueError, match="limit"):
            scene.rederiver.rederive_signals(P, limit=limit)


def test_a_stored_classification_that_differs_with_the_same_digest_writes_nothing(
    scene: SignalsScene,
) -> None:
    """Ruling F3: the classification comparison is pinned, not only the body digest."""
    key = next(iter(scene.world.observations))
    observation = scene.world.observations[key]
    changed = (
        "accepted_degraded" if observation.classification != "accepted_degraded" else "accepted"
    )
    scene.world.observations[key] = replace(observation, classification=changed)
    report = scene.run()
    assert report.counts["snapshots_mismatch"] == 1
    assert report.counts["snapshots_backfilled"] == 2
    assert not any(
        p.snapshot_id == observation.snapshot_id for p in scene.world.signal_passes.values()
    )
