"""WP-ELR-2b: standup member and vendor-name checks against the entity directory.

Pure domain tests (`domain.search.entity_name_checks`). Every name is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

import pytest

from my_pa.domain.search.entity_links import DirectoryEntry, KeyKind
from my_pa.domain.search.entity_name_checks import (
    MAX_NAME_CHECKS,
    MAX_SCAN_TOKENS,
    EntityRef,
    NameCheck,
    NameCheckDirectory,
    edit_distance,
)

NOW: Final = datetime(2026, 12, 10, tzinfo=UTC)
JO: Final = "ent_jo"
SAM: Final = "ent_sam"
QUILL: Final = "ent_quill"
HOLLOW: Final = "ent_hollow"
OWNER: Final = "ent_owner"
BIG: Final = "ent_big"


def _name(entity: str, kind: str, value: str, *, display: bool = False) -> DirectoryEntry:
    return DirectoryEntry(entity, kind, "active", KeyKind.NAME, value, is_display_name=display)


def _alias(entity: str, kind: str, value: str) -> DirectoryEntry:
    return DirectoryEntry(entity, kind, "active", KeyKind.ALIAS, value)


def _entries() -> list[DirectoryEntry]:
    return [
        _name(JO, "person", "Jo Sampleton", display=True),
        _name(SAM, "person", "Samuel Example", display=True),
        _alias(SAM, "person", "Sam Example"),
        _name(QUILL, "organization", "Quillworks", display=True),
        _name(HOLLOW, "organization", "Hollow Creek Paving", display=True),
        _name(OWNER, "person", "Pat Ownerly", display=True),
        _name(BIG, "organization", "Bigfirmco", display=True),
    ]


def _directory(exclude: frozenset[str] = frozenset({OWNER, BIG})) -> NameCheckDirectory:
    return NameCheckDirectory.build(_entries(), NOW, exclude)


def _near(checks: tuple[NameCheck, ...]) -> list[tuple[str, str | None]]:
    return [
        (c.text, c.suggestion.entity_id if c.suggestion else None)
        for c in checks
        if c.kind == "name_near_match"
    ]


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("quillworks", "quillworks", 0),
        ("quilworks", "quillworks", 1),  # dropped letter
        ("qiullworks", "quillworks", 1),  # transposed letters
        ("quilwroks", "quillworks", 2),
        ("abc", "xyz", 2),  # bounded: bound + 1
    ],
)
def test_edit_distance_is_bounded_optimal_string_alignment(
    left: str, right: str, expected: int
) -> None:
    assert edit_distance(left, right, 1) == min(expected, 2)


def test_member_entity_resolves_exactly_by_name_or_alias() -> None:
    directory = _directory()
    assert directory.member_entity("Sam  example") == EntityRef(SAM, "Samuel Example")
    assert directory.member_entity("Jo Sampleton") == EntityRef(JO, "Jo Sampleton")
    # Excluded from mentions, still a member.
    assert directory.member_entity("Pat Ownerly") == EntityRef(OWNER, "Pat Ownerly")
    assert directory.member_entity("Jo") is None  # one word never matches
    assert directory.member_entity("Quillworks Two") is None
    assert directory.member_entity(None) is None
    assert directory.checks("Jo Sampleton", "Order the trailer") == ()


def test_an_ambiguous_member_resolves_to_nothing() -> None:
    entries = [*_entries(), _alias("ent_twin", "person", "Sam Example")]
    directory = NameCheckDirectory.build(entries, NOW)
    assert directory.member_entity("Sam Example") is None
    (check,) = directory.checks("Sam Example")
    assert check.kind == "member_unresolved"
    assert check.suggestion is None


def test_a_misspelled_member_is_unresolved_with_a_suggestion() -> None:
    (check,) = _directory().checks("Jo Smapleton")
    assert check == NameCheck("member_unresolved", "Jo Smapleton", EntityRef(JO, "Jo Sampleton"))
    (far,) = _directory().checks("Totally Unknown")
    assert far.payload() == {
        "kind": "member_unresolved",
        "text": "Totally Unknown",
        "suggestion": None,
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Call Quilworks about the bid", [("Quilworks", QUILL)]),  # dropped letter
        ("Qiullworks to confirm", [("Qiullworks", QUILL)]),  # transposition
        ("Meet Hollow Crek Paving onsite", [("Hollow Crek Paving", HOLLOW)]),
        ("Hollow Creak Pavng sent the quote", [("Hollow Creak Pavng", HOLLOW)]),  # 2 for >= 9
        ("Ask Jo Sampelton for the plan", [("Jo Sampelton", JO)]),
        ("Ask Sam Exmaple for the plan", [("Sam Exmaple", SAM)]),
    ],
)
def test_near_matches_are_flagged_with_their_entity(
    text: str, expected: list[tuple[str, str]]
) -> None:
    assert _near(_directory().checks(None, text)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Call Quillworks about the bid",  # exact: no hint
        "Sam Example and Jo Sampleton agreed",  # exact names
        "quilworks in lower case",  # not capitalised
        "Jo, Sampelton",  # crosses a clause barrier
        "Ask Jo about it",  # a first name alone
        "Bigfirmko called",  # crowded / excluded organization
        "Pat Ownerley approved",  # mention-excluded owner
        "Puillworks",  # another first letter
        "Quilxyzrks",  # distance 3
    ],
)
def test_false_positive_guards(text: str) -> None:
    assert _near(_directory().checks(None, text)) == []


def test_a_short_organization_or_one_token_person_never_near_matches() -> None:
    entries = [
        _name("ent_short", "organization", "Acmeco", display=True),
        _name("ent_tiny", "organization", "Zeta", display=True),
    ]
    directory = NameCheckDirectory.build(entries, NOW)
    assert _near(directory.checks(None, "Acmeko and Zeda")) == [("Acmeko", "ent_short")]


def test_a_correct_spelling_of_another_entity_is_not_near() -> None:
    entries = [*_entries(), _name("ent_quillwork", "organization", "Quillwork", display=True)]
    directory = NameCheckDirectory.build(entries, NOW)
    assert _near(directory.checks(None, "Quillwork sent it")) == []


def test_a_tie_between_two_entities_suggests_nothing() -> None:
    entries = [
        _name("ent_a", "organization", "Marblehouse", display=True),
        _name("ent_b", "organization", "Marblehorse", display=True),
    ]
    directory = NameCheckDirectory.build(entries, NOW)
    assert _near(directory.checks(None, "Marblehoose called")) == []
    # The nearer one wins when the distances differ.
    assert _near(directory.checks(None, "Marblehouze called")) == [("Marblehouze", "ent_a")]


def test_checks_are_bounded_distinct_and_member_first() -> None:
    text = "Quilworks, Quilworks, Qiullworks, Hollow Crek Paving, Jo Sampelton"
    checks = _directory().checks("Jo Smapleton", text)
    assert len(checks) == MAX_NAME_CHECKS
    assert [c.kind for c in checks] == ["member_unresolved", "name_near_match", "name_near_match"]
    assert [c.text for c in checks[1:]] == ["Quilworks", "Qiullworks"]


def test_every_field_is_read_and_long_text_is_cut() -> None:
    checks = _directory().checks(None, "Plain title", None, "Blocked by Quilworks")
    assert _near(checks) == [("Quilworks", QUILL)]
    late = " ".join(["Word"] * MAX_SCAN_TOKENS) + " Quilworks"
    assert _near(_directory().checks(None, late)) == []


def test_an_inactive_entity_is_never_suggested() -> None:
    entries = [
        DirectoryEntry(QUILL, "organization", "inactive", KeyKind.NAME, "Quillworks"),
    ]
    directory = NameCheckDirectory.build(entries, NOW)
    assert directory.checks(None, "Quilworks") == ()
