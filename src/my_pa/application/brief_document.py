"""MPI-DDEP 07: a brief as a document of bound parts, and the one Markdown that comes of it.

No worker writes the text of a brief. It hands in a document (`evidence-brief-v1`) whose parts
say what stands where, and `project` makes the Markdown, the layout codes, page 1, the tables,
the counts and the titles and questions of the structured prep from it. So one fact has one
origin in all of these places. **No free text stands without its mark.** Every part is one of these:

| Part | Its words come from |
| --- | --- |
| `item`, `items`, `table`, `count` | the project's register, in the version that was admitted |
| `claim` | a claim of a lane report, which the independent reader judged at its passages, or one
that it did not find there word for word, and then marked as not confirmed |
| `quote`, `conflict` | a passage, word for word, by the digest that the reader found |
| `question`, `proposal`, `unknown` | the worker, once the reader judged that it claims nothing |
| `conclusion` | the research client, in its own words, marked as not confirmed |
| `invitation`, and a topic's title | the invitation as the reader found it, shown as its words |

**A judgement** (`research-text-judgement-v1`) is a record in the reader's own store. It names
the request, the digest of exactly this text, its kind, and the passages that it rests on. The
worker cannot write there. One that is of another request, or was taken back, is none. A text
without a judgement is refused, whatever it says: nothing here looks for forbidden words. **The
reader's last word counts, also when it cannot be read**: then what it speaks of is not judged,
and if even that is not to be seen, nothing that the reader judged before it stands.

**A conclusion** (the owner, 2026-12-31) may say what no source says. It is always shown with
`CONCLUSION` before it and with what it rests on: claims that stand in the details of the same
topic, items of the register, or both. The reader's judgement of one says only that this basis is
there, never that the conclusion is right. It names no item in its words (`brief_items`).

**A claim that the reader could not confirm** refuses nothing. It stands as the researcher wrote
it, with its source and with `STATEMENT` before it, in every place. Its judgement is of a kind of
its own (`unconfirmed`), which says only that the places it names are there.

**Sources are told as a person would** (the owner, 2026-12-31): `SourceReceipt.cited`. No id of
anything, no version and no line number is shown; what a part is bound to is kept beside the brief.

**Where a statement stands is part of what it says.** So a claim stands only under the topic that
it was made for, on page 1 only if its own details have it too, and there with the name of its
source. A statement that says "it" or "they" for its subject is refused: it would be read as
being about whatever stands above it. And the reader judges the finished brief once more, as a
whole (`research-brief-judgement-v1`, `brief_reading`).

What this proves is where each statement comes from, and that somebody else judged it, alone and
in its place. Whether the judgement was right is the reader's to answer for; nothing here reads
meaning.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from my_pa.application.brief_items import count_text, names_an_item, project_item, project_row
from my_pa.application.open_items import OpenItem, OpenItems, day_of
from my_pa.application.research_admission import Kept, Roster
from my_pa.domain.common.citation import without_moment
from my_pa.domain.meeting.notebook_enriched import _NOT_ON_PAGE_ONE as NOT_ON_PAGE_ONE
from my_pa.domain.meeting.paragraphs import is_whole
from my_pa.domain.meeting.prep import PrepItemInput, PrepItemKind
from my_pa.domain.meeting.refresh_result import Delta, DeltaItem, DeltaKind

if TYPE_CHECKING:
    from my_pa.application.joint_research import Evidence, Plan, SourceReceipt

__all__ = [
    "CONCLUSION",
    "DOCUMENT",
    "HEADINGS",
    "JUDGEMENT",
    "READING",
    "STATEMENT",
    "Judgements",
    "Projection",
    "claim_fault",
    "project",
    "project_delta",
    "quote_fault",
    "text_sha256",
    "texts_of",
]

DOCUMENT: Final = "evidence-brief-v1"
JUDGEMENT: Final = "research-text-judgement-v1"
#: The same reader's judgement of a finished brief (`brief_reading`).
READING: Final = "research-brief-judgement-v1"
#: Headings that say nothing. Any other heading is the title of a topic.
HEADINGS: Final = frozenset(
    {"Purpose", "Decisions", "Open items", "Other matters", "Questions", "Background",
     "Risks", "Next steps", "What changed"}
)  # fmt: skip
_ABOUT: Final = "About this brief"
_KEY: Final = "Key topics"
_FIELDS: Final = ("asks", "owner", "status", "due", "source")
#: The mark of whatever the research client concluded or summed up by itself.
CONCLUSION: Final = "Conclusion, not confirmed by My PA: "
#: The mark of a researcher's claim that is not word for word in the source it names.
STATEMENT: Final = "Statement, not confirmed by My PA: "
#: Behind a conclusion, of what it rests on.
_IN_PART: Final = " Not all of this is confirmed."
#: What the reader may say a text is.
_KINDS: Final = frozenset(
    {"claim", "unconfirmed", "question", "proposal", "unknown", "title", "invitation",
     "conclusion"}
)  # fmt: skip
_LABEL: Final = {"question": "Question: ", "proposal": "Proposal: ", "unknown": "Not known: "}
_JUDGED: Final = frozenset(
    {"schema", "request_sha256", "scope_id", "kind", "text_sha256", "verdict", "sources",
     "reader", "started_at", "finished_at"}
)  # fmt: skip
_READ_KEYS: Final = frozenset({"schema", "brief", "verdict", "reader", "started_at", "finished_at"})
_PLACE: Final = frozenset({"source_id", "version", "locator", "passage_sha256"})
_PART_KEYS: Final[Mapping[str, frozenset[str]]] = {
    "item": frozenset({"kind", "item_id", "fields"}),
    "items": frozenset({"kind", "item_ids"}),
    "table": frozenset({"kind"}),
    "count": frozenset({"kind", "of"}),
    "claim": frozenset({"kind", "claim_id"}),
    "quote": frozenset({"kind", "source_id", "version", "locator", "text"}),
    "conflict": frozenset({"kind", "item_id", "field", "source_id", "version", "locator", "text"}),
    "question": frozenset({"kind", "text"}),
    "proposal": frozenset({"kind", "text"}),
    "unknown": frozenset({"kind", "text"}),
    "invitation": frozenset({"kind", "text"}),
    "conclusion": frozenset({"kind", "text", "claim_ids", "item_ids"}),
}
#: These could end the line, open a code or a table cell, or not be seen at all.
_NOT_PLAIN: Final = re.compile(
    "[\\x00-\\x1f\\x7f<>|`\\\\\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff]"
)
#: Words that stand for a subject which is somewhere else. No list of false statements: a text
#: with one of these can be written with its subject, and then says the same in every place.
_ELSEWHERE: Final = re.compile(
    r"\b(?:[Ii]t|[Ii]ts|[Ii]tself|[Tt]hey|[Tt]hem|[Tt]heirs?|[Hh]e|[Hh]im|[Hh]is|[Ss]he|[Hh]ers?"
    r"|[Tt]he (?:former|latter|above))\b"
    r"|(?:^|[.;:?!]\s+)(?:[Tt]his|[Tt]hat|[Tt]hese|[Tt]hose|[Bb]oth|[Nn]either|[Ss]ame|[Dd]itto)\b"
)
#: "Its" and "their" say whose only where the sentence begins with the one that they mean: "The
#: contractor finished its inspection", but not "The key to its gate" or "Evan Bode has its key".
_POSSESSIVE: Final = re.compile(r"\b(?:its|their)\b")
_SENTENCE: Final = re.compile(r"(?<=[.;:?!])\s+")
_SUBJECT: Final = re.compile(
    r"(?:(?:On|In|At|By|After|Before|Since) [^,]{1,40}, )?(?:[Tt]he|[Aa]n?|[Ee]ach|[Ee]very)"
    r"(?! (?:\S+ ){1,3}(?:to|of|for|in|on|at|from|with|by|under|over|behind|near) (?:its|their)\b)"
    r" (?:\S+ ){2,}?(?:its|their)\b"
)
#: An id of the system is no name that a reader knows a source by. A name can have a "_" too.
_ID: Final = re.compile(
    r"(?:\b|_)(?=[0-9]*[a-f])[0-9a-f]{12,}\b"
    r"|\b[a-z]{2,12}_(?=[A-Za-z0-9]{8,}\b)[A-Za-z]*[0-9]+[A-Za-z]"
)
#: The same in a client's own words, where no source can be meant: also the ids of a mail
#: program, long numbers and paths.
_ANY_ID: Final = re.compile(
    _ID.pattern + r"|\b[a-z]{2,12}_(?=\w*\d)[A-Za-z0-9]{5,}|\b[a-z]{2,8}_[a-z]{10,}\b"
    r"|(?<!\w)(?=\w*[a-z])(?=\w*[A-Z])(?=\w*\d)\w{16,}"
    r"|\b[A-Za-z]{26,}\b|\b\d{12,}\b|\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b"
    r"|(?<!\w)/[\w.@-]+/[\w.@-]+|\b(?:[\w@-]+/)+[\w@-]+\.[a-z]{2,4}\b"
)
_ADDRESS: Final = re.compile(
    r"\b(?:[a-z][a-z0-9+.-]*://|www\.)\S+?(?=[.,;:!?)\]]*(?:\s|$))", re.IGNORECASE
)
#: What stands for an address in a claim with a mark. An address can have an id in it.
_AN_ADDRESS: Final = "(web address)"
#: What only My PA says: that something is confirmed, and its citations.
_MY_PA_SAYS: Final = re.compile(
    r"(?i:\b(?:confirmed|verified|checked|proven) by my ?pa\b"
    r"|\bmy ?pa (?:has |have |had )?(?:also )?(?:confirm|verif|check|prov)\w*)"
    r"|[(\[](?:From |Rests on )?(?:Email from|Notes from the meeting|Transcript of the meeting"
    r"|Prep for the meeting|Invitation to the meeting|Handwritten notes in the notebook"
    r"|File [^()]{1,120}\.[a-z]{2,4}\b)"
)
_SHA: Final = re.compile(r"[0-9a-f]{64}")
_MAX_TEXT: Final = 2_000
_MAX_PARTS: Final = 400


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(record: Mapping[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, ensure_ascii=False)


class _RefusedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Projection:
    """`body` is `None` when a part was refused; then `reasons` says each one."""

    body: bytes | None
    reasons: tuple[str, ...] = ()
    #: Topic by topic, the heading under which it stands.
    sections: Mapping[str, str] = field(default_factory=dict)
    items: tuple[PrepItemInput, ...] = ()
    #: Each part with what it is bound to: ids, versions, places and digests, never text.
    bound: tuple[Mapping[str, object], ...] = ()
    document_sha256: str = ""


class Judgements:
    """What the independent reader judged for one request, out of its own store.

    Only what a reader wrote is looked at. In the order of the store each record sets what it
    speaks of anew, so a malformed or late one takes back what stood before it.
    """

    def __init__(
        self,
        plan: Plan,
        evidence: Evidence,
        kept: Sequence[Kept],
        roster: Roster | None,
        now: datetime,
    ) -> None:
        self._plan, self._evidence = plan, evidence
        self._said: dict[tuple[str, str], tuple[Mapping[str, Any], str]] = {}
        self._whole: dict[str, str] = {}
        #: The digest of each judgement that a text of the brief rests on. The write asks for them.
        self.used: set[str] = set()
        if roster is None:
            return
        for one in sorted(kept, key=lambda k: k.written_at):
            if one.written_by not in roster.readers:
                continue
            try:
                body = json.loads(one.body)
                schema = body["schema"]
            except (KeyError, TypeError, ValueError, RecursionError):
                body, schema = {}, None
            if schema == READING:
                self._read_whole(body, one, now)
            elif schema == JUDGEMENT:
                self._read_text(body, one, now)
            else:
                self._said.clear()
                self._whole.clear()

    def _in_time(self, body: Mapping[str, Any], one: Kept, now: datetime) -> bool:
        begun = datetime.fromisoformat(body["started_at"])
        ended = datetime.fromisoformat(body["finished_at"])
        if one.written_by != body["reader"]:
            return False
        return self._plan.cutoff <= begun <= ended <= one.written_at <= now

    def _read_text(self, body: Mapping[str, Any], one: Kept, now: datetime) -> None:
        sha = body.get("text_sha256")
        if not isinstance(sha, str) or _SHA.fullmatch(sha) is None:
            self._said.clear()
            return
        try:
            kind = body["kind"]
            well = body.keys() == _JUDGED and body["request_sha256"] == self._plan.chain[0]
            well = well and kind in _KINDS and self._in_time(body, one, now)
            stands = well and body["verdict"] == "stands" and self._places_stand(body)
        except (KeyError, TypeError, ValueError, AttributeError):
            well = stands = False
        # One that is not well formed may have meant any kind of this text.
        for name in [(kind, sha)] if well else [(each, sha) for each in _KINDS]:
            self._said.pop(name, None)
        if stands:
            self._said[(kind, sha)] = (body, one.sha256)

    def _read_whole(self, body: Mapping[str, Any], one: Kept, now: datetime) -> None:
        try:
            of = body["brief"]
            well = body.keys() == _READ_KEYS and isinstance(of, dict)
            well = well and body["verdict"] in ("stands", "refused", "withdrawn")
            well = well and self._in_time(body, one, now)
            stands = well and body["verdict"] == "stands"
        except (KeyError, TypeError, ValueError, AttributeError):
            well = stands = False
        if not stands:
            # Whatever it was said of: a reader that takes back one has to read again.
            self._whole.clear()
        else:
            self._whole[_canonical(of)] = one.sha256

    def whole(self, subject: Mapping[str, object]) -> str | None:
        """The digest of the reading of exactly this finished brief, or `None`."""
        return self._whole.get(_canonical(subject))

    def _places_stand(self, body: Mapping[str, Any]) -> bool:
        if body["scope_id"] not in self._plan.scopes:
            return False
        for place in body["sources"]:
            if place.keys() != _PLACE:
                return False
            found = self.found(place["source_id"], place["version"])
            if (
                found is None
                or found.scope_id != body["scope_id"]
                or dict(found.places).get(place["locator"]) != place["passage_sha256"]
            ):
                return False
        return True

    def found(self, source_id: str, version: str) -> SourceReceipt | None:
        """One source as the reader found it, there before the cutoff and still standing."""
        for one in self._evidence.receipts:
            if (one.source_id, one.version) == (source_id, version):
                fits = one.available_at < self._plan.cutoff and one.authority not in (
                    "superseded", "withdrawn",
                )  # fmt: skip
                return one if fits else None
        return None

    def of(self, text: str, *kinds: str) -> tuple[Mapping[str, Any], str]:
        for kind in kinds:
            held = self._said.get((kind, text_sha256(text)))
            if held is None:
                continue
            body = held[0]
            if kind in ("claim", "unconfirmed") and not body["sources"]:
                continue
            if kind == "invitation" and not self._of_the_invitation(body):
                continue
            self.used.add(held[1])
            return held
        raise _RefusedError("text_not_judged")

    def _of_the_invitation(self, body: Mapping[str, Any]) -> bool:
        found = [self.found(s["source_id"], s["version"]) for s in body["sources"]]
        return bool(found) and all(one is not None and one.lane == "MEETINGS" for one in found)


def _plain(text: object) -> str:
    if not isinstance(text, str) or not text or text != " ".join(text.split()):
        raise _RefusedError("text_not_one_line")
    if len(text) > _MAX_TEXT or _NOT_PLAIN.search(text):
        raise _RefusedError("text_not_plain")
    return text


def _own_subject(text: str) -> str:
    """The text, if it says itself what it is about."""
    own = " ".join(
        _POSSESSIVE.sub("the", one) if _SUBJECT.match(one) else one for one in _SENTENCE.split(text)
    )
    if _ELSEWHERE.search(own):
        raise _RefusedError("subject_not_named")
    return text


def _ended(text: str) -> str:
    return text if text[-1] in ".?!" else f"{text}."


def claim_fault(text: object, *, confirmed: bool) -> str | None:
    """Why no brief can show this claim, whatever its source says. `None`: one can."""
    try:
        said = _own_subject(_plain(text))
    except _RefusedError as why:
        return why.reason
    # In the words of a source such a sign is the source's own.
    # A mail is full of addresses: a claim that has one is shown, but without it.
    return None if confirmed else _own_words_fault(_ADDRESS.sub("", said))


def _marked(text: str) -> str:
    return f"{STATEMENT}{_ADDRESS.sub(_AN_ADDRESS, text)}"


def _own_words_fault(text: str) -> str | None:
    """What a client's own words never have."""
    if _ANY_ID.search(text) or _ADDRESS.search(text):
        return "text_names_an_id"
    return "text_speaks_for_my_pa" if _MY_PA_SAYS.search(text) else None


def quote_fault(text: str) -> str | None:
    """Why no brief can quote this passage as a whole. `None`: one can."""
    try:
        said = _own_subject(_plain(text))
    except _RefusedError as why:
        return why.reason
    return None if is_whole(said) and '"' not in said else "passage_not_found"


@dataclass
class _Maker:
    plan: Plan
    claims: Mapping[str, tuple[Mapping[str, Any], Mapping[str, Any]]]
    register: OpenItems
    judged: Judgements
    zone: str
    today: Any
    bound: list[Mapping[str, object]] = field(default_factory=list)
    #: The topic whose section or key topic is being made, and the claims in each one's details.
    topic: str | None = None
    detailed: dict[str, set[str]] = field(default_factory=dict)
    #: The conclusions in the details: topic, words, claims and items.
    concluded: set[tuple[str, str, frozenset[str], frozenset[str]]] = field(default_factory=set)
    #: Whether a claim is shown that My PA did not confirm.
    unconfirmed: bool = False

    def bind(self, kind: str, **to: object) -> None:
        self.bound.append({"part": len(self.bound) + 1, "kind": kind, "under": self.topic, **to})

    def item(self, item_id: object) -> OpenItem:
        for one in self.register.items:
            if one.item_id == item_id:
                return one
        raise _RefusedError("item_not_in_the_register")

    # ---- the parts ---------------------------------------------------------------------

    def part(self, given: Mapping[str, Any], *, first_page: bool) -> str:
        kind = given.get("kind")
        if not isinstance(kind, str) or kind not in _PART_KEYS:
            raise _RefusedError("part_not_known")
        if given.keys() != _PART_KEYS[kind]:
            raise _RefusedError("part_not_complete")
        made: str = getattr(self, f"_{kind}")(given, first_page)
        return made

    def _of_register(self, kind: str, *items: str) -> None:
        self.bind(kind, register=self.register.record_key, items=list(items))

    def _item(self, given: Mapping[str, Any], first_page: bool) -> str:
        name, fields = given["item_id"], given["fields"]
        if not isinstance(fields, list) or not set(fields) <= set(_FIELDS):
            raise _RefusedError("field_not_known")
        if name in self.register.others:
            # The register gives no words for a closed one, and its id says nothing to a reader.
            raise _RefusedError("closed_item_has_no_words")
        item = self.item(name)
        self._of_register("item", item.item_id)
        shown = [f for f in _FIELDS if f in fields and not (first_page and f in ("due", "source"))]
        return f"- {project_item(item, self.zone, fields=shown)}"

    def _items(self, given: Mapping[str, Any], first_page: bool) -> str:
        names = given["item_ids"]
        if not isinstance(names, list) or not names or len(set(map(str, names))) != len(names):
            raise _RefusedError("part_not_complete")
        items = [self.item(name) for name in names]
        self._of_register("items", *(item.item_id for item in items))
        return self._lines([self._open(item) for item in items], first_page)

    @staticmethod
    def _lines(texts: Sequence[str], first_page: bool) -> str:
        return "\n\n".join(texts) if first_page else "\n".join(f"- {one}" for one in texts)

    def _open(self, item: OpenItem) -> str:
        return f"Open item: {project_item(item, self.zone, fields=())}"

    def _table(self, given: Mapping[str, Any], first_page: bool) -> str:
        if first_page:
            raise _RefusedError("table_on_page_one")
        self._of_register("table", *(item.item_id for item in self.register.items))
        if not self.register.items:
            return "The register of this Meeting has no open item."
        head = "| Action or question | Owner | Status | Due |\n|---|---|---|---|"
        return "\n".join([head, *(project_row(item, self.zone) for item in self.register.items)])

    def _count(self, given: Mapping[str, Any], first_page: bool) -> str:
        days = [day_of(item, self.zone) for item in self.register.items]
        many = {
            "open": len(self.register.items),
            "overdue": sum(day is not None and day < self.today for day in days),
        }
        if given["of"] not in many:
            raise _RefusedError("count_not_known")
        self._of_register("count")
        return count_text(many[given["of"]], given["of"])

    def claim_text(self, claim_id: object) -> tuple[str, str, str]:
        """The words of a claim, the places that they rest on as a reader can find them, and
        the names of its sources alone."""
        found = self.claims.get(claim_id) if isinstance(claim_id, str) else None
        if found is None:
            raise _RefusedError("claim_not_in_a_report")
        _, claim = found
        if self.topic is None or claim["topic_id"] != self.topic:
            raise _RefusedError("claim_of_another_topic")
        text = _own_subject(_plain(claim["assertion"]))
        rests = self._places(str(claim_id))
        kind, sha = self._judged_claim(text, rests)
        if kind == "unconfirmed":
            if why := claim_fault(text, confirmed=False):
                raise _RefusedError(why)
            self.unconfirmed, text = True, _marked(text)
        self.bind(kind, claim_id=claim_id, judgement=sha, places=sorted(map(list, rests)))
        cited = self._all_cited(rests)
        names = "; ".join(sorted({self._named(*place[:2]) for place in rests}))
        return _ended(text), cited, names

    def _judged_claim(self, text: str, rests: set[tuple[str, str, str]]) -> tuple[str, str]:
        """Two claims can have the same words: one judgement then names the places of both."""
        reason = "text_not_judged"
        for kind in ("claim", "unconfirmed"):
            try:
                body, sha = self.judged.of(text, kind)
            except _RefusedError:
                continue
            if rests and rests <= {
                (s["source_id"], s["version"], s["locator"]) for s in body["sources"]
            }:
                return kind, sha
            reason = "claim_judged_at_another_place"
        raise _RefusedError(reason)

    def _in_part(self, claim_ids: Iterable[str]) -> str:
        """That a conclusion rests on something that is not confirmed."""
        kinds = {
            self._judged_claim(self.claims[name][1]["assertion"], self._places(name))[0]
            for name in claim_ids
        }
        return _IN_PART if "unconfirmed" in kinds else ""

    def _named(self, source_id: str, version: str) -> str:
        """The name of a source as people know it. No id, and nothing that page 1 never has."""
        found = self.judged.found(source_id, version)
        name = "" if found is None else found.cited("")
        if not name or _ID.search(name) or re.search(r"[\[\];]", name):
            return ""
        return _plain(name)

    def _cited(self, source_id: str, version: str, locator: str) -> str:
        found = self.judged.found(source_id, version)
        if found is None:
            raise _RefusedError("source_not_found")
        if not (name := found.cited(locator)):
            raise _RefusedError("source_without_a_name")
        return _plain(name)

    def _all_cited(self, places: Iterable[tuple[str, str, str]]) -> str:
        """Each source once, also when several of its lines are meant."""
        return "; ".join(dict.fromkeys(self._cited(*place) for place in sorted(places)))

    def _claim(self, given: Mapping[str, Any], first_page: bool) -> str:
        text, cited, names = self.claim_text(given["claim_id"])
        assert self.topic is not None  # noqa: S101 - `claim_text` refused it
        there = self.detailed.setdefault(self.topic, set())
        if not first_page:
            there.add(given["claim_id"])
            return f"- {text[:-1]} ({cited})."
        if given["claim_id"] not in there:
            raise _RefusedError("claim_not_in_its_details")
        if not all(names.split("; ")):
            raise _RefusedError("source_without_a_name")
        return f"{text[:-1]} (from {without_moment(names)})."

    def _passage(self, given: Mapping[str, Any]) -> tuple[str, str]:
        text = _own_subject(_plain(given["text"]))
        found = self.judged.found(given["source_id"], given["version"])
        if found is None or found.title is None or found.key == self.register.record_key:
            raise _RefusedError("passage_not_found")
        # A paragraph that may be cut off can say the opposite of the whole one.
        if quote_fault(text) or dict(found.places).get(given["locator"]) != text_sha256(text):
            raise _RefusedError("passage_not_found")
        self.bind(str(given["kind"]), source=found.key, locator=given["locator"],
                  passage_sha256=text_sha256(text))  # fmt: skip
        return text, self._cited(found.source_id, found.version, given["locator"])

    def _quote(self, given: Mapping[str, Any], first_page: bool) -> str:
        if first_page:
            raise _RefusedError("quote_on_page_one")
        text, cited = self._passage(given)
        return f'- A record says: "{text}" ({cited}).'

    def _conflict(self, given: Mapping[str, Any], first_page: bool) -> str:
        if first_page or given["field"] not in ("asks", "owner", "status", "due"):
            raise _RefusedError("conflict_not_possible")
        text, cited = self._passage(given)
        own = project_item(self.item(given["item_id"]), self.zone, fields=[given["field"]])
        self._of_register("conflict", given["item_id"])
        return f'- {own} Other record: "{text}" ({cited}).'

    def _own_words(self, given: Mapping[str, Any], first_page: bool) -> str:
        text, kind = _own_subject(_plain(given["text"])), str(given["kind"])
        _, sha = self.judged.of(text, kind)
        self.bind(kind, text_sha256=text_sha256(text), judgement=sha)
        return f"{'' if first_page else '- '}{_LABEL[kind]}{_ended(text)}"

    _question = _proposal = _unknown = _own_words

    def _conclusion(self, given: Mapping[str, Any], first_page: bool) -> str:
        text, topic = _plain(given["text"]), self.topic
        # A later sentence may speak of an earlier one: they stand in one line.
        _own_subject(_SENTENCE.split(text)[0])
        if why := _own_words_fault(text):
            raise _RefusedError(why)
        claim_ids, item_ids = given["claim_ids"], given["item_ids"]
        for names in (claim_ids, item_ids):
            if not isinstance(names, list) or len(set(map(str, names))) != len(names):
                raise _RefusedError("part_not_complete")
        if topic is None or not claim_ids + item_ids:
            raise _RefusedError("conclusion_that_rests_on_nothing")
        if not set(claim_ids) <= self.detailed.get(topic, set()):
            raise _RefusedError("conclusion_without_its_claims")
        body, sha = self.judged.of(text, "conclusion")
        rests = {place for name in claim_ids for place in self._places(name)}
        if rests != {(s["source_id"], s["version"], s["locator"]) for s in body["sources"]}:
            raise _RefusedError("conclusion_judged_at_another_place")
        items = [self.item(name) for name in item_ids]
        this = (topic, text, frozenset(claim_ids), frozenset(item_ids))
        if first_page and this not in self.concluded:
            raise _RefusedError("conclusion_not_in_its_details")
        self.concluded.add(this)
        self.bind("conclusion", text_sha256=text_sha256(text), judgement=sha,
                  claims=sorted(claim_ids), places=sorted(map(list, rests)))  # fmt: skip
        said = f"{CONCLUSION}{_ended(text)}"
        if rests and first_page:
            names = sorted({self._named(*place[:2]) for place in rests})
            if not all(names):
                raise _RefusedError("source_without_a_name")
            said += f" (From {without_moment('; '.join(names))}.{self._in_part(claim_ids)})"
        elif rests:
            said += f" (Rests on {self._all_cited(rests)}.{self._in_part(claim_ids)})"
        lines = [said]
        if items:
            # A line of its own: one that names an item has only the register's own fields.
            self._of_register("items", *item_ids)
            lines += [self._open(item) for item in items]
        return self._lines(lines, first_page)

    def _places(self, claim_id: str) -> set[tuple[str, str, str]]:
        report, claim = self.claims[claim_id]
        return {
            (one["record_id"], one["version"], one["locator"])
            for one in report["sources"]
            if one["source_ref_id"] in claim["source_ref_ids"]
        }

    def meaning(self, text: str) -> str:
        """The client's own word, in the change pages, on what a change means."""
        _own_subject(_SENTENCE.split(_plain(text))[0])
        body, _ = self.judged.of(text, "conclusion")
        places = {(s["source_id"], s["version"], s["locator"]) for s in body["sources"]}
        if why := _own_words_fault(text):
            raise _RefusedError(why)
        if not places:
            raise _RefusedError("conclusion_that_rests_on_nothing")
        # The record has the places and not the claims: each claim of this topic that fits counts.
        claims = [
            name
            for name, (_, one) in self.claims.items()
            if one["topic_id"] == self.topic and self._places(name) <= places
        ]
        rests = f"{self._all_cited(places)}.{self._in_part(claims)}"
        return f"{CONCLUSION}{_ended(text)} (Rests on {rests})"

    def _invitation(self, given: Mapping[str, Any], first_page: bool) -> str:
        text = _plain(given["text"])
        return f"{'' if first_page else '- '}{self.invited(text)}."

    def invited(self, text: str) -> str:
        if '"' in text:
            raise _RefusedError("text_not_plain")
        _, sha = self.judged.of(text, "invitation")
        self.bind("invitation", text_sha256=text_sha256(text), judgement=sha)
        return f'Invitation: "{text}"'

    # ---- topics ------------------------------------------------------------------------

    def title(self, topic: Mapping[str, Any]) -> str:
        """A title that names a subject and claims nothing; or the invitation's own words."""
        text = _plain(topic["title"])
        try:
            _, sha = self.judged.of(text, "title")
        except _RefusedError:
            return self.invited(text)
        self.bind("title", topic_id=topic["topic_id"], text_sha256=text_sha256(text), judgement=sha)
        return text

    def prep_item(self, topic: Mapping[str, Any]) -> PrepItemInput:
        asked = _plain(topic["decision_question"])
        _, sha = self.judged.of(asked, "question")
        self.bind("question", topic_id=topic["topic_id"], text_sha256=text_sha256(asked),
                  judgement=sha)  # fmt: skip
        return PrepItemInput(
            kind=PrepItemKind.TOPIC,
            title=self.title(topic),
            rationale=f"Question: {asked}",
            expected_discussion=topic["origin"]["kind"] == "explicit",
            evidence=(),
        )


def project(
    document: bytes,
    *,
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    answered: Sequence[str],
    register: OpenItems,
    judged: Judgements,
    title: str,
    zone: str,
    today: Any,  # noqa: ANN401 - a date
) -> Projection:
    """The brief that this document makes, or each reason why it makes none.

    `answered`: the topics that were answered in full. Each has a section, none is left out.
    """
    sha = hashlib.sha256(document).hexdigest()
    claims = {
        claim["claim_id"]: (report, claim)
        for report in reports
        if report["phase"] == "final"
        for claim in report["claims"]
    }
    maker = _Maker(plan, claims, register, judged, zone, today)
    reasons: list[str] = []

    def tried(where: str, make: Any, *given: Any, **more: Any) -> Any:  # noqa: ANN401
        try:
            return make(*given, **more)
        except _RefusedError as why:
            reasons.append(f"{why.reason}:{where}")
        except (KeyError, TypeError, ValueError, AttributeError):
            reasons.append(f"part_not_readable:{where}")
        return None

    try:
        given = json.loads(document)
        coded = given["layout"] == "coded"
        known = {"schema", "layout", "sections"} | ({"key_topics"} if coded else set())
        if given.keys() != known or given["schema"] != DOCUMENT:
            raise ValueError
        if given["layout"] not in ("plain", "coded"):
            raise ValueError
        sections, front = list(given["sections"]), list(given.get("key_topics", ()))
        parts = sum(len(one["parts"]) for one in (*sections, *front))
        if not sections or parts > _MAX_PARTS:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return Projection(None, ("document_not_readable",), document_sha256=sha)

    topics = {topic["topic_id"]: topic for topic in plan.topics}
    if names_an_item(title, register):
        # The calendar's words. They may say anything, so the reader must have found them there.
        tried("meeting_title", maker.invited, title)
    items = [tried(name, maker.prep_item, topics[name]) for name in answered if name in topics]
    heads: dict[str, str] = {}
    lines: list[str] = []

    def heading(where: str, section: Mapping[str, Any]) -> str | None:
        if section.keys() == {"topic_id", "parts"} and section["topic_id"] in answered:
            name = section["topic_id"]
            if name in heads:
                raise _RefusedError("section_twice")
            heads[name] = maker.title(topics[name])
            return heads[name]
        if section.keys() == {"heading", "parts"} and section["heading"] in HEADINGS:
            return str(section["heading"])
        if section.keys() == {"heading", "topic_id", "parts"} and section["heading"] in HEADINGS:
            name = section["topic_id"]
            if name not in answered or name in heads:
                raise _RefusedError("section_of_no_answered_topic")
            heads[name] = str(section["heading"])
            return heads[name]
        raise _RefusedError("heading_not_known")

    for n, section in enumerate(sections, 1):
        maker.topic = section.get("topic_id") if isinstance(section, dict) else None
        head = tried(f"section-{n}", heading, f"section-{n}", section)
        if not section["parts"]:
            reasons.append(f"section_without_content:section-{n}")
        if maker.topic is not None:
            # A conclusion may stand before the claims that it rests on. Each is made below.
            maker.detailed.setdefault(maker.topic, set()).update(
                str(part.get("claim_id"))
                for part in section["parts"]
                if isinstance(part, dict) and part.get("kind") == "claim"
            )
        made = [
            tried(f"section-{n}.{m}", maker.part, part, first_page=False)
            for m, part in enumerate(section["parts"], 1)
        ]
        lines += ["", f"## {head}", ""]
        for text in made:
            lines += [str(text)] if str(text).startswith("- ") else ["", str(text), ""]
    named = [line for line in lines if line.startswith("## ")]
    if len(set(named)) != len(named):
        reasons.append("section_twice")
    reasons += [f"topic_without_a_section:{name}" for name in answered if name not in heads]
    page: list[str] = []
    if coded:
        page = ['<!-- notebook:document {"version":"1.0"} -->', f"# {title}", "", f"## {_KEY}"]
        for n, topic in enumerate(front, 1):
            where = f"key-{n}"
            if topic.keys() != {"topic_id", "parts"} or topic["topic_id"] not in heads:
                reasons.append(f"key_topic_without_its_section:{where}")
                continue
            maker.topic = topic["topic_id"]
            made = [
                tried(f"{where}.{m}", maker.part, part, first_page=True)
                for m, part in enumerate(topic["parts"], 1)
            ]
            head = heads[topic["topic_id"]]
            # Each part is a statement of its own; the page sets them one after the other.
            said = "\n\n".join(str(text).removeprefix("- ") for text in made)
            page += ["", f"### {head}", "", said, "", f"Detail: {head}"]
        if [t.get("topic_id") for t in front if isinstance(t, dict)] != [
            s["topic_id"] for s in sections if "topic_id" in s
        ]:
            reasons.append("page_one_is_not_all_topics")
    # A claim, a title or a subject can have a date in it, which page 1 may not. The prep is not
    # lost for that: it goes out in the standard layout, whose sections say all of it.
    dated = any(NOT_ON_PAGE_ONE.search(line) for line in page[3:] if not line.startswith("Detail:"))
    page = [] if dated else page
    if reasons:
        return Projection(None, tuple(dict.fromkeys(reasons)), document_sha256=sha)
    about = (
        "The title of the Meeting, and each line that is marked Invitation, are the words of "
        "the invitation. They are not confirmed."
    )
    if maker.concluded:
        about += (
            " Each line that is marked Conclusion was written by the research client. My PA has "
            "checked that its sources are there, not that it is right."
        )
    if maker.unconfirmed:
        about += (
            " Each line that is marked Statement is what a researcher wrote. My PA did not find it "
            "word for word in the source that it names."
        )
    if dated:
        about += " Page 1 has no key topics of its own, because one of them would show a date."
    body = "\n".join([*page, *lines, "", f"## {_ABOUT}", "", about, ""])
    body = re.sub(r"\n{3,}", "\n\n", body).lstrip("\n")
    return Projection(body.encode(), (), heads, tuple(items), tuple(maker.bound), sha)


def project_delta(
    delta: Delta,
    *,
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    register: OpenItems,
    judged: Judgements,
    zone: str,
    today: Any,  # noqa: ANN401 - a date
    standing: bytes,
) -> tuple[Delta | None, tuple[str, ...]]:
    """The change pages of an update, held to the same rule as the brief.

    Its texts were put together from the reports and the synthesis. Each has to be judged as
    what it is, and the citations are made here. What is no longer there is told in the words
    that the notebook has (`standing`), and in no others.
    """
    claims = {
        claim["claim_id"]: (report, claim)
        for report in reports
        if report["phase"] == "final"
        for claim in report["claims"]
    }
    maker = _Maker(plan, claims, register, judged, zone, today)
    titles = {topic["title"]: topic for topic in plan.topics}
    reasons: list[str] = []
    made: list[DeltaItem] = []

    def own(text: str, *kinds: str) -> str:
        if not text:
            return ""
        try:
            body, _ = judged.of(_plain(text), *kinds)
        except _RefusedError:
            if "unknown" not in kinds:
                raise
            return maker.meaning(text)
        label = _LABEL.get(body["kind"], "")
        # A question states nothing; the reader judges it in its place, with the whole brief.
        return text if body["kind"] == "question" else f"{label}{_own_subject(text)}"

    for item in delta.items:
        try:
            if item.kind is DeltaKind.REMOVED:
                there, bare = standing.decode(), _plain(item.says).rstrip(".?!")
                # It had a mark there, in one place at least: then it has it here, too.
                marked = _marked(bare) in there
                if bare not in there and not marked:
                    raise _RefusedError("not_in_the_earlier_brief")
                says = _marked(item.says) if marked else item.says
                # What it once meant is not told again: it is no longer there.
                made.append(replace(item, says=says, means="", ask="", options=(), citations=()))
                continue
            # The same words can be a claim of another topic, which is another claim.
            maker.topic = titles[item.topic]["topic_id"]
            name = next(
                (n for n, (_, c) in claims.items()
                 if c["assertion"] == item.says and c["topic_id"] == maker.topic),
                None,
            )  # fmt: skip
            says, place, _ = maker.claim_text(name)
            made.append(
                replace(
                    item,
                    topic=maker.title(titles[item.topic]),
                    says=says,
                    means=own(item.means, "claim", "proposal", "unknown"),
                    ask=own(item.ask, "question"),
                    options=tuple(own(one, "proposal") for one in item.options),
                    citations=(place,),
                )
            )
        except _RefusedError as why:
            reasons.append(f"{why.reason}:{item.item_id}")
        except (KeyError, TypeError, ValueError, AttributeError):
            reasons.append(f"part_not_readable:{item.item_id}")
    if reasons:
        return None, tuple(dict.fromkeys(reasons))
    return replace(delta, items=tuple(made)), ()


def texts_of(items: Sequence[PrepItemInput], delta: Delta | None = None) -> bytes:
    """What is shown beside the brief, as one text, for the check of the register's items."""
    parts = [text for item in items for text in (item.title, item.rationale)]
    for one in () if delta is None else delta.items:
        parts += [one.topic, one.says, one.means, one.ask, *one.options]
    return "\n\n".join(part for part in parts if part).encode()
