"""WP-ELR-2b: deterministic name checks for standup items against the entity directory.

Pure and standard-library only: no table, no model, no clock. Given the entity
directory (`entity_links.EntityDirectory`, built once per standup pack read) and
one standup item, it answers

* `member_entity`: the one active person the item's team member names exactly,
  by the entity link layer's member rule (`LinkCollector.person_name`): the
  member's `name_key` equals a person's display, canonical or typed name or alias,
  at least `MIN_NAME_TOKENS` words, exactly one holder. Ambiguous or none: `None`.
  Mention exclusions do not apply here (the owner is a team member too);
* `name_checks`: at most `MAX_NAME_CHECKS` hints, in this order:

  - `member_ambiguous`: the member is exactly the name or alias of two or more
    active persons; `suggestion` is always `None` (no near match is tried: a
    near-miss third person would be a worse guess than either holder);
  - `member_unresolved`: the member names no active person exactly; its
    `suggestion` is the one person whose key is a near match of the member
    (below), else `None`.

  A member that is a placeholder (`MEMBER_PLACEHOLDERS`: `TBD`, `Unassigned`,
  `Team`, ...) or a single word (`Avery`: the member rule never resolves a first
  name alone) is treated as not written: `member_entity` is `None` and no member
  hint is given, since the list's own convention, not a misspelling, explains it;
  - `name_near_match`: a word sequence of the item's title, latest update or
    blocker that is a near match of exactly one entity's name or alias,
    left to right, never overlapping, one hint per distinct sequence.

**A near match** of a key (a person's or organization's name, typed name or alias
as written, tokenised as the mention rule tokenises it,
`entity_mentions.phrase_key`) is a sequence of text tokens with the same number of
tokens, never crossing a clause barrier (`entity_mentions.text_tokens`), that

* is within optimal-string-alignment edit distance 1 of the key (a dropped,
  added, changed or transposed letter), 2 when the key has 9 or more
  characters, compared case-folded, and is not the key itself;
* starts with the key's first letter, and every token starts with an upper-case
  letter (names are written capitalised; lower-case prose is never flagged);
* for a person key: has at least `MIN_PERSON_TOKENS` tokens; for an
  organization key of one token: at least `MIN_ORG_SINGLE_TOKEN_CHARS`
  characters;
* is not itself exactly any active entity's name or alias (a correct spelling of
  another entity is never "near" this one), and does not overlap a sequence that
  is;
* reaches no key of a mention-excluded entity (`MY_PA_ENTITY_LINKS_MENTION_EXCLUDE`)
  or of a crowded organization: the mention rule's own exclusions, applied by
  building the directory with them (`EntityDirectory.build(..., mention_exclude)`).

When the closest keys within the bound belong to two or more entities, the sequence
is ambiguous and gets no hint. Only the first `MAX_SCAN_TOKENS` tokens of each
field are read, so one long update cannot make a read slow.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final

from my_pa.domain.search.entity_links import (
    MIN_NAME_TOKENS,
    DirectoryEntry,
    EntityDirectory,
    KeyKind,
    name_key,
)
from my_pa.domain.search.entity_mentions import (
    MAX_KEY_TOKENS,
    MIN_ORG_SINGLE_TOKEN_CHARS,
    MIN_PERSON_TOKENS,
    Token,
    phrase_key,
    text_tokens,
)

__all__ = [
    "MAX_NAME_CHECKS",
    "MAX_SCAN_TOKENS",
    "MEMBER_AMBIGUOUS",
    "MEMBER_PLACEHOLDERS",
    "MEMBER_UNRESOLVED",
    "NAME_NEAR_MATCH",
    "EntityRef",
    "NameCheck",
    "NameCheckDirectory",
    "edit_distance",
]

#: The most hints one item carries.
MAX_NAME_CHECKS: Final = 3
#: The most tokens of one field that are read.
MAX_SCAN_TOKENS: Final = 400
#: A key at least this long admits edit distance 2; shorter ones 1.
LONG_KEY_CHARS: Final = 9
#: The most characters of a hint's `text`.
MAX_TEXT_CHARS: Final = 120

MEMBER_UNRESOLVED: Final = "member_unresolved"
MEMBER_AMBIGUOUS: Final = "member_ambiguous"
#: Team member values that name no one (compared as `name_key`).
MEMBER_PLACEHOLDERS: Final = frozenset(
    {"", "tbd", "tba", "n/a", "na", "none", "unknown", "unassigned", "team", "all", "everyone"}
)
NAME_NEAR_MATCH: Final = "name_near_match"

_PERSON: Final = "person"
#: Farther than any bound.
_FAR: Final = 99
_ORGANIZATION: Final = "organization"


@dataclass(frozen=True, slots=True)
class EntityRef:
    """An entity as a hint names it."""

    entity_id: str
    display_name: str

    def payload(self) -> dict[str, str]:
        return {"entity_id": self.entity_id, "display_name": self.display_name}


@dataclass(frozen=True, slots=True)
class NameCheck:
    """One hint: its kind, the text it is about, and the entity it suggests."""

    kind: str
    text: str
    suggestion: EntityRef | None

    def payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "text": self.text,
            "suggestion": self.suggestion.payload() if self.suggestion is not None else None,
        }


def edit_distance(left: str, right: str, bound: int) -> int:
    """The optimal-string-alignment distance of `left` and `right` (insert, delete,
    substitute, transpose two adjacent characters), or `bound + 1` once it exceeds
    `bound`."""
    if abs(len(left) - len(right)) > bound:
        return bound + 1
    previous2: list[int] = []
    previous = list(range(len(right) + 1))
    for i in range(1, len(left) + 1):
        current = [i] + [0] * len(right)
        for j in range(1, len(right) + 1):
            cost = 0 if left[i - 1] == right[j - 1] else 1
            value = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and left[i - 1] == right[j - 2] and left[i - 2] == right[j - 1]:
                value = min(value, previous2[j - 2] + 1)
            current[j] = value
        if min(current) > bound:
            return bound + 1
        previous2, previous = previous, current
    return min(previous[-1], bound + 1)


def _bound(key: str) -> int:
    return 2 if len(key) >= LONG_KEY_CHARS else 1


#: A candidate key: its text, its eligible holders.
type _Candidate = tuple[str, frozenset[str]]


@dataclass(frozen=True, slots=True)
class NameCheckDirectory:
    """The directory one pack read checks names against (module docstring)."""

    directory: EntityDirectory
    display_names: Mapping[str, str]
    #: Every active entity's name and alias keys (`phrase_key`), exclusions included.
    exact: frozenset[str]
    #: Near-match candidates by `(tokens, first character)`.
    candidates: Mapping[tuple[int, str], tuple[_Candidate, ...]]
    #: Person keys (`name_key`) for the member suggestion, by `(tokens, first character)`.
    persons: Mapping[tuple[int, str], tuple[_Candidate, ...]]

    @classmethod
    def build(
        cls,
        entries: Iterable[DirectoryEntry],
        now: datetime,
        mention_exclude: frozenset[str] = frozenset(),
    ) -> NameCheckDirectory:
        rows = tuple(entries)
        directory = EntityDirectory.build(rows, now, mention_exclude)
        active = directory.entity_types
        display: dict[str, str] = {}
        exact: set[str] = set()
        for row in rows:
            if row.key_kind is KeyKind.EMAIL or row.entity_id not in active:
                continue
            if row.is_display_name:
                display.setdefault(row.entity_id, row.value)
        for key in directory.names:
            exact.add(phrase_key(key))
        exact.update(directory.mentions.keys)
        candidates: dict[tuple[int, str], list[_Candidate]] = {}
        index = directory.mentions
        for key, held in index.keys.items():
            width = len(key.split())
            if width > MAX_KEY_TOKENS:
                continue
            eligible = frozenset(
                entity for entity in held if _eligible(index.entity_types.get(entity), key, width)
            )
            if eligible:
                candidates.setdefault((width, key[0]), []).append((key, eligible))
        persons: dict[tuple[int, str], list[_Candidate]] = {}
        for key, named in directory.names.items():
            width = len(key.split())
            people = frozenset(e for e in named if active.get(e) == _PERSON)
            if people and width >= MIN_NAME_TOKENS:
                persons.setdefault((width, key[0]), []).append((key, people))
        return cls(
            directory=directory,
            display_names=MappingProxyType(display),
            exact=frozenset(exact),
            candidates=MappingProxyType({k: tuple(sorted(v)) for k, v in candidates.items()}),
            persons=MappingProxyType({k: tuple(sorted(v)) for k, v in persons.items()}),
        )

    def _ref(self, entity_id: str) -> EntityRef:
        return EntityRef(entity_id, self.display_names.get(entity_id, ""))

    def _member_holders(self, member: str | None) -> list[str] | None:
        """The active persons `member` names exactly, or `None` when it is not
        written for this rule (a placeholder or a single word)."""
        key = name_key(member or "")
        if key in MEMBER_PLACEHOLDERS or len(key.split()) < MIN_NAME_TOKENS:
            return None
        held = self.directory.names.get(key, {})
        return sorted(e for e in held if self.directory.entity_types.get(e) == _PERSON)

    def member_entity(self, member: str | None) -> EntityRef | None:
        """The one active person `member` names exactly (module docstring), else `None`."""
        people = self._member_holders(member)
        return self._ref(people[0]) if people is not None and len(people) == 1 else None

    def checks(self, member: str | None, *texts: str | None) -> tuple[NameCheck, ...]:
        """The item's hints, at most `MAX_NAME_CHECKS` (module docstring)."""
        found: list[NameCheck] = []
        seen: set[str] = set()
        written = " ".join((member or "").split())[:MAX_TEXT_CHARS]
        people = self._member_holders(member)
        if people is not None and len(people) > 1:
            found.append(NameCheck(MEMBER_AMBIGUOUS, written, None))
        elif people is not None and not people:
            key = name_key(written)
            hit = _closest(self.persons, key, len(key.split()))
            found.append(
                NameCheck(MEMBER_UNRESOLVED, written, self._ref(hit) if hit is not None else None)
            )
        for text in texts:
            if len(found) >= MAX_NAME_CHECKS:
                break
            for phrase, entity_id in self._near(text or ""):
                if phrase.casefold() in seen:
                    continue
                seen.add(phrase.casefold())
                found.append(
                    NameCheck(NAME_NEAR_MATCH, phrase[:MAX_TEXT_CHARS], self._ref(entity_id))
                )
                if len(found) >= MAX_NAME_CHECKS:
                    break
        return tuple(found[:MAX_NAME_CHECKS])

    def _near(self, text: str) -> list[tuple[str, str]]:
        """`(sequence as written, entity)` of each near match in `text`, left to right."""
        tokens = text_tokens(text)[:MAX_SCAN_TOKENS]
        covered = self._exact_cover(tokens)
        hits: list[tuple[str, str]] = []
        position = 0
        while position < len(tokens):
            reach = _reach(tokens, position)
            for width in range(reach, 0, -1):
                window = tokens[position : position + width]
                if any(covered[position : position + width]):
                    continue
                if not all(token.text[:1].isupper() for token in window):
                    continue
                key = " ".join(token.key for token in window)
                entity = _closest(self.candidates, key, width)
                if entity is not None:
                    hits.append((" ".join(token.text for token in window), entity))
                    position += width
                    break
            else:
                position += 1
        return hits

    def _exact_cover(self, tokens: list[Token]) -> list[bool]:
        """Which tokens lie in a sequence that is exactly some entity's key."""
        covered = [False] * len(tokens)
        for position in range(len(tokens)):
            for width in range(1, _reach(tokens, position) + 1):
                key = " ".join(token.key for token in tokens[position : position + width])
                if key in self.exact:
                    for offset in range(width):
                        covered[position + offset] = True
        return covered


def _reach(tokens: list[Token], position: int) -> int:
    """The longest window from `position` that crosses no clause barrier."""
    reach = 1
    while (
        reach < MAX_KEY_TOKENS
        and position + reach < len(tokens)
        and tokens[position + reach - 1].joins_next
    ):
        reach += 1
    return reach


def _eligible(entity_type: str | None, key: str, width: int) -> bool:
    if entity_type == _PERSON:
        return width >= MIN_PERSON_TOKENS
    if entity_type != _ORGANIZATION:
        return False
    return width >= 2 or len(key) >= MIN_ORG_SINGLE_TOKEN_CHARS


def _closest(
    buckets: Mapping[tuple[int, str], tuple[_Candidate, ...]],
    key: str,
    width: int,
) -> str | None:
    """The one entity whose key in `buckets` is nearest `key` within its bound (and
    not `key` itself), else `None` (none in reach, or a tie of entities)."""
    if not key:
        return None
    best = _FAR
    holders: set[str] = set()
    for candidate, held in buckets.get((width, key[0]), ()):
        if candidate == key:
            continue
        bound = _bound(candidate)
        distance = edit_distance(key, candidate, bound)
        if distance > bound or distance > best:
            continue
        if distance < best:
            best, holders = distance, set()
        holders.update(held)
    if len(holders) != 1:
        return None
    (entity,) = holders
    return entity
