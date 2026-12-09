"""WP-ELR-1b: the exact dictionary mention rules (`domain.search.entity_links` uses them).

Pure and standard-library only: no table, no model, no clock, no fuzzy matching,
no stemming. Given the active name and alias keys of persons and organizations,
it finds which of them a text names, deterministically and in time linear in the
text: the text is cut into tokens once and each position is looked up as word
n-grams of 1 to `MAX_KEY_TOKENS` tokens in a dictionary (never one pattern per
name).

**A phrase's tokens** (`phrase_tokens`): NFKC, the right single quotation mark
(the curly apostrophe) read as `'`, split on whitespace, each token's surrounding
punctuation and symbols stripped (`&` alone is dropped: `Example & Sons` is the two
tokens `Example Sons`). A key is its tokens case-folded and joined by one space.

**Text tokens** (`text_tokens`) follow the same rule, and in addition mark where an
n-gram may not continue, so a match never spans two clauses:

* a token holding `@`, `://` or starting `www.` (an email address or a URL) is
  never matched and is a barrier on both sides;
* a token with leading punctuation (an opening bracket or quote) starts a new run;
* a token with trailing punctuation other than a single `.` after a one-letter
  token (an initial, `J.`) ends its run: `Sample, Example` and `Jo. Sample` never
  join (so a key with a mid-phrase abbreviation, `Example Co. Holdings`, does not
  match running text; conservative on purpose);
* any other token of punctuation only (`-`, `|`) is a barrier;
* a trailing possessive `'s` (`Jo Sample's`, any case) is cut from the token before
  lookup, and the token then ends its run (`Jo's Sample` never joins). This is the
  only suffix removed: no other stemming. The one-token organization spelling rule
  still applies to what remains (`Wombatco's` matches only as `Wombatco`).

**Matching** (`scan`). At each position the longest key the dictionary holds wins
(a key inside a longer match at the same position, or inside it at a later position,
yields nothing). A key is *eligible* for an entity when:

* a person: the key has at least `MIN_PERSON_TOKENS` tokens (a first name alone,
  however written, never matches);
* an organization: two tokens or more match case-insensitively; one token must be
  at least `MIN_ORG_SINGLE_TOKEN_CHARS` characters long *and* the text's token must
  equal one of the organization's stored spellings of it exactly (case-sensitive),
  so a common word that happens to be a company's name in lower case does not match.

A key no holder is eligible for is not a match (a shorter key is tried). A key held
by more than one distinct entity is ambiguous: no link, the position is consumed.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

__all__ = [
    "MAX_KEY_TOKENS",
    "MENTION_CAP",
    "MENTION_RULES_VERSION",
    "MIN_ORG_SINGLE_TOKEN_CHARS",
    "MIN_PERSON_TOKENS",
    "MentionHit",
    "MentionIndex",
    "Token",
    "key_digest",
    "phrase_key",
    "phrase_tokens",
    "scan",
    "strip_speaker_labels",
    "text_tokens",
]

#: The mention rules' version: part of the `name` scope digest, so a rule change re-links.
MENTION_RULES_VERSION: Final = "entity_mentions_v2"
#: The longest key, in tokens, a text is searched for.
MAX_KEY_TOKENS: Final = 6
#: The fewest tokens a person key must have to match.
MIN_PERSON_TOKENS: Final = 2
#: The fewest characters a one-token organization key must have to match.
MIN_ORG_SINGLE_TOKEN_CHARS: Final = 6
#: The most distinct entities one source is linked to by mention (first occurrences kept).
MENTION_CAP: Final = 25

_PERSON: Final = "person"
_ORGANIZATION: Final = "organization"
#: Read as a straight apostrophe in names and text.
_APOSTROPHES: Final = str.maketrans({"\u2019": "'"})
#: The possessive suffix cut from a text token (compared case-insensitively).
_POSSESSIVE: Final = "'s"

#: Punctuation-only tokens that join (dropped without breaking a run).
_TRANSPARENT: Final = frozenset({"&"})
#: An utterance line: `[mm:ss]` or `[hh:mm:ss]`, then the rest (the transcript
#: parser's grammar, `domain.meeting.transcript`).
_STAMP_DIGITS: Final = frozenset("0123456789:")
#: The longest speaker label the parser admits (`MAX_SPEAKER_CHARACTERS`).
_MAX_SPEAKER: Final = 100


def _is_mark(char: str) -> bool:
    """Punctuation or a symbol (Unicode categories P* and S*)."""
    return unicodedata.category(char)[0] in "PS"


def _split(raw: str) -> tuple[str, str, str]:
    """`(leading marks, core, trailing marks)` of one whitespace-delimited token."""
    start, end = 0, len(raw)
    while start < end and _is_mark(raw[start]):
        start += 1
    while end > start and _is_mark(raw[end - 1]):
        end -= 1
    return raw[:start], raw[start:end], raw[end:]


def phrase_tokens(value: str) -> tuple[str, ...]:
    """A name's tokens as written (NFKC, surrounding punctuation stripped)."""
    found: list[str] = []
    for raw in _normalized(value).split():
        _, core, _ = _split(raw)
        if core:
            found.append(core)
    return tuple(found)


def _normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value).translate(_APOSTROPHES)


def phrase_key(value: str) -> str:
    """A name as compared: its tokens case-folded, joined by one space."""
    return " ".join(token.casefold() for token in phrase_tokens(value))


def key_digest(key: str) -> str:
    """A pseudonym of a normalized key for counts-only output (SHA-256 prefix)."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class Token:
    """One text token: as written (`text`), compared (`key`), and whether a match
    may continue into the next token (`joins_next`)."""

    text: str
    key: str
    joins_next: bool


def _is_address(raw: str) -> bool:
    lowered = raw.casefold()
    return "@" in raw or "://" in raw or lowered.startswith("www.")


def text_tokens(text: str) -> list[Token]:
    """The text's tokens under the module's barrier rules."""
    tokens: list[Token] = []

    def barrier() -> None:
        if tokens and tokens[-1].joins_next:
            last = tokens[-1]
            tokens[-1] = Token(last.text, last.key, False)

    for raw in _normalized(text).split():
        if _is_address(raw):
            barrier()
            continue
        lead, core, trail = _split(raw)
        if not core:
            if raw not in _TRANSPARENT:
                barrier()
            continue
        if lead:
            barrier()
        possessive = len(core) > len(_POSSESSIVE) and core[-2:].casefold() == _POSSESSIVE
        if possessive:
            core = core[: -len(_POSSESSIVE)]
        initial = trail == "." and len(core) == 1
        joins = (not trail or initial) and not possessive
        tokens.append(Token(core, core.casefold(), joins))
    return tokens


@dataclass(frozen=True, slots=True)
class MentionHit:
    """One match: its key, and the entity and method, or `entity_id=None` (and no
    method) when ambiguous."""

    key: str
    entity_id: str | None
    method: str = ""


@dataclass(frozen=True, slots=True)
class MentionIndex:
    """The dictionary: key -> {entity: method}, the longest key per first token, and
    the stored spellings of every one-token key."""

    keys: Mapping[str, Mapping[str, str]]
    spans: Mapping[str, int]
    spellings: Mapping[str, frozenset[str]]
    entity_types: Mapping[str, str]

    @classmethod
    def build(
        cls,
        names: Iterable[tuple[str, str, str, str]],
        *,
        strongest: str,
    ) -> MentionIndex:
        """From `(entity_id, entity_type, value, method)` rows of active keys.

        One entity holding a key as a name and as an alias keeps `strongest`.
        """
        keys: dict[str, dict[str, str]] = {}
        spans: dict[str, int] = {}
        spellings: dict[str, set[str]] = {}
        types: dict[str, str] = {}
        for entity_id, entity_type, value, method in names:
            tokens = phrase_tokens(value)
            if not tokens:
                continue
            key = " ".join(token.casefold() for token in tokens)
            types[entity_id] = entity_type
            held = keys.setdefault(key, {})
            if held.get(entity_id) != strongest:
                held[entity_id] = method
            first = tokens[0].casefold()
            spans[first] = max(spans.get(first, 0), min(len(tokens), MAX_KEY_TOKENS))
            if len(tokens) == 1:
                spellings.setdefault(key, set()).add(tokens[0])
        return cls(
            keys=MappingProxyType({k: MappingProxyType(v) for k, v in keys.items()}),
            spans=MappingProxyType(spans),
            spellings=MappingProxyType({k: frozenset(v) for k, v in spellings.items()}),
            entity_types=MappingProxyType(types),
        )

    def eligible(self, entity_id: str, key: str, width: int, written: str | None) -> bool:
        """Whether `key` (of `width` tokens, written `written` when one token) may
        name `entity_id` in running text (module docstring)."""
        kind = self.entity_types.get(entity_id)
        if kind == _PERSON:
            return width >= MIN_PERSON_TOKENS
        if kind != _ORGANIZATION:
            return False
        if width >= 2:
            return True
        return (
            len(key) >= MIN_ORG_SINGLE_TOKEN_CHARS
            and written is not None
            and written in self.spellings.get(key, frozenset())
        )


def scan(tokens: list[Token], index: MentionIndex) -> list[MentionHit]:
    """Every longest match in `tokens`, left to right (module docstring)."""
    hits: list[MentionHit] = []
    count = len(tokens)
    position = 0
    while position < count:
        widest = index.spans.get(tokens[position].key, 0)
        if not widest:
            position += 1
            continue
        reach = 1
        while (
            reach < widest and position + reach < count and tokens[position + reach - 1].joins_next
        ):
            reach += 1
        for width in range(reach, 0, -1):
            window = tokens[position : position + width]
            key = window[0].key if width == 1 else " ".join(token.key for token in window)
            held = index.keys.get(key)
            if not held:
                continue
            written = window[0].text if width == 1 else None
            if not any(index.eligible(entity, key, width, written) for entity in held):
                continue
            if len(held) > 1:
                hits.append(MentionHit(key, None))
            else:
                ((entity_id, method),) = held.items()
                hits.append(MentionHit(key, entity_id, method))
            position += width
            break
        else:
            position += 1
    return hits


def _is_stamp(head: str) -> bool:
    """`[mm:ss]` or `[hh:mm:ss]`, digits and colons only (the parser's grammar)."""
    inner = head[1:-1]
    parts = inner.split(":")
    return (
        head.startswith("[")
        and head.endswith("]")
        and len(parts) in (2, 3)
        and all(part and set(part) <= _STAMP_DIGITS for part in parts)
    )


def strip_speaker_labels(text: str) -> tuple[str, ...]:
    """The text's lines, each utterance line without its stamp and speaker label.

    A speaker label is linked by the speaker rule; as a mention it would only
    restate that. A line `[00:01] Jo Sample: words` becomes `words`; any other line
    is unchanged. The lines are scanned separately, so a match never joins the end
    of one utterance to the start of the next.
    """
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        close = stripped.find("]")
        if stripped.startswith("[") and close > 0 and _is_stamp(stripped[: close + 1]):
            rest = stripped[close + 1 :]
            head, separator, tail = rest.partition(":")
            speaker = head.strip()
            if separator and 1 <= len(speaker) <= _MAX_SPEAKER and "[" not in speaker:
                lines.append(tail)
                continue
            lines.append(rest)
            continue
        lines.append(line)
    return tuple(lines)
