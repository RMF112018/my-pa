"""The operator's approval and apply of pending changes (files-workspace contract section 18.5).

Reached only from the operator command (`apps/cli/remote_mcp.py`
`files-pending`, `files-show`, `files-approve`, `files-deny`); no `files.*` name, OAuth
client grant or HTTP route reaches it. Every decision runs in one unit of work
under the workspace's advisory lock, so it serializes with the clients' own
pending writes:

- a change is approved by its id **and** its binding digest
  (`pending_binding`), so a record altered after the operator reviewed it is
  refused; only a `pending`, unexpired change of that workspace is decided,
  and it leaves `pending` exactly once (single use);
- the requesting client's standing is re-read at apply time (remote access,
  the client and the write switches, the grant for the change's operation);
- the operation runs through the **apply store** -- the workspace mounted
  read-write in the apply container only -- with every bound preimage version
  as `expected_version`, so any change since the request is refused and
  recorded, never retried; content is copied from the state directory and
  verified against the bound length and SHA-256 before it is published;
- version and trash rows are written for the requesting Principal exactly as
  a `direct` write writes them.

A change that a bulk publication asked for is decided with its ledger
(`PublicationDecisions`), and refused where none is composed: the ledger says
whether the item still waits for it, journals the attempt before the target is
touched, and records the outcome and the history rows together.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Protocol

from my_pa.application.file_publication import (
    AttemptStart,
    InstallOutcome,
    KeptVersion,
    ObservedInstall,
    PublicationLease,
    StalePublicationLease,
    directory_outcome,
    failed_outcome,
)
from my_pa.application.file_workspace import (
    ALL_PENDING_CHANGES,
    ComposedFileWorkspace,
    decide_change,
    entry_shape,
    expire_change,
    is_publication_change,
    pending_binding,
    pending_item,
)
from my_pa.contracts.ports import (
    FilePendingChange,
    FilePendingStatus,
    FileWorkspaceBusyError,
    FileWorkspaceRepository,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
    RemoteClientStandingReader,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    PublicationBinding,
    StrategyRefusal,
    UncertainInstall,
    attempt_preimage_id,
    attempt_upload_id,
)
from my_pa.domain.files.publication_ledger import AttemptOutcome
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.reports.creator import CreatorKind
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "COPY_VERSION",
    "ApprovalRefused",
    "BoundAttempt",
    "FileApprovalOperator",
    "PublicationDecisions",
    "client_may_write",
]

_REMOTE_CLIENT_REF: Final = f"{CreatorKind.REMOTE_CLIENT.value}:"
#: In a publication's record while it is applied: its copy's token, before the install.
COPY_VERSION: Final = "copy_version"
#: The preimage cause recorded for each content operation (the WP4 closed set).
_VERSION_CAUSE: Final[Mapping[Capability, str]] = {
    Capability.FILES_WRITE_TEXT: Capability.FILES_WRITE_TEXT.value,
    Capability.FILES_UPLOAD_FINALIZE: Capability.FILES_UPLOAD_FINALIZE.value,
    Capability.FILES_UPLOAD_BEGIN: Capability.FILES_UPLOAD_FINALIZE.value,
}


class ApprovalRefused(Exception):  # noqa: N818 - an operator refusal, not a fault
    """An approval or denial that changed nothing; `reason` is a closed token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class BoundAttempt:
    """A publication item's journalled attempt, and the lease that may settle it."""

    start: AttemptStart
    lease: PublicationLease | None


class PublicationDecisions(Protocol):
    """The publication ledger's part in a decision. Every call is under the workspace's lock."""

    def recover(
        self, space: ComposedFileWorkspace, apply: FileWorkspaceStore, *, first: str | None = None
    ) -> None:
        """Settle what an operator that died left, from what it left on the volume; `tidy` once."""

    def tidy(self, space: ComposedFileWorkspace, *, first: str | None = None) -> bool:
        """Close some requests that are due or that their publication no longer waits for.

        `first` is among them if it is one. True: there may be more, after the lock
        was given back.
        """

    def confirm(self, change: FilePendingChange) -> None:
        """Refuse (`ApprovalRefused`) a request the ledger does not hold as this one, waiting."""

    def ready(self, change: FilePendingChange) -> None:
        """Refuse one whose directory is not there yet; it stays pending."""

    def decline(self, change: FilePendingChange) -> None:
        """The operator said no."""

    def start(self, change: FilePendingChange) -> BoundAttempt:
        """Journal the attempt to install one file, before anything is touched."""

    def settle(
        self, change: FilePendingChange, attempt: BoundAttempt, outcome: InstallOutcome
    ) -> None:
        """Record what the attempt did, with its history rows."""

    def close(self, change: FilePendingChange, apply: FileWorkspaceStore) -> None:
        """Give back the copies and the space of a file whose outcome was not proved."""

    def approve_directory(self, change: FilePendingChange) -> None:
        """Keep the operator's yes to one directory, before it is made."""

    def settle_directory(self, change: FilePendingChange, outcome: str) -> None:
        """Record what became of one directory; an unsatisfied one ends what is below it."""


@dataclass(frozen=True, slots=True)
class _Ended:
    """What applying one publication file came to, for its record and for its ledger."""

    status: FilePendingStatus
    outcome: InstallOutcome
    reason: str | None = None
    result: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _Context:
    space: ComposedFileWorkspace
    rows: FileWorkspaceRepository
    now: datetime


def client_may_write(
    space: ComposedFileWorkspace,
    client_ref: str,
    principal_id: str,
    capability: Capability,
    *,
    standing: RemoteClientStandingReader | None,
    remote_writes_enabled: bool,
    now: datetime,
) -> bool:
    """Whether the client that asked for a write may still make it, read again now."""
    if not client_ref.startswith(_REMOTE_CLIENT_REF):
        # A local caller is the operator's own Principal; it has no grant row.
        return True
    if standing is None or not remote_writes_enabled:
        return False
    current = standing.standing(client_ref, now=now)
    return (
        current is not None
        and current.principal_id == principal_id
        and current.write_allowed
        and (space.allowed_clients is None or current.oauth_client_id in space.allowed_clients)
        and (
            (capability, Purpose.FILE_WORKSPACE_AUTHORING) in current.capability_purposes
            or (capability, None) in current.capability_purposes
        )
    )


class FileApprovalOperator:
    """List, approve and deny one deployment's pending changes (see the module docstring)."""

    def __init__(
        self,
        *,
        workspaces: Sequence[ComposedFileWorkspace],
        unit_of_work: Callable[[], UnitOfWork],
        standing: RemoteClientStandingReader | None,
        remote_writes_enabled: bool,
        apply_stores: Mapping[str, FileWorkspaceStore] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        publications: PublicationDecisions | None = None,
    ) -> None:
        self._publications: Final = publications
        self._spaces: Final = {space.workspace_id: space for space in workspaces}
        self._apply: Final = dict(apply_stores or {})
        self._unit_of_work = unit_of_work
        self._standing = standing
        self._remote_writes_enabled: Final = remote_writes_enabled
        self._clock = clock

    def _space(self, workspace_id: str) -> ComposedFileWorkspace:
        space = self._spaces.get(workspace_id)
        if space is None or space.write_mode is not WriteMode.APPROVAL or space.pending is None:
            raise ApprovalRefused("not_an_approval_workspace")
        return space

    # ---- list -------------------------------------------------------------------------

    def list_pending(self, workspace_id: str) -> list[dict[str, Any]]:
        """The live changes, newest first, each with the binding the operator approves by.

        Expires the due ones first (under the lock). Paths are workspace-relative.
        """
        space = self._space(workspace_id)
        assert space.pending is not None  # noqa: S101 - checked by `_space`
        self._tidy(space)
        with self._unit_of_work() as unit_of_work:
            unit_of_work.file_workspace.lock_workspace(workspace_id)
            now = self._clock()
            listed: list[dict[str, Any]] = []
            for change in space.pending.list_changes(limit=ALL_PENDING_CHANGES):
                due = change.status is FilePendingStatus.PENDING and change.expires_at <= now
                if due and not is_publication_change(change):
                    expire_change(space, change, now=now)
                    continue
                item = pending_item(change, now=now)
                item["client_ref"] = change.client_ref
                item["arguments"] = dict(change.arguments)
                item["binding"] = pending_binding(change)
                listed.append(item)
        return listed

    # ---- show ----------------------------------------------------------------------------

    def show(self, workspace_id: str, pending_change_id: str) -> dict[str, Any]:
        """One change in any state, decided ones included, with its result and reason.

        The list holds only undecided changes, and the journal no ids of kept
        objects: this is where an operator finds them. It changes nothing.
        """
        space = self._space(workspace_id)
        assert space.pending is not None  # noqa: S101 - checked by `_space`
        change = space.pending.get(pending_change_id)
        if change is None or change.workspace_id != workspace_id:
            raise ApprovalRefused("not_found")
        item = pending_item(change, now=self._clock())
        item["client_ref"] = change.client_ref
        return item

    # ---- deny -------------------------------------------------------------------------

    def _tidy(self, space: ComposedFileWorkspace) -> None:
        """Every publication's record brought up to date, the lock given back in between."""
        more = self._publications is not None
        while more:
            with self._unit_of_work() as unit_of_work:
                unit_of_work.file_workspace.lock_workspace(space.workspace_id)
                more = self._ledger().tidy(space)

    def deny(self, workspace_id: str, pending_change_id: str) -> dict[str, Any]:
        space = self._space(workspace_id)
        with self._unit_of_work() as unit_of_work:
            unit_of_work.file_workspace.lock_workspace(workspace_id)
            now = self._clock()
            if self._publications is not None:
                was = space.pending.get(pending_change_id) if space.pending else None
                self._publications.tidy(space, first=pending_change_id)
                if (ended := self._ended(space, was)) is not None:
                    return pending_item(ended, now=now)
            change = self._live(space, pending_change_id)
            if is_publication_change(change):
                publications = self._ledger()
                publications.confirm(change)
                publications.decline(change)
            if change.expires_at <= now:
                decided = expire_change(space, change, now=now)
            else:
                decided = decide_change(
                    space, change, status=FilePendingStatus.DENIED, now=now, decision="denied"
                )
            if self._publications is not None:
                self._publications.tidy(space)  # what was below a directory ends with it
        return pending_item(decided, now=now)

    # ---- approve ----------------------------------------------------------------------

    def approve(self, workspace_id: str, pending_change_id: str, binding: str) -> dict[str, Any]:
        """Apply one change; answers its final item (`applied`, `failed` or `expired`).

        A publication's `INDETERMINATE` install is not final: the change stays
        `applying` with that reason, and is never applied again.
        """
        space = self._space(workspace_id)
        apply = self._apply.get(workspace_id)
        if apply is None:
            raise ApprovalRefused("no_apply_root")
        if apply.root_identity != space.store.root_identity:
            raise ApprovalRefused("apply_root_mismatch")
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_workspace
            rows.lock_workspace(workspace_id)
            now = self._clock()
            if self._publications is not None:
                was = space.pending.get(pending_change_id) if space.pending else None
                self._publications.recover(space, apply, first=pending_change_id)
                if (ended := self._ended(space, was)) is not None:
                    return pending_item(ended, now=now)
            change = self._live(space, pending_change_id)
            # `recover` expired a publication's change if it still waited. One that did
            # not is being applied: retired here, nothing would ever settle its item.
            if change.expires_at <= now and not is_publication_change(change):
                decided = expire_change(space, change, now=now)
                return pending_item(decided, now=now)
            if not hmac.compare_digest(binding.encode(), pending_binding(change).encode()):
                raise ApprovalRefused("binding_mismatch")
            if is_publication_change(change):
                decided = self._approve_bound(_Context(space, rows, now), apply, change)
                return pending_item(decided, now=now)
            if not self._standing_allows(space, change, now):
                decided = decide_change(
                    space,
                    change,
                    status=FilePendingStatus.FAILED,
                    now=now,
                    decision="approved",
                    reason="denied",
                )
                return pending_item(decided, now=now)
            applying = decide_change(
                space, change, status=FilePendingStatus.APPLYING, now=now, decision="approved"
            )
            try:
                result = self._perform(_Context(space, rows, now), apply, applying)
            except (FilesRefusal, StrategyRefusal) as refusal:
                decided = decide_change(
                    space,
                    applying,
                    status=FilePendingStatus.FAILED,
                    now=now,
                    decision="approved",
                    reason=refusal.code,
                )
            except ExternalChangeDisplaced as displaced:
                # Installed over another writer's change: both kept objects are
                # recorded history (in `_publish`), nothing is credited applied.
                decided = decide_change(
                    space,
                    applying,
                    status=FilePendingStatus.FAILED,
                    now=now,
                    decision="approved",
                    result=_displaced_result(displaced),
                    reason=displaced.code,
                )
            except UncertainInstall as uncertain:
                decided = decide_change(
                    space,
                    applying,
                    status=FilePendingStatus.APPLYING,
                    now=now,
                    decision="approved",
                    result=_uncertain_result(uncertain),
                    reason=uncertain.code,
                )
            except FileWorkspaceUnavailableError:
                decided = decide_change(
                    space,
                    applying,
                    status=FilePendingStatus.FAILED,
                    now=now,
                    decision="approved",
                    reason="unavailable",
                )
            else:
                decided = decide_change(
                    space,
                    applying,
                    status=FilePendingStatus.APPLIED,
                    now=now,
                    decision="approved",
                    result=result,
                )
        return pending_item(decided, now=now)

    def reconcile(self, workspace_id: str) -> None:
        """Settle what an operator that died left in this workspace's publications.

        Every approval does this first; this is for when there is nothing to approve.
        """
        space, apply = self._space(workspace_id), self._apply.get(workspace_id)
        if apply is None:
            raise ApprovalRefused("no_apply_root")
        if apply.root_identity != space.store.root_identity:
            raise ApprovalRefused("apply_root_mismatch")
        with self._unit_of_work() as unit_of_work:
            unit_of_work.file_workspace.lock_workspace(workspace_id)
            self._ledger().recover(space, apply)
        self._tidy(space)

    def close_unknown(
        self, workspace_id: str, pending_change_id: str, binding: str
    ) -> dict[str, Any]:
        """A person looked at what an unproved install left: give back what was kept for that.

        It changes neither the target nor its history, and no outcome: the
        publication goes on saying that it does not know.
        """
        space, apply = self._space(workspace_id), self._apply.get(workspace_id)
        if apply is None:
            raise ApprovalRefused("no_apply_root")
        if apply.root_identity != space.store.root_identity:
            raise ApprovalRefused("apply_root_mismatch")
        with self._unit_of_work() as unit_of_work:
            unit_of_work.file_workspace.lock_workspace(workspace_id)
            now, publications = self._clock(), self._ledger()
            # First what the ledger knows already: a record that a death left behind
            # would be closed with an outcome that is not its own.
            was = space.pending.get(pending_change_id) if space.pending else None
            publications.recover(space, apply, first=pending_change_id)
            change = space.pending.get(pending_change_id) if space.pending else None
            if was is None or change is None or change.workspace_id != space.workspace_id:
                raise ApprovalRefused("not_found")
            if (was.status, was.reason) != (change.status, change.reason):
                # Settled just now: nobody has seen this outcome, so nobody has looked.
                raise ApprovalRefused("outcome_changed")
            if not hmac.compare_digest(binding.encode(), pending_binding(change).encode()):
                raise ApprovalRefused("binding_mismatch")
            if not is_publication_change(change) or change.staged_upload_id is None:
                raise ApprovalRefused("not_unknown")
            try:
                publications.close(change, apply)
            except ApprovalRefused as refused:
                # An earlier close that died here gave everything back; its record is left.
                if (
                    refused.reason != "nothing_kept"
                    or change.status is not FilePendingStatus.APPLYING
                ):
                    raise
            if change.status is FilePendingStatus.APPLYING:
                change = decide_change(
                    space,
                    change,
                    status=FilePendingStatus.FAILED,
                    now=now,
                    decision="closed",
                    result=change.result,
                    reason=change.reason,
                )
        return pending_item(change, now=now)

    # ---- a publication's change -------------------------------------------------------

    def _ledger(self) -> PublicationDecisions:
        if self._publications is None:
            raise ApprovalRefused("publications_unavailable")
        return self._publications

    def _approve_bound(
        self, context: _Context, apply: FileWorkspaceStore, change: FilePendingChange
    ) -> FilePendingChange:
        """Apply one change of a bulk publication: the ledger first and last, around the store.

        The workspace's lock is held throughout, and the ledger commits in its
        own transactions. A death in between leaves the attempt open, and the
        record says how far it had come; `recover` settles it.
        """
        publications = self._ledger()
        publications.confirm(change)
        publications.ready(change)
        allowed = self._standing_allows(context.space, change, context.now)
        if Capability(change.operation) is Capability.FILES_MKDIR:
            return self._make_directory(context, apply, change, allowed=allowed)
        staging, staged_id = context.space.staging, change.staged_upload_id
        assert staging is not None and staged_id is not None  # noqa: S101 - `confirm` compared them
        with ExitStack() as stack:
            try:
                with suppress(FilesRefusal):  # without its bytes it is refused below
                    # Whoever recovers leaves the attempt alone while this is held.
                    stack.enter_context(staging.exclusive_upload(staged_id))
            except FileWorkspaceBusyError:
                raise ApprovalRefused("busy") from None
            attempt = publications.start(change)
            attempt_id = attempt.start.attempt_id
            if attempt_id is None:  # its strategy was refused, and settled
                return self._decided(
                    context, change, FilePendingStatus.FAILED, attempt.start.reason
                )
            if allowed:
                ended = self._apply_bound(context, apply, change, attempt.start)
            else:
                ended = _Ended(
                    FilePendingStatus.FAILED,
                    InstallOutcome(AttemptOutcome.REFUSED, "denied"),
                    "denied",
                )
            ended.outcome.report(attempt_id)
            try:
                publications.settle(change, attempt, ended.outcome)
            except StalePublicationLease:
                # Someone took it for dead. The evidence stays, and `recover` reads it.
                assert context.space.pending is not None  # noqa: S101 - an approval workspace
                return context.space.pending.get(change.pending_change_id) or change
            # Only now: until the ledger knows, the copy's name is evidence, and
            # after an unknown outcome it stays until someone has looked (`close_unknown`).
            if ended.outcome.outcome is AttemptOutcome.INDETERMINATE:
                return self._decided(context, change, ended.status, ended.reason, ended.result)
            with suppress(FilesRefusal, FileWorkspaceUnavailableError):
                apply.discard_upload(attempt_upload_id(attempt_id))
            return self._decided(context, change, ended.status, ended.reason, ended.result)

    @staticmethod
    def _decided(
        context: _Context,
        change: FilePendingChange,
        status: FilePendingStatus,
        reason: str | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> FilePendingChange:
        return decide_change(
            context.space,
            change,
            status=status,
            now=context.now,
            decision="approved",
            result=result,
            reason=reason,
        )

    def _make_directory(
        self,
        context: _Context,
        apply: FileWorkspaceStore,
        change: FilePendingChange,
        *,
        allowed: bool,
    ) -> FilePendingChange:
        publications = self._ledger()
        if not allowed:
            try:
                outcome = directory_outcome(apply, change.arguments["path"], may_make=False)
            except FileWorkspaceUnavailableError:
                raise ApprovalRefused("unavailable") from None  # nothing was decided
        else:
            publications.approve_directory(change)
            self._decided(context, change, FilePendingStatus.APPLYING)
            try:
                outcome = directory_outcome(apply, change.arguments["path"])
            except FileWorkspaceUnavailableError:
                # Approved, and not known to be done: `recover` finishes it.
                return self._decided(context, change, FilePendingStatus.APPLYING)
        publications.settle_directory(change, outcome)
        there = outcome in {"created", "reused"}
        decided = self._decided(
            context,
            change,
            FilePendingStatus.APPLIED if there else FilePendingStatus.FAILED,
            None if there else outcome,
            {"directory": outcome} if there else None,
        )
        publications.tidy(context.space)  # what was below one that is not there
        return decided

    def _apply_bound(
        self,
        context: _Context,
        apply: FileWorkspaceStore,
        change: FilePendingChange,
        start: AttemptStart,
    ) -> _Ended:
        """Copy and install one file, and say what that proved."""
        kept: list[KeptVersion] = []
        try:
            result = self._publish(
                context, apply, change, _VERSION_CAUSE[Capability(change.operation)], start, kept
            )
        except (FilesRefusal, StrategyRefusal) as refusal:
            return _Ended(FilePendingStatus.FAILED, failed_outcome(refusal), refusal.code)
        except FileWorkspaceUnavailableError as away:
            return _Ended(FilePendingStatus.FAILED, failed_outcome(away), "unavailable")
        except ExternalChangeDisplaced as displaced:
            return _Ended(
                FilePendingStatus.FAILED,
                failed_outcome(displaced),
                displaced.code,
                _displaced_result(displaced),
            )
        except UncertainInstall as uncertain:
            return _Ended(
                FilePendingStatus.APPLYING,
                failed_outcome(uncertain),
                uncertain.code,
                _uncertain_result(uncertain),
            )
        entry = result["entry"]
        if entry is None:
            outcome = InstallOutcome(AttemptOutcome.UNVERIFIED, kept=tuple(kept))
        else:
            seen = ObservedInstall(
                entry["version"], change.size or 0, change.sha256 or "", self._clock()
            )
            outcome = InstallOutcome(AttemptOutcome.VERIFIED, observed=seen, kept=tuple(kept))
        return _Ended(FilePendingStatus.APPLIED, outcome, None, result)

    # ---- checks -----------------------------------------------------------------------

    @staticmethod
    def _ended(
        space: ComposedFileWorkspace, was: FilePendingChange | None
    ) -> FilePendingChange | None:
        """The change as its publication's ledger has just decided it, if it has."""
        if was is None or was.workspace_id != space.workspace_id or space.pending is None:
            return None
        now = space.pending.get(was.pending_change_id)
        return now if now is not None and now.status is not was.status else None

    @staticmethod
    def _live(space: ComposedFileWorkspace, pending_change_id: str) -> FilePendingChange:
        assert space.pending is not None  # noqa: S101 - an approval workspace has one
        change = space.pending.get(pending_change_id)
        if change is None or change.workspace_id != space.workspace_id:
            raise ApprovalRefused("not_found")
        if change.status is not FilePendingStatus.PENDING:
            raise ApprovalRefused("not_pending")
        return change

    def _standing_allows(
        self, space: ComposedFileWorkspace, change: FilePendingChange, now: datetime
    ) -> bool:
        """The requesting client may still make this write (contract section 18.5)."""
        return client_may_write(
            space,
            change.client_ref,
            change.owner_principal_id,
            Capability(change.operation),
            standing=self._standing,
            remote_writes_enabled=self._remote_writes_enabled,
            now=now,
        )

    # ---- the operation ----------------------------------------------------------------

    def _perform(
        self, context: _Context, apply: FileWorkspaceStore, change: FilePendingChange
    ) -> dict[str, Any]:
        arguments = change.arguments
        operation = Capability(change.operation)
        workspace_id = change.workspace_id
        if operation is Capability.FILES_MKDIR:
            entry = apply.mkdir(arguments["path"], parents=bool(arguments["parents"]))
            return entry_shape(workspace_id, entry)
        if operation is Capability.FILES_COPY:
            entry = apply.copy(
                arguments["path"], arguments["to_path"], expected_version=arguments["version"]
            )
            return entry_shape(workspace_id, entry)
        if operation in {Capability.FILES_MOVE, Capability.FILES_RENAME}:
            entry = apply.move(
                arguments["path"], arguments["to_path"], expected_version=arguments["version"]
            )
            return entry_shape(workspace_id, entry)
        if operation is Capability.FILES_TRASH:
            return self._trash(context, apply, change)
        if operation is Capability.FILES_RESTORE:
            return self._restore(context, apply, change)
        if operation in _VERSION_CAUSE:
            return self._publish(context, apply, change, _VERSION_CAUSE[operation])
        raise ApprovalRefused("unknown_operation")  # pragma: no cover - a closed set

    @staticmethod
    def _trash(
        context: _Context, apply: FileWorkspaceStore, change: FilePendingChange
    ) -> dict[str, Any]:
        item_id = issue_identifier(IdKind.FILE_TRASH_ITEM)
        moved = apply.trash(
            change.arguments["path"], item_id, expected_version=change.arguments["version"]
        )
        context.rows.record_trash(
            trash_item_id=item_id,
            principal_id=change.owner_principal_id,
            workspace_id=change.workspace_id,
            original_path=moved.entry.path,
            kind=moved.entry.kind,
            original_version=moved.entry.version,
            trashed_version=moved.trashed_version,
            size=moved.entry.size,
            trashed_at=context.now,
        )
        return {
            "trash_item_id": item_id,
            "entry": entry_shape(change.workspace_id, moved.entry),
        }

    @staticmethod
    def _restore(
        context: _Context, apply: FileWorkspaceStore, change: FilePendingChange
    ) -> dict[str, Any]:
        arguments = change.arguments
        item_id = arguments["trash_item_id"]
        item = context.rows.get_trash_item(
            item_id, principal_id=change.owner_principal_id, for_update=True
        )
        if (
            item is None
            or item.workspace_id != change.workspace_id
            or item.restored_at is not None
            or item.trashed_version != arguments["trashed_version"]
        ):
            raise FilesRefusal("trash_item_id", FilesReason.NOT_FOUND)
        target = arguments["to_path"]
        entry = apply.restore(item_id, target, trashed_version=item.trashed_version)
        if (
            context.rows.mark_restored(
                item_id,
                principal_id=change.owner_principal_id,
                restored_path=target,
                now=context.now,
            )
            is None
        ):  # pragma: no cover - the row was locked unrestored above
            raise FilesRefusal("trash_item_id", FilesReason.NOT_FOUND)
        return entry_shape(change.workspace_id, entry)

    @staticmethod
    def _publish(
        context: _Context,
        apply: FileWorkspaceStore,
        change: FilePendingChange,
        cause: str,
        start: AttemptStart | None = None,
        kept: list[KeptVersion] | None = None,
    ) -> dict[str, Any]:
        """Copy the staged content into the apply mount, verify it, publish it.

        With `start`, a publication's attempt: the ids of its copy and its preimage
        follow from the attempt's, so that they can be found after a death, the copy
        is the caller's to discard, and the history rows go to `kept`.
        """
        attempt_id = None if start is None else start.attempt_id
        staging = context.space.staging
        size, sha256, staged_id = change.size, change.sha256, change.staged_upload_id
        if staging is None or size is None or sha256 is None or staged_id is None:
            raise FilesRefusal("pending_change_id", FilesReason.NOT_FOUND)
        path: str = change.arguments["path"]
        expected: str | None = change.arguments["expected_version"]
        # Bulk publication R04: the staged object says what it is. A record that
        # lost its binding, or gained one, disagrees with it and is refused.
        origin = staging.upload_is_publication(staged_id)
        if origin is not ("publication" in change.arguments):
            raise StrategyRefusal("origin_mismatch")
        bound: dict[str, Any] = {}
        if origin:
            binding = PublicationBinding.from_arguments(change.arguments["publication"])
            # Before the copy: a refused replacement writes nothing to the mount.
            binding.require(replace=expected is not None)
            bound["publication"] = binding
            if attempt_id is not None:
                bound["publication"] = replace(binding, attempt_id=attempt_id)
        apply.ensure_free_space(size)
        upload_id = (
            issue_identifier(IdKind.FILE_UPLOAD)
            if attempt_id is None
            else attempt_upload_id(attempt_id)
        )
        apply.begin_upload(upload_id, publication=origin)
        try:
            reader = staging.open_staged_upload(staged_id)
            try:
                apply.append_upload(upload_id, 0, reader.read_range(0, reader.size), limit=size)
            finally:
                reader.close()
            length, digest, staged_version = apply.upload_digest(upload_id)
            if length != size or not hmac.compare_digest(digest, sha256):
                raise FilesRefusal("sha256", FilesReason.DIGEST_MISMATCH)
            entry: dict[str, Any] | None
            version_id: str | None = None
            current = None
            replacing: dict[str, Any] = {}
            if expected is not None:
                current = apply.stat(path)
                if current.kind is not EntryKind.FILE:
                    raise FilesRefusal("path", FilesReason.UNSUPPORTED_ENTRY)
                if current.version != expected:
                    raise FilesRefusal("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
                version_id = (
                    issue_identifier(IdKind.FILE_VERSION)
                    if attempt_id is None
                    else attempt_preimage_id(attempt_id)
                )
                replacing = {"expected_version": expected, "preimage_version_id": version_id}
            unverified: dict[str, Any] = {}

            def record(kept_id: str, version: str, size: int) -> None:
                if kept is not None:
                    kept.append(KeptVersion(kept_id, version, size))
                    return
                context.rows.record_version(
                    version_id=kept_id,
                    principal_id=change.owner_principal_id,
                    workspace_id=change.workspace_id,
                    path=path if current is None else current.path,
                    version=version,
                    size=size,
                    sha256=None,
                    cause=cause,
                    captured_at=context.now,
                )

            if attempt_id is not None:
                # From here the target may change. The copy as it is now tells whether it did.
                FileApprovalOperator._decided(
                    context,
                    change,
                    FilePendingStatus.APPLYING,
                    result={COPY_VERSION: staged_version},
                )
            try:
                published = apply.publish_upload(
                    upload_id,
                    path,
                    length=length,
                    sha256=digest,
                    staged_version=staged_version,
                    **replacing,
                    **bound,
                )
                entry = entry_shape(change.workspace_id, published.entry)
                preimage = published.preimage_version_id
            except ExternalChangeDisplaced as displaced:
                # Each row describes the bytes kept: an in-place edit inside the
                # window changed the preimage after it was observed.
                record(
                    displaced.preimage_version_id,
                    displaced.preimage_version,
                    displaced.preimage_size,
                )
                # Only a file with no other name is a version; anything else is
                # named in the result, with no row that would offer its bytes.
                if displaced.displaced_version_id != version_id and displaced.displaced_readable:
                    record(
                        displaced.displaced_version_id,
                        displaced.displaced_version,
                        displaced.displaced_size,
                    )
                raise
            except UncertainInstall as uncertain:
                # A preimage is named only once linked and verified, and is
                # described as it is kept, whatever followed.
                preimage = uncertain.preimage_version_id
                if preimage is not None:
                    assert uncertain.preimage_version is not None  # noqa: S101 - named together
                    record(preimage, uncertain.preimage_version, uncertain.preimage_size or 0)
                if uncertain.code != UncertainInstall.UNVERIFIED:
                    raise
                # Installed, but never observed: no version is given, least of
                # all the one now at the path.
                entry = None
                unverified = {"observation": uncertain.code}
                if preimage is not None:
                    unverified["preimage_readable"] = uncertain.preimage_readable
            else:
                if current is not None and version_id is not None:
                    record(version_id, current.version, current.size or 0)
            return {"entry": entry, "preimage_version_id": preimage, **unverified}
        finally:
            # Published bytes were renamed out of the apply staging; anything
            # left belongs to a refused apply and is never needed.
            if attempt_id is None:
                with suppress(FilesRefusal, FileWorkspaceUnavailableError):
                    apply.discard_upload(upload_id)


def _displaced_result(displaced: ExternalChangeDisplaced) -> dict[str, Any]:
    """What a change that installed over another writer's change reports; ids only."""
    return {
        "conflict": displaced.code,
        "preimage_version_id": displaced.preimage_version_id,
        "preimage_readable": displaced.preimage_readable,
        "displaced_version_id": displaced.displaced_version_id,
        "displaced_kind": displaced.displaced_kind.value,
        "displaced_readable": displaced.displaced_readable,
        "cleanup_complete": displaced.cleanup_complete,
        "installed_version": displaced.installed_version,
    }


def _uncertain_result(uncertain: UncertainInstall) -> dict[str, Any] | None:
    """Where an unproven replacement kept what it took out; names in `versions` only."""
    if uncertain.preimage_version_id is None:
        return None
    return {
        "observation": uncertain.code,
        "preimage_version_id": uncertain.preimage_version_id,
        "preimage_readable": uncertain.preimage_readable,
        "kept_names": list(uncertain.kept_names),
    }
