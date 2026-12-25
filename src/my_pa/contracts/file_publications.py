"""The publication ledger's port and records (BWFP WP2; served by no capability).

Every method runs inside the caller's transaction and is scoped by the
Principal it names; another Principal's row answers as an absent one. The two
admission totals (`live_counts`, `held`) are the exception: they add up every
Principal's use of one disk and return numbers only.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from my_pa.domain.files.publication_ledger import Need

__all__ = [
    "FilePublicationAttemptRecord",
    "FilePublicationItemRecord",
    "FilePublicationParentRecord",
    "FilePublicationRecord",
    "FilePublicationRepository",
    "FilePublicationReservationRecord",
]


@dataclass(frozen=True, slots=True)
class FilePublicationRecord:
    publication_id: str
    owner_principal_id: str
    client_ref: str
    workspace_id: str
    destination_root: str
    request_key: str
    schema_version: int
    manifest_sha256: str
    files: int
    total_bytes: int
    created_at: datetime
    touched_at: datetime
    state: str = "OPEN"
    fence: str | None = None
    revision: int = 1
    settled_at: datetime | None = None
    lease_owner: str | None = None
    lease_fence: int = 0
    lease_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FilePublicationParentRecord:
    path: str
    parent_path: str | None
    outcome: str = "waiting_parent"
    pending_change_id: str | None = None
    settled_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FilePublicationItemRecord:
    item_id: str
    relative_path: str
    parent_path: str | None
    byte_length: int
    sha256: str
    intent: str
    expected_version: str | None
    replacement_strategy: str
    staged_upload_id: str
    state: str = "declared"
    reason: str | None = None
    prior_stage: str | None = None
    generation: int = 0
    ticket_expires_at: datetime | None = None
    received_bytes: int = 0
    staged_version: str | None = None
    pending_change_id: str | None = None
    installed_version: str | None = None
    observed_at: datetime | None = None
    settled_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FilePublicationAttemptRecord:
    attempt_id: str
    publication_id: str
    item_id: str
    lease_fence: int
    replacement_strategy: str
    started_at: datetime
    outcome: str | None = None
    reason: str | None = None
    installed: bool | None = None
    observed_version: str | None = None
    observed_length: int | None = None
    observed_sha256: str | None = None
    observed_at: datetime | None = None
    settled_fence: int | None = None
    settled_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FilePublicationReservationRecord:
    subject: str
    kind: str
    pool_id: str
    reserved_bytes: int
    reserved_inodes: int
    state: str
    closed_at: datetime | None


@dataclass(frozen=True, slots=True)
class FilePublicationSnapshotRecord:
    """What a first status page saw, for the pages after it; the paths are in the rows."""

    snapshot_id: str
    publication_id: str
    taken_at: datetime
    seen: Mapping[str, Any]
    #: The observer the answer is for; `None`: its creator.
    observer_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ObservedScope:
    """One creator's publications under one folder; the empty folder is all of them."""

    workspace_id: str
    creator_ref: str
    root: str

    def covers(self, workspace_id: str, creator_ref: str, destination_root: str) -> bool:
        return (workspace_id, creator_ref) == (self.workspace_id, self.creator_ref) and (
            not self.root
            or destination_root == self.root
            or destination_root.startswith(f"{self.root}/")
        )


class FilePublicationRepository(ABC):
    """The ten `file_publication*` tables, inside one transaction."""

    # ---- status pages ---------------------------------------------------------------

    @abstractmethod
    def one_moment(self) -> None:
        """Read everything from here as it is now, and write nothing: first in its transaction."""

    @abstractmethod
    def drop_snapshots(self, principal_id: str, before: datetime) -> None:
        """Drop every reader's from `before`: their cursors are over."""

    @abstractmethod
    def keep_snapshot(
        self,
        principal_id: str,
        snapshot: FilePublicationSnapshotRecord,
        *,
        before: datetime,
        most: int,
    ) -> None:
        """Keep it; drop this reader's from `before` and all but the newest `most`."""

    @abstractmethod
    def snapshot(
        self, principal_id: str, publication_id: str, snapshot_id: str
    ) -> FilePublicationSnapshotRecord | None:
        """One that is still kept."""

    # ---- observers ------------------------------------------------------------------

    @abstractmethod
    def observers(self, principal_id: str, publication_id: str) -> tuple[str, ...]:
        """The clients made observers when it began."""

    @abstractmethod
    def observed(
        self,
        principal_id: str,
        observer_ref: str,
        scopes: Sequence[ObservedScope],
        *,
        settled_since: datetime,
        before: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[FilePublicationRecord, ...]:
        """Its publications within `scopes`, newest first, from after `before`."""

    # ---- admission ------------------------------------------------------------------

    @abstractmethod
    def lock_admission(self) -> None:
        """Make this transaction the only one admitting or growing until it ends."""

    @abstractmethod
    def live_counts(self, principal_id: str, client_ref: str, workspace_id: str) -> tuple[int, int]:
        """Unsettled publications of this client in this workspace, and of everyone."""

    @abstractmethod
    def held(self) -> tuple[int, int]:
        """Bytes and inodes of every open reservation: everyone's, in every workspace."""

    @abstractmethod
    def pending_decisions(self, principal_id: str, client_ref: str) -> tuple[int, int]:
        """Decisions reserved by this client, and by everyone."""

    @abstractmethod
    def insert(
        self,
        publication: FilePublicationRecord,
        *,
        parents: Sequence[FilePublicationParentRecord],
        items: Sequence[FilePublicationItemRecord],
        needs: Sequence[Need],
        observers: Sequence[str] = (),
    ) -> None:
        """The whole admission: header, parents (shallowest first), items, reservations,
        and the clients that may watch it."""

    # ---- reads ----------------------------------------------------------------------

    @abstractmethod
    def get(
        self, principal_id: str, publication_id: str, *, for_update: bool = False
    ) -> FilePublicationRecord | None: ...

    @abstractmethod
    def by_key(
        self, principal_id: str, client_ref: str, workspace_id: str, request_key: str
    ) -> FilePublicationRecord | None: ...

    @abstractmethod
    def items(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationItemRecord, ...]:
        """In `item_id` byte order."""

    @abstractmethod
    def parents(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationParentRecord, ...]:
        """In path byte order."""

    @abstractmethod
    def attempts(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationAttemptRecord, ...]:
        """Oldest first."""

    @abstractmethod
    def reservations(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationReservationRecord, ...]: ...

    @abstractmethod
    def issuance(
        self, principal_id: str, publication_id: str, item_id: str, issuance_id: str
    ) -> tuple[str, int] | None:
        """What this id already got for this item: its fingerprint and generation."""

    @abstractmethod
    def origin(
        self,
        principal_id: str,
        *,
        staged_upload_id: str | None = None,
        pending_change_id: str | None = None,
    ) -> tuple[str, str] | None:
        """The publication and item a staged upload or change belongs to; `None`: standalone."""

    @abstractmethod
    def undelivered(self, principal_id: str, topic: str) -> tuple[str, ...]:
        """Publications whose outbox row of this topic no worker has taken."""

    # ---- guarded writes, under the publication's row lock -------------------------------

    @abstractmethod
    def update(self, principal_id: str, publication_id: str, **values: object) -> None:
        """Change the header and add one to its revision."""

    @abstractmethod
    def update_item(
        self, principal_id: str, publication_id: str, item_id: str, **values: object
    ) -> None: ...

    @abstractmethod
    def update_parent(
        self, principal_id: str, publication_id: str, path: str, **values: object
    ) -> None: ...

    @abstractmethod
    def record_issuance(
        self,
        principal_id: str,
        publication_id: str,
        item_id: str,
        issuance_id: str,
        *,
        fingerprint: str,
        supplied_generation: int,
        issued_generation: int,
        disposition: str,
        now: datetime,
    ) -> None: ...

    @abstractmethod
    def insert_attempt(self, principal_id: str, attempt: FilePublicationAttemptRecord) -> None: ...

    @abstractmethod
    def finished(self, principal_id: str, attempt_ids: Sequence[str]) -> tuple[str, ...]:
        """Those of these attempts that were settled, other than as `indeterminate`."""

    @abstractmethod
    def settle_attempt(self, principal_id: str, attempt_id: str, **values: object) -> bool:
        """Settle an open attempt; `False` when it was settled already."""

    @abstractmethod
    def write_outbox(
        self, principal_id: str, publication_id: str, topic: str, now: datetime
    ) -> None: ...

    @abstractmethod
    def deliver_outbox(
        self, principal_id: str, publication_id: str, topic: str, now: datetime
    ) -> bool:
        """Mark one row taken; `False` when it was taken already."""

    @abstractmethod
    def close_reservations(
        self,
        principal_id: str,
        publication_id: str,
        state: str,
        now: datetime,
        *,
        subject: str | None = None,
        kinds: Sequence[str] = (),
        was: str = "held",
    ) -> int:
        """Move matching `held` reservations to `state`, once each; how many moved."""

    @abstractmethod
    def grow_reservation(self, principal_id: str, publication_id: str, need: Need) -> None:
        """Raise a held reservation to `need`, or add it."""

    # ---- workers --------------------------------------------------------------------

    @abstractmethod
    def lock_claimable(
        self, principal_id: str, now: datetime, workspaces: Sequence[str] | None = None
    ) -> FilePublicationRecord | None:
        """Lock the oldest sealed publication, or one whose lease ran out; skip locked ones.

        `workspaces` limits it to those a worker can apply; `None` takes any.
        """

    @abstractmethod
    def unsettled(self, principal_id: str, workspace_id: str) -> tuple[str, ...]:
        """One workspace's sealed publications that have not settled, oldest first."""

    @abstractmethod
    def lock_idle(
        self, principal_id: str, before: datetime, limit: int
    ) -> tuple[FilePublicationRecord, ...]:
        """Lock open publications untouched since `before`; skip locked ones."""

    @abstractmethod
    def lock_unreleased(
        self,
        principal_id: str,
        workspace_id: str,
        limit: int,
        *,
        after: FilePublicationRecord | None = None,
    ) -> tuple[FilePublicationRecord, ...]:
        """Lock one workspace's publications with held space of settled work; skip locked ones.

        Oldest first; `after` continues behind the last one of an earlier answer.
        """
