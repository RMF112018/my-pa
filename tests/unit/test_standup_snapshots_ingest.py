"""WP-SUS-1: the standup snapshot ingest pass and its cycles-plane step.

The pass runs over a real files workspace store on a temporary directory and an
in-memory snapshot store; the database tests prove the SQL store. Every file here
is synthetic.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.standup_snapshots import (
    FOLDER_MATCH,
    TRANSCRIPT_FOLDER,
    IngestReport,
    StandupIngestSettings,
    StandupSnapshotIngest,
    StandupStoreError,
    diff_payload,
    snapshot_diff,
)
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.bootstrap.standup_snapshots import STANDUP_SNAPSHOTS_LOCK_KEY
from my_pa.contracts.ports import FileWorkspaceUnavailableError, MeetingMatchCandidate
from my_pa.domain.meeting.standup_list import (
    MAX_EXPORT_BYTES,
    NewSnapshot,
    SnapshotSummary,
    StandupItem,
)
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_standupunit0001"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"
NOW: Final = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
#: The default modification instant of a put file: settled (older than 120 s).
SETTLED: Final = NOW - timedelta(minutes=10)
PREFIX: Final = "My PA/Meetings"
HEADER: Final = "ItemKey,Title,Status,Latest Update\r\n"


def _export(*rows: str) -> bytes:
    return ("﻿" + HEADER + "".join(f"{row}\r\n" for row in rows)).encode()


@dataclass
class _Store:
    """An in-memory snapshot store with the SQL store's answers."""

    rows: dict[str, tuple[NewSnapshot, str]] = field(default_factory=dict)
    transcripts: dict[str, set[str]] = field(default_factory=dict)
    candidates: list[MeetingMatchCandidate] = field(default_factory=list)
    candidate_reads: int = 0
    record_calls: int = 0

    def has_digest(self, principal_id: str, sha256: str) -> bool:
        return sha256 in self.rows

    def transcript_meetings(self, principal_id: str, workspace_id: str, folder: str) -> set[str]:
        return set(self.transcripts.get(folder, set()))

    def match_candidates(self, principal_id: str) -> Sequence[MeetingMatchCandidate]:
        self.candidate_reads += 1
        return self.candidates

    def record(self, principal_id: str, snapshot: NewSnapshot) -> str | None:
        self.record_calls += 1
        if snapshot.sha256 in self.rows:
            return None
        snapshot_id = f"stls_synthetic{len(self.rows):06d}"
        self.rows[snapshot.sha256] = (snapshot, snapshot_id)
        return snapshot_id

    def snapshots(self, principal_id: str, list_name: str) -> list[SnapshotSummary]:
        found = [
            SnapshotSummary(
                snapshot_id=snapshot_id,
                list_name=snap.list_name,
                sha256=snap.sha256,
                meeting_id=snap.meeting_id,
                as_of_date=snap.as_of_date,
                exported_at=snap.exported_at,
                ingested_at=snap.ingested_at,
                row_count=len(snap.parsed.items),
                rows_rejected=snap.parsed.rows_rejected,
                parse_warnings=len(snap.parsed.warnings),
            )
            for snap, snapshot_id in self.rows.values()
            if snap.list_name == list_name
        ]
        return sorted(
            found, key=lambda s: (s.as_of_date, s.exported_at, s.snapshot_id), reverse=True
        )

    def items(self, principal_id: str, snapshot_id: str) -> tuple[StandupItem, ...]:
        for snap, held in self.rows.values():
            if held == snapshot_id:
                return snap.parsed.items
        return ()

    @property
    def written(self) -> list[NewSnapshot]:
        return [snap for snap, _id in self.rows.values()]


class _World:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / PREFIX).mkdir(parents=True)
        self.store = _Store()
        self.files = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)

    def put(self, folder: str, name: str, data: bytes, *, mtime: datetime = SETTLED) -> str:
        directory = self.root / PREFIX / folder
        directory.mkdir(exist_ok=True)
        path = directory / name
        path.write_bytes(data)
        stamp = mtime.timestamp()
        os.utime(path, (stamp, stamp))
        return f"{PREFIX}/{folder}"

    @contextmanager
    def session(self) -> Iterator[_Store]:
        yield self.store

    def ingest(self, **overrides: object) -> StandupSnapshotIngest:
        settings = StandupIngestSettings(
            workspace_id="mcp",
            prefix=PREFIX,
            **overrides,  # type: ignore[arg-type]
        )
        return StandupSnapshotIngest(
            stores=lambda workspace: self.files,
            sessions=self.session,
            settings=settings,
            clock=lambda: NOW,
        )


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(tmp_path / "workspace")


def test_a_new_export_becomes_one_snapshot_and_a_second_pass_is_idempotent(
    world: _World,
) -> None:
    folder = world.put(
        "20261204-TBR Standup",
        "tbr-standup-tracking-20261204.csv",
        _export("K-1,Order the trailer,Open,12/04: ordered", "K-2,Fence,Closed,"),
    )
    world.put("20261204-TBR Standup", "transcript.md", b"[00:01] Someone: hello\n")
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["ingested"] == 1 and report.counts["items"] == 2
    assert report.counts["files_seen"] == 1  # the transcript is not an export
    (snapshot,) = world.store.written
    assert snapshot.list_name == "tbr-standup-tracking"
    assert snapshot.as_of_date == date(2026, 12, 4)
    assert snapshot.path == f"{folder}/tbr-standup-tracking-20261204.csv"
    assert snapshot.exported_at == SETTLED and snapshot.ingested_at == NOW
    assert snapshot.workspace_id == "mcp"
    again = world.ingest().run(PRINCIPAL)
    assert again.counts["known"] == 1 and again.counts["ingested"] == 0
    assert len(world.store.written) == 1
    # A held digest is skipped before the file is read or a write is tried.
    assert world.store.record_calls == 1


def test_the_same_bytes_in_another_folder_are_the_same_snapshot(world: _World) -> None:
    data = _export("K-1,Order the trailer,Open,")
    world.put("20261204-TBR Standup", "tbr-standup-tracking-20261204.csv", data)
    world.put("20261205-TBR Standup", "tbr-standup-tracking-20261204.csv", data)
    report = world.ingest().run(PRINCIPAL)
    assert (report.counts["ingested"], report.counts["known"]) == (1, 1)


def test_the_meeting_is_the_folders_current_transcript_first(world: _World) -> None:
    folder = world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))
    world.store.transcripts[folder] = {"mtg_transcriptlinked1"}
    world.store.candidates = [_candidate("mtg_titlematched00001")]
    world.ingest().run(PRINCIPAL)
    (snapshot,) = world.store.written
    assert (snapshot.meeting_id, snapshot.meeting_link) == (
        "mtg_transcriptlinked1",
        TRANSCRIPT_FOLDER,
    )
    assert world.store.candidate_reads == 0
    # No file date: the folder's date is the as-of date.
    assert snapshot.as_of_date == date(2026, 12, 4)


def _candidate(meeting_id: str, title: str = "TBR Standup") -> MeetingMatchCandidate:
    return MeetingMatchCandidate(
        meeting_id=meeting_id,
        title=title,
        start_at=datetime(2026, 12, 4, 13, 0, tzinfo=UTC),
        status="scheduled",
    )


def test_else_the_folder_matcher_and_never_a_guess(world: _World) -> None:
    world.put("20261204-TBR Standup", "standup-tracking-a.csv", _export("K-1,A,Open,"))
    world.put("20261204-TBR Standup", "standup-tracking-b.csv", _export("K-1,B,Open,"))
    world.store.candidates = [_candidate("mtg_titlematched00001")]
    world.ingest().run(PRINCIPAL)
    assert {(s.meeting_id, s.meeting_link) for s in world.store.written} == {
        ("mtg_titlematched00001", FOLDER_MATCH)
    }
    assert world.store.candidate_reads == 1  # read once per pass


def test_two_transcript_meetings_or_two_title_matches_link_nothing(world: _World) -> None:
    folder = world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))
    world.store.transcripts[folder] = {"mtg_transcriptlinked1", "mtg_transcriptlinked2"}
    world.put("20261205-TBR Standup", "standup-tracking.csv", _export("K-1,B,Open,"))
    world.store.candidates = [
        _candidate("mtg_titlematched00001").__class__(
            meeting_id=f"mtg_titlematched0000{n}",
            title="TBR Standup",
            start_at=datetime(2026, 12, 5, 13, 0, tzinfo=UTC),
            status="scheduled",
        )
        for n in (1, 2)
    ]
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["meeting_unlinked"] == 2
    assert all(s.meeting_id is None and s.meeting_link is None for s in world.store.written)


def test_folders_outside_the_lookback_and_undated_folders_are_not_read(world: _World) -> None:
    world.put("20260901-TBR Standup", "standup-tracking.csv", _export("K-1,Old,Open,"))
    world.put("Unsorted", "standup-tracking.csv", _export("K-1,Undated,Open,"))
    world.put("20261201-TBR Standup", "standup-tracking.csv", _export("K-1,New,Open,"))
    report = world.ingest(lookback_days=45).run(PRINCIPAL)
    assert report.counts["ingested"] == 1 and report.counts["folders_undated"] == 1
    everything = world.ingest(lookback_days=0).run(PRINCIPAL)
    assert everything.counts["ingested"] == 1 and everything.counts["known"] == 1


def test_a_pass_writes_at_most_its_budget(world: _World) -> None:
    for day in range(1, 5):
        world.put(f"2026120{day}-TBR Standup", "standup-tracking.csv", _export(f"K-{day},A,Open,"))
    first = world.ingest(max_new=3).run(PRINCIPAL)
    assert first.counts["ingested"] == 3 and first.counts["budget_reached"] == 1
    second = world.ingest(max_new=3).run(PRINCIPAL)
    assert second.counts["ingested"] == 1 and second.counts["known"] == 3


def test_a_damaged_but_keyed_file_is_a_snapshot_with_warnings_not_a_failure(
    world: _World,
) -> None:
    world.put(
        "20261204-TBR Standup",
        "standup-tracking.csv",
        HEADER.encode() + b"K-1,\xff\xfe garbage\x00,Open,\r\n,,,\r\nK-2,B,Nope,\r\n",
    )
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["ingested"] == 1 and report.counts["parse_warnings"] >= 3
    (snapshot,) = world.store.written
    assert [item.item_key for item in snapshot.parsed.items] == ["K-1", "K-2"]


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff\xfe garbage,\x00\n,,\n",
        b"Title,Status\r\nSynthetic,Open\r\n",
        HEADER.encode() + b'K-1,A,Open,"cut off',
        HEADER.encode() + b"K-1,A,Open," + b"x" * 140_000 + b"\r\n",
    ],
    ids=["empty", "no_item", "no_item_key_column", "cut_off_in_a_quote", "cell_past_limit"],
)
def test_an_unusable_export_is_not_recorded(world: _World, data: bytes) -> None:
    """Review S1: an export no snapshot can come from never becomes current."""
    world.put("20261204-TBR Standup", "standup-tracking.csv", data)
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["skipped_unusable"] == 1 and not world.store.written


def test_a_file_still_being_written_waits_for_a_later_pass(world: _World) -> None:
    """Review S3: modified within the settle window is `not_settled`, then ingested."""
    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"), mtime=NOW)
    first = world.ingest().run(PRINCIPAL)
    assert first.counts["not_settled"] == 1 and not world.store.written
    later = world.ingest(settle_seconds=0).run(PRINCIPAL)
    assert later.counts["ingested"] == 1


def test_an_over_large_file_is_never_hashed(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review S4: the size is checked on a plain stat before any digest is taken."""
    import my_pa.application.standup_snapshots as module

    monkeypatch.setattr(module, "MAX_EXPORT_BYTES", 10)
    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))
    stat = world.files.stat
    hashed: list[str] = []

    def counting_stat(path: str, *, include_sha256: bool = False) -> object:
        if include_sha256:
            hashed.append(path)
        return stat(path, include_sha256=include_sha256)

    monkeypatch.setattr(world.files, "stat", counting_stat)
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["too_large"] == 1 and hashed == []


def test_one_failing_file_never_blocks_the_next(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review M1: a store failure and a workspace outage are counts; the pass goes on."""
    world.put("20261203-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))
    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-2,B,Open,"))
    world.put("20261205-TBR Standup", "standup-tracking.csv", _export("K-3,C,Open,"))
    record = world.store.record
    stat = world.files.stat

    def failing_record(principal_id: str, snapshot: NewSnapshot) -> str | None:
        if snapshot.as_of_date == date(2026, 12, 3):
            raise StandupStoreError("write_failed")
        return record(principal_id, snapshot)

    def failing_stat(path: str, *, include_sha256: bool = False) -> object:
        if path.startswith(f"{PREFIX}/20261204"):
            raise FileWorkspaceUnavailableError("synthetic outage")
        return stat(path, include_sha256=include_sha256)

    monkeypatch.setattr(world.store, "record", failing_record)
    monkeypatch.setattr(world.files, "stat", failing_stat)
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["write_failed"] == 1
    assert report.counts["read_failed"] == 1
    assert report.counts["ingested"] == 1
    assert [snap.as_of_date for snap in world.store.written] == [date(2026, 12, 5)]


def test_a_lookup_failure_is_its_own_count(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))

    def failing(principal_id: str, digest: str) -> bool:
        raise StandupStoreError("write_failed")

    monkeypatch.setattr(world.store, "has_digest", failing)
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["lookup_failed"] == 1 and not world.store.written


def test_an_over_large_export_is_skipped(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    import my_pa.application.standup_snapshots as module

    monkeypatch.setattr(module, "MAX_EXPORT_BYTES", 10)
    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["too_large"] == 1 and not world.store.written


def test_a_missing_prefix_or_workspace_is_a_count(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    files = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
    store = _Store()

    @contextmanager
    def session() -> Iterator[_Store]:
        yield store

    settings = StandupIngestSettings(workspace_id="mcp", prefix=PREFIX)
    report = StandupSnapshotIngest(
        stores=lambda _w: files, sessions=session, settings=settings, clock=lambda: NOW
    ).run(PRINCIPAL)
    assert dict(report.counts) == {"prefix_missing": 1}

    def unknown(_w: str) -> FilesystemFileWorkspaceStore:
        raise LookupError("mcp")

    report = StandupSnapshotIngest(
        stores=unknown, sessions=session, settings=settings, clock=lambda: NOW
    ).run(PRINCIPAL)
    assert dict(report.counts) == {"workspace_unavailable": 1}


def test_the_diff_read_compares_the_newest_two_and_answers_keys_only(world: _World) -> None:
    world.put(
        "20261116-TBR Standup",
        "tbr-standup-tracking-20261116.csv",
        _export("K-1,Trailer,Open,11/16: asked", "K-2,Fence,Open,"),
        mtime=datetime(2026, 11, 16, 15, tzinfo=UTC),
    )
    world.put(
        "20261204-TBR Standup",
        "tbr-standup-tracking-20261204.csv",
        _export("K-1,Trailer,Open,12/04: ordered", "K-2,Fence,Closed,", "K-3,New,Open,"),
    )
    world.ingest(lookback_days=0).run(PRINCIPAL)
    answer = snapshot_diff(world.session, PRINCIPAL, "tbr-standup-tracking")
    assert answer.earlier is not None and answer.later is not None
    assert answer.earlier.as_of_date == date(2026, 11, 16)
    payload = diff_payload(answer)
    assert payload["counts"] == {
        "added": 1,
        "removed": 0,
        "closed": 1,
        "reopened": 0,
        "status_changed": 0,
        "update_changed": 1,
        "blocker_changed": 0,
        "project_changed": 0,
        "title_changed": 0,
        "member_changed": 0,
        "due_changed": 0,
        "unchanged": 0,
    }
    assert "ordered" not in json.dumps(payload) and "Trailer" not in json.dumps(payload)
    # Named sides, and a list with one snapshot answers no diff.
    named = snapshot_diff(
        world.session,
        PRINCIPAL,
        "tbr-standup-tracking",
        earlier_id=answer.later.snapshot_id,
        later_id=answer.earlier.snapshot_id,
    )
    assert named.diff is not None and named.diff.counts["removed"] == 1
    assert snapshot_diff(world.session, PRINCIPAL, "no-such-list").diff is None


# --- the cycles-plane step ------------------------------------------------------------------


class _Service:
    def __init__(self, outcome: IngestReport | Exception) -> None:
        self.outcome = outcome

    def run(self, principal_id: str) -> IngestReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_the_step_has_its_own_lock_and_interval_and_logs_counts_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from collections import Counter

    step = worker.standup_snapshots_step(
        _Service(IngestReport(Counter({"ingested": 1, "known": 2}))),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.name == "standup_snapshots"
    assert step.lock_key == STANDUP_SNAPSHOTS_LOCK_KEY != VECTOR_INDEX_LOCK_KEY
    assert step.interval_seconds == 900
    assert step.run_once() is True
    assert _lines(capsys) == [
        {"event": "standup_snapshots.run", "counts": {"ingested": 1, "known": 2}}
    ]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.standup_snapshots_step(
        _Service(RuntimeError("a private path")),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.run_once() is False
    assert _lines(capsys) == [{"event": "standup_snapshots.run", "counts": {"run_failed": 1}}]


def test_the_switch_defaults_off_and_needs_a_configured_workspace(tmp_path: Path) -> None:
    fields = Settings.model_fields
    assert fields["standup_snapshots_enabled"].default is False
    assert fields["standup_snapshots_workspace_id"].default == "mcp"
    assert fields["standup_snapshots_prefix"].default == "My PA/Meetings"
    with pytest.raises((SettingsError, ValidationError), match="STANDUP_SNAPSHOTS_WORKSPACE_ID"):
        Settings(database_url=DATABASE, standup_snapshots_enabled=True)
    root = tmp_path / "mcp"
    root.mkdir()
    settings = Settings(
        database_url=DATABASE,
        standup_snapshots_enabled=True,
        files_workspace_root=str(root),
    )
    assert settings.standup_snapshots_enabled


def test_the_settle_window_is_a_setting_the_composition_passes_on() -> None:
    from sqlalchemy import create_engine

    from my_pa.bootstrap.standup_snapshots import standup_snapshot_ingest

    assert Settings.model_fields["standup_snapshots_settle_seconds"].default == 120
    settings = Settings(database_url=DATABASE, standup_snapshots_settle_seconds=7)
    engine = create_engine("postgresql+psycopg://synthetic@127.0.0.1:1/none")
    service = standup_snapshot_ingest(settings, engine)
    assert service._settings.settle_seconds == 7
    with pytest.raises((SettingsError, ValidationError)):
        Settings(database_url=DATABASE, standup_snapshots_settle_seconds=-1)


@pytest.mark.parametrize("prefix", ["/abs/path", "../up", ""])
def test_the_prefix_is_a_relative_workspace_path(prefix: str) -> None:
    with pytest.raises((SettingsError, ValidationError), match="STANDUP_SNAPSHOTS_PREFIX"):
        Settings(database_url=DATABASE, standup_snapshots_prefix=prefix)


def test_the_switch_alone_lets_the_cycles_plane_start() -> None:
    import inspect

    source = inspect.getsource(worker._run_cycles)
    assert "or settings.standup_snapshots_enabled" in source


def test_bytes_that_do_not_match_the_listed_digest_are_not_ingested(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace as replaced

    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))
    stat = world.files.stat

    def stale_stat(path: str, *, include_sha256: bool = False) -> object:
        return replaced(stat(path, include_sha256=include_sha256), sha256="0" * 64)

    monkeypatch.setattr(world.files, "stat", stale_stat)
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["read_failed"] == 1 and not world.store.written


def test_the_command_line_prints_a_code_never_an_error_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review M1: a driver error (whose DETAIL can quote a cell) never reaches the output."""
    from sqlalchemy import create_engine
    from sqlalchemy.exc import IntegrityError

    import my_pa.bootstrap.standup_snapshots as cli

    class _Principal:
        principal_id = PRINCIPAL

    def failing(*_args: object) -> int:
        raise IntegrityError("INSERT", {}, Exception("DETAIL: Key (title)=(Synthetic cell)"))

    monkeypatch.setattr(cli, "load_settings", lambda: Settings(database_url=DATABASE))
    monkeypatch.setattr(cli, "local_principal", _Principal)
    monkeypatch.setattr(
        cli,
        "create_database_engine",
        lambda *_a, **_k: create_engine("postgresql+psycopg://synthetic@127.0.0.1:1/none"),
    )
    monkeypatch.setattr(cli, "_command", failing)
    assert cli.main(["lists"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out) == {"refused": "run_failed"}
    assert "Synthetic cell" not in printed.out + printed.err


def test_a_workspace_outage_while_listing_is_a_count(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))

    def outage(*_args: object, **_kwargs: object) -> object:
        raise FileWorkspaceUnavailableError("synthetic outage")

    monkeypatch.setattr(world.files, "list_directory", outage)
    assert world.ingest().run(PRINCIPAL).counts["list_failed"] == 1


def test_a_file_that_grows_between_the_two_stats_is_not_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace as replaced

    world.put("20261204-TBR Standup", "standup-tracking.csv", _export("K-1,A,Open,"))
    stat = world.files.stat

    def growing(path: str, *, include_sha256: bool = False) -> object:
        seen = stat(path, include_sha256=include_sha256)
        return replaced(seen, size=MAX_EXPORT_BYTES + 1) if include_sha256 else seen

    monkeypatch.setattr(world.files, "stat", growing)
    report = world.ingest().run(PRINCIPAL)
    assert report.counts["read_failed"] == 1 and not world.store.written
