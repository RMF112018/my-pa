"""WP-SUS-1: standup list snapshots against a live server.

The `database` tier, on a disposable head-migrated clone. What only a database can
show: that a snapshot and its items are written once per digest and read back as
parsed; that each Principal sees only its own; that the Meeting is found from the
folder's current transcript and never from a subfolder's or another Principal's;
that the storage rules refuse what the parser never writes; that the diff reads the
newest two; that the index reads only each list's current snapshot, keyed stably
so an unchanged item keeps its version; and the whole pass over a real workspace.

Every row, title and update here is synthetic.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import Engine, insert, text, update
from sqlalchemy.exc import IntegrityError

from my_pa.application.standup_snapshots import (
    StandupIngestSettings,
    StandupSnapshotIngest,
    StandupStoreError,
    snapshot_diff,
)
from my_pa.bootstrap.standup_snapshots import standup_sessions
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.standup_diff import ChangeKind
from my_pa.domain.meeting.standup_list import MAX_EXPORT_BYTES, NewSnapshot, parse_standup_csv
from my_pa.domain.search.semantic_sources import SemanticSourceKind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.standup_snapshots import SqlStandupSnapshotStore
from my_pa.infrastructure.persistence.tables import meeting_transcripts, meetings

pytestmark = pytest.mark.database

PRINCIPAL_A: Final = "prn_standupdbtesta001"
PRINCIPAL_B: Final = "prn_standupdbtestb001"
NOW: Final = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
LIST: Final = "tbr-standup-tracking"
FOLDER: Final = "My PA/Meetings/20261204-TBR Standup"
HEADER: Final = (
    "ItemKey,Title,Team Member,Project,Status,Due Date,Latest Update,"
    "Blocker / Help Needed,Raised Date,Closed Date,Completion Requested By,"
    "Completion Requested On,Completion Approved By,Source,Modified\r\n"
)

EARLIER: Final = (
    "﻿"
    + HEADER
    + 'K-1,Order the trailer,Alex,Tower,Open,,"11/16: asked,\r\nwaiting",,2026-11-16,,,,,'
    "Synthetic,2026-11-16T10:00:00Z\r\n"
    + "K-2,Fence permit,Blair,TBD,Blocked,2026-12-11,,City review,2026-11-10,,,,,"
    "Synthetic,2026-11-16T10:00:00Z\r\n"
    + "K-3,Crane date,Casey,Tower,Open,,,,2026-11-10,,,,,Synthetic,2026-11-16T10:00:00Z\r\n"
).encode()
LATER: Final = (
    "﻿"
    + HEADER
    + "K-1,Order the trailer,Alex,Tower,Closed,,12/04: delivered,,2026-11-16,2026-12-03,,,,"
    "Synthetic,2026-12-04T10:00:00Z\r\n"
    + "K-2,Fence permit,Blair,TBD,Blocked,2026-12-11,,City review,2026-11-10,,,,,"
    "Synthetic,2026-11-16T10:00:00Z\r\n"
    + "K-4,New item,Drew,Tower,Pending completion review,,,,2026-12-04,,,,,"
    "Synthetic,2026-12-04T10:00:00Z\r\n"
).encode()


def _snapshot(data: bytes, *, on: date, meeting_id: str | None = None) -> NewSnapshot:
    return NewSnapshot(
        list_name=LIST,
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        workspace_id="mcp",
        path=f"{FOLDER}/{LIST}-{on:%Y%m%d}.csv",
        meeting_id=meeting_id,
        meeting_link=None if meeting_id is None else "transcript_folder",
        as_of_date=on,
        exported_at=datetime(on.year, on.month, on.day, 15, tzinfo=UTC),
        ingested_at=NOW,
        parsed=parse_standup_csv(data),
    )


def _sessions(engine: Engine) -> Callable[[], AbstractContextManager[SqlStandupSnapshotStore]]:
    @contextmanager
    def session() -> Iterator[SqlStandupSnapshotStore]:
        with engine.begin() as connection:
            yield SqlStandupSnapshotStore(connection)

    return session


def _meeting(engine: Engine, principal: str, title: str = "TBR Standup") -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=principal,
                title=title,
                start_at=datetime(2026, 12, 4, 13, tzinfo=UTC),
                timezone_name="UTC",
                status="scheduled",
                version=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    return meeting_id


def _transcript(engine: Engine, principal: str, meeting_id: str, path: str) -> None:
    body = "[00:01] Someone: hello"
    with engine.begin() as connection:
        connection.execute(
            insert(meeting_transcripts).values(
                transcript_id=issue_identifier(IdKind.MEETING_TRANSCRIPT),
                principal_id=principal,
                meeting_id=meeting_id,
                version_number=1,
                is_current=True,
                workspace_id="mcp",
                path=path,
                sha256=hashlib.sha256(path.encode()).hexdigest(),
                size_bytes=len(body),
                format="timestamped_md_v1",
                utterance_count=1,
                last_offset_seconds=1,
                character_count=len(body),
                content_text=body,
                attached_by=principal,
                attached_at=NOW,
            )
        )


def test_a_snapshot_is_written_once_per_digest_and_read_back_as_parsed(
    migrated_engine: Engine,
) -> None:
    session = _sessions(migrated_engine)
    snapshot = _snapshot(EARLIER, on=date(2026, 11, 16))
    with session() as store:
        assert not store.has_digest(PRINCIPAL_A, snapshot.sha256)
        snapshot_id = store.record(PRINCIPAL_A, snapshot)
    assert snapshot_id is not None and snapshot_id.startswith("stls_")
    with session() as store:
        assert store.has_digest(PRINCIPAL_A, snapshot.sha256)
        assert store.record(PRINCIPAL_A, replace(snapshot, path=f"{FOLDER}/copy.csv")) is None
        assert store.items(PRINCIPAL_A, snapshot_id) == snapshot.parsed.items
        (summary,) = store.snapshots(PRINCIPAL_A, LIST)
        assert summary.snapshot_id == snapshot_id and summary.row_count == 3
        assert store.list_names(PRINCIPAL_A) == [LIST]
    # The quoted line break survives the round trip.
    assert snapshot.parsed.items[0].latest_update == "11/16: asked,\nwaiting"


def test_each_principal_sees_only_its_own_snapshots(migrated_engine: Engine) -> None:
    session = _sessions(migrated_engine)
    snapshot = _snapshot(EARLIER, on=date(2026, 11, 16))
    with session() as store:
        mine = store.record(PRINCIPAL_A, snapshot)
        assert mine is not None
    with session() as store:
        assert not store.has_digest(PRINCIPAL_B, snapshot.sha256)
        assert store.snapshots(PRINCIPAL_B, LIST) == []
        assert store.items(PRINCIPAL_B, mine) == ()
        # The same bytes are a separate snapshot of the other Principal.
        assert store.record(PRINCIPAL_B, snapshot) not in (None, mine)


def test_the_meeting_is_the_folders_current_transcript_of_the_same_principal(
    migrated_engine: Engine,
) -> None:
    mine = _meeting(migrated_engine, PRINCIPAL_A)
    other = _meeting(migrated_engine, PRINCIPAL_B)
    _transcript(migrated_engine, PRINCIPAL_A, mine, f"{FOLDER}/transcript.md")
    _transcript(migrated_engine, PRINCIPAL_B, other, f"{FOLDER}/transcript.md")
    nested = _meeting(migrated_engine, PRINCIPAL_A, "Nested")
    _transcript(migrated_engine, PRINCIPAL_A, nested, f"{FOLDER}/sub/transcript.md")
    # A superseded transcript version no longer places its Meeting in the folder.
    moved = _meeting(migrated_engine, PRINCIPAL_A, "Moved")
    _transcript(migrated_engine, PRINCIPAL_A, moved, f"{FOLDER}/old-transcript.md")
    with migrated_engine.begin() as connection:
        connection.execute(
            update(meeting_transcripts)
            .where(meeting_transcripts.c.meeting_id == moved)
            .values(is_current=False)
        )
    with _sessions(migrated_engine)() as store:
        assert store.transcript_meetings(PRINCIPAL_A, "mcp", FOLDER) == {mine}
        assert store.transcript_meetings(PRINCIPAL_A, "other", FOLDER) == set()
        assert store.transcript_meetings(PRINCIPAL_B, "mcp", FOLDER) == {other}
        assert {c.meeting_id for c in store.match_candidates(PRINCIPAL_A)} == {mine, nested, moved}


def test_the_storage_rules_refuse_what_the_parser_never_writes(migrated_engine: Engine) -> None:
    other_meeting = _meeting(migrated_engine, PRINCIPAL_B)
    session = _sessions(migrated_engine)
    with (
        pytest.raises(IntegrityError, match="a_standup_snapshot_names_a_meeting_of_its_principal"),
        session() as store,
    ):
        store.record(
            PRINCIPAL_A, _snapshot(EARLIER, on=date(2026, 11, 16), meeting_id=other_meeting)
        )
    with session() as store:
        snapshot_id = store.record(PRINCIPAL_A, _snapshot(EARLIER, on=date(2026, 11, 16)))
    insert_item = (
        "INSERT INTO knowledge.standup_items (principal_id, snapshot_id, item_key, row_no, "
        "status, title) VALUES (:p, :s, :key, 9, :status, :title)"
    )
    for values, rule in (
        ({"key": "K-9", "status": "done", "title": None}, "a_standup_item_status_is_known"),
        ({"key": " K-9", "status": "open", "title": None}, "a_standup_item_key_is_a_bounded_line"),
        ({"key": "K-9", "status": "open", "title": "x" * 501}, "a_standup_item_text_is_bounded"),
    ):
        with pytest.raises(IntegrityError, match=rule), migrated_engine.begin() as connection:
            connection.execute(text(insert_item), {"p": PRINCIPAL_A, "s": snapshot_id, **values})
    # An item of another Principal's snapshot is refused by the composite key.
    with (
        pytest.raises(IntegrityError, match="a_standup_item_belongs_to_a_snapshot"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                "INSERT INTO knowledge.standup_items (principal_id, snapshot_id, item_key, "
                "row_no, status) VALUES (:p, :s, 'K-9', 9, 'open')"
            ),
            {"p": PRINCIPAL_B, "s": snapshot_id},
        )


def test_the_diff_reads_the_newest_two(migrated_engine: Engine) -> None:
    session = _sessions(migrated_engine)
    with session() as store:
        store.record(PRINCIPAL_A, _snapshot(LATER, on=date(2026, 12, 4)))
        store.record(PRINCIPAL_A, _snapshot(EARLIER, on=date(2026, 11, 16)))
    answer = snapshot_diff(session, PRINCIPAL_A, LIST)
    assert answer.diff is not None and answer.later is not None
    assert answer.later.as_of_date == date(2026, 12, 4)
    diff = answer.diff
    assert diff.keys_of(ChangeKind.CLOSED) == ("K-1",)
    assert diff.keys_of(ChangeKind.UPDATE_CHANGED) == ("K-1",)
    assert diff.keys_of(ChangeKind.ADDED) == ("K-4",)
    assert diff.keys_of(ChangeKind.REMOVED) == ("K-3",)
    assert diff.unchanged == 1
    assert snapshot_diff(session, PRINCIPAL_B, LIST).diff is None


def _current(engine: Engine, principal: str) -> dict[str, str]:
    with engine.begin() as connection:
        return dict(
            SqlChunkRepository(connection).current_sources(
                principal, SemanticSourceKind.STANDUP_ITEM
            )
        )


def test_the_index_reads_only_the_current_snapshot_with_stable_keys(
    migrated_engine: Engine,
) -> None:
    session = _sessions(migrated_engine)
    with session() as store:
        store.record(PRINCIPAL_A, _snapshot(EARLIER, on=date(2026, 11, 16)))
    first = _current(migrated_engine, PRINCIPAL_A)
    assert set(first) == {f"{LIST}:K-1", f"{LIST}:K-2", f"{LIST}:K-3"}
    with session() as store:
        store.record(PRINCIPAL_A, _snapshot(LATER, on=date(2026, 12, 4)))
    second = _current(migrated_engine, PRINCIPAL_A)
    assert set(second) == {f"{LIST}:K-1", f"{LIST}:K-2", f"{LIST}:K-4"}
    # Unchanged K-2 keeps its version (its vectors stay); changed K-1 moves.
    assert second[f"{LIST}:K-2"] == first[f"{LIST}:K-2"]
    assert second[f"{LIST}:K-1"] != first[f"{LIST}:K-1"]
    assert _current(migrated_engine, PRINCIPAL_B) == {}
    with migrated_engine.begin() as connection:
        documents = {
            d.source_id: d
            for d in SqlChunkRepository(connection).load_sources(
                PRINCIPAL_A, SemanticSourceKind.STANDUP_ITEM, [f"{LIST}:K-1", f"{LIST}:K-2"]
            )
        }
    assert documents[f"{LIST}:K-1"].title == "Order the trailer"
    assert documents[f"{LIST}:K-1"].body == "12/04: delivered"
    assert documents[f"{LIST}:K-2"].body == "Blocker / help needed: City review"
    assert documents[f"{LIST}:K-1"].item_time == datetime(2026, 12, 4, 10, tzinfo=UTC)
    assert not documents[f"{LIST}:K-1"].derived


def test_the_pass_ingests_a_workspace_export_once_and_links_its_meeting(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    root = tmp_path / "workspace"
    folder = root / FOLDER
    folder.mkdir(parents=True)
    export = folder / f"{LIST}-20261204.csv"
    export.write_bytes(LATER)
    stamp = (NOW - timedelta(days=1)).timestamp()
    os.utime(export, (stamp, stamp))
    meeting_id = _meeting(migrated_engine, PRINCIPAL_A)
    _transcript(migrated_engine, PRINCIPAL_A, meeting_id, f"{FOLDER}/transcript.md")
    files = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
    ingest = StandupSnapshotIngest(
        stores=lambda _workspace: files,
        sessions=_sessions(migrated_engine),
        settings=StandupIngestSettings(workspace_id="mcp", prefix="My PA/Meetings"),
        clock=lambda: NOW,
    )
    report = ingest.run(PRINCIPAL_A)
    assert (report.counts["ingested"], report.counts["items"]) == (1, 3)
    assert report.counts["meeting_linked"] == 1
    assert ingest.run(PRINCIPAL_A).counts["known"] == 1
    with _sessions(migrated_engine)() as store:
        (summary,) = store.snapshots(PRINCIPAL_A, LIST)
    assert summary.meeting_id == meeting_id
    assert summary.as_of_date == date(2026, 12, 4)
    assert summary.exported_at == NOW - timedelta(days=1)


def test_a_snapshot_with_no_item_is_never_current_nor_a_default_diff_side(
    migrated_engine: Engine,
) -> None:
    """Review S1: an empty snapshot (a legacy or hand-made row) supersedes nothing."""
    session = _sessions(migrated_engine)
    empty = HEADER.encode()
    with session() as store:
        store.record(PRINCIPAL_A, _snapshot(EARLIER, on=date(2026, 11, 16)))
        store.record(PRINCIPAL_A, _snapshot(LATER, on=date(2026, 12, 4)))
        store.record(PRINCIPAL_A, _snapshot(empty, on=date(2026, 12, 5)))
    assert set(_current(migrated_engine, PRINCIPAL_A)) == {
        f"{LIST}:K-1",
        f"{LIST}:K-2",
        f"{LIST}:K-4",
    }
    answer = snapshot_diff(session, PRINCIPAL_A, LIST)
    assert answer.later is not None and answer.later.as_of_date == date(2026, 12, 4)
    assert answer.earlier is not None and answer.earlier.as_of_date == date(2026, 11, 16)


def test_the_index_version_does_not_depend_on_the_session_time_zone(
    migrated_engine: Engine,
) -> None:
    """Review N2: the version key reads the instant, not its session-local text."""
    session = _sessions(migrated_engine)
    with session() as store:
        store.record(PRINCIPAL_A, _snapshot(EARLIER, on=date(2026, 11, 16)))
    versions = []
    for zone in ("UTC", "America/New_York"):
        with migrated_engine.begin() as connection:
            connection.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
            versions.append(
                dict(
                    SqlChunkRepository(connection).current_sources(
                        PRINCIPAL_A, SemanticSourceKind.STANDUP_ITEM
                    )
                )
            )
    assert versions[0] == versions[1] and versions[0]


def test_four_mebibytes_of_short_rows_are_written_within_the_storage_bounds(
    migrated_engine: Engine,
) -> None:
    """Review M1: the parser stops at its bound, so the counts CHECK never refuses."""
    head = HEADER.encode() + b"K-1,Item,,,Open,,,,,,,,,,\r\n"
    data = head + b",x\r\n" * ((MAX_EXPORT_BYTES - len(head)) // 4)
    assert len(data) <= MAX_EXPORT_BYTES
    with _sessions(migrated_engine)() as store:
        assert store.record(PRINCIPAL_A, _snapshot(data, on=date(2026, 11, 20))) is not None


def test_a_store_failure_leaves_as_a_code_without_server_detail(migrated_engine: Engine) -> None:
    """Review M1: the composed session raises `StandupStoreError`, never the driver's text."""
    other_meeting = _meeting(migrated_engine, PRINCIPAL_B)
    with pytest.raises(StandupStoreError) as raised, standup_sessions(migrated_engine)() as store:
        store.record(
            PRINCIPAL_A, _snapshot(EARLIER, on=date(2026, 11, 16), meeting_id=other_meeting)
        )
    assert raised.value.code == "write_failed" and str(raised.value) == "write_failed"
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
