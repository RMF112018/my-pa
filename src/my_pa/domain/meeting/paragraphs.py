"""MPI-DDEP 08: what of a source can be cited, and when words are its own whole words.

A part of a sentence can say the opposite of it, and so can a point of a list without the words
that lead to it. Mail and PDF text is broken into lines anywhere, so a line proves nothing.

* **A passage is a whole paragraph** (`paragraphs`). Its lines are joined up to an empty line, a
  point of a list, a heading, or the next of several lines like `Owner: ...`. An empty line, too,
  is no end where the text before it is unfinished and goes on with a small letter or a digit.
* **A point of a list keeps what leads to it**: `Not approved: \u2022 Change order 12`. That is
  each heading over it, the text just above, or the point that it is under.
* **So does a paragraph**, also over an empty line. Each heading over it leads to it. What
  ends with a colon leads to each paragraph up to the next such text, a list or a heading (`We do
  not accept the following:`). What ends without a final sign leads to the next one (`Bode denied
  that`). A point of a list does the same if it ends with a colon, or has a number or a letter
  and no final sign (`3. Not agreed`).
* **Whether such a text still holds for a second paragraph, nobody can say.** There it is repeated
  with `\u2026` behind it, and no part of that passage stands, with it or without. Only a name of
  a part of the building ends with the next text with a colon (`Gate B:`, `Gate C:`).
* **A short paragraph that is no sentence is a title** (`EXCLUSIONS`, `**Not accepted**`) and leads
  like a numbered one. The next one in capitals, or in bold letters, takes its place.
* **What changes nothing is not repeated**: a closed list of topics (`Budget:`, `Notes`).
* **`\u2026` marks a passage that may be cut off** at that end: at the turn of a page, or where
  what leads to it is too long to repeat.
* **A sentence ends** (`stands_in`) only where the next one plainly begins: not after an
  abbreviation, a single letter or a short word with a capital (`Supt.`, but `Ada.` as well), and
  not before a small letter or a digit. When in doubt it goes on, and then a part of it does not
  stand.

Not seen: a sentence that a later sentence or a later mail takes back, a list of several points with
dashes where the last one is the title of what follows (`- Not agreed`), a list with a colon text
over it where a paragraph follows, a heading of the page before over the next smaller heading, and a
title in the last line of a page over the second paragraph of the next one. A title that is smaller
but looks the same takes the place of the one before (`EXCLUSIONS`, `NIGHT WORK`). A title with a
full stop, with more than ten words, in brackets or in small letters, and `Status: rejected` are
taken for text.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from functools import lru_cache
from typing import Final

__all__ = ["CUT", "POINT", "is_whole", "paragraphs", "stands_in"]

CUT: Final = "\u2026"
#: Before a point of a list that has words that lead to it.
POINT: Final = "\u2022"
#: Behind a text with a colon under which a whole paragraph stands already.
_PERHAPS: Final = f" {CUT}"
_UNSURE: Final = f"{CUT} {POINT}"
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
    r"status|facts|actions?|action items|next steps|follow-ups?)"
    r"|(?:here|below) (?:is|are) (?:the|my|our|an?) "
    r"(?:(?:weekly|daily|monthly|latest|current|short|brief|meeting|project|status) )?"
    r"(?:updates?|notes|minutes|summary|status)"
    r"(?: (?:for|from) (?:(?:this|last|next) (?:week|month)|today|yesterday|the meeting))?"
    # Of a closed list, because any other word can turn round what stands under it.
    r"|schedule|budget|costs?|safety|quality|logistics|procurement|permits?|design|weather|"
    r"manpower|deliver(?:y|ies)|background|purpose|agenda|attendees|agreed|accepted|approved|"
    r"decided",
    re.IGNORECASE,
)
#: The name of a part of the building. The next name takes its place.
_PLACE_NAME: Final = re.compile(
    r"(?:gate|level|floor|area|zone|building|tower|phase|stair|elevator|lobby|roof|grid)"
    r"(?: (?:[a-z]{0,2}\d{1,3}[a-z]?|[a-z]))?",  # no word: `Phase out`
    re.IGNORECASE,
)
#: A line under a heading.
_UNDER: Final = re.compile(r"=+|-{3,}")
_BOLD: Final = re.compile(r"(\*\*|__)(?:(?!\1).)+\1")
_TITLE_WORDS: Final = 10
_SHORT_TITLE: Final = 3
#: With such a word at its end a point goes on in the text after the list.
_OPENS: Final = re.compile(
    r"\b(?:that|to|of|the|an?|and|or|nor|for|with|by|if|when|unless|because|not|no|never|is|are|"
    r"was|were|will|would|must|may|can|cannot|as|than|following|below)$",
    re.IGNORECASE,
)
_NUMBER: Final = re.compile(r"(?:\d{1,3}(?:\.\d{1,3})*[.)]?|[A-Za-z]\))\s+")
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
    heads: list[tuple[float, str]] = []
    held: list[str] = []  # the lines of the passage that is being read
    start, inset, item, blank, named = 0, 0, False, False, False
    points = 0  # of the list that is being read

    def head_of(level: int, words: str) -> None:
        over = [one for one in heads if one[0] < level]
        depth, last = leads[-1] if leads else (_HEAD, "")
        if depth == _PLAIN and (_leads_on(last) or _is_caption(last)):
            over.append((level - 0.5, _as_used(last)))
        heads[:] = [*over, (level, words)]
        leads[:] = [(_HEAD, one) for _, one in heads]

    def close() -> None:
        nonlocal held, points
        if not held:
            return
        said = " ".join(held)
        held = []
        points = points + 1 if item else points
        if item:
            mark = _ITEM.match(said)
            assert mark is not None  # noqa: S101 - `item`
            words = said if mark[1][0].isalnum() else mark[2]
            del leads[_beside(leads, inset, words) :]
            said = _led(leads, words) or said
            leads.append((inset, words))
        elif any(one.isalnum() for one in said):  # a line of dashes leads to nothing
            words = said
            _after_a_point(leads, words, alone=points == 1)
            points = 0
            said = _led(leads, said) or said
            if leads and leads[-1][0] >= 0 and not _leads_on(leads[-1][1]):
                leads[-1] = leads[-1][0], _as_used(leads[-1][1])
            if _leads_on(words):
                _leave(leads, words)
            else:
                over = _finished(words)  # a title is no paragraph that stands under it
                if _is_caption(words):
                    _leave(leads, words)
                leads[:] = [
                    (depth, _as_used(one) if over and depth != _HEAD else one)
                    for depth, one in leads
                    if depth == _HEAD or _leads_on(one) or _is_caption(one)
                ]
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
            head_of(len(line) - len(line.lstrip("#")), head[1])
            points = 0
            made.add(f"{name}, line {n}" if name else f"line:{n}", line)
            blank = named = False
            continue
        if _UNDER.fullmatch(line) and len(held) == 1 and not (item or blank or _finished(held[0])):
            (words,), held = held, []
            head_of(1 if line[0] == "=" else 2, words)
            points = 0
            made.add(f"{name}, line {start}" if name else f"line:{start}", words)
            blank = named = False
            continue
        if mark is None and held:
            if not blank and len(held) == 1 and not item and _stands_over(held[0], line):
                close()
                held, start, item, named = [line], n, False, label
                inset = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip())
                continue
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
    if leads and leads[-1][0] >= 0 and not _leads_on(leads[-1][1]):
        return []
    return [words for depth, words in leads if depth != _HEAD and _leads_on(words)]


def _rank(words: str) -> int:
    """Numbers stand over letters, and letters over dashes."""
    mark = _ITEM.match(words)
    return 2 if mark is None or not mark[1][0].isalnum() else int(mark[1][0].isalpha())


def _beside(leads: Sequence[tuple[int, str]], inset: int, words: str) -> int:
    """From where on the texts no longer lead to this point: it stands beside them, not under."""
    for n, (depth, one) in enumerate(leads):
        under = (_leads_on(one) or _is_title(one)) and _rank(one) < _rank(words)
        if depth >= max(inset, 0) and not under:
            return n
    return len(leads)


def _is_title(point: str) -> bool:
    """`3. Not agreed`: a point with a number or a letter and no final sign."""
    return _rank(point) < 2 and not _finished(point)


@lru_cache(maxsize=256)
def _is_caption(text: str) -> bool:
    """A short paragraph that is no sentence: `EXCLUSIONS`, `**Not accepted**`."""
    said = text.removesuffix(_PERHAPS).rstrip(":")
    bare = said.strip(_AROUND)
    return (
        len(said.split()) <= _TITLE_WORDS
        and bare[:1].isalnum()
        and not bare[:1].islower()
        and not bare.endswith((",", ";", ".", "!", "?"))
        and _OPENS.search(bare) is None
        and _NAMED.match(said) is None
        and _GREETS.fullmatch(said) is None
    )


def _look(text: str) -> str:
    """How a title is set apart. Titles of one look stand beside each other."""
    said = text.removesuffix(_PERHAPS).rstrip(":")
    if _BOLD.fullmatch(said):
        return "bold"
    return "capitals" if said.isupper() else ""


def _stands_over(title: str, line: str) -> bool:
    """A title with its text in the next line, and no empty line between them. Between a short
    first line of a paragraph and a title nobody can tell."""
    look = _look(title)
    short = look != "" or len(title.split()) <= _SHORT_TITLE
    return (
        short
        and _is_caption(title)
        and not _leads_on(title)
        and _look(line) != (look or "capitals")
        and line.strip(_AROUND)[:1].isupper()
    )


def _as_used(title: str) -> str:
    """Over a second paragraph: as a text with a colon there, and never whole."""
    return _perhaps(title if _leads_on(title) else f"{title}:")


def _after_a_point(leads: list[tuple[int, str]], words: str, *, alone: bool) -> None:
    """A paragraph after a list, which is over unless its last point leads on."""
    if not leads or leads[-1][0] < 0 or _leads_on(leads[-1][1]):
        return
    depth, last = leads[-1]
    over = [one for one in leads if one[0] != _HEAD and _leads_on(one[1])]
    captions = [
        (at, _as_used(one))
        for at, one in leads
        if at == _PLAIN and _is_caption(one) and (_look(one) or not _leads_on(one))
    ]
    alone = alone and len(leads) == _headings(leads) + 1
    if _rank(last) == 2 and not _finished(last) and (alone or _OPENS.search(last)):
        leads[-1] = depth, _perhaps(last)  # `- Bode denied that`
        return
    if _is_title(last):
        # In a longer list it may be no more than its last point.
        leads[-1] = depth, _perhaps(last) if over else last
        return
    titles = [(at, _as_used(one)) for at, one in leads[:-1] if at >= 0 and _is_title(one)]
    if _leads_on(words):  # whether the text over the list holds for this, too, nobody can say
        titles = [(at, _perhaps(one)) for at, one in over] + titles
    leads[:] = [
        *leads[: _headings(leads)],
        *(one for one in captions if one not in titles),
        *titles,
    ]


def _leave(leads: list[tuple[int, str]], words: str) -> None:
    """What a further text with a colon ends: the one before it, if that is a name or a topic and
    something stands under it."""
    leads[:] = [one for one in leads if one[0] == _HEAD or _leads_on(one[1]) or _is_caption(one[1])]
    depth, last = leads[-1] if leads else (_HEAD, "")
    beside = _look(last) != "" and _look(last) == _look(words) and not _is_name(words)
    if depth != _HEAD and last.endswith(_PERHAPS) and (_is_topic(last) or _is_name(last) or beside):
        leads.pop()
    if sum(len(one) for _, one in leads) > 2 * _LEAD:  # more than is ever repeated
        leads[:] = [*leads[: _headings(leads)], (_PLAIN, f"{CUT}:")]


def _bare(text: str) -> str:
    """Without its number, its colon and the signs around it."""
    said = text.removesuffix(_PERHAPS).strip(_AROUND).removesuffix(":").strip(_AROUND)
    return _NUMBER.sub("", said, count=1).strip(_AROUND)


# What leads to a passage is asked about again for each passage that it leads to.
@lru_cache(maxsize=256)
def _is_topic(text: str) -> bool:
    return _NEUTRAL.fullmatch(_bare(text)) is not None


@lru_cache(maxsize=256)
def _is_name(text: str) -> bool:
    return _PLACE_NAME.fullmatch(_bare(text)) is not None


def _perhaps(text: str) -> str:
    return text if text.endswith(_PERHAPS) else text + _PERHAPS


@lru_cache(maxsize=256)
def _leads_on(text: str) -> bool:
    return text.removesuffix(_PERHAPS).rstrip(_AROUND).endswith(":")


def _finished(text: str) -> bool:
    """Whether nothing is left open at the end of this paragraph."""
    said = text.rstrip(_AROUND)
    word = _LAST_WORD.search(said[-40:-1])
    return said.endswith(("!", "?")) or (
        said.endswith(".") and (word is None or word[1].casefold() not in _SHORT)
    )


def _led(leads: Sequence[tuple[int, str]], words: str) -> str | None:
    """The words with what leads to them. `None`: nothing does."""
    over = [_end_of(one) for _, one in leads if not _is_topic(one)]
    if not over:
        return None
    before = f" {POINT} ".join(over)
    return f"{before if len(before) <= _LEAD else CUT} {POINT} {words}"


@lru_cache(maxsize=256)
def _end_of(text: str) -> str:
    """Of a long text only its last sentence leads to what follows."""
    if len(text) <= _LEAD:
        return text
    begin = max((end + 1 for end in _ends(text)), default=0)
    return text[begin:] if _closed(text[:begin]) else text


def _headings(leads: Sequence[tuple[int, str]]) -> int:
    return sum(1 for depth, _ in leads if depth == _HEAD)


def is_whole(passage: str) -> bool:
    """Whether nothing says that the passage is cut off, or that what leads to it may not hold."""
    return not (passage.startswith(CUT) or passage.endswith(CUT) or _UNSURE in passage)


def stands_in(text: str, passage: str) -> bool:
    """Whether the text is one or more whole sentences of the passage, one after the other."""
    said = " ".join(passage.split())
    if POINT not in said and (mark := _ITEM.match(said)) and not mark[1][0].isalpha():
        said = mark[2]
    elif head := _HEADING.match(said):
        said = head[1]
    if not text or _UNSURE in said:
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
