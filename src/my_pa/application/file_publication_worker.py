"""BWFP WP4: the worker that installs a sealed publication in a direct workspace.

One pass takes one publication under a fenced lease, settles what a dead worker
left, makes the missing directories, and installs each file through the store's
guarded call. Every effect is journalled before it and settled after it, so a
worker may die anywhere: the next pass finds out what happened from the names
that are left, and tries again only what provably did nothing.

An approval workspace is not claimed here: its changes are the operator's (WP5).
Nothing composes this module.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final

from my_pa.application.file_publication import (
    AttemptStart,
    FilePublicationLedger,
    InstallOutcome,
    PublicationLease,
    PublicationPlan,
    StalePublicationLease,
    full_path,
    install_outcome,
)
from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.application.file_workspace_approval import client_may_write
from my_pa.contracts.file_publications import FilePublicationItemRecord, FilePublicationRecord
from my_pa.contracts.ports import (
    FileWorkspacePublication,
    FileWorkspaceUnavailableError,
    RemoteClientStandingReader,
)
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import attempt_preimage_id
from my_pa.domain.files.publication_ledger import AttemptOutcome
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.identity.operation import Capability

__all__ = ["FilePublicationWorker"]

_LOG: Final = logging.getLogger(__name__)
_READY: Final = frozenset({"staged", "waiting_parent", "retryable_error"})
_THERE: Final = frozenset({"created", "reused"})
#: A directory that cannot be made because of what someone else did there.
_CHANGED: Final = frozenset({FilesReason.EXISTS.value, FilesReason.NOT_FOUND.value})


class FilePublicationWorker:
    """See the module docstring. `name` tells this process from every other worker."""

    def __init__(
        self,
        *,
        name: str,
        ledger: FilePublicationLedger,
        workspaces: Sequence[ComposedFileWorkspace],
        standing: RemoteClientStandingReader | None,
        remote_writes_enabled: bool,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._name: Final = name
        self._ledger: Final = ledger
        self._spaces: Final = {
            space.workspace_id: space
            for space in workspaces
            if space.write_mode is WriteMode.DIRECT
        }
        self._standing = standing
        self._remote_writes_enabled: Final = remote_writes_enabled
        self._clock = clock

    def run_once(self, principal_id: str) -> str | None:
        """Work on one publication until it settles or cannot go on now.

        Answers its id, or `None` when there is none to take. One that could not
        go on keeps its lease until that runs out, which is the pause before the
        next try.
        """
        lease = self._ledger.claim(principal_id, self._name, workspaces=tuple(self._spaces))
        if lease is not None:
            self._work_on(lease)
        self._clean_up(principal_id)
        return None if lease is None else lease.publication_id

    def _clean_up(self, principal_id: str) -> None:
        """End idle publications, and give back what settled ones still hold in staging."""
        try:
            self._ledger.sweep(principal_id)
        except FileWorkspaceUnavailableError:
            _LOG.warning("a publication sweep was cut short: a volume did not answer")

    def _work_on(self, lease: PublicationLease) -> None:
        try:
            self._work(lease)
        except StalePublicationLease:
            pass  # cancelled, settled, or taken over
        except FileWorkspaceUnavailableError:
            return  # the volume, or a worker still inside its call: the next pass asks again
        # A cancel ends what was not begun, but only the lease's holder closes the whole.
        with suppress(StalePublicationLease):
            self._ledger.refresh(lease)

    def _work(self, lease: PublicationLease) -> None:
        for attempt_id in self._ledger.unresolved(lease):
            self._ledger.reconcile(lease, attempt_id)
        plan = self._ledger.plan(lease)
        if plan.publication.fence is not None:
            raise StalePublicationLease
        for parent in plan.parents:  # by path, so what is above comes first
            if parent.outcome == "waiting_parent":
                lease = self._ledger.renew(lease)
                self._make_directory(lease, parent.path)
        for item in self._ledger.plan(lease).items:
            if item.state in _READY:
                lease = self._ledger.renew(lease)
                self._install(lease, plan.publication, item)

    def _allowed(self, publication: FilePublicationRecord) -> bool:
        return client_may_write(
            self._spaces[publication.workspace_id],
            publication.client_ref,
            publication.owner_principal_id,
            Capability.FILES_UPLOAD_FINALIZE,
            standing=self._standing,
            remote_writes_enabled=self._remote_writes_enabled,
            now=self._clock(),
        )

    # ---- directories ------------------------------------------------------------------

    def _make_directory(self, lease: PublicationLease, relative: str) -> None:
        plan: PublicationPlan = self._ledger.plan(lease)
        publication = plan.publication
        if publication.fence is not None:
            raise StalePublicationLease
        found = {parent.path: parent.outcome for parent in plan.parents}
        if found[relative] != "waiting_parent":
            return  # one above it was refused, and ended this one too
        if not self._allowed(publication):
            self._ledger.settle_parent(lease, relative, "denied")
            return
        store = self._spaces[publication.workspace_id].store
        path = full_path(publication.destination_root, relative)
        outcome = "created"
        try:
            store.mkdir(path)
        except FilesRefusal as refusal:
            if refusal.code == FilesReason.EXISTS:
                there = store.stat(path).kind is EntryKind.DIRECTORY
                outcome = "reused" if there else "externally_changed"
            else:
                outcome = "externally_changed" if refusal.code in _CHANGED else "denied"
        self._ledger.settle_parent(lease, relative, outcome)

    # ---- files --------------------------------------------------------------------------

    def _install(
        self,
        lease: PublicationLease,
        publication: FilePublicationRecord,
        item: FilePublicationItemRecord,
    ) -> None:
        states = {each.item_id: each.state for each in self._ledger.plan(lease).items}
        if states[item.item_id] not in _READY:
            return  # a refused directory or a cancel ended it
        store = self._spaces[publication.workspace_id].store
        # Held until the outcome is recorded: whoever takes this publication over
        # leaves the attempt alone while this process may still be in the store.
        with ExitStack() as stack:
            with suppress(FilesRefusal):  # without its bytes, the attempt is refused below
                stack.enter_context(store.exclusive_upload(item.staged_upload_id))
            start = self._ledger.start_attempt(lease, item.item_id)
            if start.attempt_id is None:
                return
            if self._allowed(publication):
                found = self._installed(publication, item, start, start.attempt_id)
            else:
                found = InstallOutcome(AttemptOutcome.REFUSED, "denied")
            found.report(start.attempt_id)
            self._ledger.settle_attempt(
                lease,
                start.attempt_id,
                found.outcome,
                reason=found.reason,
                observed=found.observed,
                kept=found.kept,
            )

    def _installed(
        self,
        publication: FilePublicationRecord,
        item: FilePublicationItemRecord,
        start: AttemptStart,
        attempt_id: str,
    ) -> InstallOutcome:
        store = self._spaces[publication.workspace_id].store
        path = full_path(publication.destination_root, item.relative_path)

        def install() -> FileWorkspacePublication:
            try:
                length, sha256, staged_version = store.upload_digest(item.staged_upload_id)
            except FilesRefusal:  # the staged object is gone, or not ours any more
                raise FilesRefusal("sha256", FilesReason.DIGEST_MISMATCH) from None
            if (length, sha256) != (item.byte_length, item.sha256):
                raise FilesRefusal("sha256", FilesReason.DIGEST_MISMATCH)
            preimage_id = size = None
            if item.expected_version is not None:
                current = store.stat(path)
                if current.kind is not EntryKind.FILE:
                    raise FilesRefusal("path", FilesReason.UNSUPPORTED_ENTRY)
                if current.version != item.expected_version:
                    raise FilesRefusal("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
                preimage_id, size = attempt_preimage_id(attempt_id), current.size
            done = store.publish_upload(
                item.staged_upload_id,
                path,
                length=length,
                sha256=sha256,
                expected_version=item.expected_version,
                preimage_version_id=preimage_id,
                staged_version=staged_version,
                publication=start.binding,
            )
            return replace(done, preimage_version=item.expected_version, preimage_size=size)

        return install_outcome(install, item, self._clock)
