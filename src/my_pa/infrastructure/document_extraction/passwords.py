"""The owner's document passwords, read from one private file (WP-PDI-22).

`MY_PA_PDI_EXTRACTION_PASSWORD_FILE` names a UTF-8 file of candidate passwords,
one per line: a line that is empty or starts with `#` is skipped, a trailing
`\\r` (CRLF files) is removed, and nothing else is trimmed (a password may
start or end with a space). A password that itself starts with `#` cannot be
listed.

The file is read afresh at each use (it is small) and only if it is safe:
opened without following a link and without blocking, and then it must be a
regular file owned by this process's user with no group or other permission
bits at all (`0600` or `0400`), and at most `MAX_FILE_BYTES`. Anything else is
treated as absent and logged once, by refusal code and never by content.

Nothing here logs, raises with, returns in a message or writes a password.
`fingerprint` is the one figure about the file that leaves this module: a
digest of its metadata (device, inode, size, modification and change times),
never of its contents, so the extraction service can tell that the set changed
(a `password_required` job is then tried again) without learning anything
about the passwords themselves.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import stat
from pathlib import Path
from typing import Final

__all__ = ["MAX_FILE_BYTES", "PasswordFile"]

_LOGGER: Final = logging.getLogger("my_pa.pdi.extraction")
#: The largest password file read: a list of passwords, not a document.
MAX_FILE_BYTES: Final = 64 * 1024
_OPEN: Final = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
#: The refusals already logged in this process, by `(path, code)`: each once.
_WARNED: set[tuple[str, str]] = set()


class _RefusedError(Exception):
    """The file is absent or unsafe; the closed code says why (never its content)."""


class PasswordFile:
    """The owner's candidate passwords in one private file (module docstring)."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def fingerprint(self) -> str | None:
        """A digest of the usable file's metadata, never its content; `None` if unusable."""
        try:
            descriptor = self._open()
        except _RefusedError:
            return None
        try:
            return _fingerprint(os.fstat(descriptor))
        finally:
            os.close(descriptor)

    def candidates(self) -> tuple[str, ...]:
        """The passwords, in file order without repeats; `()` when unusable."""
        try:
            descriptor = self._open()
        except _RefusedError:
            return ()
        try:
            data = _read(descriptor)
        finally:
            os.close(descriptor)
        if len(data) > MAX_FILE_BYTES:
            self._warn("too_large")
            return ()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self._warn("not_utf8")
            return ()
        found: dict[str, None] = {}
        for line in text.split("\n"):
            candidate = line.removesuffix("\r")
            if candidate and not candidate.startswith("#"):
                found.setdefault(candidate, None)
        return tuple(found)

    def _open(self) -> int:
        try:
            descriptor = os.open(self._path, _OPEN)
        except OSError as error:
            failed = {errno.ENOENT: "absent", errno.ELOOP: "symlink"}.get(error.errno or 0)
            self._warn(failed or "unreadable")
            raise _RefusedError(failed or "unreadable") from None
        unsafe: str | None
        try:
            unsafe = _unsafe(os.fstat(descriptor))
        except OSError:
            unsafe = "unreadable"
        if unsafe is not None:
            os.close(descriptor)
            self._warn(unsafe)
            raise _RefusedError(unsafe)
        return descriptor

    def _warn(self, code: str) -> None:
        key = (str(self._path), code)
        if key in _WARNED:
            return
        _WARNED.add(key)
        # The path is the operator's own setting; the code is closed. Never content.
        _LOGGER.warning(
            "pdi_password_file_refused: %s (%s): encrypted documents wait (password_required)",
            code,
            self._path,
        )


def _unsafe(status: os.stat_result) -> str | None:
    """Why an opened file may not be used (a closed code), or `None`."""
    if not stat.S_ISREG(status.st_mode):
        return "not_regular_file"
    if status.st_uid != os.geteuid():
        return "not_owned_by_process_user"
    if status.st_mode & 0o077:
        return "group_or_other_access"
    if status.st_size > MAX_FILE_BYTES:
        return "too_large"
    return None


def _read(descriptor: int) -> bytes:
    """At most one byte past `MAX_FILE_BYTES` (so a file grown since `fstat` is seen)."""
    chunks: list[bytes] = []
    left = MAX_FILE_BYTES + 1
    while left > 0:
        chunk = os.read(descriptor, left)
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def _fingerprint(status: os.stat_result) -> str:
    """16 hex digits over the file's identity and times (never its content)."""
    identity = (
        f"{status.st_dev}:{status.st_ino}:{status.st_size}:"
        f"{status.st_mtime_ns}:{status.st_ctime_ns}"
    )
    return hashlib.sha256(identity.encode("ascii")).hexdigest()[:16]
