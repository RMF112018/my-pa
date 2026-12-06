"""WP-SUS-1: what changed in the standup tracking list between two exports.

Pure: two item collections in, one item-keyed answer out. Items are matched by
`item_key` only. Text is compared after collapsing whitespace runs, so a
re-export that only re-wraps a cell is no change; case is kept, so a change of
case alone is a change (the simplest rule, and a person did edit the cell).

Per item the change kinds are:

* `added` (only in the later export) and `removed` (only in the earlier one);
* `closed` (the status became `closed`), `reopened` (it was `closed` and is not
  any more -- including `closed` -> `pending_completion_review`, which the list
  uses when a closure is sent back for review), else `status_changed` for any
  other status move;
* `update_changed`, `blocker_changed`, `project_changed`, `title_changed`,
  `member_changed` and `due_changed` for the field of that name.

An added or removed item carries only that kind. The answer holds keys, kinds
and the two statuses, never cell text; `counts` has one entry per kind and
`unchanged`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.meeting.standup_list import StandupItem, StandupStatus

__all__ = [
    "ChangeKind",
    "ItemChange",
    "SnapshotDiff",
    "diff_items",
]


class ChangeKind(StrEnum):
    """One way an item changed between two exports (closed)."""

    ADDED = "added"
    REMOVED = "removed"
    CLOSED = "closed"
    REOPENED = "reopened"
    STATUS_CHANGED = "status_changed"
    UPDATE_CHANGED = "update_changed"
    BLOCKER_CHANGED = "blocker_changed"
    PROJECT_CHANGED = "project_changed"
    TITLE_CHANGED = "title_changed"
    MEMBER_CHANGED = "member_changed"
    DUE_CHANGED = "due_changed"


@dataclass(frozen=True, slots=True)
class ItemChange:
    """One changed item: its key, how it changed and its status on each side."""

    item_key: str
    kinds: frozenset[ChangeKind]
    status_before: StandupStatus | None
    status_after: StandupStatus | None


@dataclass(frozen=True, slots=True)
class SnapshotDiff:
    """Every changed item, by key, and a count per change kind and of the unchanged."""

    changes: tuple[ItemChange, ...]
    unchanged: int

    @property
    def counts(self) -> Mapping[str, int]:
        found = {kind.value: 0 for kind in ChangeKind}
        for change in self.changes:
            for kind in change.kinds:
                found[kind.value] += 1
        found["unchanged"] = self.unchanged
        return MappingProxyType(found)

    def keys_of(self, kind: ChangeKind) -> tuple[str, ...]:
        """The keys of the items that changed in `kind`, sorted."""
        return tuple(change.item_key for change in self.changes if kind in change.kinds)


_SPACES: Final = re.compile(r"\s+")


def _norm(value: str | None) -> str:
    return _SPACES.sub(" ", value or "").strip()


def _field_kinds(before: StandupItem, after: StandupItem) -> set[ChangeKind]:
    kinds: set[ChangeKind] = set()
    if before.status is not after.status:
        if after.status is StandupStatus.CLOSED:
            kinds.add(ChangeKind.CLOSED)
        elif before.status is StandupStatus.CLOSED:
            kinds.add(ChangeKind.REOPENED)
        else:
            kinds.add(ChangeKind.STATUS_CHANGED)
    elif after.status is StandupStatus.OTHER and _norm(before.status_label) != _norm(
        after.status_label
    ):
        kinds.add(ChangeKind.STATUS_CHANGED)
    pairs = (
        (ChangeKind.UPDATE_CHANGED, before.latest_update, after.latest_update),
        (ChangeKind.BLOCKER_CHANGED, before.blocker, after.blocker),
        (ChangeKind.PROJECT_CHANGED, before.project_label, after.project_label),
        (ChangeKind.TITLE_CHANGED, before.title, after.title),
        (ChangeKind.MEMBER_CHANGED, before.team_member, after.team_member),
    )
    kinds.update(kind for kind, old, new in pairs if _norm(old) != _norm(new))
    if before.due_date != after.due_date:
        kinds.add(ChangeKind.DUE_CHANGED)
    return kinds


def diff_items(before: Iterable[StandupItem], after: Iterable[StandupItem]) -> SnapshotDiff:
    """The item-keyed changes from `before` to `after` (module docstring)."""
    old = {item.item_key: item for item in before}
    new = {item.item_key: item for item in after}
    changes: list[ItemChange] = []
    unchanged = 0
    for key in sorted(old.keys() | new.keys()):
        earlier, later = old.get(key), new.get(key)
        if later is not None and earlier is None:
            changes.append(ItemChange(key, frozenset({ChangeKind.ADDED}), None, later.status))
            continue
        if earlier is not None and later is None:
            changes.append(ItemChange(key, frozenset({ChangeKind.REMOVED}), earlier.status, None))
            continue
        if earlier is None or later is None:  # pragma: no cover - the key is on one side
            continue
        kinds = _field_kinds(earlier, later)
        if kinds:
            changes.append(ItemChange(key, frozenset(kinds), earlier.status, later.status))
        else:
            unchanged += 1
    return SnapshotDiff(changes=tuple(changes), unchanged=unchanged)
