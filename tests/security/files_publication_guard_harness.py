"""Fixture and instruments for the publication replacement guard (BWFP R04, F05, WP2 B).

**The seam.** No publication dispatcher exists, so two small adapters stand in
for it and nothing below them is replaced:

* `World.direct` performs the store and history calls of
  `FileWorkspaceApplication._finalize_open` with a `PublicationBinding`;
  it stages with the publication origin, as a WP3 stage would have to;
* `World.pend` writes the pending change a publication's requester writes, with
  the binding inside its digest-bound `arguments`; the real
  `FileApprovalOperator` then applies it through the real store.

`_Decisions` is the operator's ledger here: it admits every request, so that the
layers below it are what refuses. The real one is tested in `tests/database`.

The rows are in memory: no result here is evidence about a ledger, a worker, a
reservation or their recovery.

`BWFP_LINK_VOLUMES` and `BWFP_NOLINK_VOLUMES` (`name=/mount,...`) name disposable
mounts; `BWFP_EVIDENCE` a JSON Lines file. Without them the tests use the
temporary directory, which is **not** an isolated mount.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import timedelta
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.test_file_workspace_application import NOW, PRINCIPAL, _Rows

from my_pa.application.file_publication import AttemptStart, InstallOutcome
from my_pa.application.file_workspace import (
    ComposedFileWorkspace,
    FileWorkspaceApplication,
    pending_binding,
)
from my_pa.application.file_workspace_approval import BoundAttempt, FileApprovalOperator
from my_pa.contracts.ports import FilePendingChange, FileWorkspaceUnavailableError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    PublicationBinding,
    StrategyRefusal,
    UncertainInstall,
)
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace import store as store_module
from my_pa.infrastructure.file_workspace.pending import FilesystemPendingChanges
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore

ORIGINAL = b"synthetic original\n"
REPLACEMENT = b"synthetic replacement\n"
LOCAL_REF = "local_principal:synthetic"
LINK = "preserve_by_link_v1"


def binding(strategy: object = LINK, attempt: str = "attempt-1") -> PublicationBinding:
    return PublicationBinding("fwpub_synthetic1", "item-1", attempt, strategy)


# ---- instruments ---------------------------------------------------------------------


def swap(directory: int, first: str, second: str) -> None:
    """The platform's name exchange, which the store has no call for (as 0x2 on both)."""
    libc = ctypes.CDLL(None, use_errno=True)
    call = libc.renameatx_np if sys.platform == "darwin" else libc.renameat2
    if call(directory, first.encode(), directory, second.encode(), ctypes.c_uint(2)) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def without_exchange(monkeypatch: Any) -> None:  # noqa: ANN401
    """The store on a volume like DSM's (kernel 4.4, btrfs): `EINVAL` to every exchange."""
    real = store_module._rename_at

    def refused(flag: int, *names: Any) -> None:  # noqa: ANN401
        if flag == store_module._EXCHANGE:
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
        real(flag, *names)

    refused.refuses = True  # type: ignore[attr-defined]
    monkeypatch.setattr(store_module, "_rename_at", refused)


def _refused_exchange(event: dict[str, Any]) -> bool:
    """An exchange or exclusive rename that failed changed nothing."""
    return event["call"] in {"exchange", "rename-exclusive"} and event["errno"] is not None


@dataclass
class Recorder:
    """Every namespace and truncating call, with the directories resolved to inodes."""

    root: int
    name: str
    events: list[dict[str, Any]] = field(default_factory=list)

    def _is_target(self, name: object, directory: int | None) -> bool:
        if directory is None:
            return False
        return name == self.name and os.fstat(directory).st_ino == self.root

    def note(self, call: str, source: bool, target: bool, code: int | None) -> None:
        self.events.append(
            {
                "call": call,
                "original_is_source": source,
                "original_is_destination": target,
                "errno": None if code is None else errno.errorcode.get(code, str(code)),
            }
        )

    @property
    def mutations(self) -> list[dict[str, Any]]:
        """Calls that would unbind, move, overwrite or truncate the original's name.

        A `link` *from* the original adds a name and unbinds nothing, so it is
        not one of them; a rename, unlink or open-for-write that names it is.
        """
        return [
            event
            for event in self.events
            if (event["original_is_destination"] and not _refused_exchange(event))
            or (
                event["original_is_source"]
                and event["call"] != "link"
                and not _refused_exchange(event)
            )
        ]

    @property
    def sequence(self) -> list[str]:
        return [
            event["call"]
            + ("<original" if event["original_is_source"] else "")
            + (">original" if event["original_is_destination"] else "")
            + (f":{event['errno']}" if event["errno"] else "")
            for event in self.events
        ]


@contextmanager
def recorded(
    root: Path,
    name: str,
    *,
    fail_link: int | None = None,
    fail_after: int | None = None,
    fail_unlink: Callable[[str], bool] | None = None,
    after: Callable[[str], None] | None = None,
) -> Iterator[Recorder]:
    """Record every call; `fail_link` injects that errno for a link of the original only.

    `after(event)` runs after `link`, `link-refused`, `rename-original`, `fsync` and an
    `exchange` of the original's name, so
    a test can act (or die) between two system calls. `fail_after` injects an errno
    for a first link that names the original and has already taken effect;
    `fail_unlink(name)` chooses unlinks that fail with `EIO` and do nothing. An
    exchange is seen when it goes through `swap` or the store's `_rename_at`, its
    only route to one (`test_the_store_exchanges_only_to_install_and_probe` reads it).
    """
    recorder = Recorder(root.stat().st_ino, name)
    real = {
        call: getattr(os, call) for call in ("link", "rename", "replace", "unlink", "rmdir", "open")
    }
    real_fsync, real_flagged = os.fsync, store_module._rename_at
    act = after or (lambda _event: None)

    def two_names(call: str) -> Callable[..., None]:
        def wrapped(
            source: Any,  # noqa: ANN401
            target: Any,  # noqa: ANN401
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
            **more: Any,  # noqa: ANN401
        ) -> None:
            is_source = recorder._is_target(source, src_dir_fd)
            is_target = recorder._is_target(target, dst_dir_fd)
            code: int | None = None
            try:
                if call == "link" and is_source and fail_link is not None:
                    raise OSError(fail_link, os.strerror(fail_link))
                real[call](source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, **more)
                if call == "link" and is_target and fail_after is not None:
                    raise OSError(fail_after, os.strerror(fail_after))
            except OSError as error:
                code = error.errno
                raise
            finally:
                recorder.note(call, is_source, is_target, code)
                if call == "link" and is_source:
                    act("link" if code is None else "link-refused")
                elif is_source and code is None:
                    act("rename-original")

        return wrapped

    def one_name(call: str) -> Callable[..., None]:
        def wrapped(name: Any, *, dir_fd: int | None = None) -> None:  # noqa: ANN401
            code: int | None = None
            hit = recorder._is_target(name, dir_fd)
            try:
                if call == "unlink" and fail_unlink is not None and fail_unlink(str(name)):
                    raise OSError(errno.EIO, os.strerror(errno.EIO))
                real[call](name, dir_fd=dir_fd)
            except OSError as error:
                code = error.errno
                raise
            finally:
                recorder.note(call, hit, False, code)

        return wrapped

    def opened(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:  # noqa: ANN401
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC) and recorder._is_target(path, dir_fd):
            recorder.note("open-for-write", False, True, None)
        return int(real["open"](path, flags, mode, dir_fd=dir_fd))

    def synced(descriptor: int) -> None:
        real_fsync(descriptor)
        recorder.note("fsync", False, False, None)
        act("fsync")

    def flagged(flag: int, source: int, name: str, target: int, target_name: str) -> None:
        code: int | None = None
        try:
            real_flagged(flag, source, name, target, target_name)
        except OSError as error:
            code = error.errno
            raise
        finally:
            exchanged = flag == store_module._EXCHANGE
            named = recorder._is_target(target_name, target)
            recorder.note(
                "exchange" if exchanged else "rename-exclusive",
                recorder._is_target(name, source),
                named,
                code,
            )
            installs = exchanged or (name.startswith(".install-") and not name.endswith(".out"))
            if installs and named and code is None:
                act("exchange")  # the new object has just got the name, by one call or two

    def swapped(directory: int, first: str, second: str) -> None:
        real_swap(directory, first, second)
        recorder.note(
            "exchange",
            recorder._is_target(first, directory),
            recorder._is_target(second, directory),
            None,
        )

    module = sys.modules[__name__]
    real_swap = swap
    os.link, os.rename, os.replace = (two_names(c) for c in ("link", "rename", "replace"))
    os.unlink, os.rmdir = (one_name(c) for c in ("unlink", "rmdir"))
    os.open, os.fsync = opened, synced
    if hasattr(real_flagged, "refuses"):
        flagged.refuses = True  # type: ignore[attr-defined]
    store_module._rename_at = flagged
    module.swap = swapped  # type: ignore[attr-defined]
    try:
        yield recorder
    finally:
        for call, function in real.items():
            setattr(os, call, function)
        os.fsync = real_fsync
        store_module._rename_at = real_flagged
        module.swap = real_swap  # type: ignore[attr-defined]


def identity(path: Path) -> dict[str, Any]:
    """The name's binding and content; `ctime_ns` moves on any link, rename or chmod."""
    try:
        status = path.lstat()
    except FileNotFoundError:
        return {"bound": False}
    return {
        "bound": True,
        "dev": status.st_dev,
        "ino": status.st_ino,
        "nlink": status.st_nlink,
        "size": status.st_size,
        "mtime_ns": status.st_mtime_ns,
        "ctime_ns": status.st_ctime_ns,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


class Watcher:
    """A second thread that keeps asking whether the name is bound."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.samples = self.absent = 0

    def _run(self) -> None:
        while not self._stop.is_set():
            self.samples += 1
            self.absent += not os.path.lexists(self._path)

    def __enter__(self) -> Watcher:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()


# ---- the world -----------------------------------------------------------------------


class _Decisions:
    """`PublicationDecisions` without a ledger (see the module docstring)."""

    def __init__(self, world: World) -> None:
        self._world = world

    def _nothing(self, *_arguments: object, **_more: object) -> None: ...

    recover = tidy = confirm = ready = decline = close = settle_directory = _nothing

    def start(self, change: FilePendingChange) -> BoundAttempt:
        return BoundAttempt(AttemptStart(f"fwatt_{secrets.token_hex(16)}", None), None)

    def settle(
        self, change: FilePendingChange, attempt: BoundAttempt, outcome: InstallOutcome
    ) -> None:
        for kept in outcome.kept:
            row = SimpleNamespace(version=kept.version, size=kept.size)
            self._world._history(kept.version_id, change.arguments["path"], row)


class World:
    """One root holding `f`, a direct store over it, and an approval workspace over it."""

    def __init__(self, base: Path, state: Path) -> None:
        self.root, self.state = base / "root", state / "state"
        for directory in (self.root, self.state):
            directory.mkdir(parents=True, exist_ok=True)
        self.target = self.root / "f"
        self.store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        self.staging = FilesystemFileWorkspaceStore(self.state, disk_reserve_bytes=0)
        self.pending = FilesystemPendingChanges(self.state)
        self.rows = _Rows()
        self.at = NOW
        self.space = ComposedFileWorkspace(
            workspace_id="work",
            store=FilesystemFileWorkspaceStore(
                self.root,
                disk_reserve_bytes=0,
                require_read_only_mount=True,
                read_only_probe=lambda _descriptor: True,
            ),
            write_mode=WriteMode.APPROVAL,
            staging=self.staging,
            pending=self.pending,
        )
        self.files = FileWorkspaceApplication(workspaces=(self.space,))
        self.operator = FileApprovalOperator(
            workspaces=(self.space,),
            unit_of_work=lambda: nullcontext(SimpleNamespace(file_workspace=self.rows)),  # type: ignore[arg-type,return-value]
            standing=None,
            remote_writes_enabled=True,
            apply_stores={"work": self.store},
            clock=lambda: self.at,
            publications=_Decisions(self),
        )

    def original(self) -> str:
        self.target.write_bytes(ORIGINAL)
        return self.store.stat("f").version

    @cached_property
    def exchanges(self) -> bool:
        """Whether this volume swaps two names in one call, asked outside the store."""
        if hasattr(store_module._rename_at, "refuses"):
            return False
        names = [self.root.parent / f"swap-{n}" for n in range(2)]
        for name in names:
            name.touch()
        directory = os.open(self.root.parent, os.O_RDONLY)
        try:
            swap(directory, names[0].name, names[1].name)
        except OSError:
            return False
        finally:
            os.close(directory)
            for name in names:
                name.unlink()
        return True

    @property
    def replaces(self) -> bool:
        """Whether a publication may replace here: by an exchange, or by two safe renames."""
        first, second = (self.root.parent / f"move-{n}" for n in range(2))
        first.touch()
        directory = os.open(self.root.parent, os.O_RDONLY)
        try:
            store_module._rename_at(
                store_module._EXCLUSIVE, directory, first.name, directory, second.name
            )
        except OSError:
            return self.exchanges
        finally:
            os.close(directory)
            for name in (first, second):
                name.unlink(missing_ok=True)
        return True

    def stage(
        self,
        store: FilesystemFileWorkspaceStore,
        payload: bytes = REPLACEMENT,
        *,
        origin: bool = False,
    ) -> str:
        upload_id = issue_identifier(IdKind.FILE_UPLOAD)
        store.begin_upload(upload_id, publication=origin)
        store.append_upload(upload_id, 0, [payload], limit=len(payload))
        return upload_id

    # The direct adapter: `_finalize_open`'s store and history calls, bound.
    def direct(
        self,
        expected: str | None,
        publication: PublicationBinding | None,
        *,
        path: str = "f",
        payload: bytes = REPLACEMENT,
        upload_id: str | None = None,
        origin: bool | None = None,
    ) -> dict[str, Any]:
        origin = publication is not None if origin is None else origin
        upload_id = upload_id or self.stage(self.store, payload, origin=origin)
        length, sha256, staged = self.store.upload_digest(upload_id)
        replaced = None if expected is None else self.store.stat(path)

        def kept(facts: ExternalChangeDisplaced | UncertainInstall) -> None:
            row = SimpleNamespace(version=facts.preimage_version, size=facts.preimage_size)
            self._history(facts.preimage_version_id, path, row)

        try:
            done = self.store.publish_upload(
                upload_id,
                path,
                length=length,
                sha256=sha256,
                expected_version=expected,
                preimage_version_id=issue_identifier(IdKind.FILE_VERSION),
                staged_version=staged,
                publication=publication,
            )
        except (FilesRefusal, StrategyRefusal) as refusal:
            return {"status": "failed", "reason": refusal.code, "upload_id": upload_id}
        except ExternalChangeDisplaced as displaced:
            kept(displaced)
            edited = displaced.displaced_version_id == displaced.preimage_version_id
            if not edited and displaced.displaced_readable:
                self.rows.record_version(
                    version_id=displaced.displaced_version_id,
                    principal_id=PRINCIPAL,
                    workspace_id="work",
                    path=path,
                    version=displaced.displaced_version,
                    size=displaced.displaced_size,
                    sha256=None,
                    cause="files.upload.finalize",
                    captured_at=self.at,
                )
            return {
                "status": "conflict",
                "reason": displaced.code,
                "upload_id": upload_id,
                "result": {
                    "preimage_version_id": displaced.preimage_version_id,
                    "preimage_readable": displaced.preimage_readable,
                    "displaced_version_id": displaced.displaced_version_id,
                    "displaced_kind": displaced.displaced_kind.value,
                    "displaced_readable": displaced.displaced_readable,
                    "cleanup_complete": displaced.cleanup_complete,
                    "installed_version": displaced.installed_version,
                },
            }
        except UncertainInstall as uncertain:
            if uncertain.preimage_version_id is not None:
                kept(uncertain)
            return {
                "status": "uncertain",
                "reason": uncertain.code,
                "upload_id": upload_id,
                "result": {
                    "preimage_version_id": uncertain.preimage_version_id,
                    "preimage_readable": uncertain.preimage_readable,
                    "kept_names": list(uncertain.kept_names),
                },
            }
        except FileWorkspaceUnavailableError:
            return {"status": "failed", "reason": "unavailable", "upload_id": upload_id}
        if replaced is not None and done.preimage_version_id is not None:
            self._history(done.preimage_version_id, path, replaced)
        return {"status": "applied", "reason": None, "version": done.entry.version}

    def _history(self, version_id: str | None, path: str, replaced: Any) -> None:  # noqa: ANN401
        assert version_id is not None
        self.rows.record_version(
            version_id=version_id,
            principal_id=PRINCIPAL,
            workspace_id="work",
            path=path,
            version=replaced.version,
            size=replaced.size or 0,
            sha256=None,
            cause="files.upload.finalize",
            captured_at=self.at,
        )

    # The approval adapter: `pend_upload`'s record, bound; the operator is real.
    def pend(
        self,
        expected: str | None,
        publication: object,
        *,
        path: str = "f",
        payload: bytes = REPLACEMENT,
        absent: bool = False,
        origin: bool | None = None,
    ) -> str:
        origin = not absent if origin is None else origin
        arguments: dict[str, Any] = {"path": path, "expected_version": expected}
        if not absent:
            arguments["publication"] = (
                publication.as_arguments()
                if isinstance(publication, PublicationBinding)
                else publication
            )
        change = FilePendingChange(
            pending_change_id=issue_identifier(IdKind.FILE_PENDING_CHANGE),
            workspace_id="work",
            owner_principal_id=PRINCIPAL,
            client_ref=LOCAL_REF,
            operation="files.upload.finalize",
            arguments=arguments,
            size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            staged_upload_id=self.stage(self.staging, payload, origin=origin),
            created_at=self.at,
            expires_at=self.at + timedelta(seconds=900),
        )
        self.pending.create(change)
        return change.pending_change_id

    def approve(self, change_id: str) -> dict[str, Any]:
        change = self.pending.get(change_id)
        assert change is not None
        return self.operator.approve("work", change_id, pending_binding(change))

    def apply(
        self,
        mode: str,
        expected: str | None,
        publication: PublicationBinding | None,
        **more: Any,  # noqa: ANN401
    ) -> Callable[[], dict[str, Any]]:
        """The dispatch as one call, its request already made (the approval is delayed)."""
        if mode == "direct":
            return lambda: self.direct(expected, publication, **more)
        change = self.pend(expected, publication, absent=publication is None, **more)
        self.at += timedelta(seconds=600)
        return lambda: self.approve(change)

    def preflight(self) -> str | None:
        """What a begin preflight would learn: link one private file inside `.my-pa`."""
        probe = self.stage(self.store, b"probe")
        control = self.root / ".my-pa"
        name = control / "staging" / f"{probe}-link"
        try:
            os.link(control / "staging" / probe, name)
        except OSError as error:
            return errno.errorcode[error.errno or 0]
        finally:
            self.store.discard_upload(probe)
        name.unlink()
        return None

    @property
    def preserved(self) -> list[str]:
        versions = self.root / ".my-pa" / "versions"
        if not versions.exists():
            return []
        # macOS writes `._` companions on volumes without extended attributes.
        return sorted(p.name for p in versions.iterdir() if not p.name.startswith("."))

    def staged(self, store: str = "store") -> list[str]:
        directory = (self.root if store == "store" else self.state) / ".my-pa" / "staging"
        if not directory.exists():
            return []
        return sorted(p.name for p in directory.iterdir() if not p.name.startswith("._"))


# ---- a process that dies ---------------------------------------------------------------


#: Death points of a replacement that is not made to refuse.
SWAPPING = ("after-preimage-link", "after-exchange")


def _child(base: str, state: str, change_id: str, point: str, volume: str) -> None:
    """Approve `change_id` and die at `point` (the link refused, for the refusal points)."""
    if volume == "no-exchange":  # the parent's patch does not reach this process
        without_exchange(pytest.MonkeyPatch())
    world = World(Path(base), Path(state))

    def die(event: str) -> None:
        if (point, event) in {
            ("after-displacement", "rename-original"),
            ("after-exchange", "exchange"),
            ("after-preimage-link", "link"),
        }:
            os._exit(9)

    replace = world.pending.replace

    def persisted(change: FilePendingChange) -> None:
        final = change.status.value == "failed"
        if change.status.value == "applied" and point == "before-applied-persisted":
            os._exit(9)
        if final and point == "before-refusal-persisted":
            os._exit(9)
        replace(change)
        if final and point == "after-refusal-persisted":
            os._exit(9)

    world.pending.replace = persisted  # type: ignore[method-assign]
    refused = None if "applied" in point or point in SWAPPING else errno.EPERM
    with recorded(world.root, "f", fail_link=refused, after=die):
        world.approve(change_id)
    os._exit(0)


def emit(record: dict[str, Any]) -> None:
    target = os.environ.get("BWFP_EVIDENCE")
    if target:
        with Path(target).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": time.time_ns(), **record}, sort_keys=True) + "\n")


if __name__ == "__main__":
    _child(*sys.argv[1:6])
