"""The Meeting context inputs: the pure half of `meetings.context.read` (WP5).

What a Meeting contributes to its communications context, decided without IO
(WP5-W1 design report sections 3.4 and 3.10; Manager rulings D4, D13, D14):

* **the bounds** of a request: at most `MAX_CONTEXT_MEETINGS` Meetings, a
  lookback of 1..`MAX_LOOKBACK_DAYS` days (default 14) and 1..`MAX_PER_MEETING_LIMIT`
  messages per Meeting (default 15);
* **the lookback window** (`lookback_window`): `[floor_s(start_at) - lookback,
  min(floor_s(start_at), floor_s(now))]`, inclusive at both ends and in whole
  seconds. An upcoming Meeting's window is clipped at the read instant, so the
  future never reads as a coverage gap (`clipped_to_now`);
* **the title terms** (`title_terms`, rule `meeting_title_terms_v2`): the
  title's words, case-folded, minus the closed `GENERIC_MEETING_TERMS`, minus
  the PostgreSQL `english` stop words (`ENGLISH_STOP_WORDS`, a byte copy of
  `tsearch_data/english.stop`, so a dropped word is exactly one the server would
  drop) and minus pure numbers; distinct, in first-occurrence order, at most
  `MAX_TITLE_TERMS`. Title terms are always a criterion, as the lowest tier
  (D13);
* **the title-term rarity** (WP-RANK, rule v2; `classify_title_term`): each
  term's document frequency over the Principal's visible messages, under the
  same `english` normalization as the match, classes it `distinctive` (in at
  most `DISTINCTIVE_TERM_MAX_PERCENT` percent of them, and in at least one),
  `common` (at most `COMMON_TERM_MAX_PERCENT` percent), `ubiquitous` (more)
  or `absent` (in none). Every class but `ubiquitous` is *counted*: a
  ubiquitous term is never asked and never matches, while an absent one is
  asked (it cannot match, but it keeps a title from being one-term);
* **the identifier inputs** (`select_context_identifiers`): the technical
  identifiers in the title, the prep head, the note head and the description
  (contract section 15, and the description by ruling Q2), each field scanned
  only to its first `IDENTIFIER_SCAN_CHARACTERS` characters (D14, stated by
  `scan_truncated`). The bare project-wide kinds `gmp` and `fpl` are never
  context inputs (D4). They are ordered by their first source (title, prep,
  notes, description), then `(kind, value)`, and at most
  `MAX_CONTEXT_IDENTIFIERS` are kept;
* **the ranking rule** (`RANKING_RULE`, WP5-2 V2-1): `meeting_context_rank_v2`,
  a seven-rung tier ladder over participants, identifiers or the Project
  number, and the title match strength (`TitleMatch`, `title_match_strength`;
  under title-terms rule v2: `strong` when a distinctive term matches together
  with another distinct counted term, or is the Meeting's only counted term;
  `weak` when counted terms match otherwise; `none` without a counted term).
  v1 was ruling D5's four tiers;
* **the automated senders** (`parse_automated_senders`, WP5-2 V2-2): the
  setting's exact addresses, case-folded; a message from one is demoted
  after every other, never hidden;
* **the history** (WP-SERIESCTX, rule `HISTORY_RULE`; `select_history`): a
  Meeting's earlier occurrences -- those of its series, and the past Meetings
  whose normalized title (`normalized_meeting_title`) equals its own and that
  share at least one of its non-self attendees (by Entity or by case-folded
  email) -- not cancelled, starting in the `HISTORY_LOOKBACK_DAYS` days
  before it and before the read instant; deduplicated, each under its
  strongest basis (`series` before `title_and_attendees`), newest first, at
  most `MAX_HISTORY_OCCURRENCES` kept with the total.

Pure: no IO, no clock (`now` is a parameter), no persistence.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from my_pa.domain.communications.identifiers import (
    IDENTIFIER_VERSION,
    IdentifierKind,
    TechnicalIdentifier,
    extract_identifiers,
)
from my_pa.domain.meeting.model import MeetingStatus

__all__ = [
    "COMMON_TERM_MAX_PERCENT",
    "COUNTED_TERM_CLASSES",
    "DEFAULT_LOOKBACK_DAYS",
    "DEFAULT_PER_MEETING_LIMIT",
    "DISTINCTIVE_TERM_MAX_PERCENT",
    "ENGLISH_STOP_WORDS",
    "EXCLUDED_IDENTIFIER_KINDS",
    "GENERIC_MEETING_TERMS",
    "HISTORY_EXCLUDED_STATUSES",
    "HISTORY_LOOKBACK_DAYS",
    "HISTORY_RULE",
    "HISTORY_TITLE_PREFIXES",
    "IDENTIFIER_SCAN_CHARACTERS",
    "MAX_AUTOMATED_SENDERS",
    "MAX_CONTEXT_IDENTIFIERS",
    "MAX_CONTEXT_MEETINGS",
    "MAX_HISTORY_OCCURRENCES",
    "MAX_LOOKBACK_DAYS",
    "MAX_PER_MEETING_LIMIT",
    "MAX_TITLE_TERMS",
    "RANKING_RULE",
    "TITLE_TERMS_RULE",
    "ContextIdentifier",
    "ContextIdentifiers",
    "ContextText",
    "ContextTextSource",
    "ContextWindow",
    "HistoryBasis",
    "HistorySelection",
    "HistoryTarget",
    "HistoryWindow",
    "PastOccurrence",
    "TitleMatch",
    "TitleTermClass",
    "classify_title_term",
    "history_window",
    "lookback_window",
    "normalized_meeting_title",
    "parse_automated_senders",
    "select_context_identifiers",
    "select_history",
    "title_match_strength",
    "title_terms",
]

# --------------------------------------------------------------------- bounds

#: Meetings per request (ruling D9: the contract value; the latency test also records 25).
MAX_CONTEXT_MEETINGS: Final = 10
DEFAULT_LOOKBACK_DAYS: Final = 14
MAX_LOOKBACK_DAYS: Final = 90
DEFAULT_PER_MEETING_LIMIT: Final = 15
MAX_PER_MEETING_LIMIT: Final = 50
#: Characters of each text field scanned for identifiers (ruling D14).
IDENTIFIER_SCAN_CHARACTERS: Final = 20_000
#: Identifier inputs per Meeting.
MAX_CONTEXT_IDENTIFIERS: Final = 20
#: Title terms per Meeting.
MAX_TITLE_TERMS: Final = 8

# --------------------------------------------------------------------- window

_SECOND: Final = timedelta(seconds=1)


def _floor_second(instant: datetime) -> datetime:
    return instant.replace(microsecond=0)


@dataclass(frozen=True, slots=True)
class ContextWindow:
    """One Meeting's lookback window, inclusive at both ends, in whole seconds."""

    start: datetime
    end: datetime
    clipped_to_now: bool


def lookback_window(start_at: datetime, lookback_days: int, now: datetime) -> ContextWindow:
    """The window of the `lookback_days` days before the Meeting starts, clipped at `now`.

    A Meeting that starts after `now` ends its window at `floor_s(now)`
    (`clipped_to_now`). One that starts more than the lookback after `now` has
    nothing before it yet: its window is the single instant `floor_s(now)`,
    never an inverted range.
    """
    if not 1 <= lookback_days <= MAX_LOOKBACK_DAYS:
        raise ValueError("lookback_days is out of bounds")
    anchor = _floor_second(start_at)
    read_at = _floor_second(now)
    end = min(anchor, read_at)
    start = min(anchor - timedelta(days=lookback_days), end)
    return ContextWindow(start=start, end=end, clipped_to_now=read_at < anchor)


# ---------------------------------------------------------------- title terms

#: The versioned title-terms rule an answer states (`versions.title_terms_rule`).
#: v2 (WP-RANK): the same terms, each classed by its rarity (`classify_title_term`),
#: and the title match strength decided by those classes (`title_match_strength`).
TITLE_TERMS_RULE: Final = "meeting_title_terms_v2"

#: Words that name the kind of meeting, not its subject (design section 3.10).
#: Closed and versioned with `TITLE_TERMS_RULE`.
GENERIC_MEETING_TERMS: Final = frozenset(
    {
        "agenda",
        "biweekly",
        "call",
        "catchup",
        "check",
        "checkin",
        "daily",
        "discussion",
        "external",
        "internal",
        "invite",
        "meeting",
        "meetings",
        "minutes",
        "monthly",
        "prep",
        "project",
        "recurring",
        "review",
        "standup",
        "status",
        "sync",
        "team",
        "teams",
        "touchbase",
        "update",
        "weekly",
        "zoom",
    }
)

#: The words of PostgreSQL 15's `tsearch_data/english.stop` (127): what
#: `to_tsvector('english', ...)` drops. Versioned with `TITLE_TERMS_RULE`.
ENGLISH_STOP_WORDS: Final = frozenset(
    (
        "i",
        "me",
        "my",
        "myself",
        "we",
        "our",
        "ours",
        "ourselves",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
        "he",
        "him",
        "his",
        "himself",
        "she",
        "her",
        "hers",
        "herself",
        "it",
        "its",
        "itself",
        "they",
        "them",
        "their",
        "theirs",
        "themselves",
        "what",
        "which",
        "who",
        "whom",
        "this",
        "that",
        "these",
        "those",
        "am",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "having",
        "do",
        "does",
        "did",
        "doing",
        "a",
        "an",
        "the",
        "and",
        "but",
        "if",
        "or",
        "because",
        "as",
        "until",
        "while",
        "of",
        "at",
        "by",
        "for",
        "with",
        "about",
        "against",
        "between",
        "into",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "to",
        "from",
        "up",
        "down",
        "in",
        "out",
        "on",
        "off",
        "over",
        "under",
        "again",
        "further",
        "then",
        "once",
        "here",
        "there",
        "when",
        "where",
        "why",
        "how",
        "all",
        "any",
        "both",
        "each",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "no",
        "nor",
        "not",
        "only",
        "own",
        "same",
        "so",
        "than",
        "too",
        "very",
        "s",
        "t",
        "can",
        "will",
        "just",
        "don",
        "should",
        "now",
    )
)

_WORD: Final = re.compile(r"[^\W_]+")


def title_terms(title: str) -> tuple[str, ...]:
    """The subject words of a Meeting title, at most `MAX_TITLE_TERMS` (unchanged in rule v2).

    Each term is the word as the title writes it (its first occurrence), and
    the server normalizes it (WP5-R1 F-6): the `english` configuration of the
    query lowers and stems each term exactly as it lowered and stemmed the
    stored text (`_title_tsquery_text`). Python normalizes nothing it sends:
    `casefold` would turn `Straße` into `strasse` and `ﬁnance` into
    `finance`, and `lower` writes a final capital sigma as the final small
    sigma (U+03C2) where the server writes the medial one (U+03C3) -- words
    the stored document does not hold. The generic and stop-word filters and
    the distinctness compare `str.lower()` forms; those lists are ASCII.
    """
    terms: list[str] = []
    seen: set[str] = set()
    for word in _WORD.findall(title):
        key = word.lower()
        if word.isdigit() or key in GENERIC_MEETING_TERMS or key in ENGLISH_STOP_WORDS:
            continue
        if key not in seen:
            seen.add(key)
            terms.append(word)
            if len(terms) == MAX_TITLE_TERMS:
                break
    return tuple(terms)


# ------------------------------------------------------------ title-term rarity

#: WP-RANK: a term in at most this percent of the Principal's visible messages
#: (and in at least one) is `distinctive`. Versioned with `TITLE_TERMS_RULE`.
DISTINCTIVE_TERM_MAX_PERCENT: Final = 2
#: WP-RANK: a term in more than `DISTINCTIVE_TERM_MAX_PERCENT` and at most this
#: percent is `common`; in more, `ubiquitous` (a company name in every
#: signature). Versioned with `TITLE_TERMS_RULE`.
COMMON_TERM_MAX_PERCENT: Final = 20


class TitleTermClass(StrEnum):
    """How rare a title term is among the Principal's visible messages (rule v2)."""

    DISTINCTIVE = "distinctive"
    COMMON = "common"
    UBIQUITOUS = "ubiquitous"
    #: In no visible message: it cannot match now, but it still counts (rarer
    #: than any distinctive term; a title's other term alone is not its whole).
    ABSENT = "absent"


#: The classes whose terms are asked and counted; a ubiquitous term never counts.
COUNTED_TERM_CLASSES: Final = frozenset(
    {TitleTermClass.DISTINCTIVE, TitleTermClass.COMMON, TitleTermClass.ABSENT}
)


def classify_title_term(frequency: int, total: int) -> TitleTermClass:
    """A term in `frequency` of the Principal's `total` visible messages, classed.

    The boundaries are inclusive and exact (integer arithmetic): a term in
    exactly 2% is distinctive, in exactly 20% common.
    """
    if frequency < 0 or total < frequency:
        raise ValueError("a document frequency is between 0 and the total")
    if frequency == 0:
        return TitleTermClass.ABSENT
    if frequency * 100 <= DISTINCTIVE_TERM_MAX_PERCENT * total:
        return TitleTermClass.DISTINCTIVE
    if frequency * 100 <= COMMON_TERM_MAX_PERCENT * total:
        return TitleTermClass.COMMON
    return TitleTermClass.UBIQUITOUS


# -------------------------------------------------------------------- ranking

#: The versioned ranking rule an answer states (`versions.ranking_rule`, WP5-2 V2-1).
RANKING_RULE: Final = "meeting_context_rank_v2"


class TitleMatch(StrEnum):
    """How strongly a message matches its Meeting's title terms (V2-1)."""

    STRONG = "strong"
    WEAK = "weak"
    NONE = "none"


def title_match_strength(matched: Collection[TitleTermClass], counted_terms: int) -> TitleMatch:
    """A message's title match under rule v2 (the candidate statement's SQL, stated in Python).

    `matched`: the classes of the distinct Meeting terms the message holds;
    `counted_terms`: how many distinct counted (every class but ubiquitous)
    terms the Meeting asks. Both count terms **after the server's `english`
    normalization**, as the candidate statement does: two spellings of one
    stem (`Mockup`, `mockups`) are one term, counted once, and a word the
    configuration drops (normalizes to no lexeme) is no term at all, so it does
    not count. A ubiquitous term never counts.
    `strong`: a distinctive term matched, with another distinct counted term
    or as the Meeting's only counted term. `weak`: counted terms matched
    otherwise (only common ones, or one distinctive of several). `none`:
    no counted term matched. (An absent term matches nothing when classed; one
    that a message gained since counts as a common one would.)
    """
    counted = [kind for kind in matched if kind in COUNTED_TERM_CLASSES]
    if not counted:
        return TitleMatch.NONE
    if TitleTermClass.DISTINCTIVE in counted and (len(counted) >= 2 or counted_terms == 1):
        return TitleMatch.STRONG
    return TitleMatch.WEAK


#: At most this many automated sender addresses (V2-2).
MAX_AUTOMATED_SENDERS: Final = 50
#: A syntactically valid address: ASCII, one `@`, a dotted domain, no space.
#: ASCII only, so that the stored (lower-cased) sender and the case-folded
#: setting agree exactly (`str.lower` and `str.casefold` differ only outside ASCII).
_AUTOMATED_ADDRESS: Final = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)


def parse_automated_senders(raw: str) -> tuple[str, ...]:
    """`MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS` as distinct case-folded addresses, sorted.

    Comma separated, blanks around an entry ignored; empty is none. Raises
    `ValueError` (never naming an address) for an empty entry, an entry that
    is not a syntactically valid ASCII address, or more than
    `MAX_AUTOMATED_SENDERS` entries.
    """
    if not raw.strip():
        return ()
    entries = [entry.strip() for entry in raw.split(",")]
    if len(entries) > MAX_AUTOMATED_SENDERS:
        raise ValueError(f"at most {MAX_AUTOMATED_SENDERS} automated senders")
    for entry in entries:
        if not entry.isascii() or _AUTOMATED_ADDRESS.fullmatch(entry) is None:
            raise ValueError("each automated sender is one ASCII email address")
    return tuple(sorted({entry.casefold() for entry in entries}))


# ---------------------------------------------------------------- identifiers


class ContextTextSource(StrEnum):
    """A Meeting text field scanned for identifiers, in the order they rank."""

    TITLE = "title"
    PREP = "prep"
    NOTES = "notes"
    DESCRIPTION = "description"


_SOURCE_ORDER: Final = tuple(ContextTextSource)

#: Project-wide kinds that would match most messages (ruling D4).
EXCLUDED_IDENTIFIER_KINDS: Final = frozenset({IdentifierKind.GMP, IdentifierKind.FPL})


@dataclass(frozen=True, slots=True)
class ContextText:
    """A text field as read for the identifier scan.

    `text` is at most `IDENTIFIER_SCAN_CHARACTERS` long when the reader caps it
    (`left(content, 20000)`); `truncated` says the stored field was longer.
    """

    text: str
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class ContextIdentifier:
    """One identifier input and the fields it was found in, in source order."""

    identifier: TechnicalIdentifier
    sources: tuple[ContextTextSource, ...]


@dataclass(frozen=True, slots=True)
class ContextIdentifiers:
    """A Meeting's identifier inputs and whether any field was scanned only in part."""

    identifiers: tuple[ContextIdentifier, ...]
    scan_truncated: bool


def select_context_identifiers(
    texts: Mapping[ContextTextSource, ContextText | None],
    *,
    version: str = IDENTIFIER_VERSION,
) -> ContextIdentifiers:
    """The identifier inputs of one Meeting (D4, D14; design section 3.4)."""
    found: dict[TechnicalIdentifier, list[ContextTextSource]] = {}
    truncated = False
    for source in _SOURCE_ORDER:
        text = texts.get(source)
        if text is None:
            continue
        scanned = text.text[:IDENTIFIER_SCAN_CHARACTERS]
        truncated = truncated or text.truncated or len(text.text) > IDENTIFIER_SCAN_CHARACTERS
        for identifier in extract_identifiers(scanned, version=version):
            if identifier.kind in EXCLUDED_IDENTIFIER_KINDS:
                continue
            found.setdefault(identifier, []).append(source)
    ranked = sorted(
        found.items(),
        key=lambda item: (_SOURCE_ORDER.index(item[1][0]), item[0].kind.value, item[0].value),
    )
    return ContextIdentifiers(
        identifiers=tuple(
            ContextIdentifier(identifier=identifier, sources=tuple(sources))
            for identifier, sources in ranked[:MAX_CONTEXT_IDENTIFIERS]
        ),
        scan_truncated=truncated,
    )


# -------------------------------------------------------------------- history

#: The versioned history rule an answer states (`versions.history_rule`, WP-SERIESCTX).
HISTORY_RULE: Final = "meeting_history_v1"
#: An occurrence starts at most this many days before the Meeting it is history of.
HISTORY_LOOKBACK_DAYS: Final = 180
#: Occurrences answered per Meeting, newest first (the rest only counted).
MAX_HISTORY_OCCURRENCES: Final = 3
#: An occurrence in one of these states is never history (a cancelled one has
#: nothing to build on). Versioned with `HISTORY_RULE`.
HISTORY_EXCLUDED_STATUSES: Final = frozenset({MeetingStatus.CANCELLED})
#: The leading title markers a calendar adds, dropped (any number of them, in
#: any case) before titles compare. Versioned with `HISTORY_RULE`.
HISTORY_TITLE_PREFIXES: Final = ("canceled:", "cancelled:", "updated:")

_TITLE_PREFIX: Final = re.compile(
    "|".join(re.escape(prefix) for prefix in HISTORY_TITLE_PREFIXES), re.IGNORECASE | re.ASCII
)


def normalized_meeting_title(title: str) -> str:
    """A title as history compares it: whitespace collapsed, leading markers dropped, case-folded.

    Every run of whitespace becomes one space and the ends are trimmed; then
    each leading `HISTORY_TITLE_PREFIXES` marker (ASCII, any case) is dropped
    with the space after it, repeatedly; then the rest is `casefold`ed. An
    empty result (a title of only markers) compares with nothing.
    """
    text = " ".join(title.split())
    while (found := _TITLE_PREFIX.match(text)) is not None:
        text = text[found.end() :].lstrip(" ")
    return text.casefold()


@dataclass(frozen=True, slots=True)
class HistoryWindow:
    """The start instants a Meeting's history is drawn from: `[start, until)`."""

    start: datetime
    until: datetime


def history_window(start_at: datetime, now: datetime) -> HistoryWindow:
    """`[start_at - HISTORY_LOOKBACK_DAYS, min(start_at, now))`: earlier, and already begun.

    An occurrence of an upcoming Meeting that is itself still to come is not
    history; nor is the Meeting itself (it does not start before itself).
    """
    until = min(start_at, now)
    return HistoryWindow(
        start=min(start_at - timedelta(days=HISTORY_LOOKBACK_DAYS), until), until=until
    )


class HistoryBasis(StrEnum):
    """Why an occurrence is history, strongest first; `none` for a Meeting without any."""

    SERIES = "series"
    TITLE_AND_ATTENDEES = "title_and_attendees"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class HistoryTarget:
    """What a Meeting asks its history with.

    `entity_ids` and `emails` are its active attendees' that are not the
    owner's own (an owner's address would match every same-titled Meeting);
    `emails` case-folded.
    """

    meeting_id: str
    meeting_series_id: str | None
    title_key: str
    window: HistoryWindow
    entity_ids: frozenset[str]
    emails: frozenset[str]


@dataclass(frozen=True, slots=True)
class PastOccurrence:
    """A candidate occurrence: a not-cancelled Meeting in the target's window.

    `entity_ids` and `emails` are its active attendees' (all of them).
    """

    meeting_id: str
    meeting_series_id: str | None
    title: str
    start_at: datetime
    entity_ids: frozenset[str]
    emails: frozenset[str]


@dataclass(frozen=True, slots=True)
class HistorySelection:
    basis: HistoryBasis
    occurrences: tuple[tuple[PastOccurrence, HistoryBasis], ...]
    total: int

    @property
    def truncated(self) -> bool:
        return self.total > len(self.occurrences)


def _occurrence_basis(target: HistoryTarget, candidate: PastOccurrence) -> HistoryBasis | None:
    if (
        target.meeting_series_id is not None
        and candidate.meeting_series_id == target.meeting_series_id
    ):
        return HistoryBasis.SERIES
    if (
        target.title_key
        and normalized_meeting_title(candidate.title) == target.title_key
        and (
            not target.entity_ids.isdisjoint(candidate.entity_ids)
            or not target.emails.isdisjoint(email.casefold() for email in candidate.emails)
        )
    ):
        return HistoryBasis.TITLE_AND_ATTENDEES
    return None


def select_history(
    target: HistoryTarget, candidates: Collection[PastOccurrence]
) -> HistorySelection:
    """A Meeting's history among `candidates` (the not-cancelled Meetings of its window).

    Each distinct candidate other than the Meeting itself, under its strongest
    basis; newest first (`start_at` descending, then `meeting_id`), at most
    `MAX_HISTORY_OCCURRENCES`; the answer's basis is the strongest of all
    matched (not only of those kept).
    """
    found: dict[str, tuple[PastOccurrence, HistoryBasis]] = {}
    for candidate in candidates:
        if candidate.meeting_id == target.meeting_id or candidate.meeting_id in found:
            continue
        basis = _occurrence_basis(target, candidate)
        if basis is not None:
            found[candidate.meeting_id] = (candidate, basis)
    ordered = sorted(found.values(), key=lambda item: item[0].meeting_id)
    ordered.sort(key=lambda item: item[0].start_at, reverse=True)
    bases = {basis for _, basis in ordered}
    strongest = next((basis for basis in HistoryBasis if basis in bases), HistoryBasis.NONE)
    return HistorySelection(
        basis=strongest, occurrences=tuple(ordered[:MAX_HISTORY_OCCURRENCES]), total=len(ordered)
    )
