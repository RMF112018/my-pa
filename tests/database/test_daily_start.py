"""The step that starts the daily briefing, against PostgreSQL and a real files folder.

The senders are stand-ins: no mail server exists here. The night is fictional.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text, update

from my_pa.application.daily_start import DailyStart, DailyStartRun, DailyStartSettings
from my_pa.application.day_files import DayFiles
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.daily_start import tell_somebody
from my_pa.bootstrap.gateway import local_principal
from my_pa.contracts.ports import (
    IngestConsumer,
    IngestCoverageWindowRecord,
    IngestRunOutcome,
    IngestRunRecord,
    IngestRunSnapshotOutcome,
    IngestRunSnapshotRecord,
    IngestRunTrigger,
    IngestSnapshotPathRecord,
    IngestSnapshotRecord,
    IngestSnapshotStatus,
    IngestSourceRecord,
    MeetingSyncPublicationRecord,
)
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.prep_dispatch import WakeNotSentError
from my_pa.domain.reports.daily_brief import DailyBriefHold
from my_pa.domain.reports.daily_start import (
    ROLES,
    SourceState,
    Stage,
    results_of,
    roles_of,
    taken_name,
)
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.prep_watch import SqlNoticeInbox
from my_pa.infrastructure.persistence.tables import meeting_sync_publications
from tests.database.test_meeting_application import _partition

pytestmark = pytest.mark.database

DAY = date(2027, 2, 9)
SYNC = datetime(2027, 2, 9, 7, tzinfo=UTC)
#: 3:00 a.m., from when on the day may start.
EARLIEST = SYNC + timedelta(hours=1)
#: Monday's sync, with the few minutes that its capture may end earlier.
BEFORE = SYNC - timedelta(days=1, minutes=15)


class Sender:
    def __init__(self) -> None:
        self.codes: list[str] = []
        self.becomes = "sent"
        self.raises: Exception | None = None
        self._left: dict[str, int] = {}
        self._unsent: dict[str, str] = {}

    def emit(self, nonce: str) -> None:
        self.codes.append(nonce)
        if self.raises is not None:
            raise self.raises
        self._left[self.becomes] = 1
        if self.becomes not in ("sent", "send_unconfirmed"):
            self._unsent[nonce] = self.becomes

    def outcomes(self) -> dict[str, int]:
        found, self._left = self._left, {}
        return found

    def unsent(self) -> dict[str, str]:
        found, self._unsent = self._unsent, {}
        return found


class Together:
    """The senders of a stage's tasks, where a night treats them alike."""

    def __init__(self, senders: list[Sender]) -> None:
        self.senders = senders

    @property
    def codes(self) -> list[str]:
        assert len({tuple(one.codes) for one in self.senders}) == 1
        return self.senders[0].codes

    def become(self, word: str = "sent", raises: Exception | None = None) -> None:
        for one in self.senders:
            one.becomes, one.raises = word, raises


@dataclass
class Night:
    engine: Engine
    root: Path
    mine: str
    now: datetime = EARLIEST + timedelta(minutes=5)
    senders: dict[str, Sender] = field(default_factory=lambda: {r: Sender() for r in ROLES})
    count: int = 0
    open: tuple[SourceState, ...] = ()
    step: DailyStart | None = None
    #: Most of these nights have the mail alone.
    without: frozenset[str] = frozenset({"calendar", "measures"})
    entered: datetime | None = None
    #: The night's last sync record, when somebody asks for it.
    calendar: Callable[[date, datetime], SourceState] | None = None
    told: list[tuple[str, str | None, str | None]] = field(default_factory=list)

    @property
    def asked(self) -> dict[Stage, Together]:
        return {s: Together([self.senders[r] for r in roles_of(s)]) for s in Stage}

    def tell(self, day: date, what: str, stage: str | None, reason: str | None) -> None:
        assert day == DAY
        self.told.append((what, stage, reason))

    def service(self) -> DailyStart:
        store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        unit_of_work = ingest_unit_of_work(self.engine)
        return DailyStart(
            unit_of_work=unit_of_work,
            files=DayFiles(
                unit_of_work=unit_of_work, stores=lambda _name: store, workspace_id="mcp"
            ),
            senders=self.senders,
            settings=DailyStartSettings("Days", "Research", DAY, without=self.without),
            pending=self.pending,
            clock=lambda: self.now,
            tell=self.tell,
            last_meeting_entry=lambda: self.entered,
            calendar=self.calendar,
        )

    def tick(self, minutes: float = 0) -> DailyStartRun:
        self.now += timedelta(minutes=minutes)
        self.step = self.step or self.service()
        return self.step.run_due(self.mine)

    def pending(self, now: datetime, since: datetime) -> tuple[SourceState, ...]:
        assert (now, since) == (self.now, SYNC - timedelta(days=1))
        return self.open

    def begin(self) -> DailyStartRun:
        """The two looks; the second one starts the day and gives the message away."""
        first = self.tick()
        assert (first.outcome, first.reason) == ("waiting", None)
        assert self.file("START.json") is None
        return self.tick(1)

    def source(self, consumer: IngestConsumer, name: str, *, enabled: bool = True) -> str:
        source = f"isrc_{name}{self.mine[-8:]}"
        with ingest_unit_of_work(self.engine)() as unit:
            unit.ingestion.insert_source(
                self.mine,
                IngestSourceRecord(source, consumer, "mcp", f"{name}/", "*.json", enabled, BEFORE),
            )
        return source

    def poll(
        self,
        source: str,
        at: datetime,
        *,
        covers: tuple[datetime, datetime] | None = None,
        made: datetime | None = None,
        outcome: IngestRunOutcome = IngestRunOutcome.COMPLETED,
        counts: dict[str, int] | None = None,
        finished: bool = True,
        path: str | None = None,
        refused: bool = False,
    ) -> str:
        """One look of the ingestion, with at most one new file, at `path`."""
        self.count += 1
        run, name = (f"{kind}_{self.count:04}{self.mine[-8:]}" for kind in ("irun", "isnp"))
        with ingest_unit_of_work(self.engine)() as unit:
            unit.ingestion.insert_run(
                self.mine, IngestRunRecord(run, source, IngestRunTrigger.SCHEDULE, at)
            )
            if covers is not None or made is not None or path is not None:
                unit.ingestion.insert_snapshot(
                    self.mine,
                    IngestSnapshotRecord(name, source, f"{self.count:064x}", 10, "v", at),
                )
                unit.ingestion.finalize_snapshot(
                    self.mine,
                    name,
                    status=IngestSnapshotStatus.REJECTED
                    if refused
                    else IngestSnapshotStatus.INGESTED,
                    rejection_code="not_an_export" if refused else None,
                    parser_version="p1",
                )
                unit.ingestion.link_run_snapshot(
                    self.mine,
                    IngestRunSnapshotRecord(
                        run,
                        name,
                        source,
                        IngestRunSnapshotOutcome.REJECTED
                        if refused
                        else IngestRunSnapshotOutcome.INGESTED,
                        at,
                    ),
                )
            if path is not None:
                current = unit.ingestion.current_path(self.mine, source, path)
                if current is not None:
                    unit.ingestion.supersede_path(
                        self.mine,
                        current.snapshot_id,
                        path,
                        superseded_by_snapshot_id=name,
                        superseded_at=at,
                    )
                unit.ingestion.insert_snapshot_path(
                    self.mine, IngestSnapshotPathRecord(name, source, path, at)
                )
            if covers is not None:
                lane = {
                    "key_kind": "received",
                    "role": "inbox",
                    "lane": "inbox",
                    "authorized": True,
                    "state": "complete",
                }
                unit.ingestion.insert_coverage_window(
                    self.mine,
                    IngestCoverageWindowRecord(
                        f"icov_{self.count:04}{self.mine[-8:]}",
                        source,
                        name,
                        *covers,
                        "complete",
                        (lane,),
                        at,
                    ),
                )
            if made is not None:
                unit.meeting_sync.insert_publication(
                    self.mine, MeetingSyncPublicationRecord(name, source, made, 0, 0, 0, at)
                )
            if finished:
                unit.ingestion.finish_run(
                    self.mine,
                    run,
                    finished_at=at + timedelta(seconds=20),
                    outcome=outcome,
                    counts=counts or {},
                )
        return name

    def applied(self) -> None:
        """Every calendar update is in use."""
        table = meeting_sync_publications
        with self.engine.begin() as link:
            link.execute(text("SET LOCAL session_replication_role = replica"))
            link.execute(
                update(table).values(
                    applied_at=table.c.generated_at_utc, apply_outcome="applied", apply_counts={}
                )
            )

    def file(self, name: str) -> Any:  # noqa: ANN401
        path = self.root / "Days" / DAY.isoformat() / name
        return json.loads(path.read_text()) if path.exists() else None

    def write(self, folder: str, *names: str) -> None:
        for name in names:
            path = self.root / folder / DAY.isoformat() / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")


@pytest.fixture
def night(db_engine: Engine, tmp_path: Path) -> Night:
    return Night(db_engine, tmp_path, _principal(db_engine))


def _principal(engine: Engine) -> str:
    with engine.begin() as connection:
        return _partition(connection).principal_id


def _mail(night: Night) -> str:
    """Mail covered from before Monday's sync to 2:00:17, read at 2:03."""
    mail = night.source(IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, "mail")
    night.poll(mail, SYNC - timedelta(days=1), covers=(BEFORE - timedelta(days=3), BEFORE))
    night.poll(
        mail,
        SYNC + timedelta(minutes=3),
        covers=(BEFORE + timedelta(seconds=1), SYNC + timedelta(seconds=17)),
    )
    return mail


def test_a_night_from_the_sync_to_the_briefing(night: Night) -> None:
    _mail(night)
    assert night.begin() == DailyStartRun("started", DAY, reason="confirmed")
    start = night.file("START.json")
    assert (start["state"], start["limitations"]) == ("CONFIRMED", [])
    assert start["cutoff_at"] == "2027-02-09T08:06:01+00:00"
    assert start["sources"][0]["through"] == "2027-02-09T07:00:17+00:00"

    research = night.asked[Stage.RESEARCH]
    # The code in the message is the one in the file.
    assert research.codes == [night.file("WAKES/RESEARCH.json")["code"]]
    assert night.tick(1) == DailyStartRun("sent", DAY, Stage.RESEARCH)
    night.write("Days", *(taken_name(role) for role in roles_of(Stage.RESEARCH)))
    assert night.tick(30) == DailyStartRun("waiting", DAY, Stage.RESEARCH, "begun")
    assert len(research.codes) == 1

    night.write("Research", *results_of(Stage.RESEARCH))
    assert night.tick(1) == DailyStartRun("offered", DAY, Stage.SYNTHESIS)
    assert night.file("WAKES/SYNTHESIS.json")["missing"] == []
    assert night.tick(1).outcome == "sent"
    night.write("Research", *results_of(Stage.SYNTHESIS))
    assert night.tick(1) == DailyStartRun("offered", DAY, Stage.BRIEFING)
    assert night.tick(1).outcome == "sent"
    night.write("Days", "READY.json")
    assert night.tick(1).outcome == "idle"
    codes = [code for sender in night.senders.values() for code in sender.codes]
    assert (len(codes), len(set(codes))) == (8, 3)
    assert night.told == []


def _late(night: Night) -> list[str]:
    assert night.tick().outcome == "waiting"
    assert night.file("START.json") is None
    assert night.tick(55) == DailyStartRun("started", DAY, reason="not_confirmed")
    start = night.file("START.json")
    assert (start["state"], start["cutoff_at"]) == ("NOT_CONFIRMED", "2027-02-09T09:00:00+00:00")
    # The day starts all the same.
    assert len(night.asked[Stage.RESEARCH].codes) == 1
    return list(start["limitations"])


def test_something_that_comes_between_the_two_looks_is_waited_for(night: Night) -> None:
    _mail(night)
    assert night.tick().outcome == "waiting"
    night.open = (SourceState("files", night.now, waiting=1),)
    assert night.tick(1) == DailyStartRun("waiting", DAY, reason="files")
    # Done: two looks in a row are asked again.
    night.open = (SourceState("files", night.now),)
    assert night.begin().reason == "confirmed"


def test_unfinished_work_is_named_at_the_latest_time(night: Night) -> None:
    _mail(night)
    night.open = (SourceState("handwriting", night.now, waiting=1, noted=2),)
    assert _late(night) == ["Handwriting: 1 notebook was not yet read."]


def test_a_new_process_looks_twice_again(night: Night) -> None:
    _mail(night)
    assert night.tick().outcome == "waiting"
    night.step = None
    assert night.tick(1).outcome == "waiting"
    assert night.tick(1).outcome == "started"


def test_a_hole_in_the_mail_is_not_covered_by_later_mail(night: Night) -> None:
    mail = night.source(IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, "mail")
    night.poll(mail, SYNC - timedelta(days=1), covers=(BEFORE - timedelta(days=3), BEFORE))
    night.poll(mail, SYNC + timedelta(minutes=3), covers=(BEFORE + timedelta(hours=2), SYNC))
    assert "not complete in My PA" in _late(night)[0]


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({"outcome": IngestRunOutcome.PARTIAL}, "without errors"),
        ({"counts": {"skipped_changing": 1}}, "still arriving"),
        ({"counts": {"skipped_unstable": 2}}, "still arriving"),
    ],
)
def test_the_newest_look_decides(night: Night, given: dict[str, Any], said: str) -> None:
    mail = _mail(night)
    night.poll(mail, SYNC + timedelta(minutes=4), **given)
    # One that has not ended says nothing yet.
    night.poll(mail, SYNC + timedelta(minutes=5), finished=False)
    assert said in _late(night)[0]


def test_every_enabled_source_counts_and_no_other(night: Night) -> None:
    _mail(night)
    night.source(IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, "off", enabled=False)
    night.source(IngestConsumer.PULSE_CSV_EXPORT, "pulse")
    assert _late(night) == [
        "The project reports: My PA had not looked for new files since the 2:00 a.m. sync."
    ]


def test_one_of_two_mail_sources_that_was_never_read_is_not_overlooked(night: Night) -> None:
    _mail(night)
    night.source(IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, "second")
    assert "had not looked for new files" in _late(night)[0]


def test_mail_of_a_look_that_has_not_ended_is_not_proven_to_be_there(night: Night) -> None:
    mail = night.source(IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, "mail")
    night.poll(mail, SYNC - timedelta(days=1), covers=(BEFORE - timedelta(days=3), BEFORE))
    night.poll(mail, SYNC + timedelta(minutes=2))
    rest = (BEFORE + timedelta(seconds=1), SYNC + timedelta(seconds=17))
    night.poll(mail, SYNC + timedelta(minutes=3), covers=rest, finished=False)
    assert "not complete in My PA" in _late(night)[0]


def test_a_calendar_update_that_is_not_applied_is_waited_for(night: Night) -> None:
    _mail(night)
    calendar = night.source(IngestConsumer.MEETING_SYNC_V1, "calendar")
    night.poll(calendar, SYNC + timedelta(minutes=3), made=SYNC)
    assert _late(night) == ["The calendar: an update was received and not yet applied."]


def test_another_principal_s_mail_confirms_nothing(night: Night) -> None:
    _mail(night)
    other = Night(night.engine, night.root, _principal(night.engine))
    assert other.tick() == other.tick(1) == DailyStartRun("waiting", DAY)


def test_a_message_that_starts_nobody_is_repeated_once(night: Night) -> None:
    _mail(night)
    night.begin()
    assert night.tick(1).outcome == "sent"
    night.write("Days", *(taken_name(role) for role in roles_of(Stage.RESEARCH)[1:]))
    assert night.tick(8).outcome == "waiting"
    assert night.tick(1).outcome == "offered"
    assert night.tick(1).outcome == "sent"
    assert night.tick(20).outcome == "waiting"
    # To that task alone, and with the same code.
    asked = [night.senders[role].codes for role in roles_of(Stage.RESEARCH)]
    assert [len(codes) for codes in asked] == [2, 1, 1, 1, 1, 1]
    assert {code for codes in asked for code in codes} == {
        night.file("WAKES/RESEARCH.json")["code"]
    }


def test_a_message_that_did_not_go_out_is_tried_again_and_not_hammered(night: Night) -> None:
    _mail(night)
    research = night.asked[Stage.RESEARCH]
    research.become("login_refused")
    night.begin()
    assert night.tick(1) == DailyStartRun("not_sent", DAY, Stage.RESEARCH, "login_refused")
    assert night.tick(1).outcome == "waiting"
    assert len(research.codes) == 1
    assert night.tick(3).outcome == "offered"
    research.become(raises=WakeNotSentError("no_thread"))
    assert night.tick(6) == DailyStartRun("not_sent", DAY, Stage.RESEARCH, "no_thread")
    assert night.file("WAKES/DOCUMENTS.SENT-1.json") is None
    # Each reason is told once, however often it comes back.
    assert night.tick(3).outcome == "waiting"
    research.become("login_refused")
    assert [night.tick(6).outcome, night.tick(1).outcome] == ["offered", "not_sent"]
    assert night.told == [
        ("not_sent", "RESEARCH", "login_refused"),
        ("not_sent", "RESEARCH", "no_thread"),
    ]
    # Nobody knows how far this one came: it counts as sent, and its words are not kept.
    research.become(raises=RuntimeError("smtp.example.invalid said no"))
    assert night.tick(6) == DailyStartRun("unconfirmed", DAY, Stage.RESEARCH, "failed")
    assert night.file("WAKES/DOCUMENTS.SENT-1.json")["result"] == "failed"


def test_a_restart_goes_on_where_the_files_stand(night: Night) -> None:
    _mail(night)
    night.begin()
    night.step = None  # gone before it knew what became of the message
    assert night.tick(1).outcome == "offered"
    assert night.tick(1).outcome == "sent"
    night.step = None
    assert night.tick(1).outcome == "waiting"
    assert len(set(night.asked[Stage.RESEARCH].codes)) == 1


def test_a_lost_lane_is_named_to_the_synthesis_at_the_latest_time(night: Night) -> None:
    _mail(night)
    night.begin()
    night.write("Research", *results_of(Stage.RESEARCH)[1:])
    assert night.tick(40).stage is Stage.RESEARCH
    assert night.tick(1) == DailyStartRun("offered", DAY, Stage.SYNTHESIS)
    assert night.file("WAKES/SYNTHESIS.json")["missing"] == [results_of(Stage.RESEARCH)[0]]


def test_nothing_happens_outside_the_night(night: Night) -> None:
    _mail(night)
    night.now = EARLIEST - timedelta(seconds=1)
    assert night.tick().outcome == "idle"
    # From 6:45 on it only says that there was no notebook.
    night.now = EARLIEST + timedelta(hours=3, minutes=45)
    assert night.tick() == DailyStartRun("too_late", DAY, reason="not_started")
    night.now = EARLIEST + timedelta(minutes=6) - timedelta(days=1)
    assert night.tick().outcome == "idle"
    assert not list(night.root.rglob("*.json"))


def test_a_start_file_of_another_kind_is_a_hold_and_wakes_nobody(night: Night) -> None:
    _mail(night)
    night.write("Days", "START.json")
    assert night.tick() == DailyStartRun("held", DAY, reason="start_fields")
    assert night.asked[Stage.RESEARCH].codes == []


# --- what the independent check of 2026-12-30 found ------------------------------------------


@pytest.mark.parametrize(
    ("made", "current"),
    [
        # Yesterday's 1:58 is no older than a day at 1:58 today, and still not this night's.
        (SYNC - timedelta(days=1, minutes=2), False),
        (SYNC - timedelta(hours=2, seconds=1), False),
        (SYNC - timedelta(hours=2), True),
    ],
)
def test_the_calendar_must_be_of_this_night(night: Night, made: datetime, current: bool) -> None:
    _mail(night)
    calendar = night.source(IngestConsumer.MEETING_SYNC_V1, "calendar")
    night.poll(calendar, SYNC + timedelta(minutes=3), made=made)
    night.applied()
    assert night.tick().reason == (None if current else "calendar")


def test_of_two_calendars_the_older_one_decides(night: Night) -> None:
    _mail(night)
    for name, made in (("cal1", SYNC), ("cal2", SYNC - timedelta(days=1))):
        calendar = night.source(IngestConsumer.MEETING_SYNC_V1, name)
        night.poll(calendar, SYNC + timedelta(minutes=3), made=made)
    night.applied()
    assert _late(night) == ["The calendar: no update of this night was received."]


@pytest.mark.parametrize(
    "consumer", [IngestConsumer.MEETING_SYNC_V1, IngestConsumer.PULSE_CSV_EXPORT]
)
def test_a_refused_file_is_not_an_arrival_until_it_is_replaced(
    night: Night, consumer: IngestConsumer
) -> None:
    _mail(night)
    family = "calendar" if consumer is IngestConsumer.MEETING_SYNC_V1 else "measures"
    source = night.source(consumer, "more")
    # An older refused one was there yesterday already, and is not said again.
    old = SYNC - timedelta(days=1, seconds=1)
    night.poll(source, old, path="more/old.json", refused=True)
    made = SYNC if family == "calendar" else None
    night.poll(source, SYNC + timedelta(minutes=2), made=made, path="more/good.json")
    night.applied()
    night.poll(source, SYNC + timedelta(minutes=3), path="more/new.json", refused=True)
    # The next look finds the same bytes and counts nothing any more.
    night.poll(source, SYNC + timedelta(minutes=4), counts={"snapshots_already_known": 1})
    assert night.tick().reason == family
    night.poll(source, SYNC + timedelta(minutes=5), path="more/new.json")
    assert [night.tick(1).reason, night.tick(1).reason] == [None, "confirmed"]


def test_a_file_that_was_too_large_is_missing_all_night(night: Night) -> None:
    mail = _mail(night)
    # What was too large before Monday's sync was said on Monday.
    before = SYNC - timedelta(days=1, seconds=1)
    night.poll(mail, before, counts={"skipped_too_large": 3})
    night.poll(mail, SYNC + timedelta(minutes=5), counts={"skipped_too_large": 1})
    night.poll(mail, SYNC + timedelta(minutes=6), counts={"skipped_unchanged": 1})
    assert _late(night) == ["E-mail: 1 new file was refused or too large and not used."]


@pytest.mark.parametrize("bad", ["looked", "completed"])
def test_of_two_sources_of_a_family_the_worse_one_decides(night: Night, bad: str) -> None:
    _mail(night)
    first, second = (night.source(IngestConsumer.PULSE_CSV_EXPORT, n) for n in ("rep1", "rep2"))
    night.poll(first, SYNC + timedelta(minutes=3))
    if bad == "looked":
        night.poll(second, SYNC - timedelta(minutes=3))
    else:
        night.poll(second, SYNC + timedelta(minutes=3), outcome=IngestRunOutcome.PARTIAL)
    assert night.tick().reason == "measures"


def test_a_hole_in_one_mailbox_is_not_filled_by_another(night: Night) -> None:
    _mail(night)
    second = night.source(IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, "second")
    night.poll(second, SYNC - timedelta(days=1), covers=(BEFORE - timedelta(days=3), BEFORE))
    night.poll(second, SYNC + timedelta(minutes=3))
    assert "not complete in My PA" in _late(night)[0]


@pytest.mark.parametrize("broken", ["pending", "mail", "all"])
def test_a_check_that_fails_never_keeps_the_day_from_starting(
    night: Night, broken: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mail(night)

    def fails(*_: object, **__: object) -> None:
        raise RuntimeError("statement timeout")

    if broken == "pending":
        monkeypatch.setattr(night, "pending", fails)
    else:
        module = "my_pa.application.daily_start"
        whole = "my_pa.infrastructure.persistence.ingestion.SqlIngestionRepository"
        name = f"{module}.coverage_facts" if broken == "mail" else f"{whole}.list_sources"
        monkeypatch.setattr(name, fails)
    limits = _late(night)
    names = {"pending": 1, "mail": 1, "all": 3}
    assert len(limits) == names[broken]
    assert all("could not look whether anything is missing" in one for one in limits)


def test_what_comes_while_it_is_read_is_before_the_cutoff(night: Night) -> None:
    _mail(night)

    def slow(now: datetime, since: datetime) -> tuple[SourceState, ...]:
        night.now += timedelta(seconds=20)
        return ()

    night.pending = slow  # type: ignore[method-assign]
    night.tick()
    night.tick(1)
    assert datetime.fromisoformat(night.file("START.json")["cutoff_at"]) > night.now


@pytest.mark.parametrize("minutes", [101, 134])
def test_a_late_start_still_asks_the_research_first(night: Night, minutes: int) -> None:
    """The worker was away until 4:41, or until 5:14 a.m."""
    _mail(night)
    night.now = EARLIEST + timedelta(minutes=minutes)
    assert night.tick() == DailyStartRun("started", DAY, reason="not_confirmed")
    assert night.tick(0.5).outcome == "sent"
    # The lanes have their 40 minutes from the message, not from the cutoff.
    night.write("Research", *results_of(Stage.RESEARCH)[1:])
    assert night.tick(39).stage is Stage.RESEARCH
    assert night.tick(1) == DailyStartRun("offered", DAY, Stage.SYNTHESIS)
    assert len(night.asked[Stage.RESEARCH].codes) == 2  # one lane never began


@pytest.mark.parametrize("minutes", [135, 224])
def test_too_late_for_the_work_somebody_is_told_and_nobody_woken(
    night: Night, minutes: int
) -> None:
    _mail(night)
    night.now = EARLIEST + timedelta(minutes=minutes)
    assert night.tick() == night.tick(0.2) == DailyStartRun("too_late", DAY, reason="not_started")
    assert night.told == [("too_late", None, "not_started")]
    assert night.file("START.json") is None
    assert not any(sender.codes for sender in night.senders.values())


def test_without_a_mail_server_the_synthesis_is_not_asked_alone(night: Night) -> None:
    _mail(night)
    research = night.asked[Stage.RESEARCH]
    research.become("server_unreachable")
    night.begin()
    for _ in range(60):
        assert night.tick(1).stage is Stage.RESEARCH
    assert night.asked[Stage.SYNTHESIS].codes == []
    # It is back at 4:07: the research begins, and its time with it.
    research.become("sent")
    while night.tick(1).outcome != "sent":
        assert night.now < EARLIEST + timedelta(minutes=75)
    asked = night.now
    while night.tick(1).stage is Stage.RESEARCH:
        pass
    assert night.now - asked >= timedelta(minutes=38)

    # Away until 5:15: nobody is asked any more, and that is told.
    (night.root / "other").mkdir()
    other = Night(night.engine, night.root / "other", night.mine)
    other.asked[Stage.RESEARCH].become("server_unreachable")
    other.begin()
    while (run := other.tick(1)).outcome != "too_late":
        assert other.now < EARLIEST + timedelta(minutes=142)
    assert (run.stage, run.reason) == (Stage.RESEARCH, "nobody_was_asked")
    assert ("too_late", "RESEARCH", "nobody_was_asked") in other.told


@pytest.mark.parametrize("begun", [0, 5, 6])
def test_a_message_that_may_have_gone_out_counts_as_sent(night: Night, begun: int) -> None:
    _mail(night)
    research = night.asked[Stage.RESEARCH]
    research.become("send_unconfirmed")
    night.begin()
    night.write("Days", *(taken_name(role) for role in roles_of(Stage.RESEARCH)[:begun]))
    runs = [night.tick(1) for _ in range(39)]
    assert runs[0] == DailyStartRun("unconfirmed", DAY, Stage.RESEARCH, "send_unconfirmed")
    asked = [len(night.senders[role].codes) for role in roles_of(Stage.RESEARCH)]
    assert asked == [1] * begun + [2] * (6 - begun)
    assert night.file("WAKES/DOCUMENTS.SENT-1.json")["result"] == "send_unconfirmed"
    assert night.told == [("unconfirmed", "RESEARCH", "send_unconfirmed")]


def test_one_message_that_does_not_go_out_says_nothing_of_the_others(night: Night) -> None:
    _mail(night)
    lanes = roles_of(Stage.RESEARCH)
    lost = night.senders[lanes[2]]
    lost.becomes = "recipient_refused"
    night.begin()
    assert night.tick(1) == DailyStartRun("not_sent", DAY, Stage.RESEARCH, "recipient_refused")
    first = night.now - timedelta(minutes=1)
    assert night.file(f"WAKES/{lanes[2]}.SENT-1.json") is None
    for role in (*lanes[:2], *lanes[3:]):
        said = night.file(f"WAKES/{role}.SENT-1.json")
        assert (said["role"], said["result"]) == (role, "sent")
        assert datetime.fromisoformat(said["asked_at"]) == first
    night.write("Days", *(taken_name(role) for role in lanes if role != lanes[2]))
    # Only the one that did not go out is tried again. It goes out later, and holds up nobody.
    lost.becomes = "sent"
    while night.tick(1).stage is Stage.RESEARCH:
        pass
    assert night.now - first == timedelta(minutes=41)  # the first look after the 40 minutes
    assert [len(night.senders[role].codes) > 1 for role in lanes] == [n == 2 for n in range(6)]
    assert night.told == [("not_sent", "RESEARCH", "recipient_refused")]


def test_a_stage_has_begun_only_when_all_of_its_tasks_have(night: Night) -> None:
    _mail(night)
    night.begin()
    assert night.tick(1).outcome == "sent"
    night.write("Days", taken_name(roles_of(Stage.RESEARCH)[0]))
    assert night.tick(1).reason == "sent"


def test_one_lane_that_nobody_could_ask_in_time_is_no_notice_of_its_own(night: Night) -> None:
    """The worker was away until 5:00, and one of the messages does not go out."""
    _mail(night)
    night.now = EARLIEST + timedelta(minutes=120)
    night.senders[roles_of(Stage.RESEARCH)[0]].becomes = "recipient_refused"
    assert night.tick().outcome == "started"
    runs = [night.tick(1) for _ in range(30)]
    assert runs[-1] == DailyStartRun("waiting", DAY, Stage.RESEARCH, "sent")
    assert night.told == [("not_sent", "RESEARCH", "recipient_refused")]


def test_what_happened_to_each_message_of_a_look_is_told(night: Night) -> None:
    _mail(night)
    lanes = roles_of(Stage.RESEARCH)
    night.senders[lanes[1]].becomes = "send_unconfirmed"
    night.senders[lanes[4]].becomes = "recipient_refused"
    night.begin()
    assert night.tick(1).outcome == "not_sent"
    assert sorted(night.told) == [
        ("not_sent", "RESEARCH", "recipient_refused"),
        ("unconfirmed", "RESEARCH", "send_unconfirmed"),
    ]


def test_the_researchers_are_free_when_the_day_s_synthesis_is_there(
    night: Night, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = night.service()
    night.write("Research", *results_of(Stage.RESEARCH))
    assert not step.research_done()
    night.write("Research", *results_of(Stage.SYNTHESIS))
    assert step.research_done()
    with monkeypatch.context() as broken:
        broken.setattr(DayFiles, "there", lambda *_: 1 / 0)
        assert not step.research_done()
    # That of yesterday says nothing of today.
    night.now += timedelta(days=1)
    assert not step.research_done()


def test_after_a_restart_nobody_is_called_who_has_begun(night: Night) -> None:
    _mail(night)
    night.begin()
    night.write("Days", *(taken_name(role) for role in roles_of(Stage.RESEARCH)))
    night.step = None  # gone before it knew what became of the message
    assert night.tick(5) == DailyStartRun("waiting", DAY, Stage.RESEARCH, "begun")
    assert len(night.asked[Stage.RESEARCH].codes) == 1
    # Their time runs all the same.
    assert night.file("WAKES/DOCUMENTS.SENT-1.json")["result"] == "begun"
    assert night.tick(36) == DailyStartRun("offered", DAY, Stage.SYNTHESIS)


def test_a_start_file_that_somebody_took_away_is_not_made_again(night: Night) -> None:
    _mail(night)
    night.begin()
    (night.root / "Days" / DAY.isoformat() / "START.json").unlink()
    held = DailyStartRun("held", DAY, reason="start_missing")
    assert [night.tick(1), night.tick(1)] == [held, held]
    assert night.file("START.json") is None
    assert night.told == [("held", None, "start_missing")]


def test_a_step_that_fails_is_told_and_a_teller_that_fails_changes_nothing(
    night: Night, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mail(night)

    def fails(*_: object, **__: object) -> None:
        raise RuntimeError("never told")

    with monkeypatch.context() as broken:
        broken.setattr(DayFiles, "read", fails)
        for _ in range(2):
            with pytest.raises(RuntimeError):
                night.tick()
    assert night.told == [("run_failed", None, None)]
    night.begin()
    (night.root / "Days" / DAY.isoformat() / "START.json").unlink()
    monkeypatch.setattr(night, "tell", fails)
    night.step = None
    assert night.tick(1).outcome == "held"


@pytest.mark.parametrize(
    ("there", "stage", "reason"),
    [
        ((), None, "not_started"),
        (("START.json",), "RESEARCH", "nobody_was_asked"),
        (("START.json", "WAKES/DOCUMENTS.SENT-1.json"), "SYNTHESIS", "no_notebook"),
        (("START.json", "WAKES/DOCUMENTS.SENT-1.json", "synthesis"), "BRIEFING", "no_notebook"),
        (("READY.json",), None, None),
    ],
)
def test_a_day_that_ended_without_a_notebook_is_told_once_whoever_was_away(
    night: Night, there: tuple[str, ...], stage: str | None, reason: str | None
) -> None:
    """Back at 7:00 a.m.; also when the producer refused to draw the page."""
    _mail(night)
    for name in there:
        if name == "synthesis":
            night.write("Research", *results_of(Stage.SYNTHESIS))
        else:
            night.write("Days", *(results_of(Stage.BRIEFING) if name == "READY.json" else (name,)))
    night.now = EARLIEST + timedelta(hours=4)
    outcomes = [night.tick().outcome for _ in range(3)]
    night.now += timedelta(hours=9)
    assert outcomes == (["idle"] * 3 if reason is None else ["too_late", "idle", "idle"])
    assert night.tick().outcome == "idle"
    assert night.told == ([] if reason is None else [("too_late", stage, reason)])
    assert not any(sender.codes for sender in night.senders.values())


def test_what_is_told_is_one_notice_in_the_inbox(night: Night) -> None:
    tell = tell_somebody(night.engine, lambda: night.now)
    inbox = SqlNoticeInbox(night.engine, local_principal().principal_id)
    before = {one.notice_id for one in inbox.unseen()}
    found_at = night.now.isoformat()
    for reason in ("login_refused", "login_refused", "server_unreachable"):
        tell(DAY, "not_sent", "RESEARCH", reason)
        # Found again later, or by another process: still the same notice.
        night.now += timedelta(minutes=7)
        tell = tell_somebody(night.engine, lambda: night.now)
    new = [one for one in inbox.unseen() if one.notice_id not in before]
    assert [one.content["reason"] for one in new] == ["login_refused", "server_unreachable"]
    assert new[0].content == {
        "kind": "daily_briefing_not_sent",
        "operating_date": "2027-02-09",
        "stage": "RESEARCH",
        "reason": "login_refused",
        "found_at": found_at,
    }


def test_a_private_file_is_never_replaced(night: Night) -> None:
    store = FilesystemFileWorkspaceStore(night.root, disk_reserve_bytes=0)
    files = DayFiles(
        unit_of_work=ingest_unit_of_work(night.engine),
        stores=lambda _name: store,
        workspace_id="mcp",
    )
    files.keep("Days/one.json", b"first")
    files.keep("Days/one.json", b"first")
    with pytest.raises(DailyBriefHold, match=r"^evidence_differs$"):
        files.keep("Days/one.json", b"second")
    assert files.read("Days/one.json") == b"first"


def test_a_private_file_is_written_under_the_workspace_s_lock(night: Night) -> None:
    store = FilesystemFileWorkspaceStore(night.root, disk_reserve_bytes=0)
    units = ingest_unit_of_work(night.engine)

    def stores(_name: str) -> FilesystemFileWorkspaceStore:
        return store

    held = DayFiles(unit_of_work=units, stores=stores, workspace_id="mcp")
    done = threading.Event()

    def write() -> None:
        held.keep("Days/two.json", b"x")
        done.set()

    with units() as unit:
        unit.file_workspace.lock_workspace("mcp")
        thread = threading.Thread(target=write, daemon=True)
        thread.start()
        assert not done.wait(1)
        assert not (night.root / "Days" / "two.json").exists()
    assert done.wait(10)


def test_a_day_without_a_calendar_says_so_one_way_or_the_other(night: Night) -> None:
    """My PA receives no calendar: nobody may read that everything was checked."""
    _mail(night)
    night.without = frozenset({"measures"})
    assert _late(night) == ["The calendar: My PA has no source for it switched on."]


def test_left_out_by_the_owner_it_is_a_note_with_the_last_entry(night: Night) -> None:
    _mail(night)
    night.entered = SYNC - timedelta(hours=18)
    night.begin()
    said = night.file("START.json")
    assert (said["state"], said["limitations"]) == ("CONFIRMED", [])
    assert said["notes"] == [
        "The calendar was not checked: meetings are as entered in My PA. "
        "The last new one was entered on February 8, 2027 at 8:00 a.m.",
        "The project reports were not checked: My PA receives none.",
    ]


def test_a_last_entry_that_cannot_be_read_is_said_and_stops_nothing(night: Night) -> None:
    def fails() -> datetime:
        raise RuntimeError("statement timeout")

    _mail(night)
    night.step = night.service()
    night.step._last_meeting_entry = fails
    night.begin()
    said = night.file("START.json")
    assert (said["state"], said["limitations"]) == ("CONFIRMED", [])
    assert said["notes"][0].endswith("When the last new one was entered could not be read.")


def test_a_source_that_is_there_is_checked_though_a_day_may_do_without(night: Night) -> None:
    _mail(night)
    night.source(IngestConsumer.MEETING_SYNC_V1, "calendar")
    assert _late(night) == [
        "The calendar: My PA had not looked for new files since the 2:00 a.m. sync."
    ]


def _synced(day: date, now: datetime) -> SourceState:
    covers = ("2027-02-09", "2027-02-16")
    return SourceState("calendar", now, through=SYNC + timedelta(minutes=34), covers=covers)


def test_a_good_record_of_the_calendar_sync_confirms_the_day_and_is_said(night: Night) -> None:
    _mail(night)
    night.without, night.calendar = frozenset({"measures"}), _synced
    night.begin()
    said = night.file("START.json")
    assert (said["state"], said["limitations"]) == ("CONFIRMED", [])
    assert said["notes"][0] == (
        "The calendar was last synced on February 9, 2027 at 2:34 a.m., "
        "for February 9 to February 16, 2027."
    )
    assert len(said["notes"]) == 2


def test_a_record_that_broke_in_the_last_moment_holds_the_day(night: Night) -> None:
    """Good at both looks, and a later run broke off while the rest was read."""
    asked: list[datetime] = []

    def calendar(day: date, now: datetime) -> SourceState:
        asked.append(now)
        if len(asked) == 3:
            return SourceState("calendar", now, problem="partial")
        return _synced(day, now)

    _mail(night)
    night.without, night.calendar = frozenset({"measures"}), calendar
    assert night.tick().reason is None
    assert night.tick(1) == DailyStartRun("waiting", DAY, reason="calendar")
    assert night.file("START.json") is None
    # Two good looks in a row are needed again.
    assert [night.tick(1).outcome, night.tick(1).outcome] == ["waiting", "started"]


def test_a_calendar_source_of_its_own_goes_before_the_record(night: Night) -> None:
    def never(day: date, now: datetime) -> SourceState:
        raise AssertionError("asked")

    _mail(night)
    night.without, night.calendar = frozenset({"measures"}), never
    source = night.source(IngestConsumer.MEETING_SYNC_V1, "calendar")
    night.poll(source, SYNC + timedelta(minutes=3), made=SYNC - timedelta(days=1))
    night.applied()
    assert _late(night) == ["The calendar: no update of this night was received."]


def test_without_a_good_record_the_day_starts_late_and_says_why(night: Night) -> None:
    _mail(night)
    night.without = frozenset({"measures"})
    night.calendar = lambda _day, now: SourceState("calendar", now, problem="partial")
    assert _late(night) == ["The calendar: the last sync was not complete."]


def test_a_sync_folder_that_is_away_never_keeps_the_day_from_starting(night: Night) -> None:
    def fails(day: date, now: datetime) -> SourceState:
        raise FilesRefusal("Path", FilesReason.VERSION_CONFLICT)

    _mail(night)
    night.without, night.calendar = frozenset({"measures"}), fails
    assert _late(night) == ["The calendar: My PA could not look whether anything is missing."]


def test_left_out_by_the_owner_the_record_is_not_asked(night: Night) -> None:
    def never(day: date, now: datetime) -> SourceState:
        raise AssertionError("asked")

    _mail(night)
    night.calendar = never
    night.begin()
    assert "was not checked" in night.file("START.json")["notes"][0]
