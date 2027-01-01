"""MPI-DDEP 08: what a request leaves in the files workspace is erased in time, and nothing else."""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from my_pa.application.research_cleaning import Cleaned, ResearchCleaner
from my_pa.contracts.ports import FileWorkspaceUnavailableError
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    CLOSED,
    KEPT_LONGER,
    REQUEST,
    SYNTHESIS,
    FolderError,
    Role,
    check,
    lane,
    reading,
    suggest,
    taken,
)
from tests.research_exchange_world import NOW, World, asked

HOUR, DAY = timedelta(hours=1), timedelta(days=1)
OURS = "req_" + "a" * 32 + "-1"
TEXTS = (reading(Role.MEETINGS, "0" * 64), lane(Role.MEETINGS), SYNTHESIS, BRIEF)
assert check(Role.MEETINGS) not in KEPT_LONGER
REST = (REQUEST, CLOSED, taken(Role.MEETINGS, 1), suggest(Role.MEETINGS))


class Ends:
    """`CleaningRows`. `bad`: a part of the database that this login may not clean."""

    def __init__(self, bad: str = "", **ends: datetime) -> None:
        self.of, self.bad = ends, bad
        self.asked: list[tuple[datetime, ...]] = []

    def ends(self, request_ids: Collection[str]) -> Mapping[str, datetime]:
        if self.bad == "ends":
            raise RuntimeError("synthetic")
        return {name: at for name, at in self.of.items() if name in request_ids}

    def parts(
        self, texts_before: datetime, rest_before: datetime, now: datetime
    ) -> Mapping[str, Callable[[], int]]:
        self.asked.append((texts_before, rest_before, now))

        def part(name: str, many: int) -> Callable[[], int]:
            def forget() -> int:
                if name == self.bad:
                    raise RuntimeError("synthetic")
                return many

            return forget

        return {"returns": part("returns", 0), "requests": part("requests", 2)}


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "files")


def put(world: World, name: str, *files: str, at: datetime = NOW) -> Path:
    for file in files:
        assert world.folder.write_new(name, file, b"{}\n")
        os.utime(world.path(asked(name), file), (at.timestamp(), at.timestamp()))
    return world.path(asked(name))


def cleaned(world: World, after: timedelta, bad: str = "", **ends: datetime) -> Cleaned:
    return ResearchCleaner(Ends(bad, **ends), world.folder, lambda: NOW + after).run()


def clean(world: World, after: timedelta, **ends: datetime) -> dict[str, int]:
    """What was erased, where nothing was kept."""
    said = cleaned(world, after, **ends)
    assert said.kept == {}
    return dict(said.did)


def test_texts_go_after_a_day_and_the_rest_after_two_weeks(world: World) -> None:
    folder = put(world, "req_synthetic1", *TEXTS, *REST)
    (folder / "copy of the mail.txt").write_text("x")  # whoever put it there
    ends = {"req_synthetic1": NOW}
    assert clean(world, DAY - timedelta(seconds=1), **ends) == {"requests": 2}
    assert len(list(folder.iterdir())) == 9
    assert clean(world, DAY, **ends) == {"files": 5, "requests": 2}
    assert {one.name for one in folder.iterdir()} == set(REST)
    # What comes after that day goes at the next turn.
    put(world, "req_synthetic1", lane(Role.DOCUMENTS), at=NOW + 2 * DAY)
    assert clean(world, 2 * DAY, **ends) == {"files": 1, "requests": 2}
    assert clean(world, 14 * DAY - HOUR, **ends) == {"requests": 2}
    assert clean(world, 14 * DAY, **ends) == {"folders": 1, "requests": 2}
    assert not folder.exists()
    # For good: nothing of it is in the workspace's trash.
    assert not [one for one in world.root.rglob("*") if one.is_file()]


def test_a_request_that_is_open_keeps_everything(world: World) -> None:
    folder = put(world, "req_synthetic1", *TEXTS, *REST)
    assert clean(world, 30 * DAY, req_synthetic1=NOW + 30 * DAY) == {"requests": 2}
    assert len(list(folder.iterdir())) == 8


def test_what_was_written_for_a_request_that_nobody_asked_goes_too(world: World) -> None:
    """The reading files are written first. If the process ends there, no row knows of them."""
    folder = put(world, OURS, TEXTS[0], at=NOW - DAY)
    put(world, OURS, TEXTS[1])
    assert clean(world, DAY - HOUR) == {"requests": 2}  # it counts from the youngest
    assert clean(world, DAY) == {"files": 2, "requests": 2}
    assert list(folder.iterdir()) == []


def test_a_folder_of_somebody_else_is_not_touched(world: World) -> None:
    for name in ("RESEARCH", "req_synthetic9", "2027-01-19"):
        put(world, name, *TEXTS)
    assert clean(world, 100 * DAY) == {"requests": 2}
    assert len(list(world.root.rglob("*.json"))) == 12


def test_folders_inside_go_with_what_is_in_them(world: World) -> None:
    folder = put(world, "req_synthetic1", *REST)
    (folder / "a" / "b").mkdir(parents=True)
    (folder / "a" / "b" / "mail.txt").write_text("x")
    assert clean(world, DAY, req_synthetic1=NOW)["files"] == 1
    assert {one.name for one in folder.iterdir()} == set(REST)


def test_one_folder_that_cannot_be_erased_holds_up_no_other(world: World, tmp_path: Path) -> None:
    bad = put(world, "req_synthetic1", *REST)
    good = put(world, "req_synthetic2", *TEXTS)
    outside = tmp_path / "outside.txt"
    outside.write_text("stays")
    (bad / "link").symlink_to(outside)
    said = cleaned(world, DAY, req_synthetic1=NOW, req_synthetic2=NOW)
    assert said == Cleaned(
        {"files": 4, "requests": 2}, {"folder:unsupported_entry": ("req_synthetic1",)}
    )
    assert list(good.iterdir()) == [] and outside.read_text() == "stays"


def test_the_rows_are_asked_for_the_same_spans(world: World) -> None:
    rows = Ends()
    ResearchCleaner(rows, world.folder, lambda: NOW).run()
    assert rows.asked == [(NOW - DAY, NOW - 14 * DAY, NOW)]


@pytest.mark.parametrize("after", [DAY, 14 * DAY])
def test_an_entry_that_cannot_be_erased_keeps_nothing_beside_it(
    world: World, tmp_path: Path, after: timedelta
) -> None:
    """Whatever its name: what is erased first must not depend on it."""
    folder = put(world, "req_synthetic1", *TEXTS)
    (folder / "deep").mkdir()
    (folder / "deep" / "mail.txt").write_text("x")
    (tmp_path / "outside.txt").write_text("stays")
    links = [folder / "A", folder / "deep" / "A", folder / "z"]
    for link in links:
        link.symlink_to(tmp_path / "outside.txt")
    said = cleaned(world, after, req_synthetic1=NOW)
    assert said.kept == {"folder:unsupported_entry": ("req_synthetic1",)}
    assert sorted(one for one in folder.rglob("*") if not one.is_dir()) == links
    assert (tmp_path / "outside.txt").read_text() == "stays"


@pytest.mark.parametrize("bad", ["returns", "requests"])
def test_what_the_database_refuses_keeps_no_file_and_no_other_row(world: World, bad: str) -> None:
    folder = put(world, "req_synthetic1", *TEXTS, *REST)
    said = cleaned(world, 14 * DAY, bad, req_synthetic1=NOW)
    rows = {} if bad == "requests" else {"requests": 2}
    assert said == Cleaned({"folders": 1, **rows}, {f"{bad}:failed": ()})
    assert not folder.exists()


def test_when_nobody_knows_what_ended_no_file_goes_and_it_is_said(world: World) -> None:
    folder = put(world, "req_synthetic1", *TEXTS)
    said = cleaned(world, 14 * DAY, "ends", req_synthetic1=NOW)
    assert said == Cleaned({"requests": 2}, {"folders:failed": ()})
    assert len(list(folder.iterdir())) == 4


def test_a_date_in_the_future_is_told_and_decides_nothing(world: World) -> None:
    folder = put(world, OURS, *TEXTS, at=NOW + 2 * DAY)
    assert cleaned(world, HOUR).kept == {"folder:dated_in_the_future": (OURS,)}
    assert len(list(folder.iterdir())) == 4
    assert clean(world, 3 * DAY) == {"files": 4, "requests": 2}


def test_what_the_nas_puts_into_an_empty_folder_is_no_fault(world: World) -> None:
    folder = put(world, "req_synthetic1", *TEXTS)
    (folder / "@eaDir").mkdir()
    assert clean(world, 14 * DAY, req_synthetic1=NOW) == {"requests": 2}
    assert [one.name for one in folder.iterdir()] == ["@eaDir"]


@pytest.mark.parametrize("left", ["#recycle", "LANE\nDOCUMENTS.json"])
def test_what_no_listing_shows_is_told(world: World, left: str) -> None:
    """P4 of the review of 5c4023ae4: the folder stayed, and nobody was told."""
    folder = put(world, "req_synthetic1", *TEXTS)
    (folder / "@eaDir").mkdir()
    (folder / left).mkdir()
    assert clean(world, 23 * HOUR, req_synthetic1=NOW) == {"requests": 2}
    for after, did in ((DAY, {"files": 4}), (14 * DAY, {})):
        said = cleaned(world, after, req_synthetic1=NOW)
        assert said.kept == {"folder:left_over": ("req_synthetic1",)}
        assert said.did == {**did, "requests": 2}
    assert (folder / left).exists()


def test_what_is_kept_longer_is_what_holds_no_text() -> None:
    assert set(REST) <= KEPT_LONGER and not set(TEXTS) & KEPT_LONGER


def test_the_store_erases_one_file_or_one_empty_folder(world: World) -> None:
    folder = put(world, "req_synthetic1", BRIEF)
    path = "Synthetic/Exchange/req_synthetic1"
    with pytest.raises(FileWorkspaceUnavailableError):
        world.files.erase(path)  # it is not empty
    with pytest.raises(FilesRefusal, match="version_conflict"):
        world.files.erase(f"{path}/{BRIEF}", expected_version="fv1_" + "0" * 64)
    assert (folder / BRIEF).exists()
    world.files.erase(f"{path}/{BRIEF}")
    world.files.erase(path)
    assert not folder.exists()
    with pytest.raises(FilesRefusal, match="not_found"):
        world.files.erase(path)
    with pytest.raises(FolderError, match="request_id_refused"):
        world.folder.erase_folder("../other")
