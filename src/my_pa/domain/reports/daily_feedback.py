"""What the owner wrote in a daily notebook, tied to the printed row it stands on.

Pure. Three things meet here:

* the **anchors** of one notebook as it was printed (`anchors_document`): each action's
  printed number, and where every row that shows it lies on its page;
* the **ink**: the bands of a page where the annotated image differs from the printed one,
  and from the image of that page read before (`ink_bands`);
* a client's **transcription** of the page (`notebook_transcription_v1`, unchanged): what
  the handwriting says, and the number of the row it stands on.

`interpret` turns them into notes. A note is `clear` only when its number is one printed on
that page, there is new ink on that row, the handwriting was read with confidence, and the
words are ones it knows. All else is `held` with a question for the owner: nothing is
guessed. A page nobody could read, and new ink no entry speaks of, are asked about too.
A note is what the owner wrote, never proof of what
happened (`daily_accountability` decides that).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date, timedelta
from difflib import SequenceMatcher
from typing import Any, Final

__all__ = [
    "ANCHORS_NAME",
    "ANCHORS_SCHEMA",
    "FEEDBACK_SCHEMA",
    "UNREAD",
    "Anchor",
    "Anchors",
    "AnchorsError",
    "Note",
    "NotesArea",
    "anchors_document",
    "carried",
    "erased",
    "feedback_document",
    "ink_bands",
    "interpret",
    "no_ink",
    "note_of",
    "printable",
    "read_anchors",
    "read_feedback",
    "same_words",
]

#: Where a day keeps them, in its own folder.
ANCHORS_NAME: Final = "NOTEBOOK/ANCHORS.json"
ANCHORS_SCHEMA: Final = "tbr-daily-notebook-anchors/1.0"
FEEDBACK_SCHEMA: Final = "tbr-daily-notebook-feedback/1.0"
_DIRECTIVES: Final = (
    "done",
    "attention",
    "delegate",
    "redate",
    "block",
    "claim_closed",
    "withdraw",
    "new",
    "unknown",
)


class AnchorsError(ValueError):
    """An anchors or a feedback document that is not one of these."""


@dataclass(frozen=True, slots=True)
class Anchor:
    """One place where an action is printed: points from the page's bottom."""

    label: str
    item: str
    page: int
    top: float
    bottom: float


@dataclass(frozen=True, slots=True)
class NotesArea:
    """Ruled lines for free notes."""

    page: int
    top: float
    bottom: float


@dataclass(frozen=True, slots=True)
class Anchors:
    #: The exact report version and PDF this notebook is.
    binding: Mapping[str, Any]
    page_height: float
    pages: int
    rows: tuple[Anchor, ...]
    notes: tuple[NotesArea, ...]

    def on(self, page: int) -> tuple[Anchor, ...]:
        return tuple(row for row in self.rows if row.page == page)


_BINDING: Final = (
    "operating_date",
    "run_id",
    "report_id",
    "version_id",
    "version_number",
    "body_sha256",
    "profile",
    "layout_sha256",
    "pdf_sha256",
)


def anchors_document(anchors: Anchors) -> dict[str, Any]:
    if set(anchors.binding) != set(_BINDING):
        raise AnchorsError("binding")
    labels: dict[str, str] = {}
    for row in anchors.rows:
        if labels.setdefault(row.item, row.label) != row.label:
            raise AnchorsError("an action has two numbers")
    if len(set(labels.values())) != len(labels):
        raise AnchorsError("a number names two actions")
    return {
        "schema": ANCHORS_SCHEMA,
        "binding": dict(anchors.binding),
        "page_height": anchors.page_height,
        "pages": anchors.pages,
        "rows": [asdict(row) for row in anchors.rows],
        "notes": [asdict(area) for area in anchors.notes],
    }


def read_anchors(data: bytes) -> Anchors:
    try:
        value = json.loads(data)
        if value["schema"] != ANCHORS_SCHEMA:
            raise AnchorsError("schema")
        made = Anchors(
            binding=value["binding"],
            page_height=value["page_height"],
            pages=value["pages"],
            rows=tuple(Anchor(**row) for row in value["rows"]),
            notes=tuple(NotesArea(**area) for area in value["notes"]),
        )
        anchors_document(made)
    except (KeyError, TypeError, ValueError) as error:
        raise AnchorsError("not an anchors document") from error
    return made


# --- ink --------------------------------------------------------------------------------------

#: How much darker or lighter a pixel must be, and how many in a line of pixels, to be ink.
_DIFFERENT: Final = 48
_LEAST_PIXELS: Final = 2
#: Points between two marks that belong together, and the least height of a mark.
_JOIN: Final = 3.0


def ink_bands(
    before: bytes, after: bytes, *, width: int, height: int, page_height: float
) -> tuple[tuple[float, float], ...]:
    """The `(top, bottom)` bands, in points, where two images of one page differ."""
    if len(before) != width * height or len(after) != len(before):
        raise ValueError("the images are not of one size")
    points = page_height / height
    bands: list[list[float]] = []
    for line in range(height):
        start, end = line * width, (line + 1) * width
        if before[start:end] == after[start:end]:
            continue
        changed = sum(
            abs(a - b) >= _DIFFERENT
            for a, b in zip(before[start:end], after[start:end], strict=True)
        )
        if changed < _LEAST_PIXELS:
            continue
        top, bottom = page_height - line * points, page_height - (line + 1) * points
        if bands and bands[-1][1] - top <= _JOIN:
            bands[-1][1] = bottom
        else:
            bands.append([top, bottom])
    return tuple((top, bottom) for top, bottom in bands)


def _touched(top: float, bottom: float, bands: Sequence[tuple[float, float]]) -> bool:
    """Whether a mark lies on the row: half of the mark, or a third of the row."""
    for high, low in bands:
        shared = min(top, high) - max(bottom, low)
        if shared > 0 and (shared >= (high - low) / 2 or shared >= (top - bottom) / 3):
            return True
    return False


def no_ink(bands: Sequence[tuple[float, float]] | None) -> bool:
    """Known to have none; `None` says only that it could not be located."""
    return bands is not None and not bands


def _clear_of_rows(rows: Sequence[Anchor], band: tuple[float, float]) -> bool:
    return not any(_touched(row.top, row.bottom, (band,)) for row in rows)


# --- notes ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Note:
    """One thing the owner wrote, and what it was read as."""

    #: The same for the same words on the same row of the same notebook, however often read.
    key: str
    operating_date: str
    page: int
    label: str | None
    item: str | None
    text: str
    directive: str
    status: str
    #: Why it is held, in a closed word, and what to ask the owner.
    reason: str
    question: str
    confidence: str
    #: When the ink was first seen, and when this reading was there to use. Neither is the
    #: moment of writing, which nobody knows.
    observed_at: str
    available_at: str
    read_version: int
    value: Mapping[str, Any] = field(default_factory=dict)
    #: Written beside the actions, in a notes area: its ink is not on the row it names.
    free: bool = False

    @property
    def order(self) -> tuple[str, str, int, str]:
        return (self.available_at, self.operating_date, self.page, self.key)


def note_of(value: object) -> Note:
    if isinstance(value, Note):
        return value
    if not isinstance(value, Mapping) or set(value) != {one.name for one in fields(Note)}:
        raise AnchorsError("not a note")
    made = Note(**value)
    if made.directive not in _DIRECTIVES or made.status not in ("clear", "held"):
        raise AnchorsError("not a note")
    return made


_WEEKDAYS: Final = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS: Final = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
_WHEN: Final = (
    r"(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?"
    r"|today|tomorrow|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2}"
    r"|\d{1,2}/\d{1,2}"
)
_DONE: Final = re.compile(r"(?:done|sent|complete|completed|finished|handled|✓|✔|checked)")
_STAR: Final = re.compile(r"(?:★|☆|⭐|\*|star|starred|circled|highlighted|!+)")
_WITHDRAWN: Final = re.compile(r"(?:no longer needed|not needed(?: any ?more)?|drop this)")
#: Words that are no reason to wait.
_NO_HOLD: Final = re.compile("|".join(one.pattern for one in (_DONE, _STAR, _WITHDRAWN)))
#: Words that say it is over, or may go on, unless they stand in what is waited for.
_OVER: Final = re.compile(
    rf"(?:\b|(?<=\W)|^)(?:{_DONE.pattern}|no longer needed|not needed|drop this"
    r"|closed|approved|released|accepted|passed|resolved|paid|received|cancell?ed|ok|okay"
    r"|go ahead|proceed|no hold|(?:hold )?(?:is )?(?:lifted|released|over))(?!\w)"
)
_NOT_YET: Final = r"(?:approved|accepted|completed?|released|finished)"
_PAPERS: Final = (
    r"(?:drawing|plan|submittal|rfi|sketch|detail|design|spec|specification|permit|quote|proposal"
    r"|schedule|sample|contract|report|calculation|calc|change order|invoice)s?"
)
#: The end of the note, or a day it is wanted by: "from Lee arrived" is no reason to wait.
_ENDS: Final = rf"(?=(?:,? (?:by|before) (?:{_WHEN}))?$)"
#: Phrases that wait although they hold such a word: each is the whole note, or its end. Any
#: other wording is asked about, also one that may tell what happened ("Lee paid first").
_STILL_WAITS: Final = re.compile(
    # approved drawings from Lee
    rf"^approved (?:(?!the |my |all |these |those )[\w-]+ )?{_PAPERS}"
    rf" from (?:the )?[\w'\u2019-]+{_ENDS}"
    # no approved drawings, no paid invoice yet
    rf"|\bno (?:{_NOT_YET}|closed|paid|received|resolved) (?:[\w-]+ )?{_PAPERS}(?: yet)?$"
    # Lee to have it released; "going to" and "was able to" are the owner's own telling.
    r"|^(?!(?:going|able|used|glad|happy|managed|got|had) )[\w'\u2019-]+"
    rf" to have (?:it|this|that|them|these) {_NOT_YET}(?=(?: (?:{_WHEN}))?$|{_ENDS})"
    # Dana ok first
    r"|^(?!(?:got|gave|given|had|has|have|was|is|all|it) )[\w'\u2019-]+ (?:ok|okay) first$"
)
#: Only words that wait: "to" and "for" alone also stand in "email to Lee sent".
_AWAITED: Final = re.compile(
    r"\b(?:until|till|after|before|when|once|if|pending|wait\w*|hold|needs?|to be)\b"
)
_HOLD: Final = re.compile(r"(?:hold|on hold|wait)(?:,)? ((?:until|for|pending) .+)")
_CLOSED: Final = re.compile(
    # Only the plain statement: "still has to be approved" says the opposite.
    r"(?:the )?(?:rfi|submittal|observation|permit|change order|co|pcr|punch|inspection)"
    r"(?: (?:no\.? ?|#)?[\w.-]*\d[\w.-]*)?(?: (?:is|was|has been|now)){0,2}"
    r" (?:closed|approved|released|accepted|passed)"
)
_REDATE: Final = re.compile(
    rf"(?:(?:move (?:this )?to|due|by|make (?:it|this)) )?({_WHEN})(?: instead)?"
)
_DELEGATE: Final = re.compile(
    rf"([A-Z][\w'-]+(?: [A-Z][\w'-]+)?) to ([a-z].+?)(?:,? (?i:by ({_WHEN})))?",
    re.DOTALL,
)
_TASK: Final = re.compile(
    r"((?:call|email|e-mail|text|ask|send|get|review|schedule|confirm|check|follow up with"
    rf"|meet with|remind|order|draft|sign) .+?)(?:,? (?:by )?({_WHEN}))?",
    re.IGNORECASE | re.DOTALL,
)
_DOUBT: Final = re.compile(r"\?|\b(?:not|never|maybe|probably|cannot|cant|\w+n['\u2019]t)\b")
_NUMBERS: Final = re.compile(
    r"(?:\bnos?\.? ?|#)(\d{1,3})\b(?!\s*(?:days?|weeks?|tons?|%))", re.IGNORECASE
)
#: What may stand before the number of an action; after any other word it numbers that thing
#: (an RFI, a submittal, a pump).
_BEFORE_A_NUMBER: Final = re.compile(
    r"about|actions?|and|by|closed?|completed?|done|drop|finish(?:ed)?|for|hold|in|items?|mark|move"
    r"|of|on|or|re|regarding|see|sent|to|wait|with|withdraw",
    re.IGNORECASE,
)
#: Words that turn a note into its opposite; the "No." of a number is none.
_NEGATED: Final = re.compile(
    r"\b(?:not|never|cannot|no(?!\.|\s*\d)"
    r"|(?:ca|wo|do|does|did|is|was|are|were|has|have|had|should|could|would)n['\u2019]?t)\b"
)
#: Beginnings that turn a word into its opposite.
_OPPOSITE: Final = tuple(
    start + dash for start in ("un", "dis", "in", "im", "il", "ir", "non") for dash in ("", "-")
)
#: The same for "a", which begins too many other words ("across").
_OPPOSITE_WORDS: Final = tuple(
    {start + word, word}
    for word in ("typical", "symmetric", "symmetrical")
    for start in ("a", "a-")
)
#: Such beginnings that are no word by themselves, however they are tied to the next one.
_APART: Final = re.compile(r"\b(un|dis|il|ir|non)[\s-]{1,3}(?=\w)")
_DASHES: Final = str.maketrans(dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"))
#: How alike two readings of one free note are.
_NEAR: Final = 0.8
#: What a row has one of: writing it again takes the place of what was there.
_REPLACED: Final = ("redate", "block")
_FREE: Final = ("notes", "todo", "questions", "prep_margin")


def resolved(when: str, written_from: date, written_to: date) -> date | None:
    """The day the words mean, if they mean the same one whenever they were written."""
    said = when.casefold()

    def on(day: date) -> date | None:
        if said in ("today", "tomorrow"):
            return day + timedelta(days=said == "tomorrow")
        if said[:3] in _WEEKDAYS:
            return day + timedelta(days=(_WEEKDAYS.index(said[:3]) - day.weekday()) % 7)
        if "/" in said:
            month, number = map(int, said.split("/"))
        else:
            month, number = _MONTHS.index(said[:3]) + 1, int(said.split()[-1])
        near = []
        for year in (day.year - 1, day.year, day.year + 1):
            try:
                near.append(date(year, month, number))
            except ValueError:
                continue
        # The next one, unless the last one is so near that it may be meant: then ask.
        ahead = [one for one in near if one >= written_from]
        if not ahead or any(0 < (written_from - one).days <= 60 for one in near):
            return None
        return ahead[0]

    span = min((written_to - written_from).days, 31)
    if span < 0:
        return None
    meant = {on(written_from + timedelta(days=n)) for n in range(span + 1)}
    return meant.pop() if len(meant) == 1 else None


def _action_numbers(text: str) -> list[re.Match[str]]:
    """The numbers in free words that name an action of the notebook."""
    found: list[re.Match[str]] = []
    names, end = True, 0
    for one in _NUMBERS.finditer(text):
        # The next one of "RFI #3, #12" numbers the same kind of thing.
        if not end or not re.fullmatch(r"[\s,&]*(?:and\s+)?", text[end : one.start()]):
            # Past a colon or a bracket, but not past the end of a sentence.
            word = re.search(r"([\w-]+)(?:(?![.!?]\s)\W)*$", text[: one.start()])
            names = word is None or _BEFORE_A_NUMBER.fullmatch(word.group(1)) is not None
        end = one.end()
        if names:
            found.append(one)
    return found


def _dated(when: str | None, days: tuple[date, date]) -> dict[str, Any]:
    if when is None:
        return {}
    meant = resolved(when, *days)
    return {"when": when, "day": meant.isoformat() if meant else None}


def _read(text: str, entry: Mapping[str, Any], days: tuple[date, date], *, on_row: bool) -> Any:  # noqa: ANN401
    """`(directive, value)` of plain words, or `None` when they say nothing known."""
    said = " ".join(text.split()).strip(" .;,").strip()
    low = said.casefold()
    if on_row and (entry.get("blocked") or _HOLD.fullmatch(low)):
        held = _HOLD.fullmatch(low)
        until = said[held.start(1) :] if held else said
        return ("block", {"until": until}) if until else None
    if on_row:
        if (entry.get("done") and not said) or _DONE.fullmatch(low):
            return "done", {}
        if _WITHDRAWN.fullmatch(low):
            return "withdraw", {}
        if _STAR.fullmatch(low):
            return "attention", {}
        if (when := _REDATE.fullmatch(low)) is not None:
            return "redate", _dated(when.group(1), days)
        if _CLOSED.fullmatch(low):
            return "claim_closed", {}
        if (asked := _DELEGATE.fullmatch(said)) is not None:
            person, task, by = asked.groups()
            return "delegate", {"person": person, "task": task} | _dated(by, days)
        return None
    if (task := _TASK.fullmatch(said)) is not None:
        return "new", {"task": task.group(1)} | _dated(task.group(2), days)
    return None


_QUESTIONS: Final = {
    "low_confidence": "This could not be read with confidence. What does it say?",
    "number_not_on_this_page": "Which action is this about? That number is not on this page.",
    "several_actions": "This names several actions. Which one do you mean?",
    "no_ink_on_this_row": "No new handwriting was found on that row. Which action is it about?",
    "no_action_named": "Which action is this about?",
    "struck_out": "This is struck out. Is it done, dropped, or only corrected?",
    "not_understood": "What should be done with this note?",
    "in_doubt": "This reads as a question or a doubt. What should be done?",
    "ink_not_located": "Where on the page this stands could not be checked. Which action is it?",
    "erased": "This was in the notebook before and is gone now. Should it be taken back?",
    "read_otherwise_before": "This was read a little differently before. What does it say?",
    "page_has_no_actions": "This page has no numbered action. What is the note about?",
    "tick_and_words": "This is ticked and has words too. Is it done, or what should change?",
    "as_printed": "These words are printed on this page too. Did you write them, and what for?",
    "page_not_read": "The handwriting on this page could not be read. What does it say?",
    "hold_and_words": "This is marked on hold and says something else too. Which is it?",
    "ink_not_read": "There is new handwriting here that was not read. What does it say?",
}


#: Questions about ink without words; the words, once read, settle them.
UNREAD: Final = ("page_not_read", "ink_not_read")
#: The ink of such a question is gone: nothing is left to ask.
_UNREAD_GONE: Final = "unread_ink_gone"
#: Held words that a later reading no longer finds on their row: `gone` names their note. It
#: asks nothing itself; the register uses it for an action that is over.
WORDS_GONE: Final = "held_words_gone"
_SILENT: Final = (*UNREAD, _UNREAD_GONE, WORDS_GONE)
_UNREAD_TEXT: Final = "Handwriting that was not read"
#: A mark lower than this, this near a row that was read, is a dot or a stroke of it.
_STRAY: Final = 6.0


_UNPRINTED: Final = str.maketrans(
    {"\\": "/", "`": "'", "*": None, "_": " ", "[": "(", "]": ")", '"': "'", "⭐": "★", "✔": "✓"}
)


def printable(text: str) -> str:
    """The owner's words as the report can print them; the feedback file keeps the exact ones."""
    said = " ".join(text.translate(_UNPRINTED).split())
    said = "".join(char if ord(char) < 0x2C00 and char.isprintable() else "?" for char in said)
    return re.sub(r"(?i)(notebook):", r"\1 :", said).strip("#>+- ") or "a mark"


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold().strip(" .;,")


def _is_free(entry: Mapping[str, Any]) -> bool:
    return entry["section"] in _FREE and not str(entry.get("row") or "").strip()


def _no_reason_to_wait(text: str) -> bool:
    """Whether words marked as a hold say that it is over, or nothing to wait for."""
    said = _plain(text)
    if _NO_HOLD.fullmatch(said):
        return True
    said = _STILL_WAITS.sub("", said)
    over = _OVER.search(said)
    return over is not None and _AWAITED.search(said[: over.start()]) is None


def _nearly_same(one: str, other: str) -> bool:
    return SequenceMatcher(None, _plain(one), _plain(other)).ratio() >= _NEAR


def same_words(one: str, other: str) -> bool:
    """Whether two notes are the same words and numbers, but for a letter or a mark.

    A "not" more or less is no letter, nor is "unapproved" for "approved": it says the opposite.
    """
    said = [_APART.sub(r"\1", _plain(text).translate(_DASHES)) for text in (one, other)]
    words = [set(re.findall(r"[\w'\u2019-]+", text)) for text in said]
    only = (words[0] - words[1], words[1] - words[0])
    if ("without" in words[0]) != ("without" in words[1]):
        return False
    if any(p + a == b or p + b == a for p in _OPPOSITE for a in only[0] for b in only[1]):
        return False
    if any({a, b} in _OPPOSITE_WORDS for a in only[0] for b in only[1]):
        return False
    numbers = [re.findall(r"\d+", text) for text in (one, other)]
    negated = [len(_NEGATED.findall(_plain(text))) for text in (one, other)]
    return numbers[0] == numbers[1] and negated[0] == negated[1] and _nearly_same(one, other)


def _read_aloud(text: str, printed: str) -> bool:
    """Whether words are the page's own print. One or two are too few to tell."""
    said = _plain(text)
    return len(said.split()) > 2 and bool(re.search(rf"(?<!\w){re.escape(said)}(?!\w)", printed))


def _key(*parts: object) -> str:
    said = json.dumps([str(part) for part in parts], ensure_ascii=False)
    return "ntf_" + hashlib.sha256(said.encode()).hexdigest()[:24]


def interpret(
    anchors: Anchors,
    transcription: Mapping[str, Any],
    *,
    ink: Mapping[int, Sequence[tuple[float, float]] | None],
    fresh: Mapping[int, Sequence[tuple[float, float]] | None],
    before: Sequence[Note],
    typed: Mapping[int, str],
    observed: date,
    observed_at: str,
    available_at: str,
    read_version: int,
    unread: Collection[int] = (),
) -> tuple[Note, ...]:
    """The notes of one transcription; `ink[page]` is `None` where it could not be located.

    `fresh` is the ink since the page was last read, and `before` what it said then. A page is
    read whole each time: a row without fresh ink was read already, and says nothing new.
    `unread` are the inked pages the client left out or could not read. After such a reading all
    ink of the page counts as fresh: nobody knows which of it was there.
    """
    edition = str(anchors.binding["operating_date"])
    asked = [note for note in before if note.reason in UNREAD]
    gone = {key: note.key for note in before for key in note.value.get("gone", ())}
    before = [note for note in before if note.reason not in _SILENT]

    def ask(page: int, reason: str, label: str | None = None, item: str | None = None) -> None:
        for old in asked:
            if (old.page, old.reason, old.label) == (page, reason, label):
                notes[old.key] = old  # asked already: once is enough
                return
        key = _key(edition, page, label, reason, read_version)
        notes[key] = Note(
            key=key,
            operating_date=edition,
            page=page,
            label=label,
            item=item,
            text=_UNREAD_TEXT,
            directive="unknown",
            status="held",
            reason=reason,
            question=_QUESTIONS[reason],
            confidence="low",
            observed_at=observed_at,
            available_at=available_at,
            read_version=read_version,
            free=label is None,
        )

    days = (date.fromisoformat(edition), observed)
    notes: dict[str, Note] = {}
    read_now: set[str] = set()  # by this reading, and not only kept from the one before
    for page in transcription["pages"]:
        number = page["page"]
        rows = anchors.on(number)
        printed = " ".join(typed.get(number, "").split()).casefold()
        bands = ink.get(number)
        again_whole = any((q.page, q.reason) == (number, "page_not_read") for q in asked)
        new_ink = None if again_whole else fresh.get(number)
        loose = bands is None or any(_clear_of_rows(rows, band) for band in bands)
        spoken: set[str | None] = set()
        for entry in page["entries"]:
            if not _is_free(entry):
                named_rows = set(re.findall(r"\d{1,3}", str(entry.get("row") or "")))
                spoken |= named_rows & {row.label for row in rows}
            whole = " ".join(str(entry.get("text") or "").split())
            free = _is_free(entry)
            for part in [one.strip() for one in whole.split(";") if one.strip()] or [""]:
                label, item, reason = _placed(anchors, rows, entry, part, bands)
                here = [n for n in before if (n.page, n.label, n.free) == (number, label, free)]
                if item and not (reason or free or not _read_already(rows, label, new_ink)):
                    old = here
                    if old:
                        spoken.add(label)
                        notes |= {note.key: note for note in old}
                        continue
                bare = part
                if label and (named := _action_numbers(part)):
                    bare = (part[: named[0].start()] + part[named[0].end() :]).strip(" :,-")
                read = None
                if not reason:
                    dropped = _WITHDRAWN.fullmatch(_plain(bare)) is not None
                    if entry.get("cancel") and not dropped:
                        reason = "struck_out"
                    elif entry["confidence"] == "low":
                        reason = "low_confidence"
                    elif _DOUBT.search(_plain(bare)) and not dropped:
                        reason = "in_doubt"
                    elif entry.get("done") and _plain(bare) and not _DONE.fullmatch(_plain(bare)):
                        reason = "tick_and_words"
                    elif entry.get("blocked") and _no_reason_to_wait(bare):
                        reason = "hold_and_words"
                    else:
                        read = _read(bare, entry, days, on_row=item is not None)
                        reason = "" if read else "not_understood"
                        if not read and item is None and _read(bare, entry, days, on_row=True):
                            reason = "no_action_named"
                if (reason == "no_ink_on_this_row" or label is None) and _read_aloud(part, printed):
                    # The client read the printed page aloud: that is no handwriting. With ink
                    # beside the rows it may be some, in the same words.
                    if reason == "no_ink_on_this_row" or not loose:
                        continue
                    read = None
                    if reason in ("", "not_understood"):
                        reason = "as_printed"
                spoken.add(label if any(row.label == label for row in rows) and not free else None)
                other = None
                if label is None or (read and read[0] == "delegate"):
                    # Read twice in two ways, it would be asked of somebody twice.
                    other = _nearly(part, here)
                if other is not None and not reason:
                    reason = "read_otherwise_before"
                directive, value = read or ("unknown", {})
                if other is not None:
                    value = {**value, "before": other.text, "key": other.key}
                key = _key(edition, number, label, _plain(part), directive)
                if not free and directive in _REPLACED:
                    again = [n for n in here if n.directive == directive]
                    same = [n for n in again if _plain(n.text) == _plain(part)]
                    if same:
                        key = same[0].key
                    elif again:  # changed since: the same words later are a new change
                        key = _key(key, read_version)
                while key in gone:  # wiped and written again: a new note
                    key = _key(key, gone[key])
                read_now.add(key)
                notes[key] = Note(
                    key=key,
                    operating_date=edition,
                    page=number,
                    label=label,
                    item=item,
                    text=part or ("struck out" if entry.get("cancel") else "✓"),
                    directive=directive,
                    status="held" if reason else "clear",
                    reason=reason,
                    question=_QUESTIONS.get(reason, ""),
                    confidence=entry["confidence"],
                    observed_at=observed_at,
                    available_at=available_at,
                    read_version=read_version,
                    value=value,
                    free=free,
                )
        for row in _unspoken(rows, bands, new_ink, spoken):
            ask(number, "ink_not_read", *((row.label, row.item) if row else (None, None)))
    for number in sorted(unread):
        ask(number, "page_not_read")
    old_keys = {note.key for note in (*before, *asked)}

    def settle(note: Note, question: Note, how: str = "settles") -> None:
        now = notes[note.key]
        notes[note.key] = replace(
            now, value={**now.value, how: [*now.value.get(how, ()), question.key]}
        )

    for held in before:
        new = [note for note in notes.values() if note.key not in old_keys]
        if (found := _in_its_place(held, new, notes)) is not None:
            settle(found[0], held, found[1])
    for question in asked:
        if question.key in notes:
            continue  # asked again by this same reading
        for note in list(notes.values()):
            # Also the words of before, read again: they are what the ink says.
            if (note.key in read_now or note.key not in old_keys) and _reads(
                note, question, anchors.on(question.page), ink.get(question.page)
            ):
                settle(note, question)
                break
        else:
            if _ink_left(anchors, question, ink.get(question.page)):
                notes[question.key] = question
                continue
            key = _key(question.key, "gone")
            notes[key] = replace(
                question,
                key=key,
                reason=_UNREAD_GONE,
                question="",
                observed_at=observed_at,
                available_at=available_at,
                read_version=read_version,
                value={"settles": [question.key]},
            )
            notes.pop(question.key, None)
    return tuple(notes.values())


def _in_its_place(old: Note, new: Sequence[Note], now: Collection[str]) -> tuple[Note, str] | None:
    """The note now on the row of a held one that this reading does not give, and what it does.

    The same words read a little differently `settles` its question. Any other clear note only
    `replaces` it: the words may be gone, or only left out, so the owner is asked once. A star
    does neither, and nothing replaces a request to somebody.
    """
    if old.status != "held" or old.reason == "erased" or old.free or old.key in now:
        return None
    here = [n for n in new if (n.page, n.label) == (old.page, old.label) and not n.free]
    here = [n for n in here if n.reason not in UNREAD]
    for note in here:
        if same_words(note.text, old.text):
            return note, "settles"
    for note in here:
        other = old.directive != "delegate" and note.directive != "attention"
        if note.status == "clear" and other:
            return note, "replaces"
    return None


def _reads(
    note: Note,
    question: Note,
    rows: Sequence[Anchor],
    bands: Sequence[tuple[float, float]] | None,
) -> bool:
    """Whether a new note reads the ink a question is about.

    A row's ink is read by a note on that row, and ink beside the rows by one that stands on
    none. A page once unread is read by any: its other ink has questions of its own by now.
    """
    if note.page != question.page:
        return False
    if question.reason == "page_not_read":
        return True
    on_a_row = not note.free and any(row.label == note.label for row in rows)
    if question.label is not None:
        return on_a_row and note.label == question.label and note.reason not in UNREAD
    if bands is not None and not any(_clear_of_rows(rows, band) for band in bands):
        return note.reason not in UNREAD
    return not on_a_row and note.reason not in UNREAD


def _ink_left(
    anchors: Anchors, question: Note, bands: Sequence[tuple[float, float]] | None
) -> bool:
    """Whether the ink a question is about may still be there."""
    if bands is None or question.reason == "page_not_read":
        return not no_ink(bands)
    rows = anchors.on(question.page)
    if question.label is None:
        return any(_clear_of_rows(rows, band) for band in bands)
    return any(_touched(r.top, r.bottom, bands) for r in rows if r.label == question.label)


def _unspoken(
    rows: Sequence[Anchor],
    bands: Sequence[tuple[float, float]] | None,
    fresh: Sequence[tuple[float, float]] | None,
    spoken: Collection[str | None],
) -> list[Anchor | None]:
    """The rows with new ink that no entry speaks of; `None` for ink beside the rows.

    How many notes stand beside the rows cannot be told from the ink: one entry answers for all,
    and for ink across several rows, which is no mark of one of them.
    """
    if bands is None:  # where it lies is not known: only that there is some
        return [] if spoken or no_ink(fresh) else [None]
    found: dict[str | None, Anchor | None] = {}
    for top, bottom in bands if fresh is None else fresh:
        if not any(min(top, high) > max(bottom, low) for high, low in bands):
            continue  # wiped, not written
        on = [row for row in rows if _touched(row.top, row.bottom, ((top, bottom),))]
        if {row.label for row in on} & set(spoken) or (len(on) != 1 and None in spoken):
            continue
        if top - bottom < _STRAY and any(
            row.label in spoken and row.bottom - top < _STRAY and bottom - row.top < _STRAY
            for row in rows
        ):
            continue
        row = on[0] if on else None
        found.setdefault(row.label if row else None, row)
    return list(found.values())


def _read_already(
    rows: Sequence[Anchor], label: str | None, fresh: Sequence[tuple[float, float]] | None
) -> bool:
    if fresh is None:
        return False
    return not any(_touched(row.top, row.bottom, fresh) for row in rows if row.label == label)


def _nearly(text: str, old: Sequence[Note]) -> Note | None:
    """The note of the same place that was read a little differently before, if there is one."""
    said = _plain(text)
    if any(_plain(note.text) == said for note in old):
        return None
    near = [n for n in old if _nearly_same(n.text, text)]
    return near[0] if near else None


def _placed(
    anchors: Anchors,
    rows: Sequence[Anchor],
    entry: Mapping[str, Any],
    text: str,
    bands: Sequence[tuple[float, float]] | None,
) -> tuple[str | None, str | None, str]:
    """`(number, action, why it is held)`: a row by its number and its ink, or a free note."""
    given = str(entry.get("row") or "").strip()
    named = re.findall(r"\d{1,3}", given)
    free = _is_free(entry)
    unseen = "ink_not_located" if bands is None else "" if bands else "no_ink_on_this_row"
    if free:
        named = list(dict.fromkeys(one.group(1) for one in _action_numbers(text)))
        if not named:
            return None, None, unseen
    if len(named) != 1:
        return given or None, None, "several_actions" if named else "no_action_named"
    label = named[0]
    # A free note may name any action of the notebook; a mark names the row it stands on.
    here = [row for row in (anchors.rows if free else rows) if row.label == label]
    if not here:
        return label, None, "number_not_on_this_page" if rows else "page_has_no_actions"
    item = here[0].item
    if free or bands is None:
        return label, item, unseen
    if not any(_touched(row.top, row.bottom, bands) for row in here):
        return label, item, "no_ink_on_this_row"
    return label, item, ""


def carried(
    anchors: Anchors,
    before: Sequence[Note],
    now: Sequence[Note],
    *,
    fresh: Mapping[int, Sequence[tuple[float, float]] | None],
    unread: Collection[int],
) -> tuple[Note, ...]:
    """What the pages said before and still say, where this reading left it out.

    An unread page keeps its notes, and so does a row without new ink: a later reading has to
    know them.
    """
    keys = {note.key for note in now}
    spoken = {(note.page, note.label) for note in now if not note.free}
    kept = []
    for note in before:
        if note.reason == WORDS_GONE:
            kept.append(note)  # so that the same words, written again, are a new note
            continue
        if note.key in keys or note.reason in _SILENT:
            continue
        rows = anchors.on(note.page)
        still = (
            not note.free
            and any(row.label == note.label for row in rows)
            and (note.page, note.label) not in spoken
            and _read_already(rows, note.label, fresh.get(note.page))
        )
        if note.page in unread or still:
            kept.append(note)
    return tuple(kept)


def erased(
    anchors: Anchors,
    before: Sequence[Note],
    now: Sequence[Note],
    *,
    fresh: Mapping[int, Sequence[tuple[float, float]] | None],
    pages: Sequence[int],
    available_at: str,
) -> tuple[Note, ...]:
    """Notes of the same pages that are gone: a question, never a change of mind by itself.

    Of held words, which are a question already, it is only noted that they are gone; and only
    where the row is known to have changed."""
    there = {(note.page, note.label, _plain(note.text)) for note in now}
    # A new date or hold on the row takes the place of the old one.
    replaced = {(n.page, n.label, n.directive) for n in now if n.directive in _REPLACED}
    kept = {note.value.get("key") for note in now}
    kept |= {key for note in now for key in note.value.get("settles", ())}
    gone = []
    for note in before:
        if note.page not in pages or note.reason in _SILENT:
            continue
        if (note.page, note.label, _plain(note.text)) in there or note.key in kept:
            continue
        if not note.free and (note.page, note.label, note.directive) in replaced:
            continue
        rows = [row for row in anchors.on(note.page) if row.label == note.label]
        if rows and not note.free and _read_already(rows, note.label, fresh.get(note.page)):
            continue  # nothing changed on that row: only this reading left it out
        if note.status == "held":
            if rows and not note.free and fresh.get(note.page) is not None:
                gone.append(
                    replace(
                        note,
                        key=_key(note.key, "gone"),
                        reason=WORDS_GONE,
                        question="",
                        observed_at=available_at,
                        available_at=available_at,
                        read_version=note.read_version + 1,
                        value={"gone": [note.key]},
                    )
                )
            continue
        gone.append(
            Note(
                # The reading it was last in: written again and wiped again is asked again.
                key=_key(note.key, "erased", note.read_version),
                operating_date=note.operating_date,
                page=note.page,
                label=note.label,
                item=note.item,
                text=note.text,
                directive="unknown",
                status="held",
                reason="erased",
                question=_QUESTIONS["erased"],
                confidence=note.confidence,
                observed_at=available_at,
                available_at=available_at,
                read_version=note.read_version + 1,
                value={"key": note.key, "was": note.directive},
                free=note.free,
            )
        )
    return tuple(gone)


def feedback_document(binding: Mapping[str, Any], notes: Sequence[Note]) -> dict[str, Any]:
    """The file the Knowledge and Capture lane reads: every reading, held ones too."""
    return {
        "schema": FEEDBACK_SCHEMA,
        "binding": dict(binding),
        "notes": [asdict(note) for note in notes],
    }


def read_feedback(data: bytes) -> tuple[Mapping[str, Any], tuple[Note, ...]]:
    try:
        value = json.loads(data)
        if value["schema"] != FEEDBACK_SCHEMA:
            raise AnchorsError("schema")
        return value["binding"], tuple(note_of(note) for note in value["notes"])
    except (KeyError, TypeError, ValueError) as error:
        raise AnchorsError("not a feedback document") from error
