"""WP-PDI-9: NAS mirror registration and source-to-mirror reconciliation (PDI-PLAT-19/20).

The existing sync (outside the product) copies each SharePoint library's files
onto the NAS `work` workspace and, after each successful library run, writes a
`mypa-onedrive-sync-receipt-v1` receipt. This service reads both, read only,
through the composed files workspace store (`FileWorkspaceStore`: `stat`,
`list_directory`, `open_download` with a pinned version) -- the same store the
PDI admission step reads the `mcp` workspace with. It never writes the
workspace, never copies an original, never calls a model.

**Registration** (`register`, `set_enabled`) is data: one row per (project,
drive). The drive must be a library of the project's registered PDI registry,
re-read and checked against the registration's digest, so identity comes from
the registry, never from a directory name. A root is registered disabled.

**One pass** (`run`), per enabled root, in order and each step restart-safe:

1. *Receipt.* `latest.jsonl` is read only when its file token moved, bounded,
   version-pinned and re-stat'd; a complete valid receipt replaces the root's
   receipt rows, anything else is recorded `invalid` with a code and the last
   accepted receipt stays the evidence.
2. *Observation.* The library directory is listed (bounded by entries, depth
   and the pass deadline), skipping excluded names and any other registered
   root nested below it. A file whose token is unchanged keeps its observation
   and digests: nothing unchanged is hashed twice. Files gone are forgotten
   only after a complete listing.
3. *Hashing,* within the pass budgets (files, bytes, wall clock): a settled
   file (its mtime, or its first sighting at this token, at least
   `settle_seconds` old) is streamed once through SHA-256 and QuickXorHash with
   the store's per-chunk version check, then re-stat'd. Any change during the
   read leaves it `unstable` for a later pass; nothing partial is promoted.
4. *Binding,* only after a complete listing: every live file of the active
   INDEX on the root's drive is decided (`mirror_sync.reconcile`) and only
   changed rows are written. A pass therefore reconciles whenever the INDEX
   head, the receipt or an observation moved.

**Native roots** (WP-NIX-1, `register_native`). A directory of the owner's NAS
corpus registered for a project the Principal owns, with no WP-PDI-1
registration, registry, receipt or INDEX. A pass lists, observes and hashes it
exactly as above (steps 2 and 3) and records its counts; it reads no receipt and
never reconciles (step 1 and 4), so a native root holds no binding. Its hashed
files are WP-PDI-10's input like any other observation.

`run(dry_run=True)` reads and decides but writes nothing and hashes nothing.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.contracts.ports import (
    FileWorkspaceEntry,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
)
from my_pa.domain.common.time import utc_now
from my_pa.domain.files.errors import FilesDomainError, FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.project_documents import contract
from my_pa.domain.project_documents.catalog import Registration
from my_pa.domain.project_documents.mirror import BindingStatus
from my_pa.domain.project_documents.mirror_sync import (
    DEFAULT_EXCLUSIONS,
    NATIVE_SIDE,
    POLICY_VERSION,
    Decision,
    LocalFile,
    LocalState,
    Receipt,
    ReceiptError,
    ReceiptRow,
    Reconciliation,
    RootKind,
    RootRecord,
    RootState,
    SourceItem,
    excluded,
    native_drive_id,
    parse_receipt,
    reconcile,
    safe_relative,
)
from my_pa.domain.project_documents.quickxorhash import QuickXorHash

__all__ = [
    "MirrorRefusedError",
    "MirrorReport",
    "MirrorSettings",
    "MirrorStore",
    "ProjectDocumentMirrors",
]

_PAGE: Final = 200
_REGISTRY_LIMIT: Final = 1024 * 1024


class MirrorRefusedError(Exception):
    """A registration or switch refused; `code` is a closed code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class MirrorSettings:
    """The pass budgets and bounds (`MY_PA_PDI_MIRROR_*`)."""

    max_files_hashed: int = 200
    max_bytes_hashed: int = 2 * 1024**3
    max_seconds: float = 120.0
    #: WP-NIX-3 (owner decision 2026-12-22, full capture): only a file over this
    #: is refused (`too_large`); the default is the settings ceiling, so no NAS
    #: file is refused by size. A file over the pass byte budget is hashed alone
    #: (`_hash_due`), never refused.
    max_file_bytes: int = 1024**4
    max_receipt_bytes: int = 64 * 1024**2
    max_entries: int = 200_000
    max_depth: int = 64
    settle_seconds: int = 300
    #: WP-NIX-4: roots (drive ids) a pass visits first, in this order
    #: (`MY_PA_PDI_ROOT_PRIORITY`); the others follow in their stored order.
    root_priority: tuple[str, ...] = ()


@dataclass(slots=True)
class MirrorReport:
    """Counts of one pass, and per root its counts (ids, states and counts only)."""

    counts: Counter[str] = field(default_factory=Counter)
    roots: list[dict[str, object]] = field(default_factory=list)


class MirrorStore(Protocol):
    """The persistence the service needs (`SqlProjectDocumentMirrorStore`)."""

    def owns_project(self, principal_id: str, project_id: str) -> bool: ...

    def registration(self, principal_id: str, project_id: str) -> Registration | None: ...

    def roots(
        self, principal_id: str, project_id: str | None = None, *, enabled_only: bool = False
    ) -> list[RootRecord]: ...

    def upsert_root(self, principal_id: str, record: RootRecord, now: datetime) -> bool: ...

    def set_root_enabled(
        self, principal_id: str, project_id: str, drive_id: str, *, enabled: bool, now: datetime
    ) -> bool: ...

    def root_state(self, principal_id: str, project_id: str, drive_id: str) -> RootState | None: ...

    def save_state(
        self, principal_id: str, project_id: str, drive_id: str, now: datetime, **fields: object
    ) -> None: ...

    def accept_receipt(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        receipt: Receipt,
        *,
        version: str,
        sha256: str,
        now: datetime,
    ) -> None: ...

    def receipt_rows(
        self, principal_id: str, project_id: str, drive_id: str
    ) -> list[ReceiptRow]: ...

    def observations(
        self, principal_id: str, project_id: str, drive_id: str
    ) -> dict[str, tuple[LocalFile, int, datetime]]: ...

    def put_observations(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        seen: Sequence[tuple[str, str, int, int, LocalState, str | None]],
        gone: Sequence[str],
        now: datetime,
    ) -> None: ...

    def record_hash(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        path: str,
        *,
        version: str,
        state: LocalState,
        reason: str | None,
        sha256: str | None,
        quickxorhash: str | None,
        receipt_sha256: str | None,
        now: datetime,
    ) -> bool: ...

    def index_head(self, principal_id: str, project_id: str) -> str | None: ...

    def current_sources(
        self, principal_id: str, project_id: str, drive_id: str
    ) -> list[SourceItem]: ...

    def write_bindings(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        decisions: Sequence[Decision],
        *,
        receipt_sha256: str | None,
        now: datetime,
    ) -> Counter[str]: ...


@dataclass(slots=True)
class _Budget:
    files: int
    bytes: int
    deadline: float

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline


class _AbandonedError(Exception):
    """The pass deadline passed during a read: nothing about the file is recorded."""


class ProjectDocumentMirrors:
    """Mirror registration and the bounded reconciliation pass (module docstring)."""

    def __init__(
        self,
        *,
        stores: Callable[[str], FileWorkspaceStore],
        sessions: Callable[[], AbstractContextManager[MirrorStore]],
        settings: MirrorSettings,
        clock: Callable[[], datetime] = utc_now,
        lock: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        self._stores = stores
        self._sessions = sessions
        self._settings = settings
        self._clock = clock
        #: The reconciliation step's lock (`PDI_MIRROR_LOCK_KEY` when composed):
        #: registration and the switch never interleave with a pass.
        self._lock = lock if lock is not None else _unlocked

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        with self._lock() as held:
            if not held:
                raise MirrorRefusedError("lock_held")
            yield

    # --- registration ---------------------------------------------------------

    def register(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str,
        library_side: str,
        workspace_id: str,
        mirror_root: str,
        library_subroot: str,
        receipt_dir: str,
        source_prefix: str = "",
        exclusions: Sequence[str] = DEFAULT_EXCLUSIONS,
    ) -> RootRecord:
        """Register (or refresh) one library mirror root, disabled until `set_enabled`."""
        for path in (mirror_root, library_subroot, receipt_dir):
            if not safe_relative(path):
                raise MirrorRefusedError("invalid_path")
        if source_prefix and not safe_relative(source_prefix.strip("/")):
            raise MirrorRefusedError("invalid_path")
        if not exclusions or len(exclusions) > 64 or any(not p for p in exclusions):
            raise MirrorRefusedError("invalid_exclusions")
        with self._sessions() as session:
            registration = session.registration(principal_id, project_id)
            if registration is None or not session.owns_project(principal_id, project_id):
                raise MirrorRefusedError("not_found")
            taken = [
                root
                for root in session.roots(principal_id)
                if root.workspace_id == workspace_id
                and root.library_root == f"{mirror_root}/{library_subroot}"
                and (root.project_id, root.drive_id) != (project_id, drive_id)
            ]
        if taken:
            raise MirrorRefusedError("library_root_taken")
        scope = self._registered_library(registration, library_side, drive_id)
        try:
            store = self._stores(workspace_id)
            entry = store.stat(f"{mirror_root}/{library_subroot}")
        except LookupError:
            raise MirrorRefusedError("workspace_unavailable") from None
        except (FilesDomainError, FileWorkspaceUnavailableError):
            raise MirrorRefusedError("library_root_missing") from None
        if entry.kind is not EntryKind.DIRECTORY:
            raise MirrorRefusedError("library_root_missing")
        candidate = RootRecord(
            project_id=project_id,
            drive_id=drive_id,
            library_side=library_side,
            library_name=scope.library,
            workspace_id=workspace_id,
            mirror_root=mirror_root,
            library_subroot=library_subroot,
            receipt_dir=receipt_dir,
            source_prefix=source_prefix.strip("/"),
            exclusions=tuple(exclusions),
            policy_version=POLICY_VERSION,
            enabled=False,
            registry_sha256=registration.registry_sha256,
        )
        with self._exclusive(), self._sessions() as session:
            enabled = session.upsert_root(principal_id, candidate, self._clock())
        return replace(candidate, enabled=enabled)

    def _registered_library(
        self, registration: Registration, side: str, drive_id: str
    ) -> contract.LibraryScope:
        """The registry's library for `side`, which must be `drive_id` (registry re-read)."""
        try:
            store = self._stores(registration.workspace_id)
            entry = store.stat(registration.registry_path)
            if entry.size is None or entry.size > _REGISTRY_LIMIT:
                raise MirrorRefusedError("registry_unreadable")
            data = _read_whole(store, registration.registry_path, entry)
        except LookupError:
            raise MirrorRefusedError("workspace_unavailable") from None
        except (FilesDomainError, FileWorkspaceUnavailableError):
            raise MirrorRefusedError("registry_unreadable") from None
        if hashlib.sha256(data).hexdigest() != registration.registry_sha256:
            raise MirrorRefusedError("registry_changed")
        try:
            registry = contract.registry(data)
        except contract.ContractError:
            raise MirrorRefusedError("registry_unreadable") from None
        scope = registry.libraries.get(side)
        if scope is None or scope.drive_id != drive_id:
            raise MirrorRefusedError("drive_not_in_registry")
        return scope

    def register_native(
        self,
        principal_id: str,
        project_id: str,
        *,
        workspace_id: str,
        root_path: str,
        name: str,
        exclusions: Sequence[str] = DEFAULT_EXCLUSIONS,
    ) -> RootRecord:
        """Register (or refresh) one native corpus root, disabled until `set_enabled`.

        The project must be the Principal's; no PDI registration is needed. The
        directory must exist in the workspace and must not be another root's
        directory. Its drive id is `native_drive_id(workspace, root_path)`.
        """
        root_path = root_path.strip("/")
        if not safe_relative(root_path):
            raise MirrorRefusedError("invalid_path")
        label = name.strip()
        if not label or len(label) > 256:
            raise MirrorRefusedError("invalid_name")
        if not exclusions or len(exclusions) > 64 or any(not p for p in exclusions):
            raise MirrorRefusedError("invalid_exclusions")
        parent, _, leaf = root_path.rpartition("/")
        drive_id = native_drive_id(workspace_id, root_path)
        with self._sessions() as session:
            if not session.owns_project(principal_id, project_id):
                raise MirrorRefusedError("not_found")
            taken = [
                root
                for root in session.roots(principal_id)
                if root.workspace_id == workspace_id
                and root.library_root == root_path
                and (root.project_id, root.drive_id) != (project_id, drive_id)
            ]
        if taken:
            raise MirrorRefusedError("library_root_taken")
        try:
            entry = self._stores(workspace_id).stat(root_path)
        except LookupError:
            raise MirrorRefusedError("workspace_unavailable") from None
        except (FilesDomainError, FileWorkspaceUnavailableError):
            raise MirrorRefusedError("library_root_missing") from None
        if entry.kind is not EntryKind.DIRECTORY:
            raise MirrorRefusedError("library_root_missing")
        candidate = RootRecord(
            project_id=project_id,
            drive_id=drive_id,
            library_side=NATIVE_SIDE,
            library_name=label,
            workspace_id=workspace_id,
            mirror_root=parent,
            library_subroot=leaf,
            receipt_dir="",
            source_prefix="",
            exclusions=tuple(exclusions),
            policy_version=POLICY_VERSION,
            enabled=False,
            registry_sha256="",
            kind=RootKind.NATIVE,
        )
        with self._exclusive(), self._sessions() as session:
            enabled = session.upsert_root(principal_id, candidate, self._clock())
        return replace(candidate, enabled=enabled)

    def set_enabled(
        self, principal_id: str, project_id: str, drive_id: str, *, enabled: bool
    ) -> None:
        with self._exclusive(), self._sessions() as session:
            if enabled and not session.owns_project(principal_id, project_id):
                raise MirrorRefusedError("not_found")
            if not session.set_root_enabled(
                principal_id, project_id, drive_id, enabled=enabled, now=self._clock()
            ):
                raise MirrorRefusedError("not_found")

    def list_roots(
        self, principal_id: str, project_id: str | None = None
    ) -> list[tuple[RootRecord, RootState]]:
        with self._sessions() as session:
            return [
                (
                    root,
                    session.root_state(principal_id, root.project_id, root.drive_id) or RootState(),
                )
                for root in session.roots(principal_id, project_id)
            ]

    # --- the pass -------------------------------------------------------------

    def run(self, principal_id: str, *, dry_run: bool = False) -> MirrorReport:
        """One bounded pass over every enabled root (module docstring)."""
        report = MirrorReport()
        budget = _Budget(
            files=self._settings.max_files_hashed,
            bytes=self._settings.max_bytes_hashed,
            deadline=time.monotonic() + self._settings.max_seconds,
        )
        with self._sessions() as session:
            every = session.roots(principal_id)
        rank = {drive: index for index, drive in enumerate(self._settings.root_priority)}
        enabled = sorted(
            (root for root in every if root.enabled),
            key=lambda root: rank.get(root.drive_id, len(rank)),
        )
        for record in enabled:
            report.counts["roots"] += 1
            nested = tuple(
                other.library_root
                for other in every
                if other.workspace_id == record.workspace_id
                and other.library_root.startswith(record.library_root + "/")
            )
            try:
                summary = self._root_pass(principal_id, record, nested, budget, dry_run, report)
            except Exception:
                report.counts["root_failed"] += 1
                summary = {"drive_id": record.drive_id, "failure_code": "root_failed"}
                if not dry_run:
                    self._fail(principal_id, record, "root_failed")
            report.roots.append({"project_id": record.project_id, **summary})
        return report

    def _fail(self, principal_id: str, record: RootRecord, code: str) -> None:
        now = self._clock()
        with self._sessions() as session:
            session.save_state(
                principal_id,
                record.project_id,
                record.drive_id,
                now,
                failure_code=code,
                last_pass_at=now,
            )

    def _root_pass(
        self,
        principal_id: str,
        record: RootRecord,
        nested: tuple[str, ...],
        budget: _Budget,
        dry_run: bool,
        report: MirrorReport,
    ) -> dict[str, object]:
        try:
            store = self._stores(record.workspace_id)
        except LookupError:
            report.counts["workspace_unavailable"] += 1
            if not dry_run:
                self._fail(principal_id, record, "workspace_unavailable")
            return {"drive_id": record.drive_id, "failure_code": "workspace_unavailable"}
        with self._sessions() as session:
            state = (
                session.root_state(principal_id, record.project_id, record.drive_id) or RootState()
            )
        fresh: Receipt | None = None
        if not record.native:
            state, fresh = self._receipt(principal_id, record, store, state, dry_run, report)
        listing, complete = self._enumerate(store, record, nested, budget)
        report.counts["files_listed"] += len(listing)
        if not complete:
            report.counts["listing_incomplete"] += 1
        now = self._clock()
        with self._sessions() as session:
            stored = session.observations(principal_id, record.project_id, record.drive_id)
        seen, gone, merged = self._diff(record, listing, stored, complete, now)
        if not dry_run and (seen or gone):
            with self._sessions() as session:
                session.put_observations(
                    principal_id, record.project_id, record.drive_id, seen, gone, now
                )
        report.counts["files_new_or_changed"] += len(seen)
        if not dry_run:
            merged = self._hash_due(principal_id, record, store, merged, state, budget, report)
        summary: dict[str, object] = {
            "drive_id": record.drive_id,
            "library_side": record.library_side,
            "receipt_state": state.receipt_state,
            "receipt_code": state.receipt_code,
            "observation_complete": complete,
        }
        if not complete:
            if not dry_run:
                with self._sessions() as session:
                    session.save_state(
                        principal_id,
                        record.project_id,
                        record.drive_id,
                        self._clock(),
                        enumeration_complete=False,
                        last_pass_at=self._clock(),
                        failure_code=None,
                    )
            return summary
        if record.native:
            return self._native_summary(principal_id, record, merged, summary, dry_run)
        with self._sessions() as session:
            sources = session.current_sources(principal_id, record.project_id, record.drive_id)
            head = session.index_head(principal_id, record.project_id)
            rows = (
                list(fresh.rows)
                if fresh is not None
                else session.receipt_rows(principal_id, record.project_id, record.drive_id)
            )
        receipt = _stored_receipt(state, rows)
        outcome = reconcile(
            record.root,
            sources=sources,
            observations=[local for local, _mtime, _seen in merged.values()],
            receipt=receipt,
        )
        by_status = Counter(decision.status.value for decision in outcome.decisions)
        counts = {status.value: by_status.get(status.value, 0) for status in BindingStatus}
        summary.update(
            {
                "by_status": dict(sorted(counts.items())),
                "local_files": outcome.local_files,
                "local_unmapped": outcome.local_unmapped,
                "local_pending_hash": outcome.local_pending_hash,
                "prefix_evidence": dict(outcome.prefix_evidence),
                "index": "admitted" if head is not None else "not_admitted",
            }
        )
        if not dry_run:
            self._commit(principal_id, record, state, outcome, counts, head, report)
        return summary

    def _native_summary(
        self,
        principal_id: str,
        record: RootRecord,
        merged: dict[str, tuple[LocalFile, int, datetime]],
        summary: dict[str, object],
        dry_run: bool,
    ) -> dict[str, object]:
        """A native root after a complete listing: its observation counts, no binding."""
        states = Counter(local.state.value for local, _mtime, _seen in merged.values())
        counts = {state.value: states.get(state.value, 0) for state in LocalState}
        pending = counts[LocalState.SEEN.value] + counts[LocalState.UNSTABLE.value]
        summary.update(
            {"by_state": dict(sorted(counts.items())), "local_files": len(merged), "native": True}
        )
        if not dry_run:
            now = self._clock()
            with self._sessions() as session:
                session.save_state(
                    principal_id,
                    record.project_id,
                    record.drive_id,
                    now,
                    enumeration_complete=True,
                    local_files=len(merged),
                    local_unmapped=0,
                    local_pending_hash=pending,
                    counts=counts,
                    last_pass_at=now,
                    failure_code=None,
                )
        return summary

    def _commit(
        self,
        principal_id: str,
        record: RootRecord,
        state: RootState,
        outcome: Reconciliation,
        counts: dict[str, int],
        head: str | None,
        report: MirrorReport,
    ) -> None:
        now = self._clock()
        with self._sessions() as session:
            written = session.write_bindings(
                principal_id,
                record.project_id,
                record.drive_id,
                outcome.decisions,
                receipt_sha256=state.receipt_sha256,
                now=now,
            )
            if written.get("skipped_disabled"):
                report.counts["root_disabled_during_pass"] += 1
                return
            session.save_state(
                principal_id,
                record.project_id,
                record.drive_id,
                now,
                enumeration_complete=True,
                local_files=outcome.local_files,
                local_unmapped=outcome.local_unmapped,
                local_pending_hash=outcome.local_pending_hash,
                prefix_evidence=dict(outcome.prefix_evidence),
                counts=counts,
                reconciled_index_admission_id=head,
                last_pass_at=now,
                last_reconciled_at=now,
                failure_code=None,
            )
        for key, value in written.items():
            report.counts[f"bindings_{key}"] += value

    # --- receipt --------------------------------------------------------------

    def _receipt(
        self,
        principal_id: str,
        record: RootRecord,
        store: FileWorkspaceStore,
        state: RootState,
        dry_run: bool,
        report: MirrorReport,
    ) -> tuple[RootState, Receipt | None]:
        """Read `latest.jsonl` when its token moved; the new state and an accepted receipt."""
        try:
            entry = store.stat(record.receipt_path)
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return self._receipt_failed(
                    principal_id, record, state, None, "absent", "receipt_absent", dry_run, report
                )
            return self._receipt_failed(
                principal_id,
                record,
                state,
                None,
                "unavailable",
                "receipt_unreadable",
                dry_run,
                report,
            )
        except (FilesDomainError, FileWorkspaceUnavailableError):
            return self._receipt_failed(
                principal_id,
                record,
                state,
                None,
                "unavailable",
                "receipt_unreadable",
                dry_run,
                report,
            )
        if entry.version == state.receipt_version:
            return state, None
        if entry.kind is not EntryKind.FILE or entry.size is None:
            return self._receipt_failed(
                principal_id,
                record,
                state,
                entry.version,
                "invalid",
                "receipt_not_a_file",
                dry_run,
                report,
            )
        if entry.size > self._settings.max_receipt_bytes:
            return self._receipt_failed(
                principal_id,
                record,
                state,
                entry.version,
                "invalid",
                "receipt_too_large",
                dry_run,
                report,
            )
        try:
            data = _read_whole(store, record.receipt_path, entry)
        except (FilesDomainError, FileWorkspaceUnavailableError):
            # Changing (the sync is uploading it): not recorded, read again next pass.
            report.counts["receipt_changing"] += 1
            return state, None
        try:
            receipt = parse_receipt(data)
        except ReceiptError as error:
            return self._receipt_failed(
                principal_id, record, state, entry.version, "invalid", error.code, dry_run, report
            )
        digest = hashlib.sha256(data).hexdigest()
        accepted = replace(
            state,
            receipt_state="accepted",
            receipt_code=None,
            receipt_version=entry.version,
            receipt_sha256=digest,
            receipt_generated_utc=receipt.generated_utc,
            receipt_listed=receipt.listed_files,
            receipt_matched=receipt.matched_files,
            receipt_prefix_dropped=receipt.path_prefix_dropped,
        )
        report.counts["receipts_accepted"] += 1
        if not dry_run:
            with self._sessions() as session:
                session.accept_receipt(
                    principal_id,
                    record.project_id,
                    record.drive_id,
                    receipt,
                    version=entry.version,
                    sha256=digest,
                    now=self._clock(),
                )
        return accepted, receipt

    def _receipt_failed(
        self,
        principal_id: str,
        record: RootRecord,
        state: RootState,
        version: str | None,
        receipt_state: str,
        code: str,
        dry_run: bool,
        report: MirrorReport,
    ) -> tuple[RootState, None]:
        """Record a missing or invalid receipt; the last accepted one stays the evidence."""
        report.counts[code] += 1
        # The last accepted receipt stays the evidence when the latest is unusable.
        kept = "accepted" if state.receipt_sha256 is not None else receipt_state
        updated = replace(state, receipt_code=code, receipt_version=version, receipt_state=kept)
        if not dry_run:
            with self._sessions() as session:
                session.save_state(
                    principal_id,
                    record.project_id,
                    record.drive_id,
                    self._clock(),
                    receipt_state=kept,
                    receipt_code=code,
                    receipt_version=version,
                )
        return updated, None

    # --- observation ----------------------------------------------------------

    def _enumerate(
        self,
        store: FileWorkspaceStore,
        record: RootRecord,
        nested: tuple[str, ...],
        budget: _Budget,
    ) -> tuple[dict[str, FileWorkspaceEntry], bool]:
        """The library's eligible entries, and whether the listing is complete."""
        found: dict[str, FileWorkspaceEntry] = {}
        pending: list[tuple[str, int]] = [(record.library_root, 0)]
        while pending:
            directory, depth = pending.pop()
            after: str | None = None
            while True:
                if budget.expired() or len(found) > self._settings.max_entries:
                    return found, False
                try:
                    page = store.list_directory(directory, after=after, page_size=_PAGE)
                except (FilesDomainError, FileWorkspaceUnavailableError):
                    return found, False
                for entry in page.entries:
                    relative = entry.path[len(record.library_root) + 1 :]
                    if excluded(relative, record.exclusions) or entry.path in nested:
                        continue
                    if entry.kind is EntryKind.DIRECTORY:
                        if depth + 1 > self._settings.max_depth:
                            return found, False
                        pending.append((entry.path, depth + 1))
                    else:
                        found[entry.path] = entry
                if page.next_after is None:
                    break
                after = page.next_after
        return found, True

    def _diff(
        self,
        record: RootRecord,
        listing: dict[str, FileWorkspaceEntry],
        stored: dict[str, tuple[LocalFile, int, datetime]],
        complete: bool,
        now: datetime,
    ) -> tuple[
        list[tuple[str, str, int, int, LocalState, str | None]],
        list[str],
        dict[str, tuple[LocalFile, int, datetime]],
    ]:
        """New or changed files, files gone (complete listings only), and the merged view."""
        seen: list[tuple[str, str, int, int, LocalState, str | None]] = []
        merged: dict[str, tuple[LocalFile, int, datetime]] = {}
        for path, entry in listing.items():
            old = stored.get(path)
            if (
                old is not None
                and old[0].version == entry.version
                and not self._size_refusal_lifted(old[0])
            ):
                merged[path] = old
                continue
            size = entry.size or 0
            state, reason = LocalState.SEEN, None
            if entry.kind is not EntryKind.FILE:
                state, reason = LocalState.UNSUPPORTED, "not_a_regular_file"
            elif size > self._settings.max_file_bytes:
                state, reason = LocalState.UNSUPPORTED, "too_large"
            seen.append((path, entry.version, size, entry.mtime_ns, state, reason))
            merged[path] = (
                LocalFile(path=path, version=entry.version, size=size, state=state, reason=reason),
                entry.mtime_ns,
                now,
            )
        gone = [path for path in stored if path not in listing] if complete else []
        if not complete:
            for path, old in stored.items():
                merged.setdefault(path, old)
        return seen, gone, merged

    def _hash_due(
        self,
        principal_id: str,
        record: RootRecord,
        store: FileWorkspaceStore,
        merged: dict[str, tuple[LocalFile, int, datetime]],
        state: RootState,
        budget: _Budget,
        report: MirrorReport,
    ) -> dict[str, tuple[LocalFile, int, datetime]]:
        """Hash settled unhashed files within the budget; the merged view, updated."""
        now = self._clock()
        settle = timedelta(seconds=self._settings.settle_seconds)
        for path in self._hash_order(merged, now, report):
            local, mtime_ns, seen_at = merged[path]
            modified = datetime.fromtimestamp(mtime_ns / 1e9, tz=now.tzinfo)
            if now - modified < settle and now - seen_at < settle:
                report.counts["hash_unsettled"] += 1
                continue
            if budget.files <= 0 or budget.expired():
                report.counts["hash_deferred_budget"] += 1
                continue
            if local.size > budget.bytes:
                if not self._alone(budget, local.size):
                    report.counts["hash_deferred_budget"] += 1
                    continue
                # WP-NIX-3: a file over the whole byte budget is hashed alone, by a
                # pass that has hashed nothing else, with time in proportion.
                report.counts["hash_oversize_alone"] += 1
                budget.deadline = max(
                    budget.deadline,
                    time.monotonic()
                    + self._settings.max_seconds
                    * math.ceil(local.size / self._settings.max_bytes_hashed),
                )
                budget.files = 1
                budget.bytes = local.size
            budget.files -= 1
            budget.bytes -= local.size
            try:
                outcome = _hash(store, local, budget)
            except _AbandonedError:
                report.counts["hash_deferred_budget"] += 1
                continue
            hashed_state, reason, sha, qxh = outcome
            report.counts[f"hash_{hashed_state.value}"] += 1
            if hashed_state is LocalState.HASHED:
                report.counts["bytes_hashed"] += local.size
            with self._sessions() as session:
                recorded = session.record_hash(
                    principal_id,
                    record.project_id,
                    record.drive_id,
                    path,
                    version=local.version,
                    state=hashed_state,
                    reason=reason,
                    sha256=sha,
                    quickxorhash=qxh,
                    receipt_sha256=state.receipt_sha256,
                    now=self._clock(),
                )
            if recorded:
                merged[path] = (
                    replace(
                        local,
                        state=hashed_state,
                        reason=reason,
                        sha256=sha,
                        quickxorhash=qxh,
                        observed_at=self._clock(),
                    ),
                    mtime_ns,
                    seen_at,
                )
        return merged

    def _alone(self, budget: _Budget, size: int) -> bool:
        """Whether an over-budget file may be hashed now: nothing hashed yet this pass."""
        return (
            size > self._settings.max_bytes_hashed
            and budget.files == self._settings.max_files_hashed
            and budget.bytes == self._settings.max_bytes_hashed
        )

    def _size_refusal_lifted(self, local: LocalFile) -> bool:
        """An unchanged file refused by size under an earlier, lower bound (WP-NIX-3)."""
        if local.state is not LocalState.UNSUPPORTED:
            return False
        if local.reason == "exceeds_pass_byte_budget":
            return True
        return local.reason == "too_large" and local.size <= self._settings.max_file_bytes

    def _hash_order(
        self,
        merged: dict[str, tuple[LocalFile, int, datetime]],
        now: datetime,
        report: MirrorReport,
    ) -> list[str]:
        """Never-attempted files first (by path), then a few unstable retries.

        An unstable or unreadable file is retried at most once per settle window
        and at most `max(1, max_files_hashed // 10)` per pass, oldest attempt
        first, so it can never starve new files.
        """
        fresh = sorted(
            path for path, (local, _m, _s) in merged.items() if local.state is LocalState.SEEN
        )
        backoff = timedelta(seconds=max(self._settings.settle_seconds, 60))
        retries = sorted(
            (
                (local.observed_at or now, path)
                for path, (local, _m, _s) in merged.items()
                if local.state is LocalState.UNSTABLE
            ),
        )
        due = [path for attempted, path in retries if now - attempted >= backoff]
        cap = max(1, self._settings.max_files_hashed // 10)
        for key, value in (
            ("hash_backing_off", len(retries) - len(due)),
            ("hash_retry_capped", len(due) - cap),
        ):
            if value > 0:
                report.counts[key] += value
        return fresh + due[:cap]


def _unlocked() -> AbstractContextManager[bool]:
    return nullcontext(True)


def _read_whole(store: FileWorkspaceStore, path: str, entry: FileWorkspaceEntry) -> bytes:
    """A small file's bytes, pinned to `entry.version` and re-stat'd after the read."""
    reader = store.open_download(path, expected_version=entry.version)
    try:
        data = b"".join(reader.read_range(0, entry.size or 0))
    finally:
        reader.close()
    if len(data) != entry.size or store.stat(path).version != entry.version:
        raise FilesRefusal("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
    return data


def _chunks(store: FileWorkspaceStore, local: LocalFile, budget: _Budget) -> Iterator[bytes]:
    reader = store.open_download(local.path, expected_version=local.version)
    try:
        for chunk in reader.read_range(0, local.size):
            if budget.expired():
                raise _AbandonedError
            yield chunk
    finally:
        reader.close()


def _hash(
    store: FileWorkspaceStore, local: LocalFile, budget: _Budget
) -> tuple[LocalState, str | None, str | None, str | None]:
    """`(state, reason, sha256, quickxorhash)` of one file's stable bytes, streamed once."""
    sha = hashlib.sha256()
    qxh = QuickXorHash()
    try:
        for chunk in _chunks(store, local, budget):
            sha.update(chunk)
            qxh.update(chunk)
        after = store.stat(local.path)
    except FilesRefusal as refusal:
        if refusal.reason is FilesReason.UNSUPPORTED_ENTRY:
            return LocalState.UNSUPPORTED, "unsupported_entry", None, None
        return LocalState.UNSTABLE, "changed_during_read", None, None
    except (FilesDomainError, FileWorkspaceUnavailableError):
        return LocalState.UNSTABLE, "unreadable", None, None
    if qxh.length != local.size or after.version != local.version:
        return LocalState.UNSTABLE, "changed_during_read", None, None
    return LocalState.HASHED, None, sha.hexdigest(), qxh.b64digest()


def _stored_receipt(state: RootState, rows: list[ReceiptRow]) -> Receipt | None:
    if state.receipt_sha256 is None or state.receipt_generated_utc is None:
        return None
    return Receipt(
        generated_utc=state.receipt_generated_utc,
        listed_files=state.receipt_listed or 0,
        matched_files=state.receipt_matched or 0,
        path_prefix_dropped=state.receipt_prefix_dropped,
        rows=tuple(rows),
    )
