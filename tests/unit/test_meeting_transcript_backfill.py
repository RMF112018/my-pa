"""PREPLOOP WP1: the operator transcript backfill's planning, without a database.

The matcher, title normalization, `state.json` parsing (including hostile and
garbled input), the SHA-256 dedupe, recording-field origins, the report shape
and the apply loop (over a fake attach), plus the folder scan over a temporary
directory. Every folder name, title, identifier and transcript is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.meeting_transcript_backfill import (
    MAX_STATE_BYTES,
    AttachOutcome,
    BackfillStatus,
    FolderScan,
    PlaudStateError,
    apply_plan,
    attach_payload,
    folder_date_title,
    match_folder,
    normalize_title,
    parse_plaud_state,
    plan_backfill,
    report_document,
)
from my_pa.bootstrap.meeting_transcript_backfill import scan_meetings_dir
from my_pa.contracts.ports import MeetingMatchCandidate

M1: Final = "mtg_" + "a" * 26
M2: Final = "mtg_" + "b" * 26
M3: Final = "mtg_" + "c" * 26
S1: Final = "mser_" + "d" * 26

V1: Final = (
    b"---\nformat: timestamped_md_v1\nsource_recording_id: f_synthetic\n"
    b"source_version: 7\nstarted_at: 2026-12-03T09:00:12-05:00\nduration_ms: 60000\n---\n"
    b"[00:00:01] Speaker 1: synthetic line\n"
)
HEADED: Final = (
    b"# Synthetic\n\n### Transcript\n\n[00:01] Name: synthetic\n\n[00:09] Other: reply\n"
)
BARE: Final = b"[00:00:01] Speaker 1: synthetic bare line\n"


def _meeting(
    meeting_id: str,
    title: str,
    start: datetime,
    *,
    series: str | None = None,
    series_title: str | None = None,
) -> MeetingMatchCandidate:
    return MeetingMatchCandidate(
        meeting_id=meeting_id,
        title=title,
        start_at=start,
        status="scheduled",
        meeting_series_id=series,
        series_title=series_title,
    )


def _state(records: object, **extra: object) -> bytes:
    return json.dumps({"schema_version": 1, "records": records, **extra}).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- normalization


@pytest.mark.parametrize(
    ("raw", "on", "expected"),
    [
        ("Weekly  OAC Meeting", None, "weekly oac meeting"),
        ("12-03 OAC Meeting: Weekly", date(2026, 12, 3), "oac meeting weekly"),
        ("12/3 OAC", date(2026, 12, 3), "oac"),
        # Not the folder's date: the prefix is part of the title.
        ("12-04 OAC", date(2026, 12, 3), "12 04 oac"),
        (
            "Preconstruction Review: TBR | Bid_Leveling",
            None,
            "preconstruction review tbr bid leveling",
        ),
        ("\uff34\uff22\uff32  R\u00e9sum\u00e9", None, "tbr r\u00e9sum\u00e9"),
        ("   ", None, ""),
    ],
)
def test_normalize_title(raw: str, on: date | None, expected: str) -> None:
    assert normalize_title(raw, on) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("20261203-Weekly OAC", (date(2026, 12, 3), "Weekly OAC")),
        ("20261303-Bad month", None),
        ("2026123-Short", None),
        ("20261203-", None),
        ("20261203Weekly", None),
    ],
)
def test_folder_date_title(name: str, expected: tuple[date, str] | None) -> None:
    assert folder_date_title(name) == expected


# ---------------------------------------------------------------------- matcher

DAY: Final = date(2026, 12, 3)
MORNING: Final = datetime(2026, 12, 3, 14, tzinfo=UTC)  # 09:00 New York


def test_exactly_one_title_match_is_proposed() -> None:
    meetings = [_meeting(M1, "Weekly OAC", MORNING), _meeting(M2, "Other", MORNING)]
    result = match_folder(DAY, "12-03 weekly oac", meetings)
    assert (result.status, result.meeting_id, result.basis) == (
        BackfillStatus.PROPOSED,
        M1,
        "date_title",
    )


def test_two_title_matches_are_ambiguous_and_never_bound() -> None:
    meetings = [_meeting(M1, "Weekly OAC", MORNING), _meeting(M2, "Weekly  OAC", MORNING)]
    result = match_folder(DAY, "Weekly OAC", meetings)
    assert result.status is BackfillStatus.AMBIGUOUS
    assert result.meeting_id is None
    assert {m.meeting_id for m in result.candidates} == {M1, M2}


def test_no_match_is_unmatched_with_the_days_meetings_as_candidates() -> None:
    meetings = [
        _meeting(M1, "Something else", MORNING),
        _meeting(M2, "Weekly OAC", datetime(2026, 12, 4, 14, tzinfo=UTC)),
    ]
    result = match_folder(DAY, "Weekly OAC", meetings)
    assert result.status is BackfillStatus.UNMATCHED
    assert result.meeting_id is None
    assert [m.meeting_id for m in result.candidates] == [M1]


def test_the_date_is_new_york_local() -> None:
    # 2026-12-04 03:00 UTC is 2026-12-03 22:00 in New York.
    late = datetime(2026, 12, 4, 3, tzinfo=UTC)
    assert match_folder(DAY, "Late call", [_meeting(M1, "Late call", late)]).meeting_id == M1
    assert (
        match_folder(date(2026, 12, 4), "Late call", [_meeting(M1, "Late call", late)]).status
        is BackfillStatus.UNMATCHED
    )


def test_a_series_title_matches_a_meeting_in_that_series() -> None:
    meetings = [_meeting(M1, "Instance title", MORNING, series=S1, series_title="TBR Weekly")]
    assert match_folder(DAY, "tbr weekly", meetings).meeting_id == M1
    # Without a series the series title is not consulted.
    loose = [_meeting(M1, "Instance title", MORNING, series_title="TBR Weekly")]
    assert match_folder(DAY, "tbr weekly", loose).status is BackfillStatus.UNMATCHED


def test_a_series_hint_binds_the_one_meeting_of_that_series_on_that_date() -> None:
    meetings = [
        _meeting(M1, "Unrelated title", MORNING, series=S1),
        _meeting(M2, "Folder title", MORNING),
    ]
    result = match_folder(DAY, "Folder title", meetings, series_ids=frozenset({S1}))
    assert (result.status, result.meeting_id, result.basis) == (
        BackfillStatus.PROPOSED,
        M1,
        "series_date",
    )
    two = [*meetings, _meeting(M3, "Other", MORNING, series=S1)]
    assert (
        match_folder(DAY, "Folder title", two, series_ids=frozenset({S1})).status
        is BackfillStatus.UNMATCHED
    )


# ------------------------------------------------------------------- state.json


def test_state_parses_records_as_a_list_and_as_an_object() -> None:
    record = {"status": "COMMITTED", "path": "My PA/Meetings/20261203-A/transcript.md"}
    listed = parse_plaud_state(_state([{**record, "meeting_id": M1}]))
    keyed = parse_plaud_state(_state({"f_key": {**record, "meeting_id": M1}}))
    assert listed.committed_meeting_records()[0].folder == "20261203-A"
    assert listed.committed_meeting_records()[0].file_name == "transcript.md"
    recording = keyed.committed_meeting_records()[0].recording
    assert recording is not None
    assert recording.source_recording_id == "f_key"
    series = parse_plaud_state(_state([{**record, "series_id": S1}]))
    assert series.committed_series_records()[0].series_id == S1
    assert series.committed_meeting_records() == ()


@pytest.mark.parametrize(
    "data",
    [
        _state([], schema_version=2),
        json.dumps({"records": []}).encode(),
        json.dumps({"schema_version": True, "records": []}).encode(),
        json.dumps({"schema_version": "1", "records": []}).encode(),
        json.dumps({"schema_version": 1}).encode(),
        json.dumps({"schema_version": 1, "records": "x"}).encode(),
        json.dumps([1, 2]).encode(),
        b'{"schema_version": 1, "schema_version": 1, "records": []}',
        b'{"schema_version": 1, "records": [NaN]}',
        b"\xff\xfe garbled",
        b"{not json",
        b"[" * 100_000,
        b" " * (MAX_STATE_BYTES + 1),
    ],
    ids=[
        "schema-2",
        "schema-absent",
        "schema-bool",
        "schema-string",
        "records-absent",
        "records-string",
        "top-level-list",
        "duplicate-key",
        "nan",
        "not-utf8",
        "not-json",
        "deep-nesting",
        "oversize",
    ],
)
def test_an_unreadable_state_fails_closed(data: bytes) -> None:
    with pytest.raises(PlaudStateError) as raised:
        parse_plaud_state(data)
    # The message names the rule, never a value from the file.
    assert "garbled" not in str(raised.value)


def test_malformed_records_are_skipped_by_index_and_never_repaired() -> None:
    good = {"status": "COMMITTED", "path": "My PA/Meetings/20261203-A", "meeting_id": M1}
    state = parse_plaud_state(
        _state(
            [
                good,
                "not an object",
                {"path": "My PA/Meetings/x"},
                {"status": "COMMITTED", "path": "/etc/passwd", "meeting_id": M1},
                {"status": "COMMITTED", "path": "My PA/Meetings/../escape", "meeting_id": M1},
                {"status": "COMMITTED", "path": "My PA/Meetings/a/b/c", "meeting_id": M1},
                {"status": "COMMITTED", "path": "My PA/Meetings/A", "meeting_id": "mtg_bad"},
                {"status": "COMMITTED", "path": "My PA/Meetings/A", "series_id": 5},
                {"status": "COMMITTED", "path": "My PA/Meetings/A\x00b", "meeting_id": M1},
            ]
        )
    )
    assert [r.index for r in state.records] == [0]
    assert [item["issue"] for item in state.skipped] == [
        "not_an_object",
        "status",
        "path_outside_meetings",
        "path_outside_meetings",
        "path_outside_meetings",
        "meeting_id",
        "series_id",
        "path_outside_meetings",
    ]


def test_an_invalid_recording_in_state_is_dropped_not_guessed() -> None:
    state = parse_plaud_state(
        _state(
            [
                {
                    "status": "COMMITTED",
                    "path": "My PA/Meetings/20261203-A",
                    "meeting_id": M1,
                    "started_at": "yesterday",
                }
            ]
        )
    )
    assert state.records[0].recording is None


# ------------------------------------------------------------------------- plan


def test_the_lowercase_duplicates_collapse_onto_their_twin() -> None:
    folders = [
        FolderScan("20261119-TBRR RFI & Submittal Review", "transcript.md", BARE),
        FolderScan("20261119-tbrr rfi & submittal review", "transcript.txt", BARE),
    ]
    meetings = [_meeting(M1, "TBRR RFI & Submittal Review", datetime(2026, 11, 19, 15, tzinfo=UTC))]
    plan = plan_backfill(folders, meetings)
    first, second = plan.entries
    assert (first.status, first.meeting_id) == (BackfillStatus.PROPOSED, M1)
    assert second.status == BackfillStatus.DUPLICATE_OF
    assert second.duplicate_of == first.path
    assert second.meeting_id is None


def test_a_state_bound_folder_is_canonical_over_a_name_ordered_twin() -> None:
    folders = [
        FolderScan("20261119-a", "transcript.md", BARE),
        FolderScan("20261119-b", "transcript.md", BARE),
    ]
    state = parse_plaud_state(
        _state([{"status": "COMMITTED", "path": "My PA/Meetings/20261119-b", "meeting_id": M1}])
    )
    meetings = [_meeting(M1, "x", datetime(2026, 11, 19, 15, tzinfo=UTC))]
    plan = plan_backfill(folders, meetings, state=state)
    by_path = {e.path: e for e in plan.entries}
    assert by_path["20261119-a"].duplicate_of == "20261119-b"
    assert by_path["20261119-b"].binding_source is not None
    assert by_path["20261119-b"].binding_source.value == "plaud_state"
    assert by_path["20261119-b"].status == BackfillStatus.PROPOSED


def test_identical_bytes_committed_to_different_meetings_are_ambiguous_not_collapsed() -> None:
    folders = [
        FolderScan("20261119-a", "transcript.md", BARE),
        FolderScan("20261119-b", "transcript.md", BARE),
        FolderScan("20261119-c", "transcript.txt", BARE),
        FolderScan("20261120-x", "transcript.md", HEADED),
        FolderScan("20261120-y", "transcript.md", HEADED),
    ]
    state = parse_plaud_state(
        _state(
            [
                {"status": "COMMITTED", "path": "My PA/Meetings/20261119-a", "meeting_id": M1},
                {"status": "COMMITTED", "path": "My PA/Meetings/20261119-b", "meeting_id": M2},
                {"status": "COMMITTED", "path": "My PA/Meetings/20261120-x", "meeting_id": M3},
                {"status": "COMMITTED", "path": "My PA/Meetings/20261120-y", "meeting_id": M3},
            ]
        )
    )
    meetings = [
        _meeting(M1, "x", datetime(2026, 11, 19, 15, tzinfo=UTC)),
        _meeting(M2, "y", datetime(2026, 11, 19, 16, tzinfo=UTC)),
        _meeting(M3, "z", datetime(2026, 11, 20, 15, tzinfo=UTC)),
    ]
    plan = plan_backfill(folders, meetings, state=state)
    by_path = {e.path: e for e in plan.entries}
    for path in ("20261119-a", "20261119-b", "20261119-c"):
        entry = by_path[path]
        assert entry.status == BackfillStatus.AMBIGUOUS
        assert (entry.meeting_id, entry.duplicate_of) == (None, None)
        assert [c.meeting_id for c in entry.candidates] == [M1, M2]
    # One Meeting named by both: still collapses onto the canonical folder.
    assert by_path["20261120-x"].status == BackfillStatus.PROPOSED
    assert by_path["20261120-x"].meeting_id == M3
    assert by_path["20261120-y"].status == BackfillStatus.DUPLICATE_OF
    assert by_path["20261120-y"].duplicate_of == "20261120-x"


def test_text_holding_nul_is_an_encoding_error() -> None:
    plan = plan_backfill([FolderScan("20261203-Nul", "transcript.md", BARE + b"\x00\n")], [])
    (entry,) = plan.entries
    assert str(entry.status) == "error:encoding"
    assert entry.meeting_id is None


def test_state_bindings_are_proposed_missing_or_ambiguous() -> None:
    folders = [
        FolderScan("20261203-Bound", "transcript.md", V1),
        FolderScan("20261203-Gone", "transcript.md", HEADED),
        FolderScan("20261203-Twice", "transcript.md", BARE),
    ]
    missing = "mtg_" + "e" * 26
    records = [
        {"status": "COMMITTED", "path": "My PA/Meetings/20261203-Bound", "meeting_id": M1},
        {"status": "COMMITTED", "path": "My PA/Meetings/20261203-Gone", "meeting_id": missing},
        {"status": "COMMITTED", "path": "My PA/Meetings/20261203-Twice", "meeting_id": M1},
        {"status": "COMMITTED", "path": "My PA/Meetings/20261203-Twice", "meeting_id": M2},
        {"status": "COMMITTED", "path": "My PA/Meetings/20261203-Absent", "meeting_id": M3},
        {"status": "PENDING", "path": "My PA/Meetings/20261203-Gone", "meeting_id": M2},
    ]
    meetings = [_meeting(M1, "A", MORNING), _meeting(M2, "B", MORNING)]
    plan = plan_backfill(folders, meetings, state=parse_plaud_state(_state(records)))
    by_path = {e.path: e for e in plan.entries}
    assert by_path["20261203-Bound"].status == BackfillStatus.PROPOSED
    assert by_path["20261203-Gone"].status == BackfillStatus.MEETING_MISSING
    assert by_path["20261203-Twice"].status == BackfillStatus.AMBIGUOUS
    assert by_path["20261203-Twice"].meeting_id is None
    assert [dict(item) for item in plan.state_without_folder] == [
        {"index": 4, "folder": "20261203-Absent", "meeting_id": M3}
    ]


def test_file_errors_and_format_errors_are_reported_not_attached() -> None:
    folders = [
        FolderScan("20261203-None", error="no_transcript"),
        FolderScan("20261203-Link", error="unsupported_entry"),
        FolderScan("20261203-Prose", "transcript.md", b"just prose, no stamps\n"),
        FolderScan("20261203-Binary", "transcript.md", b"\xff\xfe\x00"),
        FolderScan("Not a dated folder", "transcript.md", BARE + b"[00:00:02] x: y\n"),
    ]
    plan = plan_backfill(folders, [])
    assert [str(e.status) for e in plan.entries] == [
        "error:encoding",
        "error:unsupported_entry",
        "error:no_transcript",
        "format_error",
        "error:folder_name",
    ]
    assert all(e.meeting_id is None for e in plan.entries)


def test_recording_fields_come_from_state_then_front_matter_then_minimal() -> None:
    folders = [
        FolderScan("20261203-A", "transcript.md", V1),
        FolderScan("20261203-B", "transcript.md", V1.replace(b"line", b"line b")),
        FolderScan("20261203-C", "transcript.md", HEADED),
    ]
    state = parse_plaud_state(
        _state(
            [
                {
                    "status": "COMMITTED",
                    "path": "My PA/Meetings/20261203-A/transcript.md",
                    "meeting_id": M1,
                    "recording_id": "f_state",
                    "source_version": 9,
                    "duration_ms": 1000,
                    "language": "en-US",
                }
            ]
        )
    )
    meetings = [_meeting(M1, "A", MORNING), _meeting(M2, "B", MORNING), _meeting(M3, "C", MORNING)]
    plan = plan_backfill(folders, meetings, state=state)
    origins = {e.path: (e.recording_origin, e.recording) for e in plan.entries}
    origin, recording = origins["20261203-A"]
    assert origin == "plaud_state"
    assert recording is not None
    assert (recording.source, recording.source_recording_id, recording.source_version) == (
        "plaud",
        "f_state",
        9,
    )
    origin, recording = origins["20261203-B"]
    assert origin == "front_matter"
    assert recording is not None
    assert (recording.source_recording_id, recording.duration_ms) == ("f_synthetic", 60000)
    assert recording.started_at == datetime(2026, 12, 3, 14, 0, 12, tzinfo=UTC)
    origin, recording = origins["20261203-C"]
    assert origin == "minimal"
    assert recording is not None
    assert recording.source == "backfill"
    assert recording.source_recording_id is None


def test_the_attach_payload_declares_the_detected_format_and_relative_path() -> None:
    plan = plan_backfill(
        [FolderScan("20261203-A", "transcript.txt", HEADED)], [_meeting(M1, "A", MORNING)]
    )
    (entry,) = plan.entries
    payload = attach_payload(entry)
    assert payload == {
        "meeting_id": M1,
        "workspace_path": "20261203-A/transcript.txt",
        "sha256": _sha(HEADED),
        "size_bytes": len(HEADED),
        "format": "legacy_headed",
        "recording": {"source": "backfill"},
    }


def test_apply_attaches_only_proposed_entries_and_records_each_answer() -> None:
    folders = [
        FolderScan("20261203-A", "transcript.md", BARE),
        FolderScan("20261203-B", "transcript.md", HEADED),
        FolderScan("20261203-Nobody", "transcript.md", V1),
    ]
    meetings = [_meeting(M1, "A", MORNING), _meeting(M2, "B", MORNING)]
    seen: list[Mapping[str, object]] = []

    def attach(payload: Mapping[str, object]) -> AttachOutcome:
        seen.append(payload)
        if payload["meeting_id"] == M1:
            return AttachOutcome("applied", transcript_id="mtr_x", version_number=1)
        return AttachOutcome("error:conflict", details=("hash_mismatch",))

    applied = apply_plan(plan_backfill(folders, meetings), attach)
    assert [p["meeting_id"] for p in seen] == [M1, M2]
    assert [str(e.status) for e in applied.entries] == ["applied", "error:conflict", "unmatched"]
    assert applied.entries[0].result == {"transcript_id": "mtr_x", "version_number": 1}
    assert applied.entries[1].result == {"details": ["hash_mismatch"]}
    with pytest.raises(ValueError, match="proposed"):
        attach_payload(applied.entries[2])


def test_the_report_is_deterministic_and_carries_no_transcript_text() -> None:
    secret = b"[00:00:01] Speaker 1: SYNTHETIC-SECRET-UTTERANCE\n"
    folders = [
        FolderScan("20261203-B", "transcript.md", secret),
        FolderScan("20261203-A", "transcript.md", V1),
        FolderScan("20261203-a", "transcript.txt", V1),
    ]
    meetings = [_meeting(M1, "A", MORNING)]
    at = datetime(2026, 12, 4, tzinfo=UTC)

    def render(order: list[FolderScan]) -> str:
        document = report_document(
            plan_backfill(order, meetings, ignored=["_Plaud Sync"]),
            mode="dry_run",
            generated_at=at,
            meetings_dir="/synthetic",
            target={"meetings_dir_matches_workspace": None},
        )
        return json.dumps(document, sort_keys=True)

    rendered = render(folders)
    assert rendered == render(list(reversed(folders)))
    assert "SYNTHETIC-SECRET-UTTERANCE" not in rendered
    assert "synthetic line" not in rendered
    document: dict[str, Any] = json.loads(rendered)
    assert set(document) == {
        "report_version",
        "mode",
        "generated_at",
        "meetings_dir",
        "folder_timezone",
        "target",
        "state",
        "folders",
        "ignored_entries",
        "totals",
    }
    assert [f["path"] for f in document["folders"]] == ["20261203-A", "20261203-B", "20261203-a"]
    assert set(document["folders"][0]) == {
        "path",
        "file",
        "sha256",
        "size_bytes",
        "format",
        "utterance_count",
        "binding_source",
        "match_basis",
        "meeting_id",
        "status",
        "duplicate_of",
        "candidates",
        "recording_origin",
        "recording",
        "result",
    }
    assert document["totals"] == {
        "folders": 3,
        "duplicates_collapsed": 1,
        "by_status": {"duplicate_of": 1, "proposed": 1, "unmatched": 1},
    }
    assert document["ignored_entries"] == ["_Plaud Sync"]


# ------------------------------------------------------------------------ scan


def test_the_scan_prefers_md_skips_links_and_ignores_private_entries(tmp_path: Path) -> None:
    root = tmp_path / "Meetings"
    (root / "20261203-Both").mkdir(parents=True)
    (root / "20261203-Both" / "transcript.md").write_bytes(BARE)
    (root / "20261203-Both" / "transcript.txt").write_bytes(HEADED)
    (root / "20261203-Txt").mkdir()
    (root / "20261203-Txt" / "transcript.txt").write_bytes(HEADED)
    (root / "20261203-Empty").mkdir()
    (root / "20261203-Empty" / "summary.md").write_bytes(b"summary")
    (root / "20261203-FileLink").mkdir()
    (root / "20261203-FileLink" / "transcript.md").symlink_to(
        root / "20261203-Both" / "transcript.md"
    )
    (root / "20261203-Hard").mkdir()
    (tmp_path / "outside.md").write_bytes(BARE)
    os.link(tmp_path / "outside.md", root / "20261203-Hard" / "transcript.md")
    (root / "20261203-DirLink").symlink_to(root / "20261203-Both")
    (root / "_Plaud Sync").mkdir()
    (root / ".DS_Store").write_bytes(b"")
    (root / "loose.md").write_bytes(b"")

    folders, ignored = scan_meetings_dir(root)
    found = {f.name: (f.file_name, f.error, f.data) for f in folders}
    assert found["20261203-Both"] == ("transcript.md", None, BARE)
    assert found["20261203-Txt"][:2] == ("transcript.txt", None)
    assert found["20261203-Empty"] == (None, "no_transcript", None)
    assert found["20261203-FileLink"] == ("transcript.md", "unsupported_entry", None)
    # A hard link may name bytes outside the folder: refused, as the store refuses it.
    assert found["20261203-Hard"] == ("transcript.md", "unsupported_entry", None)
    assert found["20261203-DirLink"] == (None, "unsupported_entry", None)
    assert ignored == [".DS_Store", "_Plaud Sync", "loose.md"]
