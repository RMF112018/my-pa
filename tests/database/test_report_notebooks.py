"""The daily report notebook end to end against PostgreSQL (delivery contract R06).

The real unit of work, report repository, files workspace store and renderer, and the real
rmapi adapter over the fake `rmapi` program: never the real cloud. The day is fictional.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pypdfium2 as pdfium
import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import IntegrityError

from my_pa.application.report_notebook_delivery import (
    ReportNotebookDelivery,
    ReportNotebookRun,
    ReportNotebookSettings,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.contracts.ports import ReportNotebookBinding, ReportNotebookStatus
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.reports.content import INLINE_CONTENT_MAX_BYTES, content_of
from my_pa.domain.reports.creator import CreatorKind, ReportCreator, derive_creator
from my_pa.domain.reports.daily_brief import (
    LANES,
    REPORT_TYPE,
    Preflight,
    RegisterRef,
    ReportRef,
    canonical,
    client_intent_id,
    day_times,
    notebook_of,
    report_data,
    report_title,
)
from my_pa.domain.reports.daily_brief_markdown import OWN_WORDING, compose
from my_pa.domain.reports.daily_brief_notebook import PROFILE, layout_sha256
from my_pa.domain.reports.daily_qualification import RECORD_NAME
from my_pa.domain.reports.daily_start import START_NAME, Start, start_document
from my_pa.domain.reports.publication import PublicationRequest, PublicationResult
from my_pa.domain.reports.revision import ReportPatch, UpdateRequest
from my_pa.domain.reports.vocabulary import ContentFormat
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.meeting_notebooks.render import page_texts
from my_pa.infrastructure.persistence.meeting_notebook_reads import SqlNotebookReadStore
from my_pa.infrastructure.persistence.tables import (
    meeting_notebook_deliveries,
    report_notebook_deliveries,
)
from my_pa.infrastructure.report_content_stores.filesystem import FilesystemReportContentStore
from tests.daily_brief_fixtures import DAY, LIMITS, RUN, day_files, limited_record, projection
from tests.database.test_meeting_application import _partition
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.meeting_notebook_fixtures import notebook_pdf

pytestmark = pytest.mark.database

FOLDER: Final = "/TBR/TBR Daily Notes"
NAME: Final = "2027-02-09 - TBR Daily Executive Briefing"
DAYS: Final = "Days"
CUTOFF: Final = day_times(DAY).cutoff
START: Final = CUTOFF + timedelta(minutes=80)


@dataclass
class World:
    engine: Engine
    root: Path
    cloud: FakeRmapi
    mine: str
    creator: ReportCreator
    now: datetime = START
    log: list[Any] = field(default_factory=list)
    folder_id: str = "folder-1"
    first_day: Any = DAY
    #: When the producer's reports were stored; `None`: an hour after 2:45.
    stored_at: datetime | None = None
    #: Set, reports above its few bytes are kept there and not in the row.
    large: FilesystemReportContentStore | None = None

    def service(self) -> ReportNotebookDelivery:
        store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        return ReportNotebookDelivery(
            unit_of_work=ingest_unit_of_work(self.engine),
            stores=lambda _workspace: store,
            content_store=self.large,
            pdf=notebook_pdf(),
            delivery=self.cloud.delivery(),
            settings=ReportNotebookSettings(
                workspace_id="mcp",
                days_root=DAYS,
                remote_folder=FOLDER,
                remote_folder_id=self.folder_id,
                first_day=self.first_day,
            ),
            clock=lambda: self.now,
            log=self.log.append,
        )

    def run(self, *, minutes: float = 0) -> ReportNotebookRun:
        self.now += timedelta(minutes=minutes)
        return self.service().run_due(self.mine)

    def publish(
        self,
        title: str,
        kind: str,
        body: str,
        data: Any,  # noqa: ANN401
        *,
        key: str,
        day: date = DAY,
    ) -> PublicationResult:
        request = PublicationRequest(
            title=title,
            content=content_of(ContentFormat.MIXED, body=body, data=data),
            report_type=kind,
            report_date=day,
        )
        with ingest_unit_of_work(self.engine)() as unit:
            return unit.general_reports.publish(
                request,
                principal_id=self.mine,
                creator=self.creator,
                idempotency_key=key,
                recorded_at=self.stored_at or day_times(day).cutoff + timedelta(minutes=60),
                correlation_id=issue_identifier(IdKind.CORRELATION),
                audit_id=issue_identifier(IdKind.AUDIT),
                content_store=self.large,
                inline_max_bytes=INLINE_CONTENT_MAX_BYTES if self.large is None else 1024,
            )

    def write(self, name: str, data: bytes) -> None:
        path = self.root / DAYS / DAY.isoformat() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # In one move, as My PA stores a file: a step that runs beside this never reads half of it.
        whole = self.root.parent / f"{path.name}.whole"
        whole.write_bytes(data)
        whole.replace(path)

    def file(self, name: str) -> Path:
        return self.root / DAYS / DAY.isoformat() / name

    def row(self) -> Any:  # noqa: ANN401
        with ingest_unit_of_work(self.engine)() as unit:
            return unit.report_notebooks.read(self.mine, DAY)

    def puts(self) -> int:
        return self.cloud.verbs().count("put")

    def day(
        self,
        *,
        title: str | None = None,
        kind: str = REPORT_TYPE,
        body: Callable[[str], str] = lambda body: body,
        change: Callable[[dict[str, Any]], None] = lambda value: None,
        files: dict[str, Any] | None = None,
        ready: bool = True,
        cutoff: datetime | None = None,
    ) -> None:
        """What the producer leaves: two registers, the report, the files, READY last."""
        value = projection()
        change(value)
        raw = canonical(value)
        composed = compose(value, day=DAY)
        said = body(composed.body)
        data = report_data(
            DAY,
            run_id=RUN,
            projection_sha256=hashlib.sha256(raw).hexdigest(),
            composed=composed,
        )
        registers = []
        for name in ("actions", "pulse"):
            made = self.publish(
                f"Fictional {name}", f"fictional_{name}", "Rows.", {"n": 1}, key=name
            )
            registers.append(_ref(made))
        report = self.publish(
            title or report_title(DAY), kind, said, data, key=client_intent_id(DAY)
        )
        content = content_of(ContentFormat.MIXED, body=said, data=data)
        layout = notebook_of(
            DAY, composed.body, notebook_pdf().measure, limited=True, cutoff=cutoff
        ).layout
        values: dict[str, Any] = {
            "report": ReportRef(
                **asdict(_ref(report)),
                body_sha256=hashlib.sha256(said.encode()).hexdigest(),
                body_bytes=len(said.encode()),
            ),
            "action_register": registers[0],
            "pulse_register": registers[1],
            "preflight": Preflight(PROFILE, layout_sha256(layout), len(layout.pages)),
            "projection_bytes": raw,
            "placed": len(composed.placements),
            "cutoff": cutoff,
        } | (files or {})
        assert values["report"].content_sha256 == content.decoded_sha256
        ready_bytes, manifest, _ = day_files(f"{DAYS}/{DAY.isoformat()}", **values)
        self.write(f"RUNS/{RUN}/PROJECTION.json", raw)
        self.write(f"RUNS/{RUN}/MANIFEST.json", manifest)
        self.write(f"RUNS/{RUN}/{RECORD_NAME}", limited_record(LIMITS, cutoff=cutoff))
        if ready:
            self.write("READY.json", ready_bytes)


def _ref(made: PublicationResult) -> RegisterRef:
    receipt = made.receipt
    return RegisterRef(
        receipt.report_id, receipt.version_id, receipt.version_number, made.decoded_sha256
    )


@pytest.fixture
def world(db_engine: Engine, tmp_path: Path) -> World:
    root, cloud = tmp_path / "workspace", tmp_path / "cloud"
    root.mkdir()
    cloud.mkdir()
    with db_engine.begin() as connection:
        mine = _partition(connection).principal_id
    fake = FakeRmapi(cloud, folders=("/TBR", FOLDER))
    fake.flag("keep_uploads")
    return World(db_engine, root, fake, mine, derive_creator(CreatorKind.LOCAL_PRINCIPAL, mine))


# --- the one delivery ----------------------------------------------------------------------


def test_one_day_one_notebook_read_back_and_never_again(world: World) -> None:
    world.day()
    assert world.run().outcome == "delivered"
    (put,) = [call for call in world.cloud.calls() if call["args"][0] == "put"]
    pdf = put["uploaded"].encode("latin-1")
    assert put["args"][1:2] != ["--force"] and put["args"][-1] == FOLDER
    assert put["uploaded_name"] == f"{NAME}.pdf"
    row = world.row()
    assert row.status is ReportNotebookStatus.DELIVERED and row.attempts == 1
    assert row.binding.pdf_sha256 == hashlib.sha256(pdf).hexdigest()
    receipt = json.loads(world.file("DELIVERY.json").read_bytes())
    ready = world.file("READY.json").read_bytes()
    assert receipt["ready_sha256"] == hashlib.sha256(ready).hexdigest()
    assert receipt["cloud"]["document_id"] == "doc-1" == row.remote_id
    assert receipt["cloud"]["folder_id"] == "folder-1"
    assert receipt["notebook"]["pages"] == row.binding.page_count
    assert world.file(f"NOTEBOOK/{NAME}.pdf").read_bytes() == pdf
    assert "mkdir" not in world.cloud.verbs()
    # The Meetings' ledger is another one, and holds nothing of it.
    with world.engine.connect() as connection:
        count = select(func.count()).select_from(meeting_notebook_deliveries)
        assert connection.execute(count).scalar_one() == 0
    before = len(world.cloud.calls())
    for _ in range(3):
        assert world.run(minutes=5).outcome == "idle"
    assert len(world.cloud.calls()) == before
    # A lost receipt is written again from the ledger, the same bytes.
    said = world.file("DELIVERY.json").read_bytes()
    world.file("DELIVERY.json").unlink()
    world.run()
    assert world.file("DELIVERY.json").read_bytes() == said


def _began(world: World, cutoff: datetime, *limits: str) -> None:
    start = Start(DAY, cutoff, not limits, limits)
    world.write(START_NAME, canonical(start_document(start, [])))


def test_a_day_that_my_pa_started_shows_its_own_cutoff(world: World) -> None:
    early = CUTOFF + timedelta(minutes=27)
    world.day(cutoff=early)
    # Nothing vouches for another cutoff than 2:45 yet.
    assert world.run().reason == "cutoff_time"
    _began(world, early)
    assert world.run(minutes=2).outcome == "delivered"
    texts = page_texts(pdfium.PdfDocument(world.file(f"NOTEBOOK/{NAME}.pdf").read_bytes())[0])
    assert any("Information before 3:12 a.m. ET" in one.text for one in texts)


def test_a_day_that_was_not_confirmed_is_not_sent_without_saying_so(world: World) -> None:
    latest = CUTOFF + timedelta(minutes=75)  # 4:00 a.m.
    world.now = world.stored_at = latest + timedelta(minutes=1)
    world.day(cutoff=latest, files={"ready_at": latest + timedelta(minutes=70)})
    _began(world, latest, "E-mail: late.")
    assert world.run(minutes=80).reason == "start_not_said"
    _began(world, latest, LIMITS[0])
    assert world.run(minutes=2).outcome == "delivered"


def test_the_end_of_the_day_moves_with_its_start(world: World) -> None:
    world.day(ready=False)
    world.now = day_times(DAY).recovery_stops
    assert world.run().outcome == "idle"
    # My PA started the day: it ends at 6:45 instead of 5:30 a.m.
    _began(world, CUTOFF + timedelta(minutes=27))
    assert world.run().reason == "no_ready"
    world.now = CUTOFF + timedelta(hours=4)
    assert world.run().outcome == "idle"


def test_a_started_day_is_sent_until_its_own_end_and_not_after_it(world: World) -> None:
    """5:35 a.m. is after the old end and before the new one; 6:45 is after both."""
    early = CUTOFF + timedelta(minutes=27)
    world.day(cutoff=early)
    _began(world, early)
    end = CUTOFF + timedelta(hours=4)
    times = iter([end - timedelta(seconds=1)])
    service = world.service()
    service._clock = lambda: next(times, end)
    run = service.run_due(world.mine)
    assert (run.outcome, run.reason, world.puts()) == ("held", "recovery_is_over", 0)
    world.now = day_times(DAY).recovery_stops + timedelta(minutes=5)
    with world.engine.begin() as link:
        link.execute(report_notebook_deliveries.delete())
    assert world.run().outcome == "delivered"


@pytest.mark.parametrize("said", [False, True])
def test_what_nobody_looked_at_must_be_said_also_on_a_confirmed_day(
    world: World, said: bool
) -> None:
    note = "The calendar was not checked: meetings are as entered in My PA."
    early = CUTOFF + timedelta(minutes=27)

    def change(value: dict[str, Any]) -> None:
        if said:
            value["sections"][-1]["blocks"].append({"type": "text", "text": note})

    world.day(cutoff=early, change=change)
    start = Start(DAY, early, True, (), notes=(note,))
    world.write(START_NAME, canonical(start_document(start, [])))
    run = world.run()
    assert (run.outcome, run.reason) == (
        ("delivered", None) if said else ("held", "start_note_not_said")
    )
    if said:
        # Not only in the report's text: it stands on a page of the notebook on the tablet.
        pages = pdfium.PdfDocument(world.file(f"NOTEBOOK/{NAME}.pdf").read_bytes())
        words = " ".join(text.text for page in pages for text in page_texts(page))
        assert note in " ".join(words.split())


def test_a_day_with_an_email_in_other_words_is_delivered_and_marked(world: World) -> None:
    said = "Email from Lee, 02/03/27"

    def change(value: dict[str, Any]) -> None:
        value["sections"][-1]["blocks"].append({"type": "source", "text": said})

    world.day(change=change)
    assert world.run().outcome == "delivered"
    pages = pdfium.PdfDocument(world.file(f"NOTEBOOK/{NAME}.pdf").read_bytes())
    words = " ".join(" ".join(t.text for page in pages for t in page_texts(page)).split())
    assert f"{said} {OWN_WORDING}" in words


def _files_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuses(self: object, path: str, **_: object) -> None:
        raise FilesRefusal("Path", FilesReason.VERSION_CONFLICT)

    monkeypatch.setattr(FilesystemFileWorkspaceStore, "stat", refuses)


def test_an_upload_that_landed_is_confirmed_without_any_private_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.day()
    world.cloud.flag("put_lands_then_fails")
    assert world.run().outcome == "unconfirmed"
    with monkeypatch.context() as down:
        _files_down(down)
        assert world.run(minutes=3).outcome == "delivered"


def test_after_the_hours_nothing_is_held_because_the_files_are_away(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.day(ready=False)
    world.now = day_times(DAY).recovery_stops + timedelta(hours=3)
    _files_down(monkeypatch)
    assert world.run().outcome == "idle"
    assert world.row() is None


def test_the_daily_notebook_is_not_one_of_a_meetings(world: World) -> None:
    """MPI-DDEP 07 T07: the handwriting pull of the Meetings neither lists nor reads it."""
    world.day()
    assert world.run().outcome == "delivered"
    with world.engine.connect() as connection:
        reads = SqlNotebookReadStore(connection)
        due = reads.due_notebooks(
            world.mine,
            ended_after=world.now - timedelta(days=60),
            ended_before=world.now + timedelta(days=60),
            limit=100,
        )
        assert due == () and reads.edition_at(world.mine, f"{FOLDER}/{NAME}") is None


def test_a_large_report_is_read_whole_from_its_own_store(world: World, tmp_path: Path) -> None:
    root = tmp_path / "report-content"
    root.mkdir(mode=0o700)
    world.large = FilesystemReportContentStore(root)
    world.day()
    with world.engine.connect() as connection:
        kinds = connection.execute(
            text(
                "SELECT storage_kind FROM knowledge.report_content_objects"
                " ORDER BY decoded_byte_count"
            )
        ).scalars()
        assert list(kinds) == ["inline", "inline", "managed_blob"]
    store, world.large = world.large, None
    assert world.run().reason == "report_store_unconfigured"
    world.large = store
    assert world.run(minutes=2).outcome == "delivered"


def test_nothing_happens_without_a_first_day_a_ready_or_outside_the_hours(world: World) -> None:
    world.day(ready=False)
    assert world.run().reason == "no_ready"
    ready = world.file("READY.json")
    ready.write_bytes(b"{}")
    for first in (None, DAY + timedelta(days=1)):
        world.first_day = first
        assert world.run().outcome == "idle"
    world.first_day = DAY
    world.now = CUTOFF - timedelta(seconds=1)
    assert world.run().outcome == "idle"
    world.now = day_times(DAY).recovery_stops
    assert world.run().outcome == "idle"
    world.now = START - timedelta(days=2)  # a Sunday
    assert world.run().outcome == "idle"
    assert world.cloud.calls() == [] and world.row() is None


# --- held days: nothing is sent ------------------------------------------------------------


def _held(world: World, reason: str) -> None:
    run = world.run()
    assert (run.outcome, run.reason) == ("held", reason)
    assert world.puts() == 0 and not world.file("DELIVERY.json").exists()
    row = world.row()
    assert (row.status, row.reason_code) == (ReportNotebookStatus.HELD, reason)


@pytest.mark.parametrize(
    ("day", "reason"),
    [
        ({"title": "TBR Daily Executive Briefing"}, "another_day"),
        ({"kind": "another_report"}, "another_report_type"),
        ({"files": {"placed": 5}}, "coverage"),
        ({"body": lambda b: b.replace("HB-030", "HB-031")}, "body_is_not_its_projection"),
        ({"files": {"preflight": Preflight(PROFILE, "0" * 64, 19)}}, "not_the_preflight"),
        (
            {
                "files": {
                    "action_register": RegisterRef("grpt_Nowhere01", "grver_Nowhere01", 1, "0" * 64)
                }
            },
            "register_mismatch",
        ),
    ],
)
def test_a_report_that_is_not_the_admitted_one_is_held(
    world: World, day: dict[str, Any], reason: str
) -> None:
    world.day(**day)
    _held(world, reason)


def test_an_earlier_contracts_ready_or_receipt_is_held(world: World) -> None:
    world.day()
    ready = world.file("READY.json").read_bytes()
    world.write("READY.json", b'{"schema_version":"1.4","delivery_contract_revision":"R05"}')
    _held(world, "another_delivery_contract")
    # Corrected: the hold is looked at again, but a day already sent by e-mail stays sent.
    world.write("READY.json", ready)
    world.write("DELIVERY.json", b'{"status":"SENT"}')
    world.now += timedelta(minutes=2)
    run = world.run()
    assert (run.outcome, run.reason) == ("held", "day_has_a_delivery")
    assert world.puts() == 0


@pytest.mark.parametrize("name", ["PROJECTION", "MANIFEST"])
def test_a_changed_or_missing_file_is_held(world: World, name: str) -> None:
    world.day()
    path = world.file(f"RUNS/{RUN}/{name}.json")
    path.write_bytes(path.read_bytes() + b" ")
    _held(world, f"{name.lower()}_mismatch")


def test_a_limited_day_needs_its_private_file(world: World) -> None:
    """The very file that the manifest names, of this day, and saying what READY says."""
    world.day()
    path = world.file(f"RUNS/{RUN}/{RECORD_NAME}")
    good = path.read_bytes()
    path.write_bytes(good + b" ")
    _held(world, "qualification_mismatch")
    path.unlink()
    world.now += timedelta(minutes=2)
    assert world.run().reason == "qualification_mismatch"
    path.write_bytes(good)
    world.now += timedelta(minutes=2)
    assert world.run().outcome == "delivered"


_GONE: Final = {lane: {"complete": True, "usable": True} for lane in LANES} | {
    "MEETINGS": {"complete": False, "usable": False}
}


@pytest.mark.parametrize(
    "other",
    [
        limited_record(("Another limitation.",)),
        # Its limitations are right: its lanes, its synthesis or its cutoff are another's.
        limited_record(LIMITS, lanes=_GONE),
        limited_record(LIMITS, synthesis={"receipt": {"sha256": "0" * 64}}),
        limited_record(LIMITS, cutoff_at="2027-02-09T09:00:00Z"),
        limited_record(LIMITS, included=[]),
    ],
)
def test_a_private_file_that_says_something_else_is_held(
    world: World, monkeypatch: pytest.MonkeyPatch, other: bytes
) -> None:
    """Its digest is right, and it is not what the page and the manifest say."""
    monkeypatch.setattr("tests.daily_brief_fixtures.limited_record", lambda *_: other)
    world.day()
    world.write(f"RUNS/{RUN}/{RECORD_NAME}", other)
    _held(world, "another_qualification")


def test_a_report_revised_after_ready_is_held(world: World) -> None:
    world.day()
    _revise(world)
    _held(world, "report_revised_after_ready")


def test_a_report_revised_after_delivery_changes_nothing(world: World) -> None:
    world.day()
    assert world.run().outcome == "delivered"
    row = world.row()
    _revise(world)
    assert world.run(minutes=10).outcome == "idle"
    assert world.row() == row and world.puts() == 1


def _revise(world: World) -> None:
    with world.engine.connect() as connection, ingest_unit_of_work(world.engine)() as unit:
        (row,) = [
            report_id
            for (report_id,) in connection.execute(
                text("SELECT report_id FROM knowledge.report_versions WHERE report_type = :kind"),
                {"kind": REPORT_TYPE},
            )
        ]
        unit.general_reports.update(
            UpdateRequest(row, 1, ReportPatch(summary="Revised."), change_reason="Fictional."),
            principal_id=world.mine,
            creator=world.creator,
            idempotency_key="revise",
            recorded_at=CUTOFF + timedelta(hours=3),
            correlation_id=issue_identifier(IdKind.CORRELATION),
            audit_id=issue_identifier(IdKind.AUDIT),
        )


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (lambda w: setattr(w, "folder_id", "folder-9"), "folder_identity"),
        (lambda w: w.cloud.flag("twice", [FOLDER]), "folder_ambiguous"),
        (
            lambda w: w.cloud.flag("entries", {"/TBR": w.cloud.load()["entries"]["/TBR"]}),
            "folder_missing",
        ),
        (lambda w: w.cloud.document(f"{FOLDER}/{NAME}"), "document_already_there"),
        (lambda w: w.cloud.answer("ls", code=1, stderr="status 429"), "cloud_rate_limited"),
        (lambda w: w.cloud.answer("ls", code=1, stderr="401 unauthorized"), "cloud_auth_refused"),
    ],
)
def test_a_cloud_that_is_not_as_configured_is_held(
    world: World, prepare: Callable[[World], None], reason: str
) -> None:
    world.day()
    prepare(world)
    _held(world, reason)
    assert "mkdir" not in world.cloud.verbs()


def test_a_corrected_folder_is_used_at_the_next_look(world: World) -> None:
    world.day()
    world.folder_id = "folder-9"
    assert world.run().reason == "folder_identity"
    world.folder_id = "folder-1"
    assert world.run(minutes=1).outcome == "waiting"
    assert world.run(minutes=2).outcome == "delivered"


# --- uncertain uploads ---------------------------------------------------------------------


def test_an_upload_that_landed_though_it_failed_is_found_not_repeated(world: World) -> None:
    world.day()
    world.cloud.flag("put_lands_then_fails")
    run = world.run()
    assert run.outcome == "unconfirmed" and world.row().status is ReportNotebookStatus.UPLOADING
    assert not world.file("DELIVERY.json").exists()
    assert world.run(minutes=1).outcome == "waiting"
    assert world.run(minutes=2).outcome == "delivered"
    assert world.puts() == 1


def test_an_upload_that_did_not_land_is_sent_again(world: World) -> None:
    world.day()
    world.cloud.flag("put_fails")
    assert world.run().outcome == "unconfirmed"
    world.cloud.flag("put_fails", False)
    assert world.run(minutes=3).outcome == "delivered"
    assert world.puts() == 2 and world.row().attempts == 2


def test_after_the_hours_an_upload_is_looked_for_but_not_sent(world: World) -> None:
    world.day()
    world.cloud.flag("put_fails")
    assert world.run().outcome == "unconfirmed"
    world.cloud.flag("put_fails", False)
    world.now = day_times(DAY).recovery_stops + timedelta(minutes=1)
    assert world.run().reason == "not_in_the_cloud"
    assert world.puts() == 1
    # It arrives all the same: found by its bytes.
    pdf = world.file(f"NOTEBOOK/{NAME}.pdf").read_bytes()
    world.cloud.delivery().put_in_folder(FOLDER, NAME, pdf)
    assert world.run(minutes=3).outcome == "delivered"


def test_another_document_under_the_name_is_never_touched(world: World) -> None:
    world.day()
    world.cloud.flag("put_fails")
    assert world.run().outcome == "unconfirmed"
    world.cloud.flag("put_fails", False)
    world.cloud.delivery().put_in_folder(FOLDER, NAME, b"%PDF someone else's, with handwriting")
    before = world.cloud.stored_archive(f"{FOLDER}/{NAME}")
    for _ in range(3):
        run = world.run(minutes=3)
        assert (run.outcome, run.reason) == ("unconfirmed", "another_document")
    assert world.cloud.stored_archive(f"{FOLDER}/{NAME}") == before
    assert world.puts() == 2  # ours that failed, and theirs


def test_a_worker_lost_before_its_upload_is_replaced_after_its_lease(world: World) -> None:
    world.day()
    service = world.service()
    built = service.build(world.mine, DAY)
    assert built.layout.name == NAME and world.cloud.calls() == [] and world.row() is None
    with ingest_unit_of_work(world.engine)() as unit:
        fence = unit.report_notebooks.claim(
            world.mine, _binding(built), at=world.now, until=world.now + timedelta(minutes=5)
        )
    assert fence == 1
    assert world.run(minutes=1).outcome == "waiting"
    assert world.run(minutes=5).outcome == "delivered"
    assert world.row().fence == 2
    with ingest_unit_of_work(world.engine)() as unit:  # the lost worker comes back
        ledger = unit.report_notebooks
        assert not ledger.begin_upload(world.mine, DAY, 1, at=world.now)
        assert not ledger.unconfirmed(
            world.mine, DAY, 1, "late", at=world.now, check_after=world.now
        )
        assert not ledger.hold(world.mine, DAY, "late", at=world.now, check_after=world.now)


def _binding(built: Any) -> ReportNotebookBinding:  # noqa: ANN401
    report = built.admitted.report
    return ReportNotebookBinding(
        operating_date=DAY,
        report_id=report.report_id,
        version_id=report.version_id,
        version_number=report.version_number,
        content_sha256=report.content_sha256,
        body_sha256=report.body_sha256,
        ready_sha256=built.admitted.ready_sha256,
        manifest_sha256=built.admitted.manifest.sha256,
        profile=PROFILE,
        layout_sha256=built.layout_sha256,
        pdf_sha256=built.sha256,
        page_count=len(built.layout.pages),
        folder_id="folder-1",
        remote_path=f"{FOLDER}/{NAME}",
    )


def test_a_retry_lost_after_its_claim_is_still_looked_for(world: World) -> None:
    world.day()
    world.cloud.flag("put_lands_then_fails")
    assert world.run().outcome == "unconfirmed"
    binding = world.row().binding
    now = world.now = world.now + timedelta(minutes=3)
    with ingest_unit_of_work(world.engine)() as unit:
        ledger, until = unit.report_notebooks, now + timedelta(minutes=5)
        assert ledger.claim(world.mine, binding, at=now, until=until) == 2
    # That worker is gone. Its claim ends, the hours too: what arrived is confirmed.
    world.now = day_times(DAY).recovery_stops + timedelta(minutes=5)
    assert world.run().outcome == "delivered"
    assert world.puts() == 1 and world.file("DELIVERY.json").exists()


def test_nothing_is_uploaded_when_the_hours_end_during_the_work(world: World) -> None:
    world.day()
    times = iter([day_times(DAY).recovery_stops - timedelta(seconds=1)])
    late = day_times(DAY).recovery_stops + timedelta(seconds=1)
    service = world.service()
    service._clock = lambda: next(times, late)
    run = service.run_due(world.mine)
    assert (run.outcome, run.reason) == ("held", "recovery_is_over")
    assert world.puts() == 0


# --- the ledger ----------------------------------------------------------------------------


def test_two_workers_cannot_both_claim_a_day(world: World) -> None:
    world.day()
    binding = _binding(world.service().build(world.mine, DAY))
    until = world.now + timedelta(minutes=5)
    fences = []
    with ingest_unit_of_work(world.engine)() as unit:
        fences.append(unit.report_notebooks.claim(world.mine, binding, at=world.now, until=until))
    with ingest_unit_of_work(world.engine)() as unit:
        fences.append(unit.report_notebooks.claim(world.mine, binding, at=world.now, until=until))
    assert fences == [1, None]


def test_an_upload_begun_with_one_version_is_not_claimed_for_another(world: World) -> None:
    world.day()
    binding = _binding(world.service().build(world.mine, DAY))
    now = world.now
    with ingest_unit_of_work(world.engine)() as unit:
        ledger = unit.report_notebooks
        assert ledger.claim(world.mine, binding, at=now, until=now + timedelta(minutes=5)) == 1
        assert ledger.begin_upload(world.mine, DAY, 1, at=now)
        later = now + timedelta(minutes=6)
        values = asdict(binding) | {"version_number": 2}
        other = ReportNotebookBinding(**values)
        assert ledger.claim(world.mine, other, at=later, until=later) is None
        assert ledger.claim(world.mine, binding, at=later, until=later) == 2


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ("status = 'claimed'", "a_report_notebook_in_hand_is_bound"),
        (
            "status = 'delivered', reason_code = NULL, delivered_at = NULL",
            "a_delivered_report_notebook_was_read_back",
        ),
        ("reason_code = NULL", "an_undelivered_report_notebook_says_why"),
        ("report_id = 'grpt_Fictional01'", "a_report_notebook_binding_is_whole"),
        ("fence = -1", "a_report_notebook_counts_are_not_negative"),
    ],
)
def test_the_table_refuses_an_incoherent_row(world: World, change: str, constraint: str) -> None:
    world.write("READY.json", b"{}")
    assert world.run().outcome == "held"
    with pytest.raises(IntegrityError) as refused, world.engine.begin() as connection:
        connection.execute(
            text(f"UPDATE knowledge.report_notebook_deliveries SET {change}")  # noqa: S608
        )
    said = str(refused.value)
    assert f'"{constraint}"' in said
    assert report_notebook_deliveries.name in said


def test_the_table_knows_its_statuses(world: World) -> None:
    world.day()
    assert world.run().outcome == "delivered"
    change = "status = 'sent', reason_code = 'x', delivered_at = NULL, remote_id = NULL"
    with pytest.raises(IntegrityError) as refused, world.engine.begin() as connection:
        connection.execute(text(f"UPDATE knowledge.report_notebook_deliveries SET {change}"))  # noqa: S608
    assert '"a_report_notebook_status_is_known"' in str(refused.value)
