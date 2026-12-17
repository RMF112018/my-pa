"""Bounded private scratch for one captured file at a time (WP-PDI-10, PLAT-20).

`ProtectedScratch.capture` writes a stream of chunks (the files workspace
store's pinned, per-chunk version-checked reads) to a new file in a private
directory (mode 0700, file 0600, created exclusively, never following a link),
hashing as it writes and refusing beyond `max_bytes`. The file is deleted when
the capture's context exits, whatever happened; files a crashed run left
behind are deleted when the scratch is composed. Nothing here writes the
workspace, and the workspace path never reaches the scratch name.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import stat
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import ScratchUnavailableError

__all__ = [
    "CaptureTooLargeError",
    "Captured",
    "ProtectedScratch",
    "ScratchUnavailableError",
    "create_private_file",
    "default_scratch_dir",
]

_PREFIX: Final = "capture-"
#: A per-document directory the extraction child works in (`document_directory`).
_DOCUMENT_PREFIX: Final = "capture-doc-"
_NAME: Final = "my-pa-pdi-extraction"


_CREATE: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


class CaptureTooLargeError(ValueError):
    """The stream ran past the capture's byte limit."""


def create_private_file(path: Path) -> int:
    """Create `path` exclusively (0600, never following a link); its open descriptor."""
    return os.open(path, _CREATE, 0o600)


@dataclass(frozen=True, slots=True)
class Captured:
    path: Path
    size: int
    sha256: str

    @property
    def directory(self) -> Path:
        return self.path.parent


def default_scratch_dir() -> Path:
    return Path(tempfile.gettempdir()) / _NAME


class ProtectedScratch:
    """One private directory holding at most the copies in flight (module docstring)."""

    def __init__(self, directory: Path | None = None, *, purge: bool = True) -> None:
        self._directory = directory if directory is not None else default_scratch_dir()
        self._prepared = False
        #: The extraction child shares the parent's directory and must not purge it.
        self._purge = purge

    @property
    def directory(self) -> Path:
        return self._directory

    def prepare(self) -> None:
        """Create (0700) or verify the directory; once, delete copies left by a crash.

        `ScratchUnavailableError` when it cannot be made or is not this user's private
        directory: the pass stops (`scratch_unavailable`) rather than blaming a source.
        """
        if self._prepared and self._directory.is_dir():
            return
        try:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            status = os.lstat(self._directory)
            if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
                raise ScratchUnavailableError
            self._directory.chmod(0o700)
            if self._purge:
                for entry in os.scandir(self._directory):
                    if not entry.name.startswith(_PREFIX):
                        continue
                    if entry.is_file(follow_symlinks=False):
                        Path(entry.path).unlink()
                    elif entry.name.startswith(_DOCUMENT_PREFIX) and entry.is_dir(
                        follow_symlinks=False
                    ):
                        shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            raise ScratchUnavailableError from None
        self._prepared = True

    def free_bytes(self) -> int | None:
        """The bytes free on the scratch's file system (`None` when it cannot be read)."""
        try:
            return shutil.disk_usage(self._directory).free
        except OSError:
            return None

    @contextmanager
    def capture(self, chunks: Iterable[bytes], *, max_bytes: int) -> Iterator[Captured]:
        self.prepare()
        path = self._directory / f"{_PREFIX}{secrets.token_hex(16)}"
        descriptor = create_private_file(path)
        try:
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(descriptor, "wb") as handle:
                for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        raise CaptureTooLargeError
                    digest.update(chunk)
                    handle.write(chunk)
            yield Captured(path=path, size=size, sha256=digest.hexdigest())
        finally:
            path.unlink(missing_ok=True)

    @contextmanager
    def document_directory(self) -> Iterator[Path]:
        """A new private (0700) directory for one document's child; removed on exit.

        The child writes its result, page images and OCR output only here, so
        removing the directory after the child ends (normally or killed) leaves
        nothing behind, whatever the child was doing when it stopped.
        """
        self.prepare()
        path = self._directory / f"{_DOCUMENT_PREFIX}{secrets.token_hex(16)}"
        try:
            path.mkdir(mode=0o700)
        except OSError:
            raise ScratchUnavailableError from None
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)

    @contextmanager
    def workfile(self, suffix: str) -> Iterator[Path]:
        """A new private empty file (0600, created exclusively) for a derived artefact."""
        self.prepare()
        path = self._directory / f"{_PREFIX}{secrets.token_hex(16)}{suffix}"
        try:
            os.close(create_private_file(path))
            yield path
        finally:
            path.unlink(missing_ok=True)
