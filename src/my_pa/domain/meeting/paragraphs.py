"""MPI-DDEP 08: what of a source can be cited, and when words are its own whole words.

A part of a sentence can say the opposite of it, and so can a point of a list without the words
that lead to it. Mail and PDF text is broken into lines anywhere, so a line proves nothing.

* **A passage is a whole paragraph** (`paragraphs`). Its lines are joined up to an empty line, a
  point of a list, a heading, or the next of several lines like `Owner: ...`. An empty line, too,
  is no end where the text before it is unfinished and goes on with a small letter or a digit.
* **A point of a list keeps what leads to it**: `Not approved: \u2022 Change order 12`. That is
  the heading, the text just above, or the point that it is under.
* **So does a paragraph**, also over an empty line. What ends with a colon leads to each paragraph
  up to the next such text, a list or a heading (`We do not accept the following:`). What ends
  without a final sign leads to the next one (`Bode denied that`).
* **`\u2026` marks a passage that may be cut off** at that end: at the turn of a page, or where
  what leads to it is too long to repeat.
* **A sentence ends** (`stands_in`) only where the next one plainly begins: not after an
  abbreviation, a single letter or a short word with a capital (`Supt.`, but `Ada.` as well), and
  not before a small letter or a digit. When in doubt it goes on, and then a part of it does not
  stand.

Not seen: a sentence that a later sentence takes back, a heading over running text, a last point of
a list that the text after it goes on with, and what stands further above than the text that leads
to a paragraph.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from typing import Final

__all__ = ["CUT", "POINT", "is_whole", "paragraphs", "stands_in"]

CUT: Final = "\u2026"
#: Before a point of a list that has words that lead to it.
POINT: Final = "\u2022"
#: More than this is not repeated before each point.
_LEAD: Final = 300
#: How far a heading and a paragraph are "set in": less than every point of a list.
_HEAD: Final = -2
_PLAIN: Final = -1

_ITEM: Final = re.compile(r"([-*\u2022\u25aa\u25e6\u2013]|\d{1,3}[.)]|[A-Za-z]\))\s+(\S.*)")
_HEADING: Final = re.compile(r"#{1,6}\s+(\S.*)")
#: `Owner: Bode`, `[00:12] Ada Moss: yes`.
_NAMED: Final = re.compile(r"(?:\[?[\d:.]+\]?\s+)?[A-Z][\w .,'/()&-]{0,40}:\s+\S")
#: The line a mail begins with. It leads to nothing.
_GREETS: Final = re.compile(
    r"(?:(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\b[^.:;]{0,40}"
    r"|all|team|everyone)[,!]",
    re.IGNORECASE,
)
_ENDED: Final = re.compile(r"[.!?][\"'\u201d\u2019)\]]*$")
#: Signs around the end of a text, as of a quotation or of bold letters.
_AROUND: Final = "\"'\u201d\u2019)]*_ "
_GOES_ON: Final = re.compile(r"[\"'\u201c\u2018(\[]*[a-z0-9]")
_NOT_PLAIN: Final = re.compile("[\\x00-\\x1f\\x7f<>|`\\\\\u00ad\u200b-\u200f\u2028-\u202e\ufeff]")

_MARK: Final = re.compile(r"[.!?][\"'\u201d\u2019)\]]*(?= )")
_BEGINS: Final = re.compile(r"[\"'\u201c\u2018(\[]*[^\W\d_a-z]")
#: A word with a capital that is no longer than this may be a short form of any title.
_TITLE: Final = 5
#: Words that a full stop shortens.
_ABBREVIATIONS: Final = (
    "mr mrs ms dr prof sr jr st ste no nos nr art sec para par fig figs dwg dwgs sht rev vol ch pt "
    "approx ca est max min avg inc ltd co corp llc bros dept div assn intl gov sen rep gen col "
    "capt lt sgt hon messrs jan feb mar apr jun jul aug sep sept oct nov dec mon tue tues wed thu "
    "thur thurs fri sat sun ave blvd rd hwy ft in sq cu lb lbs oz yd yds gal hr hrs mins secs vs "
    "etc al cf viz incl excl ext tel attn ref re qty ea typ sim temp misc bldg flr rm apt "
    "supt engr eng mgr asst assoc exh sect arch archt struct mech elec elev plumb civ contr "
    "subcontr subs constr insp admin super supv reps spec specs equip matl mfr mfg conc "
    "addl addn alt dim horiz vert cont ctr qty dept mun twp cty bd comm commr pres atty attys "
    "a.m p.m e.g i.e u.s u.s.a n.t.s o.c w.r.t"
)
_SHORT: Final = frozenset(_ABBREVIATIONS.split())
#: What leads to a point and changes nothing of what it says.
_NEUTRAL: Final = re.compile(
    r"(?:meeting |general |key )?(?:notes|minutes|summary|points|decisions|discussion|updates?|"
    r"status|facts|actions?|action items|next steps|follow-ups?):?",
    re.IGNORECASE,
)
#: Single quotation marks that begin and end a quotation, and are no apostrophe.
_QUOTES: Final = re.compile(r"(?<!\w)['\u2018](?=\w)")
_UNQUOTES: Final = re.compile(r"(?<=[\w.!?,])['\u2019](?!\w)")
_LAST_WORD: Final = re.compile(r"[\"'\u201c\u2018(\[]*([^\s\"'\u201c\u2018(\[]+)$")


class _Text:
    """The passages in the order of the source, while they are made."""

    def __init__(self) -> None:
        self.places: list[str] = []
        self.texts: list[str] = []

    def add(self, place: str, text: str) -> None:
        self.places.append(place)
        self.texts.append(text)


def paragraphs(parts: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Each passage by the place of its first line. Runs of blanks are one blank, as in every
    text of a brief. A part begins anew, but for the page of a document."""
    made = _Text()
    labels: Counter[str] = Counter()
    before: tuple[str, int] | None = None
    above: Sequence[str] = ()
    for label, text in parts:
        name = " ".join(_NOT_PLAIN.sub(" ", label).split())
        labels[name] += 1
        if name and labels[name] > 1:
            name = f"{name} ({labels[name]})"
        first = len(made.texts)
        turned = before is not None and _is_page(before[0]) and _is_page(label)
        above = _part(made, name, text, above if turned else ())
        if before is not None and turned:
            _turn(made, before[1], first)
        before = label, first
    return dict(zip(made.places, made.texts, strict=True))


def _is_page(label: str) -> bool:
    return re.match(r"page\b", label) is not None


def _turn(made: _Text, last: int, first: int) -> None:
    """A page ends anywhere, and its last and first lines may be printed on every page."""
    texts = made.texts
    if first == len(texts):
        return
    goes_on = False
    for n in range(first, min(first + 2, len(texts))):
        if _GOES_ON.match(texts[n]) and not _ITEM.match(texts[n]):
            texts[n], goes_on = f"{CUT} {texts[n]}", True
    unfinished = [n for n in range(max(last, first - 2), first) if not _ENDED.search(texts[n])]
    for n in unfinished:
        texts[n] = f"{texts[n]} {CUT}"
    if unfinished and not goes_on:
        texts[first] = f"{CUT} {texts[first]}"


def _part(made: _Text, name: str, text: str, above: Sequence[str] = ()) -> list[str]:
    """`above`: what leads to the text, from the page before. The answer is for the next one."""
    #: What leads to the next passage: how far it is set in, and its words.
    leads: list[tuple[int, str]] = [(_PLAIN, one) for one in above]
    held: list[str] = []  # the lines of the passage that is being read
    start, inset, item, blank, named = 0, 0, False, False, False
    used = bool(above)  # a whole paragraph stands under the last text with a colon

    def close() -> None:
        nonlocal held, used
        if not held:
            return
        said = " ".join(held)
        held = []
        if item:
            while leads and leads[-1][0] >= inset:
                leads.pop()
            mark = _ITEM.match(said)
            assert mark is not None  # noqa: S101 - `item`
            words = said if mark[1][0].isalnum() else mark[2]
            said = _led(leads, words) or said
            leads.append((inset, words))
        elif any(one.isalnum() for one in said):  # a line of dashes leads to nothing
            if leads and leads[-1][0] >= 0:
                del leads[_headings(leads) :]  # the list is over, and what led to it
            words, said = said, _led(leads[_headings(leads) :], said) or said
            if _leads_on(words):
                leads[:] = [one for one in leads if one[0] == _HEAD or not used]
                if sum(len(one) for _, one in leads) > 2 * _LEAD:  # more than is ever repeated
                    leads[:] = [*leads[: _headings(leads)], (_PLAIN, f"{CUT}:")]
            else:
                leads[:] = [one for one in leads if one[0] == _HEAD or _leads_on(one[1])]
            used = not _leads_on(words)
            if not _GREETS.fullmatch(words):
                leads.append((_PLAIN, words))
        made.add(f"{name}, line {start}" if name else f"line:{start}", said)

    for n, raw in enumerate(text.splitlines(), 1):
        line = " ".join(raw.split())
        if not line:
            blank = True
            continue
        mark, head = _ITEM.match(line), _HEADING.match(line)
        unfinished = bool(held) and not _ENDED.search(held[-1])
        label = _NAMED.match(line) is not None
        if head is not None:
            close()
            leads[:] = [(_HEAD, head[1])]
            made.add(f"{name}, line {n}" if name else f"line:{n}", line)
            blank = named = False
            continue
        if mark is None and held:
            goes_on = unfinished and _GOES_ON.match(line) is not None
            greeted = len(held) == 1 and _GREETS.fullmatch(held[0]) is not None
            if not greeted and ((not blank and not (label and named)) or (blank and goes_on)):
                held.append(line)
                blank = False
                continue
        if held:
            close()
        if leads and leads[-1][0] == _PLAIN and not _leads_on(leads[-1][1]):
            # Just above a point it leads to it. Else it does only if it is not finished, and not
            # as one of several lines like `Owner: ...`.
            of_its_own = mark is None and label and named
            if of_its_own or (blank and _finished(leads[-1][1])):
                leads.pop()
        held, start = [line], n
        item, named, blank = mark is not None, label, False
        inset = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip())
    close()
    if leads and leads[-1][0] >= 0:
        return []
    return [words for depth, words in leads if depth == _PLAIN and _leads_on(words)]


def _leads_on(text: str) -> bool:
    return text.rstrip(_AROUND).endswith(":")


def _finished(text: str) -> bool:
    """Whether nothing is left open at the end of this paragraph."""
    said = text.rstrip(_AROUND)
    word = _LAST_WORD.search(said[-40:-1])
    return said.endswith(("!", "?")) or (
        said.endswith(".") and (word is None or word[1].casefold() not in _SHORT)
    )


def _led(leads: Sequence[tuple[int, str]], words: str) -> str | None:
    """The words with what leads to them. `None`: nothing does."""
    over = [_end_of(one) for _, one in leads if not _NEUTRAL.fullmatch(one)]
    if not over:
        return None
    before = f" {POINT} ".join(over)
    return f"{before if len(before) <= _LEAD else CUT} {POINT} {words}"


def _end_of(text: str) -> str:
    """Of a long text only its last sentence leads to what follows."""
    if len(text) <= _LEAD:
        return text
    begin = max((end + 1 for end in _ends(text)), default=0)
    return text[begin:] if _closed(text[:begin]) else text


def _headings(leads: Sequence[tuple[int, str]]) -> int:
    return sum(1 for depth, _ in leads if depth == _HEAD)


def is_whole(passage: str) -> bool:
    """Whether nothing says that the passage is cut off."""
    return not (passage.startswith(CUT) or passage.endswith(CUT))


def stands_in(text: str, passage: str) -> bool:
    """Whether the text is one or more whole sentences of the passage, one after the other."""
    said = " ".join(passage.split())
    if POINT not in said and (mark := _ITEM.match(said)) and not mark[1][0].isalpha():
        said = mark[2]
    elif head := _HEADING.match(said):
        said = head[1]
    if not text:
        return False
    if text == said:
        return is_whole(said)
    ends = _ends(said)
    # With what leads to it a point is one whole: a later sentence of it says less than it does.
    begins = [0] if POINT in said else [0, *(end + 1 for end in ends)]
    if said.startswith(CUT):
        begins = begins[1:]
    stops = {*ends, *([len(said)] if _ENDED.search(said) else [])}
    return any(
        begin + len(text) in stops
        and said.startswith(text, begin)
        and _closed(said[:begin])
        and _closed(text)
        for begin in begins
    )


def _ends(said: str) -> list[int]:
    """Where a sentence plainly ends and another one plainly begins."""
    found = []
    for mark in _MARK.finditer(said):
        if not _BEGINS.match(said, mark.end() + 1):
            continue
        if mark[0] == ".":
            last = _LAST_WORD.search(said, max(0, mark.start() - 40), mark.start())
            written = "" if last is None else last[1]
            word = written.casefold()
            initial = len(word) < 2 and not word.isdigit()
            title = len(word) <= _TITLE and word.isalpha() and written[0].isupper()
            if initial or title or word in _SHORT or re.fullmatch(r"(?:\w\.)+\w", word):
                continue
        found.append(mark.end())
    return found


def _closed(text: str) -> bool:
    """Whether every quotation and every bracket that begins in the text also ends in it."""
    quotes = len(_QUOTES.findall(text))
    return (
        text.count('"') % 2 == 0
        and text.count("\u201c") == text.count("\u201d")
        and text.count("\u00ab") == text.count("\u00bb")
        and quotes in (0, len(_UNQUOTES.findall(text)))
        and text.count("(") == text.count(")")
        and text.count("[") == text.count("]")
    )
