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
* `title_phrase`: the whole normalised title appears;
* `title_words`: most of the title's *distinctive* words appear, and at least
  three of them (two only when both are in the subject line). A word is
  distinctive when at most two of the Project's Constraint titles use it, so
  "permit" is never distinctive in a Project full of permits and no hand list
  decides it;
* `thread_carry`: another message of the same conversation matched strongly;
* `in_subject`: a modifier, the title evidence is in the subject line.

**Digests are not signals.** A message that matches `DIGEST_CONSTRAINT_LIMIT` or
more Constraints on title evidence alone (a status report, a daily brief, an
index) is about all of them and so about none: `without_digest_noise` drops
those hits. A meeting note is exempt, because discussing many Constraints is
what an OAC note is for.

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
    "SignalHit",
    "SignalKind",
    "SignalReason",
    "SignalState",
    "apply_thread_carry",
    "build_profiles",
    "reads_like_a_constraint",
    "score_item",
    "without_digest_noise",
]

RULE_VERSION: Final = "constraint_signal_v2"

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
_THREAD_CARRY_FROM: Final = 75
_THREAD_CARRY_SCORE: Final = 55


class SignalKind(StrEnum):
    MATCH = "match"
    CANDIDATE = "candidate"


class SignalState(StrEnum):
    """`new` until a person decides; `dismissed` is final for the item-Constraint pair."""

    NEW = "new"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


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


def _normalise(text: str) -> str:
    return _NON_ALNUM.sub(" ", text.lower()).strip()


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
                words=words,
                code_pattern=code,
                item_patterns=items,
                reference_patterns=_reference_patterns(facts.reference),
            )
        )
    return tuple(profiles)


def _title_evidence(
    profile: ConstraintProfile, padded: str, tokens: frozenset[str], *, in_subject: bool = False
) -> tuple[int, SignalReason | None]:
    if len(profile.phrase) >= _MIN_PHRASE_LENGTH and f" {profile.phrase} " in padded:
        return 75, SignalReason.TITLE_PHRASE
    if profile.words:
        matched = len(profile.words & tokens)
        needed = _MIN_TITLE_WORDS_IN_SUBJECT if in_subject else _MIN_TITLE_WORDS
        if matched >= needed and matched / len(profile.words) >= 0.6:
            return min(70, 55 + 5 * (matched - needed)), SignalReason.TITLE_WORDS
    return 0, None


def score_item(
    profiles: Iterable[ConstraintProfile], *, subject: str | None, body: str | None
) -> tuple[SignalHit, ...]:
    """Every Constraint this item matches at or above `MATCH_THRESHOLD`, strongest first."""
    subject_text = subject or ""
    full = subject_text + "\n" + (body or "")[:MAX_SCAN_CHARACTERS]
    body_norm = _normalise(full)
    padded = f" {body_norm} "
    tokens = _words(body_norm)
    subject_norm = _normalise(subject_text)
    subject_padded = f" {subject_norm} "
    subject_tokens = _words(subject_norm)
    hits: list[SignalHit] = []
    for profile in profiles:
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
            profile, subject_padded, subject_tokens, in_subject=True
        )
        title_score, title_reason = _title_evidence(profile, padded, tokens)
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


def apply_thread_carry(
    own: Sequence[SignalHit], thread_scores: Mapping[str, int]
) -> tuple[SignalHit, ...]:
    """Add the Constraints a conversation matched strongly that this item did not.

    `thread_scores` maps a Constraint to the best score another message of the
    same conversation earned. A strong match carries to a reply that names
    nothing itself (a "thanks, will do"), at a fixed lower score, never above
    what the item earned on its own.
    """
    have = {hit.constraint_id for hit in own}
    carried = [
        SignalHit(constraint_id, _THREAD_CARRY_SCORE, (SignalReason.THREAD_CARRY,))
        for constraint_id, score in sorted(thread_scores.items())
        if score >= _THREAD_CARRY_FROM and constraint_id not in have
    ]
    return (*own, *carried)


def reads_like_a_constraint(subject: str | None, body: str | None) -> bool:
    """Whether the item reads like an unrecorded Constraint.

    Two distinct blocker phrases anywhere, or one in the subject. A pointer only:
    the caller records a candidate when the item matched no Constraint and has a
    Project (a meeting's own, or a conversation that already matched one).
    """
    subject_padded = f" {_normalise(subject or '')} "
    text = (subject or "") + "\n" + (body or "")[:MAX_SCAN_CHARACTERS]
    padded = f" {_normalise(text)} "
    found = {phrase for phrase in _CANDIDATE_PHRASES if f" {phrase} " in padded}
    in_subject = any(f" {phrase} " in subject_padded for phrase in _CANDIDATE_PHRASES)
    return len(found) >= 2 or in_subject


_TITLE_ONLY: Final = frozenset(
    {SignalReason.TITLE_PHRASE, SignalReason.TITLE_WORDS, SignalReason.IN_SUBJECT}
)


def without_digest_noise(hits: Sequence[SignalHit]) -> tuple[tuple[SignalHit, ...], int]:
    """Drop the title-only hits of a message that names `DIGEST_CONSTRAINT_LIMIT` or more.

    Returns the hits to keep and how many were dropped. A hit carrying a cited
    code or a reference number stays: that is evidence about one Constraint
    however many others the message names.
    """
    title_only = [hit for hit in hits if set(hit.reasons) <= _TITLE_ONLY]
    if len(title_only) < DIGEST_CONSTRAINT_LIMIT:
        return tuple(hits), 0
    dropped = {hit.constraint_id for hit in title_only}
    return tuple(hit for hit in hits if hit.constraint_id not in dropped), len(dropped)
