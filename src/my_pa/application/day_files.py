"""The private files of a briefing's day, in the files workspace.

Both daily steps read whole files and write create-only ones: a file that stands is never
replaced. Every failure is a `DailyBriefHold` with a closed code.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Final

from my_pa.contracts.ports import FileWorkspaceStore, UnitOfWork
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.reports.daily_brief import DailyBriefHold
from my_pa.domain.source.registry import issue_identifier

__all__ = ["DayFiles"]

#: The most of one private file that is read.
_MOST_BYTES: Final = 4 * 1024 * 1024


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DayFiles:
    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        stores: Callable[[str], FileWorkspaceStore],
        workspace_id: str,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._stores = stores
        self._workspace_id = workspace_id

    def read(self, path: str) -> bytes | None:
        """One private file whole, or `None` when it is not there."""
        store = self._stores(self._workspace_id)
        try:
            entry = store.stat(path)
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return None
            raise DailyBriefHold("files_unavailable") from None
        if entry.size is None or entry.size > _MOST_BYTES:
            raise DailyBriefHold("file_too_large")
        try:
            reader = store.open_download(path, expected_version=entry.version)
            try:
                return b"".join(reader.read_range(0, entry.size))
            finally:
                reader.close()
        except FilesRefusal:
            raise DailyBriefHold("files_unavailable") from None

    def there(self, path: str) -> bool:
        try:
            self._stores(self._workspace_id).stat(path)
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return False
            raise DailyBriefHold("files_unavailable") from None
        return True

    def keep(self, path: str, data: bytes) -> None:
        """A new file, whole, or the same bytes already there; never another's replaced."""
        try:
            store = self._stores(self._workspace_id)
            with self._unit_of_work() as unit:
                unit.file_workspace.lock_workspace(self._workspace_id)
                try:
                    if store.stat(path, include_sha256=True).sha256 == _sha256(data):
                        return
                    raise DailyBriefHold("evidence_differs")
                except FilesRefusal as refusal:
                    if refusal.reason is not FilesReason.NOT_FOUND:
                        raise
                _folder(store, path.rpartition("/")[0])
                upload_id = issue_identifier(IdKind.FILE_UPLOAD)
                store.begin_upload(upload_id)
                try:
                    store.append_upload(upload_id, 0, (data,), limit=len(data))
                    store.publish_upload(upload_id, path, length=len(data), sha256=_sha256(data))
                finally:
                    store.discard_upload(upload_id)
        except FilesRefusal:
            raise DailyBriefHold("evidence_not_written") from None


def _folder(store: FileWorkspaceStore, path: str) -> None:
    try:
        store.mkdir(path, parents=True)
    except FilesRefusal as refusal:
        if refusal.reason is not FilesReason.EXISTS:
            raise
