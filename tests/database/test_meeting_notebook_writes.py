"""WP-RMNT-2: the transcription append and the Plaud summary insert, end to end.

The fake rmapi executable (`tests/meeting_notebook_fake_rmapi.py`) stands in
for the cloud: never the real reMarkable cloud. It exits 97 and records a
violation if `put --force` is ever run over a document with ink, and every test
here asserts it never was. pdfium and reportlab render for real (DejaVu fonts,
or the test FAILS: these guards never pass by skipping); the notebooks are
synthetic. The fake's ModifiedClient stamps sit before the clock (2026-09-15
13:30 UTC) by more than the insert's quiet period, unless a test says otherwise.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest
from sqlalchemy import Engine, select

from my_pa.application.meeting_notebook_reads import (
    NotebookReadSettings,
    NotebookReadsPull,
    submit_payload,
)
from my_pa.application.meeting_notebook_writes import NotebookWriter, NotebookWriteSettings
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.gateway import notebook_read_sessions
from my_pa.bootstrap.meeting_notebook_writes import unblock_notebook
from my_pa.bootstrap.meeting_notebooks import MEETING_NOTEBOOKS_LOCK_KEY
from my_pa.contracts.ports import NotebookDeliveryError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.model import (
    MeetingCreateRequest,
    MeetingNotesMode,
    MeetingUpdateRequest,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.meeting_notebooks.pages import PdfiumNotebookPages
from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery
from my_pa.infrastructure.meeting_notebooks.typed_pages import TypedPages
from my_pa.infrastructure.persistence.tables import (
    meeting_notebook_read_pages,
    meeting_notebook_reads,
    meeting_notebook_writes,
    meeting_transcripts,
)
from tests.database.test_meeting_application import ZONE, Harness, _partition
from tests.database.test_meeting_notebooks import START, World, _record
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.meeting_notebook_fixtures import required_notebook_fonts
from tests.notebook_reads_fixtures import (
    DOCUMENT_ID,
    PAGE_IDS,
    annotated_pdf,
    rmdoc,
    transcription,
    typed_pdf,
    unopened_rmdoc,
)

pytestmark = pytest.mark.database

AFTER: Final = START + timedelta(minutes=30 + 20)
PATH: Final = "/TBR/TBR Meetings/20261204-1510-Synthetic-notebook-sync"
SUMMARY: Final = "\n".join(
    [
        "## Plaud Summary",
        "[Open](plaud://recording/synthetic)",
        "## Key points",
        "- Synthetic decision one",
        "- Synthetic decision two",
        "## Recording Details",
        "- Duration: 5 min",
    ]
)


def _members(archive: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        return {name: opened.read(name) for name in opened.namelist()}


def _ink(archive: bytes) -> dict[str, bytes]:
    """Each `.rm` by page id (the document id left out)."""
    return {
        name.split("/", 1)[1]: data
        for name, data in _members(archive).items()
        if name.endswith(".rm")
    }


def _pdf(archive: bytes) -> bytes:
    (name,) = [name for name in _members(archive) if "/" not in name and name.endswith(".pdf")]
    return _members(archive)[name]


def _pages(archive: bytes) -> int:
    document = pdfium.PdfDocument(_pdf(archive))
    try:
        return len(document)
    finally:
        document.close()


def _texts(archive: bytes) -> list[str]:
    return list(TypedPages(required_notebook_fonts()).page_texts(_pdf(archive)))


@dataclass
class Bench:
    world: World
    fake: FakeRmapi
    meeting_id: str
    now: datetime = AFTER
    logs: list[Mapping[str, object]] = field(default_factory=list)

    def pull(self) -> NotebookReadsPull:
        store = FilesystemFileWorkspaceStore(self.world.root, disk_reserve_bytes=0)
        return NotebookReadsPull(
            sessions=notebook_read_sessions(self.world.engine),
            unit_of_work=ingest_unit_of_work(self.world.engine),
            stores=lambda _workspace: store,
            pull=self.fake.delivery(),
            renderer=PdfiumNotebookPages(),
            settings=NotebookReadSettings(workspace_id="mcp", timezone=ZONE),
            clock=lambda: self.now,
            log=lambda _fields: None,
        )

    def writer(self, settings: NotebookWriteSettings | None = None) -> NotebookWriter:
        store = FilesystemFileWorkspaceStore(self.world.root, disk_reserve_bytes=0)
        counter = iter(range(1, 10_000))
        return NotebookWriter(
            sessions=notebook_read_sessions(self.world.engine),
            writer=self.fake.delivery(),
            renderer=TypedPages(required_notebook_fonts()),
            stores=lambda _workspace: store,
            settings=settings or NotebookWriteSettings(timezone=ZONE),
            clock=lambda: self.now,
            log=self.logs.append,
            new_id=lambda: f"5a000000-0000-4000-8000-{next(counter):012d}",
        )

    def notebook(self, archive: bytes, *, pages: int = 4, modified: str = "m1") -> None:
        self.fake.document(PATH, id_=DOCUMENT_ID, modified=f"2026-09-15T10:00:{modified[-1]}0Z")
        self.fake.archive(PATH, archive)
        self.fake.annotated(PATH, annotated_pdf(pages))

    def sync(self, archive: bytes, *, pages: int, stamp: str) -> None:
        """The tablet synced: new bytes and a new ModifiedClient, same document."""
        self.fake.archive(PATH, archive)
        self.fake.annotated(PATH, annotated_pdf(pages))
        state = self.fake.load()
        state["entries"][PATH]["modified"] = stamp
        self.fake.save()

    def submit(
        self,
        pages: tuple[int, ...] = (2,),
        text: str = "Synthetic line [?]",
        *,
        client: str = "synthetic-client",
    ) -> str:
        """Submit for the one live read (pending, or appended for a re-transcription)."""
        with self.world.engine.connect() as connection:
            read = (
                connection.execute(
                    select(meeting_notebook_reads).where(meeting_notebook_reads.c.status != "stale")
                )
                .mappings()
                .one()
            )
        submit_payload(
            notebook_read_sessions(self.world.engine),
            self.world.mine,
            client_id=client,
            read_id=read["read_id"],
            version=read["version"],
            ink_set_sha256=read["ink_set_sha256"],
            transcription=transcription(pages, text),
            at=self.now,
        )
        return str(read["read_id"])

    def pulled(self, pull: NotebookReadsPull) -> set[str]:
        """One pull run's notebook outcomes (its export pass's counts left out)."""
        return set(pull.run_due(self.world.mine).counts) - {"exported"}

    def rows(self) -> list[tuple[int, str]]:
        with self.world.engine.connect() as connection:
            return [
                (row.version, row.status)
                for row in connection.execute(
                    select(
                        meeting_notebook_reads.c.version, meeting_notebook_reads.c.status
                    ).order_by(meeting_notebook_reads.c.version)
                )
            ]

    def state(self) -> Any:  # noqa: ANN401 - a row
        with self.world.engine.connect() as connection:
            return connection.execute(select(meeting_notebook_writes)).mappings().one_or_none()

    def put_args(self) -> list[list[str]]:
        return [call["args"] for call in self.fake.calls() if call["args"][0] == "put"]

    def no_force(self) -> None:
        assert self.fake.violations() == []
        assert not any("--force" in args for args in self.put_args())


def _verbs(bench: Bench) -> list[str]:
    return [call["args"][0] for call in bench.fake.calls()]


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for name, data in members.items():
            out.writestr(name, data)
    return buffer.getvalue()


def _revise(bench: Bench) -> None:
    current = bench.world.harness.read(bench.world.mine, bench.meeting_id)
    bench.world.harness.update(
        bench.world.mine,
        MeetingUpdateRequest(
            meeting_id=bench.meeting_id,
            notes_mode=MeetingNotesMode.REPLACE,
            notes_markdown=SUMMARY.replace("decision two", "decision two, revised"),
        ),
        current.version,
        issue_identifier(IdKind.CORRELATION),
    )


def _meeting(world: World, notes: str | None, *, title: str = "Synthetic notebook sync") -> str:
    request = MeetingCreateRequest(
        title=title,
        start_at=START,
        end_at=START + timedelta(minutes=30),
        timezone_name=ZONE,
        notes_markdown=notes,
    )
    return world.harness.create(
        world.mine, request, issue_identifier(IdKind.CORRELATION)
    ).meeting.meeting_id


@pytest.fixture
def bench(db_engine: Engine, tmp_path: Path) -> Bench:
    required_notebook_fonts()
    root = tmp_path / "workspace"
    root.mkdir()
    with db_engine.begin() as connection:
        mine = _partition(connection).principal_id
        theirs = _partition(connection).principal_id
    world = World(db_engine, Harness(db_engine), root, mine, theirs)
    meeting_id = _meeting(world, SUMMARY)
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(mine, _record(meeting_id, remote_path=PATH))
    fake_root = tmp_path / "rmapi"
    fake_root.mkdir()
    fake = FakeRmapi(fake_root, folders=("/TBR", "/TBR/TBR Meetings", "/TBR/Archive"))
    return Bench(world, fake, meeting_id)


# ---- the fake itself -------------------------------------------------------------------


def test_the_fake_fails_any_put_force_over_handwriting(bench: Bench) -> None:
    bench.notebook(rmdoc())
    with pytest.raises(NotebookDeliveryError):
        bench.fake.delivery().put("/TBR/TBR Meetings", PATH.rpartition("/")[2], b"%PDF")
    assert bench.fake.violations() == [PATH]


# ---- the append (T3) -------------------------------------------------------------------


def test_transcribe_append_pull_keeps_the_read_and_never_forces(bench: Bench) -> None:
    bench.notebook(rmdoc())
    pull = bench.pull()
    assert dict(pull.run_due(bench.world.mine).counts) == {"pulled": 1}
    bench.submit()
    before = _ink(bench.fake.stored_archive(PATH))
    report = bench.writer().append_due(bench.world.mine)
    assert dict(report.counts) == {"appended": 1}
    archive = bench.fake.stored_archive(PATH)
    # AC-T4: the ink is byte-identical and only typed pages were added.
    assert _ink(archive) == before
    added = _pages(archive) - 4
    assert added >= 1
    texts = _texts(archive)
    assert all("NOT HANDWRITING" in text for text in texts[4:])
    assert "Synthetic line [?]" in "".join(texts[4:])
    assert [args[1] for args in bench.put_args()] == ["--content-only"]
    bench.no_force()
    with bench.world.engine.connect() as connection:
        row = connection.execute(select(meeting_notebook_reads)).mappings().one()
    assert (row["status"], row["appended_first_page"], row["appended_page_count"]) == (
        "appended",
        5,
        added,
    )
    # The pull after the append: same ink set, the read stays appended.
    assert bench.pulled(pull) == {"unchanged"}
    assert bench.rows() == [(1, "appended")]
    # Nothing transcribed: the next append run does nothing at all.
    calls = len(bench.fake.calls())
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {}
    assert len(bench.fake.calls()) == calls


def test_a_re_transcription_replaces_the_typed_pages_instead_of_stacking(bench: Bench) -> None:
    bench.notebook(rmdoc())
    pull = bench.pull()
    pull.run_due(bench.world.mine)
    bench.submit(text="First reading [?]")
    bench.writer().append_due(bench.world.mine)
    first = _pages(bench.fake.stored_archive(PATH))
    bench.now += timedelta(minutes=5)
    bench.submit(text="Second reading [illegible]")
    assert bench.rows() == [(1, "transcribed")]
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"appended": 1}
    archive = bench.fake.stored_archive(PATH)
    texts = "".join(_texts(archive))
    assert "Second reading [illegible]" in texts and "First reading" not in texts
    assert _pages(archive) == first
    assert bench.pulled(pull) == {"unchanged"}
    assert bench.rows() == [(1, "appended")]
    bench.no_force()


def test_an_identical_append_already_in_the_notebook_uploads_nothing(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.pull().run_due(bench.world.mine)
    read_id = bench.submit()
    bench.writer().append_due(bench.world.mine)
    # The database lost the outcome (a crash after the upload): the read is
    # transcribed again, but the notebook already ends with these pages.
    with bench.world.engine.begin() as connection:
        connection.execute(
            meeting_notebook_reads.update()
            .where(meeting_notebook_reads.c.read_id == read_id)
            .values(
                status="transcribed",
                appended_transcription_id=None,
                appended_first_page=None,
                appended_page_count=None,
                appended_at=None,
            )
        )
    puts = len(bench.put_args())
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"already_appended": 1}
    assert len(bench.put_args()) == puts
    assert bench.rows() == [(1, "appended")]


def test_new_ink_before_the_append_is_never_written_over(bench: Bench) -> None:
    bench.notebook(rmdoc())
    pull = bench.pull()
    pull.run_due(bench.world.mine)
    bench.submit()
    bench.sync(rmdoc(inked={1: b"ink-one", 3: b"more ink"}), pages=4, stamp="2026-09-15T11:00:00Z")
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"ink_changed": 1}
    assert bench.put_args() == []
    assert bench.rows() == [(1, "stale")]
    # AC-T5: the new ink is pulled as a new pending version.
    assert dict(pull.run_due(bench.world.mine).counts) == {"pulled": 1}
    assert bench.rows() == [(1, "stale"), (2, "pending")]


def test_ink_on_the_typed_pages_refuses_to_drop_them(bench: Bench) -> None:
    bench.notebook(rmdoc())
    pull = bench.pull()
    pull.run_due(bench.world.mine)
    bench.submit()
    bench.writer().append_due(bench.world.mine)
    archive = bench.fake.stored_archive(PATH)
    total = _pages(archive)
    members = _members(archive)
    import json

    content = json.loads(members[f"{DOCUMENT_ID}.content"])
    typed_page = next(
        page["id"] for page in content["cPages"]["pages"] if page.get("redir", {}).get("value") == 4
    )
    members[f"{DOCUMENT_ID}/{typed_page}.rm"] = b"ink on the typed page"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for name, data in members.items():
            out.writestr(name, data)
    bench.sync(buffer.getvalue(), pages=total, stamp="2026-09-15T12:00:00Z")
    assert dict(pull.run_due(bench.world.mine).counts) == {"pulled": 1}
    bench.submit((2, 5))
    puts = len(bench.put_args())
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {
        "ink_on_transcription_pages": 1
    }
    assert len(bench.put_args()) == puts
    assert bench.rows() == [(1, "stale"), (2, "failed")]
    assert _ink(bench.fake.stored_archive(PATH))[f"{typed_page}.rm"] == b"ink on the typed page"


def test_page_ids_renamed_by_the_cloud_block_the_notebook_without_a_loop(bench: Bench) -> None:
    bench.notebook(rmdoc())
    pull = bench.pull()
    pull.run_due(bench.world.mine)
    bench.submit()
    before = sorted(_ink(bench.fake.stored_archive(PATH)).values())
    bench.fake.flag("rename_pages_on_content_only")
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"page_ids_changed": 1}
    archive = bench.fake.stored_archive(PATH)
    assert sorted(_ink(archive).values()) == before  # no stroke lost
    assert bench.state()["blocked_reason"] == "page_ids_changed"
    assert bench.rows() == [(1, "appended")]
    # The renamed pages are a new ink set once ...
    bench.fake.annotated(PATH, annotated_pdf(_pages(archive)))
    assert dict(pull.run_due(bench.world.mine).counts) == {"pulled": 1}
    bench.submit()
    # ... and the block keeps that from becoming an append loop.
    puts = len(bench.put_args())
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"append_blocked": 1}
    assert len(bench.put_args()) == puts
    assert bench.rows() == [(1, "stale"), (2, "transcribed")]
    assert unblock_notebook(bench.world.engine, bench.world.mine, PATH) == "unblocked"
    assert bench.state()["blocked_reason"] is None
    bench.no_force()


@pytest.mark.parametrize("format_version", [1, 2])
def test_the_append_works_on_both_content_formats(bench: Bench, format_version: int) -> None:
    bench.notebook(rmdoc(format_version=format_version))
    pull = bench.pull()
    pull.run_due(bench.world.mine)
    bench.submit()
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"appended": 1}
    assert bench.pulled(pull) == {"unchanged"}
    bench.no_force()


# ---- the summary insert ----------------------------------------------------------------


def test_insert_then_pull_makes_no_new_version_for_identical_ink(bench: Bench) -> None:
    bench.notebook(rmdoc())
    pull = bench.pull()
    pull.run_due(bench.world.mine)
    bench.submit()
    before = _ink(bench.fake.stored_archive(PATH))
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"inserted": 1}
    archive = bench.fake.stored_archive(PATH)
    assert _ink(archive) == before
    texts = _texts(archive)
    summary = sum(1 for text in texts if "PLAUD SUMMARY" in text)
    assert summary >= 1 and "PLAUD SUMMARY" in texts[0]
    assert "Synthetic decision one" in texts[0] and "Duration" not in "".join(texts)
    assert _pages(archive) == summary + 4
    # The original is archived under its own document id, never deleted.
    entries = bench.fake.load()["entries"]
    archived = f"/TBR/Archive/_pre-summary originals/{DOCUMENT_ID}/{PATH.rpartition('/')[2]}"
    assert archived in entries and entries[PATH]["id"] != DOCUMENT_ID
    state = bench.state()
    assert len(state["summary_page_ids"]) == summary and state["pending_page_ids"] == []
    # The pull: a new document id, the same ink on the same user pages.
    assert bench.pulled(pull) == {"unchanged"}
    assert bench.rows() == [(1, "transcribed")]
    # Then the append still lands at the end, after the summary and the user's pages.
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"appended": 1}
    assert bench.pulled(pull) == {"unchanged"}
    assert bench.rows() == [(1, "appended")]
    bench.no_force()


def test_the_insert_is_idempotent_and_a_revision_replaces_the_pages(bench: Bench) -> None:
    bench.notebook(rmdoc())
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"inserted": 1}
    calls = len(bench.fake.calls())
    assert dict(writer.summary_due(bench.world.mine).counts) == {"unchanged": 1}
    assert len(bench.fake.calls()) == calls  # a database read only
    current = bench.world.harness.read(bench.world.mine, bench.meeting_id)
    bench.world.harness.update(
        bench.world.mine,
        MeetingUpdateRequest(
            meeting_id=bench.meeting_id,
            notes_mode=MeetingNotesMode.REPLACE,
            notes_markdown=SUMMARY.replace("decision two", "decision two, revised"),
        ),
        current.version,
        issue_identifier(IdKind.CORRELATION),
    )
    before = _ink(bench.fake.stored_archive(PATH))
    assert dict(writer.summary_due(bench.world.mine).counts) == {"replaced": 1}
    archive = bench.fake.stored_archive(PATH)
    texts = _texts(archive)
    assert sum(1 for text in texts if "PLAUD SUMMARY" in text) == 1
    assert "revised" in texts[0]
    assert _pages(archive) == 5 and _ink(archive) == before
    bench.no_force()


def test_a_notebook_never_gets_another_meetings_summary(bench: Bench) -> None:
    # A second Meeting without a summary of its own, delivered at another path.
    other = _meeting(bench.world, "## Notes\n- typed by hand", title="Synthetic other")
    other_path = "/TBR/TBR Meetings/20261204-1600-Synthetic-other"
    with bench.world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(
            bench.world.mine, _record(other, remote_path=other_path)
        )
    bench.notebook(rmdoc())
    bench.fake.document(other_path, id_="0b1d2c3e-4f50-6172-8394-000000000002")
    bench.fake.archive(other_path, rmdoc())
    counts = dict(bench.writer().summary_due(bench.world.mine).counts)
    assert counts == {"inserted": 1, "no_summary": 1}
    assert not any(other_path in " ".join(args) for args in bench.put_args())


def test_a_hand_inserted_summary_is_recorded_and_never_rewritten(bench: Bench) -> None:
    fonts = TypedPages(required_notebook_fonts())
    from my_pa.domain.meeting.notebook_writes import LayoutItem

    pilot = fonts.summary_pdf(
        (LayoutItem("para", "Pilot summary"),),
        size=(445, 594),
        topic="t",
        date_label="d",
        time_label="t",
    )
    from tests.notebook_reads_fixtures import typed_pdf

    combined = fonts.compose([(pilot, 0, 1), (typed_pdf(4), 0, 4)])
    bench.notebook(rmdoc(pdf=combined))
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"summary_external": 1}
    assert bench.state()["summary_source"] == "external"
    assert bench.put_args() == []
    calls = len(bench.fake.calls())
    assert dict(writer.summary_due(bench.world.mine).counts) == {"unchanged": 1}
    assert len(bench.fake.calls()) == calls


def test_a_failed_upload_puts_the_original_back_and_blocks(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.fake.flag("fail_put_document")
    before = bench.fake.stored_archive(PATH)
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"put_failed": 1}
    entries = bench.fake.load()["entries"]
    assert entries[PATH]["id"] == DOCUMENT_ID
    assert bench.fake.stored_archive(PATH) == before
    # D1: blocked, so the next hourly run never moves the notebook out again.
    assert bench.state()["summary_blocked_reason"] == "put_failed"
    assert bench.state()["blocked_reason"] is None  # the append is not stopped
    assert any(log.get("notice") == "put_failed" for log in bench.logs)
    moves = _verbs(bench).count("mv")
    assert dict(writer.summary_due(bench.world.mine).counts) == {"summary_blocked": 1}
    assert _verbs(bench).count("mv") == moves
    bench.no_force()


def test_ink_written_during_the_insert_stops_it_before_anything_moves(bench: Bench) -> None:
    bench.notebook(rmdoc())
    writer = bench.writer()
    delivery = bench.fake.delivery()
    downloads = 0
    original = delivery.download

    def download(path: str) -> bytes:
        nonlocal downloads
        downloads += 1
        if downloads == 2:  # the race guard's re-download sees new ink
            bench.sync(rmdoc(inked={1: b"ink-one", 3: b"new"}), pages=4, stamp="2026-09-15T13:00Z")
        return original(path)

    delivery.download = download  # type: ignore[method-assign]
    writer._writer = delivery
    assert dict(writer.summary_due(bench.world.mine).counts) == {"changed_during_insert": 1}
    assert _verbs(bench).count("mv") == 0
    assert bench.put_args() == []


def test_new_ink_after_an_insert_renders_the_tablet_page_under_the_users_number(
    bench: Bench,
) -> None:
    bench.notebook(rmdoc())
    pull = bench.pull()
    pull.run_due(bench.world.mine)
    bench.writer().summary_due(bench.world.mine)
    archive = bench.fake.stored_archive(PATH)
    summary = _pages(archive) - 4
    members = _members(archive)
    (ink_member,) = [name for name in members if name.endswith(f"{PAGE_IDS[3]}.rm")]
    members[ink_member] = b"more ink on the user's page 4"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for name, data in members.items():
            out.writestr(name, data)
    bench.sync(buffer.getvalue(), pages=summary + 4, stamp="2026-09-15T14:00:00Z")
    assert "pulled" in bench.pulled(pull)
    with bench.world.engine.connect() as connection:
        read = (
            connection.execute(
                select(meeting_notebook_reads).where(meeting_notebook_reads.c.version == 2)
            )
            .mappings()
            .one()
        )
    assert list(read["ink_pages"]) == [2, 4]  # the user's numbers
    stored = PdfiumNotebookPages().render_pages(annotated_pdf(summary + 4), [summary + 2])
    with bench.world.engine.connect() as connection:
        page = (
            connection.execute(
                select(meeting_notebook_read_pages).where(
                    meeting_notebook_read_pages.c.read_id == read["read_id"],
                    meeting_notebook_read_pages.c.page == 2,
                )
            )
            .mappings()
            .one()
        )
    # The PNG is the tablet's page (after the summary), the context its typed text.
    assert page["png_sha256"] == stored[0].sha256
    assert page["heading"] == "Field Notes - Person 2"


# ---- WP-RMNT-2 corrective cycle 1 ------------------------------------------------------

ARCHIVED: Final = f"/TBR/Archive/_pre-summary originals/{DOCUMENT_ID}/{PATH.rpartition('/')[2]}"


def _summary_ids(bench: Bench) -> list[str]:
    return list(bench.state()["summary_page_ids"])


def test_ink_on_a_summary_page_blocks_a_revision_instead_of_orphaning_it(bench: Bench) -> None:
    bench.notebook(rmdoc())
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"inserted": 1}
    archive = bench.fake.stored_archive(PATH)
    members = _members(archive)
    (doc,) = [name[:-8] for name in members if "/" not in name and name.endswith(".content")]
    members[f"{doc}/{_summary_ids(bench)[0]}.rm"] = b"user ink on the summary page"
    bench.sync(_zip(members), pages=_pages(archive), stamp="2026-09-15T11:00:00Z")
    _revise(bench)
    puts = len(bench.put_args())
    assert dict(writer.summary_due(bench.world.mine).counts) == {"summary_pages_inked": 1}
    assert len(bench.put_args()) == puts and _verbs(bench).count("mv") == 1
    assert bench.state()["summary_blocked_reason"] == "summary_pages_inked"
    # Never retried hourly: the next run is a database read.
    calls = len(bench.fake.calls())
    assert dict(writer.summary_due(bench.world.mine).counts) == {"summary_blocked": 1}
    assert len(bench.fake.calls()) == calls
    bench.no_force()


def test_strokes_synced_just_before_the_move_block_instead_of_reporting_inserted(
    bench: Bench,
) -> None:
    bench.notebook(rmdoc())
    writer = bench.writer()
    delivery = bench.fake.delivery()
    original = delivery.move
    moved = 0

    def move(path: str, folder: str) -> None:
        nonlocal moved
        moved += 1
        if moved == 1:  # the tablet syncs a stroke after the race guard
            bench.sync(
                rmdoc(inked={1: b"ink-one", 3: b"ink-three", 2: b"NEW STROKE"}),
                pages=4,
                stamp="2026-09-15T11:30:00Z",
            )
        original(path, folder)

    delivery.move = move  # type: ignore[method-assign]
    writer._writer = delivery
    counts = dict(writer.summary_due(bench.world.mine).counts)
    assert counts == {"original_changed_after_guard": 1}
    assert bench.state()["blocked_reason"] == "original_changed_after_guard"
    # The stroke is safe in the archived original; the notice names that folder.
    assert b"NEW STROKE" in _ink(bench.fake.stored_archive(ARCHIVED)).values()
    assert {
        "event": "notebook_summary.notice",
        "notice": "original_changed_after_guard",
        "archive": ARCHIVED.rpartition("/")[0],
    } in bench.logs
    bench.no_force()


def test_a_notebook_written_on_within_the_quiet_period_is_left_alone(bench: Bench) -> None:
    bench.notebook(rmdoc())
    state = bench.fake.load()
    state["entries"][PATH]["modified"] = "2026-09-15T13:00:00Z"  # 30 minutes ago
    bench.fake.save()
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"notebook_active": 1}
    assert _verbs(bench) == ["stat"]  # nothing downloaded, nothing moved
    bench.now += timedelta(minutes=31)
    assert dict(writer.summary_due(bench.world.mine).counts) == {"inserted": 1}
    bench.no_force()


def test_too_little_budget_left_moves_nothing(bench: Bench) -> None:
    bench.notebook(rmdoc())
    settings = NotebookWriteSettings(
        timezone=ZONE, run_budget=timedelta(seconds=60), insert_reserve=timedelta(seconds=600)
    )
    assert dict(bench.writer(settings).summary_due(bench.world.mine).counts) == {
        "budget_exhausted": 1
    }
    assert "mv" not in _verbs(bench) and bench.put_args() == []
    assert bench.fake.load()["entries"][PATH]["id"] == DOCUMENT_ID


def test_the_restore_runs_even_when_the_run_budget_is_spent(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.notebook(rmdoc())
    real = time.monotonic

    def put_document(self: RmapiDelivery, folder: str, name: str, archive: bytes) -> None:
        # The upload used up the whole run budget and then failed.
        monkeypatch.setattr(time, "monotonic", lambda: real() + 100_000)
        raise NotebookDeliveryError("timeout")

    monkeypatch.setattr(RmapiDelivery, "put_document", put_document)
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"put_failed": 1}
    entries = bench.fake.load()["entries"]
    assert entries[PATH]["id"] == DOCUMENT_ID and ARCHIVED not in entries
    assert bench.state()["summary_blocked_reason"] == "put_failed"


def test_an_upload_that_landed_but_reported_failure_is_verified_not_moved_back(
    bench: Bench,
) -> None:
    bench.notebook(rmdoc())
    bench.fake.flag("put_document_lands_then_fails")
    before = _ink(bench.fake.stored_archive(PATH))
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"inserted": 1}
    assert _verbs(bench).count("mv") == 1  # never moved back over the upload
    assert _ink(bench.fake.stored_archive(PATH)) == before
    assert ARCHIVED in bench.fake.load()["entries"]
    bench.no_force()


def test_something_else_at_the_path_after_a_failed_upload_is_never_moved_over(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.notebook(rmdoc())
    real = RmapiDelivery.put_document

    def put_document(self: RmapiDelivery, folder: str, name: str, archive: bytes) -> None:
        # The upload landed under an id the cloud chose, then the call failed.
        real(self, folder, name, archive)
        state = bench.fake.load()
        state["entries"][PATH]["id"] = "cloud-assigned-id"
        bench.fake.save()
        raise NotebookDeliveryError("timeout")

    monkeypatch.setattr(RmapiDelivery, "put_document", put_document)
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"put_uncertain": 1}
    assert _verbs(bench).count("mv") == 1
    assert bench.state()["blocked_reason"] == "put_uncertain"
    assert {
        "event": "notebook_summary.notice",
        "notice": "put_uncertain",
        "archive": ARCHIVED.rpartition("/")[0],
    } in bench.logs
    monkeypatch.setattr(RmapiDelivery, "put_document", real)
    # The operator checks it and clears the block; the pages recorded as
    # pending are adopted as the summary (never frozen as `external`), so a
    # revision replaces them.
    assert unblock_notebook(bench.world.engine, bench.world.mine, PATH) == "unblocked"
    _revise(bench)
    assert dict(writer.summary_due(bench.world.mine).counts) == {"replaced": 1}
    texts = _texts(bench.fake.stored_archive(PATH))
    assert sum(1 for text in texts if "PLAUD SUMMARY" in text) == 1 and "revised" in texts[0]
    bench.no_force()


def _attach(bench: Bench, meeting_id: str, folder: str) -> None:
    text = "[00:00] Synthetic: hello"
    with bench.world.engine.begin() as connection:
        connection.execute(
            meeting_transcripts.insert().values(
                transcript_id=issue_identifier(IdKind.MEETING_TRANSCRIPT),
                principal_id=bench.world.mine,
                meeting_id=meeting_id,
                version_number=1,
                is_current=True,
                workspace_id="mcp",
                path=f"{folder}/transcript.md",
                sha256=hashlib.sha256(f"{meeting_id}{text}".encode()).hexdigest(),
                size_bytes=len(text),
                format="timestamped_md_v1",
                utterance_count=1,
                last_offset_seconds=0,
                character_count=len(text),
                content_text=text,
                attached_by=bench.world.mine,
                attached_at=bench.now,
            )
        )


def test_a_transcript_folder_attached_to_two_meetings_is_never_a_summary_source(
    bench: Bench,
) -> None:
    other = _meeting(bench.world, "## Notes\n- typed by hand", title="Synthetic cancelled")
    other_path = "/TBR/TBR Meetings/20261204-1600-Synthetic-cancelled"
    with bench.world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(
            bench.world.mine, _record(other, remote_path=other_path)
        )
    bench.notebook(rmdoc())
    bench.fake.document(
        other_path, id_="0b1d2c3e-4f50-6172-8394-000000000002", modified="2026-09-15T10:00:00Z"
    )
    bench.fake.archive(other_path, rmdoc())
    folder = "My PA/Meetings/2026-09-15 Synthetic recording"
    (bench.world.root / folder).mkdir(parents=True)
    (bench.world.root / folder / "summary.md").write_text(
        "## Plaud Summary\n- The recording's summary", encoding="utf-8"
    )
    # Attached to the other Meeting only: its own folder, its own summary.
    _attach(bench, other, folder)
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"inserted": 2}
    # Now the same folder is attached to this Meeting too: it is no longer the
    # other Meeting's alone, so nothing is taken from it.
    _attach(bench, bench.meeting_id, folder)
    (bench.world.root / folder / "summary.md").write_text(
        "## Plaud Summary\n- A revised summary", encoding="utf-8"
    )
    puts = len(bench.put_args())
    counts = dict(writer.summary_due(bench.world.mine).counts)
    assert counts == {"unchanged": 1, "summary_ambiguous": 1}
    assert len(bench.put_args()) == puts
    bench.no_force()


def test_a_long_client_id_never_cuts_the_marker_so_a_re_transcription_replaces(
    bench: Bench,
) -> None:
    client = ("Client-" + "AbCdEfGhJkMnPqRsTuVwXyZ0123456789" * 7)[:200]
    bench.notebook(rmdoc())
    bench.pull().run_due(bench.world.mine)
    bench.submit(text="First reading", client=client)
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"appended": 1}
    first = _pages(bench.fake.stored_archive(PATH))
    bench.now += timedelta(minutes=5)
    bench.submit(text="Second reading", client=client)
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"appended": 1}
    archive = bench.fake.stored_archive(PATH)
    texts = _texts(archive)
    assert _pages(archive) == first
    assert "First reading" not in "".join(texts) and "Second reading" in "".join(texts)
    bench.no_force()


def test_a_shorter_re_transcription_leaves_no_old_typed_page_behind(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.pull().run_due(bench.world.mine)
    bench.submit((2, 4), text="Long first reading. " + "word " * 390)
    bench.writer().append_due(bench.world.mine)
    long = _pages(bench.fake.stored_archive(PATH))
    assert long >= 6  # at least two typed pages
    bench.now += timedelta(minutes=5)
    bench.submit(text="Short second reading")
    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"appended": 1}
    archive = bench.fake.stored_archive(PATH)
    assert _pages(archive) == 5
    assert "Long first reading" not in "".join(_texts(archive))
    bench.no_force()


def test_a_stroke_lost_by_the_append_blocks_and_fails_the_read(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.pull().run_due(bench.world.mine)
    bench.submit()
    bench.fake.flag("drop_rm_on_content_only")
    counts = dict(bench.writer().append_due(bench.world.mine).counts)
    assert counts == {"ink_missing_after_append": 1}
    assert bench.state()["blocked_reason"] == "ink_missing_after_append"
    assert bench.rows() == [(1, "failed")]
    assert any(log.get("notice") == "ink_missing_after_append" for log in bench.logs)
    bench.no_force()


def test_unblock_waits_for_the_notebook_lock(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.fake.flag("fail_put_document")
    bench.writer().summary_due(bench.world.mine)
    assert bench.state()["summary_blocked_reason"] == "put_failed"
    with single_flight(bench.world.engine, key=MEETING_NOTEBOOKS_LOCK_KEY) as held:
        assert held
        assert unblock_notebook(bench.world.engine, bench.world.mine, PATH) == "lock_held"
    assert bench.state()["summary_blocked_reason"] == "put_failed"
    assert unblock_notebook(bench.world.engine, bench.world.mine, PATH) == "unblocked"


def test_a_name_rmapi_would_glob_is_refused_before_any_download(bench: Bench) -> None:
    other = _meeting(bench.world, SUMMARY, title="Synthetic glob")
    glob_path = "/TBR/TBR Meetings/20261204-1600-Synthetic*glob"
    with bench.world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(
            bench.world.mine, _record(other, remote_path=glob_path)
        )
    bench.notebook(rmdoc())
    counts = dict(bench.writer().summary_due(bench.world.mine).counts)
    assert counts == {"inserted": 1, "name_unsupported": 1}
    assert not any(glob_path in " ".join(call["args"]) for call in bench.fake.calls())


# ---- WP-RMNT-2 corrective cycle 2 ------------------------------------------------------


def _summary_notices(bench: Bench, code: str) -> list[Mapping[str, object]]:
    return [log for log in bench.logs if log.get("notice") == code]


def test_a_move_that_landed_but_reported_failure_is_moved_back_and_blocked(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Delta review P7: rmapi's `mv` completes, then exits non-zero (a timeout).
    bench.notebook(rmdoc())
    real = RmapiDelivery.move
    calls: list[str] = []

    def move(self: RmapiDelivery, path: str, folder: str) -> None:
        calls.append(path)
        real(self, path, folder)
        if len(calls) == 1:
            raise NotebookDeliveryError("timeout")

    monkeypatch.setattr(RmapiDelivery, "move", move)
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"move_uncertain": 1}
    entries = bench.fake.load()["entries"]
    # Never stranded in the archive: the original is back at its path.
    assert entries[PATH]["id"] == DOCUMENT_ID and ARCHIVED not in entries
    assert bench.put_args() == []
    state = bench.state()
    assert (state["blocked_reason"], state["summary_blocked_reason"]) == (None, "move_uncertain")
    assert _summary_notices(bench, "move_uncertain")
    assert dict(writer.summary_due(bench.world.mine).counts) == {"summary_blocked": 1}
    bench.no_force()


def test_a_move_that_cannot_be_undone_blocks_both_steps(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.notebook(rmdoc())
    real = RmapiDelivery.move
    calls: list[str] = []

    def move(self: RmapiDelivery, path: str, folder: str) -> None:
        calls.append(path)
        if len(calls) == 1:
            real(self, path, folder)
        raise NotebookDeliveryError("timeout")  # landed once, then never again

    monkeypatch.setattr(RmapiDelivery, "move", move)
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"move_uncertain": 1}
    assert ARCHIVED in bench.fake.load()["entries"]  # the original, kept safe there
    assert bench.state()["blocked_reason"] == "move_uncertain"
    assert {
        "event": "notebook_summary.notice",
        "notice": "move_uncertain",
        "archive": ARCHIVED.rpartition("/")[0],
    } in bench.logs


def test_a_move_that_did_not_happen_is_retried_not_blocked(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.fake.answer("mv", code=1, stderr="Error:  timeout\n")
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"move_failed": 1}
    assert bench.fake.load()["entries"][PATH]["id"] == DOCUMENT_ID
    state = bench.state()
    assert (state["blocked_reason"], state["summary_blocked_reason"]) == (None, None)


def test_a_summary_refusal_never_stops_the_append(bench: Bench) -> None:
    members = _members(rmdoc())
    members["loose-member.txt"] = b"a member the rebuild does not know"
    bench.notebook(_zip(members))
    bench.pull().run_due(bench.world.mine)
    bench.submit()
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"member_unknown": 1}
    state = bench.state()
    assert (state["blocked_reason"], state["summary_blocked_reason"]) == (None, "member_unknown")
    # The summary block stops the summary only: the append still runs.
    assert dict(writer.append_due(bench.world.mine).counts) == {"appended": 1}
    assert dict(writer.summary_due(bench.world.mine).counts) == {"summary_blocked": 1}
    # `unblock` clears the summary block too.
    assert unblock_notebook(bench.world.engine, bench.world.mine, PATH) == "unblocked"
    assert bench.state()["summary_blocked_reason"] is None
    bench.no_force()


def test_strokes_moved_by_the_append_block_instead_of_looping(bench: Bench) -> None:
    bench.notebook(rmdoc(inked={1: b"ink-one", 3: b"ink-three"}))
    bench.pull().run_due(bench.world.mine)
    bench.submit()
    bench.fake.flag("swap_rm_on_content_only")
    counts = dict(bench.writer().append_due(bench.world.mine).counts)
    assert counts == {"ink_moved_after_append": 1}
    assert bench.state()["blocked_reason"] == "ink_moved_after_append"
    assert bench.rows() == [(1, "stale")]
    assert any(log.get("notice") == "ink_moved_after_append" for log in bench.logs)
    bench.no_force()


# ---- WP-RMNT-2b: throttling, unopened notebooks, an append not yet synced -------------

THROTTLED: Final = (
    "Error: failed to renew user token: 429 Too Many Requests "
    "token eyJhbGciOiJIUzI1NiJ9.payloadpayload.signature"
)


def _second_notebook(bench: Bench) -> str:
    """Another delivered Meeting with its own summary, after PATH in the due order."""
    other = _meeting(bench.world, SUMMARY, title="Synthetic second")
    other_path = "/TBR/TBR Meetings/20261204-1600-Synthetic-second"
    with bench.world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(
            bench.world.mine, _record(other, remote_path=other_path)
        )
    bench.fake.document(other_path, id_="0b1d2c3e-4f50-6172-8394-000000000002")
    bench.fake.archive(other_path, rmdoc())
    return other_path


def test_a_throttled_cloud_stops_the_run_and_logs_the_redacted_detail(bench: Bench) -> None:
    bench.notebook(rmdoc())
    _second_notebook(bench)
    bench.fake.answer("stat", code=1, stderr=THROTTLED)
    counts = dict(bench.writer().summary_due(bench.world.mine).counts)
    # The first throttled call ends the run: the second notebook is not tried.
    assert counts == {"rate_limited": 1, "circuit_open": 1}
    assert _verbs(bench) == ["stat"]
    (line,) = [log for log in bench.logs if log.get("event") == "notebook_summary.notebook"]
    assert line["outcome"] == "rate_limited"
    detail = str(line["detail"])
    assert "429" in detail and "eyJ" not in detail and len(detail) <= 300
    # Nothing recorded: no block, retried next run.
    assert bench.state() is None


def test_an_unopened_notebook_gets_no_summary_and_is_not_downloaded_again(
    bench: Bench,
) -> None:
    bench.notebook(unopened_rmdoc())
    writer = bench.writer()
    assert dict(writer.summary_due(bench.world.mine).counts) == {"notebook_unopened": 1}
    assert bench.state() is None  # no summary block, nothing recorded
    assert not [log for log in bench.logs if log.get("event") == "notebook_summary.notebook"]
    calls = len(bench.fake.calls())
    assert dict(writer.summary_due(bench.world.mine).counts) == {"notebook_unopened": 1}
    assert [call["args"][0] for call in bench.fake.calls()[calls:]] == ["stat"]
    # A new version under the same ModifiedClient is downloaded again (nit 8).
    state = bench.fake.load()
    state["entries"][PATH]["version"] += 1
    bench.fake.save()
    calls = len(bench.fake.calls())
    assert dict(writer.summary_due(bench.world.mine).counts) == {"notebook_unopened": 1}
    assert [call["args"][0] for call in bench.fake.calls()[calls:]] == ["stat", "get"]
    # Opened on the tablet (a new identity): looked at again, and inserted.
    bench.sync(rmdoc(), pages=4, stamp="2026-09-15T10:00:50Z")
    assert dict(writer.summary_due(bench.world.mine).counts) == {"inserted": 1}
    bench.no_force()


def test_the_summary_waits_for_the_tablet_to_list_appended_pages(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.pull().run_due(bench.world.mine)
    bench.submit()
    bench.fake.flag("keep_content_on_content_only")
    writer = bench.writer()
    assert dict(writer.append_due(bench.world.mine).counts) == {"appended": 1}
    before = bench.fake.stored_archive(PATH)
    for run in range(2):
        calls = len(bench.fake.calls())
        counts = dict(writer.summary_due(bench.world.mine).counts)
        assert counts == {"awaiting_tablet_sync": 1}
        state = bench.state()
        assert state is None or (state["blocked_reason"], state["summary_blocked_reason"]) == (
            None,
            None,
        )
        if run:
            # Unchanged since the deferral: a `stat`, nothing downloaded.
            assert [call["args"][0] for call in bench.fake.calls()[calls:]] == ["stat"]
    assert "mv" not in _verbs(bench)
    assert bench.fake.stored_archive(PATH) == before


def _age_the_append(bench: Bench, days: int) -> None:
    with bench.world.engine.begin() as connection:
        connection.execute(
            meeting_notebook_reads.update().values(
                appended_at=meeting_notebook_reads.c.appended_at - timedelta(days=days)
            )
        )


def test_the_wait_for_the_tablet_ends_in_the_content_incomplete_block(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.pull().run_due(bench.world.mine)
    bench.submit()
    bench.fake.flag("keep_content_on_content_only")
    writer = bench.writer()
    assert dict(writer.append_due(bench.world.mine).counts) == {"appended": 1}
    assert dict(writer.summary_due(bench.world.mine).counts) == {"awaiting_tablet_sync": 1}
    _age_the_append(bench, 6)
    assert dict(writer.summary_due(bench.world.mine).counts) == {"awaiting_tablet_sync": 1}
    _age_the_append(bench, 2)  # eight days since the append: no longer waited for
    assert dict(writer.summary_due(bench.world.mine).counts) == {"content_incomplete": 1}
    assert bench.state()["summary_blocked_reason"] == "content_incomplete"
    assert "mv" not in _verbs(bench)


def test_a_middle_page_missing_besides_typed_pages_still_blocks(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.pull().run_due(bench.world.mine)
    bench.submit()
    bench.fake.flag("keep_content_on_content_only")
    writer = bench.writer()
    assert dict(writer.append_due(bench.world.mine).counts) == {"appended": 1}
    members = _members(bench.fake.stored_archive(PATH))
    name = f"{DOCUMENT_ID}.content"
    content = json.loads(members[name])
    # Drop the un-inked third page: a user page is unnamed too, not only the typed block.
    content["cPages"]["pages"] = [
        page for page in content["cPages"]["pages"] if page["id"] != PAGE_IDS[2]
    ]
    members[name] = json.dumps(content).encode()
    bench.fake.archive(PATH, _zip(members))
    assert dict(writer.summary_due(bench.world.mine).counts) == {"content_incomplete": 1}
    assert bench.state()["summary_blocked_reason"] == "content_incomplete"


def test_a_content_missing_a_users_page_still_blocks_the_summary(bench: Bench) -> None:
    # The PDF's fifth page is no typed transcription page: not an unsynced append.
    bench.notebook(rmdoc(pages=4, pdf=typed_pdf(5)))
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"content_incomplete": 1}
    assert bench.state()["summary_blocked_reason"] == "content_incomplete"


@pytest.mark.parametrize("name", ["coded", "plain"])
def test_a_notebook_from_before_the_new_citations_is_read_and_written_as_ever(
    bench: Bench, name: str
) -> None:
    """Drawn by main 73668b25e: its pen notes, their transcription and the summary keep their
    pages under the code that would draw it with other words."""
    sample = (
        Path(__file__).parents[1] / "fixtures" / "notebooks_before_citations" / f"{name}.pdf.b64"
    )
    before = rmdoc(
        pages=5, pdf=base64.b64decode(sample.read_bytes()), inked={1: b"ink-one", 3: b"ink-three"}
    )
    printed = _texts(before)
    assert len(printed) == 5 and "email_Crane" in "".join(printed)
    bench.notebook(before, pages=5)
    pull = bench.pull()
    assert dict(pull.run_due(bench.world.mine).counts) == {"pulled": 1}
    bench.submit(pages=(2, 4), text="Written before the install")
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"inserted": 1}
    archive = bench.fake.stored_archive(PATH)
    front = _pages(archive) - 5
    texts = _texts(archive)
    assert front >= 1 and "Synthetic decision one" in "".join(texts[:front])
    # Not one printed word is another, and every stroke is on the page it was written on.
    assert texts[front:] == printed and _ink(archive) == _ink(before)
    assert bench.pulled(pull) == {"unchanged"} and bench.rows() == [(1, "transcribed")]

    assert dict(bench.writer().append_due(bench.world.mine).counts) == {"appended": 1}
    archive = bench.fake.stored_archive(PATH)
    texts = _texts(archive)
    assert texts[front : front + 5] == printed and _ink(archive) == _ink(before)
    typed = "".join(texts[front + 5 :])
    assert "Written before the install" in typed and "NOT HANDWRITING" in typed
    assert bench.pulled(pull) == {"unchanged"} and bench.rows() == [(1, "appended")]
    bench.no_force()
