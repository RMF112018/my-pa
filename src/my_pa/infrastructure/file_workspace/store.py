"""The contained filesystem store of one file workspace root (ADR-019, WP3).

The frozen input is `docs/architecture/files-workspace-contract.md`. Unlike the
managed byte store, this store *does* take paths -- the workspace is a tree a
person browses -- so containment cannot come from the absence of a path
parameter. It comes from four layers instead:

* **Validation before I/O.** Every path argument is re-validated here with
  `domain.files.paths.parse_path` (section 3: relative, no empty, `.` or `..`
  component, no control character or backslash, bounded, no reserved name),
  even when the caller already did, because a `WorkspacePath` can be built
  directly. Nothing touches the filesystem until that has passed.
* **Directory-anchored resolution.** The root is opened by name and its
  `(st_dev, st_ino)` compared with the construction-time observation; every
  component below it is `lstat`ed with `follow_symlinks=False` and opened
  `O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK` relative to the descriptor above it.
  Every later syscall (`openat`, `linkat`, `renameat`, `unlinkat`, `mkdirat`)
  names one leaf relative to a held descriptor, so a component swapped for a
  link after the walk cannot redirect it.
* **Kind checks at the leaf.** A symlink, FIFO, socket or device anywhere on a
  path is `unsupported_entry`. A leaf is opened `O_NOFOLLOW | O_NONBLOCK` (a FIFO
  never blocks the open) and the descriptor is `fstat`ed: it must still be a
  regular file with the version token observed by `lstat`, or the read is
  refused.
* **No overwrite as a property of the syscall where one exists.** A file is
  moved by `linkat` (which fails on an existing name) then `unlinkat`, with the
  inode identity verified on both names; a replacement keeps the current inode
  under `.my-pa/versions/<fwver id>` by `linkat` and then `renameat`s the new
  content over the name, so readers never see the path absent.

**The control directory** `<root>/.my-pa/{staging,versions,trash}` lives inside
the root because a rename across bind mounts fails with `EXDEV`. It is created
lazily at mode 0700 through descriptors, is unreachable through the API (`.my-pa`
is a reserved name at every depth) and is omitted from listing and search.

**What this does not close, stated rather than implied away (contract section
5, FW-D04, trim T10).** The per-workspace PostgreSQL advisory lock (WP5)
serializes the product's own mutations only. Against a writer outside the
product (SMB, DSM, a shell) the store re-reads the fingerprint immediately
before each rename and refuses a drift as `external_change_detected`, but the
interval between that re-read and the syscall cannot be closed with the
standard library: there is no `renameat2(RENAME_NOREPLACE | RENAME_EXCHANGE)`.
Concretely:

* a directory move, a directory restore and a directory copy's final rename
  check that the destination is absent and then `rename`; POSIX `rename` onto
  an *empty* directory created in that interval replaces it;
* a file published over an existing name (`write_text`, `publish_upload` with
  `expected_version`) links the observed inode into `versions` and then
  `rename`s over the name; a replacement of the name in that interval is
  overwritten (its bytes are lost; the preserved preimage is still the
  observed one, because the link's identity is verified);
* an in-place edit of a file between its fingerprint re-read and the link is
  carried into the preimage, since a fingerprint is not a content hash;
* a directory's token moves only when its direct children change, so a change
  deeper in a trashed tree does not refuse its restore;
* when hard links are unsupported (`EPERM`, `ENOTSUP`, `EMLINK`), a file move
  falls back to check-absent-then-`rename`, with the same interval; the source
  is re-proved the observed regular file before the rename and the moved entry
  after it, and anything else that was moved is renamed back and refused;
* a directory's identity across a move is its inode plus its type only, so on
  ext4 a directory swapped in after the re-check that reuses the observed
  inode number could be moved instead (it stays inside the root).

A file's identity across an unlink is never the inode number alone: ext4
reuses a freed number at once, so a name unlinked and replaced can come back
with the observed `st_ino`.
A file's identity is its inode plus its type, size and `st_mtime_ns`, which a
link or rename leaves unchanged.

A drift detected *after* a successful link is reported as
`external_change_detected` and the link is rolled back: the new name was absent
(or `linkat` would have failed `EEXIST`), so what it holds was made by this
call, and it is unlinked when its inode is the one the source name holds now
(the source was swapped before the link) or the observed one (the link holds
the observed inode, whether the source was then swapped or vanished). Only
when the link named a replacement that the source name no longer holds (it
vanished, or was swapped again), so the link's identity cannot be proved, is
the new name left in place. If a replacement's final
rename fails after the preimage link was made, the preimage stays under
`versions/<id>` unrecorded -- an orphan named by the id the caller minted; when
the preimage was renamed there instead (no hard links), it is renamed back to
the path, best effort, so the path is not left absent.

**Bulk publications (`publication=`) never lose another writer's bytes.** Their
replacement never renames over a name: the observed file is hard-linked into
`versions/<preimage id>`, the staged object is exchanged with the name in one
call (`renameatx_np(RENAME_SWAP)`, `renameat2(RENAME_EXCHANGE)`), and what came
out is examined. A volume that cannot exchange names (btrfs on DSM's 4.4 kernel)
does it in two renames that do not overwrite: the old object out to
`versions/.install-<id>.out`, then the new one in (owner decision 2026-12-26).
Between them the name is absent; a failure or `recover_upload` puts it back. The
observed file coming out is success. Anything else is a writer outside the
product that changed the name after the last re-check: its object is *not* put
back (a put-back moves its version token, so it would not be preservation; owner
decision 2026-12-22). It is kept, single-named and unedited, as
`versions/<displaced id>`, and the call raises `ExternalChangeDisplaced` naming
the preimage, the displaced version and the installed one, so the item settles
as a conflict and nothing is credited as applied. A directory, symlink or
special file found there is kept the same way and reported by kind
(`displaced_kind`): it is never a readable version. A failed sync or cleanup
after the exchange never hides that outcome. POSIX has no compare-and-exchange,
so that interval cannot be closed; what it can no longer do is lose bytes. A
process that dies between the exchange and the examination leaves the displaced
object under `versions/.install-<id>`, never unlinked. A filesystem without hard
links or either kind of rename is refused before the file is touched, and a
create without a link or an exclusive rename likewise. The version returned is
read from the descriptor held since staging, never from the name alone. Which
kind an upload is, is part of its staging name (`_PUBLICATION_SUFFIX`), not an
argument a caller may omit.

**Hard links.** A regular file with `st_nlink > 1` may be a host hard link to a
file outside the root, so its bytes are never read out: preview, download,
`include_sha256`, copy and a directory copy containing one are refused
`unsupported_entry`, as in the repository's other contained stores. It is still
listed and `stat`ed as kind `file` (section 4 kinds are by file type). The
store's own links are transient within one call (a move's link-then-unlink, a
publish's link-then-unlink, a replacement's preimage link before the rename
over the name), so a read racing a product mutation may see `unsupported_entry`
for that instant; the advisory lock does not cover reads.

**Modes.** Files waiting under `.my-pa/staging` are created 0600 and given the
published mode (`0666 & ~umask`, the umask read once at construction) by `fchmod`
just before publication, and a refused publication puts a still-staged upload back
to 0600 (best effort). Where the workspace root is writable by its group, so is
every new file and folder, and it is given to that group: the root says who shares
the workspace, because the folders in it are mostly the service's own. A file that
has a Synology ACL and goes to a folder with one is never given a mode: that would
end its ACL, and with it the file follows the entries of that folder. A staged name
with `st_nlink > 1`, or one whose opened inode is not the one `lstat` observed,
is never sized or written (`unsupported_entry`);
discarding it only unlinks the staging name. A preimage under `versions` keeps
the mode the user file had. The control directories are created 0700 but are
not re-checked for group or other write bits: on the NAS their effective access
is the share ACL.

**Not here.** The advisory lock, idempotency receipts, version and trash rows,
tickets and audit are WP4/WP5. Nothing here reads a clock, a row or the
network, and no message, `repr` or exception chain this module raises names a
host path: every `OSError` is translated `from None` into a section 7
`FilesRefusal` or a `FileWorkspaceUnavailableError`.
"""

from __future__ import annotations

import codecs
import ctypes
import errno
import fcntl
import hashlib
import logging
import os
import secrets
import shutil
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from stat import S_IMODE, S_ISDIR, S_ISREG
from typing import Final, NoReturn

from my_pa.contracts.ports import (
    FileWorkspaceBusyError,
    FileWorkspaceEntry,
    FileWorkspacePage,
    FileWorkspacePreview,
    FileWorkspacePublication,
    FileWorkspaceReader,
    FileWorkspaceRootError,
    FileWorkspaceStore,
    FileWorkspaceTrashing,
    FileWorkspaceUnavailableError,
)
from my_pa.domain.files.errors import FilesArgumentError, FilesRefusal
from my_pa.domain.files.paths import (
    WorkspacePath,
    is_reserved_name,
    parse_path,
    validate_name,
)
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    PublicationBinding,
    PublicationSupport,
    StrategyRefusal,
    UncertainInstall,
    displaced_version_id,
)
from my_pa.domain.files.publication_ledger import StorageObservation
from my_pa.domain.files.sdcc_placement import PlacementDeniedError, SDCRPlacementGate
from my_pa.domain.files.transfer import (
    TRASH_ITEM_ID_PREFIX,
    UPLOAD_ID_PREFIX,
    VERSION_ID_PREFIX,
    parse_file_id,
    validate_sha256,
)
from my_pa.domain.files.versions import EntryKind, validate_version_token, version_token
from my_pa.domain.files.vocabulary import (
    DISK_RESERVE_BYTES,
    MAX_PREVIEW_BYTES,
    MAX_SEARCH_QUERY_CHARACTERS,
    MAX_WRITE_TEXT_BYTES,
    PAGE_SIZE,
    SEARCH_WALK_MAX_DEPTH,
    SEARCH_WALK_MAX_ENTRIES,
    FilesReason,
)

__all__ = ["FilesystemFileWorkspaceStore"]

#: The reserved control directory and its three children (contract section 5).
CONTROL_DIRECTORY: Final = ".my-pa"
STAGING: Final = "staging"
VERSIONS: Final = "versions"
TRASH: Final = "trash"
_CONTROL_MODE: Final = 0o700

#: Read-only, never a link, never a directory where a file is meant, and never
#: blocking on a FIFO. `O_NONBLOCK` has no effect on a regular file.
_DIRECTORY_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
#: Exclusive create, never through a final-component link.
_CREATE_FLAGS: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
#: The staging file of an upload, re-opened for a positional append.
_APPEND_FLAGS: Final = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
#: Published user content gets `0666 & ~umask` (the umask read at
#: construction), as a plain `open` would give it. Bytes waiting under
#: `.my-pa/staging` are created 0600 and given that mode by `fchmod` just
#: before publication, so a long-lived upload is private while staged.
_FILE_MODE: Final = 0o666
_STAGED_MODE: Final = 0o600
_DIRECTORY_MODE: Final = 0o777
_GROUP_READ: Final = 0o040
_GROUP_WRITE: Final = 0o020

_CHUNK_BYTES: Final = 1 << 20
#: `errno`s that mean "this filesystem will not hard-link here", where a file
#: move falls back to check-absent-then-rename (see the module docstring).
_LINK_UNSUPPORTED: Final = frozenset(
    code
    for code in (
        errno.EPERM,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        errno.EMLINK,
    )
    if code is not None
)
_NO_SPACE: Final = frozenset(
    code for code in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if code is not None
)
_NOT_A_DIRECTORY_OR_LINK: Final = frozenset({errno.ELOOP, errno.ENOTDIR, errno.EMLINK})
#: What `rename` answers when its destination appeared after the absence check
#: (a non-empty directory, or a kind it cannot replace): `exists`, not `unavailable`.
_RENAME_TARGET_TAKEN: Final = frozenset(
    {errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR}
)
#: A staged upload of a bulk publication carries its origin in its own name.
_PUBLICATION_SUFFIX: Final = ".publication"
#: The index that DSM keeps in any folder, in small letters. It holds no text of a file.
_NAS_INDEX: Final = "@eadir"
#: Where DSM answers for a file's ACL; without one the answer is "not supported".
_ACL_ATTRIBUTES: Final = ("system.syno_acl_self", "system.syno_acl_inherit")
#: Under `versions`: the name a publication's object is exchanged through.
_SLOT_PREFIX: Final = ".install-"
#: The empty file `_can_exchange` asks with, beside its slot.
_PROBE_SUFFIX: Final = ".probe"
#: What a replacement moved out of the path, beside its slot (no exchange here).
_OUT_SUFFIX: Final = ".out"
#: `renameatx_np` (macOS) and `renameat2` (Linux) flags: exclusive, exchange.
_EXCLUSIVE, _EXCHANGE = (0x4, 0x2) if sys.platform == "darwin" else (0x1, 0x2)
#: A mount or directory this process may not write.
_READ_ONLY: Final = frozenset({errno.EROFS, errno.EACCES, errno.EPERM})
_RENAME_UNSUPPORTED: Final = frozenset(
    {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS}
)
_ASCII_FOLD: Final = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _platform_supported() -> bool:
    """Whether every descriptor-relative call this module makes exists here.

    Checked at construction and refused rather than degraded: a platform that
    cannot resolve relative to a descriptor cannot hold the containment.
    """
    return (
        all(
            call in os.supports_dir_fd
            for call in (os.open, os.stat, os.mkdir, os.rename, os.link, os.unlink, os.rmdir)
        )
        and os.stat in os.supports_follow_symlinks
        and os.link in os.supports_follow_symlinks
        and os.listdir in os.supports_fd
        and os.statvfs in os.supports_fd
        and bool(getattr(shutil.rmtree, "avoids_symlink_attacks", False))
        and hasattr(os, "pread")
        and hasattr(os, "pwrite")
    )


_LOG: Final = logging.getLogger("my_pa.files.store")

#: Linux reports the umask here (`Umask:`, since 4.7) without changing it.
_PROC_STATUS: Final = Path("/proc/self/status")


def _process_umask() -> int:
    """The process umask, read once at construction.

    On Linux it is read from `/proc/self/status`. Elsewhere (or when that line
    is missing or malformed) `umask` can only be read by setting it, so it is
    set to the stricter 0o077 for that instant and put straight back: a file
    another thread creates in that instant is more private, never less. The
    store is therefore constructed at composition, before worker threads start.
    """
    with suppress(OSError, UnicodeDecodeError, ValueError):
        for line in _PROC_STATUS.read_text(encoding="ascii").splitlines():
            if line.startswith("Umask:"):
                return int(line.removeprefix("Umask:").strip(), 8) & 0o777
    current = os.umask(0o077)
    os.umask(current)
    return current


def _has_folder_acl(descriptor: int) -> bool:
    """Whether a Synology ACL governs this object, so that its mode bits do not.

    The entries it inherits are those of the folder it is in now, also after a
    rename or a link. A `chmod` ends that for good, and nothing here can undo it,
    so only a plain "not supported" means that there is none.
    """
    ask: Callable[[int, str], bytes] | None = getattr(os, "getxattr", None)  # Linux only
    if ask is None:
        return False
    for name in _ACL_ATTRIBUTES:
        try:
            ask(descriptor, name)
        except OSError as error:
            if error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                continue
        return True
    return False


@dataclass(frozen=True, slots=True)
class _Access:
    """What a new object gets where it is going."""

    file_mode: int
    directory_mode: int
    #: The group the workspace is shared with, which may write; `None` if it is not.
    group: int | None
    #: Whether the folder it goes to is under an ACL.
    under_acl: bool


def _in_group(descriptor: int, status: os.stat_result, group: int) -> bool:
    if status.st_gid == group:
        return True
    try:
        os.fchown(descriptor, -1, group)
    except OSError:  # not a group of the service: write access would go to another one
        return False
    return True


def _publishable(descriptor: int, access: _Access) -> None:
    """Give a new object its published mode, best effort; an ACL that goes on is kept."""
    with suppress(OSError):
        governed = _has_folder_acl(descriptor)
        if governed and access.under_acl:
            return
        status = os.fstat(descriptor)
        mode = access.file_mode
        if S_ISDIR(status.st_mode):  # `mkdir` gave it its mode, unless an ACL did
            mode = access.directory_mode if governed else S_IMODE(status.st_mode)
        if access.group is not None and _in_group(descriptor, status, access.group):
            mode |= _GROUP_WRITE
        if mode != S_IMODE(status.st_mode):
            os.fchmod(descriptor, mode)


def _mounted_read_only(descriptor: int) -> bool:
    """Whether the kernel reports the descriptor's mount read-only (`ST_RDONLY`)."""
    return bool(os.fstatvfs(descriptor).f_flag & os.ST_RDONLY)


def _unavailable() -> FileWorkspaceUnavailableError:
    return FileWorkspaceUnavailableError("the file workspace operation could not be completed")


def _refuse(field: str, reason: FilesReason) -> FilesRefusal:
    return FilesRefusal(field, reason)


@contextmanager
def _translated() -> Iterator[None]:
    """Turn any escaping `OSError` into a path-free refusal (`from None`).

    An `OSError` of `os.open(root)` carries the host path in its `filename`.
    A context manager cannot drop the implicit `__context__` of what it
    raises, so the original error is scrubbed of its file names before the
    replacement is raised with its chain suppressed: neither a formatted
    traceback nor a walk of `__context__` can reach the host path.
    """
    try:
        yield
    except OSError as error:
        error.filename = None
        error.filename2 = None
        if error.errno in _NO_SPACE:
            raise _refuse("workspace", FilesReason.QUOTA) from None
        raise _unavailable() from None


def _rename_at(flag: int, source: int, name: str, target: int, target_name: str) -> None:
    """One flagged rename between held directories; `ENOSYS` where libc has none."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        call = libc.renameatx_np if sys.platform == "darwin" else libc.renameat2
    except AttributeError:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS)) from None
    call.argtypes = (
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint
    )  # fmt: skip
    call.restype = ctypes.c_int
    if call(source, os.fsencode(name), target, os.fsencode(target_name), flag) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _kind(mode: int) -> EntryKind:
    if S_ISREG(mode):
        return EntryKind.FILE
    if S_ISDIR(mode):
        return EntryKind.DIRECTORY
    return EntryKind.OTHER


def _token(status: os.stat_result) -> str:
    return version_token(
        dev=status.st_dev,
        ino=status.st_ino,
        kind=_kind(status.st_mode),
        size=status.st_size,
        mtime_ns=status.st_mtime_ns,
        ctime_ns=status.st_ctime_ns,
    )


def _hard_linked(status: os.stat_result) -> bool:
    """A regular file with another name: perhaps a host hard link to a file outside the root.

    Its bytes are never read out (`unsupported_entry`), as in every other
    contained store of the repository. It is still listed as kind `file`
    (section 4 kinds are by file type, and the version token is unchanged).
    """
    return S_ISREG(status.st_mode) and status.st_nlink > 1


def _same_inode(one: os.stat_result, other: os.stat_result) -> bool:
    return (one.st_dev, one.st_ino) == (other.st_dev, other.st_ino)


def _same_file(status: os.stat_result, observed: os.stat_result) -> bool:
    """`status` is the observed regular file, not merely an inode with its number.

    `(st_dev, st_ino)` alone is not an identity across an unlink: ext4 (the
    Linux CI runner's `/tmp`, and a typical NAS volume) hands a freed inode
    number straight to the next allocation in the same directory, so a file
    unlinked and replaced by a symlink or directory can come back with the
    observed number. APFS allocates inode numbers monotonically and never shows
    this. The file type, size and `st_mtime_ns` are compared too: `linkat` and
    `renameat` change `st_nlink` and `st_ctime` but never these, while a
    different object reusing the number would have to match all of them.
    """
    return (
        S_ISREG(status.st_mode)
        and _same_inode(status, observed)
        and status.st_size == observed.st_size
        and status.st_mtime_ns == observed.st_mtime_ns
    )


def _entry(
    path: str, name: str, status: os.stat_result, sha256: str | None = None
) -> FileWorkspaceEntry:
    kind = _kind(status.st_mode)
    return FileWorkspaceEntry(
        path=path,
        name=name,
        kind=kind,
        size=status.st_size if kind is EntryKind.FILE else None,
        mtime_ns=status.st_mtime_ns,
        ctime_ns=status.st_ctime_ns,
        version=_token(status),
        sha256=sha256,
    )


def _addressable(name: str) -> bool:
    """Whether a directory entry can be named through the API (listing omits the rest).

    Reserved names (section 3 rule 5) and names no request could spell -- not
    UTF-8 (surfaced by `listdir` as lone surrogates), a control character, a
    backslash -- are omitted.
    """
    try:
        validate_name(name, "name")
    except FilesRefusal:
        return False
    return True


def _name_bytes(name: str) -> bytes:
    return name.encode("utf-8")


def _names(directory: int) -> list[str]:
    """A directory's addressable entry names, sorted by their UTF-8 bytes."""
    listed = os.listdir(directory)
    return sorted((name for name in listed if _addressable(name)), key=_name_bytes)


def _copyable_names(directory: int) -> list[str]:
    """`_names`, but a name no request could spell refuses the copy (`unsupported_entry`).

    A directory copy must not silently drop part of the tree. Reserved names
    (section 3 rule 5: the control directory and the NAS's own `@eaDir`,
    `#recycle`, `#snapshot` metadata) stay omitted, as listing and search omit
    them; a non-UTF-8 name, a control character or a backslash refuses.
    """
    names: list[str] = []
    for name in os.listdir(directory):
        if is_reserved_name(name):
            continue
        if not _addressable(name):
            raise _refuse("path", FilesReason.UNSUPPORTED_ENTRY)
        names.append(name)
    return sorted(names, key=_name_bytes)


def _bounded_int(value: object, field: str, low: int, high: int | None = None) -> int:
    if type(value) is not int:
        raise FilesArgumentError(field, "type")
    if value < low or (high is not None and value > high):
        raise FilesArgumentError(field, "bounds")
    return value


def _file_id(value: object, prefix: str, field: str) -> str:
    parsed = parse_file_id(value, prefix)
    if parsed is None:
        raise FilesArgumentError(field, "pattern")
    return parsed


def _comparable(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return Path(path).absolute()


def _overlaps(one: Path, other: Path) -> bool:
    return one == other or one.is_relative_to(other) or other.is_relative_to(one)


def _close(descriptor: int) -> None:
    with suppress(OSError):
        os.close(descriptor)


def _hash_descriptor(descriptor: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    length = 0
    position = 0
    while True:
        chunk = os.pread(descriptor, _CHUNK_BYTES, position)
        if not chunk:
            return length, digest.hexdigest()
        digest.update(chunk)
        length += len(chunk)
        position += len(chunk)


def _write_all(descriptor: int, data: bytes, position: int) -> int:
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.pwrite(descriptor, view[written:], position + written)
    return position + written


class _HeldFile(FileWorkspaceReader):
    """A regular file held open, bound to the version observed when it was opened."""

    def __init__(self, descriptor: int, status: os.stat_result) -> None:
        self._descriptor: int | None = descriptor
        self.size = status.st_size
        self.version = _token(status)

    def __enter__(self) -> _HeldFile:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _checked(self) -> int:
        if self._descriptor is None:
            raise _unavailable()
        with _translated():
            status = os.fstat(self._descriptor)
            # `st_nlink == 0`: the held inode was unlinked or renamed over. Its
            # token can survive that when the ctime clock is coarse (Linux
            # before 6.13), so the link count is checked as well. A live file
            # has at least one link; the store's own transient links only
            # raise the count.
            if status.st_nlink == 0 or _token(status) != self.version:
                raise _refuse("version", FilesReason.EXTERNAL_CHANGE_DETECTED)
        return self._descriptor

    def read_range(self, start: int, length: int) -> Iterator[bytes]:
        """Validated and version-checked when called; re-checked before every chunk."""
        _bounded_int(start, "start", 0)
        _bounded_int(length, "length", 0)
        self._checked()
        return self._chunks(start, length)

    def _chunks(self, start: int, length: int) -> Iterator[bytes]:
        position = start
        remaining = length
        while remaining > 0:
            descriptor = self._checked()
            with _translated():
                chunk = os.pread(descriptor, min(remaining, _CHUNK_BYTES), position)
            if not chunk:
                return
            position += len(chunk)
            remaining -= len(chunk)
            yield chunk

    def sha256(self) -> str:
        descriptor = self._checked()
        with _translated():
            _length, digest = _hash_descriptor(descriptor)
        self._checked()
        return digest

    def close(self) -> None:
        if self._descriptor is not None:
            _close(self._descriptor)
            self._descriptor = None


@dataclass(frozen=True, slots=True)
class _Preimage:
    """The observed file as `versions` keeps it once a replacement was attempted."""

    version: str
    size: int
    #: Shown to be a file with no other name, so its bytes can be read out.
    readable: bool
    #: False when it could not be examined: the rest is then the first observation.
    seen: bool


@dataclass(frozen=True, slots=True)
class _Displaced:
    """Another writer's object a replacement took out of the name, as it is now kept."""

    version_id: str
    kept: os.stat_result
    preimage: _Preimage
    clean: bool


class FilesystemFileWorkspaceStore(FileWorkspaceStore):
    """`FileWorkspaceStore` over one configured, contained root (see the module docstring)."""

    def __init__(
        self,
        root: Path,
        *,
        source_roots: Iterable[Path] = (),
        managed_roots: Iterable[Path] = (),
        report_roots: Iterable[Path] = (),
        other_roots: Iterable[Path] = (),
        disk_reserve_bytes: int = DISK_RESERVE_BYTES,
        require_read_only_mount: bool = False,
        read_only_probe: Callable[[int], bool] | None = None,
        sdcr_placement_gate: SDCRPlacementGate | None = None,
    ) -> None:
        if not _platform_supported():  # pragma: no cover - every supported platform has it
            raise FileWorkspaceRootError(
                "this platform cannot perform directory-anchored syscalls, so the "
                "file workspace cannot hold its containment"
            )
        candidate = Path(root)
        if not candidate.is_absolute():
            raise FileWorkspaceRootError("the configured file workspace root is not absolute")
        try:
            if candidate.is_symlink():
                raise FileWorkspaceRootError(
                    "the configured file workspace root is a symbolic link"
                )
            resolved = candidate.resolve(strict=True)
            status = os.stat(resolved, follow_symlinks=False)  # noqa: PTH116 - an lstat
        except FileWorkspaceRootError:
            raise
        except (OSError, RuntimeError) as error:
            # `from None` hides the chain from a formatted traceback, but the
            # error stays the implicit `__context__`: scrub its host path.
            if isinstance(error, OSError):
                error.filename = None
                error.filename2 = None
            else:
                error.args = ()
            raise FileWorkspaceRootError(
                "the configured file workspace root could not be resolved"
            ) from None
        if not S_ISDIR(status.st_mode):
            raise FileWorkspaceRootError(
                "the configured file workspace root is not an existing directory"
            )
        for other in (*source_roots, *managed_roots, *report_roots, *other_roots):
            if _overlaps(resolved, _comparable(Path(other))):
                raise FileWorkspaceRootError(
                    "the file workspace root is the same tree as a source, managed "
                    "document, report content or other workspace root, or lies inside "
                    "one, or contains one"
                )
        #: Contract section 18.1: an `approval` or `read_only` root must be a
        #: read-only mount, at composition and on every call (fail closed: an
        #: unmounted bind is an ordinary writable directory).
        self._require_read_only: Final = require_read_only_mount
        self._read_only_probe: Final = (
            _mounted_read_only if read_only_probe is None else read_only_probe
        )
        if require_read_only_mount:
            probe = os.open(resolved, _DIRECTORY_FLAGS)
            try:
                if not self._read_only_probe(probe):
                    raise FileWorkspaceRootError(
                        "the file workspace root must be mounted read-only for its write mode"
                    )
            finally:
                _close(probe)
        self._root: Final = resolved
        self._identity: Final = (status.st_dev, status.st_ino)
        self._reserve: Final = _bounded_int(disk_reserve_bytes, "disk_reserve_bytes", 0)
        self._umask: Final = _process_umask()
        if (
            not require_read_only_mount
            and status.st_mode & _GROUP_WRITE
            and os.geteuid() != 0
            and status.st_gid not in (os.getegid(), *os.getgroups())
        ):
            # Not refused: everything works, but nobody else can edit what is made here.
            _LOG.warning(
                "a file workspace root is shared with group %d, which this service is not in: "
                "new files are writable by the service alone",
                status.st_gid,
            )
        # Optional SDCR-specific closed-world rule, configured outside this
        # writable workspace. No policy is imposed on other workspaces.
        self._sdcr_placement_gate: Final = sdcr_placement_gate

    def _sdcr_create(
        self, path: str, *, directory: bool, expected_version: str | None = None
    ) -> None:
        gate = self._sdcr_placement_gate
        if gate is None:
            return
        try:
            gate.admit_create(path, is_directory=directory, expected_version=expected_version)
        except PlacementDeniedError:
            raise _refuse("path", FilesReason.INVALID_PATH) from None

    def _sdcr_directory(self, path: str) -> None:
        gate = self._sdcr_placement_gate
        if gate is None:
            return
        try:
            gate.admit_directory_tree(path)
        except PlacementDeniedError:
            raise _refuse("path", FilesReason.INVALID_PATH) from None

    def _sdcr_transition(self, path: str, source: str | None = None) -> None:
        gate = self._sdcr_placement_gate
        if gate is None:
            return
        try:
            gate.admit_transition(path, source=source)
        except PlacementDeniedError:
            raise _refuse("path", FilesReason.INVALID_PATH) from None

    # ---- a seam for tests: called immediately before each fingerprint re-check

    def _checkpoint(self, stage: str) -> None:
        """No-op. Tests replace it to act between an observation and its re-check."""

    def _after_recheck(self, stage: str) -> None:
        """No-op. Tests replace it to act between a re-check and the link or rename after it."""

    # ---- descriptors -------------------------------------------------------

    def _access_in(self, directory: int) -> _Access:
        """What a new object in `directory` gets. The workspace root says who shares it.

        Files here belong to the service; the root's group is how a person edits
        them. Not where the root or `directory` has an ACL (it says who may write
        then, not the mode bits), nor where the umask keeps the group from reading.
        """
        under_acl = _has_folder_acl(directory)
        with ExitStack() as stack:
            root = self._open_root(stack)
            status = os.fstat(root)
            shared = (
                not under_acl
                and status.st_mode & _GROUP_WRITE
                and not self._umask & _GROUP_READ
                and not _has_folder_acl(root)
            )
        return _Access(
            file_mode=_FILE_MODE & ~self._umask,
            directory_mode=_DIRECTORY_MODE & ~self._umask,
            group=status.st_gid if shared else None,
            under_acl=under_acl,
        )

    @staticmethod
    def _make_directory(parent: int, name: str, access: _Access) -> None:
        os.mkdir(name, _DIRECTORY_MODE, dir_fd=parent)
        with suppress(OSError):
            made = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
            try:
                _publishable(made, access)
            finally:
                _close(made)

    def _open_root(self, stack: ExitStack) -> int:
        descriptor = os.open(self._root, _DIRECTORY_FLAGS)
        stack.callback(_close, descriptor)
        status = os.fstat(descriptor)
        if (status.st_dev, status.st_ino) != self._identity:
            raise _unavailable()
        if self._require_read_only and not self._read_only_probe(descriptor):
            raise _unavailable()
        return descriptor

    @property
    def root_identity(self) -> tuple[int, int]:
        """The root's (device, inode) at composition (section 18.5's same-directory check)."""
        return self._identity

    @staticmethod
    def _lstat(directory: int, name: str) -> os.stat_result | None:
        try:
            return os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None

    @staticmethod
    def _enter(stack: ExitStack, directory: int, name: str, field: str) -> int:
        """`name` under `directory` as an anchored directory descriptor, or a refusal."""
        status = FilesystemFileWorkspaceStore._lstat(directory, name)
        if status is None:
            raise _refuse(field, FilesReason.NOT_FOUND)
        if not S_ISDIR(status.st_mode):
            raise _refuse(field, FilesReason.UNSUPPORTED_ENTRY)
        try:
            nested = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory)
        except FileNotFoundError:
            raise _refuse(field, FilesReason.NOT_FOUND) from None
        except OSError as error:
            if error.errno in _NOT_A_DIRECTORY_OR_LINK:
                raise _refuse(field, FilesReason.UNSUPPORTED_ENTRY) from None
            raise
        stack.callback(_close, nested)
        return nested

    def _directory(self, stack: ExitStack, path: WorkspacePath, field: str) -> int:
        current = self._open_root(stack)
        for component in path.components:
            current = self._enter(stack, current, component, field)
        return current

    def _control(self, stack: ExitStack, child: str, *, create: bool) -> int | None:
        """`.my-pa/<child>` as a descriptor, created 0700 when `create`; `None` if absent."""
        current = self._open_root(stack)
        for name in (CONTROL_DIRECTORY, child):
            if create:
                try:
                    os.mkdir(name, _CONTROL_MODE, dir_fd=current)
                    os.fsync(current)
                except FileExistsError:
                    pass
            status = self._lstat(current, name)
            if status is None:
                return None
            if not S_ISDIR(status.st_mode):
                raise _unavailable()
            try:
                nested = os.open(name, _DIRECTORY_FLAGS, dir_fd=current)
            except OSError:
                raise _unavailable() from None
            stack.callback(_close, nested)
            current = nested
        return current

    def _required_control(self, stack: ExitStack, child: str, field: str) -> int:
        descriptor = self._control(stack, child, create=False)
        if descriptor is None:
            raise _refuse(field, FilesReason.NOT_FOUND)
        return descriptor

    def _open_file(
        self, stack: ExitStack, directory: int, name: str, observed: os.stat_result, field: str
    ) -> int:
        """Open an observed regular file and prove the descriptor is that observation."""
        try:
            descriptor = os.open(name, _READ_FLAGS, dir_fd=directory)
        except FileNotFoundError:
            raise _refuse(field, FilesReason.EXTERNAL_CHANGE_DETECTED) from None
        except OSError as error:
            if error.errno in _NOT_A_DIRECTORY_OR_LINK:
                raise _refuse(field, FilesReason.UNSUPPORTED_ENTRY) from None
            raise
        stack.callback(_close, descriptor)
        held = os.fstat(descriptor)
        if not S_ISREG(held.st_mode) or _hard_linked(observed) or _hard_linked(held):
            raise _refuse(field, FilesReason.UNSUPPORTED_ENTRY)
        if _token(held) != _token(observed):
            raise _refuse(field, FilesReason.EXTERNAL_CHANGE_DETECTED)
        return descriptor

    def _existing(
        self,
        stack: ExitStack,
        path: WorkspacePath,
        field: str,
        expected_version: str | None,
    ) -> tuple[int, os.stat_result]:
        """The parent descriptor and `lstat` of an existing file or directory (CAS checked)."""
        parent = self._directory(stack, path.parent, field)
        status = self._lstat(parent, path.name)
        if status is None:
            raise _refuse(field, FilesReason.NOT_FOUND)
        if _kind(status.st_mode) is EntryKind.OTHER:
            raise _refuse(field, FilesReason.UNSUPPORTED_ENTRY)
        if expected_version is not None and _token(status) != expected_version:
            raise _refuse(field, FilesReason.VERSION_CONFLICT)
        return parent, status

    def _recheck(self, directory: int, name: str, observed: os.stat_result, field: str) -> None:
        """The fingerprint re-read immediately before a rename (contract section 5)."""
        current = self._lstat(directory, name)
        if current is None or _token(current) != _token(observed):
            raise _refuse(field, FilesReason.EXTERNAL_CHANGE_DETECTED)

    # ---- moving names --------------------------------------------------------

    def _rename_absent(
        self, source: int, name: str, target: int, target_name: str, field: str
    ) -> None:
        """Check-absent-then-rename: the documented, non-atomic no-overwrite."""
        if self._lstat(target, target_name) is not None:
            raise _refuse(field, FilesReason.EXISTS)
        taken = False
        try:
            os.rename(name, target_name, src_dir_fd=source, dst_dir_fd=target)
        except OSError as error:
            if error.errno not in _RENAME_TARGET_TAKEN:
                raise
            taken = True
        if taken:
            raise _refuse(field, FilesReason.EXISTS)

    def _relocate(
        self,
        source: int,
        name: str,
        observed: os.stat_result,
        target: int,
        target_name: str,
        *,
        field: str,
        target_field: str,
    ) -> None:
        """Move one observed entry to an absent name without overwriting.

        A file is hard-linked to the new name and unlinked from the old one,
        each name's inode verified; a directory is checked absent and renamed.
        """
        self._checkpoint("relocate")
        self._recheck(source, name, observed, field)
        self._after_recheck("relocate")
        if S_ISDIR(observed.st_mode):
            self._rename_moved(source, name, observed, target, target_name, field, target_field)
        else:
            # Platform semantics this branch relies on (Python passes
            # `linkat(..., flags=0)` for `follow_symlinks=False` on both):
            # * Linux and macOS both hard-link a *symlink itself* rather than
            #   its target (verified on macOS; Linux `linkat` without
            #   `AT_SYMLINK_FOLLOW`). Linux `fs.protected_hardlinks=1` allows it
            #   when the caller owns the symlink, so a swapped-in symlink of
            #   the service's own user is linked, not refused.
            # * Linking a directory fails `EPERM` on both, as does a
            #   filesystem without hard links; that falls back to rename.
            # * `rename` moves anything onto an absent name -- symlink,
            #   directory or file -- so the fallback must prove what it moved.
            # * ext4 reuses a freed inode number at once, so the identity
            #   checks use `_same_file`, never the inode number alone; that
            #   reuse is why a symlink swapped in after the re-check passed an
            #   inode-only check on the Linux CI runner and not on APFS.
            try:
                os.link(
                    name, target_name, src_dir_fd=source, dst_dir_fd=target, follow_symlinks=False
                )
            except FileExistsError:
                raise _refuse(target_field, FilesReason.EXISTS) from None
            except OSError as error:
                if error.errno not in _LINK_UNSUPPORTED:
                    raise
                # Never rename an unverified entry: the link may have failed
                # because the source is now a directory, not the file.
                current = self._lstat(source, name)
                if current is None or not _same_file(current, observed):
                    raise _refuse(field, FilesReason.EXTERNAL_CHANGE_DETECTED) from None
                self._rename_moved(source, name, observed, target, target_name, field, target_field)
            else:
                linked = self._lstat(target, target_name)
                remaining = self._lstat(source, name)
                if linked is None or not _same_file(linked, observed):
                    # The source name was replaced between the re-check and
                    # the link, so the link this call made names the
                    # replacement. The target name was absent (or the link
                    # would have failed `EEXIST`): when it still holds the
                    # source's current inode it is this call's link -- undo it
                    # and leave the replacement at the source alone.
                    self._unlink_if(target, target_name, linked, remaining)
                    raise _refuse(field, FilesReason.EXTERNAL_CHANGE_DETECTED)
                if remaining is None or not _same_file(remaining, observed):
                    # The source name was replaced after the link: undo the
                    # link of the observed inode and leave the replacement alone.
                    self._unlink_if(target, target_name, linked, observed)
                    raise _refuse(field, FilesReason.EXTERNAL_CHANGE_DETECTED)
                os.unlink(name, dir_fd=source)
        os.fsync(target)
        os.fsync(source)

    def _rename_moved(
        self,
        source: int,
        name: str,
        observed: os.stat_result,
        target: int,
        target_name: str,
        field: str,
        target_field: str,
    ) -> None:
        """Check-absent-then-rename, then prove the observed entry is what moved.

        Something else may take the source name between the last check and the
        rename; it is then put back where it was (best effort) and the move is
        refused `external_change_detected`.
        """
        self._rename_absent(source, name, target, target_name, target_field)
        moved = self._lstat(target, target_name)
        if S_ISDIR(observed.st_mode):
            proved = moved is not None and S_ISDIR(moved.st_mode) and _same_inode(moved, observed)
        else:
            proved = moved is not None and _same_file(moved, observed)
        if not proved:
            if moved is not None:
                with suppress(OSError, FilesRefusal):
                    self._rename_absent(target, target_name, source, name, field)
            raise _refuse(field, FilesReason.EXTERNAL_CHANGE_DETECTED)

    @staticmethod
    def _unlink_if(
        directory: int,
        name: str,
        status: os.stat_result | None,
        expected: os.stat_result | None,
    ) -> None:
        """Unlink `name` only when its `lstat` proves it is `expected`'s inode."""
        if status is not None and expected is not None and _same_inode(status, expected):
            os.unlink(name, dir_fd=directory)

    # ---- reads ---------------------------------------------------------------

    def list_directory(
        self, path: str, *, after: str | None = None, page_size: int = PAGE_SIZE
    ) -> FileWorkspacePage:
        directory_path = parse_path(path, allow_root=True)
        size = _bounded_int(page_size, "page_size", 1, PAGE_SIZE)
        cursor: bytes | None = None
        if after is not None:
            if type(after) is not str:
                raise FilesArgumentError("after", "type")
            try:
                cursor = _name_bytes(after)
            except UnicodeEncodeError:
                raise FilesArgumentError("after", "pattern") from None
        with ExitStack() as stack, _translated():
            directory = self._directory(stack, directory_path, "path")
            names = _names(directory)
            if cursor is not None:
                names = [name for name in names if _name_bytes(name) > cursor]
            entries: list[FileWorkspaceEntry] = []
            more = False
            for name in names:
                status = self._lstat(directory, name)
                if status is None:
                    continue
                if len(entries) == size:
                    more = True
                    break
                entries.append(_entry(self._child_text(directory_path, name), name, status))
        return FileWorkspacePage(
            entries=tuple(entries), next_after=entries[-1].name if more and entries else None
        )

    @staticmethod
    def _child_text(directory: WorkspacePath, name: str) -> str:
        return WorkspacePath((*directory.components, name)).text

    def stat(self, path: str, *, include_sha256: bool = False) -> FileWorkspaceEntry:
        entry_path = parse_path(path)
        with ExitStack() as stack, _translated():
            parent = self._directory(stack, entry_path.parent, "path")
            status = self._lstat(parent, entry_path.name)
            if status is None:
                raise _refuse("path", FilesReason.NOT_FOUND)
            digest: str | None = None
            if include_sha256 and S_ISREG(status.st_mode):
                descriptor = self._open_file(stack, parent, entry_path.name, status, "path")
                _length, digest = _hash_descriptor(descriptor)
                if _token(os.fstat(descriptor)) != _token(status):
                    raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
            return _entry(entry_path.text, entry_path.name, status, digest)

    def search(self, path: str, query: str, *, page_size: int = PAGE_SIZE) -> FileWorkspacePage:
        subtree = parse_path(path, allow_root=True)
        if type(query) is not str:
            raise FilesArgumentError("query", "type")
        if not 1 <= len(query) <= MAX_SEARCH_QUERY_CHARACTERS:
            raise FilesArgumentError("query", "bounds")
        size = _bounded_int(page_size, "page_size", 1, PAGE_SIZE)
        needle = query.translate(_ASCII_FOLD)
        found: list[FileWorkspaceEntry] = []
        visited = 0
        truncated = False

        def walk(directory: int, location: WorkspacePath, depth: int) -> bool:
            """Depth-first in name-byte order; `False` once a cap or the page stops the walk."""
            nonlocal visited, truncated
            names = _names(directory)
            for name in names:
                if visited >= SEARCH_WALK_MAX_ENTRIES:
                    truncated = True
                    return False
                visited += 1
                status = self._lstat(directory, name)
                if status is None:
                    continue
                child = WorkspacePath((*location.components, name))
                if needle in name.translate(_ASCII_FOLD):
                    if len(found) == size:
                        truncated = True
                        return False
                    found.append(_entry(child.text, name, status))
                if S_ISDIR(status.st_mode):
                    if depth >= SEARCH_WALK_MAX_DEPTH:
                        truncated = True
                        continue
                    with ExitStack() as inner:
                        try:
                            nested = self._enter(inner, directory, name, "path")
                        except (FilesRefusal, PermissionError):
                            # Swapped since the `lstat`, or unreadable to the
                            # service UID: skipped, never followed.
                            continue
                        try:
                            if not walk(nested, child, depth + 1):
                                return False
                        except PermissionError:
                            continue
            return True

        with ExitStack() as stack, _translated():
            walk(self._directory(stack, subtree, "path"), subtree, 1)
        return FileWorkspacePage(entries=tuple(found), truncated=truncated)

    def preview(
        self,
        path: str,
        *,
        offset: int = 0,
        max_bytes: int = MAX_PREVIEW_BYTES,
        expected_version: str | None = None,
    ) -> FileWorkspacePreview:
        file_path = parse_path(path)
        start = _bounded_int(offset, "offset", 0)
        limit = _bounded_int(max_bytes, "max_bytes", 1, MAX_PREVIEW_BYTES)
        if expected_version is not None:
            validate_version_token(expected_version)
        with ExitStack() as stack, _translated():
            parent, status = self._existing(stack, file_path, "path", expected_version)
            if not S_ISREG(status.st_mode):
                raise _refuse("path", FilesReason.UNSUPPORTED_ENTRY)
            descriptor = self._open_file(stack, parent, file_path.name, status, "path")
            version = _token(status)
            total = status.st_size
            if start >= total:
                return FileWorkspacePreview(
                    text="", binary=False, next_offset=None, version=version
                )
            tail = self._character_tail(descriptor, start)
            text: str | None = ""
            consumed = 0
            if start + tail < total:
                text, consumed = self._decode_window(descriptor, start + tail, limit, total)
            if _token(os.fstat(descriptor)) != version:
                raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
        if text is None:
            return FileWorkspacePreview(text=None, binary=True, next_offset=None, version=version)
        after = start + tail + consumed
        return FileWorkspacePreview(
            text=text, binary=False, next_offset=after if after < total else None, version=version
        )

    @staticmethod
    def _character_tail(descriptor: int, start: int) -> int:
        """Bytes from `start` to the end of a character that began before it; 0 on a boundary.

        An `offset` inside a valid character (only a hand-made one: every
        `next_offset` is a boundary) is moved forward to the next character
        rather than misread as binary. The skip is taken only when the bytes
        before `start` really open a well-formed character that `start` falls
        inside; anything else is decoded as it stands (and is binary if invalid).
        """
        if start == 0:
            return 0
        back = min(start, 3)
        window = os.pread(descriptor, back + 3, start - back)
        if len(window) <= back or window[back] & 0xC0 != 0x80:
            return 0
        for index in range(back - 1, -1, -1):
            lead = window[index]
            if lead & 0xC0 == 0x80:
                continue
            width = 2 if lead >> 5 == 0b110 else 3 if lead >> 4 == 0b1110 else 4
            if lead >> 3 > 0b11110 or lead < 0xC0 or index + width <= back:
                return 0
            try:
                window[index : index + width].decode("utf-8")
            except UnicodeDecodeError:
                return 0
            return index + width - back
        return 0

    @staticmethod
    def _decode_window(
        descriptor: int, start: int, limit: int, total: int
    ) -> tuple[str | None, int]:
        """UTF-8 text of at most `limit` bytes from `start`, cut on a character boundary.

        A trailing incomplete sequence is left for the next window. If `limit`
        is smaller than the first character, exactly that one character is
        returned (at most 4 bytes): the only case a window exceeds `limit`.
        Invalid UTF-8 is `(None, 0)`: binary.
        """
        data = os.pread(descriptor, limit, start)
        at_end = start + len(data) >= total
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            text = decoder.decode(data, final=at_end)
        except UnicodeDecodeError:
            return None, 0
        consumed = len(data) - len(decoder.getstate()[0])
        if consumed > 0 or at_end:
            return text, consumed
        data = os.pread(descriptor, 4, start)
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            text = decoder.decode(data, final=start + len(data) >= total)
        except UnicodeDecodeError:
            return None, 0
        if not text:
            return None, 0
        first = text[0]
        return first, len(first.encode("utf-8"))

    # ---- directory and name mutations -------------------------------------------

    def mkdir(self, path: str, *, parents: bool = False) -> FileWorkspaceEntry:
        directory_path = parse_path(path)
        self._sdcr_directory(directory_path.text)
        if type(parents) is not bool:
            raise FilesArgumentError("parents", "type")
        with ExitStack() as stack, _translated():
            current = self._open_root(stack)
            for component in directory_path.parent.components:
                if parents and self._lstat(current, component) is None:
                    try:
                        self._make_directory(current, component, self._access_in(current))
                        os.fsync(current)
                    except FileExistsError:
                        pass
                current = self._enter(stack, current, component, "path")
            try:
                self._make_directory(current, directory_path.name, self._access_in(current))
            except FileExistsError:
                raise _refuse("path", FilesReason.EXISTS) from None
            os.fsync(current)
            status = self._lstat(current, directory_path.name)
            if status is None:
                raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
            return _entry(directory_path.text, directory_path.name, status)

    @staticmethod
    def _distinct(source: WorkspacePath, target: WorkspacePath) -> None:
        if target == source:
            raise _refuse("to_path", FilesReason.EXISTS)
        if target.is_within(source):
            raise _refuse("to_path", FilesReason.INVALID_PATH)

    def move(
        self, path: str, to_path: str, *, expected_version: str | None = None
    ) -> FileWorkspaceEntry:
        source_path = parse_path(path)
        target_path = parse_path(to_path, "to_path")
        self._sdcr_transition(target_path.text, source_path.text)
        if expected_version is not None:
            validate_version_token(expected_version)
        self._distinct(source_path, target_path)
        with ExitStack() as stack, _translated():
            source, observed = self._existing(stack, source_path, "path", expected_version)
            target = self._directory(stack, target_path.parent, "to_path")
            if self._lstat(target, target_path.name) is not None:
                raise _refuse("to_path", FilesReason.EXISTS)
            self._relocate(
                source,
                source_path.name,
                observed,
                target,
                target_path.name,
                field="path",
                target_field="to_path",
            )
            return self._observed(target, target_path)

    def _observed(self, directory: int, path: WorkspacePath) -> FileWorkspaceEntry:
        status = self._lstat(directory, path.name)
        if status is None:
            raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
        return _entry(path.text, path.name, status)

    def trash(
        self, path: str, trash_item_id: str, *, expected_version: str | None = None
    ) -> FileWorkspaceTrashing:
        source_path = parse_path(path)
        self._sdcr_transition(source_path.text)
        item = _file_id(trash_item_id, TRASH_ITEM_ID_PREFIX, "trash_item_id")
        if expected_version is not None:
            validate_version_token(expected_version)
        with ExitStack() as stack, _translated():
            source, observed = self._existing(stack, source_path, "path", expected_version)
            trash = self._control(stack, TRASH, create=True)
            if trash is None:  # pragma: no cover - created above
                raise _unavailable()
            if self._lstat(trash, item) is not None:
                raise _refuse("trash_item_id", FilesReason.EXISTS)
            self._relocate(
                source,
                source_path.name,
                observed,
                trash,
                item,
                field="path",
                target_field="trash_item_id",
            )
            trashed = self._lstat(trash, item)
            if trashed is None:
                raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
            return FileWorkspaceTrashing(
                entry=_entry(source_path.text, source_path.name, observed),
                trashed_version=_token(trashed),
            )

    def erase(self, path: str, *, expected_version: str | None = None) -> None:
        gone = parse_path(path)
        self._sdcr_transition(gone.text)
        if expected_version is not None:
            validate_version_token(expected_version)
        with ExitStack() as stack, _translated():
            parent, observed = self._existing(stack, gone, "path", expected_version)
            self._recheck(parent, gone.name, observed, "path")
            remove = os.rmdir if S_ISDIR(observed.st_mode) else os.unlink
            remove(gone.name, dir_fd=parent)
            os.fsync(parent)

    def holds_unlisted(self, path: str) -> bool:
        directory_path = parse_path(path)
        try:
            with ExitStack() as stack, _translated():
                directory = self._directory(stack, directory_path, "path")
                names = os.listdir(directory)  # noqa: PTH208 - of a descriptor
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return False
            raise
        return any(not _addressable(name) and name.casefold() != _NAS_INDEX for name in names)

    def restore(
        self, trash_item_id: str, to_path: str, *, trashed_version: str
    ) -> FileWorkspaceEntry:
        item = _file_id(trash_item_id, TRASH_ITEM_ID_PREFIX, "trash_item_id")
        target_path = parse_path(to_path, "to_path")
        self._sdcr_transition(target_path.text)
        validate_version_token(trashed_version, "trashed_version")
        with ExitStack() as stack, _translated():
            trash = self._required_control(stack, TRASH, "trash_item_id")
            observed = self._lstat(trash, item)
            if observed is None:
                raise _refuse("trash_item_id", FilesReason.NOT_FOUND)
            if _kind(observed.st_mode) is EntryKind.OTHER:
                raise _refuse("trash_item_id", FilesReason.UNSUPPORTED_ENTRY)
            if _token(observed) != trashed_version:
                raise _refuse("trash_item_id", FilesReason.EXTERNAL_CHANGE_DETECTED)
            target = self._directory(stack, target_path.parent, "to_path")
            if self._lstat(target, target_path.name) is not None:
                raise _refuse("to_path", FilesReason.EXISTS)
            self._relocate(
                trash,
                item,
                observed,
                target,
                target_path.name,
                field="trash_item_id",
                target_field="to_path",
            )
            return self._observed(target, target_path)

    # ---- copies --------------------------------------------------------------

    def copy(
        self, path: str, to_path: str, *, expected_version: str | None = None
    ) -> FileWorkspaceEntry:
        source_path = parse_path(path)
        target_path = parse_path(to_path, "to_path")
        self._sdcr_transition(target_path.text, source_path.text)
        if expected_version is not None:
            validate_version_token(expected_version)
        self._distinct(source_path, target_path)
        with ExitStack() as stack, _translated():
            source, observed = self._existing(stack, source_path, "path", expected_version)
            target = self._directory(stack, target_path.parent, "to_path")
            if self._lstat(target, target_path.name) is not None:
                raise _refuse("to_path", FilesReason.EXISTS)
            staging = self._control(stack, STAGING, create=True)
            if staging is None:  # pragma: no cover - created above
                raise _unavailable()
            temporary, access = f".copy-{secrets.token_hex(12)}", self._access_in(target)
            if S_ISREG(observed.st_mode):
                self.ensure_free_space(observed.st_size)
                self._stage_file_copy(
                    stack, source, source_path.name, observed, staging, temporary, access
                )
                try:
                    self._checkpoint("copy")
                    self._recheck(source, source_path.name, observed, "path")
                    self._publish_new(staging, temporary, target, target_path.name, "to_path")
                except BaseException:
                    self._discard_quietly(staging, temporary)
                    raise
            else:
                with ExitStack() as scan:
                    origin = self._enter(scan, source, source_path.name, "path")
                    self.ensure_free_space(self._tree_bytes(origin))
                try:
                    self._make_directory(staging, temporary, access)
                    with ExitStack() as tree:
                        origin = self._enter(tree, source, source_path.name, "path")
                        copy = self._enter(tree, staging, temporary, "path")
                        self._copy_tree(origin, copy, access, depth=1, counter=[0])
                    os.fsync(staging)
                    self._checkpoint("copy")
                    self._recheck(source, source_path.name, observed, "path")
                    self._rename_absent(staging, temporary, target, target_path.name, "to_path")
                    os.fsync(target)
                    os.fsync(staging)
                except BaseException:
                    self._discard_tree_quietly(staging, temporary)
                    raise
            return self._observed(target, target_path)

    def _stage_file_copy(
        self,
        stack: ExitStack,
        directory: int,
        name: str,
        observed: os.stat_result,
        staging: int,
        temporary: str,
        access: _Access,
    ) -> None:
        reader = self._open_file(stack, directory, name, observed, "path")
        try:
            self._copy_descriptor(reader, staging, temporary, access)
        except BaseException:
            self._discard_quietly(staging, temporary)
            raise
        if _token(os.fstat(reader)) != _token(observed):
            self._discard_quietly(staging, temporary)
            raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)

    @staticmethod
    def _copy_descriptor(reader: int, directory: int, name: str, access: _Access) -> None:
        """Copy into a new staged file created 0600, published once complete."""
        writer = os.open(name, _CREATE_FLAGS, _STAGED_MODE, dir_fd=directory)
        try:
            position = 0
            while True:
                chunk = os.pread(reader, _CHUNK_BYTES, position)
                if not chunk:
                    break
                position = _write_all(writer, chunk, position)
            _publishable(writer, access)
            os.fsync(writer)
        finally:
            _close(writer)

    def _tree_bytes(self, directory: int) -> int:
        """Bytes a directory copy would write, refusing past the walk caps (`too_large`)."""
        counter = [0]

        def measure(descriptor: int, depth: int) -> int:
            total = 0
            for name in _copyable_names(descriptor):
                counter[0] += 1
                if counter[0] > SEARCH_WALK_MAX_ENTRIES:
                    raise _refuse("path", FilesReason.TOO_LARGE)
                status = self._lstat(descriptor, name)
                if status is None:
                    continue
                kind = _kind(status.st_mode)
                if kind is EntryKind.OTHER or _hard_linked(status):
                    raise _refuse("path", FilesReason.UNSUPPORTED_ENTRY)
                if kind is EntryKind.FILE:
                    total += status.st_size
                    continue
                if depth >= SEARCH_WALK_MAX_DEPTH:
                    raise _refuse("path", FilesReason.TOO_LARGE)
                with ExitStack() as inner:
                    total += measure(self._enter(inner, descriptor, name, "path"), depth + 1)
            return total

        return measure(directory, 1)

    def _copy_tree(
        self, source: int, target: int, access: _Access, *, depth: int, counter: list[int]
    ) -> None:
        """Recreate `source`'s addressable entries under `target`, caps re-enforced."""
        for name in _copyable_names(source):
            counter[0] += 1
            if counter[0] > SEARCH_WALK_MAX_ENTRIES:
                raise _refuse("path", FilesReason.TOO_LARGE)
            status = self._lstat(source, name)
            if status is None:
                continue
            kind = _kind(status.st_mode)
            if kind is EntryKind.OTHER:
                raise _refuse("path", FilesReason.UNSUPPORTED_ENTRY)
            if kind is EntryKind.FILE:
                with ExitStack() as inner:
                    reader = self._open_file(inner, source, name, status, "path")
                    self._copy_descriptor(reader, target, name, access)
                    if _token(os.fstat(reader)) != _token(status):
                        raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
                continue
            if depth >= SEARCH_WALK_MAX_DEPTH:
                raise _refuse("path", FilesReason.TOO_LARGE)
            self._make_directory(target, name, access)
            with ExitStack() as inner:
                nested_source = self._enter(inner, source, name, "path")
                nested_target = self._enter(inner, target, name, "path")
                self._copy_tree(
                    nested_source, nested_target, access, depth=depth + 1, counter=counter
                )
                os.fsync(nested_target)
        os.fsync(target)

    # ---- publishing content ------------------------------------------------------

    def _publish_new(
        self, staging: int, temporary: str, target: int, name: str, field: str = "path"
    ) -> None:
        """Give a staged file its first name without overwriting, then drop the staging name."""
        try:
            os.link(temporary, name, src_dir_fd=staging, dst_dir_fd=target, follow_symlinks=False)
        except FileExistsError:
            raise _refuse(field, FilesReason.EXISTS) from None
        except OSError as error:
            if error.errno not in _LINK_UNSUPPORTED:
                raise
            self._rename_absent(staging, temporary, target, name, field)
        else:
            os.unlink(temporary, dir_fd=staging)
        os.fsync(target)
        os.fsync(staging)

    def _target(
        self,
        stack: ExitStack,
        path: WorkspacePath,
        expected_version: str | None,
        preimage_version_id: str | None,
    ) -> tuple[int, os.stat_result | None, str | None]:
        """Where a content write lands: create (no version) or replace (version + preimage id).

        A preimage id given with a create is not used (nothing is preserved);
        it is neither validated nor refused, so a caller may mint one eagerly.
        """
        parent = self._directory(stack, path.parent, "path")
        status = self._lstat(parent, path.name)
        if expected_version is None:
            if status is not None:
                raise _refuse("path", FilesReason.EXISTS)
            return parent, None, None
        if status is None:
            raise _refuse("path", FilesReason.NOT_FOUND)
        if not S_ISREG(status.st_mode) or _hard_linked(status):
            # A multiply-linked file is never written (contract section 4):
            # its preimage link would keep a perhaps-outside inode under `versions`.
            raise _refuse("path", FilesReason.UNSUPPORTED_ENTRY)
        if _token(status) != expected_version:
            raise _refuse("path", FilesReason.VERSION_CONFLICT)
        preimage = _file_id(preimage_version_id, VERSION_ID_PREFIX, "preimage_version_id")
        return parent, status, preimage

    def _publish(
        self,
        stack: ExitStack,
        staging: int,
        temporary: str,
        staged: os.stat_result,
        path: WorkspacePath,
        parent: int,
        current: os.stat_result | None,
        preimage: str | None,
    ) -> FileWorkspacePublication:
        """Publish a staged file at `path`: a new name, or over `current` keeping its preimage."""
        self._checkpoint("publish")
        source = self._lstat(staging, temporary)
        if source is None or _token(source) != _token(staged):
            raise _refuse("upload_id", FilesReason.EXTERNAL_CHANGE_DETECTED)
        if current is None or preimage is None:
            self._publish_new(staging, temporary, parent, path.name)
            return FileWorkspacePublication(entry=self._observed(parent, path))
        versions = self._control(stack, VERSIONS, create=True)
        if versions is None:  # pragma: no cover - created above
            raise _unavailable()
        if self._lstat(versions, preimage) is not None:
            raise _refuse("preimage_version_id", FilesReason.EXISTS)
        self._recheck(parent, path.name, current, "path")
        self._after_recheck("publish")
        linked = True
        try:
            os.link(
                path.name, preimage, src_dir_fd=parent, dst_dir_fd=versions, follow_symlinks=False
            )
        except FileExistsError:
            raise _refuse("preimage_version_id", FilesReason.EXISTS) from None
        except OSError as error:
            if error.errno not in _LINK_UNSUPPORTED:
                raise
            linked = False
            # Never rename an unverified entry (as `_relocate`): the link may
            # have failed because the name is now a directory, not the file.
            probe = self._lstat(parent, path.name)
            if probe is None or not _same_file(probe, current):
                raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED) from None
            self._rename_absent(parent, path.name, versions, preimage, "preimage_version_id")
        kept = self._lstat(versions, preimage)
        # `current` was single-linked (`_target`); this call's link adds one
        # name, so any other count is a host hard link made after the re-check.
        if kept is None or not _same_file(kept, current) or kept.st_nlink != (2 if linked else 1):
            # What reached `versions` is not the observed, single-linked file:
            # take back only what this call put there, and leave the rest alone.
            # A fallback rename back blocked by yet another racing entry at the
            # name leaves the moved object at `versions/<id>` (never read or
            # followed) and the refusal is still `external_change_detected`.
            if kept is not None:
                if linked:
                    os.unlink(preimage, dir_fd=versions)
                else:
                    with suppress(OSError, FilesRefusal):
                        self._rename_absent(versions, preimage, parent, path.name, "path")
            raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
        os.fsync(versions)
        try:
            os.rename(temporary, path.name, src_dir_fd=staging, dst_dir_fd=parent)
        except OSError:
            if not linked:
                # The preimage was renamed away, so the path is absent: give
                # the observed file its name back (best effort) before failing.
                with suppress(OSError, FilesRefusal):
                    self._rename_absent(versions, preimage, parent, path.name, "path")
            raise
        os.fsync(parent)
        os.fsync(staging)
        return FileWorkspacePublication(
            entry=self._observed(parent, path), preimage_version_id=preimage
        )

    # ---- publishing for a bulk publication (R03, R04) ---------------------------------

    def _publish_bound(
        self,
        stack: ExitStack,
        staging: int,
        temporary: str,
        held: int,
        sha256: str,
        path: WorkspacePath,
        parent: int,
        current: os.stat_result | None,
        preimage: str | None,
    ) -> FileWorkspacePublication:
        """Install the held staged object, or refuse with the target untouched.

        `held` stays open throughout, so its inode number cannot be reused.
        """
        self._checkpoint("publish")
        staged = os.fstat(held)
        source = self._lstat(staging, temporary)
        if source is None or _token(source) != _token(staged):
            raise _refuse("upload_id", FilesReason.EXTERNAL_CHANGE_DETECTED)
        unverified: Callable[[], UncertainInstall]
        if current is None or preimage is None:
            self._create_bound(staging, temporary, staged, parent, path.name)
            preimage = None
            unverified = partial(UncertainInstall, UncertainInstall.UNVERIFIED)
        else:
            versions = self._control(stack, VERSIONS, create=True)
            if versions is None:  # pragma: no cover - created above
                raise _unavailable()
            displaced = self._replace_bound(
                staging, temporary, staged, parent, path.name, current, versions, preimage
            )
            if displaced is not None:
                installed = self._observed_install(held, staged, sha256, path)
                raise self._displacement(preimage, displaced, installed)
            unverified = partial(
                self._uncertain, UncertainInstall.UNVERIFIED, versions, preimage, current
            )
        entry = self._observed_install(held, staged, sha256, path)
        if entry is None:
            raise unverified()
        return FileWorkspacePublication(entry=entry, preimage_version_id=preimage)

    @staticmethod
    def _displacement(
        preimage: str,
        displaced: _Displaced,
        installed: FileWorkspaceEntry | None,
        *,
        durable: bool = True,
    ) -> ExternalChangeDisplaced:
        return ExternalChangeDisplaced(
            preimage_version_id=preimage,
            preimage_version=displaced.preimage.version,
            preimage_size=displaced.preimage.size,
            preimage_readable=displaced.preimage.readable,
            displaced_version_id=displaced.version_id,
            displaced_version=_token(displaced.kept),
            displaced_size=displaced.kept.st_size,
            displaced_kind=_kind(displaced.kept.st_mode),
            displaced_readable=S_ISREG(displaced.kept.st_mode) and not _hard_linked(displaced.kept),
            cleanup_complete=displaced.clean and durable,
            installed_version=None if installed is None else installed.version,
        )

    # ---- what a dead worker's install left ---------------------------------------------

    def recover_upload(
        self, upload_id: str, path: str, *, sha256: str, preimage_version_id: str | None = None
    ) -> FileWorkspacePublication | None:
        """Settle one interrupted `publish_upload` of a publication from the names it left.

        The caller knows that no process is still in that call. Objects are told
        apart by identity, never by equal bytes. `None` says the target was never
        changed, and the private names are taken back; otherwise it answers or
        raises what `publish_upload` would have. What is not proven is
        `INDETERMINATE`, and an object that may be an only copy is never unlinked.
        """
        file_path = parse_path(path)
        claimed = validate_sha256(sha256)
        name = _file_id(upload_id, UPLOAD_ID_PREFIX, "upload_id") + _PUBLICATION_SUFFIX
        if preimage_version_id is not None:
            _file_id(preimage_version_id, VERSION_ID_PREFIX, "preimage_version_id")
        with ExitStack() as stack, _translated():
            staging = self._control(stack, STAGING, create=False)
            held = None if staging is None else self._left(stack, staging, name)
            parent = named = None
            with suppress(FilesRefusal):  # its directory is gone, or is not one now
                parent = self._directory(stack, file_path.parent, "path")
                named = self._lstat(parent, file_path.name)
            here = held is not None and named is not None and _same_inode(os.fstat(held), named)
            if preimage_version_id is None:
                if not here:
                    # Nothing but the staged object could show that this call made the
                    # name: without it, or with it alone, neither answer is proven.
                    raise UncertainInstall(UncertainInstall.INDETERMINATE)
                durable = self._finished((parent,), staging, held, name)
                entry = self._settled(held, claimed, file_path, here=here)
                if entry is None or not durable:
                    raise UncertainInstall(UncertainInstall.UNVERIFIED)
                return FileWorkspacePublication(entry=entry)
            versions = self._control(stack, VERSIONS, create=False)
            if versions is not None:
                named = self._moved_back(
                    versions, held, parent, file_path.name, named, preimage_version_id
                )
                replaced = self._recovered(versions, held, named, preimage_version_id, claimed)
            elif held is not None and os.fstat(held).st_nlink == 1:
                replaced = None  # it died before it needed a place for the old file
            else:
                raise UncertainInstall(UncertainInstall.INDETERMINATE)
            if replaced is None or versions is None:
                if held is not None and staging is not None:
                    self._keep_private(held, staging, name)
                return None
            durable = self._finished((parent, versions), staging, held, name)
            entry = self._settled(held, claimed, file_path, here=here)
            if isinstance(replaced, _Displaced):
                raise self._displacement(preimage_version_id, replaced, entry, durable=durable)
            # A slot that would not go is a second name of the preimage.
            slot = f"{_SLOT_PREFIX}{preimage_version_id}"
            durable &= self._lstat(versions, slot) is None
            durable &= self._lstat(versions, f"{slot}{_OUT_SUFFIX}") is None
            if entry is None or not durable:
                raise self._uncertain(
                    UncertainInstall.UNVERIFIED, versions, preimage_version_id, replaced
                )
            kept = self._preimage(versions, preimage_version_id, replaced)
            return FileWorkspacePublication(
                entry=entry,
                preimage_version_id=preimage_version_id,
                preimage_version=kept.version,
                preimage_size=kept.size,
            )

    def _finished(
        self,
        changed: Iterable[int | None],
        staging: int | None,
        held: int | None,
        name: str,
    ) -> bool:
        """Make an installed object durable, then take its staging name off.

        In that order: while the names it was given may still be lost with the
        power, the staging name is the one its bytes are found by. Answers whether
        every step worked. The name goes even when a sync failed, as in the live
        install: left behind, it is a second name, and the file is never read.
        """
        done = True
        for directory in changed:
            done &= directory is not None and self._attempted(os.fsync, directory)
        if staging is None:
            return done
        if held is not None:
            done &= self._attempted(os.unlink, name, dir_fd=staging)
        return self._attempted(os.fsync, staging) and done

    def _settled(
        self, held: int | None, sha256: str, path: WorkspacePath, *, here: bool
    ) -> FileWorkspaceEntry | None:
        """The installed object as it is at the path, if it is shown to have it."""
        if held is None or not here:
            return None
        return self._observed_install(held, os.fstat(held), sha256, path)

    def _left(self, stack: ExitStack, staging: int, name: str) -> int | None:
        """The staged object as a held descriptor, whatever other names it has by now."""
        try:
            descriptor = os.open(name, _READ_FLAGS, dir_fd=staging)
        except FileNotFoundError:
            return None
        stack.callback(_close, descriptor)
        if not S_ISREG(os.fstat(descriptor).st_mode):
            raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
        return descriptor

    def _moved_back(
        self,
        versions: int,
        held: int | None,
        parent: int | None,
        name: str,
        named: os.stat_result | None,
        preimage: str,
    ) -> os.stat_result | None:
        """What is at the path once a move-out that never installed is taken back.

        The slot tells: the install renames it away, so with both names there the
        process died in between, and the path is absent or someone else's.
        """
        slot = f"{_SLOT_PREFIX}{preimage}"
        out = f"{slot}{_OUT_SUFFIX}"
        moved = self._lstat(versions, out)
        if moved is None or self._lstat(versions, slot) is None:
            return named
        if parent is not None and self._put_back(versions, out, moved, parent, name):
            return self._lstat(parent, name)
        kept = self._lstat(versions, preimage)
        if kept is None:
            raise UncertainInstall(UncertainInstall.INDETERMINATE, kept_names=(slot, out))
        if parent is None:  # its folder was renamed or removed since
            raise self._unproven(versions, preimage, kept, preimage, slot, out)
        if self._lstat(parent, name) is None:
            raise _unavailable()  # the volume will not rename now: ask again later
        staged = None if held is None else os.fstat(held)
        self._name_taken(versions, slot, staged, parent, name, moved, preimage, kept)

    def _recovered(
        self,
        versions: int,
        held: int | None,
        named: os.stat_result | None,
        preimage: str,
        sha256: str,
    ) -> os.stat_result | _Displaced | None:
        """What an interrupted replacement did: nothing, or the preimage it kept, or both objects.

        The order `_replace_bound` works in: slot, probe, preimage, exchange,
        then the slot's object is dropped or kept, and the staging name goes last.
        Without an exchange, what came out has a name of its own (`_OUT_SUFFIX`).
        """
        slot, other = f"{_SLOT_PREFIX}{preimage}", displaced_version_id(preimage)
        probe = f"{slot}{_PROBE_SUFFIX}"
        staged = None if held is None else os.fstat(held)
        asked = self._lstat(versions, f"{probe}{_OUT_SUFFIX}")
        if asked is not None and S_ISREG(asked.st_mode) and not asked.st_size:
            self._dropped(versions, f"{probe}{_OUT_SUFFIX}")
        tried, placed = self._lstat(versions, probe), self._lstat(versions, slot)
        if placed is None:
            placed = self._lstat(versions, f"{slot}{_OUT_SUFFIX}")
            if placed is not None:
                slot += _OUT_SUFFIX  # the install took the slot's own name away
        kept, foreign = self._lstat(versions, preimage), self._lstat(versions, other)
        if tried is not None:
            swapped = staged is not None and _same_inode(tried, staged)
            if swapped and placed is not None and S_ISREG(placed.st_mode) and not placed.st_size:
                self._dropped(versions, slot)  # the empty probe, while it held this name
                placed = None
            if swapped or (S_ISREG(tried.st_mode) and not tried.st_size):
                self._dropped(versions, probe)
            staged = None if held is None else os.fstat(held)  # with the links it has left
        ours = placed is not None and staged is not None and _same_inode(placed, staged)
        untouched = kept is not None and named is not None and _same_inode(kept, named)
        if (
            untouched
            and staged is None
            and foreign is None
            and kept is not None
            and placed is not None
            and not _same_inode(placed, kept)
        ):
            # The path still has the old file, so nothing was exchanged and the slot
            # holds what was staged, whose own name someone removed. Its bytes are
            # looked at only to be sure that nothing else is unlinked. With the staged
            # object still there, another object in the slot came out of an exchange.
            if not self._holds(versions, slot, placed, sha256):
                self._dropped(versions, preimage)
                raise UncertainInstall(UncertainInstall.INDETERMINATE, kept_names=(slot,))
            self._dropped(versions, slot)
            placed = None
        if (ours or placed is None) and foreign is None and (kept is None or untouched):
            # Not exchanged: the target is still the file it was, or was never linked.
            if ours:
                self._dropped(versions, slot)
            elif kept is None and (staged is None or staged.st_nlink != 1):
                raise UncertainInstall(UncertainInstall.INDETERMINATE)
            if kept is not None:
                self._dropped(versions, preimage)
            self._attempted(os.fsync, versions)
            return None
        if kept is None:
            names = tuple(
                each for each, seen in ((slot, placed), (other, foreign)) if seen is not None
            )
            raise UncertainInstall(UncertainInstall.INDETERMINATE, kept_names=names)
        if ours:
            # Never exchanged, but someone else has the name: `kept` may be the only copy.
            self._dropped(versions, slot)
            raise self._unproven(versions, preimage, kept, *(() if foreign is None else (other,)))
        if placed is not None:
            if _same_inode(placed, kept):
                self._dropped(versions, slot)  # the caller looks whether it went
                return kept
            found, foreign, synced = self._keep_displaced(versions, slot, placed, kept, preimage)
            original = self._preimage(versions, preimage, kept)
            return _Displaced(found, foreign, original, synced and original.seen)
        if foreign is not None:
            original = self._preimage(versions, preimage, kept)
            return _Displaced(other, foreign, original, original.seen)
        if (
            staged is not None
            and staged.st_nlink == 1
            and not (named is not None and _same_inode(staged, named))
        ):
            # Taken back before an exchange, or exchanged and then replaced by
            # someone: the same names either way.
            raise self._unproven(versions, preimage, kept)
        return kept

    @staticmethod
    def _holds(versions: int, name: str, seen: os.stat_result, sha256: str) -> bool:
        """Whether the private file seen under `name` has these bytes."""
        if not S_ISREG(seen.st_mode):
            return False
        descriptor = os.open(name, _READ_FLAGS, dir_fd=versions)
        try:
            same = _same_inode(os.fstat(descriptor), seen)
            return same and _hash_descriptor(descriptor)[1] == sha256
        finally:
            _close(descriptor)

    def _create_bound(
        self, staging: int, temporary: str, staged: os.stat_result, target: int, name: str
    ) -> None:
        """A first name by exclusive link, or by exclusive rename; never check-then-rename."""
        try:
            self._create_exclusively(staging, temporary, target, name)
        except OSError:
            # An error is not proof that nothing happened.
            placed = self._lstat(target, name)
            if placed is not None and _same_inode(placed, staged):
                raise UncertainInstall(UncertainInstall.UNVERIFIED) from None
            raise

    def _create_exclusively(self, staging: int, temporary: str, target: int, name: str) -> None:
        renamed = False
        try:
            os.link(temporary, name, src_dir_fd=staging, dst_dir_fd=target, follow_symlinks=False)
        except FileExistsError:
            raise _refuse("path", FilesReason.EXISTS) from None
        except OSError as error:
            if error.errno not in _LINK_UNSUPPORTED:
                raise
            renamed = True
        if renamed:
            try:
                _rename_at(_EXCLUSIVE, staging, temporary, target, name)
            except FileExistsError:
                raise _refuse("path", FilesReason.EXISTS) from None
            except OSError as error:
                if error.errno in _RENAME_UNSUPPORTED:
                    raise StrategyRefusal("exclusive_create_unsupported") from None
                raise
        try:
            if not renamed:
                os.unlink(temporary, dir_fd=staging)
            os.fsync(target)
            os.fsync(staging)
        except OSError:
            raise UncertainInstall(UncertainInstall.UNVERIFIED) from None

    def _can_exchange(self, versions: int, slot: str) -> bool:
        """Whether this volume exchanges names, asked with two private files only.

        `slot` holds the staged object before and after.
        """
        probe = f"{slot}{_PROBE_SUFFIX}"
        _close(os.open(probe, _CREATE_FLAGS, _STAGED_MODE, dir_fd=versions))
        try:
            _rename_at(_EXCHANGE, versions, probe, versions, slot)
        except OSError as error:
            os.unlink(probe, dir_fd=versions)
            if error.errno in _RENAME_UNSUPPORTED:
                return False
            raise
        os.rename(probe, slot, src_dir_fd=versions, dst_dir_fd=versions)
        return True

    def _can_move_out(self, versions: int, slot: str) -> bool:
        """Whether this volume renames without overwriting, asked with a private file."""
        probe = f"{slot}{_PROBE_SUFFIX}"
        moved = f"{probe}{_OUT_SUFFIX}"
        _close(os.open(probe, _CREATE_FLAGS, _STAGED_MODE, dir_fd=versions))
        try:
            _rename_at(_EXCLUSIVE, versions, probe, versions, moved)
        except OSError as error:
            os.unlink(probe, dir_fd=versions)
            if error.errno in _RENAME_UNSUPPORTED:
                return False
            raise
        os.unlink(moved, dir_fd=versions)
        return True

    def _install_by_moving(
        self,
        versions: int,
        slot: str,
        parent: int,
        name: str,
        staged: os.stat_result,
        preimage: str,
        current: os.stat_result,
    ) -> str:
        """Without an exchange: move what is at the name out, then give it the slot's object.

        Neither rename overwrites, so no writer's object is lost. Between the two
        the name is absent. Returns the name under `versions` of what came out,
        which is then examined as after an exchange. A failure in between puts it
        back and is raised as it came; after a death `recover_upload` does that.
        """
        out = f"{slot}{_OUT_SUFFIX}"
        try:
            _rename_at(_EXCLUSIVE, parent, name, versions, out)
            _rename_at(_EXCLUSIVE, versions, slot, parent, name)
        except BaseException as error:
            # An error is not proof that nothing happened: only the names count.
            try:
                moved, there = self._lstat(versions, out), self._lstat(parent, name)
            except OSError:
                # Not to be seen, but this rename overwrites nothing: it is always safe.
                if self._attempted(_rename_at, _EXCLUSIVE, versions, out, parent, name):
                    raise error from None
                raise self._unproven(versions, preimage, current, slot, out) from None
            if moved is None:
                if isinstance(error, FileNotFoundError):
                    raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED) from None
                raise
            if there is not None and _same_inode(there, staged):
                if isinstance(error, OSError):
                    return out
                raise self._unproven(versions, preimage, current, out) from None
            if self._put_back(versions, out, moved, parent, name):
                raise
            self._name_taken(versions, slot, staged, parent, name, moved, preimage, current)
        return out

    def _put_back(
        self, versions: int, out: str, moved: os.stat_result, parent: int, name: str
    ) -> bool:
        """Give what was moved out its name again, unless the name is taken; tried twice."""
        for _try in range(2):
            with suppress(OSError):
                _rename_at(_EXCLUSIVE, versions, out, parent, name)
            there = self._seen(parent, name)
            if there is not None:
                break
        back = there is not None and _same_inode(there, moved)
        if back:
            self._attempted(os.fsync, parent)
            self._attempted(os.fsync, versions)
        return back

    def _name_taken(
        self,
        versions: int,
        slot: str,
        staged: os.stat_result | None,
        parent: int,
        name: str,
        moved: os.stat_result,
        preimage: str,
        current: os.stat_result,
    ) -> NoReturn:
        """What was moved out could not go back: keep every object, and say where each is."""
        out = f"{slot}{_OUT_SUFFIX}"
        if self._seen(parent, name) is None:
            # Not taken: the volume will not rename. The file is missing until it does.
            raise self._unproven(versions, preimage, current, slot, out)
        kept_id, _, _ = self._keep_displaced(versions, out, moved, current, preimage)
        names: tuple[str, ...] = () if kept_id == preimage else (kept_id,)
        # The slot goes last: `out` without it would say that the install happened.
        placed = self._seen(versions, slot)
        if placed is not None and staged is not None and _same_inode(placed, staged):
            self._dropped(versions, slot)  # what was to be installed, never at the name
        elif placed is not None:
            names += (slot,)
        raise self._unproven(versions, preimage, current, *names)

    def _replace_bound(
        self,
        staging: int,
        temporary: str,
        staged: os.stat_result,
        parent: int,
        name: str,
        current: os.stat_result,
        versions: int,
        preimage: str,
    ) -> _Displaced | None:
        """Preserve `current` by a hard link and exchange the staged object into its name.

        Where the volume cannot exchange names, `_install_by_moving` does it in two.
        Returns `None` when what came out was `current`, or another writer's
        object as it is now kept.
        """
        slot = f"{_SLOT_PREFIX}{preimage}"
        for taken in (preimage, slot, f"{slot}{_OUT_SUFFIX}"):
            if self._lstat(versions, taken) is not None:
                raise _refuse("preimage_version_id", FilesReason.EXISTS)
        try:
            os.link(temporary, slot, src_dir_fd=staging, dst_dir_fd=versions, follow_symlinks=False)
        except FileExistsError:
            raise
        except OSError as error:
            # A link that reports an error may still have been made.
            self._dropped(versions, slot)
            if error.errno in _LINK_UNSUPPORTED:
                raise StrategyRefusal("link_unsupported") from None
            raise
        linked = attempted = False
        slot_is_ours = True
        try:
            exchanges = self._can_exchange(versions, slot)
            if not exchanges and not self._can_move_out(versions, slot):
                raise StrategyRefusal("exchange_unsupported")
            self._recheck(parent, name, current, "path")
            self._after_recheck("publish")
            # Set first: a link that reports an error may still have been made, and
            # left behind it is a second name that makes the live file unusable.
            linked = True
            try:
                os.link(
                    name, preimage, src_dir_fd=parent, dst_dir_fd=versions, follow_symlinks=False
                )
            except FileExistsError:
                linked = False
                raise _refuse("preimage_version_id", FilesReason.EXISTS) from None
            except OSError as error:
                if error.errno not in _LINK_UNSUPPORTED:
                    raise
                probe = self._lstat(parent, name)
                if probe is None or not _same_file(probe, current):
                    raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED) from None
                raise StrategyRefusal("link_unsupported") from None
            kept = self._lstat(versions, preimage)
            if kept is None or not _same_file(kept, current) or kept.st_nlink != 2:
                raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
            placed = self._lstat(versions, slot)
            if placed is None or not _same_file(placed, staged):
                slot_is_ours = placed is not None and _same_inode(placed, staged)
                raise _refuse("upload_id", FilesReason.EXTERNAL_CHANGE_DETECTED)
            os.fsync(versions)
            came_out = slot
            if not exchanges:
                came_out = self._install_by_moving(
                    versions, slot, parent, name, staged, preimage, current
                )
            attempted = exchanges
            try:
                if exchanges:
                    _rename_at(_EXCHANGE, versions, slot, parent, name)
            except OSError as error:
                # An error is not proof that nothing happened: an exchange that
                # took effect is examined below like any other.
                if not self._exchanged(versions, slot, staged, preimage, current):
                    attempted = False
                    if isinstance(error, FileNotFoundError):
                        raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED) from None
                    if error.errno in _RENAME_UNSUPPORTED:
                        raise StrategyRefusal("exchange_unsupported") from None
                    raise
        except UncertainInstall:
            raise
        except BaseException:
            # Before the exchange was attempted nothing is in doubt, whatever
            # fails here: the private names this call made are taken back, and
            # the target is left alone. After it, only what the slot shows counts.
            if attempted and self._exchanged(versions, slot, staged, preimage, current):
                raise self._unproven(versions, preimage, current, slot) from None
            if slot_is_ours:
                self._dropped(versions, slot)
            self._dropped(versions, f"{slot}{_PROBE_SUFFIX}")
            self._dropped(versions, f"{slot}{_PROBE_SUFFIX}{_OUT_SUFFIX}")
            if linked:
                self._dropped(versions, preimage)
            raise
        slot = came_out
        displaced = self._seen(versions, slot)
        if displaced is None:
            raise self._unproven(versions, preimage, current, slot)
        foreign = None
        if not _same_file(displaced, current) or displaced.st_nlink != 2:
            foreign = self._keep_displaced(versions, slot, displaced, current, preimage)
        clean = self._attempted(os.fsync, parent)
        if foreign is None:
            clean &= self._dropped(versions, slot)
        clean &= self._attempted(os.unlink, temporary, dir_fd=staging)
        clean &= self._attempted(os.fsync, versions)
        clean &= self._attempted(os.fsync, staging)
        if foreign is None:
            if not clean:
                raise self._uncertain(UncertainInstall.UNVERIFIED, versions, preimage, current)
            return None
        # A displaced object outranks a failed cleanup: its id is known only
        # here, and without it the kept bytes would have no history row.
        displaced_id, kept, synced = foreign
        original = self._preimage(versions, preimage, current)
        return _Displaced(displaced_id, kept, original, clean and synced and original.seen)

    def _exchanged(
        self,
        versions: int,
        slot: str,
        staged: os.stat_result,
        preimage: str,
        current: os.stat_result,
    ) -> bool:
        """Whether an attempted exchange happened: the slot no longer holds the staged object.

        A slot that cannot be examined, or is gone, answers neither way.
        """
        placed = self._seen(versions, slot)
        if placed is None:
            raise self._unproven(versions, preimage, current, slot)
        return not _same_inode(placed, staged)

    def _preimage(self, versions: int, preimage: str, current: os.stat_result) -> _Preimage:
        """The preimage as kept: it may have been edited, or linked elsewhere, since `current`.

        Unedited, it keeps the token it was observed with at the path.
        """
        kept = self._seen(versions, preimage)
        if kept is None:
            return _Preimage(_token(current), current.st_size, readable=False, seen=False)
        version = _token(current if _same_file(kept, current) else kept)
        readable = S_ISREG(kept.st_mode) and not _hard_linked(kept)
        return _Preimage(version, kept.st_size, readable, seen=True)

    def _seen(self, directory: int, name: str) -> os.stat_result | None:
        """`_lstat` after the exchange, where an error proves nothing and hides nothing."""
        try:
            return self._lstat(directory, name)
        except OSError:
            return None

    def _uncertain(
        self, code: str, versions: int, preimage: str, current: os.stat_result, *names: str
    ) -> UncertainInstall:
        """An uncertain replacement, with its preimage described as it is kept now."""
        kept = self._preimage(versions, preimage, current)
        return UncertainInstall(
            code,
            preimage_version_id=preimage,
            preimage_version=kept.version,
            preimage_size=kept.size,
            preimage_readable=kept.readable,
            kept_names=names,
        )

    def _unproven(
        self, versions: int, preimage: str, current: os.stat_result, *names: str
    ) -> UncertainInstall:
        """Indeterminate, naming what is kept: the only record of where it is."""
        return self._uncertain(UncertainInstall.INDETERMINATE, versions, preimage, current, *names)

    def _dropped(self, versions: int, name: str) -> bool:
        """Unlink one private name, tried twice: left behind, it is a second name of a
        kept or live file, whose bytes are then never read out."""
        return self._attempted(os.unlink, name, dir_fd=versions) or self._attempted(
            os.unlink, name, dir_fd=versions
        )

    @staticmethod
    def _attempted(call: Callable[..., None], *arguments: int | str, **where: int) -> bool:
        """Run one step after the exchange; whether it worked, never an exception."""
        try:
            call(*arguments, **where)
        except OSError:
            return False
        return True

    def _keep_displaced(
        self,
        versions: int,
        slot: str,
        displaced: os.stat_result,
        current: os.stat_result,
        preimage: str,
    ) -> tuple[str, os.stat_result, bool]:
        """Keep another writer's object that the exchange took out of the name.

        It is never put back and never unlinked. An in-place edit of the
        observed file is the preimage's own inode: that one object is both, and
        the slot's extra name is dropped. Anything else, whatever its kind, gets
        its own version id under `versions`, by an exclusive rename of the slot.
        Returns the id, the object as kept, and whether every step worked: a
        failed drop or sync leaves the object kept, so it is still reported.
        """
        if _same_inode(displaced, current):
            dropped = self._dropped(versions, slot)
            synced = self._attempted(os.fsync, versions)
            kept = self._seen(versions, preimage)
            if kept is None or not _same_inode(kept, current):
                raise self._unproven(versions, preimage, current, preimage, slot)
            return preimage, kept, dropped and synced
        displaced_id = displaced_version_id(preimage)
        moved = True
        try:
            _rename_at(_EXCLUSIVE, versions, slot, versions, displaced_id)
        except OSError as error:
            # The volume exchanged names, so it renames; the id is this preimage's own.
            moved = error.errno in _RENAME_UNSUPPORTED and self._attempted(
                os.rename, slot, displaced_id, src_dir_fd=versions, dst_dir_fd=versions
            )
        synced = self._attempted(os.fsync, versions)
        kept = self._seen(versions, displaced_id)
        if kept is None or not _same_inode(kept, displaced):
            names = (displaced_id,) if moved else (slot, displaced_id)
            raise self._unproven(versions, preimage, current, *names)
        return displaced_id, kept, synced

    def publication_support(self) -> PublicationSupport:
        """Asked with private files under `versions` only: exclusive create, links, and
        an exchange of names or a rename that does not overwrite."""
        with ExitStack() as stack, _translated():
            try:
                versions = self._control(stack, VERSIONS, create=True)
                if versions is None:  # pragma: no cover - created above
                    raise _unavailable()
                source, target, linked = (f".probe-{secrets.token_hex(12)}" for _ in range(3))
                _close(os.open(source, _CREATE_FLAGS, _STAGED_MODE, dir_fd=versions))
            except OSError as error:
                if error.errno in _READ_ONLY:
                    return PublicationSupport(create_exclusive=None, conditional_replace=None)
                raise
            try:
                try:
                    self._create_exclusively(versions, source, versions, target)
                    exclusive = True
                except StrategyRefusal:
                    exclusive = False
                    os.rename(source, target, src_dir_fd=versions, dst_dir_fd=versions)
                except UncertainInstall:
                    raise _unavailable() from None
                replace = False
                try:
                    os.link(target, linked, src_dir_fd=versions, dst_dir_fd=versions)
                except OSError as error:
                    if error.errno not in _LINK_UNSUPPORTED:
                        raise
                else:
                    _close(os.open(source, _CREATE_FLAGS, _STAGED_MODE, dir_fd=versions))
                    replace = self._can_exchange(versions, source) or self._can_move_out(
                        versions, source
                    )
                return PublicationSupport(create_exclusive=exclusive, conditional_replace=replace)
            finally:
                for name in (source, target, linked):
                    with suppress(FileNotFoundError):
                        os.unlink(name, dir_fd=versions)

    def _observed_install(
        self, held: int, staged: os.stat_result, sha256: str, path: WorkspacePath
    ) -> FileWorkspaceEntry | None:
        """This attempt's object, observed at `path` walked again from the root.

        `None` when the name holds anything else or the object was edited.
        Everything reported comes from `held`.
        """
        try:
            with ExitStack() as stack:
                named = self._lstat(self._directory(stack, path.parent, "path"), path.name)
                before = os.fstat(held)
                if named is None or not _same_file(before, staged) or _hard_linked(before):
                    return None
                if _token(named) != _token(before) or _hash_descriptor(held)[1] != sha256:
                    return None
                named = self._lstat(self._directory(stack, path.parent, "path"), path.name)
                if named is None or _token(named) != _token(before):
                    return None
                if _token(os.fstat(held)) != _token(before):
                    return None
        except (OSError, FilesRefusal, FileWorkspaceUnavailableError):
            return None
        return _entry(path.text, path.name, before)

    def write_text(
        self,
        path: str,
        text: str,
        *,
        expected_version: str | None = None,
        preimage_version_id: str | None = None,
    ) -> FileWorkspacePublication:
        file_path = parse_path(path)
        self._sdcr_create(file_path.text, directory=False, expected_version=expected_version)
        if type(text) is not str:
            raise FilesArgumentError("text", "type")
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError:
            raise FilesArgumentError("text", "pattern") from None
        if len(data) > MAX_WRITE_TEXT_BYTES:
            raise _refuse("text", FilesReason.TOO_LARGE)
        if expected_version is not None:
            validate_version_token(expected_version)
        with ExitStack() as stack, _translated():
            parent, current, preimage = self._target(
                stack, file_path, expected_version, preimage_version_id
            )
            self.ensure_free_space(len(data))
            staging = self._control(stack, STAGING, create=True)
            if staging is None:  # pragma: no cover - created above
                raise _unavailable()
            temporary = f".text-{secrets.token_hex(12)}"
            writer = os.open(temporary, _CREATE_FLAGS, _STAGED_MODE, dir_fd=staging)
            try:
                try:
                    _write_all(writer, data, 0)
                    _publishable(writer, self._access_in(parent))
                    os.fsync(writer)
                    staged = os.fstat(writer)
                finally:
                    _close(writer)
                return self._publish(
                    stack, staging, temporary, staged, file_path, parent, current, preimage
                )
            finally:
                self._discard_quietly(staging, temporary)

    # ---- upload staging ------------------------------------------------------------

    def begin_upload(self, upload_id: str, *, publication: bool = False) -> None:
        name = _file_id(upload_id, UPLOAD_ID_PREFIX, "upload_id")
        other = name + _PUBLICATION_SUFFIX
        if publication:
            name, other = other, name
        with ExitStack() as stack, _translated():
            staging = self._control(stack, STAGING, create=True)
            if staging is None:  # pragma: no cover - created above
                raise _unavailable()
            if self._lstat(staging, other) is not None:
                raise _refuse("upload_id", FilesReason.EXISTS)
            try:
                descriptor = os.open(name, _CREATE_FLAGS, _STAGED_MODE, dir_fd=staging)
            except FileExistsError:
                raise _refuse("upload_id", FilesReason.EXISTS) from None
            try:
                os.fsync(descriptor)
            finally:
                _close(descriptor)
            os.fsync(staging)

    def _staged(self, stack: ExitStack, upload_id: str) -> tuple[int, str, os.stat_result]:
        name = _file_id(upload_id, UPLOAD_ID_PREFIX, "upload_id")
        staging = self._required_control(stack, STAGING, "upload_id")
        status = self._lstat(staging, name)
        marked = self._lstat(staging, name + _PUBLICATION_SUFFIX)
        if status is not None and marked is not None:
            raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)  # two origins
        if status is None:
            name, status = name + _PUBLICATION_SUFFIX, marked
        if status is None:
            raise _refuse("upload_id", FilesReason.NOT_FOUND)
        if not S_ISREG(status.st_mode):
            raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
        return staging, name, status

    def upload_is_publication(self, upload_id: str) -> bool:
        with ExitStack() as stack, _translated():
            return self._staged(stack, upload_id)[1].endswith(_PUBLICATION_SUFFIX)

    @contextmanager
    def exclusive_upload(self, upload_id: str) -> Iterator[None]:
        with ExitStack() as stack:
            with _translated():
                staging, name, _status = self._staged(stack, upload_id)
                if not name.endswith(_PUBLICATION_SUFFIX):
                    raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
                descriptor = os.open(name, _READ_FLAGS, dir_fd=staging)
                stack.callback(_close, descriptor)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise FileWorkspaceBusyError from None
                # The lock is the inode's: the name must still lead to it.
                named = self._lstat(staging, name)
                if named is None:
                    raise _refuse("upload_id", FilesReason.NOT_FOUND)
                if not _same_inode(os.fstat(descriptor), named):
                    raise FileWorkspaceBusyError
            yield

    def restart_upload(self, upload_id: str) -> None:
        with ExitStack() as stack, _translated():
            staging, name, status = self._staged(stack, upload_id)
            if not name.endswith(_PUBLICATION_SUFFIX):
                raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
            descriptor = os.open(name, _APPEND_FLAGS, dir_fd=staging)
            stack.callback(_close, descriptor)
            held = os.fstat(descriptor)
            if _hard_linked(held) or not _same_inode(held, status):
                raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
            os.ftruncate(descriptor, 0)
            os.fsync(descriptor)

    def upload_offset(self, upload_id: str) -> int:
        with ExitStack() as stack, _translated():
            _staging, _name, status = self._staged(stack, upload_id)
            if _hard_linked(status):
                raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
            return status.st_size

    def append_upload(
        self, upload_id: str, offset: int, chunks: Iterable[bytes], *, limit: int
    ) -> int:
        start = _bounded_int(offset, "Upload-Offset", 0)
        ceiling = _bounded_int(limit, "limit", 0)
        with ExitStack() as stack, _translated():
            staging, name, status = self._staged(stack, upload_id)
            try:
                descriptor = os.open(name, _APPEND_FLAGS, dir_fd=staging)
            except OSError as error:
                if error.errno in _NOT_A_DIRECTORY_OR_LINK:
                    raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY) from None
                raise
            stack.callback(_close, descriptor)
            held = os.fstat(descriptor)
            # The descriptor writes: it must be the single-linked inode `lstat`
            # observed, or it could write through a host hard link outside the root.
            if not S_ISREG(held.st_mode) or _hard_linked(held) or not _same_inode(held, status):
                raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
            if held.st_size != start:
                raise _refuse("Upload-Offset", FilesReason.OFFSET_MISMATCH)
            position = start
            try:
                for chunk in chunks:
                    if not isinstance(chunk, bytes | bytearray | memoryview):
                        raise FilesArgumentError("body", "type")
                    if position + len(chunk) > ceiling:
                        if position != start:  # truncating nothing would still move the token
                            os.ftruncate(descriptor, start)
                        position = start
                        raise _refuse("body", FilesReason.TOO_LARGE)
                    self.ensure_free_space(len(chunk))
                    position = _write_all(descriptor, bytes(chunk), position)
            except BaseException:
                # Keep what was appended, but never let a failing `fsync`
                # replace the error that interrupted the append.
                with suppress(OSError):
                    os.fsync(descriptor)
                raise
            os.fsync(descriptor)
            return position

    def upload_digest(self, upload_id: str) -> tuple[int, str, str]:
        with ExitStack() as stack, _translated():
            staging, name, status = self._staged(stack, upload_id)
            descriptor = self._open_file(stack, staging, name, status, "upload_id")
            length, sha256 = _hash_descriptor(descriptor)
            # The digest is bound to the fingerprint it was read under: a change
            # while hashing moves it, so the bytes are not vouched for.
            staged_version = _token(status)
            if _token(os.fstat(descriptor)) != staged_version:
                raise _refuse("upload_id", FilesReason.EXTERNAL_CHANGE_DETECTED)
            return length, sha256, staged_version

    def discard_upload(self, upload_id: str) -> bool:
        name = _file_id(upload_id, UPLOAD_ID_PREFIX, "upload_id")
        with ExitStack() as stack, _translated():
            staging = self._control(stack, STAGING, create=False)
            if staging is None:
                return False
            status = self._lstat(staging, name)
            if status is None:
                name += _PUBLICATION_SUFFIX
                status = self._lstat(staging, name)
            if status is None:
                return False
            if not S_ISREG(status.st_mode):
                raise _refuse("upload_id", FilesReason.UNSUPPORTED_ENTRY)
            try:
                os.unlink(name, dir_fd=staging)
            except FileNotFoundError:
                return False
            os.fsync(staging)
            return True

    def staged_uploads(self) -> tuple[str, ...]:
        with ExitStack() as stack, _translated():
            staging = self._control(stack, STAGING, create=False)
            if staging is None:
                return ()
            names = os.listdir(staging)  # noqa: PTH208 - a descriptor
        found = {name.removesuffix(_PUBLICATION_SUFFIX) for name in names}
        return tuple(
            sorted(name for name in found if parse_file_id(name, UPLOAD_ID_PREFIX) is not None)
        )

    def reap_uploads(self, upload_ids: Iterable[str]) -> int:
        return sum(1 for upload_id in upload_ids if self.discard_upload(upload_id))

    def publish_upload(
        self,
        upload_id: str,
        path: str,
        *,
        length: int,
        sha256: str,
        expected_version: str | None = None,
        preimage_version_id: str | None = None,
        staged_version: str | None = None,
        publication: PublicationBinding | None = None,
    ) -> FileWorkspacePublication:
        if publication is not None:
            publication.require(replace=expected_version is not None)
        file_path = parse_path(path)
        self._sdcr_create(file_path.text, directory=False, expected_version=expected_version)
        claimed_length = _bounded_int(length, "length", 0)
        claimed_sha256 = validate_sha256(sha256)
        if expected_version is not None:
            validate_version_token(expected_version)
        if staged_version is not None:
            validate_version_token(staged_version, "staged_version")
        with ExitStack() as stack, _translated():
            staging, name, status = self._staged(stack, upload_id)
            if name.endswith(_PUBLICATION_SUFFIX) is (publication is None):
                raise StrategyRefusal("origin_mismatch")
            descriptor = self._open_file(stack, staging, name, status, "upload_id")
            if staged_version is None:
                staged_length, staged_sha256 = _hash_descriptor(descriptor)
                if (staged_length, staged_sha256) != (claimed_length, claimed_sha256):
                    raise _refuse("sha256", FilesReason.DIGEST_MISMATCH)
            else:
                # Already hashed by `upload_digest` under `staged_version`: the
                # held descriptor is that inode, unchanged since (`_open_file`
                # proved it matches `status`), so it is not read again.
                if _token(status) != staged_version:
                    raise _refuse("upload_id", FilesReason.EXTERNAL_CHANGE_DETECTED)
                if status.st_size != claimed_length:
                    raise _refuse("sha256", FilesReason.DIGEST_MISMATCH)
            if _token(os.fstat(descriptor)) != _token(status):
                raise _refuse("upload_id", FilesReason.EXTERNAL_CHANGE_DETECTED)
            parent, current, preimage = self._target(
                stack, file_path, expected_version, preimage_version_id
            )
            self.ensure_free_space(0)
            # Private while staged; the published mode is given just before
            # publication (it moves `ctime`, so the staged fingerprint is re-read
            # and that post-`fchmod` fingerprint is what `_publish` compares).
            _publishable(descriptor, self._access_in(parent))
            staged = os.fstat(descriptor)
            try:
                if publication is not None:
                    return self._publish_bound(
                        stack, staging, name, descriptor, claimed_sha256,
                        file_path, parent, current, preimage,
                    )  # fmt: skip
                return self._publish(
                    stack, staging, name, staged, file_path, parent, current, preimage
                )
            except BaseException:
                self._keep_private(descriptor, staging, name)
                raise

    @staticmethod
    def _keep_private(descriptor: int, staging: int, name: str) -> None:
        """Put a still-staged upload back to 0600 after a refused publication; best effort.

        Only while the staging name still holds this single-linked inode: once a
        published name shares it, its mode is the published one.
        """
        with suppress(OSError):
            held = os.fstat(descriptor)
            current = os.stat(name, dir_fd=staging, follow_symlinks=False)
            staged = _same_inode(held, current) and not _hard_linked(held)
            if staged and not _has_folder_acl(descriptor):
                os.fchmod(descriptor, _STAGED_MODE)

    # ---- downloads -------------------------------------------------------------------

    def open_download(self, path: str, *, expected_version: str) -> FileWorkspaceReader:
        file_path = parse_path(path)
        validate_version_token(expected_version)
        with ExitStack() as stack, _translated():
            parent = self._directory(stack, file_path.parent, "path")
            status = self._lstat(parent, file_path.name)
            if status is None:
                raise _refuse("path", FilesReason.NOT_FOUND)
            if not S_ISREG(status.st_mode):
                raise _refuse("path", FilesReason.UNSUPPORTED_ENTRY)
            if _token(status) != expected_version:
                raise _refuse("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
            return self._hand_over(parent, file_path.name, status, "path")

    def open_preserved_version(self, version_id: str) -> FileWorkspaceReader:
        name = _file_id(version_id, VERSION_ID_PREFIX, "version_id")
        with ExitStack() as stack, _translated():
            versions = self._required_control(stack, VERSIONS, "version_id")
            status = self._lstat(versions, name)
            if status is None:
                raise _refuse("version_id", FilesReason.NOT_FOUND)
            if not S_ISREG(status.st_mode):
                raise _refuse("version_id", FilesReason.UNSUPPORTED_ENTRY)
            return self._hand_over(versions, name, status, "version_id")

    def open_staged_upload(self, upload_id: str) -> FileWorkspaceReader:
        with ExitStack() as stack, _translated():
            staging, name, status = self._staged(stack, upload_id)
            return self._hand_over(staging, name, status, "upload_id")

    def _hand_over(
        self, directory: int, name: str, status: os.stat_result, field: str
    ) -> FileWorkspaceReader:
        """Open the file and give its descriptor (not closed here) to a reader."""
        with ExitStack() as own:
            descriptor = self._open_file(own, directory, name, status, field)
            reader = _HeldFile(descriptor, os.fstat(descriptor))
            own.pop_all()
        return reader

    # ---- space -----------------------------------------------------------------------

    def ensure_free_space(self, required_bytes: int) -> None:
        required = _bounded_int(required_bytes, "required_bytes", 0)
        with ExitStack() as stack, _translated():
            usage = os.statvfs(self._open_root(stack))
        if usage.f_bavail * usage.f_frsize - required < self._reserve:
            raise _refuse("workspace", FilesReason.QUOTA)

    def storage_observation(self) -> StorageObservation:
        with ExitStack() as stack, _translated():
            root = self._open_root(stack)
            usage = os.statvfs(root)
        return StorageObservation(
            block_size=usage.f_frsize,
            free_bytes=usage.f_bavail * usage.f_frsize,
            # btrfs answers zero total inodes: it has no fixed table to run out of.
            free_inodes=usage.f_favail if usage.f_files else None,
        )

    # ---- cleanup -------------------------------------------------------------------

    @staticmethod
    def _discard_quietly(directory: int, name: str) -> None:
        with suppress(OSError):
            os.unlink(name, dir_fd=directory)

    @staticmethod
    def _discard_tree_quietly(directory: int, name: str) -> None:
        with suppress(OSError):
            shutil.rmtree(name, dir_fd=directory)
