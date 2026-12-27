"""WP-RMNB against PostgreSQL: the ledger repository and the step end to end.

The `database` tier, on a disposable current-head database. Meetings, their
attendees and their prep are written through `MeetingApplication`, exactly as
a client would. The step runs over the real unit of work, a real files
workspace store under `tmp_path`, the real renderer (skipped without DejaVu)
and a recording fake uploader: never rmapi, never the reMarkable cloud. Every
title, address and body is synthetic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError

from my_pa.application.meeting_notebook_delivery import (
    NAS_VERSION_CAUSE,
    MeetingNotebookDelivery,
    NotebookSettings,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.contracts.ports import (
    NotebookDeliveryKind,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
    RemoteDocument,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.model import (
    AttendeeResponseStatus,
    MeetingCreateRequest,
    MeetingUpdateRequest,
    NormalizedAttendee,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.tables import file_workspace_versions, meetings
from tests.database.test_meeting_application import NOW, ZONE, Harness, _partition
from tests.meeting_notebook_fixtures import SHORT_PREP, notebook_pdf

pytestmark = pytest.mark.database

START: Final = NOW + timedelta(minutes=40)


def _attendee(
    email: str, response: AttendeeResponseStatus = AttendeeResponseStatus.UNKNOWN
) -> NormalizedAttendee:
    return NormalizedAttendee(
        display_name=None,
        email_normalized=email,
        entity_id=None,
        is_organizer=False,
        response_status=response,
    )


@dataclass
class Uploader:
    puts: list[tuple[str, str, bytes]] = field(default_factory=list)
    docs: dict[str, RemoteDocument] = field(default_factory=dict)

    def put(self, folder: str, name: str, pdf: bytes) -> str:
        self.puts.append((folder, name, pdf))
        self.docs[f"{folder}/{name}"] = RemoteDocument(
            f"doc-{len(self.puts)}", 0, "2026-12-05T15:47:44Z"
        )
        return f"{folder}/{name}"

    def put_new(self, folder: str, name: str, pdf: bytes) -> str:
        assert f"{folder}/{name}" not in self.docs
        return self.put(folder, name, pdf)

    def stat(self, path: str) -> RemoteDocument | None:
        return self.docs.get(path)

    def with_time_left(self, seconds: float) -> Uploader:
        return self

    def has_ink(self, path: str) -> bool:
        return False


@dataclass
class World:
    engine: Engine
    harness: Harness
    root: Path
    mine: str
    theirs: str
    now: datetime = NOW
    uploader: Uploader = field(default_factory=Uploader)

    def meeting(
        self,
        principal_id: str | None = None,
        *,
        start: datetime = START,
        prep: str | None = SHORT_PREP,
        emails: tuple[str, ...] = ("someone@example.com",),
        declined: tuple[str, ...] = (),
    ) -> str:
        request = MeetingCreateRequest(
            title="Synthetic notebook sync",
            start_at=start,
            end_at=start + timedelta(minutes=30),
            timezone_name=ZONE,
            attendees=tuple(_attendee(email) for email in emails)
            + tuple(_attendee(email, AttendeeResponseStatus.DECLINED) for email in declined),
            prep_markdown=prep,
        )
        written = self.harness.create(
            principal_id or self.mine, request, issue_identifier(IdKind.CORRELATION)
        )
        return written.meeting.meeting_id

    def prep(self, meeting_id: str, body: str) -> None:
        current = self.harness.read(self.mine, meeting_id)
        self.harness.update(
            self.mine,
            MeetingUpdateRequest(meeting_id=meeting_id, prep_markdown=body),
            current.version,
            issue_identifier(IdKind.CORRELATION),
        )

    def service(self) -> MeetingNotebookDelivery:
        store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        return MeetingNotebookDelivery(
            unit_of_work=ingest_unit_of_work(self.engine),
            stores=lambda _workspace: store,
            pdf=notebook_pdf(),
            delivery=self.uploader,
            settings=NotebookSettings(
                lead=timedelta(minutes=60),
                remote_folder="/TBR/TBR Meetings",
                workspace_id="mcp",
            ),
            clock=lambda: self.now,
            log=lambda _fields: None,
        )

    def ledger(self) -> Any:  # noqa: ANN401
        return ingest_unit_of_work(self.engine)


@pytest.fixture
def world(db_engine: Engine, tmp_path: Path) -> World:
    root = tmp_path / "workspace"
    root.mkdir()
    with db_engine.begin() as connection:
        mine = _partition(connection).principal_id
        theirs = _partition(connection).principal_id
    return World(db_engine, Harness(db_engine), root, mine, theirs)


def test_due_meetings_are_the_window_not_cancelled_and_inside_the_partition(world: World) -> None:
    due = world.meeting(start=NOW + timedelta(minutes=60))
    world.meeting(start=NOW + timedelta(minutes=61))
    world.meeting(start=NOW)
    gone = world.meeting(start=NOW + timedelta(minutes=5))
    world.meeting(world.theirs, start=NOW + timedelta(minutes=5))
    with world.engine.begin() as connection:
        connection.execute(
            update(meetings)
            .where(meetings.c.meeting_id == gone)
            .values(status="cancelled", cancelled_at=NOW)
        )
    with world.ledger()() as unit:
        rows = unit.meeting_notebooks.due_meetings(
            world.mine, after=NOW, until=NOW + timedelta(minutes=60), limit=20
        )
        other = unit.meeting_notebooks.meeting_input(world.theirs, due)
    assert [row.meeting_id for row in rows] == [due]
    (row,) = rows
    assert row.attendee_emails == ("someone@example.com",)
    assert row.prep_version_number == 1 and row.prep_markdown == SHORT_PREP
    assert row.timezone_name == ZONE and row.meeting_series_id is None
    assert other is None


def test_the_prep_head_is_the_highest_version_and_no_prep_is_version_zero(world: World) -> None:
    meeting = world.meeting()
    world.prep(meeting, "## Questions to raise\n- second\n")
    bare = world.meeting(prep=None)
    with world.ledger()() as unit:
        head = unit.meeting_notebooks.meeting_input(world.mine, meeting)
        none = unit.meeting_notebooks.meeting_input(world.mine, bare)
    assert head is not None and head.prep_version_number == 2
    assert head.prep_markdown == "## Questions to raise\n- second\n"
    assert none is not None and (none.prep_version_number, none.prep_markdown) == (0, None)


def _record(meeting_id: str, **overrides: Any) -> NotebookDeliveryRecord:  # noqa: ANN401
    values: dict[str, Any] = {
        "meeting_id": meeting_id,
        "prep_version_number": 1,
        "kind": NotebookDeliveryKind.REGULAR,
        "status": NotebookDeliveryStatus.DELIVERED,
        "reason_code": None,
        "pdf_sha256": "a" * 64,
        "page_count": 5,
        "remote_path": "/TBR/TBR Meetings/n",
        "attempts": 1,
        "next_attempt_at": None,
        "delivered_at": NOW,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return NotebookDeliveryRecord(**values)


def test_the_ledger_upserts_one_row_per_key_inside_the_partition(world: World) -> None:
    meeting = world.meeting()
    failed = _record(
        meeting,
        status=NotebookDeliveryStatus.FAILED,
        reason_code="unreachable",
        remote_path=None,
        delivered_at=None,
        next_attempt_at=NOW + timedelta(minutes=1),
    )
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, failed)
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, _record(meeting, attempts=2))
    with world.ledger()() as unit:
        row = unit.meeting_notebooks.read_delivery(
            world.mine, meeting, 1, NotebookDeliveryKind.REGULAR
        )
        theirs = unit.meeting_notebooks.read_delivery(
            world.theirs, meeting, 1, NotebookDeliveryKind.REGULAR
        )
        listed = unit.meeting_notebooks.list_deliveries(
            world.mine, since=NOW, until=NOW + timedelta(days=1), limit=10
        )
    assert row == _record(meeting, attempts=2)
    assert theirs is None
    assert [(entry.record.meeting_id, entry.start_at) for entry in listed] == [(meeting, START)]


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"remote_path": None}, "a_delivered_meeting_notebook"),
        ({"status": NotebookDeliveryStatus.FAILED}, "an_undelivered_meeting_notebook_says_why"),
        ({"pdf_sha256": "not-a-digest"}, "a_meeting_notebook_digest_is_sha256"),
        ({"page_count": 0}, "a_meeting_notebook_page_count_is_bounded"),
    ],
)
def test_the_ledger_checks_refuse_incoherent_rows(
    world: World, overrides: dict[str, Any], constraint: str
) -> None:
    meeting = world.meeting()
    with pytest.raises(IntegrityError) as refusal, world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, _record(meeting, **overrides))
    assert constraint in str(refusal.value)


def test_a_row_for_another_principals_meeting_is_refused(world: World) -> None:
    theirs = world.meeting(world.theirs)
    with pytest.raises(IntegrityError) as refusal, world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, _record(theirs))
    assert "a_meeting_notebook_belongs_to_a_meeting_of_its_principal" in str(refusal.value)


def test_the_step_delivers_once_and_replaces_on_a_prep_change_with_a_nas_version(
    world: World,
) -> None:
    meeting = world.meeting()
    service = world.service()
    assert dict(service.run_due(world.mine).counts) == {"delivered": 1}
    assert dict(service.run_due(world.mine).counts) == {"unchanged": 1}
    world.prep(meeting, SHORT_PREP + "## Gaps\n- a synthetic gap\n")
    assert dict(service.run_due(world.mine).counts) == {"delivered": 1}
    assert len(world.uploader.puts) == 2
    (_, name, first), (_, again, second) = world.uploader.puts
    assert name == again and first != second
    nas = world.root / "My PA/Notebooks/TBR Meetings" / f"{name}.pdf"
    assert nas.read_bytes() == second
    with world.engine.connect() as connection:
        causes = connection.execute(
            select(file_workspace_versions.c.cause, file_workspace_versions.c.owner_principal_id)
        ).all()
    assert causes == [(NAS_VERSION_CAUSE, world.mine)]
    with world.ledger()() as unit:
        listed = unit.meeting_notebooks.list_deliveries(
            world.mine, since=NOW, until=NOW + timedelta(days=1), limit=10
        )
    assert [(e.record.prep_version_number, e.record.status) for e in listed] == [
        (1, NotebookDeliveryStatus.DELIVERED),
        (2, NotebookDeliveryStatus.DELIVERED),
    ]
    with world.ledger()() as unit:
        ordinary = unit.meeting_notebooks.ordinary_deliveries(world.mine, meeting)
        assert [row.prep_version_number for row in ordinary] == [2, 1]
        assert unit.meeting_notebooks.ordinary_deliveries(world.theirs, meeting) == ()


def test_a_legacy_standup_primary_of_any_prep_version_gets_no_ordinary_duplicate(
    world: World,
) -> None:
    meeting = world.meeting()
    legacy = _record(
        meeting,
        kind=NotebookDeliveryKind.STANDUP_COMBINED,
        remote_path="/TBR/TBR Standup/20261204-tbr-standup",
    )
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, legacy)
        unit.meeting_notebooks.save_delivery(world.theirs, _record(world.meeting(world.theirs)))
    world.prep(meeting, SHORT_PREP + "## Gaps\n- a synthetic gap\n")
    assert dict(world.service().run_due(world.mine).counts) == {"legacy_primary": 1}
    assert world.uploader.puts == [] and not (world.root / "My PA").exists()
    with world.ledger()() as unit:
        ledger = unit.meeting_notebooks
        assert ledger.standup_deliveries(world.mine, meeting) == (legacy,)
        assert ledger.standup_deliveries(world.theirs, meeting) == ()
        assert ledger.ordinary_deliveries(world.mine, meeting) == ()
        assert ledger.latest_delivery(world.mine, meeting, NotebookDeliveryKind.REGULAR) is None


def test_declined_attendees_are_not_listed(world: World) -> None:
    meeting = world.meeting(emails=("rmf@example.com",), declined=("declined@example.com",))
    with world.ledger()() as unit:
        row = unit.meeting_notebooks.meeting_input(world.mine, meeting)
    assert row is not None and row.attendee_emails == ("rmf@example.com",)


def test_the_new_columns_round_trip_and_last_upload_finds_our_identity(world: World) -> None:
    meeting = world.meeting()
    first = _record(
        meeting,
        input_sha256="b" * 64,
        remote_id="doc-1",
        remote_version=0,
        remote_modified_client="2026-12-04T14:00:00Z",
    )
    uploading = _record(
        meeting,
        prep_version_number=2,
        status=NotebookDeliveryStatus.UPLOADING,
        reason_code="uploading",
        delivered_at=None,
        updated_at=NOW + timedelta(minutes=1),
    )
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, first)
        unit.meeting_notebooks.save_delivery(world.mine, uploading)
    with world.ledger()() as unit:
        ledger = unit.meeting_notebooks
        row = ledger.read_delivery(world.mine, meeting, 1, NotebookDeliveryKind.REGULAR)
        ours = ledger.last_upload(world.mine, meeting, "/TBR/TBR Meetings/n")
        elsewhere = ledger.last_upload(world.mine, meeting, "/TBR/TBR Meetings/other")
        theirs = ledger.last_upload(world.theirs, meeting, "/TBR/TBR Meetings/n")
    assert row == first
    assert ours == first  # the uploading row has no identity, so it is not "ours"
    assert elsewhere is None and theirs is None


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"input_sha256": "x"}, "a_meeting_notebook_input_digest_is_sha256"),
        ({"remote_id": "doc"}, "a_meeting_notebook_remote_identity_is_whole"),
        ({"remote_id": "d", "remote_version": -1}, "a_meeting_notebook_remote_version_is"),
        ({"remote_modified_client": ""}, "a_meeting_notebook_remote_mtime_is_bounded"),
    ],
)
def test_the_new_columns_are_checked(
    world: World, overrides: dict[str, Any], constraint: str
) -> None:
    meeting = world.meeting()
    with pytest.raises(IntegrityError) as refusal, world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, _record(meeting, **overrides))
    assert constraint in str(refusal.value)
