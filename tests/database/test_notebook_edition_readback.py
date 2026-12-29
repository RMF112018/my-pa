"""MPI-DDEP 07 T07: handwriting on an immutable notebook edition is read, and never answered.

The edition is made by the real step with a mock cloud; the pull and the writer are the real
ones of the older notebooks, with their own fakes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine

from my_pa.infrastructure.persistence.meeting_notebook_editions import SqlEditionStore
from tests.database.test_meeting_application import Harness, _partition
from tests.database.test_meeting_notebook_reads import Puller, Reads, _rows
from tests.database.test_meeting_notebook_writes import Bench
from tests.database.test_meeting_notebooks import NOW, World, _record
from tests.database.test_notebook_steps_are_exclusive import editions
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.notebook_reads_fixtures import annotated_pdf, rmdoc
from tests.unit.test_meeting_notebook_editions import Clock, Provider

pytestmark = pytest.mark.database
SYNCED = "2026-12-07T10:00:00Z"


@pytest.fixture
def reads(db_engine: Engine, tmp_path: Path) -> Reads:
    root = tmp_path / "workspace"
    root.mkdir()
    with db_engine.begin() as connection:
        mine = _partition(connection).principal_id
        theirs = _partition(connection).principal_id
    world = World(db_engine, Harness(db_engine), root, mine, theirs)
    meeting = world.meeting()
    editions(world, Provider(Clock(NOW))).run()
    (made,) = SqlEditionStore(world.engine, mine).editions([meeting])
    assert made.state.value == "confirmed" and made.remote_id == "doc-1"
    return Reads(world, Puller(), made.remote_path, meeting)


def test_t07_ink_on_an_edition_is_one_read_however_often_it_is_seen(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), SYNCED)
    service = reads.service()
    assert dict(service.run_due(reads.world.mine).counts) == {"pulled": 1}
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T12:00:00Z")
    assert dict(service.run_due(reads.world.mine).counts) == {"unchanged": 1}
    assert dict(reads.service().run_due(reads.world.mine).counts) == {"unchanged": 1}
    assert _rows(reads.world.engine) == [(1, "pending")]
    assert reads.service().run_due(reads.world.theirs).due == 0


@pytest.mark.parametrize(
    ("what", "code"),
    [
        ("another", "another_document"),
        ("both", "path_in_both_ledgers"),
        ("another_meeting", "edition_of_another_meeting"),
    ],
)
def test_t07_a_document_that_is_not_the_confirmed_one_is_not_read(
    reads: Reads, what: str, code: str
) -> None:
    other = "doc-9" if what == "another" else "doc-1"
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), SYNCED, other)
    if what == "both":
        with reads.world.ledger()() as unit:
            unit.meeting_notebooks.save_delivery(
                reads.world.mine, _record(reads.meeting_id, remote_path=reads.path)
            )
    if what == "another_meeting":
        said = reads.service().pull_now(reads.world.mine, reads.world.meeting(), reads.path).code
        assert said == code
    else:
        assert dict(reads.service().run_due(reads.world.mine).counts) == {code: 1}
    assert _rows(reads.world.engine) == [] and set(reads.puller.verbs()) == {"stat"}


def test_t07_neither_a_transcription_nor_a_summary_is_written_into_an_edition(
    reads: Reads, tmp_path: Path
) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), SYNCED)
    reads.service().run_due(reads.world.mine)
    folder = tmp_path / "rmapi"
    folder.mkdir()
    bench = Bench(reads.world, FakeRmapi(folder, folders=("/Synthetic",)), reads.meeting_id)
    read_id = bench.submit((2, 4))
    writer = bench.writer()
    assert writer.append_due(reads.world.mine).due == 0
    assert writer.append_now(reads.world.mine, read_id).code == "immutable_edition"
    assert dict(writer.summary_due(reads.world.mine).counts) == {"immutable_edition": 1}
    said = writer.summary_now(reads.world.mine, reads.meeting_id, reads.path)
    assert said.code == "immutable_edition"
    assert bench.fake.calls() == [] and bench.state() is None
