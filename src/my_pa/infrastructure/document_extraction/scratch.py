"""Bounded private scratch for one captured file at a time (WP-PDI-10, PLAT-20).

`ProtectedScratch.capture` writes a stream of chunks (the files workspace
store's pinned, per-chunk version-checked reads) to a new file in a private
directory (mode 0700, file 0600, created exclusively, never following a link),
hashing as it writes and refusing beyond `max_bytes`. The file is deleted when
the capture's context exits, whatever happened; files a crashed run left
behind are deleted when the scratch is composed. Nothing here writes the
workspace, and the workspace path never reaches the scratch name.

WP-PDI-20e corrective 2: a document read over many passes is copied once.
`kept` keeps a verified copy per job (named by an opaque job token and the
source's version and size, never its path) across passes; a copy whose bytes
did not hash to the job's digest is never kept. Kept copies are removed when
the job settles (`release`), when its source changes (a new version token
replaces the old copy), when another document needs the room (`ensure_room`,
oldest first) and when untouched for `KEPT_MAX_AGE_SECONDS`.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import stat
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import (
    MEMORY_FILESYSTEMS,
    ScratchUnavailableError,
    memory_file_cap,
)

__all__ = [
    "KEPT_MAX_AGE_SECONDS",
    "MEMORY_FILESYSTEMS",
    "CaptureTooLargeError",
    "Captured",
    "ProtectedScratch",
    "ScratchUnavailableError",
    "create_private_file",
    "default_scratch_dir",
    "memory_file_cap",
    "mount_fstype",
]

_PREFIX: Final = "capture-"
#: A per-document directory the extraction child works in (`document_directory`).
_DOCUMENT_PREFIX: Final = "capture-doc-"
_NAME: Final = "my-pa-pdi-extraction"
#: A copy kept across passes (`kept`): not purged when the scratch is composed.
_KEPT_PREFIX: Final = "kept-"
#: The record beside a kept copy: its verified digest, size, mtime and inode.
_META: Final = ".meta"
#: A kept copy untouched this long is removed (a job never resumed).
KEPT_MAX_AGE_SECONDS: Final = 24 * 3600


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


# --- a scratch in memory (WP-PDI-20e corrective 3) -------------------------------------

_MOUNTINFO: Final = Path("/proc/self/mountinfo")
#: cgroup v2, then v1: the container's memory limit.
_CGROUP_LIMITS: Final = (
    Path("/sys/fs/cgroup/memory.max"),
    Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
)


def _unescape(field: str) -> str:
    """A `mountinfo` path field (`\\040` for a space, and so on)."""
    out, at = [], 0
    while at < len(field):
        if field[at] == "\\" and field[at + 1 : at + 4].isdigit():
            out.append(chr(int(field[at + 1 : at + 4], 8)))
            at += 4
        else:
            out.append(field[at])
            at += 1
    return "".join(out)


def mount_fstype(path: Path, mountinfo: str) -> str | None:
    """The file system type of the mount holding `path` (the longest mount point
    containing it), from `/proc/self/mountinfo` text; `None` when none matches."""
    best: tuple[int, str] | None = None
    target = str(path)
    for line in mountinfo.splitlines():
        head, sep, tail = line.partition(" - ")
        fields = head.split()
        if not sep or len(fields) < 5 or not tail.split():
            continue
        point = _unescape(fields[4])
        inside = target == point or target.startswith(point.rstrip("/") + "/")
        if inside and (best is None or len(point) > best[0]):
            best = (len(point), tail.split()[0])
    return None if best is None else best[1]


def _cgroup_memory() -> int | None:
    for path in _CGROUP_LIMITS:
        try:
            value = path.read_text().strip()
        except OSError:
            continue
        if value.isdigit() and int(value) < 1 << 62:  # v1 reports "no limit" as a huge number
            return int(value)
        return None  # "max": no limit
    return None


class ProtectedScratch:
    """One private directory holding at most the copies in flight (module docstring)."""

    def __init__(self, directory: Path | None = None, *, purge: bool = True) -> None:
        self._directory = directory if directory is not None else default_scratch_dir()
        self._prepared = False
        #: The extraction child shares the parent's directory and must not purge it.
        self._purge = purge
        #: Kept copies made and reused by this scratch (`kept`, corrective 2).
        self.copied = 0
        self.reused = 0
        #: Kept copies hashed again on reuse (changed since recorded, corrective 3).
        self.rehashed = 0
        self._memory: tuple[str, int | None, int | None] | None = None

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

    def memory_backed(self) -> tuple[str, int | None, int | None] | None:
        """`(fstype, file system bytes, cgroup memory bytes)` when the scratch is in
        memory (`tmpfs`/`ramfs`), else `None`; probed once (corrective 3)."""
        if self._memory is None:
            try:
                self.prepare()
                fstype = mount_fstype(self._directory.resolve(), _MOUNTINFO.read_text())
                status = os.statvfs(self._directory)
                size = status.f_blocks * status.f_frsize
            except (OSError, ScratchUnavailableError):
                fstype, size = None, None
            self._memory = (fstype or "", size, _cgroup_memory())
        fstype, size, cgroup = self._memory
        return (fstype, size, cgroup) if fstype in MEMORY_FILESYSTEMS else None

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

    # --- copies kept across passes (WP-PDI-20e corrective 2) -----------------------
    #
    # A kept copy is `kept-<job>-<version>` with a record beside it,
    # `kept-<job>-<version>.meta`: the digest it was verified to, and the size,
    # modification time and inode it had then (corrective 3). A copy whose file
    # still matches its record is reused as is; one that does not is hashed
    # again, and reused only if it still hashes to the job's digest (else it is
    # removed and the source copied again). The record's own modification time
    # is the copy's last use (expiry, eviction order).

    def _kept_stems(self, prefix: str) -> dict[str, list[Path]]:
        """Kept copies (and records) by stem, for stems starting `kept-<prefix>`."""
        stems: dict[str, list[Path]] = {}
        try:
            entries = list(os.scandir(self._directory))
        except OSError:
            return stems
        for entry in entries:
            if not entry.name.startswith(_KEPT_PREFIX + prefix):
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            stems.setdefault(entry.name.removesuffix(_META), []).append(Path(entry.path))
        return stems

    def _drop(self, paths: Iterable[Path]) -> None:
        for path in paths:
            path.unlink(missing_ok=True)

    def _kept_path(self, job: str, version: str) -> Path:
        if not (job.isalnum() and version.isalnum()):
            raise ValueError("kept tokens are opaque alphanumerics")
        return self._directory / f"{_KEPT_PREFIX}{job}-{version}"

    def _last_use(self, stem: str) -> float:
        try:
            return os.lstat(self._directory / f"{stem}{_META}").st_mtime
        except OSError:
            return 0.0  # no record: never verified, the first to go

    def _record(self, path: Path, sha256: str) -> None:
        status = os.lstat(path)
        meta = Path(f"{path}{_META}")
        meta.unlink(missing_ok=True)
        descriptor = create_private_file(meta)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(f"{sha256} {status.st_size} {status.st_mtime_ns} {status.st_ino}\n")

    def _verified(self, path: Path, size: int, sha256: str) -> bool:
        """Whether the kept copy is this job's bytes (the record, else a re-hash)."""
        try:
            status = os.lstat(path)
            fields = Path(f"{path}{_META}").read_text().split()
        except (OSError, UnicodeDecodeError):
            fields, status = [], None
        if status is None or not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid():
            return False
        if status.st_size != size:
            return False
        if fields == [sha256, str(size), str(status.st_mtime_ns), str(status.st_ino)]:
            return True
        # Changed since it was recorded (or no record): trusted only if it hashes.
        self.rehashed += 1
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
        except OSError:
            return False
        if digest.hexdigest() != sha256:
            return False
        self._record(path, sha256)
        return True

    def _expire(self) -> None:
        cutoff = time.time() - KEPT_MAX_AGE_SECONDS
        for stem, paths in self._kept_stems("").items():
            if self._last_use(stem) < cutoff:
                self._drop(paths)

    def ensure_room(self, job: str, version: str, size: int, headroom: int) -> bool:
        """Whether this job's copy fits with `headroom` to spare.

        Its own kept copy needs no room; otherwise other jobs' kept copies are
        removed, oldest first, until it fits. `True` when free space is unknown.
        """
        self.prepare()
        self._expire()
        path = self._kept_path(job, version)
        if self._holds_size(path, size):
            return True  # its own copy (`kept` verifies its bytes before reuse)
        for paths in self._kept_stems(f"{job}-").values():
            self._drop(paths)  # the source changed: never kept twice
        others = sorted(
            (self._last_use(stem), paths) for stem, paths in self._kept_stems("").items()
        )
        while True:
            free = self.free_bytes()
            if free is None or free >= size + headroom:
                return True
            if not others:
                return False
            self._drop(others.pop(0)[1])

    @staticmethod
    def _holds_size(path: Path, size: int) -> bool:
        try:
            return os.lstat(path).st_size == size
        except OSError:
            return False

    @contextmanager
    def kept(
        self,
        job: str,
        version: str,
        chunks: Iterable[bytes],
        *,
        max_bytes: int,
        size: int,
        sha256: str,
    ) -> Iterator[Captured]:
        """This job's copy, made once (`chunks` read only then) and kept for its next pass.

        A copy is kept only when its bytes are `size` long and hash to `sha256`;
        otherwise it is yielded as read (the caller sees the change) and deleted.
        A kept copy is reused only while it is still those bytes (`_verified`).
        """
        self.prepare()
        path = self._kept_path(job, version)
        if self._verified(path, size, sha256):
            os.utime(f"{path}{_META}")
            self.reused += 1
            yield Captured(path=path, size=size, sha256=sha256)
            return
        for paths in self._kept_stems(f"{job}-").values():
            self._drop(paths)  # an older version, or a copy that is not these bytes
        with self.capture(chunks, max_bytes=max_bytes) as captured:
            if captured.size != size or captured.sha256 != sha256:
                yield captured
                return
            captured.path.replace(path)
        self._record(path, sha256)
        self.copied += 1
        yield Captured(path=path, size=size, sha256=sha256)

    def release(self, job: str) -> None:
        """Remove this job's kept copy (settled, failed, claim lost, or source gone)."""
        if not job.isalnum():
            raise ValueError("kept tokens are opaque alphanumerics")
        for paths in self._kept_stems(f"{job}-").values():
            self._drop(paths)

    def sweep(self, prefix: str, live: Iterable[str]) -> int:
        """Remove kept copies under `prefix` (one principal's) of jobs not in `live`."""
        if not prefix.isalnum():
            raise ValueError("kept tokens are opaque alphanumerics")
        keep = frozenset(live)
        removed = 0
        for stem, paths in self._kept_stems(prefix).items():
            job = stem.removeprefix(_KEPT_PREFIX).split("-", 1)[0]
            if job not in keep:
                self._drop(paths)
                removed += 1
        return removed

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
