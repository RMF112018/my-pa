"""FFX: the scheduled transcript publication retry, without a database.

The pass over a real contained store on a synthetic `tmp_path` workspace, with
fake Meetings, a fake "already attached" read, a fake files-history read and a
fake attach. Adverse cases first: a partial file with and without a marker, a
digest mismatch, an invalid marker, the quiet period, an ambiguous folder, a
duplicate digest, an attach refusal and its backoff. Then the bounds, the
content-free report, the worker step and the switch. Every folder name, title,
identifier and transcript is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application import meeting_transcript_retry as retry_module
from my_pa.application.meeting_transcript_backfill import AttachOutcome
from my_pa.application.meeting_transcript_retry import (
    COMPLETION_MARKER,
    MAX_LISTED_ENTRIES,
    RetryReport,
    TranscriptRetrySettings,
    TranscriptRetrySweep,
    parse_completion_marker,
)
from my_pa.bootstrap.meeting_transcript_retry import TRANSCRIPT_RETRY_LOCK_KEY
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.bootstrap.standup_snapshots import STANDUP_SNAPSHOTS_LOCK_KEY
from my_pa.contracts.ports import MeetingMatchCandidate
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

PREFIX: Final = "My PA/Meetings"
M1: Final = "mtg_" + "a" * 26
M2: Final = "mtg_" + "b" * 26
NOW: Final = datetime(2026, 12, 10, 17, 0, tzinfo=UTC)
DAY: Final = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)  # 10:00 in America/New_York
FOLDER: Final = "20261209-Synthetic Weekly"
BODY: Final = b"[00:00:01] Speaker 1: synthetic line one\n[00:00:09] Speaker 2: synthetic two\n"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"


def _meeting(meeting_id: str, title: str, start: datetime = DAY) -> MeetingMatchCandidate:
    return MeetingMatchCandidate(
        meeting_id=meeting_id,
        title=title,
        start_at=start,
        status="scheduled",
        meeting_series_id=None,
        series_title=None,
    )


def _marker(data: bytes, **override: object) -> bytes:
    return json.dumps(
        {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), **override}
    ).encode()


class _World:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.store = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
        self.now = NOW
        self.meetings: list[MeetingMatchCandidate] = [_meeting(M1, "Synthetic Weekly")]
        self.already: set[tuple[str, str]] = set()
        self.history: set[str] = set()
        self.attached: list[Mapping[str, object]] = []
        self.outcome = AttachOutcome("applied", transcript_id="mtr_synthetic", version_number=1)
        # The binding-rule tests below use marker-less files: they run with the
        # transition opt-in on. The default (off) is covered on its own.
        self.settings = TranscriptRetrySettings(prefix=PREFIX, markerless=True)
        self.sweep = self.build()

    def build(self) -> TranscriptRetrySweep:
        def attach(payload: Mapping[str, object]) -> AttachOutcome:
            self.attached.append(payload)
            return self.outcome

        return TranscriptRetrySweep(
            store=self.store,
            settings=self.settings,
            meetings=lambda: self.meetings,
            attached=lambda meeting_id, sha256: (meeting_id, sha256) in self.already,
            product_history=lambda path: path in self.history,
            attach=attach,
            clock=lambda: self.now,
        )

    def put(self, folder: str, name: str, data: bytes, *, age: timedelta) -> Path:
        path = self.root / PREFIX / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        moment = (self.now - age).timestamp()
        os.utime(path, (moment, moment))
        return path

    def run(self) -> dict[str, int]:
        report = self.sweep.run()
        assert isinstance(report, RetryReport)
        return dict(report.counts)


@pytest.fixture
def world(tmp_path: Path) -> _World:
    root = tmp_path / "workspace"
    (root / PREFIX).mkdir(parents=True)
    return _World(root)


OLD: Final = timedelta(hours=2)
FRESH: Final = timedelta(minutes=5)


# ---- the completion gate (adverse first) -------------------------------------------------


def test_a_chunk_built_file_without_a_marker_is_never_attached(world: _World) -> None:
    world.put(FOLDER, "transcript.md", BODY, age=timedelta(days=1))
    world.history.add(f"{PREFIX}/{FOLDER}/transcript.md")  # it was appended to
    counts = world.run()
    assert counts["awaiting_marker"] == 1 and world.attached == []
    assert world.run()["incomplete_unchanged"] == 1 and world.attached == []


def test_a_marker_whose_digest_differs_is_skipped_and_never_attached(world: _World) -> None:
    partial = BODY[:-1] + b"X"  # same length, other bytes: read, hashed, refused
    world.put(FOLDER, "transcript.md", partial, age=OLD)
    world.put(FOLDER, COMPLETION_MARKER, _marker(BODY), age=OLD)
    counts = world.run()
    assert counts["marker_mismatch"] == 1 and counts["read_incomplete"] == 1
    assert world.attached == []
    assert world.run()["incomplete_unchanged"] == 1


def test_a_marker_whose_size_differs_is_skipped_without_reading(world: _World) -> None:
    world.put(FOLDER, "transcript.md", BODY[:20], age=OLD)
    world.put(FOLDER, COMPLETION_MARKER, _marker(BODY), age=OLD)
    counts = world.run()
    assert counts["marker_mismatch"] == 1 and "read_incomplete" not in counts
    assert world.attached == []


def test_an_invalid_marker_is_skipped(world: _World) -> None:
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.put(FOLDER, COMPLETION_MARKER, b'{"sha256": "nope", "bytes": 3}', age=OLD)
    assert world.run()["marker_invalid"] == 1 and world.attached == []


def test_a_marker_first_build_stalled_after_its_first_chunk_is_never_attached(
    world: _World,
) -> None:
    # FFX R1 B1: the create leaves no files history, so only the marker guards it.
    world.put(FOLDER, COMPLETION_MARKER, _marker(BODY), age=timedelta(days=1))
    world.put(FOLDER, "transcript.md", BODY[:30], age=timedelta(days=1))  # chunk 0 only
    assert world.run()["marker_mismatch"] == 1
    world.now = NOW + timedelta(days=3)  # long past any quiet period
    assert world.run()["incomplete_unchanged"] == 1
    assert world.attached == []


def test_by_default_a_created_only_file_is_never_attached(world: _World) -> None:
    # The default closes the hole: no marker, no history, old -- still waits.
    world.settings = TranscriptRetrySettings(prefix=PREFIX)
    world.sweep = world.build()
    world.put(FOLDER, "transcript.md", BODY[:30], age=timedelta(days=1))
    assert world.run()["awaiting_marker"] == 1
    world.now = NOW + timedelta(days=3)
    assert world.run()["incomplete_unchanged"] == 1 and world.attached == []


def test_a_marker_first_build_attaches_only_once_complete(world: _World) -> None:
    world.put(FOLDER, COMPLETION_MARKER, _marker(BODY), age=OLD)  # marker first
    world.put(FOLDER, "transcript.md", BODY[:30], age=FRESH)  # chunk 0
    world.history.add(f"{PREFIX}/{FOLDER}/transcript.md")  # appends follow
    assert world.run()["marker_mismatch"] == 1
    world.put(FOLDER, "transcript.md", BODY[:50], age=FRESH)  # chunk 1
    assert world.run()["marker_mismatch"] == 1 and world.attached == []
    world.put(FOLDER, "transcript.md", BODY, age=FRESH)  # the last chunk lands
    counts = world.run()
    assert counts["applied"] == 1
    (payload,) = world.attached
    assert payload["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert payload["size_bytes"] == len(BODY)
    assert payload["workspace_path"] == f"{FOLDER}/transcript.md"
    assert payload["meeting_id"] == M1


def test_by_default_a_marker_less_single_shot_file_waits_for_its_marker(
    world: _World,
) -> None:
    # Owner decision 2026-12-16: nothing is attached without its marker by default.
    assert TranscriptRetrySettings(prefix=PREFIX).markerless is False
    world.settings = TranscriptRetrySettings(prefix=PREFIX)
    world.sweep = world.build()
    world.put(FOLDER, "transcript.md", BODY, age=timedelta(days=2))  # complete, quiet, no marker
    assert world.run()["awaiting_marker"] == 1
    world.now = NOW + timedelta(days=5)
    assert world.run()["incomplete_unchanged"] == 1 and world.attached == []
    world.put(FOLDER, COMPLETION_MARKER, _marker(BODY), age=OLD)  # the marker attaches it
    assert world.run()["applied"] == 1 and len(world.attached) == 1


def test_with_the_opt_in_on_a_legacy_file_waits_out_the_quiet_period(world: _World) -> None:
    assert world.settings.markerless is True
    path = world.put(FOLDER, "transcript.md", BODY, age=FRESH)
    assert world.run()["awaiting_quiet"] == 1 and world.attached == []
    del path
    world.now = NOW + timedelta(minutes=31)
    assert world.run()["applied"] == 1 and len(world.attached) == 1


# ---- binding rules (the backfill's own) ---------------------------------------------------


def test_an_ambiguous_folder_is_reported_never_bound_and_backs_off(world: _World) -> None:
    world.meetings.append(_meeting(M2, "Synthetic Weekly", DAY + timedelta(hours=3)))
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    assert world.run()["ambiguous"] == 1 and world.attached == []
    assert world.run()["backoff"] == 1
    world.now = NOW + timedelta(minutes=61)
    assert world.run()["ambiguous"] == 1
    world.now = NOW + timedelta(minutes=61 + 119)  # the second wait is two hours
    assert world.run()["backoff"] == 1
    assert world.attached == []


def test_an_unmatched_folder_is_never_bound(world: _World) -> None:
    world.put("20261209-Another Synthetic", "transcript.md", BODY, age=OLD)
    assert world.run()["unmatched"] == 1 and world.attached == []


def test_a_duplicate_digest_collapses_onto_one_folder(world: _World) -> None:
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.put("20261209-Synthetic Weekly copy", "transcript.txt", BODY, age=OLD)
    counts = world.run()
    assert counts["applied"] == 1 and counts["duplicate_of"] == 1
    assert len(world.attached) == 1


def test_a_duplicate_of_a_folder_settled_earlier_is_not_attached_again(world: _World) -> None:
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    assert world.run()["applied"] == 1
    world.meetings.append(_meeting(M2, "Synthetic Weekly Again", DAY))
    world.put("20261209-Synthetic Weekly Again", "transcript.md", BODY, age=OLD)
    counts = world.run()
    assert counts["duplicate_of"] == 1 and counts["settled"] == 1
    assert len(world.attached) == 1


def test_an_already_attached_digest_is_not_sent_to_the_attach(world: _World) -> None:
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.already.add((M1, hashlib.sha256(BODY).hexdigest()))
    assert world.run()["already_attached"] == 1 and world.attached == []
    assert world.run()["settled"] == 1


def test_an_attach_refusal_is_counted_by_code_and_backs_off(world: _World) -> None:
    world.outcome = AttachOutcome("error:conflict", details=("hash_mismatch",))
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    assert world.run()["error:conflict"] == 1
    assert world.run()["backoff"] == 1
    assert len(world.attached) == 1


def test_a_changed_file_is_retried_at_once_despite_its_backoff(world: _World) -> None:
    world.outcome = AttachOutcome("error:conflict")
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.run()
    world.outcome = AttachOutcome("applied")
    world.put(FOLDER, "transcript.md", BODY + b"[00:00:20] Speaker 1: more\n", age=OLD)
    assert world.run()["applied"] == 1


def test_a_committed_state_record_binds_its_folder(world: _World) -> None:
    folder = "20261209-Renamed By Client"
    world.put(folder, "transcript.md", BODY, age=OLD)
    state = {
        "schema_version": 1,
        "records": [{"status": "COMMITTED", "path": f"My PA/Meetings/{folder}", "meeting_id": M1}],
    }
    world.put("_Plaud Sync", "state.json", json.dumps(state).encode(), age=OLD)
    assert world.run()["applied"] == 1
    assert world.attached[0]["meeting_id"] == M1


def test_an_unreadable_state_file_is_counted_and_the_matcher_still_runs(world: _World) -> None:
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.put("_Plaud Sync", "state.json", b"{not json", age=OLD)
    counts = world.run()
    assert counts["state_invalid"] == 1 and counts["applied"] == 1


# ---- bounds and the report ------------------------------------------------------------------


def test_only_the_look_back_window_is_considered(world: _World) -> None:
    world.put("20261120-Synthetic Weekly", "transcript.md", BODY, age=OLD)
    world.put("notes", "transcript.md", BODY, age=OLD)  # undated
    counts = world.run()
    assert counts.get("folders_in_window", 0) == 0 and world.attached == []


def test_one_pass_reads_at_most_max_folders(world: _World) -> None:
    world.settings = TranscriptRetrySettings(prefix=PREFIX, max_folders=2, markerless=True)
    world.sweep = world.build()
    for day in range(5, 10):
        world.put(f"202612{day:02d}-Synthetic {day}", "transcript.md", BODY + bytes([day]), age=OLD)
    counts = world.run()
    assert counts["read"] == 2 and counts["budget_reached"] == 1
    assert counts["folders_in_window"] == 5


def test_old_folders_past_the_listing_bound_never_crowd_out_the_window(world: _World) -> None:
    # FFX R1 B2: names sort by bytes, oldest dated first; listing starts at the window.
    for index in range(MAX_LISTED_ENTRIES + 100):
        (world.root / PREFIX / f"2025{1 + index % 12:02d}{1 + index % 28:02d}-Old {index}").mkdir()
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    counts = world.run()
    assert counts["applied"] == 1 and counts["folders_in_window"] == 1
    assert "listing_truncated" not in counts


def test_one_pass_holds_at_most_max_pass_bytes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retry_module, "MAX_PASS_BYTES", 2 * len(BODY) + 10)
    for day in (5, 6, 7):
        world.put(f"202612{day:02d}-Synthetic {day}", "transcript.md", BODY + bytes([day]), age=OLD)
    counts = world.run()
    assert counts["read"] == 2 and counts["byte_budget_reached"] == 1


# ---- one folder's surprise (FFX R1 N2) ---------------------------------------------------


def test_an_attach_that_raises_is_one_folders_error_and_backs_off(world: _World) -> None:
    world.meetings.append(_meeting(M2, "Synthetic Other", DAY))
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.put("20261209-Synthetic Other", "transcript.md", BODY + b"o", age=OLD)
    sent: list[Mapping[str, object]] = []

    def attach(payload: Mapping[str, object]) -> AttachOutcome:
        sent.append(payload)
        if payload["meeting_id"] == M1:
            raise RuntimeError("synthetic driver failure")
        return AttachOutcome("applied")

    world.sweep = TranscriptRetrySweep(
        store=world.store,
        settings=world.settings,
        meetings=lambda: world.meetings,
        attached=lambda _m, _s: False,
        product_history=lambda _p: False,
        attach=attach,
        clock=lambda: world.now,
    )
    counts = world.run()
    assert counts["error:unexpected"] == 1 and counts["applied"] == 1
    assert world.run()["backoff"] == 1 and len(sent) == 2


def test_a_meetings_read_that_raises_backs_every_folder_off(world: _World) -> None:
    def broken() -> list[MeetingMatchCandidate]:
        raise RuntimeError("synthetic")

    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.sweep = TranscriptRetrySweep(
        store=world.store,
        settings=world.settings,
        meetings=broken,
        attached=lambda _m, _s: False,
        product_history=lambda _p: False,
        attach=lambda _p: AttachOutcome("applied"),
        clock=lambda: world.now,
    )
    assert world.run()["error:unexpected"] == 1
    assert world.run()["backoff"] == 1


def test_a_gate_that_raises_is_counted_and_backs_off(world: _World) -> None:
    def broken(_path: str) -> bool:
        raise RuntimeError("synthetic")

    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.put("20261208-Synthetic Weekly", "transcript.md", BODY + b"z", age=OLD)
    world.sweep = TranscriptRetrySweep(
        store=world.store,
        settings=world.settings,
        meetings=lambda: world.meetings,
        attached=lambda _m, _s: False,
        product_history=broken,
        attach=lambda _p: AttachOutcome("applied"),
        clock=lambda: world.now,
    )
    assert world.run()["error:unexpected"] == 2
    assert world.run()["backoff"] == 2


def test_a_missing_meetings_folder_is_one_count(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    world = _World(root)
    assert world.run() == {"meetings_folder_missing": 1}


def test_an_oversize_file_is_never_read(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry_module, "MAX_TRANSCRIPT_BYTES", 10)
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    assert world.run()["error:too_large"] == 1 and world.attached == []


def test_the_report_names_no_folder_title_or_text(world: _World) -> None:
    world.meetings.append(_meeting(M2, "Synthetic Weekly", DAY + timedelta(hours=1)))
    world.put(FOLDER, "transcript.md", BODY, age=OLD)
    world.put("20261208-Other Synthetic", "transcript.md", BODY + b"x", age=FRESH)
    rendered = json.dumps(world.run())
    for secret in ("Synthetic", "Weekly", "2026", "speaker", "mtg_"):
        assert secret.lower() not in rendered.lower()


@pytest.mark.parametrize(
    ("data", "parsed"),
    [
        (_marker(BODY), (hashlib.sha256(BODY).hexdigest(), len(BODY))),
        (_marker(BODY, client="synthetic"), (hashlib.sha256(BODY).hexdigest(), len(BODY))),
        (_marker(BODY, bytes=True), None),
        (_marker(BODY, bytes=-1), None),
        (_marker(BODY, sha256="A" * 64), None),
        (b'{"sha256": "' + b"a" * 64 + b'", "bytes": 1, "bytes": 2}', None),
        (b"[]", None),
        (b"\xff", None),
        (b" " * 5000, None),
    ],
)
def test_the_marker_shape(data: bytes, parsed: tuple[str, int] | None) -> None:
    assert parse_completion_marker(data) == parsed


# ---- the worker step and the switch ----------------------------------------------------------


class _Sweep:
    def __init__(self, outcome: RetryReport | Exception) -> None:
        self.outcome = outcome

    def run(self) -> RetryReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_the_step_has_its_own_lock_and_logs_one_counts_only_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    step = worker.transcript_retry_step(_Sweep(RetryReport({"read": 1, "applied": 1})), 1200)  # type: ignore[arg-type]
    assert (step.name, step.interval_seconds) == ("transcript_retry", 1200)
    assert step.lock_key == TRANSCRIPT_RETRY_LOCK_KEY != STANDUP_SNAPSHOTS_LOCK_KEY
    assert step.run_once() is True
    assert _lines(capsys) == [
        {"event": "transcript_retry.run", "counts": {"applied": 1, "read": 1}}
    ]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.transcript_retry_step(_Sweep(RuntimeError("a private folder name")), 900)  # type: ignore[arg-type]
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {"event": "transcript_retry.run", "counts": {"run_failed": 1}, "error": "RuntimeError"}
    ]


def test_the_switch_defaults_off_and_needs_the_transcripts_workspace() -> None:
    fields = Settings.model_fields
    assert fields["transcript_retry_enabled"].default is False
    assert fields["transcript_retry_lookback_days"].default == 14
    assert fields["transcript_retry_quiet_seconds"].default == 1800
    assert fields["transcript_retry_markerless_enabled"].default is False
    with pytest.raises((SettingsError, ValidationError)):
        Settings(database_url=DATABASE, transcript_retry_enabled=True)
    with pytest.raises((SettingsError, ValidationError)):
        Settings(database_url=DATABASE, transcript_retry_plaud_state="/abs/state.json")


def test_with_the_switch_off_the_plane_composes_no_retry_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    base = {
        "database_url": DATABASE,
        "files_workspace_root": str(tmp_path),
        "meeting_transcripts_workspace_id": "mcp",
    }
    monkeypatch.setattr(worker, "load_settings", lambda: Settings(**base))  # type: ignore[arg-type]
    assert worker._run_cycles(None) == 2  # type: ignore[arg-type]
    assert capsys.readouterr().out.strip() == "plane cycles disabled"

    class _BuiltError(Exception):
        pass

    def no_engine(*_args: object, **_kwargs: object) -> None:
        raise _BuiltError

    monkeypatch.setattr(
        worker,
        "load_settings",
        lambda: Settings(**base, transcript_retry_enabled=True),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(worker, "create_database_engine", no_engine)
    with pytest.raises(_BuiltError):  # the switch alone admits the plane
        worker._run_cycles(None)  # type: ignore[arg-type]


def test_with_another_switch_on_the_step_follows_its_own_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # FFX R1 N5: with the plane admitted by another switch, the retry step is
    # composed exactly when its own switch is on.
    import argparse

    from sqlalchemy import create_engine

    class _StepsError(Exception):
        def __init__(self, names: list[str]) -> None:
            super().__init__("captured")
            self.names = names

    def capture(_engine: object, *, steps: list[Any], **_kwargs: object) -> None:
        raise _StepsError([step.name for step in steps])

    def composed(*_args: object, **_kwargs: object) -> _Sweep:
        return _Sweep(RetryReport({}))

    monkeypatch.setattr(
        worker,
        "create_database_engine",
        lambda *_a, **_k: create_engine("postgresql+psycopg://synthetic@127.0.0.1:1/none"),
    )
    monkeypatch.setattr(worker, "run_scheduler_steps", capture)
    monkeypatch.setattr(worker, "transcript_retry_sweep", composed)
    args = argparse.Namespace(
        poll_seconds=worker.DEFAULT_POLL_SECONDS, once=True, max_iterations=None
    )
    base = {
        "database_url": DATABASE,
        "files_workspace_root": str(tmp_path),
        "meeting_transcripts_workspace_id": "mcp",
        "cycle_scheduler_enabled": True,
    }
    names: dict[bool, list[str]] = {}
    for switch in (False, True):
        monkeypatch.setattr(
            worker,
            "load_settings",
            lambda switch=switch: Settings(**base, transcript_retry_enabled=switch),  # type: ignore[arg-type]
        )
        with pytest.raises(_StepsError) as captured:
            worker._run_cycles(args)
        names[switch] = captured.value.names
    assert "transcript_retry" not in names[False] and names[False]
    assert set(names[True]) - set(names[False]) == {"transcript_retry"}
    assert len(names[True]) == len(names[False]) + 1
