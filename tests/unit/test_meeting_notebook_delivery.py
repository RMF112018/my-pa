"""WP-RMNB AC-N3 and the due/skip rules: `MeetingNotebookDelivery` over in-memory fakes.

The ledger and the Meetings are an in-memory repository; the NAS copy goes to
a real `FilesystemFileWorkspaceStore` under `tmp_path`; the PDF port is a fake
whose bytes are a digest of the layout (so prep changes change the bytes and
the same prep gives the same bytes); the uploader is a recording fake. No
rmapi, no reMarkable cloud, no real meeting content.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.meeting_notebook_delivery import (
    NAS_VERSION_CAUSE,
    MeetingNotebookDelivery,
    NotebookSettings,
    backoff,
    field_notes_path,
    has_other_attendee,
)
from my_pa.contracts.ports import (
    NotebookDeliveryError,
    NotebookDeliveryKind,
    NotebookDeliveryPort,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
    NotebookMeetingInput,
    RemoteDocument,
)
from my_pa.domain.meeting.notebook import FieldNotesInfo, Font, NotebookLayout
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

PRINCIPAL = "prn_Synthetic0001"
SERIES = "mser_SyntheticStandup1"
NOW = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)
OWN = ("rmf@example.com", "RMF.Alias@Example.com")
FIELD_NOTES_MAGIC = b"FIELDNOTES:"
PREPPED_MAGIC = b"PREPPED:"


def _meeting(
    meeting_id: str = "mtg_Synthetic0001",
    *,
    start: datetime = NOW + timedelta(minutes=45),
    emails: tuple[str | None, ...] = ("rmf@example.com", "other@example.com"),
    version: int = 1,
    prep: str | None = "## Questions to raise\n- one\n",
    series: str | None = None,
) -> NotebookMeetingInput:
    return NotebookMeetingInput(
        meeting_id=meeting_id,
        meeting_series_id=series,
        title="Synthetic meeting",
        start_at=start,
        end_at=start + timedelta(minutes=30),
        timezone_name="America/New_York",
        attendee_emails=emails,
        prep_version_number=version,
        prep_markdown=prep,
    )


class FakeLedger:
    def __init__(self, world: World) -> None:
        self.world = world

    def due_meetings(
        self, principal_id: str, *, after: datetime, until: datetime, limit: int
    ) -> tuple[NotebookMeetingInput, ...]:
        rows = [
            m
            for m in self.world.meetings.values()
            if after < m.start_at <= until and m.meeting_id not in self.world.cancelled
        ]
        return tuple(sorted(rows, key=lambda m: m.start_at)[:limit])

    def meeting_input(self, principal_id: str, meeting_id: str) -> NotebookMeetingInput | None:
        return self.world.meetings.get(meeting_id)

    def self_addresses(self, principal_id: str) -> tuple[str, ...]:
        return self.world.own

    def read_delivery(
        self, principal_id: str, meeting_id: str, version: int, kind: NotebookDeliveryKind
    ) -> NotebookDeliveryRecord | None:
        return self.world.rows.get((meeting_id, version, kind))

    def latest_delivery(
        self, principal_id: str, meeting_id: str, kind: NotebookDeliveryKind
    ) -> NotebookDeliveryRecord | None:
        rows = [r for (m, _, k), r in self.world.rows.items() if m == meeting_id and k == kind]
        return max(rows, key=lambda r: r.prep_version_number) if rows else None

    def last_upload(
        self, principal_id: str, meeting_id: str, remote_path: str
    ) -> NotebookDeliveryRecord | None:
        rows = [
            r
            for (m, _, _), r in self.world.rows.items()
            if m == meeting_id and r.remote_path == remote_path and r.remote_id is not None
        ]
        return max(rows, key=lambda r: (r.updated_at, r.prep_version_number)) if rows else None

    def save_delivery(self, principal_id: str, record: NotebookDeliveryRecord) -> None:
        key = (record.meeting_id, record.prep_version_number, record.kind)
        self.world.rows[key] = record


class FakeFileRows:
    def __init__(self, world: World) -> None:
        self.world = world

    def lock_workspace(self, workspace_id: str) -> None:
        self.world.locks += 1

    def record_version(self, **values: Any) -> None:  # noqa: ANN401
        self.world.versions.append(values)


class FakeUnit:
    def __init__(self, world: World) -> None:
        self.meeting_notebooks = FakeLedger(world)
        self.file_workspace = FakeFileRows(world)


class FakePdf:
    """Bytes are a digest of the layout; Field Notes are `FIELDNOTES:<pages>`."""

    def __init__(self) -> None:
        self.failures: tuple[str, ...] = ()

    def measure(self, text: str, font: Font, size: float) -> float:
        return len(text) * size * 0.5

    def field_notes_info(self, data: bytes) -> FieldNotesInfo:
        prepped = data.startswith(PREPPED_MAGIC)
        body = data.removeprefix(PREPPED_MAGIC)
        if not body.startswith(FIELD_NOTES_MAGIC):
            raise ValueError("not a pdf")
        pages = int(body.removeprefix(FIELD_NOTES_MAGIC).split(b":")[0])
        return FieldNotesInfo(pages, 514.0, 685.0, already_prepended=prepped)

    def render(
        self, layout: NotebookLayout, *, page_size: tuple[float, float] | None = None
    ) -> bytes:
        digest = hashlib.sha256(repr((layout, page_size)).encode()).hexdigest()
        return f"%PDF-fake {digest}".encode()

    def merge(self, prep_pdf: bytes, field_notes: bytes) -> bytes:
        return PREPPED_MAGIC + prep_pdf + b"|" + field_notes

    def check(
        self, layout: NotebookLayout, native: bytes, final: bytes, **_: object
    ) -> tuple[str, ...]:
        return self.failures


@dataclass
class FakeUploader:
    """The cloud: documents by path with an id and a version, as `stat` reports them."""

    error: str | None = None
    crash: Exception | None = None
    puts: list[tuple[str, str, bytes]] = field(default_factory=list)
    docs: dict[str, RemoteDocument] = field(default_factory=dict)
    stats: list[str] = field(default_factory=list)
    stat_error: str | None = None
    inked: set[str] = field(default_factory=set)
    ink_checks: list[str] = field(default_factory=list)
    ink_error: str | None = None
    during_put: Callable[[], None] | None = None
    during_stat: Callable[[], None] | None = None

    def put(self, folder: str, name: str, pdf: bytes) -> str:
        if self.during_put is not None:
            self.during_put()
        if self.crash is not None:
            raise self.crash
        if self.error is not None:
            raise NotebookDeliveryError(self.error, "redacted detail")
        self.puts.append((folder, name, pdf))
        path = f"{folder}/{name}"
        # As on the real cloud: a new ID, Version 0, a client mtime.
        self.docs[path] = RemoteDocument(f"doc-{len(self.puts)}", 0, "2026-12-04T14:00:00Z")
        return path

    def stat(self, path: str) -> RemoteDocument | None:
        self.stats.append(path)
        if self.during_stat is not None:
            self.during_stat()
        if self.stat_error is not None:
            raise NotebookDeliveryError(self.stat_error)
        return self.docs.get(path)

    def has_ink(self, path: str) -> bool:
        self.ink_checks.append(path)
        if self.ink_error is not None:
            raise NotebookDeliveryError(self.ink_error)
        return path in self.inked

    def with_time_left(self, seconds: float) -> FakeUploader:
        return self

    def touch(self, path: str) -> None:
        """Someone changed the document and the version moved (not seen on the real cloud)."""
        doc = self.docs[path]
        self.docs[path] = RemoteDocument(doc.document_id, doc.version + 1, doc.modified_client)

    def edit(self, path: str) -> None:
        """Edited on the tablet and synced, as the real cloud shows it: same ID and
        Version (0), a new `ModifiedClient`."""
        doc = self.docs[path]
        self.docs[path] = RemoteDocument(doc.document_id, doc.version, "2026-12-04T14:30:00Z")


@dataclass
class World:
    root: Path
    now: datetime = NOW
    meetings: dict[str, NotebookMeetingInput] = field(default_factory=dict)
    cancelled: set[str] = field(default_factory=set)
    own: tuple[str, ...] = OWN
    rows: dict[tuple[str, int, NotebookDeliveryKind], NotebookDeliveryRecord] = field(
        default_factory=dict
    )
    locks: int = 0
    versions: list[dict[str, Any]] = field(default_factory=list)
    logs: list[dict[str, object]] = field(default_factory=list)
    pdf: FakePdf = field(default_factory=FakePdf)
    uploader: FakeUploader = field(default_factory=FakeUploader)
    #: The monotonic clock the tick budget reads, in seconds.
    seconds: float = 0.0
    budget: timedelta = timedelta(seconds=90)

    def add(self, meeting: NotebookMeetingInput) -> NotebookMeetingInput:
        self.meetings[meeting.meeting_id] = meeting
        return meeting

    @contextmanager
    def unit(self) -> Iterator[FakeUnit]:
        yield FakeUnit(self)

    def service(
        self,
        *,
        uploader: bool = True,
        delivery: NotebookDeliveryPort | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> MeetingNotebookDelivery:
        # No disk reserve: the 20 GiB default tied these tests to the runner's free space.
        store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        return MeetingNotebookDelivery(
            unit_of_work=self.unit,  # type: ignore[arg-type]
            stores=lambda _workspace: store,
            pdf=self.pdf,
            delivery=(delivery or self.uploader) if uploader else None,  # type: ignore[arg-type]
            settings=NotebookSettings(
                lead=timedelta(minutes=60),
                remote_folder="/TBR/TBR Meetings",
                standup_folder="/TBR/TBR Standup",
                standup_series_id=SERIES,
                workspace_id="mcp",
                tick_budget=self.budget,
                replace_cutoff=timedelta(minutes=15),
            ),
            clock=lambda: self.now,
            log=lambda fields: self.logs.append(dict(fields)),
            monotonic=monotonic or (lambda: self.seconds),
        )

    def run(self) -> dict[str, int]:
        return dict(self.service().run_due(PRINCIPAL).counts)

    def field_notes(
        self, meeting: NotebookMeetingInput, pages: int = 3, *, prepped: bool = False
    ) -> None:
        target = self.root / field_notes_path(meeting)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = FIELD_NOTES_MAGIC + str(pages).encode() + b":synthetic"
        target.write_bytes((PREPPED_MAGIC if prepped else b"") + data)

    def row(
        self,
        meeting: NotebookMeetingInput,
        kind: NotebookDeliveryKind = NotebookDeliveryKind.REGULAR,
    ) -> NotebookDeliveryRecord:
        return self.rows[(meeting.meeting_id, meeting.prep_version_number, kind)]


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = tmp_path / "workspace"
    root.mkdir()
    return World(root)


# ---- the rules as functions --------------------------------------------------------------


def test_backoff_doubles_then_caps_at_fifteen_minutes() -> None:
    assert [backoff(n).seconds // 60 for n in range(1, 8)] == [1, 2, 4, 8, 15, 15, 15]


def test_other_attendee_uses_the_self_set_case_insensitively() -> None:
    assert not has_other_attendee(_meeting(emails=("RMF@example.com",)), OWN)
    assert not has_other_attendee(_meeting(emails=("rmf.alias@example.com",)), OWN)
    assert not has_other_attendee(_meeting(emails=()), OWN)
    assert has_other_attendee(_meeting(emails=("rmf@example.com", None)), OWN)
    assert has_other_attendee(_meeting(emails=("rmf@example.com",)), ())


# ---- due window --------------------------------------------------------------------------


def test_only_meetings_starting_within_the_lead_and_not_cancelled_are_due(world: World) -> None:
    world.add(_meeting("mtg_Due0000001", start=NOW + timedelta(minutes=60)))
    world.add(_meeting("mtg_Late000001", start=NOW + timedelta(minutes=61)))
    world.add(_meeting("mtg_Past000001", start=NOW))
    world.add(_meeting("mtg_Gone000001", start=NOW + timedelta(minutes=10)))
    world.cancelled.add("mtg_Gone000001")
    report = world.service().run_due(PRINCIPAL)
    assert report.due == 1 and dict(report.counts) == {"delivered": 1}
    assert [put[1] for put in world.uploader.puts] == ["20261204-1000-Synthetic meeting"]


# ---- AC-N3 ---------------------------------------------------------------------------------


def test_one_upload_per_bytes_and_a_nas_copy(world: World) -> None:
    meeting = world.add(_meeting())
    assert world.run() == {"delivered": 1}
    assert world.run() == {"unchanged": 1}
    assert world.run() == {"unchanged": 1}
    assert len(world.uploader.puts) == 1
    folder, name, pdf = world.uploader.puts[0]
    assert folder == "/TBR/TBR Meetings"
    row = world.row(meeting)
    assert row.status is NotebookDeliveryStatus.DELIVERED and row.attempts == 1
    assert row.pdf_sha256 == hashlib.sha256(pdf).hexdigest()
    assert row.remote_path == f"/TBR/TBR Meetings/{name}"
    nas = world.root / "My PA/Notebooks/TBR Meetings" / f"{name}.pdf"
    assert nas.read_bytes() == pdf
    delivered = [line for line in world.logs if line["event"] == "meeting_notebooks.delivered"]
    assert delivered and "Synthetic meeting" not in repr(world.logs)  # no title in the log


def test_a_new_prep_version_replaces_the_notebook_in_place(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    world.add(
        replace(meeting, prep_version_number=2, prep_markdown="## Questions to raise\n- two\n")
    )
    assert world.run() == {"delivered": 1}
    (_, first, old), (_, second, new) = world.uploader.puts
    assert first == second and old != new
    nas = world.root / "My PA/Notebooks/TBR Meetings" / f"{first}.pdf"
    assert nas.read_bytes() == new
    assert [v["cause"] for v in world.versions] == [NAS_VERSION_CAUSE]
    assert world.versions[0]["sha256"] == hashlib.sha256(old).hexdigest()


def test_a_new_prep_version_with_the_same_bytes_uploads_nothing(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    world.add(
        replace(
            meeting,
            prep_version_number=2,
            prep_markdown=meeting.prep_markdown + "## Sources\n- x\n",
        )
    )
    assert world.run() == {"unchanged": 1}
    assert len(world.uploader.puts) == 1
    assert (
        world.rows[(meeting.meeting_id, 2, NotebookDeliveryKind.REGULAR)].status
        is NotebookDeliveryStatus.DELIVERED
    )


def test_nothing_changes_once_the_meeting_has_started(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    world.now = meeting.start_at + timedelta(minutes=1)
    world.add(replace(meeting, prep_version_number=2, prep_markdown="## Gaps\n- late\n"))
    assert world.service().run_due(PRINCIPAL).due == 0
    assert len(world.uploader.puts) == 1


def test_self_only_meetings_get_no_notebook(world: World) -> None:
    meeting = world.add(_meeting(emails=("rmf@example.com",)))
    assert world.run() == {"skipped_self_only": 1}
    assert world.run() == {"skipped_self_only": 1}
    assert world.uploader.puts == []
    assert world.row(meeting).status is NotebookDeliveryStatus.SKIPPED
    assert not (world.root / "My PA/Notebooks").exists()


def test_no_prep_uses_the_fallback_and_still_delivers(world: World) -> None:
    world.add(_meeting(prep=None, version=0))
    assert world.run() == {"delivered": 1}


def test_failed_upload_backs_off_and_keeps_retrying_up_to_the_start(world: World) -> None:
    """Finding 5: a backoff past the start retries at max(now + 1 min, start - 2 min)."""
    meeting = world.add(_meeting(start=NOW + timedelta(minutes=10)))
    world.uploader.error = "rmapi_error"
    assert world.run() == {"failed": 1}
    row = world.row(meeting)
    assert (row.status, row.reason_code, row.attempts) == (
        NotebookDeliveryStatus.FAILED,
        "rmapi_error",
        1,
    )
    assert row.next_attempt_at == NOW + timedelta(minutes=1)
    assert world.run() == {"backoff": 1}
    for minutes, attempts, retry in ((1, 2, 3), (3, 3, 7), (7, 4, 8), (8, 5, 9)):
        world.now = NOW + timedelta(minutes=minutes)
        assert world.run() == {"failed": 1}
        row = world.row(meeting)
        assert row.attempts == attempts
        assert row.next_attempt_at == NOW + timedelta(minutes=retry)
    assert all(line["event"] != "meeting_notebooks.gave_up" for line in world.logs)
    world.now = NOW + timedelta(minutes=9)
    assert world.run() == {"failed": 1}
    assert world.logs[-1]["event"] == "meeting_notebooks.gave_up"
    assert "redacted detail" not in repr(world.logs)
    world.uploader.error = None
    world.now = NOW + timedelta(minutes=9, seconds=30)
    assert world.service().deliver_now(PRINCIPAL, meeting.meeting_id).code == "delivered"


def test_a_failed_check_blocks_the_upload(world: World) -> None:
    meeting = world.add(_meeting())
    world.pdf.failures = ("text_outside_box",)
    assert world.run() == {"failed_check": 1}
    assert world.run() == {"failed_check": 1}
    assert world.uploader.puts == []
    row = world.row(meeting)
    assert (row.status, row.reason_code) == (NotebookDeliveryStatus.FAILED, "check")
    assert not (world.root / "My PA/Notebooks").exists()


def test_no_uploader_records_uploader_unconfigured_but_keeps_the_nas_copy(world: World) -> None:
    meeting = world.add(_meeting())
    assert dict(world.service(uploader=False).run_due(PRINCIPAL).counts) == {"failed": 1}
    assert world.row(meeting).reason_code == "uploader_unconfigured"
    assert list((world.root / "My PA/Notebooks/TBR Meetings").iterdir())


def test_one_meetings_crash_does_not_stop_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(_meeting("mtg_Crash00001", start=NOW + timedelta(minutes=5)))
    world.add(_meeting("mtg_Fine000001", start=NOW + timedelta(minutes=6)))
    service = world.service()
    original = service.build

    def build(meeting: NotebookMeetingInput, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if meeting.meeting_id == "mtg_Crash00001":
            raise RuntimeError("synthetic")
        return original(meeting, *args, **kwargs)

    monkeypatch.setattr(service, "build", build)
    assert dict(service.run_due(PRINCIPAL).counts) == {"delivered": 1, "internal_error": 1}


# ---- AC-N4 at the service: the standup ------------------------------------------------------


def _standup(world: World, **kwargs: Any) -> NotebookMeetingInput:  # noqa: ANN401
    return world.add(_meeting("mtg_Standup0001", series=SERIES, **kwargs))


def test_standup_waits_for_field_notes_then_delivers_prep_only_then_replaces(world: World) -> None:
    meeting = _standup(world, start=NOW + timedelta(minutes=45))
    assert world.run() == {"waiting_field_notes": 1}
    world.now = NOW + timedelta(minutes=15)  # 30 minutes before the start
    assert world.run() == {"delivered": 1}
    assert (
        world.row(meeting, NotebookDeliveryKind.STANDUP_PREP_ONLY).status
        is NotebookDeliveryStatus.DELIVERED
    )
    world.field_notes(meeting)
    assert world.run() == {"delivered": 1}
    assert world.run() == {"unchanged": 1}
    (f1, n1, _), (f2, n2, combined) = world.uploader.puts
    assert f1 == f2 == "/TBR/TBR Standup" and n1 == n2 == "20261204-tbr-standup"
    assert combined.startswith(PREPPED_MAGIC) and combined.endswith(b"FIELDNOTES:3:synthetic")
    assert world.row(meeting, NotebookDeliveryKind.STANDUP_COMBINED).page_count is not None
    assert (
        world.root / "My PA/Notebooks/TBR Standup/20261204-tbr-standup.pdf"
    ).read_bytes() == combined
    # The source Field Notes are never touched.
    assert (world.root / field_notes_path(meeting)).read_bytes() == b"FIELDNOTES:3:synthetic"


def test_standup_with_field_notes_present_delivers_combined_at_once(world: World) -> None:
    meeting = _standup(world)
    world.field_notes(meeting, pages=2)
    assert world.run() == {"delivered": 1}
    assert world.row(meeting, NotebookDeliveryKind.STANDUP_COMBINED).page_count == 2 + 2


def test_standup_never_prepends_twice(world: World) -> None:
    meeting = _standup(world)
    world.field_notes(meeting, prepped=True)
    assert world.run() == {"skipped_already_prepended": 1}
    assert world.uploader.puts == []


def test_standup_combined_is_never_downgraded_when_field_notes_vanish(world: World) -> None:
    meeting = _standup(world, start=NOW + timedelta(minutes=20))
    world.field_notes(meeting)
    world.run()
    (world.root / field_notes_path(meeting)).unlink()
    assert world.run() == {"unchanged": 1}
    assert len(world.uploader.puts) == 1


def test_standup_self_only_is_skipped_too(world: World) -> None:
    _standup(world, emails=("rmf@example.com",))
    assert world.run() == {"skipped_self_only": 1}


def test_preview_writes_nothing(world: World) -> None:
    meeting = world.add(_meeting())
    built = world.service().preview(PRINCIPAL, meeting.meeting_id)
    assert built is not None and built.kind is NotebookDeliveryKind.REGULAR
    assert world.rows == {} and world.uploader.puts == []
    assert not (world.root / "My PA").exists()
    assert world.service().preview(PRINCIPAL, "mtg_Absent00001") is None


# ---- never over ink (operator correction 2026-12-05) ------------------------------------------


def test_a_prep_change_never_replaces_an_inked_notebook(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    (_, name, first) = world.uploader.puts[0]
    world.uploader.inked.add(f"/TBR/TBR Meetings/{name}")
    world.add(replace(meeting, prep_version_number=2, prep_markdown="## Gaps\n- changed\n"))
    assert world.run() == {"skipped_has_ink": 1}
    assert world.run() == {"skipped_has_ink": 1}
    assert len(world.uploader.puts) == 1  # the inked notebook is kept
    row = world.rows[(meeting.meeting_id, 2, NotebookDeliveryKind.REGULAR)]
    assert (row.status, row.reason_code) == (NotebookDeliveryStatus.SKIPPED, "has_ink")
    assert row.remote_path == f"/TBR/TBR Meetings/{name}" and row.pdf_sha256 is not None
    nas = (world.root / "My PA/Notebooks/TBR Meetings" / f"{name}.pdf").read_bytes()
    assert nas != first and hashlib.sha256(nas).hexdigest() == row.pdf_sha256
    notices = [line for line in world.logs if line["event"] == "meeting_notebooks.has_ink"]
    assert len(notices) == 1  # one line, not one per tick
    assert world.service().deliver_now(PRINCIPAL, meeting.meeting_id).code == "skipped_has_ink"
    assert len(world.uploader.puts) == 1


def test_the_standup_swap_never_replaces_an_inked_prep_only_notebook(world: World) -> None:
    meeting = _standup(world, start=NOW + timedelta(minutes=20))
    assert world.run() == {"delivered": 1}  # prep only, inside the grace
    world.uploader.inked.add("/TBR/TBR Standup/20261204-tbr-standup")
    world.field_notes(meeting)
    assert world.run() == {"skipped_has_ink": 1}
    assert len(world.uploader.puts) == 1
    combined = world.row(meeting, NotebookDeliveryKind.STANDUP_COMBINED)
    assert combined.reason_code == "has_ink"
    nas = world.root / "My PA/Notebooks/TBR Standup/20261204-tbr-standup.pdf"
    assert nas.read_bytes().startswith(PREPPED_MAGIC)


def test_every_replace_asks_first_and_a_failed_ink_check_is_a_retried_failure(
    world: World,
) -> None:
    meeting = world.add(_meeting())
    world.run()
    world.add(replace(meeting, prep_version_number=2, prep_markdown="## Gaps\n- changed\n"))
    world.uploader.ink_error = "rmapi_error"
    assert world.run() == {"failed": 1}
    assert len(world.uploader.puts) == 1
    assert world.rows[(meeting.meeting_id, 2, NotebookDeliveryKind.REGULAR)].reason_code == (
        "rmapi_error"
    )
    world.uploader.ink_error = None
    world.now = NOW + timedelta(minutes=1)
    assert world.run() == {"delivered": 1}
    assert len(world.uploader.ink_checks) == 2


# ---- review round 1, finding 2: the input digest ------------------------------------------------


class NoisyPdf(FakePdf):
    """A renderer whose merge differs on every call, as pdfium's random /ID did."""

    def __init__(self) -> None:
        super().__init__()
        self.merges = 0

    def merge(self, prep_pdf: bytes, field_notes: bytes) -> bytes:
        self.merges += 1
        return super().merge(prep_pdf, field_notes) + f"/ID {self.merges}".encode()


def test_two_ticks_with_the_same_inputs_upload_once_whatever_the_bytes(world: World) -> None:
    world.pdf = NoisyPdf()
    meeting = _standup(world)
    world.field_notes(meeting)
    assert world.run() == {"delivered": 1}
    calls = (len(world.uploader.stats), world.pdf.merges, world.locks)
    assert world.run() == {"unchanged": 1}
    assert world.run() == {"unchanged": 1}
    assert len(world.uploader.puts) == 1
    # Nothing at all on an unchanged tick: no build, no NAS write, no stat.
    assert (len(world.uploader.stats), world.pdf.merges, world.locks) == calls
    row = world.row(meeting, NotebookDeliveryKind.STANDUP_COMBINED)
    assert row.input_sha256 is not None and len(row.input_sha256) == 64


def test_new_field_notes_are_new_inputs(world: World) -> None:
    meeting = _standup(world)
    world.field_notes(meeting, pages=2)
    world.run()
    first = world.row(meeting, NotebookDeliveryKind.STANDUP_COMBINED).input_sha256
    world.field_notes(meeting, pages=3)
    assert world.run() == {"delivered": 1}
    assert world.row(meeting, NotebookDeliveryKind.STANDUP_COMBINED).input_sha256 != first
    assert len(world.uploader.puts) == 2


# ---- finding 4: never replace a notebook someone else touched -------------------------------


def _target(world: World, meeting: NotebookMeetingInput) -> str:
    built = world.service().preview(PRINCIPAL, meeting.meeting_id)
    assert built is not None
    return built.target


def _delivered_then_changed(world: World) -> tuple[NotebookMeetingInput, str]:
    meeting = world.add(_meeting())
    world.run()
    target = f"/TBR/TBR Meetings/{world.uploader.puts[0][1]}"
    world.add(replace(meeting, prep_version_number=2, prep_markdown="## Gaps\n- changed\n"))
    return meeting, target


def test_after_a_put_the_cloud_identity_is_recorded(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    row = world.row(meeting)
    assert (row.remote_id, row.remote_version, row.remote_modified_client) == (
        "doc-1",
        0,
        "2026-12-04T14:00:00Z",
    )


def test_a_changed_cloud_version_is_never_replaced(world: World) -> None:
    meeting, target = _delivered_then_changed(world)
    world.uploader.touch(target)
    assert world.run() == {"skipped_modified_remote": 1}
    assert world.run() == {"skipped_modified_remote": 1}
    assert len(world.uploader.puts) == 1 and world.uploader.ink_checks == []
    row = world.rows[(meeting.meeting_id, 2, NotebookDeliveryKind.REGULAR)]
    assert (row.status, row.reason_code) == (NotebookDeliveryStatus.SKIPPED, "modified_remote")
    notices = [line for line in world.logs if line["event"] == "meeting_notebooks.modified_remote"]
    assert len(notices) == 1
    nas = world.root / "My PA/Notebooks/TBR Meetings" / f"{target.rsplit('/', 1)[1]}.pdf"
    assert hashlib.sha256(nas.read_bytes()).hexdigest() == row.pdf_sha256


def test_a_notebook_we_never_uploaded_is_never_replaced(world: World) -> None:
    meeting = world.add(_meeting())
    world.uploader.docs[_target(world, meeting)] = RemoteDocument("someone-else", 4)
    assert world.run() == {"skipped_modified_remote": 1}
    assert world.uploader.puts == []
    assert world.row(meeting).reason_code == "modified_remote"


def test_no_replace_inside_the_cutoff_but_a_first_delivery_still_goes(world: World) -> None:
    meeting, _ = _delivered_then_changed(world)
    world.now = meeting.start_at - timedelta(minutes=14)
    assert world.run() == {"skipped_replace_cutoff": 1}
    assert len(world.uploader.puts) == 1
    late = world.add(_meeting("mtg_Late000001", start=world.now + timedelta(minutes=5)))
    assert world.service().deliver_now(PRINCIPAL, late.meeting_id).code == "delivered"


# ---- finding 6: the uploading row and unexpected exceptions --------------------------------


def test_the_row_says_uploading_before_the_put(world: World) -> None:
    meeting = world.add(_meeting())
    seen: list[NotebookDeliveryStatus] = []
    world.uploader.during_put = lambda: seen.append(world.row(meeting).status)
    world.run()
    assert seen == [NotebookDeliveryStatus.UPLOADING]
    assert world.row(meeting).status is NotebookDeliveryStatus.DELIVERED


def test_an_unexpected_exception_records_a_failure_with_backoff(world: World) -> None:
    meeting = world.add(_meeting())
    world.uploader.crash = NotImplementedError("unsupported compression")
    assert world.run() == {"failed": 1}
    row = world.row(meeting)
    assert (row.status, row.reason_code, row.attempts) == (
        NotebookDeliveryStatus.FAILED,
        "internal_error",
        1,
    )
    assert row.next_attempt_at == NOW + timedelta(minutes=1)
    assert world.run() == {"backoff": 1}
    assert "unsupported compression" not in repr(world.logs)


def _crashed_mid_upload(world: World, *, landed: bool) -> NotebookMeetingInput:
    meeting = world.add(_meeting())

    def die() -> None:
        if landed:
            world.uploader.docs[target] = RemoteDocument("doc-landed", 1)
        raise SystemExit("process killed")

    target = _target(world, meeting)
    world.uploader.during_put = die
    with pytest.raises(SystemExit):
        world.run()
    world.uploader.during_put = None
    assert world.row(meeting).status is NotebookDeliveryStatus.UPLOADING
    return meeting


def test_a_fresh_uploading_row_waits(world: World) -> None:
    _crashed_mid_upload(world, landed=True)
    world.now = NOW + timedelta(minutes=9)
    assert world.run() == {"uploading": 1}
    assert world.uploader.puts == []


def test_a_stale_uploading_row_is_verified_not_blindly_reput(world: World) -> None:
    meeting = _crashed_mid_upload(world, landed=True)
    world.now = NOW + timedelta(minutes=11)
    assert world.run() == {"skipped_modified_remote": 1}
    assert world.uploader.puts == []
    assert world.row(meeting).reason_code == "modified_remote"


def test_a_stale_uploading_row_whose_put_never_landed_uploads(world: World) -> None:
    _crashed_mid_upload(world, landed=False)
    world.now = NOW + timedelta(minutes=11)
    assert world.run() == {"delivered": 1}
    assert len(world.uploader.puts) == 1


# ---- finding 3: the tick budget and the circuit breaker -------------------------------------


def test_the_tick_stops_when_its_budget_is_spent(world: World) -> None:
    for n in range(4):
        world.add(_meeting(f"mtg_Budget0000{n}", start=NOW + timedelta(minutes=10 + n)))

    def slow() -> None:
        world.seconds += 50

    world.uploader.during_put = slow
    report = world.service().run_due(PRINCIPAL)
    assert dict(report.counts) == {"budget_exhausted": 2, "delivered": 2}
    assert len(world.uploader.puts) == 2
    # The two left over are not touched at all: no build, no stat.
    assert [path.rsplit("/", 1)[1][:13] for path in world.uploader.stats[::2]] == [
        "20261204-0910",
        "20261204-0911",
    ]


def test_a_put_never_starts_once_the_budget_is_spent(world: World) -> None:
    """The budget is checked again right before `put`: slow checks cannot overrun it."""
    world.add(_meeting(start=NOW + timedelta(minutes=10)))

    def slow() -> None:
        world.seconds += 100

    world.uploader.during_stat = slow
    report = world.service().run_due(PRINCIPAL)
    assert dict(report.counts) == {"budget_exhausted": 1}
    assert world.uploader.puts == [] and world.rows == {}


def test_a_hung_rmapi_opens_the_circuit_and_later_meetings_are_not_attempted(
    world: World, tmp_path: Path
) -> None:
    import time

    from tests.meeting_notebook_fake_rmapi import FakeRmapi

    (tmp_path / "rmapi-home").mkdir()
    fake = FakeRmapi(tmp_path / "rmapi-home")
    fake.answer("stat", sleep=5, code=0)
    for n in range(3):
        world.add(_meeting(f"mtg_Hung00000{n}", start=NOW + timedelta(minutes=10 + n)))
    service = world.service(delivery=fake.delivery(timeout=1))
    world.seconds = time.monotonic()
    started = time.monotonic()
    report = service.run_due(PRINCIPAL)
    assert time.monotonic() - started < 4  # one 1-second timeout, not three
    assert dict(report.counts) == {"circuit_open": 2, "failed": 1}
    assert fake.verbs() == ["stat"]
    # Open for five minutes: the next tick calls nothing at all.
    assert dict(service.run_due(PRINCIPAL).counts) == {"circuit_open": 1}
    assert fake.verbs() == ["stat"]
    world.seconds += 301
    fake.answer("stat", code=1, stderr="Error:  file doesn't exist")
    world.now = NOW + timedelta(minutes=2)
    assert "circuit_open" not in dict(service.run_due(PRINCIPAL).counts)


def test_a_throttled_cloud_opens_the_circuit_like_an_unreachable_one(
    world: World, tmp_path: Path
) -> None:
    """WP-RMNT-2b: a 429 on the token renewal is `rate_limited`, and stops the tick."""
    from tests.meeting_notebook_fake_rmapi import FakeRmapi

    (tmp_path / "rmapi-home").mkdir()
    fake = FakeRmapi(tmp_path / "rmapi-home")
    fake.answer("stat", code=1, stderr="Error: failed to renew user token: 429 Too Many Requests")
    for n in range(3):
        world.add(_meeting(f"mtg_Slow00000{n}", start=NOW + timedelta(minutes=10 + n)))
    service = world.service(delivery=fake.delivery())
    report = service.run_due(PRINCIPAL)
    assert dict(report.counts) == {"circuit_open": 2, "failed": 1}
    assert fake.verbs() == ["stat"]
    assert dict(service.run_due(PRINCIPAL).counts) == {"circuit_open": 1}


def test_a_failed_outcome_carries_the_redacted_detail_for_the_cli_only(world: World) -> None:
    """Nit 15: `notebooks deliver` prints rmapi's redacted detail; no log line carries it."""
    meeting = world.add(_meeting())
    world.uploader.error = "rmapi_error"
    outcome = world.service().deliver_now(PRINCIPAL, meeting.meeting_id)
    assert (outcome.code, outcome.reason, outcome.detail) == (
        "failed",
        "rmapi_error",
        "redacted detail",
    )
    assert "redacted detail" not in repr(world.logs)


# ---- round 3, N1: the tablet changes ModifiedClient, not Version --------------------------


def test_an_edit_that_only_moves_modified_client_is_never_replaced(world: World) -> None:
    meeting, target = _delivered_then_changed(world)
    world.uploader.edit(target)
    assert world.run() == {"skipped_modified_remote": 1}
    assert len(world.uploader.puts) == 1 and world.uploader.ink_checks == []
    row = world.rows[(meeting.meeting_id, 2, NotebookDeliveryKind.REGULAR)]
    assert row.reason_code == "modified_remote"


def test_a_recorded_upload_without_modified_client_is_never_replaced(world: World) -> None:
    meeting, target = _delivered_then_changed(world)
    doc = world.uploader.docs[target]
    world.uploader.docs[target] = RemoteDocument(doc.document_id, doc.version, None)
    key = (meeting.meeting_id, 1, NotebookDeliveryKind.REGULAR)
    world.rows[key] = replace(world.rows[key], remote_modified_client=None)
    assert world.run() == {"skipped_modified_remote": 1}
    assert len(world.uploader.puts) == 1


# ---- round 3, N2: `notebooks deliver --recheck` ------------------------------------------------


def test_recheck_redelivers_a_notebook_deleted_on_the_tablet(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    target = _target(world, meeting)
    del world.uploader.docs[target]  # RMF deleted it on the tablet
    service = world.service()
    assert service.deliver_now(PRINCIPAL, meeting.meeting_id).code == "unchanged"
    assert len(world.uploader.puts) == 1
    assert service.deliver_now(PRINCIPAL, meeting.meeting_id, recheck=True).code == "delivered"
    assert len(world.uploader.puts) == 2
    assert world.uploader.ink_checks == []  # a first delivery: nothing there to check
    assert world.row(meeting).remote_id == "doc-2"


def test_recheck_replaces_an_untouched_notebook_outside_the_cutoff(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    target = _target(world, meeting)
    outcome = world.service().deliver_now(PRINCIPAL, meeting.meeting_id, recheck=True)
    assert outcome.code == "delivered"
    assert len(world.uploader.puts) == 2 and world.uploader.ink_checks == [target]


def test_recheck_still_runs_every_guard(world: World) -> None:
    meeting = world.add(_meeting())
    world.run()
    target = _target(world, meeting)
    world.uploader.edit(target)
    service = world.service()
    assert (
        service.deliver_now(PRINCIPAL, meeting.meeting_id, recheck=True).code
        == "skipped_modified_remote"
    )
    world.now = meeting.start_at - timedelta(minutes=10)
    assert (
        service.deliver_now(PRINCIPAL, meeting.meeting_id, recheck=True).code
        == "skipped_replace_cutoff"
    )
    assert len(world.uploader.puts) == 1


# ---- round 3, N3: each rmapi call is capped at the time left in the tick ---------------------


def test_a_slow_cloud_keeps_the_tick_within_budget_plus_one_call(
    world: World, tmp_path: Path
) -> None:
    """Every call just under the 2 s timeout; a 5 s budget; the tick ends by about 5 s."""
    import time

    from tests.meeting_notebook_fake_rmapi import FakeRmapi

    (tmp_path / "rmapi-home").mkdir()
    fake = FakeRmapi(tmp_path / "rmapi-home")
    for verb in ("stat", "mkdir", "put", "get"):
        fake.answer(verb, sleep=1.8)
    for n in range(3):
        world.add(_meeting(f"mtg_Slow00000{n}", start=NOW + timedelta(minutes=20 + n)))
    world.budget = timedelta(seconds=5)
    service = world.service(delivery=fake.delivery(timeout=2), monotonic=time.monotonic)
    started = time.monotonic()
    report = service.run_due(PRINCIPAL)
    elapsed = time.monotonic() - started
    assert elapsed < 5 + 2, elapsed  # the budget plus at most one call
    assert "circuit_open" not in report.counts  # a capped call is not a cloud timeout
    assert report.counts.get("budget_exhausted", 0) >= 2
    assert service._circuit_open_until is None


def test_field_notes_arriving_inside_the_cutoff_never_replace_the_prep_only_notebook(
    world: World,
) -> None:
    """Round 3, N5 (runbook): the prep-only notebook stays; the combined one is NAS-only."""
    meeting = _standup(world, start=NOW + timedelta(minutes=20))
    assert world.run() == {"delivered": 1}  # prep only, inside the 30-minute grace
    world.now = meeting.start_at - timedelta(minutes=10)
    world.field_notes(meeting)
    assert world.run() == {"skipped_replace_cutoff": 1}
    assert len(world.uploader.puts) == 1
    nas = world.root / "My PA/Notebooks/TBR Standup/20261204-tbr-standup.pdf"
    assert nas.read_bytes().startswith(PREPPED_MAGIC)
