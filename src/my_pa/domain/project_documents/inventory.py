"""Presence states, item version rules and the deterministic generation diff (PDI-PLAT-05).

**Identity.** A source item is `(drive_id, item_id)` within one Principal's
project: the same bare item id on two drives is two items, always. A version is
the exact opaque eTag, compared for equality only; it is not a revision number
and has no order.

**Presence** (`Presence`) is per item and never inferred from absence alone:

* `current` -- live in the active INDEX generation;
* `not_observed` -- absent from (or not live in) the active generation after
  having been current. Never a deletion;
* `deleted_confirmed` -- only from an explicit valid tombstone naming the exact
  `(drive_id, item_id)` (`Tombstone`); the legacy change files are not one;
* `out_of_scope`, `access_revoked` -- explicit policy states set by an operator
  action. They are sticky: an item that reappears in a generation stays withheld;
* `unknown` -- observed but not live (a non-`LIVE` match status);
* `etag_conflict` -- a file whose same eTag was already observed with a
  different size (or source hash): quarantined, excluded from current evidence.
  Files only: a folder's size is the sum of its children and moves while its
  eTag holds (real producer generations show such folders), so a folder size
  change is not version evidence.

**The diff** (`diff_generations`) compares two immutable admitted generations per
stable `(drive_id, item_id)`: `added`, `etag_changed`, `path_moved` (tracked
independently of the version, so a move with a new eTag is both),
`not_observed`, `etag_conflict` and, only for a tombstoned item that is gone,
`deleted_confirmed`. Without a baseline it answers `baseline_only` and no event.
Only live items take part: a folder or non-live row is not current evidence.

**Legacy change events** (`map_change_event`) carry an item id and no drive id;
they stay `unmapped`. An event is never guessed onto a drive.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = [
    "STICKY_PRESENCE",
    "Change",
    "ChangeKind",
    "GenerationDiff",
    "ItemKey",
    "ItemVersion",
    "Presence",
    "Tombstone",
    "diff_generations",
    "is_etag_conflict",
    "map_change_event",
    "next_presence",
]

type ItemKey = tuple[str, str]


class Presence(StrEnum):
    CURRENT = "current"
    NOT_OBSERVED = "not_observed"
    DELETED_CONFIRMED = "deleted_confirmed"
    OUT_OF_SCOPE = "out_of_scope"
    ACCESS_REVOKED = "access_revoked"
    UNKNOWN = "unknown"
    ETAG_CONFLICT = "etag_conflict"


#: Explicit withholding states no observation overrides.
STICKY_PRESENCE: Final = frozenset({Presence.OUT_OF_SCOPE, Presence.ACCESS_REVOKED})


@dataclass(frozen=True, slots=True)
class Tombstone:
    """An explicit, validated deletion of exactly one scoped source item."""

    drive_id: str
    item_id: str


def is_etag_conflict(
    item_kind: str, etag: str, size: str, earlier: Iterable[tuple[str, str]]
) -> bool:
    """A file's same nonblank eTag seen before with a different size: a conflict."""
    return (
        item_kind == "file"
        and bool(etag)
        and any(seen == etag and seen_size != size for seen, seen_size in earlier)
    )


def next_presence(
    previous: Presence | None,
    *,
    observed: bool,
    live: bool,
    conflict: bool,
    tombstoned: bool = False,
) -> Presence | None:
    """An item's presence after an INDEX generation becomes active.

    `None` keeps an item that was never observed in an active generation absent.
    """
    if previous in STICKY_PRESENCE:
        return previous
    if observed:
        if conflict:
            return Presence.ETAG_CONFLICT
        return Presence.CURRENT if live else Presence.UNKNOWN
    if previous is None:
        return None
    if tombstoned:
        return Presence.DELETED_CONFIRMED
    if previous is Presence.DELETED_CONFIRMED:
        return previous
    return Presence.NOT_OBSERVED


@dataclass(frozen=True, slots=True)
class ItemVersion:
    """What one generation says of one item (only the fields the diff compares)."""

    side: str
    item_kind: str
    live: bool
    source_etag: str
    size_bytes: str
    tree_path: str


class ChangeKind(StrEnum):
    ADDED = "added"
    ETAG_CHANGED = "etag_changed"
    PATH_MOVED = "path_moved"
    NOT_OBSERVED = "not_observed"
    ETAG_CONFLICT = "etag_conflict"
    DELETED_CONFIRMED = "deleted_confirmed"


@dataclass(frozen=True, slots=True)
class Change:
    kind: ChangeKind
    drive_id: str
    item_id: str
    side: str
    item_kind: str
    before_etag: str | None
    after_etag: str | None


@dataclass(frozen=True, slots=True)
class GenerationDiff:
    baseline_only: bool
    changes: tuple[Change, ...]

    def counts(self, *, item_kind: str | None = None) -> dict[str, dict[str, int]]:
        """`side -> change kind -> count`, optionally for one item kind."""
        counts: dict[str, dict[str, int]] = {}
        for change in self.changes:
            if item_kind is not None and change.item_kind != item_kind:
                continue
            side = counts.setdefault(change.side, {})
            side[change.kind.value] = side.get(change.kind.value, 0) + 1
        return counts


def diff_generations(
    baseline: Mapping[ItemKey, ItemVersion] | None,
    target: Mapping[ItemKey, ItemVersion],
    *,
    tombstones: Iterable[Tombstone] = (),
) -> GenerationDiff:
    """The deterministic diff of two admitted generations (module docstring)."""
    if baseline is None:
        return GenerationDiff(baseline_only=True, changes=())
    gone = {(stone.drive_id, stone.item_id) for stone in tombstones}
    before = {key: item for key, item in baseline.items() if item.live}
    after = {key: item for key, item in target.items() if item.live}
    changes: list[Change] = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        drive_id, item_id = key
        if old is None and new is not None:
            changes.append(
                Change(
                    ChangeKind.ADDED,
                    drive_id,
                    item_id,
                    new.side,
                    new.item_kind,
                    None,
                    new.source_etag,
                )
            )
            continue
        if new is None and old is not None:
            kind = ChangeKind.DELETED_CONFIRMED if key in gone else ChangeKind.NOT_OBSERVED
            changes.append(
                Change(kind, drive_id, item_id, old.side, old.item_kind, old.source_etag, None)
            )
            continue
        if old is None or new is None:  # unreachable: both-absent keys are never visited
            continue
        if old.source_etag != new.source_etag:
            changes.append(
                Change(
                    ChangeKind.ETAG_CHANGED,
                    drive_id,
                    item_id,
                    new.side,
                    new.item_kind,
                    old.source_etag,
                    new.source_etag,
                )
            )
        elif new.item_kind == "file" and new.source_etag and old.size_bytes != new.size_bytes:
            changes.append(
                Change(
                    ChangeKind.ETAG_CONFLICT,
                    drive_id,
                    item_id,
                    new.side,
                    new.item_kind,
                    old.source_etag,
                    new.source_etag,
                )
            )
        if old.tree_path != new.tree_path:
            changes.append(
                Change(
                    ChangeKind.PATH_MOVED,
                    drive_id,
                    item_id,
                    new.side,
                    new.item_kind,
                    old.source_etag,
                    new.source_etag,
                )
            )
    return GenerationDiff(baseline_only=False, changes=tuple(changes))


def map_change_event(event: Mapping[str, object], drives: frozenset[str]) -> ItemKey | None:
    """The scoped item a change event names, or `None` (unmapped) when it names no drive.

    Legacy v2 events carry `id` and no `drive_id`: every one is unmapped. Even a
    mapped event is an observation, not a tombstone.
    """
    drive = event.get("drive_id")
    item = event.get("id")
    if isinstance(drive, str) and drive in drives and isinstance(item, str) and item:
        return (drive, item)
    return None
