"""WP-PDI-1: presence, eTag conflicts, the generation diff and change events (PDI-PLAT-05).

Version and current (platform spec section 13), without a database. Every item
here is SYNTHETIC.
"""

from __future__ import annotations

from typing import Final

import pytest

from my_pa.domain.project_documents.inventory import (
    ChangeKind,
    ItemVersion,
    Presence,
    Tombstone,
    diff_generations,
    is_etag_conflict,
    map_change_event,
    next_presence,
)

TEAM: Final = "b!synthetic-team-drive"
SHARED: Final = "b!synthetic-shared-drive"


def _file(etag: str, path: str, *, size: str = "10", live: bool = True) -> ItemVersion:
    return ItemVersion("Team", "file", live, etag, size, path)


@pytest.mark.parametrize(
    ("previous", "observed", "live", "conflict", "tombstoned", "expected"),
    [
        (None, True, True, False, False, Presence.CURRENT),
        (None, False, False, False, False, None),
        (Presence.CURRENT, False, False, False, False, Presence.NOT_OBSERVED),
        (Presence.CURRENT, False, False, False, True, Presence.DELETED_CONFIRMED),
        (Presence.NOT_OBSERVED, True, True, False, False, Presence.CURRENT),
        (Presence.CURRENT, True, False, False, False, Presence.UNKNOWN),
        (Presence.CURRENT, True, True, True, False, Presence.ETAG_CONFLICT),
        (Presence.DELETED_CONFIRMED, False, False, False, False, Presence.DELETED_CONFIRMED),
        (Presence.OUT_OF_SCOPE, True, True, False, False, Presence.OUT_OF_SCOPE),
        (Presence.ACCESS_REVOKED, False, False, False, False, Presence.ACCESS_REVOKED),
    ],
)
def test_presence_moves_and_absence_is_never_a_deletion_without_a_tombstone(
    previous: Presence | None,
    observed: bool,
    live: bool,
    conflict: bool,
    tombstoned: bool,
    expected: Presence | None,
) -> None:
    assert (
        next_presence(
            previous, observed=observed, live=live, conflict=conflict, tombstoned=tombstoned
        )
        is expected
    )


def test_an_etag_conflict_is_a_file_with_the_same_etag_and_another_size() -> None:
    earlier = [("e-1", "10")]
    assert is_etag_conflict("file", "e-1", "11", earlier)
    assert not is_etag_conflict("file", "e-1", "10", earlier)
    assert not is_etag_conflict("file", "e-2", "11", earlier)
    assert not is_etag_conflict("folder", "e-1", "11", earlier)  # folder sizes aggregate
    assert not is_etag_conflict("file", "", "11", [("", "10")])


def test_a_first_generation_is_baseline_only() -> None:
    diff = diff_generations(None, {(TEAM, "T-1"): _file("e-1", "A")})
    assert diff.baseline_only
    assert diff.changes == ()


def test_the_diff_separates_version_changes_path_moves_and_absences() -> None:
    before = {
        (TEAM, "T-1"): _file("e-1", "A"),
        (TEAM, "T-2"): _file("e-2", "B"),
        (TEAM, "T-3"): _file("e-3", "C"),
        (TEAM, "T-4"): _file("e-4", "D"),
        (TEAM, "T-5"): _file("e-5", "E"),
        (TEAM, "T-6"): _file("e-6", "F", live=False),
    }
    after = {
        (TEAM, "T-1"): _file("e-1b", "A"),  # version only
        (TEAM, "T-2"): _file("e-2", "B2"),  # path only
        (TEAM, "T-3"): _file("e-3b", "C2"),  # both, independently
        (TEAM, "T-5"): _file("e-5", "E", size="99"),  # same eTag, other size
        (TEAM, "T-7"): _file("e-7", "G"),
        (TEAM, "T-6"): _file("e-6", "F"),  # non-live before: added now
    }  # T-4 absent
    diff = diff_generations(before, after, tombstones=[Tombstone(TEAM, "T-9")])
    kinds = sorted((change.item_id, change.kind) for change in diff.changes)
    assert kinds == [
        ("T-1", ChangeKind.ETAG_CHANGED),
        ("T-2", ChangeKind.PATH_MOVED),
        ("T-3", ChangeKind.ETAG_CHANGED),
        ("T-3", ChangeKind.PATH_MOVED),
        ("T-4", ChangeKind.NOT_OBSERVED),
        ("T-5", ChangeKind.ETAG_CONFLICT),
        ("T-6", ChangeKind.ADDED),
        ("T-7", ChangeKind.ADDED),
    ]
    assert diff == diff_generations(dict(reversed(before.items())), after)  # deterministic
    assert diff.counts(item_kind="file") == {
        "Team": {
            "etag_changed": 2,
            "path_moved": 2,
            "not_observed": 1,
            "etag_conflict": 1,
            "added": 2,
        }
    }


def test_only_a_tombstone_makes_an_absence_a_deletion() -> None:
    before = {(TEAM, "T-1"): _file("e-1", "A")}
    diff = diff_generations(before, {}, tombstones=[Tombstone(TEAM, "T-1")])
    assert [change.kind for change in diff.changes] == [ChangeKind.DELETED_CONFIRMED]


def test_the_same_bare_id_on_two_drives_is_two_items() -> None:
    before = {(TEAM, "X"): _file("e-1", "A"), (SHARED, "X"): _file("e-1", "A")}
    after = {(TEAM, "X"): _file("e-2", "A")}
    kinds = sorted(
        (change.drive_id, change.kind) for change in diff_generations(before, after).changes
    )
    assert kinds == [(SHARED, ChangeKind.NOT_OBSERVED), (TEAM, ChangeKind.ETAG_CHANGED)]


def test_a_folder_size_change_under_one_etag_is_no_conflict() -> None:
    before = {(TEAM, "F"): ItemVersion("Team", "folder", True, "e-f", "100", "Dir")}
    after = {(TEAM, "F"): ItemVersion("Team", "folder", True, "e-f", "200", "Dir")}
    assert diff_generations(before, after).changes == ()


def test_legacy_change_events_stay_unmapped() -> None:
    drives = frozenset({TEAM})
    assert map_change_event({"id": "T-1", "name": "x", "change": "modified"}, drives) is None
    assert map_change_event({"id": "T-1", "drive_id": "b!other"}, drives) is None
    assert map_change_event({"id": "", "drive_id": TEAM}, drives) is None
    assert map_change_event({"id": "T-1", "drive_id": TEAM}, drives) == (TEAM, "T-1")
