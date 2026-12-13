"""As-known-at selection for one project-report snapshot (ADR-025 decision 7).

Given a snapshot's stored history and a cutoff instant, answer what the system
knew about that snapshot at the cutoff:

* **availability** comes from the snapshot's first-seen time: a snapshot first
  seen after the cutoff was not known. An unknown first-seen time is
  **censored** (`first_seen_unknown`), never guessed;
* the **binding revision** in force is the last member of the source's
  revision chain whose `recorded_at` is at or before the cutoff. None in force
  is `no_binding_at_cutoff`; a `retired` one is `binding_retired_at_cutoff`
  (the revocation); one naming another Project is
  `not_bound_to_project_at_cutoff`;
* the **derivation** is the last member of the snapshot's derivation chain
  (the `supersedes_derivation_id` order) whose `derived_at` is at or before
  the cutoff. None is `no_derivation_at_cutoff`.

Both chains are rebuilt from their `supersedes` links and checked: one first
member, each member superseded at most once, every link inside the chain, and
time non-decreasing along it. Anything else is `history_inconsistent`, so a
malformed history fails closed rather than being read in timestamp order.

"At or before" is inclusive: a member stamped exactly at the cutoff is known.
The cutoff must be timezone-aware. Pure: no IO, no clock, no `float`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.common.time import ensure_utc
from my_pa.domain.project_reports.model import BindingState, DerivationState

__all__ = [
    "AsKnown",
    "AsKnownAvailable",
    "AsKnownUnavailable",
    "BindingRevisionFact",
    "DerivationFact",
    "SnapshotHistory",
    "UnavailableReason",
    "as_known_at",
    "chain_member_at",
]


class UnavailableReason(StrEnum):
    FIRST_SEEN_UNKNOWN = "first_seen_unknown"
    NOT_YET_SEEN = "not_yet_seen"
    HISTORY_INCONSISTENT = "history_inconsistent"
    NO_BINDING_AT_CUTOFF = "no_binding_at_cutoff"
    BINDING_RETIRED_AT_CUTOFF = "binding_retired_at_cutoff"
    NOT_BOUND_TO_PROJECT_AT_CUTOFF = "not_bound_to_project_at_cutoff"
    NO_DERIVATION_AT_CUTOFF = "no_derivation_at_cutoff"


@dataclass(frozen=True, slots=True)
class DerivationFact:
    derivation_id: str
    supersedes_derivation_id: str | None
    derived_at: datetime
    binding_revision_id: str
    project_id: str
    state: DerivationState


@dataclass(frozen=True, slots=True)
class BindingRevisionFact:
    binding_revision_id: str
    supersedes_revision_id: str | None
    recorded_at: datetime
    project_id: str
    state: BindingState


@dataclass(frozen=True, slots=True)
class SnapshotHistory:
    """One snapshot's stored history: what the adapter reads, nothing current."""

    snapshot_id: str
    ingest_source_id: str
    #: The lifecycle's first-seen time; `None` when it cannot be established.
    first_seen_at: datetime | None
    #: Every derivation of the snapshot, superseded ones included, any order.
    derivations: tuple[DerivationFact, ...]
    #: Every binding revision of the snapshot's source, any order.
    binding_revisions: tuple[BindingRevisionFact, ...]


@dataclass(frozen=True, slots=True)
class AsKnownAvailable:
    snapshot_id: str
    ingest_source_id: str
    first_seen_at: datetime
    derivation_id: str
    derivation_state: DerivationState
    derived_at: datetime
    #: The revision the derivation was written under.
    derivation_binding_revision_id: str
    #: The revision in force at the cutoff (may be newer than the derivation's).
    binding_revision_id: str
    binding_recorded_at: datetime


@dataclass(frozen=True, slots=True)
class AsKnownUnavailable:
    snapshot_id: str
    ingest_source_id: str
    reason: UnavailableReason


AsKnown = AsKnownAvailable | AsKnownUnavailable

_ROOT: Final = object()


def _chain[T](
    members: Iterable[T],
    *,
    key: Callable[[T], str],
    parent: Callable[[T], str | None],
    at: Callable[[T], datetime],
) -> tuple[T, ...] | None:
    """The members in chain order, or `None` when they do not form one linear chain."""
    by_id: dict[str, T] = {}
    successor: dict[object, T] = {}
    for member in members:
        if key(member) in by_id:
            return None
        by_id[key(member)] = member
        link: object = parent(member)
        link = _ROOT if link is None else link
        if link in successor:
            return None  # two first members, or one member superseded twice
        successor[link] = member
    ordered: list[T] = []
    cursor: object = _ROOT
    while cursor in successor:
        member = successor[cursor]
        if ordered and at(member) < at(ordered[-1]):
            return None  # time runs backwards along the chain
        ordered.append(member)
        cursor = key(member)
    if len(ordered) != len(by_id):
        return None  # a member hangs off a link outside the chain
    return tuple(ordered)


def chain_member_at[T](
    ordered: Sequence[T], cutoff: datetime, at: Callable[[T], datetime]
) -> T | None:
    """The last member of an ordered chain stamped at or before `cutoff`."""
    known: T | None = None
    for member in ordered:
        if at(member) > cutoff:
            break
        known = member
    return known


def as_known_at(history: SnapshotHistory, cutoff: datetime, *, project_id: str) -> AsKnown:
    """What was known about `history`'s snapshot, for `project_id`, at `cutoff`."""
    instant = ensure_utc(cutoff)

    def unavailable(reason: UnavailableReason) -> AsKnownUnavailable:
        return AsKnownUnavailable(history.snapshot_id, history.ingest_source_id, reason)

    if history.first_seen_at is None:
        return unavailable(UnavailableReason.FIRST_SEEN_UNKNOWN)
    if ensure_utc(history.first_seen_at) > instant:
        return unavailable(UnavailableReason.NOT_YET_SEEN)
    revisions = _chain(
        history.binding_revisions,
        key=lambda r: r.binding_revision_id,
        parent=lambda r: r.supersedes_revision_id,
        at=lambda r: r.recorded_at,
    )
    derivations = _chain(
        history.derivations,
        key=lambda d: d.derivation_id,
        parent=lambda d: d.supersedes_derivation_id,
        at=lambda d: d.derived_at,
    )
    if revisions is None or derivations is None:
        return unavailable(UnavailableReason.HISTORY_INCONSISTENT)
    revision = chain_member_at(revisions, instant, lambda r: r.recorded_at)
    if revision is None:
        return unavailable(UnavailableReason.NO_BINDING_AT_CUTOFF)
    if revision.state is BindingState.RETIRED:
        return unavailable(UnavailableReason.BINDING_RETIRED_AT_CUTOFF)
    if revision.project_id != project_id:
        return unavailable(UnavailableReason.NOT_BOUND_TO_PROJECT_AT_CUTOFF)
    derivation = chain_member_at(derivations, instant, lambda d: d.derived_at)
    if derivation is None:
        return unavailable(UnavailableReason.NO_DERIVATION_AT_CUTOFF)
    if derivation.project_id != project_id:
        return unavailable(UnavailableReason.NOT_BOUND_TO_PROJECT_AT_CUTOFF)
    return AsKnownAvailable(
        snapshot_id=history.snapshot_id,
        ingest_source_id=history.ingest_source_id,
        first_seen_at=history.first_seen_at,
        derivation_id=derivation.derivation_id,
        derivation_state=derivation.state,
        derived_at=derivation.derived_at,
        derivation_binding_revision_id=derivation.binding_revision_id,
        binding_revision_id=revision.binding_revision_id,
        binding_recorded_at=revision.recorded_at,
    )
