"""WP-MS1: the ingest writes signal and pass rows inside the snapshot transaction, FAST tier.

The real lifecycle, handler and parser v2 over synthetic publications and the
in-memory `IngestWorld`. Proved here: one signal row per observation whose
record carried signals -- `out_of_window`, merged-lane, duplicate and
supplementary observations included -- and one pass row per applied snapshot
(zero rows for a 2.0 file); the stored values and states; the verb name never
stored; the counts; a 2.1 file's observations, messages, coverage and record
totals byte-identical to the same file without signals (gap closure); an old
and a mixed corpus; both observations of one item kept with their
`item_modified_utc` whatever the arrival order (newest-wins is decided later,
from stored data); a failed signal write rolling the whole snapshot back.
Everything is synthetic.
"""

from __future__ import annotations

import copy
import json
from dataclasses import fields, replace
from datetime import UTC, datetime
from typing import Any, Final

from my_pa.contracts.ports import CommunicationObservationSignalsRecord
from my_pa.domain.communications.model import SIGNALS_VERSION
from tests.fixtures.communications_evidence import synthetic as s
from tests.unit.test_communications_ingest import P, Scene, at, day_window

V21: Final = "2.1.0"


def pub21(day: int, messages: list[dict[str, Any]], *, version: str = V21) -> bytes:
    return s.encode(s.publication(messages, day_window(day), version=version))


def signals_by_ordinal(
    scene: Scene, snapshot_id: str
) -> dict[int, CommunicationObservationSignalsRecord]:
    observations = {
        o.observation_id: o.record_ordinal
        for o in scene.world.observations.values()
        if o.snapshot_id == snapshot_id
    }
    return {
        observations[row.observation_id]: row
        for row in scene.world.signals.values()
        if row.observation_id in observations
    }


def only_snapshot(scene: Scene) -> str:
    (snapshot,) = scene.world.snapshots.values()
    return snapshot.snapshot_id


def test_a_2_1_file_stores_one_signal_row_per_signalled_observation_and_a_pass() -> None:
    scene = Scene()
    report = scene.ingest("20261117-comms.json", (s.HERE / "signals_publication.json").read_bytes())
    assert report.counts["snapshots_ingested"] == 1
    snapshot_id = only_snapshot(scene)
    rows = signals_by_ordinal(scene, snapshot_id)
    # Ordinal 4 is an old-shape record (no signal key); 5 is out of window and supplementary.
    assert sorted(rows) == [0, 1, 2, 3, 5]
    classifications = {
        o.record_ordinal: o.classification for o in scene.world.observations.values()
    }
    assert classifications[5] == "out_of_window"
    assert rows[5].supplementary is True and rows[5].last_verb == 108
    assert (rows[0].flag_status, rows[0].flag_state) == ("flagged", "present")
    assert rows[0].flag_due_utc == datetime(2026, 11, 20, 17, tzinfo=UTC)
    assert (rows[0].last_verb, rows[0].last_verb_state) == (None, "absent")
    assert rows[1].in_reply_to == "<synthetic-0300@example.invalid>"
    assert rows[1].references == ("<synthetic-0300@example.invalid>",)
    assert rows[1].conversation_index_hex is not None
    assert len(rows[1].conversation_index_hex) == 54
    assert (rows[2].last_verb, rows[2].flag_status) == (104, "complete")
    assert (rows[3].last_verb, rows[3].last_verb_state) == (None, "invalid")
    assert (rows[3].flag_status, rows[3].flag_state) == (None, "unrecognized")
    assert rows[3].conversation_index_hex is None
    assert {row.signals_version for row in rows.values()} == {SIGNALS_VERSION}
    (signal_pass,) = scene.world.signal_passes.values()
    assert (signal_pass.snapshot_id, signal_pass.observations_with_signals) == (snapshot_id, 5)
    assert report.counts["observation_signals_added"] == 5
    assert report.counts["records_supplementary"] == 1


def test_the_verb_name_is_never_stored() -> None:
    assert not any("name" in field.name for field in fields(CommunicationObservationSignalsRecord))
    scene = Scene()
    record = s.with_signals(s.message(1, selected=at(17)), verb_name="SYNTHETIC-VERB-NAME")
    scene.ingest("20261117-comms.json", pub21(17, [record]))
    assert "SYNTHETIC-VERB-NAME" not in repr(scene.world.signals)


def test_a_2_0_file_writes_a_pass_with_no_signal_rows_and_no_new_count() -> None:
    scene = Scene()
    report = scene.ingest(
        "20261117-comms.json", pub21(17, [s.message(1, selected=at(17))], version="2.0.0")
    )
    assert scene.world.signals == {}
    (signal_pass,) = scene.world.signal_passes.values()
    assert signal_pass.observations_with_signals == 0
    assert "observation_signals_added" not in report.counts
    assert "records_supplementary" not in report.counts


def test_merged_lane_and_duplicate_observations_get_their_own_rows() -> None:
    scene = Scene()
    inbox = s.with_signals(
        s.message(1, selected=at(17), provider_id="SYNTHETIC-PID-PAIR"), flag_status="flagged"
    )
    sent = s.with_signals(
        s.message(1, folder="sent", selected=at(17), selected_field="sentDateTime",
                  provider_id="SYNTHETIC-PID-PAIR"),
        flag_status="complete",
    )  # fmt: skip
    repeat = copy.deepcopy(inbox)
    scene.ingest("20261117-comms.json", pub21(17, [inbox, sent, repeat]))
    rows = signals_by_ordinal(scene, only_snapshot(scene))
    classifications = sorted(o.classification for o in scene.world.observations.values())
    assert classifications == ["accepted", "duplicate_observation", "lane_observation_merged"]
    assert sorted(rows) == [0, 1, 2]
    assert rows[1].flag_status == "complete"


def _observation_shape(scene: Scene) -> list[tuple[object, ...]]:
    return sorted(
        (o.record_ordinal, o.classification, o.reasons, o.body_sha256, o.selected_utc)
        for o in scene.world.observations.values()
    )


def _message_shape(scene: Scene) -> list[tuple[object, ...]]:
    return sorted(
        (m.identity_value, m.subject, m.message_time, replace(m.projection, text_snapshot_id=""))
        for m in scene.world.messages.values()
    )


def test_signals_change_no_observation_message_coverage_or_total() -> None:
    """Gap closure: a supplementary out-of-window record stores signals; nothing else moves."""
    records = [
        s.message(1, selected=at(17)),
        s.message(2, selected="2026-11-10T09:00:00Z"),  # out of window: a supplementary re-read
    ]
    signalled = [
        s.with_signals(records[0], flag_status="flagged"),
        s.with_signals(records[1], verb=103, verb_name="reply_all", supplementary=True),
    ]
    plain, rich = Scene(), Scene()
    plain_report = plain.ingest("20261117-comms.json", pub21(17, records))
    rich_report = rich.ingest("20261117-comms.json", pub21(17, signalled))
    assert _observation_shape(rich) == _observation_shape(plain)
    assert _message_shape(rich) == _message_shape(plain)
    assert len(rich.world.quarantine) == len(plain.world.quarantine) == 0
    coverage = [
        (w.start_utc, w.end_utc, w.coverage_state, w.lane_states)
        for w in plain.world.coverage.values()
    ]
    assert [
        (w.start_utc, w.end_utc, w.coverage_state, w.lane_states)
        for w in rich.world.coverage.values()
    ] == coverage
    added = {"observation_signals_added", "records_supplementary"}
    assert {k: v for k, v in rich_report.counts.items() if k not in added} == dict(
        plain_report.counts
    )
    assert rich_report.counts["records_total"] == 2
    out_of_window = [
        o for o in rich.world.observations.values() if o.classification == "out_of_window"
    ]
    assert len(out_of_window) == 1
    assert (P, out_of_window[0].observation_id) in rich.world.signals


def test_an_old_and_a_mixed_corpus() -> None:
    scene = Scene()
    old = [s.message(1, selected=at(17)), s.message(2, selected=at(17, 13))]
    scene.ingest("20261117-comms.json", pub21(17, old, version="2.0.0"))
    # The next day's 2.1 file re-reads message 1 as a supplementary record.
    again = s.with_signals(old[0], verb=102, supplementary=True)
    new = s.with_signals(s.message(3, selected=at(18)), flag_status="flagged")
    scene.ingest("20261118-comms.json", pub21(18, [again, new]))
    assert len(scene.world.messages) == 3
    assert len(scene.world.signal_passes) == 2
    passes = sorted(p.observations_with_signals for p in scene.world.signal_passes.values())
    assert passes == [0, 2]
    snapshot_ids = {o.snapshot_id for o in scene.world.observations.values()}
    first = min(snapshot_ids, key=lambda i: scene.world.snapshots[(P, i)].first_seen_at)
    assert signals_by_ordinal(scene, first) == {}


def test_both_observations_of_one_item_keep_their_modified_time_in_either_order() -> None:
    """Newest-wins storage: nothing is overwritten; the rule orders by `item_modified_utc`."""
    flagged = s.with_signals(
        s.message(1, selected=at(17)), flag_status="flagged", modified="2026-11-17T13:00:00Z"
    )
    complete = s.with_signals(
        s.message(1, selected=at(17)), flag_status="complete", modified="2026-11-18T08:00:00Z"
    )
    files = [
        ("20261117-comms.json", pub21(17, [flagged])),
        ("20261118-comms.json", pub21(18, [complete])),
    ]
    shapes = []
    for order in (files, list(reversed(files))):
        scene = Scene()
        for name, data in order:
            scene.ingest(name, data)
        shapes.append(
            sorted((r.item_modified_utc, r.flag_status) for r in scene.world.signals.values())
        )
        assert len(scene.world.items) == 1
    assert (
        shapes[0]
        == shapes[1]
        == [
            (datetime(2026, 11, 17, 13, tzinfo=UTC), "flagged"),
            (datetime(2026, 11, 18, 8, tzinfo=UTC), "complete"),
        ]
    )


def test_a_failed_signal_write_rolls_the_whole_snapshot_back() -> None:
    scene = Scene()
    scene.world.fail_on.add("insert_signal_pass")
    record = s.with_signals(s.message(1, selected=at(17)))
    report = scene.ingest("20261117-comms.json", pub21(17, [record]))
    assert report.counts["snapshots_failed"] == 1
    assert scene.world.observations == {}
    assert scene.world.messages == {}
    assert scene.world.signals == {}
    assert scene.world.signal_passes == {}


def test_a_record_whose_only_signals_are_the_unique_body_declarations_gets_a_row() -> None:
    """Ruling F1: `unique_body.derivation` / `truncated_at_quote` alone give a signal row."""
    scene = Scene()
    record = s.richen(s.message(1, selected=at(17)))
    record["unique_body"]["derivation"] = "html_to_text_new_only_v1"
    record["unique_body"]["truncated_at_quote"] = False
    scene.ingest("20261117-comms.json", pub21(17, [record]))
    (row,) = scene.world.signals.values()
    assert (row.unique_body_new_only, row.unique_body_truncated_at_quote) == (True, False)
    assert (row.last_verb_state, row.flag_state, row.supplementary) == ("absent", "absent", False)
    assert "html_to_text" not in repr(row)


def test_unprintable_message_ids_ingest_with_no_value_stored() -> None:
    """Ruling F2: NUL, a lone surrogate and non-ASCII never reach a signal value."""
    scene = Scene()
    record = s.with_signals(
        s.message(1, selected=at(17)),
        in_reply_to="<a\x00b@example.invalid>",
        references=["<a\ud800b@example.invalid>", "<caf\u00e9@example.invalid>"],
    )
    data = json.dumps(s.publication([record], day_window(17), version=V21)).encode()
    report = scene.ingest("20261117-comms.json", data)
    assert report.counts["snapshots_ingested"] == 1
    (row,) = scene.world.signals.values()
    assert (row.in_reply_to, row.references) == (None, ())
