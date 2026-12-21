"""The publication ledger's pure rules: limits, stage answers and storage accounting (BWFP WP2).

Nothing here reads a clock, a row or a disk; the service passes those in. The
wire contract is `tests/contract/files_publication/`; the feature is not
registered, so nothing outside the tests reaches this module.

**Storage is counted per pool, not per path.** Two workspaces, or a workspace
and its state directory, can sit on one disk under different device numbers
(btrfs shares, APFS volumes), and counting them apart would admit the same free
space twice. So an area belongs to the one shared pool unless the operator's
configuration names another, and a configuration with more than one pool has to
say which volume each pool is alone on (`StoragePools.check`). Held space whose
place no longer matches the configuration counts against every pool (`charged`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from my_pa.domain.files.publication import MAX_GENERATIONS

__all__ = [
    "ATTEMPT_ID_PREFIX",
    "PUBLICATION_ID_PREFIX",
    "SHARED_POOL",
    "TERMINAL_STATES",
    "Area",
    "AttemptOutcome",
    "Hold",
    "Need",
    "PoolBudget",
    "PublicationLimits",
    "ReservationKind",
    "StageDecision",
    "StageSubject",
    "StorageObservation",
    "StoragePools",
    "StorageTopologyError",
    "charged",
    "decide_stage",
    "fenced_stage",
    "issuance_fingerprint",
    "item_needs",
    "parent_needs",
    "places",
    "pool_shortfall",
]

PUBLICATION_ID_PREFIX: Final = "fwpub"
ATTEMPT_ID_PREFIX: Final = "fwatt"
SHARED_POOL: Final = "shared"
TERMINAL_STATES: Final = frozenset({"VERIFIED", "PARTIAL", "FAILED", "CANCELLED", "EXPIRED"})


@dataclass(frozen=True, slots=True)
class PublicationLimits:
    """Proposed starting limits (R01, R02.6); configuration inputs, not measurements.

    `admitting` is off by default: a composition that does not decide otherwise
    admits nothing. Replays, settlement and cleanup go on while it is off.
    """

    admitting: bool = False
    live_per_client: int = 2
    live_global: int = 8
    decisions_per_client: int = 512
    decisions_global: int = 2048
    idle_expiry_seconds: int = 24 * 3600
    lease_seconds: int = 60


# --- stage: what one ticket or text request is answered (R03 F03) ------------------------


@dataclass(frozen=True, slots=True)
class StageSubject:
    """One item as the ledger holds it, with its publication's state."""

    publication_state: str
    fence: str | None
    item_state: str
    prior_stage: str | None
    generation: int
    offset: int
    ticket_expires_at: int


@dataclass(frozen=True, slots=True)
class StageDecision:
    """An answer; `record` says the issuance and the item change with it."""

    disposition: str
    facts: Mapping[str, object] = field(default_factory=dict)
    record: bool = False


def issuance_fingerprint(entry: Mapping[str, object]) -> str:
    """The digest that says whether a repeated issuance id asks for the same thing.

    A text goes in as its own digest, so the ledger never holds a body.
    """
    command = dict(entry)
    text = command.get("text")
    if isinstance(text, str):
        command["text"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    encoded = json.dumps(command, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def fenced_stage(subject: StageSubject) -> StageDecision | None:
    """The publication's own state, which answers before anything about the item."""
    if subject.publication_state == "OPEN":
        return None
    if subject.publication_state in {"CANCELLED", "EXPIRED"}:
        return StageDecision(subject.publication_state, {"prior_stage": subject.prior_stage})
    disposition = "SEALED" if subject.fence is None else "CANCEL_REQUESTED"
    return StageDecision(disposition, {"item_state": subject.item_state})


def decide_stage(
    subject: StageSubject,
    *,
    known: tuple[str, int] | None,
    fingerprint: str,
    expected_generation: int,
    text_matches: bool | None,
    now: int,
) -> StageDecision:
    """Answer one item of a stage request, in the contract's precedence.

    `known` is what this issuance id already got: its fingerprint and generation.
    `text_matches` is `None` for a ticket request.
    """
    fenced = fenced_stage(subject)
    if fenced is not None:
        return fenced
    if known is not None and known[0] != fingerprint:
        return StageDecision("INTENT_CONFLICT")
    if subject.item_state == "staged":
        return StageDecision("INTENT_CONFLICT" if text_matches is False else "STAGED")
    live = {"generation": subject.generation, "offset": subject.offset}
    if known is not None:
        if known[1] != subject.generation:
            return StageDecision("SUPERSEDED", {"issued_generation": known[1], **live})
        if now >= subject.ticket_expires_at:
            return StageDecision("TICKET_EXPIRED", live)
        return StageDecision("ALREADY_ISSUED", live)
    if expected_generation != subject.generation:
        return StageDecision("GENERATION_CONFLICT", live)
    if text_matches is not None:
        return (
            StageDecision("STAGED", record=True)
            if text_matches
            else StageDecision("DIGEST_MISMATCH")
        )
    if subject.generation >= MAX_GENERATIONS:
        return StageDecision("ROTATION_LIMIT", live)
    return StageDecision(
        "ISSUED", {"generation": subject.generation + 1, "offset": subject.offset}, record=True
    )


# --- attempts --------------------------------------------------------------------------


class AttemptOutcome(StrEnum):
    """How one apply attempt settled; each says what is known about the target."""

    #: Installed, observed at the path, and equal to the declaration.
    VERIFIED = "verified"
    #: Installed; the observation was lost, so no version is known.
    UNVERIFIED = "unverified"
    #: Definitively not installed, and it never will be under this intent.
    REFUSED = "refused"
    #: Definitively not installed; the same intent may be tried again.
    RETRYABLE = "retryable"
    #: What the name holds cannot be attributed. Never retried.
    INDETERMINATE = "indeterminate"


# --- storage accounting (R02 clause 6) ------------------------------------------------------


class Area(StrEnum):
    """Which mount bytes land on: the workspace, or an approval workspace's state."""

    TARGET = "target"
    STATE = "state"


class ReservationKind(StrEnum):
    STAGE = "stage"
    INSTALL = "install"
    PREIMAGE = "preimage"
    PARENT = "parent"
    PENDING = "pending"


@dataclass(frozen=True, slots=True)
class StorageObservation:
    """One mounted root's filesystem, read now. `free_inodes` is `None` where it has no limit."""

    device: int
    block_size: int
    #: The whole filesystem's size. APFS volumes and btrfs shares on one disk
    #: have a device number each and this in common.
    total_bytes: int
    free_bytes: int
    free_inodes: int | None

    def allocated(self, length: int) -> int:
        """Whole blocks for `length` bytes, and one more for the entry's metadata."""
        return (-(-length // self.block_size) + 1) * self.block_size


@dataclass(frozen=True, slots=True)
class PoolBudget:
    """What publications may hold in one pool, and what they must leave for the rest."""

    bytes: int
    inodes: int
    headroom_bytes: int
    headroom_inodes: int


class StorageTopologyError(ValueError):
    """The configured pools are not shown to be separate storage; nothing is admitted."""


@dataclass(frozen=True, slots=True)
class StoragePools:
    """The operator's budgets, and which areas are not on the shared pool.

    `volumes` is needed only for more than one pool: the total size of the
    volume the operator checked each pool to be alone on.
    """

    budgets: Mapping[str, PoolBudget]
    areas: Mapping[tuple[str, Area], str] = field(default_factory=dict)
    volumes: Mapping[str, int] = field(default_factory=dict)

    def pool(self, workspace_id: str, area: Area) -> str:
        return self.areas.get((workspace_id, area), SHARED_POOL)

    def split(self, areas: Iterable[tuple[str, Area]]) -> bool:
        """Whether these areas, with every one configured, use more than one pool."""
        return len({self.pool(*area) for area in (*areas, *self.areas)}) > 1

    def check(self, observed: Mapping[tuple[str, Area], StorageObservation]) -> None:
        """Refuse split pools unless `observed`, every area there is, bears them out.

        One device in two pools is one budget spent twice. Two devices prove
        nothing, so each area must be on the very volume its pool names, and two
        pools whose volumes have one size are taken for one disk. Two thin
        volumes or disk images over one disk can still pass if an operator
        vouches for them; no filesystem reports that.
        """
        if not self.split(observed):
            return
        if not self.areas.keys() <= observed.keys():
            raise StorageTopologyError("a configured storage area was not observed")
        pools: dict[int, str] = {}
        for area, seen in observed.items():
            pool = self.pool(*area)
            if pools.setdefault(seen.device, pool) != pool:
                raise StorageTopologyError("one device is configured in two storage pools")
            if self.volumes.get(pool) != seen.total_bytes:
                raise StorageTopologyError("a storage pool is not on the volume it names")
        sizes = [self.volumes[pool] for pool in set(pools.values())]
        if len(set(sizes)) != len(sizes):
            raise StorageTopologyError("two storage pools may share one volume")


@dataclass(frozen=True, slots=True)
class Need:
    """One reservation: at most one per subject and kind."""

    subject: str
    kind: ReservationKind
    pool_id: str
    bytes: int
    inodes: int = 1


def item_needs(
    item_id: str,
    length: int,
    *,
    replaced_length: int | None,
    approval: bool,
    pools: tuple[str, str],
    storage: tuple[StorageObservation, StorageObservation],
) -> tuple[Need, ...]:
    """What one file may hold at once; `pools` and `storage` are `(target, state)`.

    The staged bytes and the installed copy are counted apart even in a direct
    workspace, where the install is a link: no sharing is assumed. The old
    content counts at its own size, which can be far above the new one's.
    """
    subject, (target, state) = f"item:{item_id}", storage
    staged_on, stage = (pools[1], state) if approval else (pools[0], target)
    needs = [
        Need(subject, ReservationKind.STAGE, staged_on, stage.allocated(length)),
        Need(subject, ReservationKind.INSTALL, pools[0], target.allocated(length)),
    ]
    if replaced_length is not None:
        kept = target.allocated(replaced_length)
        needs.append(Need(subject, ReservationKind.PREIMAGE, pools[0], kept))
    if approval:
        needs.append(Need(subject, ReservationKind.PENDING, pools[1], state.allocated(0)))
    return tuple(needs)


def parent_needs(
    path: str,
    *,
    approval: bool,
    pools: tuple[str, str],
    storage: tuple[StorageObservation, StorageObservation],
) -> tuple[Need, ...]:
    subject = f"parent:{path}"
    needs = [Need(subject, ReservationKind.PARENT, pools[0], storage[0].allocated(0))]
    if approval:
        needs.append(Need(subject, ReservationKind.PENDING, pools[1], storage[1].allocated(0)))
    return tuple(needs)


@dataclass(frozen=True, slots=True)
class Hold:
    """Open reservations of one workspace and kind, as they were charged."""

    workspace_id: str
    kind: str
    pool_id: str
    bytes: int
    inodes: int


def places(
    workspace_id: str, *, approval: bool, pools: tuple[str, str]
) -> dict[tuple[str, str], str]:
    """The pool each kind of reservation is charged to now, by workspace and kind."""
    on_state = {ReservationKind.STAGE, ReservationKind.PENDING} if approval else set()
    return {(workspace_id, kind.value): pools[kind in on_state] for kind in ReservationKind}


def charged(
    holds: Iterable[Hold], placed: Mapping[tuple[str, str], str]
) -> dict[str, tuple[int, int]]:
    """What is held in each pool under the current configuration.

    A hold counts in its pool while that is still where its workspace and kind
    are placed. After a remap, a mode change or a workspace this service does not
    know, its bytes are somewhere but not known to be elsewhere, so it counts in
    every pool until it ends. Its row keeps the pool it was charged to.
    """
    totals = dict.fromkeys(placed.values(), (0, 0))
    for hold in holds:
        home = placed.get((hold.workspace_id, hold.kind))
        for pool_id in (home,) if home == hold.pool_id else tuple(totals):
            size, inodes = totals[pool_id]
            totals[pool_id] = (size + hold.bytes, inodes + hold.inodes)
    return totals


def pool_shortfall(
    needs: Iterable[Need],
    *,
    held: Mapping[str, tuple[int, int]],
    budgets: Mapping[str, PoolBudget],
    observed: Mapping[str, Sequence[StorageObservation]],
) -> str | None:
    """The first pool that cannot take `needs`, or `None`; every pool is asked together.

    `held` is what unsettled publications already hold, in bytes and inodes. It
    is taken off the free space too, although some of it is on disk by now: that
    can refuse early, never late. A pool without a budget or an observation has
    no room.
    """
    wanted: dict[str, tuple[int, int]] = {}
    for need in needs:
        size, inodes = wanted.get(need.pool_id, (0, 0))
        wanted[need.pool_id] = (size + need.bytes, inodes + need.inodes)
    for pool_id, (size, inodes) in sorted(wanted.items()):
        budget, seen = budgets.get(pool_id), observed.get(pool_id)
        if budget is None or not seen:
            return pool_id
        held_bytes, held_inodes = held.get(pool_id, (0, 0))
        size, inodes = size + held_bytes, inodes + held_inodes
        if size > budget.bytes or inodes > budget.inodes:
            return pool_id
        for area in seen:
            if size + budget.headroom_bytes > area.free_bytes:
                return pool_id
            if area.free_inodes is not None and inodes + budget.headroom_inodes > area.free_inodes:
                return pool_id
    return None
