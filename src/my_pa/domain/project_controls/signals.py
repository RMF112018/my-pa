"""Constraint signals: matching mail and meeting notes to Constraints (WP-CSIG).

A *signal* says "this item is probably about that Constraint" (a `match`) or
"this item reads like a Constraint nobody has recorded" (a `candidate`), so a
client reviews the few flagged items instead of every message since its last
run. This module is the pure reference for what makes one: it reads text it is
handed, returns closed reason codes and a score, and keeps nothing. It stores no
text and reaches no database; `application.constraint_signals` runs it and
`infrastructure.persistence.constraint_signals` stores what it says.

**Deterministic and explainable.** Every hit carries the closed codes that
produced it, never the matched words, so a stored signal holds no mail text.
`RULE_VERSION` names these rules; changing a weight, a phrase or a threshold
changes it, and the sweep rescans every item under a new version.

**What counts as evidence** (strongest first):

* `code_cited`: the Constraint's public code (`PRMT.03`), or its log item
  number written as an item (`item 3.14`, `#3.14`);
* `reference`: an identifier-shaped token from the Constraint's own
  `reference` (a permit or RFI number) appears in the item;
* `title_phrase`: the whole normalised title appears (hyphenated and spaced
  variants alike: `mock-up`, `mock up` and `mockup` are one word);
* `title_words`: the title's *distinctive* words appear **together**: three of
  them (or most of a longer title) within a short window, or both words of a
  two-word title side by side. A word is distinctive when at most two of the
  Project's Constraint titles use it, so "permit" is never distinctive in a
  Project full of permits and no hand list decides it;
* `in_subject`: a modifier, the title evidence is in the subject line.

**Measured, not assumed.** Against human-style labels of a production sample,
rule v2 was right on about a third of its flags and its `thread_carry` reason
on almost none, so v3 drops carry (the code stays in the closed vocabulary for
rows already written). What a title-only matcher cannot do is recognise mail
about a Constraint that never says its title ("the mockup stone veneer"): that
needs a meaning-aware reader, and this module deliberately is not one.

**Digests and calendar mail are not signals.** `match_message` skips a calendar
acceptance or forward, and drops every hit of a message that matches
`DIGEST_CONSTRAINT_LIMIT` or more Constraints (a status report, a daily brief,
an index): it is about all of them and so about none. `match_note` is exempt,
because discussing many Constraints is what an OAC note is for.

Nothing here decides a Constraint is resolved, late or closed: a signal is a
pointer, and a person (or a client acting for one) confirms or dismisses it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = [
    "CANDIDATE_SCORE",
    "DIGEST_CONSTRAINT_LIMIT",
    "MATCH_THRESHOLD",
    "MAX_SCAN_CHARACTERS",
    "MAX_SIGNAL_REVIEW_BATCH",
    "REVIEW_DECISIONS",
    "RULE_VERSION",
    "ConstraintFacts",
    "ConstraintProfile",
    "ItemKind",
    "ItemMatch",
    "SignalHit",
    "SignalKind",
    "SignalReason",
    "SignalSource",
    "SignalState",
    "build_profiles",
    "match_message",
    "match_note",
    "reads_like_a_constraint",
    "score_item",
]

RULE_VERSION: Final = "constraint_signal_v3"

#: The most signals one `constraint_signals.review` may decide.
MAX_SIGNAL_REVIEW_BATCH: Final = 100
#: What a reviewer may decide: `confirm` (the item does concern the Constraint)
#: or `dismiss` (it does not, and never again).
REVIEW_DECISIONS: Final = ("confirm", "dismiss")

#: A hit scoring below this is not recorded as a `match`.
MATCH_THRESHOLD: Final = 55
#: What a recorded `candidate` scores: a pointer, deliberately below any match.
CANDIDATE_SCORE: Final = 40
#: The most text of one item the matcher reads; a longer body is read to here.
MAX_SCAN_CHARACTERS: Final = 200_000

#: A title word is distinctive while at most this many of the Project's
#: Constraint titles use it.
_DISTINCTIVE_DOCUMENT_FREQUENCY: Final = 2
_MIN_WORD_LENGTH: Final = 3
_MIN_PHRASE_LENGTH: Final = 12
#: A message with title-only hits on at least this many Constraints is a digest.
DIGEST_CONSTRAINT_LIMIT: Final = 5
_MIN_TITLE_WORDS: Final = 3
_MIN_TITLE_WORDS_IN_SUBJECT: Final = 2
#: Distinctive title words only count together: three (or most of a longer title)
#: within this many tokens, or both words of a two-word title within the near one.
_WORD_WINDOW: Final = 20
_PAIR_WINDOW: Final = 6
_MIN_COMPACT_PHRASE: Final = 12


class SignalKind(StrEnum):
    MATCH = "match"
    CANDIDATE = "candidate"


class SignalState(StrEnum):
    """`new` until a person decides; `dismissed` is final for the item-Constraint pair."""

    NEW = "new"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


class SignalSource(StrEnum):
    """Which reader wrote a signal: these title rules, or the local-model judge (WP-LMR-3).

    One vocabulary for both, because a person reviews them in one list: an item and a
    Constraint are one pair whichever reader flagged it first.
    """

    RULE = "rule"
    SEMANTIC = "semantic"


class ItemKind(StrEnum):
    COMMUNICATION_MESSAGE = "communication_message"
    MEETING_NOTE_VERSION = "meeting_note_version"


class SignalReason(StrEnum):
    CODE_CITED = "code_cited"
    REFERENCE = "reference"
    TITLE_PHRASE = "title_phrase"
    TITLE_WORDS = "title_words"
    THREAD_CARRY = "thread_carry"
    IN_SUBJECT = "in_subject"
    CANDIDATE_LANGUAGE = "candidate_language"
    #: WP-LMR-3: the local-model judge said the item materially concerns the Constraint.
    SEMANTIC_JUDGE = "semantic_judge"


_STOPWORDS: Final = frozenset(
    [
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "are",
        "was",
        "were",
        "has",
        "have",
        "not",
        "but",
        "you",
        "your",
        "our",
        "all",
        "any",
        "can",
        "will",
        "per",
        "via",
        "out",
        "new",
        "old",
        "one",
        "two",
        "use",
        "per",
        "its",
        "their",
        "them",
        "then",
        "than",
        "into",
        "onto",
        "upon",
        "over",
        "under",
        "per",
        "etc",
        "inc",
        "llc",
        "doc",
        "docs",
        "item",
        "items",
    ]
)

#: Phrases that make a message or note read like a Constraint (a blocker, a
#: hold, an outstanding approval). Whole words or phrases of the normalised text.
_CANDIDATE_PHRASES: Final = (
    "rfi",
    "on hold",
    "delay",
    "delayed",
    "pending approval",
    "awaiting",
    "waiting on",
    "need by",
    "needed by",
    "outstanding",
    "blocked",
    "long lead",
    "change order",
    "conflict",
    "not approved",
    "rejected",
    "resubmit",
    "stop work",
    "unresolved",
    "clarification needed",
)

_NON_ALNUM: Final = re.compile(r"[^a-z0-9]+")
_ID_TOKEN: Final = re.compile(r"[A-Za-z]{2,}[-_]?\d[\w-]*|\d{3,}[-_][\w-]+")
_ALNUM_CHUNK: Final = re.compile(r"[A-Za-z]+|\d+")


_HYPHENATED: Final = re.compile(r"(?<=[a-z0-9])[-\u2010-\u2015](?=[a-z0-9])")


def _normalise(text: str) -> str:
    """Lowercase, join hyphenated compounds (`mock-up` is `mockup`), and space the rest."""
    return _NON_ALNUM.sub(" ", _HYPHENATED.sub("", text.lower())).strip()


def _compact(normalised: str) -> str:
    return normalised.replace(" ", "")


def _words(normalised: str) -> frozenset[str]:
    return frozenset(
        word
        for word in normalised.split()
        if len(word) >= _MIN_WORD_LENGTH and word not in _STOPWORDS and not word.isdigit()
    )


@dataclass(frozen=True, slots=True)
class ConstraintFacts:
    """What the matcher may know of one Constraint: ids and its own recorded words."""

    constraint_id: str
    code: str | None
    description: str
    reference: str | None = None
    #: The log item numbers it is paired with (`3.14`, from `constraint_external_refs`).
    item_numbers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ConstraintProfile:
    """One Constraint prepared for matching against many items."""

    constraint_id: str
    phrase: str
    compact_phrase: str
    words: frozenset[str]
    code_pattern: re.Pattern[str] | None
    item_patterns: tuple[re.Pattern[str], ...]
    reference_patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True, slots=True)
class SignalHit:
    """One Constraint an item matched, how strongly, and why (closed codes only)."""

    constraint_id: str
    score: int
    reasons: tuple[SignalReason, ...]


def _reference_patterns(reference: str | None) -> tuple[re.Pattern[str], ...]:
    patterns: list[re.Pattern[str]] = []
    for token in _ID_TOKEN.findall(reference or ""):
        chunks = _ALNUM_CHUNK.findall(token)
        compact = "".join(chunks)
        if len(compact) < 5 or not any(character.isdigit() for character in compact):
            continue
        body = r"[-_ ./]?".join(re.escape(chunk) for chunk in chunks)
        patterns.append(re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.IGNORECASE))
    return tuple(dict.fromkeys(patterns))


def build_profiles(constraints: Sequence[ConstraintFacts]) -> tuple[ConstraintProfile, ...]:
    """Prepare one Project's Constraints; word distinctiveness is relative to that set."""
    normalised = {c.constraint_id: _normalise(c.description.split("\n")[0]) for c in constraints}
    frequency: dict[str, int] = {}
    for text in normalised.values():
        for word in _words(text):
            frequency[word] = frequency.get(word, 0) + 1
    profiles: list[ConstraintProfile] = []
    for facts in constraints:
        phrase = normalised[facts.constraint_id]
        words = frozenset(
            word
            for word in _words(phrase)
            if frequency.get(word, 0) <= _DISTINCTIVE_DOCUMENT_FREQUENCY
        )
        code = (
            re.compile(rf"(?<![A-Za-z0-9]){re.escape(facts.code)}(?![A-Za-z0-9])", re.IGNORECASE)
            if facts.code
            else None
        )
        items = tuple(
            re.compile(rf"(?:item|log|no\.?|#)\s*{re.escape(number)}(?![0-9])", re.IGNORECASE)
            for number in facts.item_numbers
        )
        profiles.append(
            ConstraintProfile(
                constraint_id=facts.constraint_id,
                phrase=phrase,
                compact_phrase=_compact(phrase),
                words=words,
                code_pattern=code,
                item_patterns=items,
                reference_patterns=_reference_patterns(facts.reference),
            )
        )
    return tuple(profiles)


def _closest_words(positions: Mapping[str, Sequence[int]], window: int) -> int:
    """The most distinct title words found within `window` consecutive tokens."""
    marks = sorted((position, word) for word, found in positions.items() for position in found)
    best = 0
    counts: dict[str, int] = {}
    left = 0
    for position, word in marks:
        counts[word] = counts.get(word, 0) + 1
        while position - marks[left][0] >= window:
            gone = marks[left][1]
            counts[gone] -= 1
            if not counts[gone]:
                del counts[gone]
            left += 1
        best = max(best, len(counts))
    return best


def _title_evidence(
    profile: ConstraintProfile,
    padded: str,
    compact: str,
    token_positions: Mapping[str, Sequence[int]],
    *,
    in_subject: bool = False,
) -> tuple[int, SignalReason | None]:
    """How strongly the text names this title: the whole phrase, or its words together."""
    if len(profile.phrase) >= _MIN_PHRASE_LENGTH and f" {profile.phrase} " in padded:
        return 75, SignalReason.TITLE_PHRASE
    if len(profile.compact_phrase) >= _MIN_COMPACT_PHRASE and profile.compact_phrase in compact:
        return 75, SignalReason.TITLE_PHRASE
    if not profile.words:
        return 0, None
    found = {word: token_positions[word] for word in profile.words if word in token_positions}
    if in_subject:
        needed = _MIN_TITLE_WORDS_IN_SUBJECT
        together = len(found)
    elif len(profile.words) == 2:
        needed = 2
        together = _closest_words(found, _PAIR_WINDOW) if len(found) == 2 else 0
    else:
        needed = _MIN_TITLE_WORDS
        together = _closest_words(found, _WORD_WINDOW)
    if together >= needed and together / len(profile.words) >= 0.6:
        return min(70, 55 + 5 * (together - needed)), SignalReason.TITLE_WORDS
    return 0, None


def _positions(normalised: str, wanted: frozenset[str]) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for index, word in enumerate(normalised.split()):
        if word in wanted:
            found.setdefault(word, []).append(index)
    return found


def score_item(
    profiles: Iterable[ConstraintProfile], *, subject: str | None, body: str | None
) -> tuple[SignalHit, ...]:
    """Every Constraint this item matches at or above `MATCH_THRESHOLD`, strongest first."""
    profile_list = tuple(profiles)
    subject_text = subject or ""
    full = subject_text + "\n" + (body or "")[:MAX_SCAN_CHARACTERS]
    body_norm = _normalise(full)
    padded = f" {body_norm} "
    compact = _compact(body_norm)
    subject_norm = _normalise(subject_text)
    subject_padded = f" {subject_norm} "
    subject_compact = _compact(subject_norm)
    wanted = frozenset(word for profile in profile_list for word in profile.words)
    body_positions = _positions(body_norm, wanted)
    subject_positions = _positions(subject_norm, wanted)
    hits: list[SignalHit] = []
    for profile in profile_list:
        reasons: list[SignalReason] = []
        score = 0
        if (profile.code_pattern is not None and profile.code_pattern.search(full)) or any(
            pattern.search(full) for pattern in profile.item_patterns
        ):
            score = 90
            reasons.append(SignalReason.CODE_CITED)
        if any(pattern.search(full) for pattern in profile.reference_patterns):
            score = max(score, 85)
            reasons.append(SignalReason.REFERENCE)
        in_subject_score, in_subject_reason = _title_evidence(
            profile, subject_padded, subject_compact, subject_positions, in_subject=True
        )
        title_score, title_reason = _title_evidence(profile, padded, compact, body_positions)
        if title_reason is None and in_subject_reason is not None:
            title_score, title_reason = in_subject_score, in_subject_reason
        if title_reason is not None:
            score = max(score, title_score)
            reasons.append(title_reason)
            if in_subject_score:
                score = min(100, score + 10)
                reasons.append(SignalReason.IN_SUBJECT)
        if score >= MATCH_THRESHOLD:
            hits.append(SignalHit(profile.constraint_id, score, tuple(reasons)))
    return tuple(sorted(hits, key=lambda hit: (-hit.score, hit.constraint_id)))


def reads_like_a_constraint(subject: str | None, body: str | None) -> bool:
    """Whether the item reads like an unrecorded Constraint: two distinct blocker phrases.

    A pointer only: the caller records a candidate when the item matched no
    Constraint and has a Project (a meeting's own, or a conversation that already
    matched one). One phrase is not enough: "delay" or "rfi" alone is everyday mail.
    """
    text = (subject or "") + "\n" + (body or "")[:MAX_SCAN_CHARACTERS]
    padded = f" {_normalise(text)} "
    return len({phrase for phrase in _CANDIDATE_PHRASES if f" {phrase} " in padded}) >= 2


#: Subject prefixes of calendar protocol mail (an acceptance, a forward, a
#: cancellation): it carries no information about any Constraint.
_CALENDAR_SUBJECT: Final = re.compile(
    r"^\s*(accepted|declined|tentative|canceled|cancelled|updated invitation|invitation|"
    r"meeting forward notification)\s*:",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ItemMatch:
    """What matching one item decided: the Constraints it concerns, or why none."""

    hits: tuple[tuple[str, SignalHit], ...] = ()
    #: Constraints dropped because the item is a digest of many (`DIGEST_CONSTRAINT_LIMIT`).
    digest_dropped: int = 0
    #: The item is calendar protocol mail and was not read for Constraints.
    calendar: bool = False


def match_message(
    profiles_by_project: Mapping[str, Sequence[ConstraintProfile]],
    *,
    subject: str | None,
    body: str | None,
) -> ItemMatch:
    """The Constraints one mail message concerns, across every Project.

    A calendar acceptance or forward is skipped. A message that matches
    `DIGEST_CONSTRAINT_LIMIT` or more Constraints is a digest (a status report, a
    daily brief, an index): it is about all of them and so about none, and every
    hit is dropped, a cited code included.
    """
    if _CALENDAR_SUBJECT.match(subject or ""):
        return ItemMatch(calendar=True)
    found = [
        (project_id, hit)
        for project_id, profiles in profiles_by_project.items()
        for hit in score_item(profiles, subject=subject, body=body)
    ]
    if len({hit.constraint_id for _, hit in found}) >= DIGEST_CONSTRAINT_LIMIT:
        return ItemMatch(digest_dropped=len({hit.constraint_id for _, hit in found}))
    return ItemMatch(
        hits=tuple(sorted(found, key=lambda pair: (-pair[1].score, pair[1].constraint_id)))
    )


def match_note(
    profiles_by_project: Mapping[str, Sequence[ConstraintProfile]],
    *,
    project_id: str | None,
    title: str | None,
    body: str | None,
) -> ItemMatch:
    """The Constraints one meeting-note version concerns.

    Scoped to the meeting's own Project when it has one. A note is exempt from the
    digest rule: discussing many Constraints is what an OAC note is for.
    """
    if project_id is None:
        scoped = dict(profiles_by_project)
    else:
        scoped = (
            {project_id: profiles_by_project[project_id]}
            if project_id in profiles_by_project
            else {}
        )
    found = [
        (project, hit)
        for project, profiles in scoped.items()
        for hit in score_item(profiles, subject=title, body=body)
    ]
    return ItemMatch(
        hits=tuple(sorted(found, key=lambda pair: (-pair[1].score, pair[1].constraint_id)))
    )
