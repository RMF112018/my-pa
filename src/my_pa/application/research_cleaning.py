"""MPI-DDEP 08: what a research request leaves behind, and when that is erased (the owner's rule).

Owner, 2026-12-31: full texts are deleted after 24 hours, everything else of a request after 14
days, counted from its end, however it ended. A request that nobody closed, because the exchange was
switched off, ended when its synthesis was due.

| When | In the request's folder | In the database |
|---|---|---|
| 24 hours after the end | all but `KEPT_LONGER` | the return; its copy beside the prep |
| 14 days after the end | the whole folder | the request in each place; what the reader stored |

* **The folders are listed, not remembered.** So a file that comes after the end goes, too, and so
  does the folder of a request that broke off before anybody was asked: it counts from its youngest
  file. A folder of another name is not touched.
* **Each part is erased by itself**: one file, one folder or one table that cannot be erased keeps
  nothing else, and `Cleaned.kept` says what it was, so that somebody is told.
* **What an update needs** of the first prep of a Meeting stays until the Meeting has begun.
* The rows that say that something was asked, when, and how it ended stay, without any text.
* Mail, notes, transcripts and documents of My PA are never touched, nor is a prep or a notebook.

It is switched by the folder alone, and so goes on when the exchange or the whole preparation is
switched off.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.domain.meeting.research_exchange import KEPT_LONGER, FolderError

__all__ = ["REST_KEPT", "TEXTS_KEPT", "Cleaned", "CleanedFolder", "CleaningRows", "ResearchCleaner"]

TEXTS_KEPT: Final = timedelta(hours=24)
REST_KEPT: Final = timedelta(days=14)
#: The clocks of My PA and of the files may differ by this much.
_CLOCKS_DIFFER: Final = timedelta(hours=1)
#: The name of a folder that this program makes (`research_request.exchange_name`).
_OURS: Final = re.compile(r"req_[0-9a-f]{32}-[1-9][0-9]*")


class CleanedFolder(Protocol):
    def requests(self) -> Sequence[str]:
        """The names of the folders that are there."""
        ...

    def everything(self, request_id: str) -> Mapping[str, datetime]:
        """Every name in this folder, whoever put it there, and when it was last written."""
        ...

    def unlisted(self, request_id: str) -> bool:
        """Whether something is in it that `everything` does not show and nobody can erase."""
        ...

    def erase(self, request_id: str, name: str) -> None:
        """For good; a folder with all that is in it. `FolderError`: something is still there."""
        ...

    def erase_folder(self, request_id: str) -> None:
        """All of it that can be erased. `FolderError`: something is still there."""
        ...


class CleaningRows(Protocol):
    def ends(self, request_ids: Collection[str]) -> Mapping[str, datetime]:
        """Those that were asked, and when each ended. One that is open ends when its synthesis is
        due."""
        ...

    def parts(
        self, texts_before: datetime, rest_before: datetime, now: datetime
    ) -> Mapping[str, Callable[[], int]]:
        """What erases the rows of each kind that ended before then, and counts them."""
        ...


@dataclass(frozen=True, slots=True)
class Cleaned:
    """`did`: how many of what were erased. `kept`: why something is still there that should be
    gone, and of which requests."""

    did: Mapping[str, int]
    kept: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class ResearchCleaner:
    rows: CleaningRows
    folder: CleanedFolder
    clock: Callable[[], datetime]

    def run(self) -> Cleaned:
        now = self.clock()
        did: Counter[str] = Counter()
        kept: defaultdict[str, list[str]] = defaultdict(list)
        # First of all the files: they hold the most, and need no right in the database.
        try:
            names = self.folder.requests()
            ends = self.rows.ends(names) if names else {}
        except Exception as error:
            kept[_why("folders", error)] = []
        else:
            for name in names:
                if name in ends or _OURS.fullmatch(name):
                    try:
                        self._folder(name, ends.get(name), now, did, kept)
                    except Exception as error:
                        kept[_why("folder", error)].append(name)
        for part, forget in self.rows.parts(now - TEXTS_KEPT, now - REST_KEPT, now).items():
            try:
                did[part] += forget()
            except Exception as error:
                kept[_why(part, error)] = []
        return Cleaned(
            {what: many for what, many in sorted(did.items()) if many},
            {why: tuple(names) for why, names in sorted(kept.items())},
        )

    def _folder(
        self,
        name: str,
        ended: datetime | None,
        now: datetime,
        did: Counter[str],
        kept: Mapping[str, list[str]],
    ) -> None:
        files = self.folder.everything(name)
        if ended is None:  # nobody asked for it, or not yet: then its files are only minutes old
            if any(at > now + _CLOCKS_DIFFER for at in files.values()):
                # Its age is not known. A person looks, rather than that a clock decides.
                raise FolderError("dated_in_the_future")
            if not files:
                return
            ended = max(files.values())
        if now - ended >= TEXTS_KEPT and self.folder.unlisted(name):
            kept[_why("folder", FolderError("left_over"))].append(name)
        if now - ended >= REST_KEPT:
            try:
                self.folder.erase_folder(name)
            except FolderError:
                # The NAS puts an index of its own into a folder, which no listing shows and which
                # may outlive the files. A folder with nothing else in it holds nothing. What else
                # no listing shows was said above.
                if self.folder.everything(name):
                    raise
            else:
                did["folders"] += 1
        elif now - ended >= TEXTS_KEPT:
            for file in sorted(files.keys() - KEPT_LONGER):
                try:
                    self.folder.erase(name, file)
                    did["files"] += 1
                except Exception as error:
                    if name not in (names := kept[_why("folder", error)]):
                        names.append(name)


def _why(part: str, error: Exception) -> str:
    """A closed word: no text of an exception, which may hold a path or a row."""
    return f"{part}:{error.reason if isinstance(error, FolderError) else 'failed'}"
