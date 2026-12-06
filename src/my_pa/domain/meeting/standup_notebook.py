"""WP-SUS-2: the standup notebook transcription, parsed into rows, and title matching.

Pure and standard-library only: no file is read and nothing persists here. The
input is the text of one notebook transcription (`<date>-tbr-standup.transcription.md`
in the files workspace's annotated-notebook folder): a Markdown document with one
`## Page N — <Member>` heading per handwritten page, `### <Section>` headings
inside it (`Weekly objectives`, `Daily objectives`, `Notes`, `Open action items`)
and one bullet per transcribed row:

```text
- Row 01 · `OBS-0101-AB-01`: (checkbox only) | BLOCKED: no | DONE: yes | CANCEL: no
  | Confidence: high
- Row +01 · TBRR: Pump Room ATP | BLOCKED: no | DONE: no | CANCEL: no | Confidence: high
- Row 03: Today — printed reference: Elevator CO | BLOCKED: no | DONE: no | CANCEL: no
```

A row names a list item by its key (in backticks), or carries a handwritten title
(an item written in by hand, often with a project prefix such as `TBRR:`), or is a
note. `(checkbox only)` is no text. A `— printed reference: X` tail names a printed
item by its title. The three flags and the confidence are read from the row's end,
so a `|` inside the text is kept.

**Tolerant by rule.** The parser never raises on content: a line that is not a row
is ignored, a row before any page heading has no member, an unknown flag spelling
reads as `no`, a key `is_valid_item_key` refuses is no key, and reading stops after
`MAX_ROWS` rows. Every text is stripped and cut to `MAX_ROW_TEXT_CHARS`.

**Matching** (`title_match_score`, `same_person`). Titles are compared after
normalisation (a leading project prefix removed, case folded, every run of
characters outside letters and digits one space): the larger of the character
sequence ratio and the token Dice coefficient. A person is the same when the
family names agree and the given names agree or one is a shortening of the other
(`Bella` / `Isabella`).
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from my_pa.domain.meeting.standup_list import is_valid_item_key

__all__ = [
    "MAX_NOTEBOOK_CHARS",
    "MAX_ROWS",
    "MAX_ROW_TEXT_CHARS",
    "NOTEBOOK_PARSER_VERSION",
    "NotebookRow",
    "NotebookSection",
    "ProjectVocabulary",
    "is_notebook_transcription_name",
    "normalise_title",
    "parse_notebook",
    "parse_project_map",
    "same_person",
    "split_project_prefix",
    "title_match_score",
]

#: The rules' version (part of a signal run's idempotency key).
NOTEBOOK_PARSER_VERSION: Final = "standup_notebook_v1"
#: The longest transcription read, in characters.
MAX_NOTEBOOK_CHARS: Final = 512 * 1024
#: The most rows read from one transcription.
MAX_ROWS: Final = 2000
#: The longest row text kept.
MAX_ROW_TEXT_CHARS: Final = 500

_PAGE: Final = re.compile(
    r"\A##\s+Page\s+(?P<page>\d{1,4})\s*(?:[\u2014\u2013-]+\s*(?P<member>.+?))?\s*\Z"
)
_OTHER_H2: Final = re.compile(r"\A##\s")
_SECTION: Final = re.compile(r"\A###\s+(?P<name>.+?)\s*\Z")
_ROW: Final = re.compile(r"\A[-*]\s+Row\s+(?P<label>\+?\d{1,3})\s*(?P<rest>.*)\Z")
_FLAGS: Final = re.compile(
    r"\A(?P<body>.*?)\s*\|\s*BLOCKED:\s*(?P<blocked>\w+)\s*\|\s*DONE:\s*(?P<done>\w+)"
    r"\s*\|\s*CANCEL:\s*(?P<cancel>\w+)\s*(?:\|\s*Confidence:\s*(?P<confidence>\w+)\s*)?\Z",
    re.IGNORECASE,
)
_KEYED: Final = re.compile(r"\A`(?P<key>[^`]{1,80})`\s*:?\s*(?P<text>.*)\Z")
_PRINTED: Final = re.compile(
    r"\s*[\u2014\u2013-]+\s*printed reference:\s*(?P<ref>.+)\Z", re.IGNORECASE
)
_CHECKBOX_ONLY: Final = "(checkbox only)"
_PREFIX: Final = re.compile(r"\A(?P<code>[A-Za-z]{2,6})\s*:\s*(?P<rest>.+)\Z")
_NOT_ALNUM: Final = re.compile(r"[^0-9a-z]+")
_TRANSCRIPTION_NAME: Final = re.compile(r"\A[^/]*stand[-_ ]?up[^/]*\.transcription\.md\Z", re.I)
_CONFIDENCES: Final = frozenset({"high", "medium", "low"})


class NotebookSection(StrEnum):
    """The section of a page a row is in (closed; anything else is `other`)."""

    WEEKLY = "weekly_objectives"
    DAILY = "daily_objectives"
    NOTES = "notes"
    OPEN_ACTIONS = "open_action_items"
    OTHER = "other"


_SECTIONS: Final[Mapping[str, NotebookSection]] = {
    "weeklyobjectives": NotebookSection.WEEKLY,
    "dailyobjectives": NotebookSection.DAILY,
    "notes": NotebookSection.NOTES,
    "openactionitems": NotebookSection.OPEN_ACTIONS,
}


@dataclass(frozen=True, slots=True)
class NotebookRow:
    """One transcribed row: where it is, what it names and its three checkboxes."""

    row_no: int
    page: int | None
    label: str
    section: NotebookSection
    item_key: str | None
    member: str | None = field(default=None, repr=False)
    text: str | None = field(default=None, repr=False)
    printed_reference: str | None = field(default=None, repr=False)
    blocked: bool = False
    done: bool = False
    cancel: bool = False
    confidence: str | None = None

    @property
    def locator(self) -> str:
        """A citation: page, section and row label (`p5/daily_objectives/+01`)."""
        page = f"p{self.page}" if self.page is not None else "p?"
        return f"{page}/{self.section.value}/{self.label}"


def is_notebook_transcription_name(name: str) -> bool:
    """A standup notebook transcription file: `*standup*.transcription.md`, case ignored."""
    return bool(_TRANSCRIPTION_NAME.match(name))


def _clean(text: str) -> str | None:
    value = " ".join(unicodedata.normalize("NFC", text).replace("\x00", "").split())
    if not value or value.lower() == _CHECKBOX_ONLY:
        return None
    return value[:MAX_ROW_TEXT_CHARS]


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"yes", "y", "true", "x"}


def _row(
    match: re.Match[str],
    row_no: int,
    page: int | None,
    member: str | None,
    section: NotebookSection,
) -> NotebookRow | None:
    flags = _FLAGS.match(match.group("rest").strip())
    if flags is None:
        return None
    body = flags.group("body").strip()
    if body.startswith("·") or body.startswith(":"):
        body = body[1:].strip()
    key: str | None = None
    keyed = _KEYED.match(body)
    if keyed is not None:
        candidate = keyed.group("key").strip()
        key = candidate if is_valid_item_key(candidate) else None
        body = keyed.group("text")
    printed: str | None = None
    tail = _PRINTED.search(body)
    if tail is not None:
        printed = _clean(tail.group("ref"))
        body = body[: tail.start()]
    confidence = (flags.group("confidence") or "").lower() or None
    return NotebookRow(
        row_no=row_no,
        page=page,
        label=match.group("label"),
        section=section,
        item_key=key,
        member=member,
        text=_clean(body),
        printed_reference=printed,
        blocked=_flag(flags.group("blocked")),
        done=_flag(flags.group("done")),
        cancel=_flag(flags.group("cancel")),
        confidence=confidence if confidence in _CONFIDENCES else None,
    )


def parse_notebook(text: str) -> tuple[NotebookRow, ...]:
    """Every row of one transcription, in document order (see the module docstring)."""
    rows: list[NotebookRow] = []
    page: int | None = None
    member: str | None = None
    section = NotebookSection.OTHER
    for raw in text[:MAX_NOTEBOOK_CHARS].splitlines():
        line = raw.strip()
        if not line:
            continue
        heading = _PAGE.match(line)
        if heading is not None:
            page = int(heading.group("page"))
            member = _clean(heading.group("member") or "")
            section = NotebookSection.OTHER
            continue
        if _OTHER_H2.match(line):
            page, member, section = None, None, NotebookSection.OTHER
            continue
        named = _SECTION.match(line)
        if named is not None:
            section = _SECTIONS.get(
                _NOT_ALNUM.sub("", named.group("name").lower()), NotebookSection.OTHER
            )
            continue
        matched = _ROW.match(line)
        if matched is None or page is None:
            continue
        row = _row(matched, len(rows) + 1, page, member, section)
        if row is not None:
            rows.append(row)
            if len(rows) >= MAX_ROWS:
                break
    return tuple(rows)


# --- titles and people -------------------------------------------------------------


def split_project_prefix(title: str) -> tuple[str | None, str]:
    """A leading project code (`TBRR: Fire Sprinklers` -> `("TBRR", "Fire Sprinklers")`)."""
    match = _PREFIX.match(title.strip())
    if match is None:
        return None, title.strip()
    return match.group("code").upper(), match.group("rest").strip()


def normalise_title(title: str | None) -> str:
    """Case folded, project prefix removed, every non-alphanumeric run one space."""
    if not title:
        return ""
    _, rest = split_project_prefix(unicodedata.normalize("NFKC", title))
    return " ".join(_NOT_ALNUM.sub(" ", rest.casefold()).split())


def title_match_score(left: str | None, right: str | None) -> float:
    """0..1: the larger of the sequence ratio and the token Dice coefficient."""
    a, b = normalise_title(left), normalise_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    ta, tb = set(a.split()), set(b.split())
    dice = 2 * len(ta & tb) / (len(ta) + len(tb))
    return max(ratio, dice)


def _name_tokens(name: str | None) -> list[str]:
    return normalise_title(name).split() if name else []


def same_person(left: str | None, right: str | None) -> bool:
    """Same family name, and the same given name or one a shortening of the other."""
    a, b = _name_tokens(left), _name_tokens(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < 2 or len(b) < 2 or a[-1] != b[-1]:
        return False
    first_a, first_b = a[0], b[0]
    return (
        first_a.startswith(first_b)
        or first_b.startswith(first_a)
        or first_a.endswith(first_b)
        or first_b.endswith(first_a)
    )


# --- project vocabulary -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProjectVocabulary:
    """The list's project labels and the codes and words that name each one.

    A term names its label when a title starts with `<term>:` (a project code) or
    holds the term as a whole word, case ignored. The labels are the list's own
    vocabulary (what the client writes in the Project column), so a suggestion is
    one the client can apply as is.
    """

    terms: Mapping[str, tuple[str, ...]]

    def label_of(self, *texts: str | None) -> str | None:
        """The one label the texts name (a prefix code first), or `None` (none or several)."""
        for text in texts:
            code, _ = split_project_prefix(text or "")
            if code is None:
                continue
            found = {label for label, terms in self.terms.items() if code in _codes(terms)}
            if len(found) == 1:
                return next(iter(found))
        words = set(" ".join(normalise_raw(text) for text in texts if text).split())
        found = {
            label
            for label, terms in self.terms.items()
            if any(_word_hit(term, words) for term in terms)
        }
        return next(iter(found)) if len(found) == 1 else None


def normalise_raw(text: str) -> str:
    """Case folded, every non-alphanumeric run one space (no prefix removed)."""
    return " ".join(_NOT_ALNUM.sub(" ", unicodedata.normalize("NFKC", text).casefold()).split())


def _codes(terms: Sequence[str]) -> set[str]:
    return {term.upper() for term in terms}


def _word_hit(term: str, words: set[str]) -> bool:
    parts = normalise_raw(term).split()
    return bool(parts) and all(part in words for part in parts)


def parse_project_map(spec: str) -> ProjectVocabulary:
    """`Label=term|term;Label=term` into a vocabulary; blank parts are ignored.

    Raises `ValueError` for a part without `=` or a label with no term.
    """
    terms: dict[str, tuple[str, ...]] = {}
    for part in spec.split(";"):
        if not part.strip():
            continue
        label, sep, values = part.partition("=")
        listed = tuple(value.strip() for value in values.split("|") if value.strip())
        if not sep or not label.strip() or not listed:
            raise ValueError("a project map entry is Label=term|term")
        terms[" ".join(label.split())] = listed
    return ProjectVocabulary(terms=terms)
