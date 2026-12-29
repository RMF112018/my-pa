"""WP-RMNT-1: the notebook read pull, its tables and the `notebooks.transcription.*` payloads.

A fake in-process puller (never rmapi, never the cloud) serves synthetic
`.rmdoc` archives and annotation PDFs; pdfium renders them for real; the
files workspace is a temporary directory.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.application import meeting_notebook_reads as reads_module
from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError, SafeDetail
from my_pa.application.meeting_notebook_reads import (
    NotebookReadSettings,
    NotebookReadsPull,
    pages_payload,
    pending_payload,
    submit_payload,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.gateway import notebook_read_sessions
from my_pa.contracts.ports import NotebookDeliveryError, RemoteDocument
from my_pa.domain.meeting.notebook_reads import PAGES_SCHEMA
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.meeting_notebooks.pages import PdfiumNotebookPages
from my_pa.infrastructure.persistence.tables import (
    meeting_notebook_read_pages,
    meeting_notebook_reads,
)
from tests.database.test_meeting_application import ZONE, Harness, _partition
from tests.database.test_meeting_notebooks import START, World, _record
from tests.database.test_meeting_record import World as RecordWorld
from tests.notebook_reads_fixtures import annotated_pdf, rmdoc, transcription, unopened_rmdoc

pytestmark = pytest.mark.database

AFTER: Final = START + timedelta(minutes=30 + 20)


@dataclass
class Puller:
    """An in-process NotebookPullPort: one synthetic document per path."""

    docs: dict[str, RemoteDocument] = field(default_factory=dict)
    archives: dict[str, bytes] = field(default_factory=dict)
    pdfs: dict[str, bytes] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    bump_on_geta: bool = False
    #: WP-RMNT-2b: `stat` raises this (an rmapi failure) when set.
    stat_error: NotebookDeliveryError | None = None

    def set(
        self, path: str, archive: bytes, pdf: bytes, modified: str, document_id: str = "doc-1"
    ) -> None:
        self.docs[path] = RemoteDocument(document_id, 1, modified)
        self.archives[path] = archive
        self.pdfs[path] = pdf

    def stat(self, path: str) -> RemoteDocument | None:
        self.calls.append(("stat", path))
        if self.stat_error is not None:
            raise self.stat_error
        return self.docs.get(path)

    def with_time_left(self, seconds: float) -> Puller:
        return self

    def download(self, path: str) -> bytes:
        self.calls.append(("get", path))
        return self.archives[path]

    def annotations(self, path: str) -> bytes:
        self.calls.append(("geta", path))
        if self.bump_on_geta:
            self.docs[path] = RemoteDocument("doc-1", 2, "2026-12-09T09:59:59Z")
        return self.pdfs[path]

    def verbs(self) -> list[str]:
        return [verb for verb, _ in self.calls]


@dataclass
class Reads:
    world: World
    puller: Puller
    path: str
    meeting_id: str
    now: datetime = AFTER
    logs: list[dict[str, object]] = field(default_factory=list)

    def service(self, *, meetings: bool = True) -> NotebookReadsPull:
        store = FilesystemFileWorkspaceStore(self.world.root, disk_reserve_bytes=0)
        return NotebookReadsPull(
            sessions=notebook_read_sessions(self.world.engine),
            unit_of_work=ingest_unit_of_work(self.world.engine),
            stores=lambda _workspace: store,
            pull=self.puller,
            renderer=PdfiumNotebookPages(),
            settings=NotebookReadSettings(workspace_id="mcp", timezone=ZONE, meetings=meetings),
            clock=lambda: self.now,
            log=lambda fields: self.logs.append(dict(fields)),
        )

    def sessions(self):  # noqa: ANN201 - the session factory
        return notebook_read_sessions(self.world.engine)


@pytest.fixture
def reads(db_engine: Engine, tmp_path: Path) -> Reads:
    root = tmp_path / "workspace"
    root.mkdir()
    with db_engine.begin() as connection:
        mine = _partition(connection).principal_id
        theirs = _partition(connection).principal_id
    world = World(db_engine, Harness(db_engine), root, mine, theirs)
    meeting_id = world.meeting()
    path = "/TBR/TBR Meetings/20261204-1510-Synthetic-notebook-sync"
    # The WP-RMNB ledger row a delivery writes (no fonts needed here).
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(mine, _record(meeting_id, remote_path=path))
    return Reads(world, Puller(), path, meeting_id)


def _rows(engine: Engine) -> list[tuple[int, str]]:
    with engine.connect() as connection:
        return [
            (row.version, row.status)
            for row in connection.execute(
                select(meeting_notebook_reads.c.version, meeting_notebook_reads.c.status).order_by(
                    meeting_notebook_reads.c.version
                )
            )
        ]


def test_the_meetings_reading_switch_leaves_their_notebooks_unread(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    off = reads.service(meetings=False).run_due(reads.world.mine)
    assert (off.due, dict(off.counts), _rows(reads.world.engine)) == (0, {}, [])
    assert reads.service().run_due(reads.world.mine).due == 1


def test_a_new_ink_set_is_one_pending_read_with_png_pages_and_a_nas_copy(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    assert dict(service.run_due(reads.world.mine).counts) == {"pulled": 1}
    assert _rows(reads.world.engine) == [(1, "pending")]
    listed = pending_payload(reads.sessions(), reads.world.mine, limit=20, cursor=None)
    (read,) = listed["reads"]  # type: ignore[misc]
    assert read["ink_pages"] == [2, 4] and read["page_count"] == 4
    assert read["meeting_id"] == reads.meeting_id
    name = reads.path.rpartition("/")[2]
    folders = list((reads.world.root / "My PA/Notebooks/Annotated").glob(f"*/{name}/v1"))
    assert len(folders) == 1
    assert sorted(entry.name for entry in folders[0].iterdir()) == [
        f"{name}.annotations.pdf",
        "page-02.png",
        "page-04.png",
    ]
    # The same cloud identity again: one stat, no download.
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts) == {"unchanged": 1}
    assert reads.puller.verbs() == ["stat"]


def test_changed_ink_is_a_new_version_and_the_old_one_goes_stale(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    reads.puller.set(
        reads.path,
        rmdoc(inked={1: b"ink-one", 3: b"more"}),
        annotated_pdf(4),
        "2026-12-07T11:00:00Z",
    )
    assert dict(service.run_due(reads.world.mine).counts)["pulled"] == 1
    assert _rows(reads.world.engine) == [(1, "stale"), (2, "pending")]


def test_a_sync_without_new_ink_touches_and_never_runs_geta(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T12:00:00Z")
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts)["unchanged"] == 1
    assert reads.puller.verbs() == ["stat", "get"]
    assert _rows(reads.world.engine) == [(1, "pending")]


def test_a_notebook_without_ink_writes_nothing_and_is_not_downloaded_again(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(inked={}), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    assert dict(service.run_due(reads.world.mine).counts)["no_ink"] == 1
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts)["no_ink"] == 1
    assert reads.puller.verbs() == ["stat"]
    assert _rows(reads.world.engine) == []


def test_a_sync_during_the_pull_and_a_page_mismatch_write_nothing(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    reads.puller.bump_on_geta = True
    service = reads.service()
    assert dict(service.run_due(reads.world.mine).counts)["changed_during_pull"] == 1
    reads.puller.bump_on_geta = False
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(3), "2026-12-07T10:00:00Z")
    assert dict(service.run_due(reads.world.mine).counts)["page_count_mismatch"] == 1
    assert _rows(reads.world.engine) == []


def test_only_meetings_that_ended_inside_the_window_are_due(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    reads.now = START + timedelta(minutes=30 + 5)
    assert reads.service().run_due(reads.world.mine).due == 0
    reads.now = START + timedelta(days=8)
    assert reads.service().run_due(reads.world.mine).due == 0
    reads.now = AFTER
    assert reads.service().run_due(reads.world.theirs).due == 0


def test_pages_submit_and_export_round_trip(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    mine = reads.world.mine
    (read,) = pending_payload(reads.sessions(), mine, limit=20, cursor=None)["reads"]  # type: ignore[misc]
    read_id, version, digest = read["read_id"], read["version"], read["ink_set_sha256"]
    answer = pages_payload(reads.sessions(), mine, read_id=read_id, version=version, pages=None)
    assert answer["schema"] == PAGES_SCHEMA
    assert [page["page"] for page in answer["pages"]] == [2, 4]  # type: ignore[index]
    assert answer["next_pages"] == []
    first = answer["pages"][0]  # type: ignore[index]
    assert "Field Notes - Person 2" in first["typed_text"]
    assert first["heading"] == "Field Notes - Person 2"
    assert first["image"]["media_type"] == "image/png"
    with pytest.raises(InvalidRequestError):
        pages_payload(reads.sessions(), mine, read_id=read_id, version=version, pages=(1,))
    with pytest.raises(ConflictError):
        pages_payload(reads.sessions(), mine, read_id=read_id, version=9, pages=None)
    with pytest.raises(NotFoundError):
        pages_payload(
            reads.sessions(), reads.world.theirs, read_id=read_id, version=version, pages=None
        )
    at = AFTER + timedelta(minutes=5)
    kwargs = {"client_id": "chatgpt", "read_id": read_id, "version": version, "at": at}
    with pytest.raises(ConflictError):
        submit_payload(
            reads.sessions(), mine, ink_set_sha256="0" * 64, transcription=transcription(), **kwargs
        )
    with pytest.raises(InvalidRequestError):
        submit_payload(
            reads.sessions(),
            mine,
            ink_set_sha256=digest,
            transcription=transcription((3,)),
            **kwargs,
        )
    stored = submit_payload(
        reads.sessions(), mine, ink_set_sha256=digest, transcription=transcription(), **kwargs
    )
    assert stored["replayed"] is False and stored["status"] == "transcribed"
    again = submit_payload(
        reads.sessions(), mine, ink_set_sha256=digest, transcription=transcription(), **kwargs
    )
    assert again["replayed"] is True
    assert again["transcription_id"] == stored["transcription_id"]
    assert pending_payload(reads.sessions(), mine, limit=20, cursor=None)["reads"] == []
    assert service.export(mine) == {"exported": 1}
    folder = next((reads.world.root / "My PA/Notebooks/Annotated").glob("*/*/v1"))
    exported = json.loads((folder / f"transcription-{stored['transcription_id']}.json").read_text())
    assert exported["pages"][0]["entries"][0]["text"] == "Synthetic line [?]"
    assert (folder / f"transcription-{stored['transcription_id']}.md").exists()
    assert service.export(mine) == {}


def test_pull_now_reaches_a_path_outside_the_ledger(reads: Reads) -> None:
    pilot = "/TBR/TBR Standup/20261204-0900-Synthetic-pilot"
    reads.puller.set(pilot, rmdoc(), annotated_pdf(4), "2026-12-04T10:00:00Z")
    outcome = reads.service().pull_now(reads.world.mine, reads.meeting_id, pilot)
    assert outcome.code == "pulled" and outcome.version == 1
    refused = reads.service().pull_now(reads.world.theirs, reads.meeting_id, pilot)
    assert refused.code == "not_found"


def test_page_and_transcription_rows_are_append_only(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    reads.service().run_due(reads.world.mine)
    with pytest.raises(DBAPIError) as refusal, reads.world.engine.begin() as connection:
        connection.execute(meeting_notebook_read_pages.update().values(typed_text="changed"))
    assert "append" in str(refusal.value).lower()
    with pytest.raises(DBAPIError), reads.world.engine.begin() as connection:
        connection.execute(text("DELETE FROM knowledge.meeting_notebook_transcriptions"))
        connection.execute(meeting_notebook_read_pages.delete())


def test_one_live_read_per_path(reads: Reads) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    reads.service().run_due(reads.world.mine)
    with pytest.raises(IntegrityError) as refusal, reads.world.engine.begin() as connection:
        row = dict(connection.execute(select(meeting_notebook_reads)).mappings().one())
        row.update(read_id="nbrd_Synthetic0002", version=2)
        del row["daily_pages"]
        connection.execute(meeting_notebook_reads.insert().values(**row))
    assert "one_live_notebook_read_per_path" in str(refusal.value)


def test_the_nas_copy_never_overwrites_a_different_file(reads: Reads) -> None:
    """Create-only: a different file already at a page path stays; the read is still stored."""
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    name = reads.path.rpartition("/")[2]
    day = START.astimezone(ZoneInfo(ZONE)).date().isoformat()
    folder = reads.world.root / "My PA/Notebooks/Annotated" / day / name / "v1"
    folder.mkdir(parents=True)
    (folder / "page-02.png").write_bytes(b"someone else's file")
    service = reads.service()
    assert dict(service.run_due(reads.world.mine).counts)["pulled"] == 1
    assert (folder / "page-02.png").read_bytes() == b"someone else's file"
    assert _rows(reads.world.engine) == [(1, "pending")]
    with reads.world.engine.connect() as connection:
        assert connection.execute(select(meeting_notebook_reads.c.nas_folder)).scalar() is None


# ---- corrective cycle 1 -------------------------------------------------------------


def _submit(reads: Reads, read: dict[str, object], **overrides: object) -> dict[str, object]:
    arguments: dict[str, object] = {
        "client_id": "chatgpt",
        "read_id": read["read_id"],
        "version": read["version"],
        "ink_set_sha256": read["ink_set_sha256"],
        "transcription": transcription(),
        "at": AFTER + timedelta(minutes=5),
    }
    arguments.update(overrides)
    return submit_payload(reads.sessions(), reads.world.mine, **arguments)  # type: ignore[arg-type]


def _pending(reads: Reads) -> list[dict[str, object]]:
    listed = pending_payload(reads.sessions(), reads.world.mine, limit=20, cursor=None)
    return listed["reads"]  # type: ignore[return-value]


def _two_pilots(reads: Reads, *, block_first: bool) -> tuple[str, str, Path]:
    """Two reads of one Meeting, oldest first; optionally a foreign file blocks the first."""
    first = "/TBR/TBR Standup/20261204-0900-Synthetic-first"
    second = "/TBR/TBR Standup/20261204-0900-Synthetic-second"
    day = START.astimezone(ZoneInfo(ZONE)).date().isoformat()
    blocked = reads.world.root / "My PA/Notebooks/Annotated" / day / "20261204-0900-Synthetic-first"
    if block_first:
        (blocked / "v1").mkdir(parents=True)
        (blocked / "v1" / "page-02.png").write_bytes(b"someone else's file")
    for path in (first, second):
        reads.puller.set(path, rmdoc(), annotated_pdf(4), "2026-12-04T10:00:00Z")
        reads.now += timedelta(seconds=1)
        assert reads.service().pull_now(reads.world.mine, reads.meeting_id, path).code == "pulled"
    return first, second, blocked / "v1"


def _read_row(reads: Reads, path: str) -> dict[str, object]:
    with reads.world.engine.connect() as connection:
        return dict(
            connection.execute(
                select(meeting_notebook_reads).where(meeting_notebook_reads.c.remote_path == path)
            )
            .mappings()
            .one()
        )


def test_a_permanently_refused_page_copy_stops_and_its_transcription_still_exports(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: `nas_exists` is recorded, never retried, and never holds the export head."""
    monkeypatch.setattr(reads_module, "MAX_EXPORTS_PER_RUN", 1)
    first, second, blocked = _two_pilots(reads, block_first=True)
    assert _read_row(reads, first)["nas_folder"] is None
    for read in _pending(reads):
        _submit(reads, read)
    service = reads.service()
    service.export(reads.world.mine)
    service.export(reads.world.mine)
    row = _read_row(reads, first)
    assert row["nas_refusal"] == "nas_exists" and row["export_attempted_at"] is not None
    assert row["exported_transcription_id"] is not None
    assert _read_row(reads, second)["exported_transcription_id"] is not None
    assert len(list(blocked.glob("transcription-*.json"))) == 1
    assert (blocked / "page-02.png").read_bytes() == b"someone else's file"
    assert service.export(reads.world.mine) == {}


@pytest.mark.parametrize(
    "failure", ["nas_unavailable", "nas_digest_mismatch", "nas_quota", "nas_workspace_read_only"]
)
def test_a_transiently_failing_page_copy_rotates_behind_the_others(
    reads: Reads, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """D1: a retryable failure is retried, but least recently tried first."""
    monkeypatch.setattr(reads_module, "MAX_EXPORTS_PER_RUN", 1)
    first, second, _ = _two_pilots(reads, block_first=False)
    real = reads_module.NotebookReadsPull._write_once

    def flaky(self: NotebookReadsPull, principal_id: str, path: str, data: bytes) -> str:
        if "Synthetic-first" in path and "/page-" in path:
            return failure
        return real(self, principal_id, path, data)

    monkeypatch.setattr(reads_module.NotebookReadsPull, "_write_once", flaky)
    with reads.world.engine.begin() as connection:
        connection.execute(
            meeting_notebook_reads.update()
            .where(meeting_notebook_reads.c.remote_path == first)
            .values(nas_folder=None)
        )
    for read in _pending(reads):
        _submit(reads, read)
    service = reads.service()
    assert service.export(reads.world.mine) == {failure: 1}
    assert _read_row(reads, first)["nas_refusal"] is None
    assert _read_row(reads, first)["exported_transcription_id"] is not None
    assert service.export(reads.world.mine) == {"exported": 1}
    assert _read_row(reads, second)["exported_transcription_id"] is not None
    assert service.export(reads.world.mine) == {failure: 1}


def test_a_replaced_document_with_the_same_ink_is_downloaded_once(reads: Reads) -> None:
    """D2: the new document id is recorded, so the next run is a stat only."""
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    reads.puller.set(
        reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T12:00:00Z", document_id="doc-2"
    )
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts) == {"unchanged": 1}
    assert reads.puller.verbs() == ["stat", "get"]
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts) == {"unchanged": 1}
    assert reads.puller.verbs() == ["stat"]
    assert _rows(reads.world.engine) == [(1, "pending")]


def test_pages_that_trade_places_are_a_new_version(reads: Reads) -> None:
    """D3: same strokes and ink positions, but a different page at each: re-pulled."""
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    reads.puller.set(reads.path, rmdoc(swap=(1, 3)), annotated_pdf(4), "2026-12-07T11:00:00Z")
    assert dict(service.run_due(reads.world.mine).counts)["pulled"] == 1
    assert _rows(reads.world.engine) == [(1, "stale"), (2, "pending")]


def test_a_replayed_submit_on_a_stale_read_answers_replayed(reads: Reads) -> None:
    """N4: a retry of a submit that landed before a newer version is not a conflict."""
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    (read,) = _pending(reads)
    stored = _submit(reads, read)
    reads.puller.set(
        reads.path, rmdoc(inked={1: b"ink-one", 3: b"more"}), annotated_pdf(4), "2026-12-07T11:00Z"
    )
    service.run_due(reads.world.mine)
    again = _submit(reads, read)
    assert again["replayed"] is True and again["status"] == "stale"
    assert again["transcription_id"] == stored["transcription_id"]
    with pytest.raises(ConflictError):
        _submit(reads, read, transcription=transcription(text="Something new"))


def test_transcriptions_per_read_are_bounded(reads: Reads, monkeypatch: pytest.MonkeyPatch) -> None:
    """N5: past the cap a new transcription is refused; a replay still answers."""
    monkeypatch.setattr(reads_module, "MAX_TRANSCRIPTIONS_PER_READ", 2)
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    reads.service().run_due(reads.world.mine)
    (read,) = _pending(reads)
    _submit(reads, read, transcription=transcription(text="One"))
    _submit(reads, read, transcription=transcription(text="Two"))
    with pytest.raises(InvalidRequestError) as refused:
        _submit(reads, read, transcription=transcription(text="Three"))
    assert SafeDetail.LIMIT in refused.value.safe_details
    assert _submit(reads, read, transcription=transcription(text="One"))["replayed"] is True


def test_a_page_added_after_the_last_inked_page_leaves_the_read_unchanged(reads: Reads) -> None:
    """Corrective cycle 2, D4: a trailing page (WP-RMNT-2's append) is not new ink."""
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    (read,) = _pending(reads)
    _submit(reads, read)
    reads.puller.set(
        reads.path, rmdoc(extra_blank_after=3), annotated_pdf(5), "2026-12-07T11:00:00Z"
    )
    reads.puller.calls.clear()
    counts = dict(service.run_due(reads.world.mine).counts)
    assert counts["unchanged"] == 1 and "pulled" not in counts
    assert reads.puller.verbs() == ["stat", "get"]
    assert _rows(reads.world.engine) == [(1, "transcribed")]


def test_a_page_inserted_before_an_inked_page_is_a_new_version(reads: Reads) -> None:
    """Corrective cycle 2: the positional half of D3 stands."""
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    service.run_due(reads.world.mine)
    reads.puller.set(
        reads.path, rmdoc(extra_blank_after=0), annotated_pdf(5), "2026-12-07T11:00:00Z"
    )
    assert dict(service.run_due(reads.world.mine).counts)["pulled"] == 1
    assert _rows(reads.world.engine) == [(1, "stale"), (2, "pending")]
    (read,) = _pending(reads)
    assert read["ink_pages"] == [3, 5] and read["page_count"] == 5


# ---- WP-RMNT-2b ------------------------------------------------------------------------


def test_a_never_opened_notebook_is_quiet_and_not_downloaded_again(reads: Reads) -> None:
    reads.puller.set(reads.path, unopened_rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    service = reads.service()
    assert dict(service.run_due(reads.world.mine).counts) == {"notebook_unopened": 1}
    assert reads.logs == []  # as quiet as `no_ink`
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts) == {"notebook_unopened": 1}
    assert reads.puller.verbs() == ["stat"]
    assert _rows(reads.world.engine) == []
    # A new version under the same ModifiedClient is looked at again (nit 5).
    reads.puller.docs[reads.path] = RemoteDocument("doc-1", 2, "2026-12-07T10:00:00Z")
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts) == {"notebook_unopened": 1}
    assert reads.puller.verbs() == ["stat", "get"]
    # Opened and written on: a new identity, so it is read.
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T11:00:00Z")
    assert dict(service.run_due(reads.world.mine).counts) == {"pulled": 1}


def test_a_throttled_cloud_opens_the_circuit_and_logs_the_redacted_detail(
    reads: Reads,
) -> None:
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    reads.puller.stat_error = NotebookDeliveryError("rate_limited", "token renewal: 429")
    service = reads.service()
    assert dict(service.run_due(reads.world.mine).counts) == {"rate_limited": 1}
    assert reads.logs == [
        {
            "event": "notebook_reads.notebook",
            "meeting_id": reads.meeting_id,
            "outcome": "rate_limited",
            "version": None,
            "detail": "token renewal: 429",
        }
    ]
    # The circuit is open: the next run calls nothing at all.
    reads.puller.calls.clear()
    assert dict(service.run_due(reads.world.mine).counts) == {"circuit_open": 1}
    assert reads.puller.calls == []


def test_a_meeting_record_before_a_cutoff_says_its_ink_is_unread(reads: Reads) -> None:
    """The one reason a person can end today: somebody has to read the pages."""
    reads.puller.set(reads.path, rmdoc(), annotated_pdf(4), "2026-12-07T10:00:00Z")
    assert dict(reads.service().run_due(reads.world.mine).counts) == {"pulled": 1}
    mine = reads.world
    record = RecordWorld(mine.engine, mine.engine, mine.root, mine.mine, mine.theirs)

    def known(before: datetime) -> dict[str, object]:
        asked = {"meeting_ids": [reads.meeting_id], "known_before": before.isoformat()}
        (one,) = record.ok("meetings.record.read", asked)["meetings"]
        found = one["availability"]
        assert isinstance(found, dict)
        return found

    pulled = reads.now
    after = known(pulled + timedelta(microseconds=1))
    assert (after["state"], after["pending_handwriting"]) == ("handwriting_pending", 1)
    assert after["next_probe"]
    assert known(pulled)["pending_handwriting"] == 0  # it was not there yet
