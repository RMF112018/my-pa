"""MPI-DDEP D3 R02B: immutable notebook editions, over a mock provider.

The case ids (N03 to N09) are those of the frozen expectations. Every Meeting, person and
prep is invented. The provider is a mock: it shows what this service asks for and does with
each answer, and nothing about the real one.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from my_pa.application import meeting_notebook_editions
from my_pa.application.meeting_notebook_editions import (
    EditionSettings,
    MeetingNotebookEditions,
    WorkspaceCopies,
    read_status,
)
from my_pa.contracts.ports import (
    NotCreatedError,
    NotebookDeliveryError,
    NotebookDeliveryKind,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
    RemoteDocument,
)
from my_pa.domain.meeting.held_refresh import HeldRefresh
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook import Font, NotebookLayout, NotebookMeeting, Text
from my_pa.domain.meeting.notebook_edition import (
    Edition,
    EditionPhase,
    EditionPolicy,
    EditionState,
    Occurrence,
    RefreshCheck,
    RemoteState,
    candidate_names,
    compare_preps,
    reading_role,
)
from my_pa.domain.meeting.notebook_notice import Ledger, Notice, NoticeState
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

ET = ZoneInfo("America/New_York")
MINUTE = timedelta(minutes=1)
START = datetime(2027, 1, 11, 9, 0, tzinfo=ET).astimezone(UTC)
OWN = ("owner@example.com",)
PREP = """## Questions to raise
- **Alice Crane:** when does the lift arrive? [cmsg_a1b2c3d4 | email_Crane_Alice_01/08/27]

## Decisions
- Budget is $750k for package A [cmsg_a1b2c3d5 | email_Bode_Evan_01/07/27]
- Bode signs the permit by 01/15/27
"""
NEWER = PREP.replace("$750k", "$870k") + "- Crane owns the site access plan\n"


def proof(
    n: int, version: int, at: datetime, complete: bool = True, prep: str = PREP, **changes: object
) -> RefreshCheck:
    """What a finished refresh leaves behind when it found that `prep` stands."""
    fields: dict[str, object] = {
        "prep_sha256": hashlib.sha256(prep.encode()).hexdigest(),
        "source_cutoff_at": at - 5 * MINUTE,
        "receipt_sha256": "5" * 64,
        **changes,
    }
    return RefreshCheck(mtg(n), version, at, complete, **fields)  # type: ignore[arg-type]


def mtg(n: int) -> str:
    return f"mtg_{n:032d}"


def occurrence(
    n: int = 1,
    start: datetime = START,
    *,
    title: str = "Synthetic scope review",
    prep: str | None = PREP,
    prep_version: int = 1,
    version: int = 1,
    status: MeetingStatus = MeetingStatus.SCHEDULED,
    emails: tuple[str | None, ...] = ("owner@example.com", "other@example.com"),
) -> Occurrence:
    return Occurrence(
        meeting=NotebookMeeting(
            meeting_id=mtg(n),
            title=title,
            start_at=start,
            end_at=start + 30 * MINUTE,
            timezone_name="America/New_York",
        ),
        version=version,
        status=status,
        attendee_emails=emails,
        prep_version=0 if prep is None else prep_version,
        prep_markdown=prep,
        prep_recorded_at=None
        if prep is None
        else START - timedelta(hours=5) + prep_version * 7 * MINUTE,
        prep_run_id=None if prep is None else f"prun_{prep_version:08d}",
    )


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.now.timestamp()


@dataclass
class Store:
    """The ledger and the Meetings in memory, with the same rules as the tables."""

    meetings: dict[str, Occurrence] = field(default_factory=dict)
    preps: dict[tuple[str, int], tuple[str, datetime]] = field(default_factory=dict)
    rows: dict[str, Edition] = field(default_factory=dict)
    older: list[NotebookDeliveryRecord] = field(default_factory=list)
    own: tuple[str, ...] = OWN
    before_send: Callable[[], None] = lambda: None
    held_older: dict[str, tuple[int, tuple[HeldRefresh, ...]]] = field(default_factory=dict)
    outbox: dict[str, Notice] = field(default_factory=dict)

    def put(self, *seen: Occurrence) -> None:
        for each in seen:
            self.meetings[each.meeting_id] = each
            if each.prep_markdown is not None and each.prep_recorded_at is not None:
                key = (each.meeting_id, each.prep_version)
                self.preps[key] = (each.prep_markdown, each.prep_recorded_at)

    def occurrences(
        self, after: datetime, until: datetime, cursor: tuple[datetime, str] | None, limit: int
    ) -> Sequence[Occurrence]:
        rows = sorted(self.meetings.values(), key=lambda s: (s.start_at, s.meeting_id))
        return [
            s
            for s in rows
            if after < s.start_at <= until
            and (cursor is None or (s.start_at, s.meeting_id) > cursor)
        ][:limit]

    def occurrence(self, meeting_id: str) -> Occurrence | None:
        return self.meetings.get(meeting_id)

    def prep(self, meeting_id: str, version: int) -> tuple[str, datetime] | None:
        return self.preps.get((meeting_id, version))

    def own_addresses(self) -> tuple[str, ...]:
        return self.own

    def editions(self, meeting_ids: Sequence[str]) -> Sequence[Edition]:
        rows = [row for row in self.rows.values() if row.meeting_id in meeting_ids]
        return sorted(rows, key=lambda row: (row.created_at, row.edition_id))

    def unsettled(self, since: datetime) -> Sequence[Edition]:
        rows = [r for r in self.rows.values() if r.state.unsettled and r.read_back_since >= since]
        return sorted(rows, key=lambda row: (row.created_at, row.edition_id))

    def older_deliveries(self, meeting_ids: Sequence[str]) -> Sequence[NotebookDeliveryRecord]:
        return [row for row in self.older if row.meeting_id in meeting_ids]

    def path_owner(self, remote_path: str) -> str | None:
        for row in self.rows.values():
            if row.remote_path == remote_path:
                return row.edition_id
        return next((r.meeting_id for r in self.older if r.remote_path == remote_path), None)

    def insert(self, edition: Edition) -> bool:
        if edition.edition_id in self.rows or self.path_owner(edition.remote_path) is not None:
            return False
        self.rows[edition.edition_id] = edition
        return True

    def replace(self, edition: Edition, expected_row_version: int) -> bool:
        if self.rows[edition.edition_id].row_version != expected_row_version:
            return False
        self.rows[edition.edition_id] = edition
        return True

    # ---- what is held, and the outbox

    def older_holds(
        self, meeting_ids: Sequence[str]
    ) -> dict[str, tuple[int, tuple[HeldRefresh, ...]]]:
        return {one: self.held_older[one] for one in meeting_ids if one in self.held_older}

    def hold(
        self, edition: Edition, expected_row_version: int, live: Sequence[Notice],
        new: Collection[str],
    ) -> bool:  # fmt: skip
        if not self.replace(edition, expected_row_version):
            return False
        self._announce(Ledger.EDITIONS, edition.meeting_id, live, new)
        return True

    def hold_older(
        self, edition: Edition, expected_row_version: int,
        older: Sequence[NotebookDeliveryRecord], live: Sequence[Notice], new: Collection[str],
    ) -> bool:  # fmt: skip
        known = self.held_older.get(edition.meeting_id, (0, ()))[0]
        if known != expected_row_version or tuple(
            self.older_deliveries([edition.meeting_id])
        ) != tuple(older):
            return False
        self.held_older[edition.meeting_id] = (edition.row_version, edition.held_refreshes)
        self._announce(Ledger.OLDER, edition.meeting_id, live, new)
        return True

    def _announce(
        self, ledger: Ledger, meeting_id: str, live: Sequence[Notice], new: Collection[str]
    ) -> None:
        says = {notice.notice_id: notice for notice in live}
        for old in list(self.outbox.values()):
            if (old.ledger, old.meeting_id, old.state) != (ledger, meeting_id, NoticeState.PENDING):
                continue
            content = says[old.notice_id].content if old.notice_id in says else old.content
            state = NoticeState.PENDING if old.notice_id in says else NoticeState.WITHDRAWN
            self.outbox[old.notice_id] = replace(
                old, state=state, content=content, row_version=old.row_version + 1
            )
        for name in new:
            known = self.outbox.get(name)
            if known is None or known.state is NoticeState.WITHDRAWN:
                version = 1 if known is None else known.row_version + 1
                self.outbox[name] = replace(says[name], row_version=version)

    def notices(self, meeting_id: str) -> Sequence[Notice]:
        return [one for one in self.outbox.values() if one.meeting_id == meeting_id]

    def begin_send(
        self,
        edition: Edition,
        expected_row_version: int,
        seen: Occurrence,
        older: Sequence[NotebookDeliveryRecord],
    ) -> bool:
        self.before_send()
        if self.meetings.get(edition.meeting_id) != seen:
            return False
        if tuple(self.older_deliveries([edition.meeting_id])) != tuple(older):
            return False
        return self.replace(edition, expected_row_version)


@dataclass
class Document:
    document_id: str
    pdf: bytes
    ink: bool = False
    modified: int = 0


@dataclass
class Provider:
    """A mock cloud. `calls` is every call that could have an effect."""

    clock: Clock
    admitted: bool = True
    docs: dict[str, Document] = field(default_factory=dict)
    #: Other documents by path. They have the name, and are not ours.
    others: dict[str, list[Document]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    seconds: list[float] = field(default_factory=list)
    create_error: Exception | None = None
    #: Whether a create that raises has created the document all the same.
    lands: bool = False
    find_error: str | None = None
    read_error: str | None = None
    before_create: Callable[[], None] = lambda: None
    takes: timedelta = timedelta(0)

    def create(self, folder: str, name: str, pdf: bytes, *, seconds: float) -> None:
        self.calls.append(f"{folder}/{name}")
        self.seconds.append(seconds)
        self.before_create()
        self.clock.now += self.takes
        path = f"{folder}/{name}"
        if path in self.docs:
            raise NotCreatedError("name_taken")
        if self.create_error is None or self.lands:
            self.docs[path] = Document(f"doc-{len(self.calls)}", pdf)
        if self.create_error is not None:
            raise self.create_error

    def find(self, path: str) -> RemoteDocument | None:
        if self.find_error is not None:
            raise NotebookDeliveryError(self.find_error)
        doc = self.docs.get(path)
        return None if doc is None else RemoteDocument(doc.document_id, 0, str(doc.modified))

    def twins(self, path: str) -> int:
        return len(self.others.get(path, ()))

    def content_sha256(self, path: str) -> str:
        if self.read_error is not None:
            raise NotebookDeliveryError(self.read_error)
        return hashlib.sha256(self.docs[path].pdf).hexdigest()


@dataclass
class Nas:
    files: dict[str, bytes] = field(default_factory=dict)
    down: bool = False
    garble: bool = False

    def create(self, path: str, pdf: bytes) -> str:
        if self.down:
            raise OSError
        if path in self.files:
            return "exists"
        self.files[path] = pdf[:-1] if self.garble else pdf
        return "written"

    def read_back(self, path: str) -> tuple[str, str] | None:
        if self.down:
            raise OSError
        data = self.files.get(path)
        return None if data is None else ("v1", hashlib.sha256(data).hexdigest())


class Pdf:
    """Its bytes are a digest of the layout, so equal content is equal bytes."""

    failures: tuple[str, ...] = ()
    after: Callable[[], None] = staticmethod(lambda: None)
    layouts: list[NotebookLayout]

    def __init__(self) -> None:
        self.layouts = []

    def measure(self, text: str, font: Font, size: float) -> float:
        return len(text) * size * 0.5

    def render(
        self, layout: NotebookLayout, *, page_size: tuple[float, float] | None = None
    ) -> bytes:
        self.layouts.append(layout)
        self.after()
        return f"%PDF {hashlib.sha256(repr(layout).encode()).hexdigest()}".encode()

    def check(self, *_: object, **__: object) -> tuple[str, ...]:
        return self.failures


class World:
    def __init__(self, now: datetime = START - 150 * MINUTE, **settings: object) -> None:
        self.clock = Clock(now)
        self.store, self.nas, self.pdf = Store(), Nas(), Pdf()
        self.provider: Provider | None = Provider(self.clock)
        self.settings = EditionSettings(folder="/Synthetic/Notebooks", **settings)  # type: ignore[arg-type]
        self.logged: list[dict[str, object]] = []
        self.restart()

    def restart(self) -> None:
        self.service = MeetingNotebookEditions(
            store=self.store,
            nas=self.nas,
            pdf=self.pdf,
            provider=self.provider,
            settings=self.settings,
            clock=self.clock,
            monotonic=self.clock.monotonic,
            log=lambda fields: self.logged.append(dict(fields)),
        )

    @property
    def cloud(self) -> Provider:
        assert self.provider is not None
        return self.provider

    def tick(self, later: timedelta = timedelta(0)) -> dict[str, int]:
        self.clock.now += later
        return dict(self.service.run().outcomes)

    def edition(self, phase: EditionPhase = EditionPhase.PRIMARY, n: int = 1) -> Edition:
        (row,) = (r for r in self.store.rows.values() if (r.phase, r.meeting_id) == (phase, mtg(n)))
        return row

    def status(self, n: int = 1, check: RefreshCheck | None = None) -> dict[str, object]:
        answer = read_status(self.store, self.settings.policy, mtg(n), self.clock.now, check)
        assert answer is not None
        return answer

    def delivered(self, seen: Occurrence | None = None) -> Edition:
        self.store.put(seen or occurrence())
        assert self.tick() == {"confirmed": 1}
        return self.edition()


# --------------------------------------------------------------- N03: who gets one


@pytest.mark.parametrize(
    ("emails", "own", "sent"),
    [
        (("owner@example.com",), OWN, 0),  # N03a, N03c: only the owner is left
        (("owner@example.com", None), OWN, 1),  # an attendee known by name only
        (("owner@example.com",), (), 1),  # N03b: unknown owner, everyone counts
        ((), OWN, 0),
    ],
)
def test_n03_a_meeting_with_nobody_else_gets_no_notebook(
    emails: tuple[str | None, ...], own: tuple[str, ...], sent: int
) -> None:
    world = World()
    world.store.own = own
    world.store.put(occurrence(emails=emails))
    world.tick()
    assert (len(world.cloud.calls), len(world.store.rows)) == (sent, sent)


@pytest.mark.parametrize(
    "change",
    [
        {"status": MeetingStatus.CANCELLED},
        {"title": "Cancelled: Synthetic scope review"},
        {"title": "[Canceled] Synthetic scope review"},
    ],
)
def test_n03_a_cancelled_meeting_gets_none_and_its_plan_is_dropped(
    change: dict[str, object],
) -> None:
    world = World()
    world.store.put(occurrence(**change))  # type: ignore[arg-type]
    assert world.tick() == {}
    # Planned first (the provider is not proven), cancelled then.
    other = World()
    other.cloud.admitted = False
    other.store.put(occurrence())
    assert other.tick() == {"held": 1}
    other.store.put(occurrence(version=2, **change))  # type: ignore[arg-type]
    assert (other.tick(), other.tick()) == ({"obsolete": 1}, {})
    assert (other.edition().state, other.cloud.calls) == (EditionState.OBSOLETE, [])
    # And wanted again.
    other.cloud.admitted = True
    other.store.put(occurrence(version=3))
    assert other.tick() == {"confirmed": 1}


def test_n03_without_prep_a_plain_notebook_comes_late_and_is_not_called_ready() -> None:
    world = World(START - 170 * MINUTE)
    world.store.put(occurrence(prep=None))
    assert (world.tick(), world.tick(124 * MINUTE)) == ({}, {})
    assert world.tick(MINUTE) == {"confirmed": 1}
    (stages,) = world.status()["editions"]  # type: ignore[misc]
    assert (stages["prep_ready"], world.status()["refresh"]) == (False, "no_prep")
    # The prep that comes after it is a separate update with all of it.
    world.store.put(occurrence())
    assert world.tick(5 * MINUTE) == {"confirmed": 1}
    text = _words(world.pdf.layouts[-1])
    assert "when does the lift arrive?" in text
    assert "made before there was any prep" in text


# ------------------------------------------------------ N04: stale, moved, same name


@pytest.mark.parametrize(
    "newer",
    [
        occurrence(version=2, status=MeetingStatus.CANCELLED),
        occurrence(start=START + 20 * MINUTE, version=2),
        occurrence(title="Another name", version=2),
        occurrence(prep=NEWER, prep_version=2),
        occurrence(emails=("owner@example.com",)),
    ],
    ids=["cancelled", "moved", "retitled", "newer_prep", "nobody_else"],
)
@pytest.mark.parametrize("when", ["render", "send"])
def test_n04_what_changed_since_it_was_read_is_never_sent(when: str, newer: Occurrence) -> None:
    world = World()
    world.store.put(occurrence())
    if when == "render":
        world.pdf.after = lambda: world.store.put(newer)  # type: ignore[method-assign]
    else:
        world.store.before_send = lambda: world.store.put(newer)
    assert world.tick() == {"changed_before_sending": 1}
    assert (world.cloud.calls, world.edition().state) == ([], EditionState.PLANNED)
    world.pdf.after = lambda: None  # type: ignore[method-assign]
    world.store.before_send = lambda: None
    world.tick()
    wanted = newer.status is MeetingStatus.SCHEDULED and len(newer.attendee_emails) > 1
    assert len(world.cloud.calls) == int(wanted)
    if wanted:
        assert world.edition().prep_version == newer.prep_version
        assert world.edition().occurrence_version == newer.version


def test_n04_nothing_is_sent_once_the_meeting_has_started() -> None:
    for late in ("render", "last_check"):
        world = World(START - 2 * MINUTE)
        world.store.put(occurrence())

        def wait(world: World = world) -> None:
            world.clock.now += 3 * MINUTE

        if late == "render":
            world.pdf.after = wait  # type: ignore[method-assign]
        else:
            world.store.before_send = wait
        assert world.tick() == {"missed": 1}
        assert world.cloud.calls == []
        states = [happened.state.value for happened in world.edition().events]
        assert ("sending" in states) == (late == "last_check")
        assert (world.edition().state, world.edition().possible_effect_at) == (
            EditionState.MISSED,
            None,
        )
        assert world.tick() == {}
        assert "missed" in world.status()["alerts"]  # type: ignore[operator]


@pytest.mark.parametrize(
    "newer",
    [occurrence(start=START + 60 * MINUTE, version=2), occurrence(title="New name", version=2)],
)
def test_n04_a_moved_or_retitled_meeting_keeps_its_one_notebook(newer: Occurrence) -> None:
    world = World()
    first = world.delivered()
    world.store.put(newer)
    for _ in range(5):
        world.tick(12 * MINUTE)
    assert (len(world.cloud.calls), len(world.store.rows)) == (1, 1)
    assert world.edition().name == first.name
    assert "sent_before_the_meeting_changed" in world.status()["alerts"]  # type: ignore[operator]


def test_n04_two_meetings_of_one_name_get_two_notebooks(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    world.store.put(occurrence(1), occurrence(2))
    assert world.tick() == {"confirmed": 2}
    paths = {row.remote_path for row in world.store.rows.values()}
    assert (len(paths), set(world.cloud.docs)) == (2, paths)
    # The hour that comes twice when the clocks go back. It is on a Sunday, when nothing is
    # sent; the names must be told apart all the same.
    monkeypatch.setattr(meeting_notebook_editions, "is_weekend", lambda _: False)
    first = datetime(2027, 11, 7, 5, 30, tzinfo=UTC)
    autumn = World(first - 60 * MINUTE)
    autumn.store.put(occurrence(1, first), occurrence(2, first + 60 * MINUTE))
    assert autumn.tick() == {"confirmed": 2}
    names = sorted(row.name for row in autumn.store.rows.values())
    assert all(name.startswith("20271107-0130-Synthetic scope review") for name in names)
    assert len(set(names)) == 2


def test_n04_names_are_told_apart_without_the_nas() -> None:
    world = World()
    world.nas.down = True
    world.store.put(occurrence(1), occurrence(2))
    assert world.tick() == {"confirmed": 2}


def test_n04_a_new_title_frees_a_plan_whose_name_was_taken() -> None:
    world = World()
    path = "/Synthetic/Notebooks/20270111-0900-Synthetic scope review"
    world.cloud.docs[path] = Document("not-ours", b"notes")
    world.store.put(occurrence())
    assert world.tick() == {"held": 1}
    world.store.put(occurrence(title="Another name", version=2))
    assert world.tick() == {"confirmed": 1}
    assert world.edition().name == "20270111-0900-Another name"


def test_n04_an_unknown_document_of_that_name_is_left_alone() -> None:
    world = World()
    path = "/Synthetic/Notebooks/20270111-0900-Synthetic scope review"
    world.cloud.docs[path] = Document("not-ours", b"notes", ink=True)
    world.store.put(occurrence())
    assert (world.tick(), world.tick(20 * MINUTE)) == ({"held": 1}, {})
    assert (world.edition().reason, world.cloud.calls) == ("name_taken", [])
    assert world.cloud.docs[path] == Document("not-ours", b"notes", ink=True)


def test_n04_an_unrelated_nas_file_keeps_its_name() -> None:
    world = World()
    path = "My PA/Notebooks/TBR Meetings/20270111-0900-Synthetic scope review.pdf"
    world.nas.files[path] = b"somebody else's"
    edition = world.delivered()
    assert world.nas.files[path] == b"somebody else's"
    assert (edition.nas_state, edition.nas_path == path) == ("verified", False)
    assert edition.nas_path.endswith(f"{edition.name}.pdf")


def test_n04_a_long_name_is_cut_and_stays_distinct() -> None:
    world = World()
    world.store.put(*(occurrence(n, title="\u00e9t\u00e9 " * 60) for n in (1, 2)))
    assert world.tick() == {"confirmed": 2}
    names = {row.name for row in world.store.rows.values()}
    assert len(names) == 2
    assert all(len(f"{name}.rmdoc".encode()) <= 255 for name in names)


# ------------------------------------------------------- N05: what is known of a copy


def test_n05_a_nas_that_cannot_be_written_is_said_and_copied_later() -> None:
    world = World()
    world.nas.down = True
    edition = world.delivered()
    assert edition.nas_state == "unavailable"
    assert "nas_not_verified" in world.status()["alerts"]  # type: ignore[operator]
    world.nas.down = False
    assert world.tick(16 * MINUTE) == {"looked_again": 1}
    assert (world.edition().nas_state, len(world.cloud.calls)) == ("verified", 1)
    assert "nas_not_verified" not in world.status()["alerts"]  # type: ignore[operator]


def test_n05_a_late_copy_is_the_notebook_that_was_sent_or_none() -> None:
    world = World()
    world.nas.down = True
    world.delivered()
    world.nas.down = False
    world.store.put(occurrence(title="Another name", version=2))
    world.tick(16 * MINUTE)
    assert (world.nas.files, world.edition().nas_state) == ({}, "unavailable")


def test_n05_other_bytes_on_the_nas_are_never_verified() -> None:
    world = World()
    world.nas.garble = True
    edition = world.delivered()
    assert (edition.nas_state, edition.nas_verified_at) == ("mismatch", None)
    (stages,) = world.status()["editions"]  # type: ignore[misc]
    assert stages["nas"]["sha256"] is None


@pytest.mark.parametrize("which", ["find_error", "read_error"])
def test_n05_an_acknowledged_notebook_without_identity_is_uncertain(which: str) -> None:
    world = World()
    world.store.put(occurrence())
    world.cloud.before_create = lambda: setattr(world.cloud, which, "rmapi_error")
    assert world.tick() == {"uncertain": 1}
    edition = world.edition()
    assert (edition.acknowledged_at is not None, edition.confirmed_at) == (True, None)
    (stages,) = world.status()["editions"]  # type: ignore[misc]
    assert (stages["remote"]["confirmed_at"], stages["remote_by_target"]) == (None, None)
    for _ in range(4):
        world.tick(5 * MINUTE)
    assert len(world.cloud.calls) == 1
    setattr(world.cloud, which, None)
    assert world.tick(16 * MINUTE) == {"confirmed": 1}
    assert len(world.cloud.calls) == 1


def test_n05_a_document_that_disappears_is_said_and_not_sent_again() -> None:
    world = World()
    world.delivered()
    world.cloud.docs.clear()
    assert world.tick(16 * MINUTE) == {"looked_again": 1}
    assert (world.edition().remote_state, world.edition().state) == (
        RemoteState.ABSENT,
        EditionState.CONFIRMED,
    )
    assert "remote_absent" in world.status()["alerts"]  # type: ignore[operator]
    world.tick(30 * MINUTE)
    assert len(world.cloud.calls) == 1


def test_n05_no_answer_says_that_a_device_is_ready() -> None:
    world = World()
    world.delivered()
    status = world.status()
    assert status["device"] == "unknown"
    assert [stages["device"] for stages in status["editions"]] == ["unknown"]  # type: ignore[attr-defined]
    assert "ready" not in repr(status).replace("prep_ready", "")


# --------------------------------------------------------------- N06: nothing is lost


@pytest.mark.parametrize("synced", [False, True])
def test_n06_handwriting_survives_a_new_prep(synced: bool) -> None:
    world = World()
    first = world.delivered()
    document = world.cloud.docs[first.remote_path]
    document.ink, document.modified = True, int(synced)
    before = replace(document)
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert world.tick(5 * MINUTE) == {"confirmed": 1}
    assert world.cloud.docs[first.remote_path] == before
    assert len(world.cloud.docs) == 2
    for _ in range(3):
        world.tick(16 * MINUTE)
    state = world.edition().remote_state
    assert state is (RemoteState.CHANGED if synced else RemoteState.PRESENT)
    assert len(world.cloud.calls) == 2


def test_n06_a_name_taken_in_the_last_moment_is_refused_by_the_provider() -> None:
    world = World()
    path = "/Synthetic/Notebooks/20270111-0900-Synthetic scope review"
    other = Document("not-ours", b"notes", ink=True)
    world.cloud.before_create = lambda: world.cloud.docs.setdefault(path, other)  # type: ignore[func-returns-value]
    world.store.put(occurrence())
    assert (world.tick(), world.tick(20 * MINUTE)) == ({"held": 1}, {})
    assert (world.cloud.docs, world.edition().possible_effect_at) == ({path: other}, None)


@pytest.mark.parametrize("provider", ["not_admitted", "none"])
def test_n06_without_an_admitted_provider_nothing_is_called(provider: str) -> None:
    world = World()
    cloud = world.cloud
    if provider == "none":
        world.provider = None
        world.restart()
    else:
        cloud.admitted = False
    world.store.put(occurrence())
    assert (world.tick(), world.tick(20 * MINUTE)) == ({"held": 1}, {})
    assert (cloud.calls, world.edition().possible_effect_at) == ([], None)
    assert "held" in world.status()["alerts"]  # type: ignore[operator]
    cloud.admitted, world.provider = True, cloud
    world.restart()
    assert world.tick() == {"confirmed": 1}


def test_n06_the_provider_interface_can_only_create_and_look() -> None:
    from my_pa.application.meeting_notebook_editions import CreateOnlyProvider

    calls = {name for name in vars(CreateOnlyProvider) if not name.startswith("_")}
    assert calls == {"admitted", "create", "find", "twins", "content_sha256"}


def test_a_duplicate_is_found_and_reported_and_nothing_is_replaced() -> None:
    """The owner's upload rule: ours is confirmed by its id, the other one is left alone."""
    world = World()
    path = "/Synthetic/Notebooks/20270111-0900-Synthetic scope review"
    twin = Document("not-ours", b"notes", ink=True)
    world.cloud.before_create = lambda: world.cloud.others.update({path: [twin]})
    edition = world.delivered()
    assert (edition.remote_path, edition.remote_twins) == (path, 1)
    assert world.status()["alerts"] == ["duplicate_notebook"]
    (stages,) = world.status()["editions"]  # type: ignore[misc]
    assert stages["remote"]["duplicates"] == 1
    assert ("duplicate_notebook", mtg(1)) in world.service.run().alerts
    # A new prep still gets its update, and neither document is touched.
    ours = replace(world.cloud.docs[path])
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert world.tick(5 * MINUTE) == {"confirmed": 1}
    assert (world.cloud.docs[path], world.cloud.others[path]) == (ours, [twin])
    assert world.cloud.calls.count(path) == 1


def test_a_duplicate_that_comes_later_is_reported_until_somebody_removes_it() -> None:
    world = World()
    path = world.delivered().remote_path
    assert world.status()["alerts"] == []
    world.cloud.others[path] = [Document("a", b""), Document("b", b"")]
    world.tick(16 * MINUTE)
    assert (world.edition().remote_twins, world.edition().state) == (2, EditionState.CONFIRMED)
    world.cloud.find_error = "rmapi_error"  # a look that finds nothing out changes nothing
    world.tick(16 * MINUTE)
    assert world.status()["alerts"] == ["duplicate_notebook"]
    world.cloud.find_error = None
    world.cloud.others.clear()
    world.tick(16 * MINUTE)
    assert (world.edition().remote_twins, world.status()["alerts"]) == (0, [])
    assert world.cloud.calls == [path]


@pytest.mark.parametrize("update", ["held", "uncertain"])
def test_a_duplicate_is_looked_for_while_an_update_waits(update: str) -> None:
    world = World()
    path = world.delivered().remote_path
    if update == "held":
        world.pdf.failures = ("synthetic",)
    else:
        world.cloud.create_error = NotebookDeliveryError("timeout")
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert world.tick(MINUTE) == {update: 1}
    world.cloud.others[path] = [Document("a", b"")]
    calls = list(world.cloud.calls)
    world.tick(16 * MINUTE)
    primary = next(e for e in world.store.editions([mtg(1)]) if e.remote_path == path)
    assert (primary.remote_twins, primary.state) == (1, EditionState.CONFIRMED)
    assert "duplicate_notebook" in world.status()["alerts"]  # type: ignore[operator]
    assert world.cloud.calls == calls


def test_several_documents_of_which_none_is_known_as_ours_settle_nothing() -> None:
    world = World()
    world.store.put(occurrence())
    world.cloud.create_error, world.cloud.lands = NotebookDeliveryError("rmapi_error"), True
    world.cloud.read_error = "ambiguous_name"
    path = "/Synthetic/Notebooks/20270111-0900-Synthetic scope review"
    world.cloud.before_create = lambda: world.cloud.others.update({path: [Document("a", b"")]})
    world.tick()
    world.tick(16 * MINUTE)
    edition = world.edition()
    assert (edition.state, edition.remote_state) == (EditionState.UNCERTAIN, RemoteState.OTHER)
    assert {"delivery_uncertain", "duplicate_notebook"} <= set(world.status()["alerts"])  # type: ignore[call-overload]
    assert world.cloud.calls == [path]


# ------------------------------------------------------------------ N07: the update


def _words(layout: NotebookLayout, kind: str = "detail") -> str:
    text = " ".join(
        op.text
        for page in layout.pages
        if page.kind == kind
        for op in page.operations
        if isinstance(op, Text)
    )
    return " ".join(text.split())


def test_n07_a_material_change_is_one_separate_update() -> None:
    world = World()
    first = world.delivered()
    pdf = world.cloud.docs[first.remote_path].pdf
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert world.tick(30 * MINUTE) == {"confirmed": 1}
    update = world.edition(EditionPhase.UPDATE)
    assert update.name == f"{first.name} \u2013 Prep Update 01-11 0414"
    assert (update.parent_id, update.prep_version) == (first.edition_id, 2)
    assert (reading_role(world.edition()), reading_role(update)) == ("primary", "addendum_ink_only")
    text = _words(world.pdf.layouts[-1])
    for part in (
        "Now: Budget is $870k for package A [Email from Evan on 01/07/2027 with subject Bode]",
        "Was: Budget is $750k for package A [Email from Evan on 01/07/2027 with subject Bode]",
        "Crane owns the site access plan",
        "Synthetic scope review",
        first.name,
    ):
        assert part in text, part
    assert "lift arrive" not in text  # unchanged
    assert "cmsg_" not in text
    assert world.cloud.docs[first.remote_path].pdf == pdf
    for _ in range(3):
        world.restart()
        assert "confirmed" not in world.tick(5 * MINUTE)
    assert len(world.cloud.calls) == 2


@pytest.mark.parametrize(
    "same",
    [
        PREP.replace("email_Bode_Evan_01/07/27", "email_Bode_Evan_01/09/27"),
        PREP.replace("cmsg_a1b2c3d5", "cmsg_ffffffff"),
        PREP.replace("[cmsg_a1b2c3d5 | email_Bode_Evan_01/07/27]", ""),
        PREP.replace("- Budget", "-   **Budget**"),
        "\n".join(reversed(PREP.split("\n\n"))),
        PREP + "\n## Sources\n- Weekly minutes [cmsg_a1b2c3d9 | email_New_Source_01/10/27]\n",
    ],
    ids=["label", "id", "removed", "spacing", "order", "sources"],
)
def test_n07_a_change_of_form_only_makes_no_update(same: str) -> None:
    assert not compare_preps(PREP, same).material
    world = World()
    world.delivered()
    world.store.put(occurrence(prep=same, prep_version=2))
    assert world.tick(5 * MINUTE) == {}
    assert len(world.store.rows) == 1


def test_n07_a_second_update_is_compared_with_the_first() -> None:
    world = World()
    world.delivered()
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    world.tick(5 * MINUTE)
    world.store.put(occurrence(prep=NEWER.replace("01/15/27", "01/22/27"), prep_version=3))
    assert world.tick(5 * MINUTE) == {"confirmed": 1}
    updates = [r for r in world.store.rows.values() if r.phase is EditionPhase.UPDATE]
    assert updates[1].parent_id == updates[0].edition_id
    text = _words(world.pdf.layouts[-1])
    assert "01/22/27" in text
    assert "870k" not in text
    # Back to the first wording: a change again for whoever has read the second.
    world.store.put(occurrence(prep=PREP, prep_version=4))
    assert world.tick(5 * MINUTE) == {"confirmed": 1}


@pytest.mark.parametrize("lands", [True, False])
@pytest.mark.parametrize("crash", [True, False])
def test_n07_an_ambiguous_send_is_never_repeated(lands: bool, crash: bool) -> None:
    world = World()
    world.cloud.lands = lands
    world.cloud.create_error = (
        KeyboardInterrupt() if crash else NotebookDeliveryError("rmapi_error")
    )
    world.store.put(occurrence())
    if crash:
        with pytest.raises(KeyboardInterrupt):
            world.tick()
        assert world.edition().state is EditionState.SENDING
    else:
        world.tick()
        assert world.edition().state is EditionState.UNCERTAIN
    world.cloud.create_error = None
    world.restart()
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    for _ in range(12):
        world.tick(5 * MINUTE)
    assert world.edition().prep_version == 1
    if lands:  # read back, and only then the update
        assert world.edition().state is EditionState.CONFIRMED
        assert len(world.cloud.calls) == 2
    else:
        assert world.edition().state is EditionState.UNCERTAIN
        assert (len(world.cloud.calls), len(world.store.rows)) == (1, 1)
        assert "delivery_uncertain" in world.status()["alerts"]  # type: ignore[operator]


def test_n07_an_unexpected_failure_of_the_provider_is_an_ambiguous_send() -> None:
    world = World()
    world.cloud.create_error, world.cloud.lands = RuntimeError(), True
    world.store.put(occurrence())
    assert world.tick() == {"uncertain": 1}
    assert world.tick(MINUTE) == {"confirmed": 1}
    assert len(world.cloud.calls) == 1


def test_n07_a_send_that_another_process_has_begun_is_left_to_it() -> None:
    world = World()
    world.cloud.create_error, world.cloud.lands = KeyboardInterrupt(), True
    world.store.put(occurrence())
    with pytest.raises(KeyboardInterrupt):
        world.tick()
    assert world.tick(5 * MINUTE) == {}
    assert world.tick(10 * MINUTE) == {"confirmed": 1}


def test_n07_another_document_at_the_path_settles_nothing() -> None:
    world = World()
    world.cloud.create_error = NotebookDeliveryError("rmapi_error")
    world.store.put(occurrence())
    world.tick()
    world.cloud.docs[world.edition().remote_path] = Document("not-ours", b"notes")
    world.tick(5 * MINUTE)
    assert (world.edition().state, world.edition().remote_state) == (
        EditionState.UNCERTAIN,
        RemoteState.OTHER,
    )


@pytest.mark.parametrize(
    ("complete", "version", "at", "answer"),
    [
        (True, 1, 60, "no_change_verified"),
        (False, 1, 60, "not_verified"),
        (True, 2, 60, "not_verified"),
        (True, 1, -60, "not_verified"),
        (None, 1, 60, "not_checked"),
    ],
)
def test_n07_no_change_is_a_finding_only_when_everything_was_checked(
    complete: bool | None, version: int, at: int, answer: str
) -> None:
    world = World()
    edition = world.delivered()
    assert edition.confirmed_at is not None
    check = (
        None
        if complete is None
        else proof(1, version, edition.confirmed_at + at * MINUTE, complete)
    )
    world.clock.now = edition.confirmed_at + 60 * MINUTE
    assert world.status(check=check)["refresh"] == answer
    assert len(world.store.rows) == 1


@pytest.mark.parametrize(
    ("changes", "answer"),
    [
        ({}, "no_change_verified"),
        ({"prep_sha256": "0" * 64}, "not_verified"),
        ({"prep_sha256": None}, "not_verified"),
        ({"receipt_sha256": None}, "not_verified"),
        ({"source_cutoff_at": None}, "not_verified"),
        ({"source_cutoff_at": START}, "not_verified"),
        ({"checked_at": START}, "not_verified"),
        ({"sources_changed": True}, "source_change_not_delivered"),
    ],
)
def test_no_change_is_said_of_one_text_up_to_a_known_cutoff_and_with_a_receipt(
    changes: dict[str, object], answer: str
) -> None:
    world = World()
    edition = world.delivered()
    assert edition.confirmed_at is not None
    world.clock.now = edition.confirmed_at + 10 * MINUTE
    check = replace(proof(1, 1, edition.confirmed_at + 5 * MINUTE), **changes)  # type: ignore[arg-type]
    assert world.status(check=check)["refresh"] == answer


def test_a_prep_that_no_job_wrote_is_held_back_until_one_did() -> None:
    world = World()
    world.store.put(occurrence())
    said: list[str | None] = ["prep_not_verified"]
    world.service._admit = lambda seen: said[0]
    tick = world.service.run()
    assert ("prep_not_admitted", mtg(1)) in tick.alerts
    assert (tick.queue, world.store.rows, world.cloud.docs) == (0, {}, {})
    said[0] = None
    world.tick()
    assert world.edition().state is EditionState.CONFIRMED


def test_a_prep_that_is_no_longer_admitted_just_before_the_sending_is_not_sent() -> None:
    world = World()
    world.store.put(occurrence())
    answers = iter([None, "prep_not_verified"])
    world.service._admit = lambda seen: next(answers)
    world.tick()
    assert (world.edition().state, world.cloud.docs) == (EditionState.PLANNED, {})


def test_n07_a_late_change_is_sent_and_marked_late() -> None:
    world = World(START - 60 * MINUTE)
    world.delivered()
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    world.clock.now = START - 20 * MINUTE
    assert world.status()["refresh"] == "material_change_not_delivered"
    assert "update_target_passed" in world.status()["alerts"]  # type: ignore[operator]
    world.tick()
    first, second = world.status()["editions"]  # type: ignore[misc]
    assert (first["remote_by_target"], second["remote_by_target"]) == (False, False)
    world.store.put(occurrence(prep=PREP, prep_version=3))
    world.clock.now = START
    assert (world.tick(), len(world.cloud.calls)) == ({}, 2)


# --------------------------------------------------------- N08: the queue and failures


def test_n08_settled_meetings_take_no_place_in_the_queue() -> None:
    world = World()
    for n in range(1, 61):
        world.store.put(occurrence(n, START - 60 * MINUTE + n * timedelta(seconds=1)))
    while world.tick(MINUTE).get("confirmed"):
        pass
    world.store.put(occurrence(99, START, prep=PREP))
    tick = world.service.run()
    assert (tick.read, tick.complete, tick.outcomes["confirmed"]) == (61, True, 1)


def test_n08_the_earliest_deadline_comes_first_and_the_rest_is_counted() -> None:
    world = World(START - 100 * MINUTE)
    world.cloud.takes = timedelta(seconds=40)
    order = [4, 2, 6, 1, 5, 3]
    for place, n in enumerate(order):
        world.store.put(occurrence(n, START + place * 5 * MINUTE))
    tick = world.service.run()
    assert (tick.queue, tick.left, tick.outcomes) == (6, 3, {"confirmed": 3})
    world.service.run()
    sent = sorted(world.store.rows.values(), key=lambda row: str(row.possible_effect_at))
    assert [row.meeting_id for row in sent] == [mtg(n) for n in order]


@pytest.mark.parametrize("code", ["timeout", "rate_limited", "unreachable"])
def test_n08_a_silent_provider_pauses_everything(code: str) -> None:
    world = World()
    world.store.put(*(occurrence(n, START + n * MINUTE) for n in range(1, 5)))
    world.cloud.create_error = NotebookDeliveryError(code)
    tick = world.service.run()
    assert (dict(tick.outcomes), tick.left) == ({"uncertain": 1}, 3)
    assert ("provider_paused", "") in tick.alerts
    world.cloud.create_error = None
    assert world.tick(4 * MINUTE) == {}
    assert world.tick(2 * MINUTE) == {"confirmed": 3, "uncertain": 1}
    assert len(world.cloud.calls) == 4


def test_n08_a_refusal_that_sent_nothing_is_tried_again_with_growing_waits() -> None:
    world = World(START - 30 * MINUTE)
    world.cloud.create_error = NotCreatedError("auth_refused")
    world.store.put(occurrence())
    at = []
    for _ in range(40):
        before = len(world.cloud.calls)
        world.tick(MINUTE)
        if len(world.cloud.calls) > before:
            at.append(int((START - world.clock.now) / MINUTE))
    assert at == [29, 28, 26, 22, 14]
    assert world.edition().state is EditionState.MISSED


def test_n08_a_deadline_is_announced_before_and_after_it_passes() -> None:
    world = World()
    world.cloud.admitted = False
    world.store.put(occurrence())
    seen = {}
    for left in (141, 140, 120, 1, 0):
        world.clock.now = START - left * MINUTE
        alerts = world.status()["alerts"]
        assert isinstance(alerts, list)
        seen[left] = [word for word in alerts if word != "held"]
    assert seen == {
        141: [],
        140: ["at_risk"],
        120: ["target_passed"],
        1: ["target_passed"],
        0: ["missed"],
    }


def test_n08_a_create_may_not_last_past_the_start_and_is_timed() -> None:
    world = World(START - MINUTE / 2)
    world.cloud.takes = timedelta(seconds=7)
    world.store.put(occurrence())
    tick = world.service.run()
    assert world.cloud.seconds == [30.0]
    assert tick.seconds["create"] == 7.0
    assert {"read", "render", "provider_check", "nas", "read_back"} <= set(tick.seconds)


def test_n08_one_broken_meeting_does_not_stop_the_others() -> None:
    world = World()
    world.store.put(occurrence(1), occurrence(2, START + MINUTE))
    broken = iter([True])

    def fail_once() -> None:
        if next(broken, False):
            raise RuntimeError

    world.pdf.after = fail_once  # type: ignore[method-assign]
    assert world.tick() == {"failed": 1, "confirmed": 1}


# ------------------------------------------------------- the older step's notebooks


def _older(status: NotebookDeliveryStatus, reason: str | None = None) -> NotebookDeliveryRecord:
    at = START - 100 * MINUTE
    return NotebookDeliveryRecord(
        meeting_id=mtg(1),
        prep_version_number=1,
        kind=NotebookDeliveryKind.STANDUP_COMBINED,
        status=status,
        reason_code=reason,
        pdf_sha256="0" * 64,
        page_count=4,
        remote_path="/Old/20270111-tbr-standup",
        attempts=1,
        next_attempt_at=None,
        delivered_at=at if status is NotebookDeliveryStatus.DELIVERED else None,
        created_at=at,
        updated_at=at + MINUTE,
    )


STANDUP = "mser_syntheticstandup"


@pytest.mark.parametrize(
    "later",
    [
        {"prep": NEWER, "prep_version": 2},
        {"prep": NEWER, "prep_version": 2, "title": "Another title", "version": 2},
        {"start": START + 60 * MINUTE, "version": 2},
    ],
    ids=["new_prep", "new_title", "moved"],
)
@pytest.mark.parametrize("state", ["sent", "in_doubt", "older"])
def test_a_standup_gets_one_notebook_and_never_a_second(
    later: dict[str, object], state: str
) -> None:
    def seen(series: str, **change: object) -> Occurrence:
        return replace(occurrence(**change), meeting_series_id=series)  # type: ignore[arg-type]

    found = {}
    for series in (STANDUP, "mser_syntheticother01"):
        world = World(START - 90 * MINUTE, one_notebook_series=STANDUP)
        world.store.put(seen(series))
        if state == "older":
            world.store.older.append(_older(NotebookDeliveryStatus.DELIVERED))
        elif state == "in_doubt":
            world.cloud.create_error = NotebookDeliveryError("timeout")
        world.tick()
        if state == "in_doubt":
            world.cloud.find_error = "timeout"
        first = len(world.cloud.calls)
        assert first == (0 if state == "older" else 1)
        world.store.put(seen(series, **later))
        for _ in range(4):
            world.tick(5 * MINUTE)
        found[series] = len(world.cloud.calls) - first
        world.clock.now = START - 20 * MINUTE
        said = {word for word, _ in world.service.run().alerts}
        # No update is late where there is none.
        assert series != STANDUP or "update_target_passed" not in said
    assert found[STANDUP] == 0
    if state != "in_doubt" and later.get("prep"):
        assert found["mser_syntheticother01"] == 1  # so the rule is what stops it


def test_an_older_notebook_stays_the_primary() -> None:
    world = World(START - 90 * MINUTE)
    world.store.older.append(_older(NotebookDeliveryStatus.DELIVERED))
    world.store.put(occurrence())
    assert (world.tick(), world.cloud.calls) == ({}, [])
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert world.tick(MINUTE) == {"confirmed": 1}
    assert world.edition(EditionPhase.UPDATE).parent_id == "legacy"
    assert "20270111-tbr-standup" in _words(world.pdf.layouts[-1])
    states = [stages["state"] for stages in world.status()["editions"]]  # type: ignore[attr-defined]
    assert states == ["legacy", "confirmed"]


def test_an_older_notebook_that_may_exist_holds_the_meeting() -> None:
    world = World(START - 90 * MINUTE)
    world.store.older.append(_older(NotebookDeliveryStatus.FAILED, "timeout"))
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert (world.tick(), world.cloud.calls, world.store.rows) == ({}, [], {})
    assert "delivery_uncertain" in world.status()["alerts"]  # type: ignore[operator]


# --------------------------------------------------------------- the rest of the rules


def test_a_failed_check_is_held_and_not_built_again() -> None:
    world = World()
    world.pdf.failures = ("fonts",)
    world.store.put(occurrence())
    assert (world.tick(), world.tick(5 * MINUTE)) == ({"held": 1}, {})
    assert (world.edition().reason, len(world.pdf.layouts)) == ("check_failed", 1)


def test_an_update_dropped_before_it_was_sent_can_be_wanted_again() -> None:
    world = World()
    world.delivered()
    world.cloud.admitted = False
    third = NEWER.replace("01/15/27", "01/22/27")
    for number, prep in enumerate((NEWER, third, NEWER), start=2):
        world.store.put(occurrence(prep=prep, prep_version=number))
        assert world.tick(MINUTE) == {"held": 1}
    states = sorted(r.state.value for r in world.store.rows.values())
    assert states == ["confirmed", "held", "obsolete"]
    world.cloud.admitted = True
    assert world.tick(MINUTE) == {"confirmed": 1}
    assert len(world.cloud.calls) == 2


def test_no_log_line_or_status_holds_a_title_a_name_or_prep_text() -> None:
    world = World()
    world.delivered()
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    world.tick(MINUTE)
    said = repr((world.logged, world.status(), world.edition()))
    for private in ("Synthetic scope", "Crane", "750k", "example.com"):
        assert private not in said


def test_reading_the_status_changes_nothing() -> None:
    world = World()
    world.delivered()
    rows, calls = dict(world.store.rows), list(world.cloud.calls)
    world.status()
    assert (world.store.rows, world.cloud.calls) == (rows, calls)
    assert read_status(world.store, EditionPolicy(), mtg(9), START) is None


def test_the_nas_adapter_creates_and_never_replaces(tmp_path: Path) -> None:
    store = FilesystemFileWorkspaceStore(tmp_path, disk_reserve_bytes=0)
    copies = WorkspaceCopies(store, lambda write: write())
    path = "My PA/Notebooks/TBR Meetings/a.pdf"
    assert copies.read_back(path) is None
    assert copies.create(path, b"one") == "written"
    assert copies.create(path, b"two") == "exists"
    found = copies.read_back(path)
    assert found is not None
    assert found[1] == hashlib.sha256(b"one").hexdigest()


# ----------------------------------------------------------------------- comparing


def test_items_are_paired_with_the_most_alike_one_of_their_section() -> None:
    old = "## A\n- Pay $100k to Alpha\n- Pay $200k to Beta\n\n## B\n- Gone\n"
    new = "## A\n- Pay $250k to Beta\n- Pay $100k to Alpha\n- Call Dana\n"
    changes = compare_preps(old, new)
    shown = [
        (
            (c.new or c.old).section,  # type: ignore[union-attr]
            c.old and c.old.wording,
            c.new and c.new.wording,
        )
        for c in changes.items
    ]
    assert shown == [
        ("A", "Pay $200k to Beta", "Pay $250k to Beta"),
        ("A", None, "Call Dana"),
        ("B", "Gone", None),
    ]


def test_items_that_are_not_alike_or_not_of_one_section_are_not_paired() -> None:
    changes = compare_preps(
        "## A\n- Order the hoist\n\n## B\n- Pay $100k to Alpha\n",
        "## A\n- Pay $300k to Alpha\n\n## B\n- Who signs?\n",
    )
    assert [(c.old is None, c.new is None) for c in changes.items] == [
        (True, False),
        (True, False),
        (False, True),
        (False, True),
    ]


def test_a_repeated_item_counts_as_often_as_it_is_written() -> None:
    assert compare_preps("## A\n- x one\n- x one\n", "## A\n- x one\n").material
    assert not compare_preps("## A\n- x one\n", "## A\n- x one\n").only_form


# ---------------------------------------------------- findings of the independent review


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        (
            "## Approved\n- Order 7 for $90k\n",
            "## Rejected\n- Order 7 for $90k\n",
            ["Rejected \u2022 Now: Order 7 for $90k", "Was: Approved \u203a Order 7 for $90k"],
        ),
        (
            "## Decided\n- B goes to Bode\n- x\n\n## Open\n- y\n",
            "## Decided\n- x\n\n## Open\n- y\n- B goes to Bode\n",
            ["Open \u2022 Now: B goes to Bode", "Was: Decided \u203a B goes to Bode"],
        ),
        (
            "## Bids\n### Crane\n- $50k\n### Bode\n- $60k\n",
            "## Bids\n### Crane\n- $60k\n### Bode\n- $50k\n",
            ["Now: Crane \u203a $60k", "Was: Crane \u203a $50k", "Now: Bode \u203a $50k"],
        ),
        (
            "## A\n- Alpha\n  - due 01/10/27\n- Beta\n",
            "## A\n- Alpha\n- Beta\n  - due 01/10/27\n",
            ["Now: Beta \u203a due 01/10/27", "Was: Alpha \u203a due 01/10/27"],
        ),
        (
            "## A\n- Alpha\n  - due 01/11/27\n- Beta\n  - due 01/11/27\n",
            "## A\n- Alpha\n  - due 01/11/27\n- Beta\n  - due 01/12/27\n",
            ["Now: Beta \u203a due 01/12/27", "Was: Beta \u203a due 01/11/27"],
        ),
        ("## A\n- 102 m\n", "## A\n- 10\u00b2 m\n", ["Was: 102 m"]),
        (
            "## A\n1. Alpha\n- due 01/11/27\n2. Beta\n- due 01/12/27\n",
            "## A\n1. Alpha\n- due 01/12/27\n2. Beta\n- due 01/11/27\n",
            ["Now: Alpha \u203a due 01/12/27", "Now: Beta \u203a due 01/11/27"],
        ),
        (
            "## A\nApproved:\n- CO 7\nRejected:\n- CO 8\n",
            "## A\nApproved:\n- CO 8\nRejected:\n- CO 7\n",
            ["Now: Approved: \u203a CO 8", "Was: Approved: \u203a CO 7"],
        ),
        (
            "## A\n**Crane**\n$50k offered\n**Bode**\n$60k offered\n",
            "## A\n**Crane**\n$60k offered\n**Bode**\n$50k offered\n",
            ["Now: Crane \u203a $60k offered", "Was: Crane \u203a $50k offered"],
        ),
        (
            "## A\nCrane\n- $50k\nBode\n- $60k\n",
            "## A\nCrane\n- $60k\nBode\n- $50k\n",
            ["Now: Crane \u203a $60k"],
        ),
        (
            "## A\n- Crane\n  1. $50k\n- Bode\n  1. $60k\n",
            "## A\n- Crane\n  1. $60k\n- Bode\n  1. $50k\n",
            ["Now: Crane \u203a", "$60k"],
        ),
        (
            "## A\n- Crane\nby 01/11/27\n- Bode\nby 01/12/27\n",
            "## A\n- Crane\nby 01/12/27\n- Bode\nby 01/11/27\n",
            ["Now: by 01/12/27", "Was: by 01/11/27"],
        ),
        (
            "## A\n### Crane\n#### Price\n- $50k\n### Bode\n#### Price\n- $60k\n",
            "## A\n### Crane\n#### Price\n- $60k\n### Bode\n#### Price\n- $50k\n",
            ["Now: Crane \u203a Price \u203a $60k", "Was: Crane \u203a Price \u203a $50k"],
        ),
        (
            "## A\n### Bids\n#### Crane\n- $50k\n### Awards\n#### Crane\n- $60k\n",
            "## A\n### Bids\n#### Crane\n- $60k\n### Awards\n#### Crane\n- $50k\n",
            ["Now: Bids \u203a Crane \u203a $60k"],
        ),
        (
            "## A\n- x\n# Crane\n## Price\n- $50k\n# Bode\n## Price\n- $60k\n",
            "## A\n- x\n# Crane\n## Price\n- $60k\n# Bode\n## Price\n- $50k\n",
            ["Now: Crane \u203a $60k", "Now: Bode \u203a $50k"],
        ),
    ],
    ids=[
        "heading",
        "moved",
        "swapped",
        "parent",
        "nested",
        "digits",
        "numbered",
        "lead-in",
        "bold",
        "bare",
        "numbered-below",
        "continued",
        "deep",
        "deep-outer",
        "top",
    ],
)
def test_m1_m6_what_an_item_stands_under_is_part_of_what_it_says(
    old: str, new: str, said: list[str]
) -> None:
    world = World()
    world.delivered(occurrence(prep=old))
    world.store.put(occurrence(prep=new, prep_version=2))
    assert world.tick(MINUTE) == {"confirmed": 1}
    text = _words(world.pdf.layouts[-1])
    for part in said:
        assert part in text, text


def test_a_changed_parent_does_not_repeat_the_lines_below_it() -> None:
    changes = compare_preps(
        "## A\n- Alpha costs $50k\n  - due 01/10/27\n  - signed by Crane\n",
        "## A\n- Alpha costs $60k\n  - due 01/10/27\n  - signed by Bode\n",
    )
    assert [(c.old and c.old.wording, c.new and c.new.wording) for c in changes.items] == [
        ("Alpha costs $50k", "Alpha costs $60k"),
        ("signed by Crane", "signed by Bode"),
    ]


def test_m2_documents_that_cannot_be_read_never_hold_up_a_new_notebook() -> None:
    world = World(START - 60 * MINUTE)
    world.cloud.read_error = "timeout"
    for n in range(1, 7):
        world.store.put(occurrence(n, START + n * MINUTE))
        world.tick(6 * MINUTE)
    assert len(world.cloud.calls) == 6
    world.store.put(occurrence(9, START + 150 * MINUTE))
    for _ in range(6):
        world.tick(MINUTE)
    assert len(world.cloud.calls) == 7


@pytest.mark.parametrize("end", ["started", "cancelled"])
def test_n1_a_notebook_in_doubt_is_read_back_after_its_meeting(end: str) -> None:
    world = World(START - 3 * MINUTE)
    world.cloud.create_error, world.cloud.lands = NotebookDeliveryError("rmapi_error"), True
    world.store.put(occurrence())
    world.tick()
    world.cloud.read_error = "rmapi_error"
    world.tick(MINUTE)
    if end == "started":
        world.clock.now = START + 30 * MINUTE
    else:
        world.store.put(occurrence(version=2, status=MeetingStatus.CANCELLED))
        world.clock.now += MINUTE
    assert ("delivery_uncertain", mtg(1)) in world.service.run().alerts
    world.cloud.read_error = None
    assert world.tick(20 * MINUTE) == {"confirmed": 1}
    assert reading_role(world.edition()) == "primary"
    assert len(world.cloud.calls) == 1


def test_n2_an_older_notebook_that_appears_meanwhile_stops_the_send() -> None:
    world = World(START - 90 * MINUTE)
    world.store.put(occurrence())
    world.store.before_send = lambda: world.store.older.append(
        _older(NotebookDeliveryStatus.DELIVERED)
    )
    assert world.tick() == {"changed_before_sending": 1}
    world.store.before_send = lambda: None
    assert (world.tick(), world.tick(), world.cloud.calls) == ({"obsolete": 1}, {}, [])


def test_n3_a_tick_and_the_status_say_the_same() -> None:
    world = World(START - 60 * MINUTE)
    world.delivered()
    world.cloud.create_error = NotCreatedError("auth_refused")
    world.store.put(occurrence(prep=NEWER, prep_version=2), occurrence(2, emails=OWN))
    world.clock.now = START - 40 * MINUTE
    for later in (0, 1, 1, 2, 30, 7):
        world.clock.now += later * MINUTE
        alerts = {word for word, meeting_id in world.service.run().alerts if meeting_id == mtg(1)}
        assert alerts == set(world.status()["alerts"])  # type: ignore[call-overload]
        assert "update_target_passed" in alerts
        assert world.status(2)["alerts"] == []
    # A Meeting that never got one: said once more after its start.
    world.cloud.admitted = False
    world.store.put(occurrence(3, world.clock.now + MINUTE))
    world.tick()
    world.clock.now += 2 * MINUTE
    assert ("missed", mtg(3)) in world.service.run().alerts


def test_n4_many_updates_in_one_minute_all_have_a_name() -> None:
    world = World()
    world.delivered()
    for number in range(2, 8):
        newer = occurrence(prep=PREP + f"- Item {number} is new\n", prep_version=number)
        world.store.put(replace(newer, prep_recorded_at=START - timedelta(hours=4)))
        assert world.tick(MINUTE) == {"confirmed": 1}
    assert len(world.cloud.docs) == 7


def test_n5_no_change_is_not_verified_for_a_notebook_that_is_gone_or_older() -> None:
    world = World()
    world.delivered()
    world.cloud.docs.clear()
    world.tick(16 * MINUTE)
    check = proof(1, 1, world.clock.now)
    assert world.status(check=check)["refresh"] == "delivered_notebook_not_there"
    older = World(START - 90 * MINUTE)
    older.store.older.append(_older(NotebookDeliveryStatus.DELIVERED))
    older.store.put(occurrence())
    check = proof(1, 1, older.clock.now)
    assert older.status(check=check)["refresh"] == "not_verified"


def test_n7_the_late_copy_is_made_after_a_new_prep_too() -> None:
    world = World()
    world.nas.down = True
    world.delivered()
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    world.tick(MINUTE)
    world.nas.down = False
    for _ in range(3):
        world.tick(16 * MINUTE)
    assert [row.nas_state for row in world.store.rows.values()] == ["verified", "verified"]


def test_a_held_update_is_dropped_when_the_prep_goes_back() -> None:
    world = World()
    world.delivered()
    world.cloud.admitted = False
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert world.tick(MINUTE) == {"held": 1}
    world.store.put(occurrence(prep=PREP, prep_version=3))
    assert world.tick(MINUTE) == {"obsolete": 1}
    assert world.status()["alerts"] == []


def test_a_meeting_that_keeps_failing_waits_longer_each_time() -> None:
    world = World(START - 60 * MINUTE)

    def fail() -> None:
        raise RuntimeError

    world.pdf.after = fail  # type: ignore[method-assign]
    world.store.put(occurrence())
    for _ in range(30):
        world.tick(MINUTE)
    assert len(world.pdf.layouts) == 5
    assert ("failing", mtg(1)) in world.service.run().alerts


def test_another_document_with_the_same_content_is_not_ours() -> None:
    world = World()
    edition = world.delivered()
    world.cloud.docs[edition.remote_path].document_id = "another"
    world.tick(16 * MINUTE)
    assert world.edition().remote_state is RemoteState.OTHER


def test_an_edition_has_three_names_to_choose_from() -> None:
    seen = occurrence()
    names = candidate_names(
        seen.meeting, EditionPhase.PRIMARY, None, "ned_" + "0123456789abcdef" * 2
    )
    assert [name.removeprefix("20270111-0900-Synthetic scope review") for name in names] == [
        "",
        " (0123)",
        " (0123456789abcdef)",
    ]


@pytest.mark.parametrize(
    "new",
    [
        "## **Decisions**\n1. Alpha\n2. Beta\n",
        "##  Decisions\n1. Alpha\n2. Beta\n",
        "## Decisions\n1. Beta\n2. Alpha\n",
        "## Decisions\n(1) Alpha\n\n(2) Beta\n",
    ],
)
def test_a_heading_or_number_in_another_form_is_no_change(new: str) -> None:
    changes = compare_preps("## Decisions\n1. Alpha\n2. Beta\n", new)
    assert (changes.items, changes.only_form) == ((), True)


def test_an_empty_section_that_is_filled_is_not_gone() -> None:
    (change,) = compare_preps("## Risks\n", "## Risks\n- hoist late\n").items
    assert (change.old, change.new and change.new.wording) == (None, "hoist late")
    (change,) = compare_preps("## Risks\n- hoist late\n", "## Risks\n").items
    assert (change.old and change.old.wording, change.new) == ("hoist late", None)
    assert compare_preps("## Risks\n", "## Dates\n").material


def test_a_prep_is_compared_once_and_a_very_large_one_in_seconds() -> None:
    words = [f"w{n}" for n in range(40)]
    rows = [" ".join(words[(n * k) % 40] for k in range(3, 18)) + f" item {n}" for n in range(300)]
    old, new = ("\n- ".join(["## A", *(f"{row} {end}" for row in rows)]) for end in ("a", "b"))
    began = time.process_time()
    changes = compare_preps(old, new)
    assert time.process_time() - began < 5
    assert len(changes.items) == 300
    for change in changes.items:
        assert change.old and change.new and change.old.wording[:-1] == change.new.wording[:-1]
    world = World()
    world.delivered()
    world.store.put(occurrence(prep=PREP.replace("\n", "\n\n"), prep_version=2))
    asked: list[int] = []
    prep = world.store.prep
    world.store.prep = lambda m, v: (asked.append(v), prep(m, v))[1]  # type: ignore[method-assign]
    for _ in range(4):
        world.tick(MINUTE)
    assert asked == [1]


def test_an_older_row_between_two_reads_of_one_tick_stops_the_send() -> None:
    world = World(START - 90 * MINUTE)
    world.store.put(occurrence())
    editions = world.store.editions

    def later(ids: Sequence[str]) -> Sequence[Edition]:
        world.store.older = [_older(NotebookDeliveryStatus.DELIVERED)]
        return editions(ids)

    world.store.editions = later  # type: ignore[method-assign]
    assert world.tick() == {"changed_before_sending": 1}
    assert world.cloud.calls == []


def test_a_plan_older_than_a_week_is_read_back_after_it_was_sent() -> None:
    world = World(START - 60 * MINUTE)
    world.cloud.admitted = False
    world.store.put(occurrence())
    world.tick()
    start = START + timedelta(days=9)
    world.store.put(occurrence(start=start, version=2))
    world.clock.now = start - 60 * MINUTE
    world.cloud.admitted = True
    world.cloud.create_error, world.cloud.lands = NotebookDeliveryError("rmapi_error"), True
    world.cloud.read_error = "rmapi_error"
    world.tick()
    assert len(world.cloud.calls) == 1
    world.cloud.read_error = None
    assert world.tick(80 * MINUTE) == {"confirmed": 1}  # the Meeting has started


def test_a_doubtful_notebook_of_a_postponed_meeting_is_read_back() -> None:
    world = World(START - 60 * MINUTE)
    world.cloud.create_error, world.cloud.lands = NotebookDeliveryError("rmapi_error"), True
    world.cloud.read_error = "rmapi_error"
    world.store.put(occurrence())
    world.tick()
    start = START + timedelta(days=21)
    world.store.put(occurrence(start=start, version=2))
    world.clock.now = start - 60 * MINUTE
    world.cloud.read_error = None
    assert world.tick() == {"confirmed": 1}
    assert len(world.cloud.calls) == 1


def test_unreadable_documents_hold_up_a_readable_one_only_by_the_pause() -> None:
    world = World(START - 60 * MINUTE)
    world.cloud.read_error = "timeout"
    for n in range(1, 5):
        world.store.put(occurrence(n, START + n * MINUTE))
        world.tick(6 * MINUTE)
    unreadable = set(world.cloud.docs)
    find = world.cloud.find

    def find_some(path: str) -> RemoteDocument | None:
        world.cloud.read_error = "timeout" if path in unreadable else None
        return find(path)

    world.cloud.find = find_some  # type: ignore[method-assign]
    world.cloud.create_error, world.cloud.lands = NotebookDeliveryError("rmapi_error"), True
    world.store.put(occurrence(9, START + 150 * MINUTE))
    for _ in range(25):
        world.tick(MINUTE)
    states = {e.meeting_id: e.state for e in world.store.rows.values()}
    assert states[mtg(9)] is EditionState.CONFIRMED


def test_a_replaced_notebook_is_an_alert_and_hides_no_change() -> None:
    world = World()
    edition = world.delivered()
    world.cloud.docs[edition.remote_path].document_id = "another"
    world.tick(16 * MINUTE)
    assert world.status()["alerts"] == ["remote_is_another"]
    world.store.put(occurrence(prep=NEWER, prep_version=2))
    assert world.status()["refresh"] == "material_change_not_delivered"


def test_failing_and_missed_are_said_no_longer_than_they_are_true() -> None:
    world = World(START - 60 * MINUTE)

    def fail() -> None:
        raise RuntimeError

    world.pdf.after = fail  # type: ignore[method-assign]
    world.store.put(occurrence())
    world.tick()
    world.clock.now = START + timedelta(days=3)
    assert world.service.run().alerts == ()
    held = World(START - 60 * MINUTE)
    held.cloud.admitted = False
    held.store.put(occurrence())
    held.tick()
    held.store.put(occurrence(version=2, status=MeetingStatus.CANCELLED))
    held.clock.now = START
    for _ in range(3):
        held.tick(MINUTE)
    assert len(held.edition().events) <= 3


def test_what_can_be_sent_goes_before_any_readback() -> None:
    world = World(START - 60 * MINUTE)
    world.cloud.create_error, world.cloud.lands = NotebookDeliveryError("rmapi_error"), True
    world.cloud.read_error = "rmapi_error"
    world.store.put(occurrence())
    world.tick()
    row = world.edition()
    world.store.rows[row.edition_id] = replace(row, attempts=0, next_attempt_at=None)
    world.cloud.read_error = "timeout"
    world.store.put(occurrence(2, START + 60 * MINUTE))
    world.tick(20 * MINUTE)
    assert len(world.cloud.calls) == 2


def test_a_moved_line_is_paired_inside_its_section_first() -> None:
    changes = compare_preps(
        "## B\n### One\n- due 01/11/27\n### Two\n- x\n\n## A\n- y\n",
        "## A\n- y\n- due 01/11/27\n\n## B\n### One\n### Two\n- x\n- due 01/11/27\n",
    )
    assert [(c.old and c.old.place[0], c.new and c.new.place[0]) for c in changes.items] == [
        (None, "a"),
        ("b", "b"),
    ]


@pytest.mark.parametrize(
    ("old", "new", "unproven"),
    [
        ("- x one\n- y two\n\nA note.\n", "- y two\n- x one\n\nA note.\n", True),
        (
            "|a|b|\n|-|-|\n|1|2|\n|3|4|\n\nA note.\n",
            "|a|b|\n|-|-|\n|3|4|\n|1|2|\n\nA note.\n",
            True,
        ),
        ("Crane\n$50k\n\nBode\n$60k\n", "Crane\n$60k\n\nBode\n$50k\n", True),
        ("- x\n\nA note.\n", "- **x**\n\nA note.  \n\n", False),
        (
            "- x [cmsg_0000aaaa | email_Crane_Pat_01/02/27]\n",
            "- x [cmsg_0000bbbb | email_Bode_Pat_01/03/27]\n",
            False,
        ),
        ("- x\n\n## Sources\n- a\n", "- x\n\n## Sources\n- b\n", False),
        ("### 1. Risks\n- x\n", "### 2. Risks\n- x\n", True),
        ("CO 7\napproved\n\nCO 8\n", "CO 7\n\napproved\nCO 8\n", True),
        ("- x\n  y\nz\n", "- x\ny\n  z\n", True),
    ],
)
def test_only_a_citation_or_emphasis_is_called_no_change(
    old: str, new: str, unproven: bool
) -> None:
    old, new = "## A\n" + old, "## A\n" + new
    changes = compare_preps(old, new)
    assert (changes.items, changes.unproven) == ((), unproven)
    world = World()
    world.delivered(occurrence(prep=old))
    world.store.put(occurrence(prep=new, prep_version=2))
    assert world.tick(MINUTE) == {}
    check = proof(1, 2, world.clock.now, prep=new)
    expected = "held_unproven_comparison" if unproven else "no_change_verified"
    assert world.status(check=check)["refresh"] == expected


def test_a_new_last_bullet_does_not_move_the_note_below_the_list() -> None:
    (change,) = compare_preps("## A\n- x\n\nA note.\n", "## A\n- x\n- y\n\nA note.\n").items
    assert (change.old, change.new and change.new.wording) == (None, "y")


def test_another_title_is_not_called_verified() -> None:
    changes = compare_preps("# Approved\n## CO 7\n- $90k\n", "# Rejected\n## CO 7\n- $90k\n")
    assert (changes.items, changes.unproven) == ((), True)


@pytest.mark.parametrize(
    "before", ["## A\n### Sources\n", "# Sources\n", "#Sources\n", "## Sources\n- s\n ## Bids\n"]
)
def test_only_a_section_named_sources_is_left_out(before: str) -> None:
    old, new = "Crane\n$50k\n\nBode\n$60k\n", "Crane\n$60k\n\nBode\n$50k\n"
    assert compare_preps(before + old, before + new).unproven


# ------------------------------------------------------------------- no weekend


@pytest.mark.parametrize("day", [16, 17])
def test_nothing_is_sent_on_a_weekend(day: int) -> None:
    start = datetime(2027, 1, day, 9, 0, tzinfo=ET).astimezone(UTC)
    world = World(start - 150 * MINUTE)
    world.store.put(occurrence(start=start))
    assert world.tick() == {}
    # It is held back on purpose: no alert at any time, up to the start and after it.
    for _ in range(4):
        assert world.tick(40 * MINUTE) == {}
        assert world.service.run().alerts == ()
        assert (world.status()["alerts"], world.cloud.calls) == ([], [])
    assert world.status()["meeting"]["gets_a_notebook"] is False  # type: ignore[index]


def test_what_was_sent_before_a_weekend_is_still_looked_after() -> None:
    start = datetime(2027, 1, 16, 1, 0, tzinfo=ET).astimezone(UTC)
    world = World(start - 150 * MINUTE)  # Friday, 10:30 p.m.
    world.store.put(occurrence(start=start))
    world.cloud.before_create = lambda: setattr(world.cloud, "find_error", "rmapi_error")
    assert world.tick() == {"uncertain": 1}
    world.cloud.find_error = None
    assert world.tick(95 * MINUTE) == {"confirmed": 1}  # Saturday
    assert len(world.cloud.calls) == 1
