"""The MasterFormat reference catalog for native classification, the pure half (WP-NIX-5).

Owner direction (2026-12-23): CSI classification is *programmatic and model
validated against the available codes and their descriptions*, held in database
tables the worker and the models consult. Before this, any six digits in a
folder or file name whose first pair was a division were taken for a section,
so dates ("Rec'd 11.12.25", "Package_071526", "5.28.2026 Drawings") became
CSI values.

**The catalog** (`CsiCatalog`) is one edition of MasterFormat (code, title,
level 1-5, division and division title), loaded by the operator into
`knowledge.masterformat_editions` / `knowledge.masterformat_codes` from the
owner's file (`parse_catalog_csv`). The code list itself is never in the
repository. A code is `NN NN NN` (levels 1-4) or `NN NN NN.NN` (level 5); every row
is held, and classification values use the level 1-4 form.

**Programmatic rules** (`path_candidates`). A number in a path segment becomes
a *verified* CSI value only when its code exists in the catalog **and** the
segment corroborates it:

* `dotted`: the section spelling `NN.NNNN` (`05.4400 - Metal Trusses`,
  `Alina - 520-05.4400-1 ...`);
* `prefixed`: a cue directly before it (`Div`, `Division`, `Section`, `Spec`,
  `Submittal #`, `Sub`, `#`, `CSI`);
* `titled`: a word of the code's own title, stemmed, after the number
  (`09 20 00 Plaster and Gypsum Board`, `23 00 00 HVAC SCOPE SHEET`);
* `division`: `Div NN` alone names the division (`NN 00 00`).

Dates do use those spellings ("Drawings 12.2126", "Meeting 06.2023",
"Submittal 12.21.26", "Submittal 251221"). WP-NIX-5b: a dotted or prefixed
number that also reads as a plausible date (`reads_as_date`: MMDDYY, YYMMDD or
MM.YYYY, years 2000-2039 / 1990-2039) is verified only when a word of its
code's title follows it, as `titled` is; otherwise it is a candidate. That
costs a real code that looks like a date ("Submittal 08 14 16"): the model
stage confirms it.

A code that exists but is not corroborated is a *candidate* only: it is never a
value by itself and is offered to the model stage to confirm or reject. A
number whose code does not exist is nothing. With no catalog loaded, no CSI
value is produced at all.

**Model reference** (`shortlist`). The model is shown the candidates plus the
catalog entries whose titles share the most stemmed words with the passages it
is shown, so it can name a section the document describes but does not number.
Its answer is kept only when the code exists in the catalog and the cited
passages print the number or carry the title's words (`title_supported`).

Nothing here reads a file, the database or a model.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Final

__all__ = [
    "CATALOG_COLUMNS",
    "MAX_SHORTLIST",
    "PHRASE_EXCLUDED_DIVISIONS",
    "CatalogError",
    "CsiCandidate",
    "CsiCatalog",
    "CsiEntry",
    "PhraseHit",
    "Tier",
    "parse_catalog_csv",
    "path_candidates",
    "phrase_hits",
    "reads_as_date",
    "stems",
    "title_supported",
]

#: The owner's file's header, in order.
CATALOG_COLUMNS: Final = ("Code", "Title", "Level", "Division", "Division_Title")
#: The most catalog entries one model prompt is shown.
MAX_SHORTLIST: Final = 12
#: WP-NIX-7c: divisions whose titles are never matched as phrases in running
#: text: procurement (00) and general requirements (01) name project
#: administration ("Submittal Procedures", "Temporary Facilities") that nearly
#: every document mentions, so their words say nothing about a trade.
PHRASE_EXCLUDED_DIVISIONS: Final = frozenset({"00", "01"})
#: A title is a phrase to match only with at least this many words.
MIN_PHRASE_WORDS: Final = 2
#: The fewest entries a loaded edition may hold (a truncated file is refused).
MIN_ENTRIES: Final = 30

_CODE: Final = re.compile(r"^(\d{2}) (\d{2}) (\d{2})(?:\.(\d{2}))?$")
_EDITION: Final = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")
_STOP: Final = frozenset(
    {"and", "the", "for", "with", "other", "general", "systems", "system", "work", "requirements"}
)
_WORD: Final = re.compile(r"[a-z]{3,}")
_SUFFIX: Final = re.compile(r"(?:ies|es|s|ing|ed)$")

#: `NN.NNNN` with an optional `.NN`: a section spelling no date uses.
_DOTTED: Final = re.compile(r"(?<![\d.])(\d{2})\.(\d{2})(\d{2})(?:\.\d{2})?(?!\d)")
#: `NN NN NN` / `NNNNNN` / `NN_NN_NN`, never glued to more digits, dots, dashes or slashes.
_SPACED: Final = re.compile(r"(?<![\d.\-/])(\d{2})[ _]?(\d{2})[ _]?(\d{2})(?!\d)")
_CUE: Final = r"(?:div(?:ision)?|section|sect|spec|sub(?:mittal)?\s*#?|#|csi)\.?\s*#?\s*"
#: A cue directly before the number.
_PREFIXED: Final = re.compile(
    r"(?i)(?<![a-z0-9])" + _CUE + r"(\d{2})[ .]?(\d{2})[ .]?(\d{2})(?!\d)"
)
#: `Div NN` naming a division alone (no section digits follow).
_DIVISION: Final = re.compile(r"(?i)(?<![a-z])div(?:ision)?\.?\s*(\d{2})(?![\d .]*\d)")


class CatalogError(ValueError):
    """The owner's file is not a usable catalog. The message is a closed code."""


class Tier(StrEnum):
    """How a path segment corroborates a code that exists in the catalog."""

    DOTTED = "dotted"
    PREFIXED = "prefixed"
    TITLED = "titled"
    DIVISION = "division"
    #: Exists, uncorroborated: offered to the model, never a value by itself.
    CANDIDATE = "candidate"


@dataclass(frozen=True, slots=True)
class CsiEntry:
    """One MasterFormat entry."""

    code: str
    title: str
    level: int
    division: str
    division_title: str


@dataclass(frozen=True, slots=True)
class PhraseHit:
    """One catalog title printed, word for word, in running text."""

    code: str
    #: Where the phrase stands in the text it was found in.
    start: int
    end: int


#: A word of a title or of running text, for phrase matching: letters and digits.
_PHRASE_WORD: Final = re.compile(r"[a-z0-9]+")


def _phrase_words(text: str) -> list[re.Match[str]]:
    return list(_PHRASE_WORD.finditer(text.lower()))


@dataclass(frozen=True, slots=True)
class CsiCandidate:
    """One code read from a path segment, with how the segment supports it."""

    code: str
    tier: Tier
    segment: str
    start: int
    end: int

    @property
    def verified(self) -> bool:
        return self.tier is not Tier.CANDIDATE


def stems(text: str) -> frozenset[str]:
    """The lower-cased, lightly stemmed content words of `text` (3+ letters, no stopwords)."""
    return frozenset(_stem(word) for word in _WORD.findall(text.lower()) if word not in _STOP)


def _stem(word: str) -> str:
    """`tiling`/`tile` -> `til`, `storefronts` -> `storefront`: suffix, then a final `e`."""
    root = _SUFFIX.sub("", word)
    return root[:-1] if len(root) > 3 and root.endswith("e") else root


def _normalized(code: str) -> str | None:
    match = _CODE.match(code)
    return " ".join(match.group(1, 2, 3)) if match else None


@dataclass(frozen=True, slots=True)
class CsiCatalog:
    """One loaded MasterFormat edition, indexed for lookup and title matching."""

    edition: str
    source_sha256: str
    entries: Mapping[str, CsiEntry]
    _index: Mapping[str, frozenset[str]] = field(repr=False, compare=False)
    _stems: Mapping[str, frozenset[str]] = field(repr=False, compare=False)
    #: WP-NIX-7c: a title's words (lower case, in order) -> its code, for the
    #: titles `phrases` may match (`MIN_PHRASE_WORDS`, levels 2-5, divisions
    #: outside `PHRASE_EXCLUDED_DIVISIONS`); a title shared by codes keeps the
    #: least specific code.
    _phrases: Mapping[tuple[str, ...], str] = field(
        default_factory=lambda: MappingProxyType({}), repr=False, compare=False
    )

    @classmethod
    def of(cls, edition: str, source_sha256: str, entries: Iterable[CsiEntry]) -> CsiCatalog:
        by_code = {entry.code: entry for entry in entries}
        index: dict[str, set[str]] = {}
        title_stems: dict[str, frozenset[str]] = {}
        for code, entry in by_code.items():
            words = stems(entry.title)
            title_stems[code] = words
            for word in words:
                index.setdefault(word, set()).add(code)
        phrases: dict[tuple[str, ...], str] = {}
        for code in sorted(by_code, key=lambda c: (by_code[c].level, c)):
            entry = by_code[code]
            phrase = tuple(match.group(0) for match in _phrase_words(entry.title))
            if (
                entry.level > 1
                and entry.division not in PHRASE_EXCLUDED_DIVISIONS
                and len(phrase) >= MIN_PHRASE_WORDS
                and len(title_stems[code]) >= MIN_PHRASE_WORDS
            ):
                phrases.setdefault(phrase, code)
        return cls(
            edition,
            source_sha256,
            MappingProxyType(by_code),
            MappingProxyType({word: frozenset(codes) for word, codes in index.items()}),
            MappingProxyType(title_stems),
            MappingProxyType(phrases),
        )

    @property
    def divisions(self) -> frozenset[str]:
        return frozenset(entry.division for entry in self.entries.values())

    def get(self, code: str) -> CsiEntry | None:
        """The entry for `code`; an unknown level 5 code falls back to its level 1-4 parent."""
        exact = self.entries.get(code.strip())
        if exact is not None:
            return exact
        normalized = _normalized(code.strip())
        return None if normalized is None else self.entries.get(normalized)

    def title_stems(self, code: str) -> frozenset[str]:
        return self._stems.get(code, frozenset())

    def shortlist(self, text: str, *, limit: int = MAX_SHORTLIST) -> tuple[CsiEntry, ...]:
        """The entries whose titles share the most stemmed words with `text`.

        Two shared words at least, or one for a one-word title; ties prefer the
        more specific level, then the code. Level 1 (whole divisions) is left
        out: a division is only ever read where it is printed.
        """
        words = stems(text)
        scores: Counter[str] = Counter()
        for word in words:
            for code in self._index.get(word, ()):
                scores[code] += 1
        kept = [
            code
            for code, score in scores.items()
            if self.entries[code].level > 1
            and score >= min(2, len(self._stems[code]))
            and score > 0
        ]
        kept.sort(
            key=lambda code: (
                -scores[code] / max(1, len(self._stems[code])),
                -scores[code],
                -self.entries[code].level,
                code,
            )
        )
        return tuple(self.entries[code] for code in kept[:limit])


def phrase_hits(catalog: CsiCatalog, text: str) -> tuple[PhraseHit, ...]:
    """Every catalog title printed word for word in `text` (WP-NIX-7c).

    Words are compared in lower case, ignoring punctuation between them, so
    "Cast-in-Place Concrete" matches "cast in place concrete". At each word the
    longest title wins and the scan continues after it, so "Gypsum Board
    Assemblies" is not also counted as "Gypsum Board".
    """
    phrases = catalog._phrases
    if not phrases:
        return ()
    longest = max(len(words) for words in phrases)
    firsts = {words[0] for words in phrases}
    words = _phrase_words(text)
    hits: list[PhraseHit] = []
    position = 0
    while position < len(words):
        found = None
        if words[position].group(0) not in firsts:
            position += 1
            continue
        for size in range(min(longest, len(words) - position), MIN_PHRASE_WORDS - 1, -1):
            key = tuple(match.group(0) for match in words[position : position + size])
            code = phrases.get(key)
            if code is not None:
                found = (code, size)
                break
        if found is None:
            position += 1
            continue
        code, size = found
        hits.append(PhraseHit(code, words[position].start(), words[position + size - 1].end()))
        position += size
    return tuple(hits)


def title_supported(catalog: CsiCatalog, code: str, text: str) -> bool:
    """Whether `text` carries the code's title: all its words, or at least two."""
    wanted = catalog.title_stems(code)
    if not wanted:
        return False
    shared = len(wanted & stems(text))
    return shared >= min(2, len(wanted))


_DAYS: Final = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
#: Two-digit years read as 2000-2039; four-digit years 1990-2039.
_LATEST_YY: Final = 39


def _day(month: int, day: int) -> bool:
    return 1 <= month <= 12 and 1 <= day <= _DAYS[month - 1]


def reads_as_date(first: str, second: str, third: str) -> bool:
    """Whether the pairs `first second third` also read as a plausible date:
    MMDDYY, YYMMDD, or MM.YYYY (month, then a year 1990-2039)."""
    a, b, c = int(first), int(second), int(third)
    if c <= _LATEST_YY and _day(a, b):  # MM DD YY
        return True
    if a <= _LATEST_YY and _day(b, c):  # YY MM DD
        return True
    year = b * 100 + c
    return 1 <= a <= 12 and 1990 <= year <= 2000 + _LATEST_YY  # MM.YYYY


def path_candidates(catalog: CsiCatalog, segments: Sequence[str]) -> tuple[CsiCandidate, ...]:
    """Every code the segments name, verified or candidate (module docstring), once per code."""
    found: dict[str, CsiCandidate] = {}

    def add(code: str, tier: Tier, segment: str, start: int, end: int) -> None:
        entry = catalog.entries.get(code)
        if entry is None:
            return
        current = found.get(code)
        if current is None or (not current.verified and tier is not Tier.CANDIDATE):
            found[code] = CsiCandidate(code, tier, segment, start, end)

    def spelled(
        pairs: tuple[str, str, str], tier: Tier, segment: str, span: tuple[int, int]
    ) -> None:
        """A dotted or prefixed number: a candidate when it reads as a date and no
        word of its code's title follows it (WP-NIX-5b, module docstring)."""
        code = " ".join(pairs)
        if reads_as_date(*pairs) and not catalog.title_stems(code) & stems(segment[span[1] :]):
            tier = Tier.CANDIDATE
        add(code, tier, segment, *span)

    divisions = catalog.divisions
    for segment in segments:
        for match in _DOTTED.finditer(segment):
            spelled((match[1], match[2], match[3]), Tier.DOTTED, segment, match.span())
        for match in _PREFIXED.finditer(segment):
            spelled((match[1], match[2], match[3]), Tier.PREFIXED, segment, match.span())
        for match in _SPACED.finditer(segment):
            code = " ".join(match.groups())
            after = stems(segment[match.end() :])
            tier = Tier.TITLED if catalog.title_stems(code) & after else Tier.CANDIDATE
            add(code, tier, segment, *match.span())
        for match in _DIVISION.finditer(segment):
            if match.group(1) in divisions:
                add(f"{match.group(1)} 00 00", Tier.DIVISION, segment, *match.span())
    return tuple(sorted(found.values(), key=lambda c: (not c.verified, c.code)))


def parse_catalog_csv(raw: bytes, edition: str) -> CsiCatalog:
    """Validate the owner's file and build the catalog, or raise `CatalogError` (a closed code).

    The header must be `CATALOG_COLUMNS`; every code `NN NN NN[.NN]`, unique,
    its division its first pair; level 1-5 (level 5 exactly the `.NN` codes);
    title and division title not blank. Every row is kept (level 5 too);
    classification values use the level 1-4 code.
    """
    if not _EDITION.match(edition):
        raise CatalogError("edition_invalid")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CatalogError("not_utf8") from None
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None or tuple(cell.strip() for cell in header) != CATALOG_COLUMNS:
        raise CatalogError("header_mismatch")
    entries: list[CsiEntry] = []
    seen: set[str] = set()
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if len(row) != len(CATALOG_COLUMNS):
            raise CatalogError("row_shape")
        code, title, level_text, division, division_title = (cell.strip() for cell in row)
        match = _CODE.match(code)
        if match is None:
            raise CatalogError("code_invalid")
        if code in seen:
            raise CatalogError("code_duplicate")
        seen.add(code)
        if not level_text.isdigit() or not 1 <= int(level_text) <= 5:
            raise CatalogError("level_invalid")
        level = int(level_text)
        if (level == 5) != (match.group(4) is not None):
            raise CatalogError("level_invalid")
        if division != match.group(1):
            raise CatalogError("division_mismatch")
        if not title or not division_title:
            raise CatalogError("title_blank")
        entries.append(CsiEntry(code, title, level, division, division_title))
    if len(entries) < MIN_ENTRIES:
        raise CatalogError("too_few_entries")
    return CsiCatalog.of(edition, hashlib.sha256(raw).hexdigest(), entries)
