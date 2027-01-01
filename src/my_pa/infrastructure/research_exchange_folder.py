"""MPI-DDEP 08: the request folders in the files workspace, where the researchers reach them.

A file is created and never replaced or moved here. Only the names that the exchange knows are
looked at; whatever else somebody puts there is not opened. Everything is erased for good, and not
into the workspace's trash, when `application.research_cleaning` says that its time is over.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Final

from my_pa.contracts.ports import (
    FileWorkspaceEntry,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
)
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    KEPT_LONGER,
    RESULT,
    SYNTHESIS,
    FolderError,
    Role,
    check,
    lane,
)

__all__ = ["WorkspaceExchange"]

_NAMES: Final = (
    KEPT_LONGER
    | {SYNTHESIS, BRIEF, RESULT}
    | {of(role) for of in (lane, check) for role in Role if role is not Role.SYNTHESIS}
)
#: Of folders inside a request's folder. Nobody has a reason to make even one.
_DEPTH: Final = 8
_READING: Final = re.compile(rf"READING_(?:{'|'.join(Role)})_[0-9a-f]{{12}}\.json")
_ID: Final = re.compile(r"[A-Za-z0-9_-]{8,80}")
_MOST_BYTES: Final = 4 * 1024 * 1024
_PAGE: Final = 200
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


class WorkspaceExchange:
    """`ExchangeFolder`. `root`: a folder that no other step uses."""

    def __init__(
        self,
        store: FileWorkspaceStore,
        create_only: Callable[[str, bytes], str],
        root: str,
    ) -> None:
        """`create_only`: `written`, or why not; it never replaces (`WorkspaceCopies.create`)."""
        self._store, self._create_only, self._root = store, create_only, root

    def files(self, request_id: str) -> Mapping[str, datetime]:
        return {
            one.name: _written(one)
            for one in self._entries(self._folder(request_id))
            if one.name in _NAMES and one.size is not None
        }

    def read(self, request_id: str, name: str) -> bytes:
        path = self._path(request_id, name)
        try:
            seen = self._store.stat(path)
            if seen.size is None or seen.size > _MOST_BYTES:
                raise FolderError("too_large" if seen.size else "no_file")
            reader = self._store.open_download(path, expected_version=seen.version)
            try:
                return b"".join(reader.read_range(0, reader.size))
            finally:
                reader.close()
        except FilesRefusal as refusal:
            raise FolderError(refusal.reason.value) from None

    def write_new(self, request_id: str, name: str, body: bytes) -> bool:
        said = self._create_only(self._path(request_id, name), body)
        if said not in ("written", FilesReason.EXISTS.value):
            raise FolderError(said)
        return said == "written"

    # ---- `CleanedFolder` ----------------------------------------------------------------

    def requests(self) -> Sequence[str]:
        return [
            one.name
            for one in self._entries(self._root)
            if one.kind is EntryKind.DIRECTORY and _ID.fullmatch(one.name)
        ]

    def everything(self, request_id: str) -> Mapping[str, datetime]:
        return {one.name: _written(one) for one in self._entries(self._folder(request_id))}

    def unlisted(self, request_id: str) -> bool:
        try:
            return self._store.holds_unlisted(self._folder(request_id))
        except FilesRefusal as refusal:
            raise FolderError(refusal.reason.value) from None
        except FileWorkspaceUnavailableError:
            raise FolderError("unavailable") from None

    def erase(self, request_id: str, name: str) -> None:
        self._erase(f"{self._folder(request_id)}/{name}", _DEPTH)

    def erase_folder(self, request_id: str) -> None:
        self._erase(self._folder(request_id), _DEPTH)

    def _erase(self, path: str, depth: int) -> None:
        """What cannot be erased keeps nothing beside it. The first such thing is said."""
        kept: FolderError | None = None
        try:
            if self._store.stat(path).kind is EntryKind.DIRECTORY:
                if not depth:
                    raise FolderError("too_deep")
                for one in self._entries(path):
                    try:
                        self._erase(f"{path}/{one.name}", depth - 1)
                    except FolderError as error:
                        kept = kept or error
            if kept is not None:
                raise kept
            self._store.erase(path)
        except FilesRefusal as refusal:
            if refusal.reason is not FilesReason.NOT_FOUND:  # else it is gone, as it should be
                raise FolderError(refusal.reason.value) from None
        except FileWorkspaceUnavailableError:
            raise FolderError("unavailable") from None

    def _entries(self, path: str) -> list[FileWorkspaceEntry]:
        found: list[FileWorkspaceEntry] = []
        after = None
        try:
            while True:
                page = self._store.list_directory(path, after=after, page_size=_PAGE)
                found += page.entries
                after = page.next_after
                if after is None:
                    return found
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND and not found:
                return []
            raise FolderError(refusal.reason.value) from None
        except FileWorkspaceUnavailableError:
            raise FolderError("unavailable") from None

    def _folder(self, request_id: str) -> str:
        if not _ID.fullmatch(request_id):
            raise FolderError("request_id_refused")
        return f"{self._root}/{request_id}"

    def _path(self, request_id: str, name: str) -> str:
        if name not in _NAMES and not _READING.fullmatch(name):
            raise FolderError("name_refused")
        return f"{self._folder(request_id)}/{name}"


def _written(entry: FileWorkspaceEntry) -> datetime:
    return _EPOCH + timedelta(microseconds=entry.mtime_ns // 1000)
