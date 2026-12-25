"""The publication ledger's pure rules: limits, stage answers and storage accounting (BWFP WP2).

Nothing here reads a clock, a row or a disk; the service passes those in. The
wire contract is `tests/contract/files_publication/`; the feature is not
registered, so nothing outside the tests reaches this module.

**All publication storage is one budget.** Workspaces and their state directories
can sit on one allocator under different paths, device numbers, sizes and free
figures (btrfs shares, APFS or thin volumes), and nothing this service can read,
or an operator can type in, proves that two do not. So everything held anywhere
is one total, and it has to fit every budget and every area's free space
(`fits`). Truly separate disks are under-used; one disk is never spent twice.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from my_pa.domain.files.publication import MAX_GENERATIONS, ROW_STATES

__all__ = [
    "ATTEMPT_ID_PREFIX",
    "LIBERAL_BUDGET",
    "PUBLICATION_ID_PREFIX",
    "PUBLICATION_ROW_STATES",
    "TERMINAL_STATES",
    "AttemptOutcome",
    "Need",
    "PoolBudget",
    "PublicationLimits",
    "ReservationKind",
    "StageDecision",
    "StageSubject",
    "StorageObservation",
    "attempt_id_of_upload",
    "decide_stage",
    "fenced_stage",
    "fits",
    "issuance_fingerprint",
    "item_needs",
    "parent_needs",
]

PUBLICATION_ID_PREFIX: Final = "fwpub"
ATTEMPT_ID_PREFIX: Final = "fwatt"
#: What one status row, a file or a folder, can say.
PUBLICATION_ROW_STATES: Final = ROW_STATES
TERMINAL_STATES: Final = frozenset({"VERIFIED", "PARTIAL", "FAILED", "CANCELLED", "EXPIRED"})


def attempt_id_of_upload(upload_id: str) -> str:
    """The attempt whose copy would have this staging id; it may never have existed."""
    return f"{ATTEMPT_ID_PREFIX}_{upload_id.rpartition('_')[2]}"


@dataclass(frozen=True, slots=True)
class PublicationLimits:
    """Activation limits: extremely liberal by owner decision (2026-12-22, dependency 21).

    They are ceilings against runaway use, not pacing: free space is still
    enforced on every admission (`fits`). `admitting` is off by default: a
    composition that does not decide otherwise admits nothing. Replays,
    settlement and cleanup go on while it is off. `lease_seconds` is a
    correctness interval (how long a worker's claim fences others), not a limit.
    """

    admitting: bool = False
    live_per_client: int = 1024
    live_global: int = 8192
    decisions_per_client: int = 1_000_000
    decisions_global: int = 8_000_000
    streams_per_batch: int = 32  # per process, as every byte-route cap is
    idle_expiry_seconds: int = 24 * 3600  # the contract's own (tr-idle-expiry), kept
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


_TICKET_ID: Final = re.compile(r"\A(.+)g([0-9]{2})\Z")


def publication_ticket_id(staged_upload_id: str, generation: int) -> str:
    """The transfer id of one generation's ticket: the item's staging id, then `g` and it.

    No staged object ever has this name, so a single-file operation given it
    finds no bytes to publish. A plain upload id is hexadecimal and has no `g`.
    """
    if not 1 <= generation <= MAX_GENERATIONS:
        raise ValueError("not a ticket generation")
    return f"{staged_upload_id}g{generation:02d}"


def parse_publication_ticket_id(transfer_id: str) -> tuple[str, int] | None:
    """The staging id and generation a publication ticket's id names, or `None`."""
    found = _TICKET_ID.match(transfer_id)
    return None if found is None else (found[1], int(found[2]))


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


class ReservationKind(StrEnum):
    STAGE = "stage"
    INSTALL = "install"
    PREIMAGE = "preimage"
    PARENT = "parent"
    PENDING = "pending"


@dataclass(frozen=True, slots=True)
class StorageObservation:
    """One mounted root's filesystem, read now. `free_inodes` is `None` where it has no limit.

    It says how much is free, not on what: a device number or a size here would
    only invite counting two areas apart.
    """

    block_size: int
    free_bytes: int
    free_inodes: int | None

    def allocated(self, length: int) -> int:
        """Whole blocks for `length` bytes, and one more for the entry's metadata."""
        return (-(-length // self.block_size) + 1) * self.block_size


@dataclass(frozen=True, slots=True)
class PoolBudget:
    """What publications may hold in all, and what they must leave free for the rest."""

    bytes: int
    inodes: int
    headroom_bytes: int
    headroom_inodes: int


#: Owner decision 2026-12-22 (dependency 21): one shared pool with no publication
#: cap of its own, bounded only by the volume's free space less a small headroom.
LIBERAL_BUDGET: Final = PoolBudget(
    bytes=2**62, inodes=2**62, headroom_bytes=1024**3, headroom_inodes=1024
)


@dataclass(frozen=True, slots=True)
class Need:
    """One reservation: at most one per subject and kind."""

    subject: str
    kind: ReservationKind
    bytes: int
    inodes: int = 1


def item_needs(
    item_id: str,
    length: int,
    *,
    replaced_length: int | None,
    approval: bool,
    storage: tuple[StorageObservation, StorageObservation],
) -> tuple[Need, ...]:
    """What one file may hold at once; `storage` is `(target, state)`.

    The staged bytes and the installed copy are counted apart even in a direct
    workspace, where the install is a link: no sharing is assumed. The old
    content counts at its own size, which can be far above the new one's.
    """
    subject, (target, state) = f"item:{item_id}", storage
    stage = state if approval else target
    needs = [
        Need(subject, ReservationKind.STAGE, stage.allocated(length)),
        Need(subject, ReservationKind.INSTALL, target.allocated(length)),
    ]
    if replaced_length is not None:
        needs.append(Need(subject, ReservationKind.PREIMAGE, target.allocated(replaced_length)))
    if approval:
        needs.append(Need(subject, ReservationKind.PENDING, state.allocated(0)))
    return tuple(needs)


def parent_needs(
    path: str, *, approval: bool, storage: tuple[StorageObservation, StorageObservation]
) -> tuple[Need, ...]:
    subject = f"parent:{path}"
    needs = [Need(subject, ReservationKind.PARENT, storage[0].allocated(0))]
    if approval:
        needs.append(Need(subject, ReservationKind.PENDING, storage[1].allocated(0)))
    return tuple(needs)


def fits(
    needs: Iterable[Need],
    *,
    held: tuple[int, int],
    budgets: Sequence[PoolBudget],
    observed: Sequence[StorageObservation],
) -> bool:
    """Whether `needs` and all that is `held`, in bytes and inodes, fit everything at once.

    `held` is what every unsettled publication holds, wherever it is. It is taken
    off each area's free space too, although some of it is on disk by now: that
    can refuse early, never late. Several budgets do not add up; each binds the
    whole. Without a budget or an observation there is no room.
    """
    wanted = list(needs)
    if not wanted:
        return True
    size = held[0] + sum(need.bytes for need in wanted)
    inodes = held[1] + sum(need.inodes for need in wanted)
    if not budgets or not observed:
        return False
    return all(
        size <= budget.bytes
        and inodes <= budget.inodes
        and size + budget.headroom_bytes <= area.free_bytes
        and (area.free_inodes is None or inodes + budget.headroom_inodes <= area.free_inodes)
        for budget in budgets
        for area in observed
    )
