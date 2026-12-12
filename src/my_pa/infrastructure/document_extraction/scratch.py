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
import stat
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

__all__ = ["CaptureTooLargeError", "Captured", "ProtectedScratch", "default_scratch_dir"]

_PREFIX: Final = "capture-"
_NAME: Final = "my-pa-pdi-extraction"


class CaptureTooLargeError(ValueError):
    """The stream ran past the capture's byte limit."""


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

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory if directory is not None else default_scratch_dir()
        self._prepared = False

    @property
    def directory(self) -> Path:
        return self._directory

    def prepare(self) -> None:
        """Create (0700) or verify the directory; once, delete copies left by a crash."""
        if self._prepared and self._directory.is_dir():
            return
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        status = os.lstat(self._directory)
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
            raise PermissionError("scratch_not_private")
        self._directory.chmod(0o700)
        for entry in os.scandir(self._directory):
            if entry.name.startswith(_PREFIX) and entry.is_file(follow_symlinks=False):
                Path(entry.path).unlink()
        self._prepared = True

    @contextmanager
    def capture(self, chunks: Iterable[bytes], *, max_bytes: int) -> Iterator[Captured]:
        self.prepare()
        path = self._directory / f"{_PREFIX}{secrets.token_hex(16)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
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
    def workfile(self, suffix: str) -> Iterator[Path]:
        """A private empty file name for a derived artefact (an OCR page image)."""
        self.prepare()
        path = self._directory / f"{_PREFIX}{secrets.token_hex(16)}{suffix}"
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)
