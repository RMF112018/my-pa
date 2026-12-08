"""WP-SUS-2: the standup notebook transcription, parsed into rows, and title matching.

Pure and standard-library only: no file is read and nothing persists here. The
input is the text of one notebook transcription (`<date>-tbr-standup.transcription.md`
in the files workspace's annotated-notebook folder): a Markdown document with one
`## Page N — <Member>` heading per handwritten page (also `## Page N: <Member>`,
`## Page N of M — <Member>`, `## Page N (<Member>)` and `# Page N — <Member>`; a
`(continued)` page keeps the member of the page before), `### <Section>` headings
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

**The person-page layout** (`standup_notebook_v2`). A transcription may instead carry
one `## <Member> \u2014 page N` heading per handwritten page (no `### <Section>`
headings) and one bullet per row, with the printed item key and title as context and a
mark at the end:

```text
- 02 \u00b7 `TBR-ST-0001` \u00b7 Pump room ATP review \u00b7 **DONE \u2713**
- 04 \u00b7 `TBR-ST-0002` \u00b7 Fence permit: Due 12/9/26
  - an indented sub-bullet continues the row
- 01: Call the glazier (no key: a handwritten row)
```

`**DONE ...**`, `**BLOCKED ...**` and `**CANCEL ...**` are the three marks; `[?]` marks
an uncertain reading (the row's confidence reads `medium`, else `high`). A keyed row's
text still begins with the printed title (`NotebookRow.title_in_text`; `strip_title`
removes it once the item is known, so only the handwriting is left as ink). A keyless
row is a Notes row: a new item only when it reads as an action. A page of this layout
that yields no row is counted by the caller (`notebook_no_rows`), never silent.

**Tolerant by rule.** The parser never raises on content: a line that is not a row
is ignored, a row wrapped over up to `MAX_CONTINUATION_LINES` following lines (that
are not themselves a bullet or a heading) is read whole, a flag or confidence value
is read by its first word (`yes (faint)` is yes), an unknown flag spelling reads as
`no`, a key `is_valid_item_key` refuses is no key, and reading stops after
`MAX_ROWS` rows. Every text is
stripped and cut to `MAX_ROW_TEXT_CHARS`. A row-like line that still cannot be
read (no flags, or before any page) is counted (`NotebookParse.unparsed`), never
guessed.

**Matching** (`title_match_score`, `best_title_match`, `same_person`). Titles are
compared after normalisation (a leading project prefix removed, Unicode
compatibility-decomposed with its accents dropped, case folded, every run of
non-word characters one space, in any script). Two titles whose number tokens
differ never match (`Unit 401` / `Unit 402`); otherwise the shorter title's
content words (stop words aside) must appear as one contiguous run in the
longer's, a word matching when it is equal or a near spelling of three letters or
more (`Fence permit` / `Fence permit to city`, not `Pool permit` / `Pool heater
permit`), unless the two whole titles are near spellings of each other. The score
is then the larger of the character sequence ratio and the word Dice coefficient.
`best_title_match` takes the best candidate only when it clears the threshold
and leads the runner-up by `MATCH_MARGIN`. A person is the same when every name
token agrees exactly: first and family name, or a lone given name against a
full name's first (`Bobby` / `Bobby Fetting`); never a prefix or a suffix (`Jo` is
not `John`, `Ann` is not `Joann`).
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
    "MATCH_MARGIN",
    "MAX_CONTINUATION_LINES",
    "MAX_NOTEBOOK_CHARS",
    "MAX_ROWS",
    "MAX_ROW_TEXT_CHARS",
    "NOTEBOOK_PARSER_VERSION",
    "NotebookParse",
    "NotebookRow",
    "NotebookSection",
    "ProjectVocabulary",
    "best_title_match",
    "is_notebook_transcription_name",
    "looks_like_action",
    "name_tokens",
    "normalise_title",
    "parse_notebook",
    "parse_project_map",
    "read_notebook",
    "same_person",
    "split_project_prefix",
    "strip_title",
    "title_match_score",
]

#: The rules' version (part of a signal run's idempotency key).
NOTEBOOK_PARSER_VERSION: Final = "standup_notebook_v2"
#: The longest transcription read, in characters.
MAX_NOTEBOOK_CHARS: Final = 512 * 1024
#: The most rows read from one transcription.
MAX_ROWS: Final = 2000
#: The longest row text kept.
MAX_ROW_TEXT_CHARS: Final = 500
#: The most lines a wrapped row may continue over.
MAX_CONTINUATION_LINES: Final = 3
#: How far the best title match must lead the runner-up to be taken.
MATCH_MARGIN: Final = 0.1
#: Two whole titles this alike are near spellings of each other.
_NEAR_SPELLING: Final = 0.85
#: Two words this alike (three letters or more, no digit) are the same word.
_NEAR_WORD: Final = 0.8

_PAGE: Final = re.compile(
    r"\A#{1,2}\s+Page\s+(?P<page>\d{1,4})(?:\s+of\s+\d{1,4})?\s*"
    r"(?:[:\u2014\u2013-]+\s*(?P<member>.+?)|\((?P<paren>[^)]{1,120})\)\s*)?\s*\Z",
    re.IGNORECASE,
)
_CONTINUED: Final = re.compile(r"\s*\(?\s*cont(?:inued|'d|d)?\.?\s*\)?\s*\Z", re.IGNORECASE)
_OTHER_H2: Final = re.compile(r"\A##\s")
_SECTION: Final = re.compile(r"\A###\s+(?P<name>.+?)\s*\Z")
_ROW: Final = re.compile(r"\A[-*]\s+Row\s+(?P<label>\+?\d{1,3})\s*(?P<rest>.*)\Z")
_FLAGS: Final = re.compile(
    r"\A(?P<body>.*?)\s*\|\s*BLOCKED\s*:\s*(?P<blocked>[^|]*?)\s*\|\s*DONE\s*:\s*(?P<done>[^|]*?)"
    r"\s*\|\s*CANCEL(?:LED)?\s*:\s*(?P<cancel>[^|]*?)\s*"
    r"(?:\|\s*Confidence\s*:\s*(?P<confidence>[^|]*?)\s*)?(?:\|[^|]*)?\Z",
    re.IGNORECASE,
)
_KEYED: Final = re.compile(r"\A`(?P<key>[^`]{1,80})`\s*:?\s*(?P<text>.*)\Z")
_PAGE_V2: Final = re.compile(
    r"\A#{1,2}\s+(?P<member>.+?)\s*[\u2014\u2013:-]+\s*page\s+(?P<page>\d{1,4})\b.*\Z",
    re.IGNORECASE,
)
_ROW_V2: Final = re.compile(
    r"\A[-*]\s+(?P<label>\+?\d{1,3})\s*"
    r"(?:\u00b7\s*`(?P<key>[^`]{1,80})`\s*(?:\u00b7\s*)?|[\u00b7:]\s*)(?P<rest>.*)\Z"
)
_MARK_V2: Final = re.compile(
    r"\*\*\s*(?P<mark>DONE|BLOCKED|CANCEL(?:LED)?)\b[^*]*\*\*", re.IGNORECASE
)
_UNCERTAIN_V2: Final = "[?]"
_PRINTED: Final = re.compile(
    r"\s*[\u2014\u2013-]+\s*printed reference:\s*(?P<ref>.+)\Z", re.IGNORECASE
)
_CHECKBOX_ONLY: Final = "(checkbox only)"
_PREFIX: Final = re.compile(r"\A(?P<code>[A-Za-z]{2,6})\s*:\s*(?P<rest>.+)\Z")
_NON_WORD: Final = re.compile(r"[\W_]+")
_STOP_WORDS: Final = frozenset(
    {"a", "an", "and", "at", "for", "in", "of", "on", "per", "re", "the", "to", "with"}
)
#: A Notes row is an action item when its first word (after a project code) is one
#: of these imperatives or markers; any other Notes row is a note, not a new item.
_ACTION_WORDS: Final = frozenset(
    {
        "action",
        "ai",
        "approve",
        "ask",
        "book",
        "call",
        "chase",
        "check",
        "confirm",
        "contact",
        "coordinate",
        "draft",
        "email",
        "finalize",
        "finalise",
        "fix",
        "follow",
        "get",
        "inspect",
        "install",
        "issue",
        "meet",
        "order",
        "pay",
        "prepare",
        "reach",
        "request",
        "review",
        "schedule",
        "send",
        "set",
        "sign",
        "submit",
        "text",
        "todo",
        "track",
        "update",
        "verify",
    }
)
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
class NotebookParse:
    """The rows of one transcription and how many row-like lines could not be read."""

    rows: tuple[NotebookRow, ...]
    unparsed: int = 0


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
    title_in_text: bool = False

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


def _first_word(value: str | None) -> str:
    words = _fold(value or "").replace("[", " ").replace("]", " ").split()
    return words[0].strip(".,;:!") if words else ""


def _flag(value: str | None) -> bool:
    return _first_word(value) in {"yes", "y", "true", "x", "\u2713", "\u2714", "\u2611"}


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
    confidence = _first_word(flags.group("confidence")) or None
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


def _row_v2(match: re.Match[str], row_no: int, page: int | None, member: str | None) -> NotebookRow:
    """One person-page row: the key and title as context, the marks at the end."""
    rest = match.group("rest")
    marks = {found.group("mark").upper()[:4] for found in _MARK_V2.finditer(rest)}
    rest = _MARK_V2.sub(" ", rest)
    uncertain = _UNCERTAIN_V2 in rest
    rest = rest.replace(_UNCERTAIN_V2, " ").strip(" \u00b7")
    raw_key = match.group("key")
    key = raw_key.strip() if raw_key is not None and is_valid_item_key(raw_key.strip()) else None
    return NotebookRow(
        row_no=row_no,
        page=page,
        label=match.group("label"),
        section=NotebookSection.OTHER if key is not None else NotebookSection.NOTES,
        item_key=key,
        member=member,
        text=_clean(rest),
        blocked="BLOC" in marks,
        done="DONE" in marks,
        cancel="CANC" in marks,
        confidence="medium" if uncertain else "high",
        title_in_text=key is not None,
    )


def strip_title(text: str | None, title: str | None) -> str | None:
    """The handwriting after a printed title at the start of `text`, else `text` itself.

    The match is word by word, case and accents folded, punctuation ignored; a text
    that is only the title leaves nothing (`None`). A text that does not begin with the
    title is returned whole: when unsure the owner's words are kept, not dropped.
    """
    if not text:
        return None
    wanted = [_fold(word).strip(".,;:!?()\"'") for word in (title or "").split()]
    wanted = [word for word in wanted if word]
    words = text.split()
    taken = 0
    used = 0
    for word in words:
        if taken >= len(wanted):
            break
        norm = _fold(word).strip(".,;:!?()\"'")
        if not norm:
            used += 1
            continue
        if norm != wanted[taken]:
            return text
        taken += 1
        used += 1
    if taken < len(wanted) or not wanted:
        return text
    rest = " ".join(words[used:]).lstrip(" :\u00b7-\u2014\u2013")
    return _clean(rest)


def _page_member(heading: re.Match[str], previous: str | None) -> str | None:
    """The page's member; a `(continued)` page keeps the previous page's."""
    raw = heading.group("member") or heading.group("paren") or ""
    stripped = _CONTINUED.sub("", raw) if _CONTINUED.search(raw) else raw
    if raw and not stripped.strip():
        return previous
    return _clean(stripped)


def parse_notebook(text: str) -> tuple[NotebookRow, ...]:
    """Every row of one transcription, in document order (see the module docstring)."""
    return read_notebook(text).rows


def read_notebook(text: str) -> NotebookParse:
    """Every row of one transcription and the count of row-like lines it could not read."""
    rows: list[NotebookRow] = []
    unparsed = 0
    page: int | None = None
    member: str | None = None
    section = NotebookSection.OTHER
    pending: list[str] = []
    person_pages = False
    pending_v2 = False

    def flush() -> None:
        nonlocal unparsed, pending_v2
        if not pending:
            return
        joined = " ".join(pending)
        pending.clear()
        was_v2, pending_v2 = pending_v2, False
        if was_v2:
            matched_v2 = _ROW_V2.match(joined)
            if matched_v2 is None or page is None:
                unparsed += 1
            else:
                rows.append(_row_v2(matched_v2, len(rows) + 1, page, member))
            return
        matched = _ROW.match(joined)
        row = (
            _row(matched, len(rows) + 1, page, member, section)
            if matched is not None and page is not None
            else None
        )
        if row is None:
            unparsed += 1
        else:
            rows.append(row)

    for raw in text[:MAX_NOTEBOOK_CHARS].splitlines():
        if len(rows) >= MAX_ROWS:
            break
        line = raw.strip()
        if not line:
            flush()
            continue
        heading = _PAGE.match(line)
        if heading is not None:
            flush()
            person_pages = False
            page = int(heading.group("page"))
            member = _page_member(heading, member)
            section = NotebookSection.OTHER
            continue
        person = _PAGE_V2.match(line)
        if person is not None:
            flush()
            person_pages = True
            page = int(person.group("page"))
            member = _clean(person.group("member"))
            section = NotebookSection.OTHER
            continue
        if _OTHER_H2.match(line):
            flush()
            person_pages = False
            page, member, section = None, None, NotebookSection.OTHER
            continue
        indented = raw[:1] in (" ", "\t")
        if person_pages and pending_v2 and indented and len(pending) <= MAX_CONTINUATION_LINES:
            pending.append(line)
            continue
        if person_pages and _ROW_V2.match(line) is not None:
            flush()
            pending.append(line)
            pending_v2 = True
            continue
        named = _SECTION.match(line)
        if named is not None:
            flush()
            section = _SECTIONS.get(
                _NON_WORD.sub("", _fold(named.group("name"))), NotebookSection.OTHER
            )
            continue
        if _ROW.match(line) is not None:
            flush()
            pending.append(line)
            continue
        if (
            pending
            and len(pending) <= MAX_CONTINUATION_LINES
            and not line.startswith(("#", "- ", "* "))
        ):
            pending.append(line)
            continue
        flush()
    flush()
    return NotebookParse(rows=tuple(rows[:MAX_ROWS]), unparsed=unparsed)


# --- titles and people -------------------------------------------------------------


def split_project_prefix(title: str) -> tuple[str | None, str]:
    """A leading project code (`TBRR: Fire Sprinklers` -> `("TBRR", "Fire Sprinklers")`)."""
    match = _PREFIX.match(title.strip())
    if match is None:
        return None, title.strip()
    return match.group("code").upper(), match.group("rest").strip()


def _fold(text: str) -> str:
    """Compatibility-decomposed, accents (combining marks) dropped, case folded."""
    decomposed = unicodedata.normalize("NFKD", text).casefold()
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def normalise_title(title: str | None) -> str:
    """Folded (`_fold`), project prefix removed, every non-word run one space (any script)."""
    if not title:
        return ""
    _, rest = split_project_prefix(unicodedata.normalize("NFKC", title))
    return " ".join(_NON_WORD.sub(" ", _fold(rest)).split())


def _has_digit(token: str) -> bool:
    return any(char.isdigit() for char in token)


def _same_word(left: str, right: str) -> bool:
    if left == right:
        return True
    if _has_digit(left) or _has_digit(right) or min(len(left), len(right)) < 3:
        return False
    return difflib.SequenceMatcher(None, left, right, autojunk=False).ratio() >= _NEAR_WORD


def _contiguous(short: Sequence[str], long: Sequence[str]) -> bool:
    """Whether `short`'s words appear, in order and adjacent, somewhere in `long`."""
    width = len(short)
    return any(
        all(_same_word(a, b) for a, b in zip(short, long[start : start + width], strict=True))
        for start in range(len(long) - width + 1)
    )


def title_match_score(left: str | None, right: str | None) -> float:
    """0..1; `0` when the number tokens differ or the words do not line up (module docstring)."""
    a, b = normalise_title(left), normalise_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    words_a, words_b = a.split(), b.split()
    if {w for w in words_a if _has_digit(w)} != {w for w in words_b if _has_digit(w)}:
        return 0.0
    ratio = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    content_a = [w for w in words_a if w not in _STOP_WORDS] or words_a
    content_b = [w for w in words_b if w not in _STOP_WORDS] or words_b
    short, long = sorted((content_a, content_b), key=len)
    if not _contiguous(short, long) and ratio < _NEAR_SPELLING:
        return 0.0
    set_a, set_b = set(content_a), set(content_b)
    dice = 2 * len(set_a & set_b) / (len(set_a) + len(set_b))
    return max(ratio, dice)


def best_title_match(
    title: str | None,
    candidates: Sequence[tuple[str, str | None]],
    *,
    threshold: float,
    margin: float = MATCH_MARGIN,
) -> tuple[str | None, bool]:
    """The key of the one candidate `title` names, and whether the choice was ambiguous.

    `(key, False)` when the best candidate scores at least `threshold` and leads
    the runner-up by at least `margin`; `(None, True)` when it clears the threshold
    but not the margin; `(None, False)` when nothing clears the threshold.
    """
    scored = sorted(
        ((title_match_score(title, other), key) for key, other in candidates),
        key=lambda pair: (-pair[0], pair[1]),
    )
    if not scored or scored[0][0] < threshold:
        return None, False
    if len(scored) > 1 and scored[0][0] - scored[1][0] < margin:
        return None, True
    return scored[0][1], False


def name_tokens(name: str | None) -> list[str]:
    """A person's name as folded word tokens (any script)."""
    return normalise_title(name).split() if name else []


def same_person(left: str | None, right: str | None) -> bool:
    """Every name token agrees exactly (module docstring): never a prefix or a suffix."""
    a, b = name_tokens(left), name_tokens(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) == 1 or len(b) == 1:
        return a[0] == b[0]
    return a[0] == b[0] and a[-1] == b[-1]


def looks_like_action(text: str | None) -> bool:
    """Whether a Notes row reads as an action item: its first word an imperative or marker."""
    if not text:
        return False
    _, rest = split_project_prefix(text)
    words = normalise_raw(rest).split()
    return bool(words) and words[0] in _ACTION_WORDS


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
    """Folded (`_fold`), every non-word run one space (no prefix removed)."""
    return " ".join(_NON_WORD.sub(" ", _fold(text)).split())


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
