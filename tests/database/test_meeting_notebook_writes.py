"""WP-RMNT-2: the transcription append and the Plaud summary insert, end to end.

The fake rmapi executable (`tests/meeting_notebook_fake_rmapi.py`) stands in
for the cloud: never the real reMarkable cloud. It exits 97 and records a
violation if `put --force` is ever run over a document with ink, and every test
here asserts it never was. pdfium and reportlab render for real (DejaVu fonts,
or the test skips); the notebooks are synthetic.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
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
from my_pa.contracts.ports import NotebookDeliveryError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.model import (
    MeetingCreateRequest,
    MeetingNotesMode,
    MeetingUpdateRequest,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.meeting_notebooks.pages import PdfiumNotebookPages
from my_pa.infrastructure.meeting_notebooks.typed_pages import TypedPages
from my_pa.infrastructure.persistence.tables import (
    meeting_notebook_read_pages,
    meeting_notebook_reads,
    meeting_notebook_writes,
)
from tests.database.test_meeting_application import ZONE, Harness, _partition
from tests.database.test_meeting_notebooks import START, World, _record
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.meeting_notebook_fixtures import notebook_fonts
from tests.notebook_reads_fixtures import (
    DOCUMENT_ID,
    PAGE_IDS,
    annotated_pdf,
    rmdoc,
    transcription,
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
    return list(TypedPages(notebook_fonts()).page_texts(_pdf(archive)))


@dataclass
class Bench:
    world: World
    fake: FakeRmapi
    meeting_id: str
    now: datetime = AFTER

    def pull(self) -> NotebookReadsPull:
        store = FilesystemFileWorkspaceStore(self.world.root)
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

    def writer(self, *, ids: list[str] | None = None) -> NotebookWriter:
        store = FilesystemFileWorkspaceStore(self.world.root)
        counter = iter(range(1, 10_000))
        return NotebookWriter(
            sessions=notebook_read_sessions(self.world.engine),
            writer=self.fake.delivery(),
            renderer=TypedPages(notebook_fonts()),
            stores=lambda _workspace: store,
            settings=NotebookWriteSettings(timezone=ZONE),
            clock=lambda: self.now,
            log=lambda _fields: None,
            new_id=lambda: f"5a000000-0000-4000-8000-{next(counter):012d}",
        )

    def notebook(self, archive: bytes, *, pages: int = 4, modified: str = "m1") -> None:
        self.fake.document(PATH, id_=DOCUMENT_ID, modified=f"2026-12-07T10:00:{modified[-1]}0Z")
        self.fake.archive(PATH, archive)
        self.fake.annotated(PATH, annotated_pdf(pages))

    def sync(self, archive: bytes, *, pages: int, stamp: str) -> None:
        """The tablet synced: new bytes and a new ModifiedClient, same document."""
        self.fake.archive(PATH, archive)
        self.fake.annotated(PATH, annotated_pdf(pages))
        state = self.fake.load()
        state["entries"][PATH]["modified"] = stamp
        self.fake.save()

    def submit(self, pages: tuple[int, ...] = (2,), text: str = "Synthetic line [?]") -> str:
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
            client_id="synthetic-client",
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
    notebook_fonts()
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
    bench.sync(rmdoc(inked={1: b"ink-one", 3: b"more ink"}), pages=4, stamp="2026-12-07T11:00:00Z")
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
    bench.sync(buffer.getvalue(), pages=total, stamp="2026-12-07T12:00:00Z")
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
    fonts = TypedPages(notebook_fonts())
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


def test_a_failed_upload_puts_the_original_back(bench: Bench) -> None:
    bench.notebook(rmdoc())
    bench.fake.flag("fail_put_document")
    before = bench.fake.stored_archive(PATH)
    assert dict(bench.writer().summary_due(bench.world.mine).counts) == {"put_failed": 1}
    entries = bench.fake.load()["entries"]
    assert entries[PATH]["id"] == DOCUMENT_ID
    assert bench.fake.stored_archive(PATH) == before
    assert bench.state()["blocked_reason"] is None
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
            bench.sync(rmdoc(inked={1: b"ink-one", 3: b"new"}), pages=4, stamp="2026-12-07T13:00Z")
        return original(path)

    delivery.download = download  # type: ignore[method-assign]
    writer._writer = delivery
    assert dict(writer.summary_due(bench.world.mine).counts) == {"changed_during_insert": 1}
    assert [args[0] for args in (call["args"] for call in bench.fake.calls())].count("mv") == 0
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
    bench.sync(buffer.getvalue(), pages=summary + 4, stamp="2026-12-07T14:00:00Z")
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
