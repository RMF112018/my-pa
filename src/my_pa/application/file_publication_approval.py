"""BWFP WP5: a sealed publication in an approval workspace. Nothing composes this module.

Two sides share the workspace's advisory lock, so only one of them ever works
on a workspace's publications:

* `FilePublicationRequester`, beside the read-only mount, asks for one approval
  for each missing directory and each file, all at once, so that the operator
  sees the whole set before the first decision. It installs nothing.
* `PublicationApprovals` is the ledger's part in the operator's decisions
  (`FileApprovalOperator`), beside the read-write mount. It is also what settles
  an apply that died, because only there can the target's volume be read.

**The ledger is written first, the request's record after it.** The record is a
file and cannot join a transaction, so a death in between leaves a record that
says less than the ledger; `tidy` and `recover` bring it up to date. A cancel
writes the ledger only: a request it ended cannot be approved from that moment.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from my_pa.application.file_publication import (
    FilePublicationLedger,
    InstallOutcome,
    PublicationLease,
    PublicationPlan,
    StalePublicationLease,
    directory_outcome,
    full_path,
    install_outcome,
    parent_ready,
)
from my_pa.application.file_workspace import (
    ALL_PENDING_CHANGES,
    ComposedFileWorkspace,
    decide_change,
    is_publication_change,
)
from my_pa.application.file_workspace_approval import (
    COPY_VERSION,
    ApprovalRefused,
    BoundAttempt,
)
from my_pa.contracts.file_publications import (
    FilePublicationAttemptRecord,
    FilePublicationItemRecord,
    FilePublicationParentRecord,
    FilePublicationRecord,
)
from my_pa.contracts.ports import (
    FilePendingChange,
    FilePendingStatus,
    FileWorkspaceBusyError,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    ExternalChangeDisplaced,
    PublicationBinding,
    UncertainInstall,
    attempt_preimage_id,
    attempt_upload_id,
)
from my_pa.domain.files.publication_ledger import AttemptOutcome, attempt_id_of_upload
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.identity.operation import Capability
from my_pa.domain.source.registry import issue_identifier

__all__ = ["FilePublicationRequester", "PublicationApprovals"]

_LOG: Final = logging.getLogger(__name__)
_REQUESTABLE: Final = frozenset({"staged", "waiting_parent", "retryable_error"})
# How many approvals are asked for, or records closed, before the workspace's lock is
# given back: every other write there waits for it, and gives up after the statement
# timeout (30 s).
_BATCH: Final = 16

type _Subject = FilePublicationItemRecord | FilePublicationParentRecord
type _Plans = dict[tuple[str, str], PublicationPlan | None]


def _arguments(publication: FilePublicationRecord, subject: _Subject) -> dict[str, Any]:
    """What a request's record says: the target, its precondition, and what it belongs to.

    All of it is in the digest the operator approves by. `parent_path` is the
    directory that has to be there first.
    """
    root, above = publication.destination_root, subject.parent_path
    shown = {"parent_path": None if above is None else full_path(root, above)}
    if isinstance(subject, FilePublicationParentRecord):
        return {
            "path": full_path(root, subject.path),
            "parents": False,
            "publication": {
                "publication_id": publication.publication_id,
                "directory": subject.path,
                **shown,
            },
        }
    binding = PublicationBinding(
        publication.publication_id, subject.item_id, "", subject.replacement_strategy
    )
    return {
        "path": full_path(root, subject.relative_path),
        "expected_version": subject.expected_version,
        "publication": {**binding.as_arguments(), **shown},
    }


def _request(
    publication: FilePublicationRecord, subject: _Subject, *, now: datetime, ttl: timedelta
) -> FilePendingChange:
    item = subject if isinstance(subject, FilePublicationItemRecord) else None
    operation = Capability.FILES_MKDIR if item is None else Capability.FILES_UPLOAD_FINALIZE
    return FilePendingChange(
        pending_change_id=issue_identifier(IdKind.FILE_PENDING_CHANGE),
        workspace_id=publication.workspace_id,
        owner_principal_id=publication.owner_principal_id,
        client_ref=publication.client_ref,
        operation=operation.value,
        arguments=_arguments(publication, subject),
        size=None if item is None else item.byte_length,
        sha256=None if item is None else item.sha256,
        staged_upload_id=None if item is None else item.staged_upload_id,
        created_at=now,
        expires_at=now + ttl,
    )


def _said(change: FilePendingChange) -> tuple[object, ...]:
    """Everything a request says about what it asks for; its id and its times are not that."""
    return (
        change.workspace_id,
        change.owner_principal_id,
        change.client_ref,
        change.operation,
        change.arguments,
        change.size,
        change.sha256,
        change.staged_upload_id,
    )


@dataclass(frozen=True, slots=True)
class _Held:
    """A request, and what the ledger holds for it now; `subject` is `None` if nothing."""

    change: FilePendingChange
    plan: PublicationPlan | None
    subject: _Subject | None

    @property
    def state(self) -> str | None:
        subject = self.subject
        if isinstance(subject, FilePublicationParentRecord):
            assert self.plan is not None  # noqa: S101 - the subject is one of its rows
            if subject.outcome == "pending" and subject.path in self.plan.approved:
                return "applying"  # approved, and not recorded as done
            return subject.outcome
        return None if subject is None else subject.state

    @property
    def waiting(self) -> bool:
        """Whether it may still be decided."""
        return self.state in {"pending", "pending_approval"}

    def ended(self) -> tuple[FilePendingStatus, str | None, dict[str, Any] | None]:
        """What its record has to say, from a subject that no longer waits."""
        subject, state = self.subject, self.state
        if subject is None:
            return FilePendingStatus.DENIED, "superseded", None
        if state == "cancelled":
            return FilePendingStatus.DENIED, "cancelled", None
        if isinstance(subject, FilePublicationParentRecord):
            if state in {"created", "reused"}:
                return FilePendingStatus.APPLIED, None, {"directory": state}
            return FilePendingStatus.FAILED, state, None
        if state == "verified":
            entry = {"installed_version": subject.installed_version}
            return FilePendingStatus.APPLIED, None, entry
        if state == "applied_unverified":
            return FilePendingStatus.APPLIED, None, {"observation": subject.reason}
        if state == "indeterminate":
            # Never final: nobody knows (contract section 18.5), as in the live apply.
            return FilePendingStatus.APPLYING, UncertainInstall.INDETERMINATE, None
        if state == "expired":
            return FilePendingStatus.EXPIRED, None, None
        if subject.reason == "approval_denied":
            return FilePendingStatus.DENIED, None, None
        if subject.reason == "parent_unsatisfied":
            return FilePendingStatus.DENIED, subject.reason, None
        return FilePendingStatus.FAILED, subject.reason or "unavailable", None


class PublicationApprovals:
    """`PublicationDecisions` over the real ledger (see the module docstring).

    Every call is made under the workspace's lock.
    """

    def __init__(
        self,
        *,
        ledger: FilePublicationLedger,
        principal_id: str | None = None,
        name: str = "operator",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._ledger: Final = ledger
        self._principal_id: Final = principal_id
        self._name: Final = name
        self._clock = clock

    # ---- what the ledger holds --------------------------------------------------------

    def _look(self, change: FilePendingChange, plans: _Plans | None = None) -> _Held:
        """`plans` has what was read before and still holds; what is read now is added."""
        named = change.arguments.get("publication")
        named = named if isinstance(named, dict) else {}
        key = (change.owner_principal_id, str(named.get("publication_id", "")))
        plans = {} if plans is None else plans
        if key not in plans:
            plans[key] = self._ledger.look(*key)
        plan = plans[key]
        subjects: tuple[_Subject, ...] = () if plan is None else (*plan.parents, *plan.items)
        linked = (each for each in subjects if each.pending_change_id == change.pending_change_id)
        return _Held(change, plan, next(linked, None))

    def _publications(
        self, space: ComposedFileWorkspace, plans: _Plans, first: str | None = None
    ) -> Iterator[_Held]:
        """This workspace's live requests that a publication made, the one named `first` first."""
        assert space.pending is not None  # noqa: S101 - an approval workspace has one
        changes = space.pending.list_changes(limit=ALL_PENDING_CHANGES)
        for change in sorted(changes, key=lambda each: each.pending_change_id != first):
            if is_publication_change(change):
                yield self._look(change, plans)

    def _take(self, held: _Held) -> PublicationLease:
        change, plan = held.change, held.plan
        lease = None
        if plan is not None:
            name = plan.publication.publication_id
            lease = self._ledger.take(change.owner_principal_id, name, self._name)
        if lease is None:
            raise ApprovalRefused("not_pending")
        return lease

    def _close(self, space: ComposedFileWorkspace, held: _Held) -> None:
        """Bring the record up to what the ledger says."""
        status, reason, result = held.ended()
        decide_change(
            space,
            held.change,
            status=status,
            now=self._clock(),
            decision="recorded",
            reason=reason,
            result=result,
        )

    # ---- decisions --------------------------------------------------------------------

    def confirm(self, change: FilePendingChange) -> None:
        held = self._look(change)
        plan, subject = held.plan, held.subject
        if held.state == "applying":
            raise ApprovalRefused("interrupted")
        if plan is None or subject is None or not held.waiting:
            raise ApprovalRefused("not_pending")
        if plan.publication.fence is not None:  # pragma: no cover - a fence ends what waits
            raise ApprovalRefused("not_pending")
        # The record is a file; the ledger says what was asked for.
        asked = _request(plan.publication, subject, now=change.created_at, ttl=timedelta())
        if _said(asked) != _said(change):
            raise ApprovalRefused("ledger_mismatch")

    def ready(self, change: FilePendingChange) -> None:
        held = self._look(change)
        assert held.plan is not None and held.subject is not None  # noqa: S101 - `confirm`
        if not parent_ready(held.subject.parent_path, held.plan.parents):
            raise ApprovalRefused("parent_not_applied")

    def decline(self, change: FilePendingChange) -> None:
        self._decline(self._look(change), "approval_denied")

    def _decline(self, held: _Held, reason: str) -> None:
        subject, lease = held.subject, self._take(held)
        try:
            if isinstance(subject, FilePublicationItemRecord):
                self._ledger.decline(lease, subject.item_id, reason)
            elif subject is not None:
                # A directory has no `expired`; what is below it says why it ended.
                self._ledger.settle_parent(lease, subject.path, "denied")
        except (FilesRefusal, StalePublicationLease):  # a cancel came first
            raise ApprovalRefused("not_pending") from None

    def start(self, change: FilePendingChange) -> BoundAttempt:
        held = self._look(change)
        assert isinstance(held.subject, FilePublicationItemRecord)  # noqa: S101 - `confirm`
        lease = self._take(held)
        try:
            return BoundAttempt(self._ledger.start_attempt(lease, held.subject.item_id), lease)
        except StalePublicationLease:  # a cancel came first
            raise ApprovalRefused("not_pending") from None

    def settle(
        self, change: FilePendingChange, attempt: BoundAttempt, outcome: InstallOutcome
    ) -> None:
        assert attempt.lease is not None and attempt.start.attempt_id is not None  # noqa: S101
        self._ledger.settle_attempt(
            attempt.lease,
            attempt.start.attempt_id,
            outcome.outcome,
            reason=outcome.reason,
            observed=outcome.observed,
            kept=outcome.kept,
        )

    def approve_directory(self, change: FilePendingChange) -> None:
        held = self._look(change)
        assert isinstance(held.subject, FilePublicationParentRecord)  # noqa: S101 - `confirm`
        try:
            self._ledger.approve_parent(self._take(held), held.subject.path)
        except StalePublicationLease:  # a cancel came first
            raise ApprovalRefused("not_pending") from None

    def settle_directory(self, change: FilePendingChange, outcome: str) -> None:
        held = self._look(change)
        assert isinstance(held.subject, FilePublicationParentRecord)  # noqa: S101 - `confirm`
        self._ledger.settle_parent(self._take(held), held.subject.path, outcome)

    def close(self, change: FilePendingChange, apply: FileWorkspaceStore) -> None:
        held = self._look(change)
        item = held.subject
        unproved = {"applied_unverified", "indeterminate"}
        if (
            held.plan is None
            or not isinstance(item, FilePublicationItemRecord)
            or not (item.state in unproved or item.reason == ExternalChangeDisplaced.CODE)
        ):
            raise ApprovalRefused("not_unknown")
        name = held.plan.publication.publication_id
        self._discard_copies(change, name, item, apply)
        try:
            closed = self._ledger.close_retained(change.owner_principal_id, name, item.item_id)
        except FileWorkspaceBusyError:
            raise ApprovalRefused("busy") from None
        if not closed:
            raise ApprovalRefused("nothing_kept")

    def _discard_copies(
        self,
        change: FilePendingChange,
        publication_id: str,
        item: FilePublicationItemRecord,
        apply: FileWorkspaceStore,
    ) -> None:
        for attempt_id in self._ledger.attempts_of(
            change.owner_principal_id, publication_id, item.item_id
        ):
            with suppress(FilesRefusal):
                apply.discard_upload(attempt_upload_id(attempt_id))

    # ---- the records that say less than the ledger --------------------------------------

    def tidy(self, space: ComposedFileWorkspace, *, first: str | None = None) -> bool:
        """Close the requests that nothing waits for any more, and those past their time.

        At most `_BATCH`, beginning with the one named `first`; answers whether there
        may be more, for the caller to give the lock back and ask again. One that is
        being applied is left: only `recover` can say what it did.
        """
        now, closed = self._clock(), 0
        cancelled: dict[str, _Held] = {}
        plans: _Plans = {}
        for held in self._publications(space, plans, first):
            if closed == _BATCH:
                break
            change = held.change
            if held.plan is not None and held.plan.publication.fence is not None:
                cancelled[held.plan.publication.publication_id] = held
            if change.status is not FilePendingStatus.PENDING or held.state == "applying":
                continue
            if held.waiting:
                if change.expires_at > now:
                    continue
                try:
                    self._decline(held, "approval_expired")
                except ApprovalRefused:
                    continue  # the next pass closes it, as the cancel left it
                finally:
                    plans.clear()  # one that ends can end others
                decide_change(
                    space, change, status=FilePendingStatus.EXPIRED, now=now, decision="expired"
                )
            else:
                self._close(space, held)
            closed += 1
        for held in cancelled.values():
            self._end_cancelled(held)
        return closed == _BATCH

    def _end_cancelled(self, held: _Held) -> None:
        """Only whoever holds a lease ends a publication that was cancelled under one."""
        with suppress(ApprovalRefused, StalePublicationLease):
            self._ledger.refresh(self._take(held))

    # ---- an apply that died ------------------------------------------------------------

    def recover(
        self, space: ComposedFileWorkspace, apply: FileWorkspaceStore, *, first: str | None = None
    ) -> None:
        """Settle every apply that an operator that died left open, then `tidy` once.

        One whose evidence cannot be read now stays for the next time. Last go the
        private copies of attempts that are over: a record that was closed, or an
        item asked for again, leads to its copy no more.
        """
        for held in list(self._publications(space, {})):
            change = held.change
            if change.status is FilePendingStatus.APPLYING:
                if change.reason is not None:
                    continue  # recorded as unproved: that is for a person (`close_unknown`)
            elif held.state != "applying":
                continue  # it waits, or `tidy` closes it
            try:
                self._recover(space, apply, held)
            except FileWorkspaceUnavailableError:
                _LOG.warning(
                    "publication change %s stays open: its volume did not answer, "
                    "or its operator is still at work",
                    change.pending_change_id,
                )
        self.tidy(space, first=first)
        if self._principal_id is not None:
            copies = {
                attempt_id_of_upload(upload_id): upload_id for upload_id in apply.staged_uploads()
            }
            for attempt_id in self._ledger.finished_attempts(self._principal_id, tuple(copies)):
                with suppress(FilesRefusal, FileWorkspaceUnavailableError):
                    apply.discard_upload(copies[attempt_id])

    def _recover(
        self, space: ComposedFileWorkspace, apply: FileWorkspaceStore, held: _Held
    ) -> None:
        change, subject, plan = held.change, held.subject, held.plan
        if held.waiting:
            # The record says that it was begun and the ledger, which is written first,
            # knows of no approval. Nothing is applied on the word of a file.
            with suppress(ApprovalRefused):  # a cancel came first
                self._decline(held, "approval_denied")
        elif subject is None or plan is None or held.state != "applying":
            pass
        elif isinstance(subject, FilePublicationParentRecord):
            # Whether it was made already does not matter, only that it is there.
            path = full_path(plan.publication.destination_root, subject.path)
            self.settle_directory(change, directory_outcome(apply, path))
        else:
            lease = self._take(held)
            path = full_path(plan.publication.destination_root, subject.relative_path)
            for attempt_id in self._ledger.unresolved(lease, subject.item_id):
                self._ledger.reconcile(
                    lease, attempt_id, lambda a, i: self._left_by(space, apply, change, path, a, i)
                )
        # The ledger knows, so the copies are evidence no more, unless it knows nothing.
        held = self._look(change)
        item = held.subject
        if (
            held.plan is not None
            and isinstance(item, FilePublicationItemRecord)
            and item.state != "indeterminate"
        ):
            self._discard_copies(change, held.plan.publication.publication_id, item, apply)
        self._close(space, held)
        if held.plan is not None and held.plan.publication.fence is not None:
            self._end_cancelled(held)

    def _left_by(
        self,
        space: ComposedFileWorkspace,
        apply: FileWorkspaceStore,
        change: FilePendingChange,
        path: str,
        attempt: FilePublicationAttemptRecord,
        item: FilePublicationItemRecord,
    ) -> InstallOutcome:
        """What a dead operator's attempt did, by its record and the names it left.

        `path` is the ledger's. The record is read here, once the staged file is
        held: until then its operator may still have been at work, and gone further
        than the record said when it was listed.
        """
        nothing = InstallOutcome(AttemptOutcome.RETRYABLE, "unavailable")
        assert space.staging is not None and space.pending is not None  # noqa: S101 - approval
        copy = attempt_upload_id(attempt.attempt_id)
        with ExitStack() as stack:
            # The operator holds it until the outcome is recorded, whatever became
            # of the connection its lock was on.
            with suppress(FilesRefusal):
                stack.enter_context(space.staging.exclusive_upload(item.staged_upload_id))
            record = space.pending.get(change.pending_change_id)
            if record is not None and record.status is FilePendingStatus.PENDING:
                return nothing  # its copy was not complete, so the target was never named
            found = install_outcome(
                lambda: apply.recover_upload(
                    copy,
                    path,
                    sha256=item.sha256,
                    preimage_version_id=attempt_preimage_id(attempt.attempt_id)
                    if item.intent == "replace"
                    else None,
                ),
                item,
                self._clock,
                recovering=True,
            )
            # A create that did not get as far as its link leaves no name to tell. Its
            # copy does: the store vouches for none that ever had a second name.
            if found.outcome is AttemptOutcome.INDETERMINATE and record is not None:
                with suppress(FilesRefusal):
                    if apply.upload_digest(copy)[2] == (record.result or {}).get(COPY_VERSION):
                        return nothing
            return found


class FilePublicationRequester:
    """Asks the operator for what sealed publications need (see the module docstring)."""

    def __init__(
        self,
        *,
        ledger: FilePublicationLedger,
        workspaces: Sequence[ComposedFileWorkspace],
        unit_of_work: Callable[[], UnitOfWork],
        ttl: timedelta,
        name: str = "requester",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self._ledger: Final = ledger
        self._spaces: Final = tuple(
            space for space in workspaces if space.write_mode is WriteMode.APPROVAL
        )
        self._unit_of_work = unit_of_work
        self._ttl: Final = ttl
        self._name: Final = name
        self._clock = clock
        self._stopping = stopping
        self._approvals: Final = PublicationApprovals(ledger=ledger, name=name, clock=clock)

    def run_once(self, principal_id: str) -> int:
        """One pass over every approval workspace; how many approvals it asked for.

        A publication or a workspace that cannot be worked on now holds up no other.
        Between batches it looks whether the process is to stop.
        """
        asked = 0
        for space in self._spaces:
            try:
                for publication_id in self._ledger.sealed_in(principal_id, space.workspace_id):
                    batch = _BATCH
                    while batch == _BATCH and not self._stopping():
                        batch = self._work_on(space, principal_id, publication_id)
                        asked += batch
                more = True
                while more and not self._stopping():
                    with self._unit_of_work() as unit_of_work:
                        unit_of_work.file_workspace.lock_workspace(space.workspace_id)
                        more = self._approvals.tidy(space)
            except FileWorkspaceUnavailableError:
                _LOG.warning("no approvals asked for in %s: it did not answer", space.workspace_id)
        return asked

    def _work_on(self, space: ComposedFileWorkspace, principal_id: str, name: str) -> int:
        """One batch of one publication, under the workspace's lock, given back after it."""
        with self._unit_of_work() as unit_of_work:
            unit_of_work.file_workspace.lock_workspace(space.workspace_id)
            plan = self._ledger.look(principal_id, name)
            if plan is None or not self._has_work(space, plan):
                return 0
            lease = self._ledger.take(principal_id, name, self._name)
            if lease is None:  # it settled, or was cancelled, since it was listed
                return 0
            asked = 0
            # A cancel, or the last request that ended, closes the publication.
            with suppress(StalePublicationLease):
                self._end_lost(space, lease)
                asked = self._ask(space, lease)
                self._ledger.refresh(lease)
            return asked

    @staticmethod
    def _lost(space: ComposedFileWorkspace, subject: _Subject) -> bool:
        """Whether it waits for a request that has no live record (only by outside hands)."""
        state = (
            subject.outcome if isinstance(subject, FilePublicationParentRecord) else subject.state
        )
        if state not in {"pending", "pending_approval"} or subject.pending_change_id is None:
            return False
        assert space.pending is not None  # noqa: S101 - an approval workspace has one
        change = space.pending.get(subject.pending_change_id)
        return change is None or change.status not in {
            FilePendingStatus.PENDING,
            FilePendingStatus.APPLYING,
        }

    def _has_work(self, space: ComposedFileWorkspace, plan: PublicationPlan) -> bool:
        return (
            plan.publication.fence is not None
            or any(each.outcome == "waiting_parent" for each in plan.parents)
            or any(each.state in _REQUESTABLE for each in plan.items)
            or any(self._lost(space, each) for each in plan.parents)
            or any(self._lost(space, each) for each in plan.items)
        )

    def _end_lost(self, space: ComposedFileWorkspace, lease: PublicationLease) -> None:
        for parent in self._ledger.plan(lease).parents:
            if self._lost(space, parent):
                self._ledger.settle_parent(lease, parent.path, "denied")
        for item in self._ledger.plan(lease).items:
            if self._lost(space, item):
                self._ledger.decline(lease, item.item_id, "approval_denied")

    def _ask(self, space: ComposedFileWorkspace, lease: PublicationLease) -> int:
        """Record each request, then tie it to its row: one without a row is never approved."""
        assert space.pending is not None  # noqa: S101 - an approval workspace has one
        plan, asked = self._ledger.plan(lease), 0
        if plan.publication.fence is not None:
            return 0
        wanted: list[_Subject] = [each for each in plan.parents if each.outcome == "waiting_parent"]
        wanted += [each for each in plan.items if each.state in _REQUESTABLE]
        for subject in wanted[:_BATCH]:
            lease = self._ledger.renew(lease)
            change = _request(plan.publication, subject, now=self._clock(), ttl=self._ttl)
            space.pending.create(change)
            if isinstance(subject, FilePublicationParentRecord):
                where: dict[str, str] = {"parent": subject.path}
            else:
                where = {"item_id": subject.item_id}
            self._ledger.link_pending(lease, change.pending_change_id, **where)
            asked += 1
        return asked
