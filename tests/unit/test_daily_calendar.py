"""The record that each calendar sync leaves, and what the start makes of it (FAST). Fictional."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.daily_calendar import CalendarSyncs
from my_pa.application.daily_open_work import Folder
from my_pa.contracts.ports import FileWorkspaceEntry, FileWorkspacePage
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.reports.daily_calendar_sync import judge
from my_pa.domain.reports.daily_start import (
    WINDOW,
    SourceState,
    clear,
    decide_start,
    expected_sync,
    unmet,
)
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

RUNBOOK = Path(__file__).parents[2] / "ops" / "runbooks" / "daily-briefing-start.md"
#: Tuesday, the day of the text's own example.
DAY = date(2027, 1, 5)
SYNC = expected_sync(DAY)  # 7:00 UTC
MIDNIGHT = SYNC - timedelta(hours=2)
#: The example's run ended at 2:34:12, and its record came 6 seconds later.
RECEIVED = datetime(2027, 1, 5, 7, 34, 18, tzinfo=UTC)
NOW = datetime(2027, 1, 5, 8, 10, tzinfo=UTC)


def _block() -> str:
    text = RUNBOOK.read_text().split("<!-- calendar-sync-text -->\n```text\n")[1]
    return text.split("\n```\n")[0]


def _example() -> tuple[str, str]:
    """The name and the record that the pasted text shows."""
    lines = _block().splitlines()
    at = next(n for n, line in enumerate(lines) if line.startswith("Example"))
    return lines[at].rsplit("/", 1)[1].rstrip(":"), lines[at + 1]


def _record(**changes: Any) -> bytes:  # noqa: ANN401
    said = json.loads(_example()[1]) | changes
    return json.dumps({k: v for k, v in said.items() if v is not ...}).encode()


def _judge(data: bytes, received: datetime = RECEIVED) -> SourceState:
    return judge(data, received=received, day=DAY, now=NOW)


def test_the_text_s_own_example_confirms_the_calendar() -> None:
    made = _judge(_example()[1].encode())
    ended = datetime(2027, 1, 5, 7, 34, 12, tzinfo=UTC)
    assert made == SourceState("calendar", NOW, through=ended, covers=("2027-01-05", "2027-01-12"))
    assert unmet(made, DAY) is None
    seen = SYNC + timedelta(minutes=3)
    sources = (
        SourceState("mail", seen, through=SYNC),
        made,
        SourceState("measures", seen),
    )
    assert clear(DAY, sources)
    start = decide_start(DAY, NOW, sources, WINDOW, clear_before=True)
    assert start is not None and start.confirmed
    assert start.notes == (
        "The calendar was last synced on January 5, 2027 at 2:34 a.m., "
        "for January 5 to January 12, 2027.",
    )


def test_the_text_asks_for_every_field_and_for_nothing_of_a_meeting() -> None:
    text = _block()
    for name in json.loads(_example()[1]):
        assert name == "schema" or f"{name}" in text.split("The values:")[1]
    assert "Never put a title, a name, a place" in text
    assert "report the refusal" in text and "never save the record at another place" in text
    assert "also when nothing changed" in text and "failed or stopped early" in text


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"added": 0, "changed": 0}, None),
        ({"first_day": "2027-01-02", "last_day": "2027-01-05"}, None),
        ({"started_at": "2027-01-05T00:00:00-05:00"}, None),
        ({"finished_at": "2027-01-05T02:39:18-05:00"}, None),
        # A run of this night for this day alone.
        ({"first_day": "2027-01-05", "last_day": "2027-01-05"}, None),
        # Partial, or failed.
        ({"complete": False}, "partial"),
        ({"failed": 1}, "partial"),
        ({"failed": 1, "complete": False, "read": 0}, "partial"),
        # Another day, a future one, a wrong order.
        ({"started_at": "2027-01-04T23:59:59-05:00"}, "times"),
        (
            {
                "started_at": "2027-01-04T19:15:00-05:00",
                "finished_at": "2027-01-04T19:16:00-05:00",
            },
            "times",
        ),
        ({"finished_at": "2027-01-05T02:39:19-05:00"}, "times"),
        # The last run of the evening, though it covered the next days as well.
        (
            {
                "started_at": "2027-01-04T19:15:00-05:00",
                "finished_at": "2027-01-05T00:01:00-05:00",
            },
            "times",
        ),
        ({"finished_at": "2027-01-05T02:30:04-05:00"}, "times"),
        ({"first_day": "2027-01-06"}, "days"),
        ({"first_day": "2026-12-28", "last_day": "2027-01-04"}, "days"),
        ({"read": 0, "added": 0, "changed": 0}, "empty"),
        # Not a record.
        ({"schema": "tbr-calendar-sync/2.0"}, "unreadable"),
        ({"failed": ...}, "unreadable"),
        ({"title": "Crane meeting"}, "unreadable"),
        ({"complete": "true"}, "unreadable"),
        ({"complete": 1}, "unreadable"),
        ({"read": True}, "unreadable"),
        ({"read": -1}, "unreadable"),
        ({"read": "23"}, "unreadable"),
        ({"last_day": "2027-01-04"}, "unreadable"),
        ({"first_day": "20270105"}, "unreadable"),
        ({"first_day": "2027-13-05"}, "unreadable"),
        ({"started_at": "2027-01-05T02:30:05"}, "unreadable"),
        ({"started_at": 5}, "unreadable"),
        ({"finished_at": "soon"}, "unreadable"),
    ],
)
def test_only_a_whole_run_of_this_night_counts(
    changes: dict[str, Any], problem: str | None
) -> None:
    made = _judge(_record(**changes))
    assert made.problem == problem
    assert (unmet(made, DAY) is None) == (problem is None) == (made.covers is not None)


@pytest.mark.parametrize("data", [b"", b"[]", b"```json\n{}\n```", b"\xff", b"{" * 3000])
def test_what_is_no_record_is_unreadable(data: bytes) -> None:
    assert _judge(data).problem == "unreadable"


def test_the_time_of_my_pa_decides_and_not_what_the_record_says() -> None:
    """The record claims this night, and My PA had it before: it cannot be true."""
    assert _judge(_record(), MIDNIGHT - timedelta(seconds=1)).problem == "times"
    # Also when the assistant's clock is only a little ahead.
    began, ended = "2027-01-05T00:00:00-05:00", "2027-01-05T00:01:00-05:00"
    early = _record(started_at=began, finished_at=ended)
    assert _judge(early, MIDNIGHT - timedelta(seconds=1)).problem == "times"
    assert _judge(early, MIDNIGHT).problem is None


def test_the_notebook_says_when_the_sync_ended_and_not_when_it_was_filed() -> None:
    at = {"started_at": "2027-01-05T05:05:00Z", "finished_at": "2027-01-05T05:07:00Z"}
    late = _judge(_record(**at), datetime(2027, 1, 5, 8, 50, tzinfo=UTC))
    assert late.through == datetime(2027, 1, 5, 5, 7, tzinfo=UTC)
    # A clock that is a little ahead: never later than My PA had it.
    ahead = _judge(_record(finished_at="2027-01-05T07:38:00Z"))
    assert ahead.through == RECEIVED


def test_a_note_over_the_turn_of_the_year_names_both_years() -> None:
    made = _judge(_record(first_day="2026-12-29", last_day="2027-01-05"))
    seen = SYNC + timedelta(minutes=3)
    sources = (SourceState("mail", seen, through=SYNC), made, SourceState("measures", seen))
    start = decide_start(DAY, NOW, sources, WINDOW, clear_before=True)
    assert start is not None
    assert start.notes[0].endswith("for December 29, 2026 to January 5, 2027.")


@pytest.mark.parametrize(
    ("day", "begins", "ends"),
    [
        # 2:30 a.m. on a summer day, and on the first working days after both clock changes.
        (date(2027, 7, 6), "06:30", "06:34"),
        (date(2027, 3, 15), "06:30", "06:34"),
        (date(2027, 11, 8), "07:30", "07:34"),
    ],
)
def test_the_run_at_half_past_two_counts_all_year(day: date, begins: str, ends: str) -> None:
    record = _record(
        started_at=f"{day}T{begins}:05Z",
        finished_at=f"{day}T{ends}:12Z",
        first_day=f"{day}",
        last_day=f"{day + timedelta(days=7)}",
    )
    received = datetime.fromisoformat(f"{day}T{ends}:18Z")
    made = judge(record, received=received, day=day, now=received + timedelta(minutes=30))
    assert made.problem is None and expected_sync(day) < received


def test_a_name_said_twice_is_no_record() -> None:
    good = _record().decode()
    twice = good.replace('"complete": true', '"complete": false, "complete": true')
    assert twice != good and _judge(twice.encode()).problem == "unreadable"


def test_page_one_names_each_reason() -> None:
    problems = ("none", "unreadable", "times", "partial", "days", "empty")
    said = {unmet(SourceState("calendar", NOW, problem=one), DAY) for one in problems}
    assert len(said) == 6
    assert all(text is not None and text.startswith("The calendar: ") for text in said)


class Store:
    """The real folder, with the change times that the test names."""

    def __init__(self, root: Path) -> None:
        self.real = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
        self.changed: dict[str, datetime] = {}
        self.read: list[str] = []
        self.open = 0

    def list_directory(self, path: str, *, after: str | None = None) -> FileWorkspacePage:
        # Two at a time: a night of many runs goes over several pages.
        page = self.real.list_directory(path, after=after, page_size=2)
        return replace(page, entries=tuple(self._timed(one) for one in page.entries))

    def open_download(self, path: str, *, expected_version: str) -> Any:  # noqa: ANN401
        self.read.append(path)
        self.open += 1
        reader = self.real.open_download(path, expected_version=expected_version)
        store = self

        class Closing:
            def read_range(self, first: int, end: int) -> Any:  # noqa: ANN401
                return reader.read_range(first, end)

            def close(self) -> None:
                store.open -= 1
                reader.close()

        return Closing()

    def _timed(self, entry: FileWorkspaceEntry) -> FileWorkspaceEntry:
        at = self.changed.get(entry.name, RECEIVED)
        return replace(entry, ctime_ns=int(at.timestamp() * 1e9))


class Night:
    def __init__(self, root: Path) -> None:
        self.folder = root / "My PA" / "syncs"
        self.folder.mkdir(parents=True)
        self.store = Store(root)

    def put(self, name: str, data: bytes, received: datetime = RECEIVED) -> None:
        (self.folder / name).write_bytes(data)
        self.store.changed[name] = received

    def look(self) -> SourceState:
        folder = Folder("mcp", "My PA/syncs")
        stores: Any = lambda _name: self.store  # noqa: E731
        return CalendarSyncs(stores=stores, folder=folder)(DAY, NOW)


@pytest.fixture
def night(tmp_path: Path) -> Night:
    return Night(tmp_path)


def test_the_record_under_the_text_s_own_name_is_found(night: Night) -> None:
    name, record = _example()
    night.put(name, record.encode())
    assert night.look().covers == ("2027-01-05", "2027-01-12")


def test_without_a_record_of_this_night_there_is_none(night: Night) -> None:
    assert night.look().problem == "none"
    evening = MIDNIGHT - timedelta(hours=5)
    night.put("SYNC-2027-01-04-191500.json", _record(), evening)
    night.put("SYNC-2027-01-06-023000.json", _record())
    # Another day's file touched tonight, and today's name with yesterday's arrival.
    night.put("SYNC-2027-01-04-181500.json", _record())
    night.put("SYNC-2027-01-05-000000.json", _record(), MIDNIGHT - timedelta(seconds=1))
    (night.folder / "SYNC-2027-01-05-folder.json").mkdir()
    # An editor's own copy is not a record.
    night.put("SYNC-2027-01-05-023412.json.bak", b"broken")
    assert night.look().problem == "none"
    assert night.store.read == []


def test_the_last_one_received_decides_whatever_its_name(night: Night) -> None:
    for minute in range(5):
        night.put(f"SYNC-2027-01-05-02000{minute}.json", b"broken", RECEIVED - timedelta(hours=1))
    night.put("SYNC-2027-01-05-020009.json", _record(), RECEIVED)
    assert night.look().problem is None
    # A later run that broke off is not hidden by the good one before it.
    later = RECEIVED + timedelta(minutes=20)
    night.put("SYNC-2027-01-05-010000.json", _record(complete=False), later)
    assert night.look().problem == "partial"


def test_a_file_too_large_for_a_record_is_not_read(night: Night) -> None:
    record = _record()
    night.put("SYNC-2027-01-05-023412.json", record + b" " * (4097 - len(record)))
    assert night.look().problem == "unreadable"
    assert night.store.read == []
    # The largest that is still read, and closed again.
    night.put("SYNC-2027-01-05-023413.json", record + b" " * (4096 - len(record)), NOW)
    assert night.look().problem is None
    assert night.store.open == 0 and len(night.store.read) == 1


def test_without_its_folder_there_is_no_record_and_a_folder_away_is_another_thing(
    night: Night, monkeypatch: pytest.MonkeyPatch
) -> None:
    night.folder.rmdir()
    assert night.look().problem == "none"
    from my_pa.domain.files.vocabulary import FilesReason

    def refuses(*_: object, **__: object) -> None:
        raise FilesRefusal("Path", FilesReason.VERSION_CONFLICT)

    monkeypatch.setattr(night.store, "list_directory", refuses)
    with pytest.raises(FilesRefusal):
        night.look()
