"""What has arrived in My PA and is not done yet (FAST, no database). Fictional."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from my_pa.application.daily_open_work import Folder, OpenWork
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.reports.daily_start import SourceState
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

NOW = datetime(2027, 2, 9, 8, 6, tzinfo=UTC)
#: Monday's sync.
SINCE = datetime(2027, 2, 8, 7, tzinfo=UTC)


class Counts:
    def __init__(self) -> None:
        self.open = 0
        self.reading = 0
        self.jobs = (0, 0)
        self.ink = (0, 0)
        self.held: set[str] = set()
        self.mail: tuple[tuple[str, ...], ...] = ()
        self.kinds: Collection[str] = ()

    def uploads(self, now: datetime) -> int:
        assert now == NOW
        return self.open

    def looks(self, since: datetime) -> int:
        assert since == SINCE
        return self.reading

    def work(self, since: datetime) -> tuple[int, int]:
        assert since == SINCE
        return self.jobs

    def unread_ink(self, since: datetime, kinds: Collection[str]) -> tuple[int, int]:
        assert since == SINCE
        self.kinds = kinds
        return self.ink

    def attached(self, digests: Collection[str]) -> frozenset[str]:
        return frozenset(digests) & self.held

    def mail_with_files(self, since: datetime) -> tuple[tuple[str, ...], ...]:
        assert since == SINCE
        return self.mail


class Night:
    def __init__(self, root: Path) -> None:
        self.root, self.counts = root, Counts()
        self.store = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
        (root / "Mail").mkdir()
        (root / "Meetings").mkdir()

    def write(self, path: str, minutes_ago: float, text: str = "x") -> str:
        """A file and its folder, both last changed that long before the look."""
        place = self.root / path
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_text(text)
        at = (NOW - timedelta(minutes=minutes_ago)).timestamp()
        for one in (place, place.parent):
            os.utime(one, (at, at))
        return hashlib.sha256(text.encode()).hexdigest()

    def look(self, *, everything: bool = True) -> dict[str, SourceState]:
        on = OpenWork(
            counts=self.counts,
            stores=lambda _name: self.store,
            attachments=Folder("mcp", "Mail") if everything else None,
            meetings=Folder("mcp", "Meetings") if everything else None,
            notebooks=("meeting",) if everything else (),
        )
        return {one.family: one for one in on(NOW, SINCE)}


@pytest.fixture
def night(tmp_path: Path) -> Night:
    return Night(tmp_path)


def test_what_is_switched_off_is_not_asked(night: Night) -> None:
    assert set(night.look(everything=False)) == {"files", "work"}
    seen = night.look()
    assert set(seen) == {"files", "work", "handwriting", "attachments", "transcripts"}
    assert not any(one.waiting or one.noted for one in seen.values())


def test_uploads_looks_jobs_and_ink_are_waited_for_and_stuck_ones_counted(night: Night) -> None:
    night.counts.open, night.counts.reading = 2, 1
    night.counts.jobs, night.counts.ink = (3, 7), (1, 5)
    seen = night.look()
    assert seen["files"].waiting == 2
    assert (seen["work"].waiting, seen["work"].noted) == (4, 7)
    assert (seen["handwriting"].waiting, seen["handwriting"].noted) == (1, 5)
    assert night.counts.kinds == {"meeting"}


def test_a_look_that_fails_speaks_for_its_own_family_alone(
    night: Night, monkeypatch: pytest.MonkeyPatch
) -> None:
    families = {"uploads": "files", "work": "work", "looks": "work", "unread_ink": "handwriting"}
    families |= {"mail_with_files": "attachments"}
    for method, family in families.items():
        with monkeypatch.context() as broken:

            def fails(*_: object) -> None:
                raise RuntimeError("statement timeout")

            broken.setattr(night.counts, method, fails)
            seen = night.look()
        assert [one.family for one in seen.values() if not one.completed] == [family], method


def test_attachments_are_in_when_their_folder_has_been_quiet(night: Night) -> None:
    night.counts.mail = (("AAMk-1", "AAMk-1b"), ("AAMk-2",), ("AAMk/../3", "n" * 300))
    night.write("Mail/AAMk-1b/plan.pdf", 11)
    # The second message has no folder, the third can have none: counted, not waited for.
    first = night.look()["attachments"]
    assert (first.waiting, first.noted) == (0, 2)
    night.write("Mail/AAMk-2/sheet.pdf", 9)
    second = night.look()["attachments"]
    assert (second.waiting, second.noted) == (1, 1)
    # An old folder in which one file is still being written.
    night.write("Mail/AAMk-2/sheet.pdf", 30)
    night.write("Mail/AAMk-2/second.pdf", 1)
    at = (NOW - timedelta(hours=2)).timestamp()
    os.utime(night.root / "Mail/AAMk-2", (at, at))
    assert night.look()["attachments"].waiting == 1


def test_a_new_transcript_is_waited_for_until_a_meeting_holds_it(night: Night) -> None:
    folder = "Meetings/20270208-harbor-crane"
    digest = night.write(f"{folder}/transcript.md", 400, "Harbor crane")
    night.write("Meetings/20270205-older/transcript.txt", 60 * 48, "Older")
    night.write("Meetings/20270101-long-ago/transcript.md", 5, "Outside the folders looked at")
    night.write("Meetings/_sync/transcript.md", 5, "No meeting")
    night.write("Meetings/20270208-notes-only/notes.md", 5, "No transcript")
    assert night.look()["transcripts"].waiting == 1
    # The same words in a second folder are the same transcript.
    night.write("Meetings/20270208-twice/transcript.md", 300, "Harbor crane")
    assert night.look()["transcripts"].waiting == 1
    night.counts.held = {digest}
    assert night.look()["transcripts"].waiting == 0


def test_folders_that_cannot_be_read_do_not_pass_for_quiet_ones(
    night: Night, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise FilesRefusal("path", FilesReason.UNSUPPORTED_ENTRY)

    night.counts.mail = (("AAMk-1",),)
    monkeypatch.setattr(night.store, "stat", refuse)
    monkeypatch.setattr(night.store, "list_directory", refuse)
    seen = night.look()
    assert not seen["attachments"].completed and not seen["transcripts"].completed
