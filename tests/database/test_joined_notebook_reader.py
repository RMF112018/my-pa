"""MPI-DDEP 07 section 4: one reader for the older notebooks, the editions and the daily one.

Expected outcomes: `tests/ddep_joint/fixtures/joined_reader_outcomes.json`, frozen before these
tests. The steps, the store and the queue are the real ones; the cloud, the ink and the reading
of the ink are simulated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.meeting_notebook_reads import (
    NotebookReadSettings,
    NotebookReadsPull,
    pending_payload,
    submit_payload,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.gateway import notebook_read_sessions
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.meeting_notebooks.pages import PdfiumNotebookPages
from my_pa.infrastructure.persistence.meeting_notebook_editions import SqlEditionStore
from my_pa.infrastructure.persistence.meeting_notebook_reads import SqlNotebookReadStore
from tests.daily_accountability_fixtures import DAY, full_day
from tests.database import test_meeting_notebooks as meetings
from tests.database.test_daily_feedback_loop import Loop, _entry, _path
from tests.database.test_daily_notebook_reads_migration import _DAY, _READ, _run
from tests.database.test_meeting_application import NOW, ZONE, Harness, _partition
from tests.database.test_meeting_notebook_editions_migration import _config
from tests.database.test_meeting_notebook_reads import Puller
from tests.database.test_meeting_notebook_writes import AFTER, PATH, Bench
from tests.database.test_notebook_steps_are_exclusive import editions
from tests.database.test_report_notebooks import DAYS, World, world
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.notebook_reads_fixtures import annotated_pdf, rmdoc, transcription
from tests.unit.test_meeting_notebook_editions import Clock, Provider

__all__ = ["world"]

pytestmark = pytest.mark.database

DAILY, ORDINARY = _path(DAY), PATH
ORDER = (
    "8b3d5f1e9c27", "5f0c8d2b7a61", "c7e2a94d1f36", "9ec464fbffaa", "a3d07c5e91b4",
    "d6f2b18e4a07", "e5a1c93d7f20", "f0b7d24c8e16", "1a6e9f3b5c48",
)  # fmt: skip


@dataclass
class Joined:
    loop: Loop
    meetings: meetings.World
    puller: Puller
    edition: str
    edition_meeting: str
    ordinary_meeting: str
    now: datetime = AFTER

    @property
    def mine(self) -> str:
        return self.meetings.mine

    def step(self) -> NotebookReadsPull:
        """The worker's one reading step, as a new process has it."""
        store = FilesystemFileWorkspaceStore(self.loop.world.root, disk_reserve_bytes=0)
        return NotebookReadsPull(
            sessions=notebook_read_sessions(self.meetings.engine),
            unit_of_work=ingest_unit_of_work(self.meetings.engine),
            stores=lambda _workspace: store,
            pull=self.puller,  # type: ignore[arg-type]
            renderer=PdfiumNotebookPages(),
            settings=NotebookReadSettings(workspace_id="mcp", timezone=ZONE, days_root=DAYS),
            clock=lambda: self.now,
            log=self.loop.log.append,
        )

    def run(self) -> dict[str, int]:
        return dict(self.step().run_due(self.mine).counts)

    def told(self) -> dict[Any, str]:
        """What the last runs logged, by the Meeting or the day of the notebook."""
        return {
            one["meeting_id"] or one["operating_date"]: one["outcome"]
            for one in self.loop.log
            if one.get("event") == "notebook_reads.notebook"
        }

    def rows(self) -> dict[str, tuple[Any, ...]]:
        with self.meetings.engine.connect() as connection:
            found = connection.execute(
                text(
                    "SELECT remote_path, version, status, source_kind, meeting_id, "
                    "operating_date FROM knowledge.meeting_notebook_reads ORDER BY read_id"
                )
            ).all()
        assert len({row[0] for row in found}) == len(found)
        return {row[0]: tuple(row[1:]) for row in found}

    def pending(self) -> dict[str, Any]:
        listed: Any = pending_payload(
            notebook_read_sessions(self.meetings.engine), self.mine, limit=20, cursor=None
        )
        return {one["meeting_id"] or one["daily_report"]["operating_date"]: one
                for one in listed["reads"]}  # fmt: skip

    def put(self, path: str, document_id: str, at: str = "2026-12-07T10:00:00Z") -> None:
        """This document, with ink, at `path`."""
        tablet = self.loop.tablets[DAY]
        daily = document_id == tablet.document_id
        self.puller.set(
            path,
            tablet.archive() if daily else rmdoc(),
            tablet.annotated() if daily else annotated_pdf(4),
            at,
            document_id,
        )

    def transcribe(self) -> dict[str, str]:
        done = {}
        for key, read in self.pending().items():
            pages = tuple(read["ink_pages"])
            said: Any = transcription(pages)
            if key == DAY.isoformat():
                said = {
                    "schema": "notebook_transcription_v1",
                    "transcriber": "simulated client",
                    "pages": [{"page": 1, "person": None, "entries": [_entry("Sent", 6)]}],
                    "unreadable": [],
                }
            submit_payload(
                notebook_read_sessions(self.meetings.engine),
                self.mine,
                client_id="simulated",
                read_id=read["read_id"],
                version=read["version"],
                ink_set_sha256=read["ink_set_sha256"],
                transcription=said,
                at=self.now,
            )
            done[key] = read["read_id"]
        return done


@pytest.fixture
def joined(world: World) -> Joined:
    loop = Loop(world)
    loop.day(DAY, full_day())
    loop.mark(DAY, 6, page=1)
    with world.engine.begin() as connection:
        theirs = _partition(connection).principal_id
    others = meetings.World(world.engine, Harness(world.engine), world.root, world.mine, theirs)
    first = others.meeting()
    editions(others, Provider(Clock(NOW))).run()
    (edition,) = SqlEditionStore(world.engine, world.mine).editions([first])
    assert edition.state.value == "confirmed" and edition.remote_id == "doc-1"
    second = others.meeting()
    with others.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(
            world.mine, meetings._record(second, remote_path=ORDINARY)
        )
    # The daily document gets an id of its own: the two simulated clouds both start at doc-1.
    loop.tablets[DAY].document_id = "daily-1"
    with world.engine.begin() as connection:
        connection.execute(
            text("UPDATE knowledge.report_notebook_deliveries SET remote_id = 'daily-1'")
        )
    made = Joined(loop, others, Puller(), edition.remote_path, first, second)
    made.put(edition.remote_path, "doc-1")
    made.put(ORDINARY, "older-1")
    made.put(DAILY, "daily-1")
    return made


def test_j1_j2_j9_one_run_reads_all_three_once(joined: Joined) -> None:
    assert joined.step().run_due(joined.meetings.theirs).due == 0
    assert joined.run() == {"pulled": 3}
    expected = {
        joined.edition: (1, "pending", "meeting", joined.edition_meeting, None),
        ORDINARY: (1, "pending", "meeting", joined.ordinary_meeting, None),
        DAILY: (1, "pending", "daily_report", None, DAY),
    }
    assert joined.rows() == expected
    assert set(joined.pending()) == {
        joined.edition_meeting, joined.ordinary_meeting, DAY.isoformat(),
    }  # fmt: skip
    for _ in range(2):  # a new process each time
        assert joined.run() == {"unchanged": 3}
    assert joined.rows() == expected


def test_j3_j4_only_the_older_notebook_may_be_written_and_only_the_daily_one_gives_notes(
    joined: Joined, tmp_path: Path
) -> None:
    joined.run()
    read = joined.transcribe()
    with joined.meetings.engine.connect() as connection:
        waiting = SqlNotebookReadStore(connection).transcribed_reads(joined.mine, limit=9)
    assert [one.read_id for one in waiting] == [read[joined.ordinary_meeting]]
    folder = tmp_path / "rmapi"
    folder.mkdir()
    fake = FakeRmapi(folder, folders=("/TBR", "/TBR/TBR Meetings"))
    writer = Bench(joined.meetings, fake, joined.ordinary_meeting).writer()
    for key, code in ((joined.edition_meeting, "immutable_edition"),
                      (DAY.isoformat(), "not_a_meeting")):  # fmt: skip
        assert writer.append_now(joined.mine, read[key]).code == code
    assert fake.calls() == []
    assert writer.append_due(joined.mine).due == 1

    assert joined.step().export(joined.mine) == {"exported": 3}
    (notes,) = (joined.loop.world.root / "My PA/Notebooks/Annotated").glob("*/*/v*/feedback-*")
    assert notes.parent.parent.name == DAILY.rpartition("/")[2]
    with joined.meetings.engine.connect() as connection:
        kept = connection.scalar(
            text("SELECT count(*) FROM knowledge.meeting_notebook_reads WHERE meeting_id IS NULL")
        )
    assert kept == 1 and joined.rows()[DAILY][1] == "transcribed"


def test_j5_a_document_at_the_path_of_another_kind_is_not_read(joined: Joined) -> None:
    joined.put(joined.edition, "daily-1")
    joined.put(DAILY, "doc-1")
    joined.puller.docs.pop(ORDINARY)
    joined.run()
    assert joined.told() == {
        joined.edition_meeting: "another_document",
        joined.ordinary_meeting: "missing",
        DAY.isoformat(): "foreign_document",
    }
    assert joined.rows() == {} and set(joined.puller.verbs()) == {"stat"}


def test_j6_a_path_of_an_edition_and_of_the_daily_ledger_is_held(joined: Joined) -> None:
    with joined.meetings.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.report_notebook_deliveries "
                "SET remote_path = :path, remote_id = 'doc-1'"
            ),
            {"path": joined.edition},
        )
    assert joined.run() == {"path_in_both_ledgers": 2, "pulled": 1}
    assert set(joined.rows()) == {ORDINARY}


def test_j7_a_document_that_is_not_seen_changes_no_read(joined: Joined) -> None:
    joined.run()
    before = joined.rows()
    joined.puller.docs.clear()
    assert joined.run() == {"missing": 3}
    assert joined.rows() == before and len(joined.pending()) == 3


def test_j8_daily_ink_that_is_wiped_unread_is_not_offered_any_more(joined: Joined) -> None:
    joined.run()
    before = joined.rows()
    joined.loop.tablets[DAY].wipe(1)
    joined.put(DAILY, "daily-1", "2026-12-07T11:00:00Z")
    joined.now += timedelta(minutes=5)
    assert joined.run() == {"unchanged": 2, "no_ink": 1}
    assert joined.rows() == before | {DAILY: (1, "stale", "daily_report", None, DAY)}
    assert set(joined.pending()) == {joined.edition_meeting, joined.ordinary_meeting}


def test_k1_to_k4_the_joined_chain_keeps_every_stored_read(empty_database_url: str) -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_heads() == [ORDER[-1]]
    walked = [one.revision for one in script.walk_revisions(ORDER[0], ORDER[-1])]
    assert tuple(reversed(walked)) == ORDER
    engine: Engine = create_database_engine(empty_database_url)

    def stored() -> list[tuple[Any, ...]]:
        with engine.connect() as connection:
            return [
                tuple(row)
                for table in ("meeting_notebook_reads", "report_notebook_deliveries")
                for row in connection.execute(
                    text(f"SELECT t::text FROM knowledge.{table} t ORDER BY 1")  # noqa: S608
                )
            ]

    def at() -> object:
        with engine.connect() as connection:
            return connection.scalar(text("SELECT version_num FROM alembic_version"))

    try:
        command.upgrade(_config(), "c7e2a94d1f36")
        meeting = "'mtg_aaaa0001aaaa0001'"
        _run(engine, _READ.format(n=1, meeting=meeting, more="", values=""))
        _run(engine, _DAY)
        _run(engine, _READ.format(
            n=2, meeting="NULL", more=", source_kind, operating_date, daily_pages",
            values=", 'daily_report', '2027-02-09', '[]'",
        ))  # fmt: skip
        before = stored()
        assert len(before) == 3
        for _ in range(2):
            command.upgrade(_config(), "head")
            command.upgrade(_config(), "head")  # as after a restart
            assert (at(), stored()) == (ORDER[-1], before)
            command.downgrade(_config(), "c7e2a94d1f36")
            assert (at(), stored()) == ("c7e2a94d1f36", before)
        with pytest.raises(DBAPIError, match="refusing to downgrade c7e2a94d1f36"):
            command.downgrade(_config(), "5f0c8d2b7a61")
        assert (at(), stored()) == ("c7e2a94d1f36", before)
    finally:
        engine.dispose()
