"""The bulk publication ledger's operations (BWFP WP2). Nothing composes this service.

No capability, route, setting or worker reaches it, and its limits admit nothing
by default. It keeps what a later transport (WP3) and worker (WP4, WP5) need to
be right about after a lost reply, a second worker or a crash:

* **begin** checks everything first and reserves last, in one transaction. A
  refusal leaves no row and no reservation. A replace is refused here, again at
  every attempt, by the operator and by the store (`PublicationBinding.require`).
* **stage** answers each item from the ledger. A ticket's token is never here:
  `ISSUED` says one is due, once, and a replay says only that it was issued.
* **finalize** re-reads the staged bytes, then seals and writes the outbox row
  in one transaction.
* **a lease** is a worker name, an expiry and a fence that only counts up. Every
  write a worker makes names its fence, so one that was replaced cannot settle
  anything. An attempt is written before the target is touched; one left open by
  an earlier fence must be reconciled, never repeated.
* **space** is held from begin until the bytes are known to be the installed
  file's, or seen to be gone. An unknown outcome keeps its space and evidence.
  Disks and holds are read under the admission lock, never before a wait for it.
* **an end** settles every undecided file and directory with the header and its
  outbox row, so a terminal publication never has one waiting.

Files are written only through `FileWorkspaceStore`, under a staging id given at
begin, so a crash cannot leave staged bytes no row accounts for.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.contracts.file_publications import (
    FilePublicationAttemptRecord,
    FilePublicationItemRecord,
    FilePublicationParentRecord,
    FilePublicationRecord,
    FilePublicationRepository,
)
from my_pa.contracts.ports import (
    FileWorkspaceBusyError,
    FileWorkspaceEntry,
    FileWorkspacePublication,
    FileWorkspaceStore,
    FileWorkspaceUnavailableError,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.paths import WorkspacePath, parse_path
from my_pa.domain.files.publication import (
    CURSOR_TTL_SECONDS,
    MAX_STAGE_ITEMS,
    MAX_STAGE_TEXT_BYTES,
    RECEIPT_RETENTION_SECONDS,
    SCHEMA_VERSION,
    ExternalChangeDisplaced,
    KeyDecision,
    PublicationBinding,
    PublicationRefusal,
    ReplacementStrategy,
    StrategyRefusal,
    UncertainInstall,
    attempt_preimage_id,
    decide_request_key,
    parse_inventory,
    settle,
)
from my_pa.domain.files.publication_ledger import (
    ATTEMPT_ID_PREFIX,
    PUBLICATION_ID_PREFIX,
    TERMINAL_STATES,
    AttemptOutcome,
    Need,
    PoolBudget,
    PublicationLimits,
    ReservationKind,
    StageSubject,
    StorageObservation,
    decide_stage,
    fenced_stage,
    fits,
    issuance_fingerprint,
    item_needs,
    parent_needs,
    parse_publication_ticket_id,
)
from my_pa.domain.files.sdcc_placement import PlacementDeniedError
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import (
    TICKET_TTL_DEFAULT_SECONDS,
    TICKET_TTL_MAX_SECONDS,
    TICKET_TTL_MIN_SECONDS,
    FilesReason,
)
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "AttemptStart",
    "FilePublicationLedger",
    "InstallOutcome",
    "KeptVersion",
    "ObservedInstall",
    "PublicationCreator",
    "PublicationLease",
    "PublicationPlan",
    "PublicationUpload",
    "StageTickets",
    "StalePublicationLease",
    "directory_outcome",
    "failed_outcome",
    "full_path",
    "install_outcome",
    "parent_ready",
]

_LOG: Final = logging.getLogger(__name__)

_ISSUANCE_ID: Final = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_STAGE_FIELDS: Final = frozenset({"item_id", "issuance_id", "expected_generation"})
_UNDECIDED: Final = frozenset({"declared", "receiving", "staged", "waiting_parent"})
#: What a cancel after the claim also ends: nothing of it is installed.
_CANCELLABLE: Final = _UNDECIDED | {"pending_approval", "retryable_error"}
_STARTABLE: Final = frozenset({"staged", "waiting_parent", "pending_approval", "retryable_error"})
#: What an approval can be asked for; a try that did nothing needs a new one.
_REQUESTABLE: Final = frozenset({"staged", "waiting_parent", "retryable_error"})
_SATISFIED_PARENTS: Final = frozenset({"created", "reused"})
_OPEN_PARENTS: Final = frozenset({"waiting_parent", "pending"})
#: A refusal that says the target was not as expected; the rest are `refused`.
_CONFLICTS: Final = frozenset(
    {"exists", "external_change_detected", "not_found", "version_conflict"}
)


class StalePublicationLease(Exception):  # noqa: N818 - a worker's signal to stop
    """The fence moved on, or the lease ran out before a new mutation."""


@dataclass(frozen=True, slots=True)
class PublicationCreator:
    """The authenticated scope a publication belongs to; never read from a request."""

    principal_id: str
    client_ref: str


@dataclass(frozen=True, slots=True)
class PublicationLease:
    principal_id: str
    publication_id: str
    worker: str
    fence: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ObservedInstall:
    """What was read at the path from the attempt's own object, after the install."""

    version: str
    length: int
    sha256: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class AttemptStart:
    """A journalled attempt and the binding its store call carries, or why there is none."""

    attempt_id: str | None
    binding: PublicationBinding | None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class PublicationPlan:
    publication: FilePublicationRecord
    parents: tuple[FilePublicationParentRecord, ...]
    items: tuple[FilePublicationItemRecord, ...]
    #: Directories the operator has approved (`approve_parent`); only `look` reads them.
    approved: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class KeptVersion:
    """A file the store preserved under `version_id`, as it is kept."""

    version_id: str
    version: str
    size: int


@dataclass(frozen=True, slots=True)
class InstallOutcome:
    """What one store call proved, in the ledger's terms."""

    outcome: AttemptOutcome
    reason: str | None = None
    observed: ObservedInstall | None = None
    kept: tuple[KeptVersion, ...] = ()
    #: Another writer's object that is no version: kept, but with no history row.
    unlisted: str | None = None

    def report(self, attempt_id: str) -> None:
        """Leave an operator the id no row holds; ids only, never a path."""
        if self.unlisted is not None:
            _LOG.warning(
                "publication attempt %s kept another writer's object as %s",
                attempt_id,
                self.unlisted,
            )


class StageTickets(Protocol):
    """Who mints and closes the tickets, in the ledger's own transaction (BWFP WP3)."""

    def issue(
        self,
        unit_of_work: UnitOfWork,
        publication: FilePublicationRecord,
        item: FilePublicationItemRecord,
        *,
        generation: int,
        now: datetime,
        expires_at: datetime,
    ) -> dict[str, str]:
        """The new generation's ticket, for this one answer; only its digest is kept."""

    def close(
        self,
        unit_of_work: UnitOfWork,
        item: FilePublicationItemRecord,
        *,
        principal_id: str,
        completed: bool,
        now: datetime,
    ) -> None:
        """End the item's current ticket: its bytes are `completed`, or it is superseded."""


@dataclass(frozen=True, slots=True)
class PublicationUpload:
    """The item one usable ticket writes to, as the ledger holds it now."""

    creator: PublicationCreator
    publication_id: str
    workspace_id: str
    item_id: str
    generation: int
    staged_upload_id: str
    byte_length: int
    sha256: str


@dataclass(frozen=True, slots=True)
class _Storage:
    """One workspace's target and state, and every area whose space they may share."""

    approval: bool
    own: tuple[StorageObservation, StorageObservation]
    every: tuple[StorageObservation, ...]

    def item(self, item_id: str, length: int, replaced: int | None = None) -> tuple[Need, ...]:
        return item_needs(
            item_id,
            length,
            replaced_length=replaced,
            approval=self.approval,
            storage=self.own,
        )

    def parent(self, path: str) -> tuple[Need, ...]:
        return parent_needs(path, approval=self.approval, storage=self.own)


def _mint(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(16)}"


def _not_found() -> FilesRefusal:
    return FilesRefusal("publication_id", FilesReason.NOT_FOUND)


def full_path(root: str, relative: str) -> str:
    """An item's or directory's path in its workspace."""
    base = parse_path(root, "destination_root", allow_root=True)
    return WorkspacePath((*base.components, *relative.split("/"))).text


def parent_ready(path: str | None, parents: Sequence[FilePublicationParentRecord]) -> bool:
    """Whether the directory something goes into is there; the root always is."""
    outcomes = {parent.path: parent.outcome for parent in parents}
    return path is None or outcomes[path] in _SATISFIED_PARENTS


#: A directory that cannot be made because of what someone else did there.
_CHANGED: Final = frozenset({FilesReason.EXISTS.value, FilesReason.NOT_FOUND.value})


def directory_outcome(store: FileWorkspaceStore, path: str, *, may_make: bool = True) -> str:
    """Make one directory, or find it there; what that makes of it in the ledger's terms.

    One that is there needs nobody's leave to be used, so without `may_make` only a
    missing one is `denied`.
    """
    if may_make:
        try:
            store.mkdir(path)
        except FilesRefusal as refusal:
            if refusal.code != FilesReason.EXISTS:
                return "externally_changed" if refusal.code in _CHANGED else "denied"
        else:
            return "created"
    there = None
    with suppress(FilesRefusal):  # it may have gone again meanwhile
        there = store.stat(path).kind
    if there is EntryKind.DIRECTORY:
        return "reused"
    return "externally_changed" if may_make or there is not None else "denied"


def failed_outcome(
    failure: ExternalChangeDisplaced
    | UncertainInstall
    | FilesRefusal
    | StrategyRefusal
    | FileWorkspaceUnavailableError,
) -> InstallOutcome:
    """What an install that did not simply succeed proved, by what it raised."""
    if isinstance(failure, ExternalChangeDisplaced):
        displaced = failure
        kept = [
            KeptVersion(
                displaced.preimage_version_id, displaced.preimage_version, displaced.preimage_size
            )
        ]
        unlisted = None
        if displaced.displaced_version_id != displaced.preimage_version_id:
            if displaced.displaced_readable:
                kept.append(
                    KeptVersion(
                        displaced.displaced_version_id,
                        displaced.displaced_version,
                        displaced.displaced_size,
                    )
                )
            else:
                unlisted = displaced.displaced_version_id
        return InstallOutcome(
            AttemptOutcome.UNVERIFIED, displaced.code, kept=tuple(kept), unlisted=unlisted
        )
    if isinstance(failure, UncertainInstall):
        uncertain = failure
        proven = uncertain.code == UncertainInstall.UNVERIFIED
        preimage: tuple[KeptVersion, ...] = ()
        if uncertain.preimage_version_id is not None and uncertain.preimage_version is not None:
            preimage = (
                KeptVersion(
                    uncertain.preimage_version_id,
                    uncertain.preimage_version,
                    uncertain.preimage_size or 0,
                ),
            )
        return InstallOutcome(
            AttemptOutcome.UNVERIFIED if proven else AttemptOutcome.INDETERMINATE, kept=preimage
        )
    if isinstance(failure, FileWorkspaceUnavailableError):
        return InstallOutcome(AttemptOutcome.RETRYABLE, "unavailable")
    return InstallOutcome(AttemptOutcome.REFUSED, failure.code)


def install_outcome(
    install: Callable[[], FileWorkspacePublication | None],
    item: FilePublicationItemRecord,
    clock: Callable[[], datetime],
    *,
    recovering: bool = False,
) -> InstallOutcome:
    """Run one guarded install, or the recovery of one, and say what it proved.

    A store that cannot answer changed nothing in an install (after an exchange
    it raises `UncertainInstall`), so that can be tried again. In a recovery it
    proves nothing yet, and is raised for a later pass.
    """
    try:
        done = install()
    except FileWorkspaceUnavailableError as away:
        if recovering:
            raise
        return failed_outcome(away)
    except (FilesRefusal, StrategyRefusal) as refusal:
        if recovering:
            return InstallOutcome(AttemptOutcome.INDETERMINATE)
        return failed_outcome(refusal)
    except (ExternalChangeDisplaced, UncertainInstall) as unproven:
        return failed_outcome(unproven)
    if done is None:
        return InstallOutcome(AttemptOutcome.RETRYABLE, "unavailable")
    versions: tuple[KeptVersion, ...] = ()
    if done.preimage_version_id is not None and done.preimage_version is not None:
        versions = (
            KeptVersion(done.preimage_version_id, done.preimage_version, done.preimage_size or 0),
        )
    return InstallOutcome(
        AttemptOutcome.VERIFIED,
        observed=ObservedInstall(done.entry.version, item.byte_length, item.sha256, clock()),
        kept=versions,
    )


def _above(path: str) -> str | None:
    head, _, _ = path.rpartition("/")
    return head or None


class FilePublicationLedger:
    """See the module docstring. `now` is always the injected clock's."""

    def __init__(
        self,
        *,
        workspaces: Sequence[ComposedFileWorkspace],
        unit_of_work: Callable[[], UnitOfWork],
        budgets: Sequence[PoolBudget],
        limits: PublicationLimits | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        tickets: StageTickets | None = None,
    ) -> None:
        self._tickets: Final = tickets
        self._spaces: Final = {space.workspace_id: space for space in workspaces}
        self._unit_of_work = unit_of_work
        self._budgets: Final = tuple(budgets)
        self._limits: Final = limits or PublicationLimits()
        self._clock = clock

    # ---- begin ----------------------------------------------------------------------

    def begin(
        self,
        creator: PublicationCreator,
        request: Mapping[str, Any],
        *,
        observers: Sequence[str] = (),
        monitoring_required: bool = False,
    ) -> dict[str, Any]:
        """Admit one inventory whole, or refuse it whole; the same key and digest replays.

        `observers` are the clients that may watch it. They are fixed here: a replay
        answers the publication as it began.
        """
        inventory = parse_inventory(request)
        workspace_id = str(request["workspace_id"])
        space = self._spaces.get(workspace_id)
        if space is None:
            raise PublicationRefusal("workspace_id", "not_found")
        if space.write_mode not in (WriteMode.DIRECT, WriteMode.APPROVAL):
            raise PublicationRefusal("workspace_id", "workspace_read_only")
        now = self._clock()

        def retained(rows: FilePublicationRepository) -> dict[str, Any] | None:
            held = rows.by_key(
                creator.principal_id, creator.client_ref, workspace_id, inventory.request_key
            )
            decision = decide_request_key(
                inventory.request_key,
                inventory.manifest_sha256,
                now=int(now.timestamp()),
                retained_manifest_sha256=None if held is None else held.manifest_sha256,
                settled_at=None
                if held is None or held.settled_at is None
                else int(held.settled_at.timestamp()),
            )
            if held is not None and decision is KeyDecision.REPLAY:
                return self._begun(held, replayed=True)
            if decision is not KeyDecision.ADMIT:
                raise PublicationRefusal("request_key", decision.value)
            return None

        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            replayed = retained(rows)
            if replayed is not None:
                return replayed
            if not self._limits.admitting:
                raise PublicationRefusal("request", "admissions_paused")
            if monitoring_required and not observers:
                raise PublicationRefusal("monitoring_required", "no_observer")
            entries: list[Mapping[str, Any]] = request["entries"]
            self._preflight(space, str(request["destination_root"]), entries, inventory.parents)
            self._expire_idle(rows, creator.principal_id, now, limit=self._limits.live_global)
            rows.lock_admission()
            # The same request may have been admitted while this one waited.
            replayed = retained(rows)
            if replayed is not None:
                return replayed
            storage = self._storage(space)
            needs = [need for path in inventory.parents for need in storage.parent(path)]
            for entry in entries:
                needs.extend(storage.item(entry["item_id"], entry["byte_length"]))
            self._admit(rows, creator, workspace_id, needs, storage)
            publication = FilePublicationRecord(
                publication_id=_mint(PUBLICATION_ID_PREFIX),
                owner_principal_id=creator.principal_id,
                client_ref=creator.client_ref,
                workspace_id=workspace_id,
                destination_root=str(request["destination_root"]),
                request_key=inventory.request_key,
                schema_version=SCHEMA_VERSION,
                manifest_sha256=inventory.manifest_sha256,
                files=inventory.files,
                total_bytes=inventory.total_bytes,
                created_at=now,
                touched_at=now,
            )
            rows.insert(
                publication,
                parents=[
                    FilePublicationParentRecord(path, _above(path)) for path in inventory.parents
                ],
                items=[self._item(entry) for entry in entries],
                needs=needs,
                observers=observers,
            )
        return self._begun(publication, replayed=False)

    @staticmethod
    def _begun(publication: FilePublicationRecord, *, replayed: bool) -> dict[str, Any]:
        return {
            "publication_id": publication.publication_id,
            "manifest_sha256": publication.manifest_sha256,
            "state": publication.state,
            "replayed": replayed,
            "files": publication.files,
            "total_bytes": publication.total_bytes,
        }

    @staticmethod
    def _item(entry: Mapping[str, Any]) -> FilePublicationItemRecord:
        create = entry["intent"] == "create"
        strategy = (
            ReplacementStrategy.CREATE_EXCLUSIVE if create else ReplacementStrategy.PRESERVE_BY_LINK
        )
        return FilePublicationItemRecord(
            item_id=entry["item_id"],
            relative_path=entry["relative_path"],
            parent_path=_above(entry["relative_path"]),
            byte_length=entry["byte_length"],
            sha256=entry["sha256"],
            intent=entry["intent"],
            expected_version=entry.get("expected_version"),
            replacement_strategy=strategy.value,
            staged_upload_id=issue_identifier(IdKind.FILE_UPLOAD),
        )

    @staticmethod
    def _preflight(
        space: ComposedFileWorkspace,
        root: str,
        entries: Sequence[Mapping[str, Any]],
        parents: Sequence[str],
    ) -> None:
        """What can be known before anything is reserved; reads the target, never writes it."""
        for index, entry in enumerate(entries):
            replaces = entry["intent"] == "replace"
            strategy = FilePublicationLedger._item(entry).replacement_strategy
            try:
                PublicationBinding("", "", "", strategy).require(replace=replaces)
            except StrategyRefusal as refusal:
                raise PublicationRefusal("entries", refusal.code.lower(), index) from None
            if entry["byte_length"] > space.max_upload_bytes:
                raise PublicationRefusal("byte_length", "too_large", index)
        store = space.store
        # An approval workspace's mount is read-only here; its apply mount answers.
        direct = space.write_mode is WriteMode.DIRECT
        support = store.publication_support() if direct else None
        if support is not None and support.create_exclusive is False:
            raise PublicationRefusal("entries", StrategyRefusal.CODE.lower())
        if support is not None and support.conditional_replace is False:
            # A volume that cannot exchange names or link: every replace, before
            # anything is reserved (the store would refuse it before the target too).
            for index, entry in enumerate(entries):
                if entry["intent"] == "replace":
                    raise PublicationRefusal("entries", StrategyRefusal.CODE.lower(), index)

        def seen(path: str) -> FileWorkspaceEntry | None:
            try:
                return store.stat(path)
            except FilesRefusal as refusal:
                if refusal.code == FilesReason.NOT_FOUND:
                    return None
                raise

        def kind(path: str) -> EntryKind | None:
            entry = seen(path)
            return None if entry is None else entry.kind

        gate = space.sdcr_placement_gate

        def placed(path: str, index: int | None, *, directory: bool, version: str | None) -> None:
            """The single-file writes' own placement decision, before anything is held."""
            if gate is None:
                return
            try:
                gate.admit_create(path, is_directory=directory, expected_version=version)
            except PlacementDeniedError:
                raise PublicationRefusal("relative_path", "invalid_path", index) from None

        base = parse_path(root, "destination_root", allow_root=True)
        if base.components and kind(base.text) is not EntryKind.DIRECTORY:
            raise PublicationRefusal("destination_root", "not_found")

        def full(path: str) -> str:
            return WorkspacePath((*base.components, *path.split("/"))).text

        absent: set[str] = set()
        for parent in parents:  # shallowest first: nothing is below an absent one
            if _above(parent) in absent:
                absent.add(parent)
                placed(full(parent), None, directory=True, version=None)
                continue
            found = kind(full(parent))
            if found is None:
                absent.add(parent)
                placed(full(parent), None, directory=True, version=None)
            elif found is not EntryKind.DIRECTORY:
                raise PublicationRefusal("relative_path", "exists")
        for index, entry in enumerate(entries):
            path = entry["relative_path"]
            expected = entry.get("expected_version")
            placed(full(path), index, directory=False, version=expected)
            current = None if _above(path) in absent else seen(full(path))
            found = None if current is None else current.kind
            if entry["intent"] != "replace":
                if found is not None:
                    raise PublicationRefusal("relative_path", "exists", index)
            elif found is None:
                raise PublicationRefusal("relative_path", "not_found", index)
            elif found is not EntryKind.FILE:
                raise PublicationRefusal("relative_path", "unsupported_entry", index)
            elif current is not None and current.version != expected:
                raise PublicationRefusal("expected_version", "version_conflict", index)

    def _storage(self, space: ComposedFileWorkspace) -> _Storage:
        """The disks as they are now; call it under the admission lock.

        Every workspace is read, not only this one: any of them may share its
        disk and be the one that shows how little is left. One that cannot be
        read stops the admission.
        """
        seen = {
            each.workspace_id: (
                each.store.storage_observation(),
                each.staging_store.storage_observation(),
            )
            for each in self._spaces.values()
        }
        return _Storage(
            approval=space.write_mode is WriteMode.APPROVAL,
            own=seen[space.workspace_id],
            every=tuple(area for pair in seen.values() for area in pair),
        )

    def _admit(
        self,
        rows: FilePublicationRepository,
        creator: PublicationCreator,
        workspace_id: str,
        needs: Sequence[Need],
        storage: _Storage,
    ) -> None:
        """Every limit at once, under the admission lock."""
        limits = self._limits
        own, everyone = rows.live_counts(creator.principal_id, creator.client_ref, workspace_id)
        if own >= limits.live_per_client or everyone >= limits.live_global:
            raise PublicationRefusal("entries", "quota")
        decisions = sum(need.kind is ReservationKind.PENDING for need in needs)
        own, everyone = rows.pending_decisions(creator.principal_id, creator.client_ref)
        if (
            own + decisions > limits.decisions_per_client
            or everyone + decisions > limits.decisions_global
        ):
            raise PublicationRefusal("entries", "quota")
        self._fits(rows, needs, storage)

    def _fits(
        self, rows: FilePublicationRepository, needs: Sequence[Need], storage: _Storage
    ) -> None:
        if not fits(needs, held=rows.held(), budgets=self._budgets, observed=storage.every):
            raise PublicationRefusal("entries", "quota")

    # ---- the creator's own publication ----------------------------------------------------

    def _owned(
        self,
        rows: FilePublicationRepository,
        creator: PublicationCreator,
        publication_id: str,
        now: datetime,
        *,
        for_update: bool = True,
    ) -> FilePublicationRecord:
        """This creator's publication, expired first if it sat idle too long."""
        found = rows.get(creator.principal_id, publication_id, for_update=for_update)
        if found is None or found.client_ref != creator.client_ref:
            raise _not_found()
        idle = timedelta(seconds=self._limits.idle_expiry_seconds)
        if for_update and found.state == "OPEN" and now - found.touched_at > idle:
            self._expire(rows, found, now)
            found = rows.get(creator.principal_id, publication_id)
            assert found is not None  # noqa: S101 - its row is locked
        return found

    def _expire(
        self, rows: FilePublicationRepository, publication: FilePublicationRecord, now: datetime
    ) -> None:
        self._end_items(rows, publication, _UNDECIDED, "expired", now)
        self._end_parents(rows, publication, now)
        self._aggregate(rows, publication, now, fence="expired")

    def _expire_idle(
        self, rows: FilePublicationRepository, principal_id: str, now: datetime, *, limit: int
    ) -> int:
        before = now - timedelta(seconds=self._limits.idle_expiry_seconds)
        due = rows.lock_idle(principal_id, before, limit)
        for publication in due:
            self._expire(rows, publication, now)
        return len(due)

    @staticmethod
    def _end_items(
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        states: frozenset[str],
        ended: str,
        now: datetime,
    ) -> dict[str, str]:
        """Settle every item still in `states`; each keeps the stage it had reached."""
        owner, name = publication.owner_principal_id, publication.publication_id
        prior: dict[str, str] = {}
        for item in rows.items(owner, name):
            if item.state in states:
                prior[item.item_id] = item.state.upper()
                rows.update_item(
                    owner,
                    name,
                    item.item_id,
                    state=ended,
                    prior_stage=prior[item.item_id],
                    settled_at=now,
                )
        return prior

    @staticmethod
    def _close(
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        state: str,
        now: datetime,
        *,
        fence: str | None,
    ) -> None:
        """A terminal state, its lease dropped and its outbox row, in one transaction."""
        owner, name = publication.owner_principal_id, publication.publication_id
        rows.update(
            owner,
            name,
            state=state,
            fence=fence,
            settled_at=now,
            lease_owner=None,
            lease_expires_at=None,
        )
        rows.write_outbox(owner, name, "settled", now)

    def _space_of(self, publication: FilePublicationRecord) -> ComposedFileWorkspace:
        space = self._spaces.get(publication.workspace_id)
        if space is None:
            raise FileWorkspaceUnavailableError
        return space

    # ---- stage -----------------------------------------------------------------------

    def stage(
        self,
        creator: PublicationCreator,
        publication_id: str,
        manifest_sha256: str,
        items: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """One answer per item, in order. A text that is `STAGED` is on disk and synced."""
        return self.stage_in(creator, publication_id, manifest_sha256, items)[1]

    def stage_in(
        self,
        creator: PublicationCreator,
        publication_id: str,
        manifest_sha256: str,
        items: Sequence[Mapping[str, Any]],
    ) -> tuple[str, list[dict[str, Any]]]:
        """`stage`, with the publication's state.

        An item is held against ticket writers until the commit, not only while
        its bytes move: a writer that takes it next then reads the new row.
        """
        self._check_stage(items)
        now = self._clock()
        with ExitStack() as holds, self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._owned(rows, creator, publication_id, now)
            if manifest_sha256 != publication.manifest_sha256:
                raise PublicationRefusal("manifest_sha256", "intent_conflict")
            held = {item.item_id: item for item in rows.items(creator.principal_id, publication_id)}
            answers = [
                {
                    "index": index,
                    "item_id": entry["item_id"],
                    **self._stage_one(
                        unit_of_work, holds, publication, held.get(entry["item_id"]), entry, now
                    ),
                }
                for index, entry in enumerate(items)
            ]
        return publication.state, answers

    @staticmethod
    def _check_stage(items: Sequence[Mapping[str, Any]]) -> None:
        if not 1 <= len(items) <= MAX_STAGE_ITEMS:
            raise PublicationRefusal("items", "too_large" if items else "invalid_value")
        texts = 0
        for index, entry in enumerate(items):
            if any(not entry.get(name) and entry.get(name) != 0 for name in _STAGE_FIELDS):
                raise PublicationRefusal("items", "missing_field", index)
            source = set(entry) - _STAGE_FIELDS
            if source not in ({"text"}, {"request_ticket"}, {"request_ticket", "ttl_seconds"}):
                raise PublicationRefusal("items", "unknown_field", index)
            if _ISSUANCE_ID.match(str(entry["issuance_id"])) is None:
                raise PublicationRefusal("issuance_id", "invalid_value", index)
            if type(entry["expected_generation"]) is not int or entry["expected_generation"] < 0:
                raise PublicationRefusal("expected_generation", "invalid_value", index)
            if "text" in entry:
                if type(entry["text"]) is not str:
                    raise PublicationRefusal("text", "type", index)
                try:
                    texts += len(entry["text"].encode("utf-8"))
                except UnicodeEncodeError:
                    raise PublicationRefusal("text", "invalid_value", index) from None
            else:
                ttl = entry.get("ttl_seconds", TICKET_TTL_DEFAULT_SECONDS)
                if entry["request_ticket"] is not True or type(ttl) is not int:
                    raise PublicationRefusal("items", "invalid_value", index)
                if not TICKET_TTL_MIN_SECONDS <= ttl <= TICKET_TTL_MAX_SECONDS:
                    raise PublicationRefusal("ttl_seconds", "invalid_value", index)
        names = [entry["item_id"] for entry in items]
        if len(set(names)) != len(names):
            raise PublicationRefusal("item_id", "duplicate_item_id")
        if texts > MAX_STAGE_TEXT_BYTES:
            raise PublicationRefusal("text", "too_large")

    @staticmethod
    def _subject(
        publication: FilePublicationRecord, item: FilePublicationItemRecord
    ) -> StageSubject:
        expires = item.ticket_expires_at
        return StageSubject(
            publication_state=publication.state,
            fence=publication.fence,
            item_state=item.state,
            prior_stage=item.prior_stage,
            generation=item.generation,
            offset=item.received_bytes,
            ticket_expires_at=0 if expires is None else int(expires.timestamp()),
        )

    def _stage_one(
        self,
        unit_of_work: UnitOfWork,
        holds: ExitStack[bool | None],
        publication: FilePublicationRecord,
        item: FilePublicationItemRecord | None,
        entry: Mapping[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        if item is None:
            return {"disposition": "UNKNOWN_ITEM"}
        rows, tickets = unit_of_work.file_publications, self._tickets
        owner, name = publication.owner_principal_id, publication.publication_id
        text = entry["text"].encode("utf-8") if "text" in entry else None
        matches = None
        if text is not None:
            matches = (len(text), hashlib.sha256(text).hexdigest()) == (
                item.byte_length,
                item.sha256,
            )
        fingerprint = issuance_fingerprint(entry)
        decision = decide_stage(
            self._subject(publication, item),
            known=rows.issuance(owner, name, item.item_id, entry["issuance_id"]),
            fingerprint=fingerprint,
            expected_generation=entry["expected_generation"],
            text_matches=matches,
            now=int(now.timestamp()),
        )
        answer: dict[str, Any] = {"disposition": decision.disposition, **decision.facts}
        if not decision.record:
            if tickets is not None and "offset" in answer and item.generation:
                answer["offset"] = self._resumable(publication, item)
            return answer
        store = self._space_of(publication).staging_store
        if text is not None or tickets is not None:
            try:
                self._hold(holds, store, item)
            except FileWorkspaceBusyError:
                # Its ticket's holder is sending now. Nothing changed: not the
                # ticket, not the bytes, and this issuance id is still unused.
                return {"disposition": "REFUSED", "reason": "unavailable"}
        if tickets is not None and item.generation:
            tickets.close(unit_of_work, item, principal_id=owner, completed=False, now=now)
        if text is None:
            issued = item.generation + 1
            ttl = entry.get("ttl_seconds", TICKET_TTL_DEFAULT_SECONDS)
            if tickets is not None:
                answer["offset"] = store.upload_offset(item.staged_upload_id)
                answer["ticket"] = tickets.issue(
                    unit_of_work,
                    publication,
                    item,
                    generation=issued,
                    now=now,
                    expires_at=now + timedelta(seconds=ttl),
                )
            changes: dict[str, object] = {
                "state": "receiving",
                "generation": issued,
                "ticket_expires_at": now + timedelta(seconds=ttl),
            }
        else:
            issued = item.generation
            changes = {"state": "staged", "staged_version": self._write(store, item, text)}
            # The whole content is durable, whatever a ticket had sent before.
            changes["received_bytes"] = item.byte_length
        # First: a second session with this id fails here, before the item moves.
        rows.record_issuance(
            owner,
            name,
            item.item_id,
            entry["issuance_id"],
            fingerprint=fingerprint,
            supplied_generation=entry["expected_generation"],
            issued_generation=issued,
            disposition=decision.disposition,
            now=now,
        )
        rows.update_item(owner, name, item.item_id, **changes)
        rows.update(owner, name, touched_at=now)
        return answer

    @staticmethod
    def _write(store: FileWorkspaceStore, item: FilePublicationItemRecord, text: bytes) -> str:
        """Private bytes under the item's own staging id, replacing what a ticket had sent.

        In place, so the object the caller holds is the one written.
        """
        store.restart_upload(item.staged_upload_id)
        store.append_upload(item.staged_upload_id, 0, [text], limit=item.byte_length)
        length, sha256, version = store.upload_digest(item.staged_upload_id)
        if (length, sha256) != (item.byte_length, item.sha256):
            raise FileWorkspaceUnavailableError
        return version

    @staticmethod
    def _hold(
        holds: ExitStack[bool | None], store: FileWorkspaceStore, item: FilePublicationItemRecord
    ) -> None:
        """Make the item's staged object if there is none, and hold it."""
        try:
            store.begin_upload(item.staged_upload_id, publication=True)
        except FilesRefusal as refusal:
            if refusal.reason is not FilesReason.EXISTS:
                raise
        holds.enter_context(store.exclusive_upload(item.staged_upload_id))

    def _resumable(
        self, publication: FilePublicationRecord, item: FilePublicationItemRecord
    ) -> int:
        """Where a ticket's holder goes on: recorded as durable, and still on disk.

        The row only counts forward, and wrong bytes are thrown away, so the disk
        can hold less; an append not yet recorded makes it hold more.
        """
        store = self._space_of(publication).staging_store
        try:
            return min(item.received_bytes, store.upload_offset(item.staged_upload_id))
        except FilesRefusal:
            return 0

    def upload(self, creator: PublicationCreator, transfer_id: str) -> PublicationUpload | None:
        """The item this creator's ticket may write to now; `None` for every other case."""
        named = parse_publication_ticket_id(transfer_id)
        if named is None:
            return None
        staged_upload_id, generation = named
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            origin = rows.origin(creator.principal_id, staged_upload_id=staged_upload_id)
            if origin is None:
                return None
            publication = rows.get(creator.principal_id, origin[0], for_update=False)
            items = rows.items(creator.principal_id, origin[0])
        item = next(each for each in items if each.item_id == origin[1])
        if (
            publication is None
            or publication.client_ref != creator.client_ref
            or publication.state != "OPEN"
            or item.state != "receiving"
            or self._superseded(item, generation, self._clock()) is not None
        ):
            return None
        return PublicationUpload(
            creator=creator,
            publication_id=publication.publication_id,
            workspace_id=publication.workspace_id,
            item_id=item.item_id,
            generation=generation,
            staged_upload_id=staged_upload_id,
            byte_length=item.byte_length,
            sha256=item.sha256,
        )

    def staging_store(self, upload: PublicationUpload) -> FileWorkspaceStore:
        space = self._spaces.get(upload.workspace_id)
        if space is None:
            raise FileWorkspaceUnavailableError
        return space.staging_store

    def _ticketed(
        self,
        rows: FilePublicationRepository,
        creator: PublicationCreator,
        publication_id: str,
        item_id: str,
        now: datetime,
    ) -> tuple[FilePublicationItemRecord, dict[str, Any] | None]:
        """The item a ticket holder writes to, and the fence that answers instead."""
        publication = self._owned(rows, creator, publication_id, now)
        for item in rows.items(creator.principal_id, publication_id):
            if item.item_id == item_id:
                fenced = fenced_stage(self._subject(publication, item))
                answer = (
                    None
                    if fenced is None
                    else {
                        "disposition": fenced.disposition,
                        **fenced.facts,
                    }
                )
                return item, answer
        raise _not_found()

    @staticmethod
    def _superseded(
        item: FilePublicationItemRecord, generation: int, now: datetime
    ) -> dict[str, Any] | None:
        if generation != item.generation:
            return {"disposition": "SUPERSEDED", "generation": item.generation}
        if item.ticket_expires_at is None or now >= item.ticket_expires_at:
            return {"disposition": "TICKET_EXPIRED", "generation": item.generation}
        return None

    def record_progress(
        self,
        creator: PublicationCreator,
        publication_id: str,
        item_id: str,
        *,
        generation: int,
        received_bytes: int,
    ) -> dict[str, Any]:
        """Bytes a ticket's holder made durable; only the current generation may say so."""
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            item, answer = self._ticketed(rows, creator, publication_id, item_id, now)
            if answer is None:
                answer = self._superseded(item, generation, now)
            if answer is None:
                rows.update_item(
                    creator.principal_id,
                    publication_id,
                    item_id,
                    # The row only counts forward; bytes sent again start lower.
                    received_bytes=max(item.received_bytes, received_bytes),
                )
                rows.update(creator.principal_id, publication_id, touched_at=now)
                answer = {"disposition": "RECEIVING", "offset": received_bytes}
        return answer

    def complete_stage(
        self, creator: PublicationCreator, publication_id: str, item_id: str, *, generation: int
    ) -> dict[str, Any]:
        """Check the staged bytes and record them; never installs or asks for approval.

        They are read outside any transaction (up to 10 GiB, and a cancel must not
        wait), so the item is asked about before and after. A caller that shares
        the staged object with writers holds it throughout.
        """

        def answered(rows: FilePublicationRepository) -> tuple[Any, dict[str, Any] | None]:
            item, answer = self._ticketed(rows, creator, publication_id, item_id, self._clock())
            if answer is None and item.state == "staged":
                answer = {"disposition": "STAGED"}
            return item, answer or self._superseded(item, generation, self._clock())

        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            item, answer = answered(rows)
            publication = rows.get(creator.principal_id, publication_id)
        if answer is not None:
            return answer
        assert publication is not None  # noqa: S101 - its item was just read
        version = self._staged_version(self._space_of(publication).staging_store, item)
        if version is None:
            return {"disposition": "DIGEST_MISMATCH"}
        with self._unit_of_work() as unit_of_work:
            rows, now = unit_of_work.file_publications, self._clock()
            item, answer = answered(rows)
            if answer is None:
                if self._tickets is not None:
                    self._tickets.close(
                        unit_of_work,
                        item,
                        principal_id=creator.principal_id,
                        completed=True,
                        now=now,
                    )
                rows.update_item(
                    creator.principal_id,
                    publication_id,
                    item_id,
                    state="staged",
                    staged_version=version,
                    received_bytes=item.byte_length,
                )
                rows.update(creator.principal_id, publication_id, touched_at=now)
                answer = {"disposition": "STAGED"}
        return answer

    @staticmethod
    def _staged_version(store: FileWorkspaceStore, item: FilePublicationItemRecord) -> str | None:
        """The staged object's token if it holds exactly the declared bytes."""
        try:
            length, sha256, version = store.upload_digest(item.staged_upload_id)
        except FilesRefusal:
            return None
        return version if (length, sha256) == (item.byte_length, item.sha256) else None

    # ---- finalize and cancel ---------------------------------------------------------

    def finalize(
        self, creator: PublicationCreator, publication_id: str, manifest_sha256: str
    ) -> dict[str, Any]:
        """Seal once every item's bytes were read again; a repeat joins the same work."""
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._owned(rows, creator, publication_id, self._clock())
            items = rows.items(creator.principal_id, publication_id)
        joined = self._sealable(publication, items, manifest_sha256)
        if joined is not None:
            return joined
        # Outside any transaction: this can be gigabytes, and a cancel must not wait.
        store = self._space_of(publication).staging_store
        versions = {item.item_id: self._staged_version(store, item) for item in items}
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            now = self._clock()
            publication = self._owned(rows, creator, publication_id, now)
            items = rows.items(creator.principal_id, publication_id)
            joined = self._sealable(publication, items, manifest_sha256)
            if joined is None:
                if any(versions[item.item_id] != item.staged_version for item in items):
                    raise PublicationRefusal("entries", "digest_mismatch")
                rows.update(creator.principal_id, publication_id, state="SEALED", touched_at=now)
                rows.write_outbox(creator.principal_id, publication_id, "sealed", now)
                joined = {"state": "SEALED", "joined": False}
        return joined

    @staticmethod
    def _sealable(
        publication: FilePublicationRecord,
        items: Sequence[FilePublicationItemRecord],
        manifest_sha256: str,
    ) -> dict[str, Any] | None:
        if manifest_sha256 != publication.manifest_sha256:
            raise PublicationRefusal("manifest_sha256", "intent_conflict")
        if publication.state != "OPEN":
            return {"state": publication.state, "joined": True}
        if any(item.state != "staged" for item in items):
            raise PublicationRefusal("entries", "stages_incomplete")
        return None

    def cancel(self, creator: PublicationCreator, publication_id: str) -> dict[str, Any]:
        """Stop what is undecided; work a lease already claimed settles as itself."""
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._owned(rows, creator, publication_id, now)
            if publication.state in TERMINAL_STATES:
                return {"disposition": publication.state, "changed": False}
            if publication.state in {"OPEN", "SEALED"}:
                prior = self._end_items(rows, publication, _UNDECIDED, "cancelled", now)
                self._end_parents(rows, publication, now)
                state = self._aggregate(rows, publication, now, fence="cancelled")
                return {"disposition": state, "changed": True, "prior_stages": prior}
            changed = publication.fence is None
            if changed:
                rows.update(creator.principal_id, publication_id, fence="cancelled")
                self._end_items(rows, publication, _CANCELLABLE, "cancelled", now)
                self._end_parents(rows, publication, now)
        return {
            "disposition": "CANCEL_REQUESTED",
            "reason": "APPLY_IN_FLIGHT",
            "changed": changed,
        }

    def status(self, creator: PublicationCreator, publication_id: str) -> dict[str, Any]:
        """The creator's current view, unpaged. Pages, cursors and filters are WP6's."""
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._owned(rows, creator, publication_id, now, for_update=False)
            settled = publication.settled_at
            if settled is not None and now - settled > timedelta(seconds=RECEIPT_RETENTION_SECONDS):
                raise PublicationRefusal("publication_id", "expired_intent")
            parents = rows.parents(creator.principal_id, publication_id)
            items = rows.items(creator.principal_id, publication_id)
        return {
            "state": publication.state,
            "revision": publication.revision,
            "parents": [{"path": each.path, "outcome": each.outcome} for each in parents],
            "items": [
                {
                    "item_id": each.item_id,
                    "state": each.state,
                    "reason": each.reason,
                    "version": each.installed_version,
                }
                for each in items
            ],
        }

    # ---- the worker's side: leases and fences -------------------------------------------------

    def claim(
        self, principal_id: str, worker: str, *, workspaces: Sequence[str] | None = None
    ) -> PublicationLease | None:
        """Take the oldest sealed publication, or one whose worker let its lease run out.

        `workspaces` names those this worker can apply; `None` takes any.
        """
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = rows.lock_claimable(principal_id, now, workspaces)
            return None if publication is None else self._lease(rows, publication, worker, now)

    def take(self, principal_id: str, publication_id: str, worker: str) -> PublicationLease | None:
        """Lease one publication of an approval workspace, whoever had it; `None` if it is over.

        Only for a caller that holds the workspace's lock, as everyone who works
        on such a publication does: an earlier holder is then done, or dead.
        """
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = rows.get(principal_id, publication_id, for_update=True)
            if publication is None or publication.state in {"OPEN", *TERMINAL_STATES}:
                return None
            return self._lease(rows, publication, worker, now)

    def _lease(
        self,
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        worker: str,
        now: datetime,
    ) -> PublicationLease:
        owner, name = publication.owner_principal_id, publication.publication_id
        fence = publication.lease_fence + 1
        expires = now + timedelta(seconds=self._limits.lease_seconds)
        values: dict[str, object] = {
            "lease_owner": worker,
            "lease_fence": fence,
            "lease_expires_at": expires,
        }
        if publication.state == "SEALED":
            values["state"] = "APPLYING"
            rows.deliver_outbox(owner, name, "sealed", now)
        rows.update(owner, name, **values)
        return PublicationLease(owner, name, worker, fence, expires)

    def look(self, principal_id: str, publication_id: str) -> PublicationPlan | None:
        """The rows as they are now, for a caller that decides nothing by them alone."""
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = rows.get(principal_id, publication_id)
            if publication is None:
                return None
            return PublicationPlan(
                publication,
                rows.parents(principal_id, publication_id),
                rows.items(principal_id, publication_id),
                frozenset(
                    each.subject.removeprefix("parent:")
                    for each in rows.reservations(principal_id, publication_id)
                    if each.kind == ReservationKind.PENDING.value
                    and each.subject.startswith("parent:")
                    and each.closed_at is not None
                ),
            )

    def sealed_in(self, principal_id: str, workspace_id: str) -> tuple[str, ...]:
        """This workspace's sealed publications that have not settled, oldest first."""
        with self._unit_of_work() as unit_of_work:
            return unit_of_work.file_publications.unsettled(principal_id, workspace_id)

    def plan(self, lease: PublicationLease) -> PublicationPlan:
        """What this lease has to work on, as the rows hold it now."""
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, self._clock())
            owner, name = lease.principal_id, lease.publication_id
            return PublicationPlan(publication, rows.parents(owner, name), rows.items(owner, name))

    def renew(self, lease: PublicationLease) -> PublicationLease:
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            self._leased(rows, lease, now)
            expires = now + timedelta(seconds=self._limits.lease_seconds)
            rows.update(lease.principal_id, lease.publication_id, lease_expires_at=expires)
        return replace(lease, expires_at=expires)

    @staticmethod
    def _leased(
        rows: FilePublicationRepository,
        lease: PublicationLease,
        now: datetime,
        *,
        settling: bool = False,
    ) -> FilePublicationRecord:
        """The locked publication, if this fence still holds it.

        A lease that ran out but was not taken over may still settle what it
        did; it may not start anything.
        """
        publication = rows.get(lease.principal_id, lease.publication_id, for_update=True)
        if (
            publication is None
            or publication.lease_owner != lease.worker
            or publication.lease_fence != lease.fence
            or publication.lease_expires_at is None
            or (not settling and publication.lease_expires_at <= now)
        ):
            raise StalePublicationLease
        return publication

    def _aggregate(
        self,
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        now: datetime,
        *,
        fence: str | None = None,
    ) -> str:
        """The publication's state from its rows; terminal exactly when nothing is pending.

        `fence` is one being set now; without it, the fence the row has.
        """
        owner, name = publication.owner_principal_id, publication.publication_id
        current = rows.get(owner, name)
        assert current is not None  # noqa: S101 - its row is locked
        fence = fence or current.fence
        found = settle(
            [(item.state, item.reason) for item in rows.items(owner, name)],
            [parent.outcome for parent in rows.parents(owner, name)],
            fence=fence,
        )
        if found.terminal:
            self._close(rows, current, found.state, now, fence=fence)
        else:
            rows.update(owner, name, state=found.state, fence=fence)
        return found.state

    def refresh(self, lease: PublicationLease) -> str:
        """Settle the aggregate when a cancel ended the last open work."""
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            return self._aggregate(rows, self._leased(rows, lease, now, settling=True), now)

    # ---- parents and pending changes ----------------------------------------------------

    def approve_parent(self, lease: PublicationLease, path: str) -> None:
        """The operator's yes to one directory, kept before the directory is made.

        What waits for a decision holds a place among the pending ones. Giving that
        place back while the directory is still `pending` is the durable record that
        it was decided: every other end of the wait settles the row as well.
        """
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            self._leased(rows, lease, now)
            # A cancel gave the place back as well, so it is not there to be used.
            if not rows.close_reservations(
                lease.principal_id,
                lease.publication_id,
                "released",
                now,
                subject=f"parent:{path}",
                kinds=[ReservationKind.PENDING.value],
            ):
                raise StalePublicationLease

    def settle_parent(self, lease: PublicationLease, path: str, outcome: str) -> str:
        """Record one directory's outcome; an unsatisfied one ends what is below it."""
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, now, settling=True)
            if publication.fence is not None and any(
                each.path == path and each.outcome == "cancelled"
                for each in rows.parents(lease.principal_id, lease.publication_id)
            ):
                # The cancel ended it while the store was asked: the row keeps that.
                return self._aggregate(rows, publication, now)
            self._end_parent(rows, publication, path, outcome, now)
            if outcome not in _SATISFIED_PARENTS:
                self._end_below(rows, publication, path, now)
            return self._aggregate(rows, publication, now)

    @staticmethod
    def _end_parent(
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        path: str,
        outcome: str,
        now: datetime,
    ) -> None:
        owner, name = publication.owner_principal_id, publication.publication_id
        rows.update_parent(owner, name, path, outcome=outcome, settled_at=now)
        subject = f"parent:{path}"
        if outcome == "indeterminate":
            rows.close_reservations(owner, name, "retained", now, subject=subject)
            return
        if outcome == "created":
            made = [ReservationKind.PARENT.value]
            rows.close_reservations(owner, name, "transferred", now, subject=subject, kinds=made)
        rows.close_reservations(owner, name, "released", now, subject=subject)

    def _end_parents(
        self,
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        now: datetime,
        *,
        inside: str = "",
    ) -> None:
        """End every undecided directory. Nothing was made, so its space is free again.

        A directory has no `expired` outcome: the header says why it ended.
        """
        for parent in rows.parents(publication.owner_principal_id, publication.publication_id):
            if parent.path.startswith(inside) and parent.outcome in _OPEN_PARENTS:
                self._end_parent(rows, publication, parent.path, "cancelled", now)

    def _end_below(
        self,
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        path: str,
        now: datetime,
    ) -> None:
        owner, name = publication.owner_principal_id, publication.publication_id
        inside = path + "/"
        self._end_parents(rows, publication, now, inside=inside)
        for item in rows.items(owner, name):
            if item.relative_path.startswith(inside) and item.state in _STARTABLE:
                rows.update_item(
                    owner,
                    name,
                    item.item_id,
                    state="denied",
                    reason="parent_unsatisfied",
                    settled_at=now,
                )

    def link_pending(
        self,
        lease: PublicationLease,
        pending_change_id: str,
        *,
        item_id: str | None = None,
        parent: str | None = None,
    ) -> str:
        """Tie one approval request to its item or directory, before anyone can decide it."""
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, now)
            owner, name = lease.principal_id, lease.publication_id
            if publication.fence is not None:
                raise StalePublicationLease
            if item_id is not None:
                item = self._item_in(rows, lease, item_id, _REQUESTABLE)
                rows.update_item(
                    owner,
                    name,
                    item.item_id,
                    state="pending_approval",
                    pending_change_id=pending_change_id,
                )
            elif parent is not None:
                rows.update_parent(
                    owner, name, parent, outcome="pending", pending_change_id=pending_change_id
                )
            return self._aggregate(rows, publication, now)

    def decline(self, lease: PublicationLease, item_id: str, reason: str) -> str:
        """An approval that was denied or ran out; nothing was attempted."""
        ended = {"approval_denied": "denied", "approval_expired": "expired"}[reason]
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, now, settling=True)
            item = self._item_in(rows, lease, item_id, frozenset({"pending_approval"}))
            rows.update_item(
                lease.principal_id,
                lease.publication_id,
                item.item_id,
                state=ended,
                reason=reason,
                settled_at=now,
            )
            return self._aggregate(rows, publication, now)

    # ---- attempts --------------------------------------------------------------------

    @staticmethod
    def _item_in(
        rows: FilePublicationRepository,
        lease: PublicationLease,
        item_id: str,
        states: frozenset[str],
    ) -> FilePublicationItemRecord:
        """The item, if it is in one of `states`."""
        items = rows.items(lease.principal_id, lease.publication_id)
        item = next((each for each in items if each.item_id == item_id), None)
        if item is None:
            raise _not_found()
        if item.state not in states:
            raise FilesRefusal("item_id", FilesReason.UNSUPPORTED_ENTRY)
        return item

    def _startable(
        self, rows: FilePublicationRepository, lease: PublicationLease, item_id: str
    ) -> FilePublicationItemRecord:
        """The item, if it may be applied now: every directory above it is there."""
        item = self._item_in(rows, lease, item_id, _STARTABLE)
        parents = rows.parents(lease.principal_id, lease.publication_id)
        if not parent_ready(item.parent_path, parents):
            raise FilesRefusal("item_id", FilesReason.UNSUPPORTED_ENTRY)
        return item

    def start_attempt(self, lease: PublicationLease, item_id: str) -> AttemptStart:
        """Journal an attempt before the store is called, or settle its refusal.

        The strategy is judged now, not as it was at begin. Nothing stored says
        a target is qualified, so nothing stored can be stale about it.
        """
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, now)
            owner, name = lease.principal_id, lease.publication_id
            if publication.fence is not None:
                raise StalePublicationLease
            item = self._startable(rows, lease, item_id)
            attempt = FilePublicationAttemptRecord(
                attempt_id=_mint(ATTEMPT_ID_PREFIX),
                publication_id=name,
                item_id=item_id,
                lease_fence=lease.fence,
                replacement_strategy=item.replacement_strategy,
                started_at=now,
            )
            rows.insert_attempt(owner, attempt)
            binding = PublicationBinding(
                name, item_id, attempt.attempt_id, item.replacement_strategy
            )
            try:
                binding.require(replace=item.intent == "replace")
            except StrategyRefusal as refusal:
                self._settle(
                    rows, publication, attempt, item, lease, AttemptOutcome.REFUSED, refusal.code,
                    None, now,
                )  # fmt: skip
                return AttemptStart(None, None, refusal.code)
            rows.update_item(owner, name, item_id, state="applying")
            rows.update(owner, name, state="APPLYING")
        return AttemptStart(attempt.attempt_id, binding)

    def settle_attempt(
        self,
        lease: PublicationLease,
        attempt_id: str,
        outcome: AttemptOutcome,
        *,
        reason: str | None = None,
        observed: ObservedInstall | None = None,
        kept: Sequence[KeptVersion] = (),
    ) -> str:
        """Record what one attempt did, once; answers the publication's state.

        `kept` are the files the store preserved. Their history rows are written
        with the outcome, or neither is.
        """
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, now, settling=True)
            attempt, item = self._open_attempt(rows, lease, attempt_id)
            if attempt.lease_fence != lease.fence and outcome is not AttemptOutcome.INDETERMINATE:
                raise StalePublicationLease  # an inherited attempt is reconciled instead
            self._record_kept(unit_of_work, publication, item, kept, now)
            return self._settle(
                rows, publication, attempt, item, lease, outcome, reason, observed, now
            )

    @staticmethod
    def _record_kept(
        unit_of_work: UnitOfWork,
        publication: FilePublicationRecord,
        item: FilePublicationItemRecord,
        kept: Sequence[KeptVersion],
        now: datetime,
    ) -> None:
        for version in kept:
            unit_of_work.file_workspace.record_version(
                version_id=version.version_id,
                principal_id=publication.owner_principal_id,
                workspace_id=publication.workspace_id,
                path=full_path(publication.destination_root, item.relative_path),
                version=version.version,
                size=version.size,
                sha256=None,
                cause="files.upload.finalize",
                captured_at=now,
            )

    @staticmethod
    def _open_attempt(
        rows: FilePublicationRepository, lease: PublicationLease, attempt_id: str
    ) -> tuple[FilePublicationAttemptRecord, FilePublicationItemRecord]:
        owner, name = lease.principal_id, lease.publication_id
        for attempt in rows.attempts(owner, name):
            if attempt.attempt_id == attempt_id and attempt.outcome is None:
                items = {item.item_id: item for item in rows.items(owner, name)}
                return attempt, items[attempt.item_id]
        raise _not_found()

    def _settle(
        self,
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        attempt: FilePublicationAttemptRecord,
        item: FilePublicationItemRecord,
        lease: PublicationLease,
        outcome: AttemptOutcome,
        reason: str | None,
        observed: ObservedInstall | None,
        now: datetime,
    ) -> str:
        owner, name = lease.principal_id, lease.publication_id
        verified = outcome is AttemptOutcome.VERIFIED
        if verified is (observed is None):
            raise ValueError("a verified attempt, and only one, has an observation")
        if observed is not None and (observed.length, observed.sha256) != (
            item.byte_length,
            item.sha256,
        ):
            raise ValueError("the observed file is not the declared one")
        values: dict[str, object] = {
            "outcome": outcome.value,
            "reason": reason,
            "installed": {
                AttemptOutcome.VERIFIED: True,
                AttemptOutcome.UNVERIFIED: True,
                AttemptOutcome.INDETERMINATE: None,
            }.get(outcome, False),
            "settled_fence": lease.fence,
            "settled_at": now,
        }
        changes: dict[str, object] = {"reason": reason, "settled_at": now}
        if observed is not None:
            values.update(
                observed_version=observed.version,
                observed_length=observed.length,
                observed_sha256=observed.sha256,
                observed_at=observed.observed_at,
            )
            changes.update(
                state="verified",
                installed_version=observed.version,
                observed_at=observed.observed_at,
            )
        elif outcome is AttemptOutcome.UNVERIFIED and reason == ExternalChangeDisplaced.CODE:
            # Installed over another writer's change, which is kept as history
            # (owner decision 2026-12-22): a conflict, and no version is credited.
            changes.update(state="conflict", reason=reason)
        elif outcome is AttemptOutcome.UNVERIFIED:
            reason = UncertainInstall.UNVERIFIED
            changes.update(state="applied_unverified", reason=reason)
        elif outcome is AttemptOutcome.INDETERMINATE:
            changes.update(state="indeterminate", reason=UncertainInstall.INDETERMINATE)
        elif outcome is AttemptOutcome.REFUSED:
            if reason is None:
                raise ValueError("a refusal states its reason")
            changes["state"] = (
                "conflict"
                if reason in _CONFLICTS
                else "denied"
                if reason == "denied"
                else "refused"
            )
        else:
            ended = publication.fence is not None
            changes.update(
                state="cancelled" if ended else "retryable_error",
                settled_at=now if ended else None,
            )
        if not rows.settle_attempt(owner, attempt.attempt_id, **values):
            raise StalePublicationLease  # pragma: no cover - read open under the row lock
        rows.update_item(owner, name, item.item_id, **changes)
        self._settle_space(rows, publication, item, outcome, now)
        return self._aggregate(rows, publication, now)

    @staticmethod
    def _settle_space(
        rows: FilePublicationRepository,
        publication: FilePublicationRecord,
        item: FilePublicationItemRecord,
        outcome: AttemptOutcome,
        now: datetime,
    ) -> None:
        """Hand over what is installed, keep evidence; `sweep` releases the rest when gone."""
        owner, name, subject = (
            publication.owner_principal_id,
            publication.publication_id,
            f"item:{item.item_id}",
        )
        if outcome in (AttemptOutcome.VERIFIED, AttemptOutcome.UNVERIFIED):
            kept = [ReservationKind.INSTALL.value, ReservationKind.PREIMAGE.value]
            rows.close_reservations(owner, name, "transferred", now, subject=subject, kinds=kept)
        if outcome in (AttemptOutcome.UNVERIFIED, AttemptOutcome.INDETERMINATE):
            rows.close_reservations(owner, name, "retained", now, subject=subject)

    def attempts_of(self, principal_id: str, publication_id: str, item_id: str) -> tuple[str, ...]:
        """Every attempt one item has had, settled or not."""
        with self._unit_of_work() as unit_of_work:
            attempts = unit_of_work.file_publications.attempts(principal_id, publication_id)
            return tuple(each.attempt_id for each in attempts if each.item_id == item_id)

    def finished_attempts(self, principal_id: str, attempt_ids: Sequence[str]) -> tuple[str, ...]:
        """Those of these attempts whose outcome is known, so that no copy of theirs is evidence."""
        if not attempt_ids:
            return ()
        with self._unit_of_work() as unit_of_work:
            return unit_of_work.file_publications.finished(principal_id, attempt_ids)

    def unresolved(self, lease: PublicationLease, item_id: str | None = None) -> tuple[str, ...]:
        """Attempts an earlier fence left open; nothing else may be tried for those items."""
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            self._leased(rows, lease, self._clock())
            return tuple(
                attempt.attempt_id
                for attempt in rows.attempts(lease.principal_id, lease.publication_id)
                if attempt.outcome is None
                and attempt.lease_fence < lease.fence
                and item_id in (None, attempt.item_id)
            )

    def reconcile(
        self,
        lease: PublicationLease,
        attempt_id: str,
        left: Callable[[FilePublicationAttemptRecord, FilePublicationItemRecord], InstallOutcome]
        | None = None,
    ) -> str:
        """Settle an inherited attempt from evidence: retry only if it provably did nothing.

        In a direct workspace the staged object is the one that would have been
        installed. If it still has the token it was sealed with, no link, rename
        or mode change ever reached it. Otherwise the names the attempt left say
        what it did (`recover_upload`), and what they do not prove is
        `INDETERMINATE`: equal bytes at the path do not say who wrote them. In an
        approval workspace only the operator can see the target's volume, so it
        reads the evidence itself, as `left`.

        A worker that only lost its lease may still be in the store call. It holds
        the staged object, so this raises `FileWorkspaceBusyError` and changes
        nothing. The files are read between two transactions, never inside one.
        """
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, self._clock())
            attempt, item = self._open_attempt(rows, lease, attempt_id)
        if attempt.lease_fence >= lease.fence:
            raise StalePublicationLease
        if left is None:
            found = self._left_by(self._space_of(publication), publication, attempt, item)
        else:
            found = left(attempt, item)
        found.report(attempt_id)
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, now, settling=True)
            attempt, item = self._open_attempt(rows, lease, attempt_id)
            self._record_kept(unit_of_work, publication, item, found.kept, now)
            return self._settle(
                rows, publication, attempt, item, lease,
                found.outcome, found.reason, found.observed, now,
            )  # fmt: skip

    def _left_by(
        self,
        space: ComposedFileWorkspace,
        publication: FilePublicationRecord,
        attempt: FilePublicationAttemptRecord,
        item: FilePublicationItemRecord,
    ) -> InstallOutcome:
        store = space.staging_store
        if space.write_mode is not WriteMode.DIRECT:
            return InstallOutcome(AttemptOutcome.INDETERMINATE)
        with ExitStack() as stack:
            # A name that is gone: whoever installed it is past every change it makes.
            with suppress(FilesRefusal):
                stack.enter_context(store.exclusive_upload(item.staged_upload_id))
            if (
                item.staged_version is not None
                and self._staged_version(store, item) == item.staged_version
            ):
                return InstallOutcome(AttemptOutcome.RETRYABLE, "unavailable")
            return install_outcome(
                lambda: store.recover_upload(
                    item.staged_upload_id,
                    full_path(publication.destination_root, item.relative_path),
                    sha256=item.sha256,
                    preimage_version_id=attempt_preimage_id(attempt.attempt_id)
                    if item.intent == "replace"
                    else None,
                ),
                item,
                self._clock,
                recovering=True,
            )

    # ---- space ------------------------------------------------------------------------

    def resize(self, lease: PublicationLease, item_id: str, *, replaced_length: int | None) -> None:
        """Hold what an apply needs now; the whole increase is taken, or none is."""
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = self._leased(rows, lease, now)
            items = {
                item.item_id: item for item in rows.items(lease.principal_id, lease.publication_id)
            }
            rows.lock_admission()
            storage = self._storage(self._space_of(publication))
            needs = storage.item(item_id, items[item_id].byte_length, replaced_length)
            held = {
                (each.subject, each.kind): each
                for each in rows.reservations(lease.principal_id, lease.publication_id)
            }
            grown = []
            for need in needs:
                have = held.get((need.subject, need.kind.value))
                size = need.bytes - (0 if have is None else have.reserved_bytes)
                inodes = need.inodes - (0 if have is None else have.reserved_inodes)
                if size > 0 or inodes > 0:
                    grown.append(replace(need, bytes=max(size, 0), inodes=max(inodes, 0)))
            self._fits(rows, grown, storage)
            for need in needs:
                rows.grow_reservation(lease.principal_id, lease.publication_id, need)

    def sweep(self, principal_id: str, *, limit: int = 32) -> dict[str, int]:
        """Expire idle publications, remove settled items' staged bytes, release their space.

        Status snapshots whose cursors are over go as well.

        The bytes go first and the rows after, so a crash between them is
        finished by the next sweep, and a second sweep finds nothing to release.
        An object a ticket's holder still writes to keeps its bytes and its space
        until a sweep after that request ends. So does everything in a workspace
        that cannot answer or is not configured, and it holds up no other: each
        workspace has its own `limit`, each publication is on its own, and one that
        gives nothing back does not count towards the limit.
        """
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            expired = self._expire_idle(rows, principal_id, now, limit=limit)
            rows.drop_snapshots(principal_id, now - timedelta(seconds=CURSOR_TTL_SECONDS))
        released = 0
        for workspace_id, space in self._spaces.items():
            swept, last = 0, None
            while swept < limit:
                with self._unit_of_work() as unit_of_work:
                    rows = unit_of_work.file_publications
                    due = rows.lock_unreleased(principal_id, workspace_id, limit, after=last)
                    for publication in due:
                        given = self._release(rows, space.staging_store, publication, now)
                        released += given
                        swept += given > 0
                if len(due) < limit:
                    break
                last = due[-1]
        return {"expired": expired, "released": released}

    def _release(
        self,
        rows: FilePublicationRepository,
        store: FileWorkspaceStore,
        publication: FilePublicationRecord,
        now: datetime,
    ) -> int:
        """Give back what one publication's settled items still hold; how many reservations."""
        principal_id, name = publication.owner_principal_id, publication.publication_id
        ended, left, released = publication.settled_at is not None, False, 0
        held = {
            each.subject for each in rows.reservations(principal_id, name) if each.state == "held"
        }
        for item in rows.items(principal_id, name):
            subject = f"item:{item.item_id}"
            if subject in held and (ended or item.settled_at is not None):
                try:
                    gone = self._discarded(store, item)
                except FileWorkspaceUnavailableError:
                    _LOG.warning("a sweep left %s: its volume did not answer", name)
                    return released
                if not gone:
                    left = True
                    continue
                released += rows.close_reservations(
                    principal_id, name, "released", now, subject=subject
                )
        if ended and not left:
            released += rows.close_reservations(principal_id, name, "released", now)
        return released

    def close_retained(self, principal_id: str, publication_id: str, item_id: str) -> int:
        """Give back what one item keeps because its outcome was not proved.

        Only on a person's decision, after they looked at what is there: nothing
        calls it by itself. The item keeps its outcome. Answers how many
        reservations it closed. `FileWorkspaceBusyError`, and nothing given back,
        while its staged bytes cannot be removed.
        """
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_publications
            publication = rows.get(principal_id, publication_id, for_update=True)
            items = () if publication is None else rows.items(principal_id, publication_id)
            item = next((each for each in items if each.item_id == item_id), None)
            if publication is None or item is None:
                raise _not_found()
            if item.settled_at is None:
                raise FilesRefusal("item_id", FilesReason.UNSUPPORTED_ENTRY)
            if not self._discarded(self._space_of(publication).staging_store, item):
                raise FileWorkspaceBusyError
            return rows.close_reservations(
                principal_id, publication_id, "released", now, subject=f"item:{item_id}",
                was="retained",
            )  # fmt: skip

    @staticmethod
    def _discarded(store: FileWorkspaceStore, item: FilePublicationItemRecord) -> bool:
        """Whether the staged bytes are gone; false while someone is writing them.

        False too for something else under that name, such as a directory: it is kept
        and stays counted, and holds up nothing else.
        """
        try:
            with store.exclusive_upload(item.staged_upload_id):
                store.discard_upload(item.staged_upload_id)
        except FileWorkspaceBusyError:
            return False
        except FilesRefusal as refusal:
            return refusal.reason is FilesReason.NOT_FOUND
        return True
