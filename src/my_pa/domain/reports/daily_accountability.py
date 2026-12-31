"""Who owes what today: the daily report's obligations, from one day's register to the next.

Pure. The synthesis says what the six research lanes found (`proposals`), answers each note
that the owner wrote in an earlier notebook (`answers`), and disposes of every candidate
(`inventory`). `advance` puts that on the previous register and returns the next one. It
decides nothing that needs judgement; it refuses, with a closed code, what must not be said:

* an obligation is **closed** only by a proof of a known kind. Silence, a plan, a forecast or
  a note is none. The owner's own "sent" is `owner_reported_done`, for the owner's own tasks;
* a date keeps its **type** and its evidence; a new one never erases the earlier one, and the
  owner's wish is `owner_directed`, never a contract's date;
* a name is accountable only where a lane **verified** it;
* what became available at or after the cutoff waits for the next day;
* a prior open obligation that nobody looked at is carried, and says so.

`tier` is the owner-approved order: 0 intervene now, 1 overdue, due today or act today, 2
near, 3 the rest.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final, NoReturn
from zoneinfo import ZoneInfo

from my_pa.domain.reports.daily_feedback import (
    UNREAD,
    WORDS_GONE,
    Note,
    note_of,
    printable,
    same_words,
)

__all__ = [
    "ANSWERS",
    "EARLIER_LIST",
    "KINDS",
    "OPEN_STATES",
    "PERSONAL",
    "REGISTER_SCHEMA",
    "THREAD_CLASSES",
    "AccountabilityError",
    "Closure",
    "Due",
    "Evidence",
    "Obligation",
    "Outcome",
    "Reason",
    "Register",
    "Step",
    "advance",
    "check_inventory",
    "cutoff_of",
    "due_said",
    "firm",
    "last_day",
    "obligation_of",
    "read_register",
    "register_document",
    "tier",
    "working_days_after",
]

_ZONE: Final = ZoneInfo("America/New_York")
#: On a question whose words were replaced, or whose action is over: one report asks it.
_ONCE: Final = "asked_once"
REGISTER_SCHEMA: Final = "tbr-daily-accountability-register/1.0"

PERSONAL: Final = ("personal_action", "personal_reply")
KINDS: Final = (*PERSONAL, "team_action", "external_wait", "verification")
OPEN_STATES: Final = ("open", "waiting", "blocked", "unclear")
_STATES: Final = (*OPEN_STATES, "owner_reported_done", "closed", "withdrawn")
_CATEGORIES: Final = ("Decision", "Action", "Risk", "Constraint", "Update", "Monitor")
#: A date somebody gave or accepted. The others are plans, and nothing is overdue by a plan.
_FIRM: Final = ("committed", "requested", "contractual", "owner_directed")
_DUE_KINDS: Final = (*_FIRM, "target", "conditional", "suggested")
_PRECISIONS: Final = ("time", "day", "week", "month")
_BASES: Final = ("record", "corroborated", "owner_reported", "owner_directed", "suggested")
#: The basis and the proof of what the action list before contract R06 said, and did not say
#: more of. Only `daily_carry_over` writes it; a day's own findings may not.
EARLIER_LIST: Final = "earlier_list"
_OWNERS: Final = ("verified", "unverified", "unknown")
#: What may close an obligation, and what each can prove closed.
_PROOFS: Final = (
    "record_disposition",
    "field_verification",
    "sent_item",
    "recipient_confirmation",
    "meeting_decision",
    "superseded",
)
#: A controlled record's own question is not closed by a message about it.
_RECORD_PROOFS: Final = ("record_disposition", "field_verification", "superseded")
ANSWERS: Final = ("confirms", "contradicts", "no_evidence")
THREAD_CLASSES: Final = (
    "action owed by me",
    "reply owed by me",
    "unclear",
    "waiting on someone else",
    "resolved",
)


class AccountabilityError(ValueError):
    """The day's obligations cannot be said as given; `code` is closed, `where` names one."""

    def __init__(self, code: str, where: str = "") -> None:
        super().__init__(f"{code} at {where}" if where else code)
        self.code = code
        self.where = where


def _refuse(code: str, where: str = "") -> NoReturn:
    raise AccountabilityError(code, where)


@dataclass(frozen=True, slots=True)
class Evidence:
    #: The reader's own citation: what, from where, dated.
    text: str
    lane: str
    basis: str
    #: When My PA first had it, as an ISO moment; `None` is not known, and is said.
    available_at: str | None = None


@dataclass(frozen=True, slots=True)
class Due:
    day: str
    kind: str
    evidence: str
    precision: str = "day"
    #: `3 p.m. ET`, for a precision of `time`.
    at: str | None = None


@dataclass(frozen=True, slots=True)
class Reason:
    """Why today: the reason, what it rests on, and whether the step is only to check."""

    why: str
    evidence: str
    verify: bool = False


@dataclass(frozen=True, slots=True)
class Closure:
    proof: str
    evidence: str


@dataclass(frozen=True, slots=True)
class Step:
    """One line of an obligation's own history."""

    day: str
    said: str


@dataclass(frozen=True, slots=True)
class Obligation:
    id: str
    project: str
    situation: str
    #: The next step in one line: a verb and the exact deliverable.
    title: str
    kind: str
    category: str
    done_when: str
    evidence: tuple[Evidence, ...]
    state: str = "open"
    accountable: str | None = None
    owner_basis: str = "unknown"
    recipient: str | None = None
    requester: str | None = None
    chaser: str | None = None
    due: Due | None = None
    #: What the other side holds to, where the owner has written a date of their own.
    other_due: Due | None = None
    earlier_dues: tuple[Due, ...] = ()
    act_today: Reason | None = None
    intervene: Reason | None = None
    #: The last day to start, by evidenced lead time.
    start_by: str | None = None
    impact: str = ""
    blocker: str = ""
    #: The official record that alone decides this, when there is one.
    controlling_record: str | None = None
    facts: tuple[str, ...] = ()
    closure: Closure | None = None
    history: tuple[Step, ...] = ()
    #: What changed since the previous register, in one of `_CHANGES`, and its reader's line.
    change: str = "unchanged"
    change_said: str = ""

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES


@dataclass(frozen=True, slots=True)
class Outcome:
    """What one note led to, for the reader."""

    note: Note
    obligation: str | None
    #: `applied`, `confirmed`, `conflict`, `clarify`, `noted` or `next_day`.
    result: str
    said: str


@dataclass(frozen=True, slots=True)
class Register:
    day: str
    items: tuple[Obligation, ...]
    #: The keys of the notes already dealt with: the same note never counts twice.
    notes: tuple[str, ...] = ()
    outcomes: tuple[Outcome, ...] = ()
    #: Questions to the owner that are not answered yet, of this day and earlier ones.
    asked: tuple[Outcome, ...] = ()
    #: Proposals that came too late for this day.
    next_day: tuple[str, ...] = ()
    #: Those of the day before that nobody proposed again.
    not_taken_up: tuple[str, ...] = ()


# --- reading what the synthesis wrote --------------------------------------------------------


def _made[T](kind: type[T], value: object, where: str) -> T:
    names = {field.name for field in fields(kind)}  # type: ignore[arg-type]
    if not isinstance(value, Mapping) or set(value) - names:
        _refuse("wrong_fields", where)
    try:
        return kind(**value)
    except TypeError:
        _refuse("wrong_fields", where)


def _optional[T](kind: type[T], value: object, where: str) -> T | None:
    return None if value is None else _made(kind, value, where)


def _several[T](kind: type[T], value: object, where: str) -> tuple[T, ...]:
    if not isinstance(value, list | tuple):
        _refuse("wrong_fields", where)
    return tuple(_made(kind, one, where) for one in value)


def _day(value: object, where: str) -> date:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else _refuse("bad_date", where)
    except ValueError:
        _refuse("bad_date", where)


def cutoff_of(day: date) -> datetime:
    """The moment until which the report of `day` takes evidence in: 2:45 a.m. of that day."""
    return datetime.combine(day, time(2, 45), tzinfo=_ZONE).astimezone(UTC)


def _moment(value: str, where: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        _refuse("bad_date", where)
    return moment if moment.tzinfo is not None else _refuse("bad_date", where)


def obligation_of(value: object) -> Obligation:
    """One obligation, whole and consistent, or a refusal."""
    if not isinstance(value, Mapping) or not isinstance(value.get("id"), str) or not value["id"]:
        _refuse("wrong_fields")
    where = str(value["id"])
    given = dict(value)
    given["evidence"] = _several(Evidence, given.get("evidence", ()), where)
    given["history"] = _several(Step, given.get("history", ()), where)
    given["earlier_dues"] = _several(Due, given.get("earlier_dues", ()), where)
    given["facts"] = tuple(given.get("facts", ()))
    for name, kind in (
        ("due", Due),
        ("other_due", Due),
        ("act_today", Reason),
        ("intervene", Reason),
        ("closure", Closure),
    ):
        given[name] = _optional(kind, given.get(name), where)
    made = _made(Obligation, given, where)
    _check(made)
    return made


def _check(item: Obligation) -> None:
    where = item.id
    texts: tuple[object, ...] = (item.project, item.situation, item.title, item.done_when)
    if any(not isinstance(text, str) or not text.strip() for text in texts):
        _refuse("empty_text", where)
    for value, known, code in (
        (item.kind, KINDS, "unknown_kind"),
        (item.state, _STATES, "unknown_state"),
        (item.category, _CATEGORIES, "unknown_category"),
        (item.owner_basis, _OWNERS, "unknown_owner_basis"),
    ):
        if value not in known:
            _refuse(code, where)
    if not item.evidence or any(
        one.basis not in (*_BASES, EARLIER_LIST) or not one.text.strip() for one in item.evidence
    ):
        _refuse("no_evidence", where)
    if (item.accountable is None) != (item.owner_basis == "unknown"):
        _refuse("owner_and_its_basis_differ", where)
    for due in (*item.earlier_dues, *(one for one in (item.due, item.other_due) if one)):
        _day(due.day, where)
        if due.kind not in _DUE_KINDS or due.precision not in _PRECISIONS or not due.evidence:
            _refuse("due_without_its_basis", where)
        if (due.precision == "time") != (due.at is not None):
            _refuse("due_without_its_basis", where)
    if item.start_by is not None:
        _day(item.start_by, where)
    for reason in (item.act_today, item.intervene):
        if reason is not None and not (reason.why.strip() and reason.evidence.strip()):
            _refuse("urgent_without_a_reason", where)
    if item.kind == "personal_reply" and not item.recipient:
        _refuse("reply_without_a_recipient", where)
    if (item.state == "closed") != (item.closure is not None):
        _refuse("closed_without_proof", where)
    if item.closure is not None:
        if item.closure.proof not in (*_PROOFS, EARLIER_LIST) or not item.closure.evidence.strip():
            _refuse("closed_without_proof", where)
        if item.controlling_record and item.closure.proof not in _RECORD_PROOFS:
            _refuse("record_not_closed_by_this", where)


# --- the register's own document --------------------------------------------------------------


def register_document(register: Register) -> dict[str, Any]:
    """The structured half of the native action register."""
    return {
        "schema": REGISTER_SCHEMA,
        "operating_date": register.day,
        "items": [asdict(item) for item in register.items],
        "notes": list(register.notes),
        "asked": [asdict(one) for one in register.asked],
        "next_day": list(register.next_day),
    }


def read_register(value: object) -> Register:
    if not isinstance(value, Mapping) or value.get("schema") != REGISTER_SCHEMA:
        _refuse("another_register")
    if set(value) != {"schema", "operating_date", "items", "notes", "asked", "next_day"}:
        _refuse("wrong_fields")
    items = tuple(obligation_of(item) for item in value["items"])
    if len({item.id for item in items}) != len(items):
        _refuse("obligation_named_twice")
    asked = _several(Outcome, value["asked"], "")
    return Register(
        _day(value["operating_date"], "").isoformat(),
        items,
        tuple(value["notes"]),
        asked=tuple(replace(one, note=note_of(one.note)) for one in asked),
        next_day=tuple(value["next_day"]),
    )


# --- priority ---------------------------------------------------------------------------------


def working_days_after(day: date, count: int, works: Callable[[date], bool]) -> date:
    while count:
        day += timedelta(days=1)
        count -= works(day)
    return day


def _last_day(due: Due) -> date | None:
    """The last day of a firm date."""
    return last_day(due) if due.kind in _FIRM else None


def last_day(due: Due) -> date:
    """The last day of a date: of its week or month, when no day is given."""
    day = date.fromisoformat(due.day)
    if due.precision == "week":
        return day + timedelta(days=6 - day.weekday())
    if due.precision == "month":
        return (day.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return day


def governing(item: Obligation) -> Due | None:
    """The date to go by: the owner's own, unless a contract date comes before it."""
    due, other = item.due, item.other_due
    if due is None or other is None or other.kind != "contractual":
        return due
    mine, theirs = _last_day(due), _last_day(other)
    return other if theirs is not None and (mine is None or theirs < mine) else due


def firm(item: Obligation) -> date | None:
    """The day it is due by a firm date, else none."""
    due = governing(item)
    return None if due is None else _last_day(due)


def tier(item: Obligation, day: date, *, horizon: date) -> int | None:
    """0 to 3, or `None` when nothing is owed any more; `horizon` is the last near day."""
    if not item.is_open:
        return None
    if item.intervene is not None:
        return 0
    due = firm(item)
    if (due is not None and due <= day) or item.act_today is not None:
        return 1
    start = date.fromisoformat(item.start_by) if item.start_by else None
    return 2 if any(near is not None and near <= horizon for near in (due, start)) else 3


# --- one day on -------------------------------------------------------------------------------

_SAME: Final = ("history", "change", "change_said", "earlier_dues", "evidence")
_DUE_SAID: Final = {
    "committed": "committed",
    "requested": "requested",
    "contractual": "contract date",
    "owner_directed": "your date",
    "target": "target",
    "conditional": "conditional",
    "suggested": "suggested",
}


def due_said(due: Due | None) -> str:
    if due is None:
        return "no confirmed date"
    day = date.fromisoformat(due.day)
    said = f"{day:%b} {day.day}" + (f", {due.at}" if due.at else "")
    said = {"week": f"week of {said}", "month": f"{day:%B}"}.get(due.precision, said)
    return f"{said} ({_DUE_SAID[due.kind]})"


def _late(evidence: Sequence[Evidence], cutoff: datetime, where: str) -> bool:
    return any(
        one.available_at is not None and _moment(one.available_at, where) >= cutoff
        for one in evidence
    )


def _redated(before: Obligation, after: Obligation) -> Obligation:
    """`after`, with the dates it no longer has kept as earlier ones."""
    kept = before.earlier_dues
    if before.due is not None and before.due != after.due and before.due not in kept:
        kept = (*kept, before.due)
    return replace(after, earlier_dues=kept)


def _latest(evidence: Sequence[Evidence]) -> Evidence:
    """The one that came last, as far as is known."""
    known = [one for one in evidence if one.available_at is not None]
    last = max(known, key=lambda one: _moment(str(one.available_at), ""), default=evidence[-1])
    return next(one for one in reversed(evidence) if one.available_at == last.available_at)


def latest_evidence(item: Obligation) -> Evidence:
    return _latest(item.evidence)


def _by_note(item: Obligation) -> bool:
    """Whether the owner wrote this state: a lane's unchanged record does not undo it."""
    wrote = any(one.basis.startswith("owner_") for one in item.evidence)
    return item.state in ("owner_reported_done", "withdrawn") or (item.state == "blocked" and wrote)


def _new_since(before: Obligation, item: Obligation) -> tuple[bool, bool]:
    """Whether anything speaks for opening it again that was not there when it was closed, and
    whether that is known to have come later. The same record is not new because the time of
    one of the two copies is not known."""
    last = _latest(before.evidence).available_at
    new = [
        one.available_at
        for one in item.evidence
        if not any(
            (one.text, one.lane, one.basis) == (old.text, old.lane, old.basis)
            and (None in (one.available_at, old.available_at) or one == old)
            for old in before.evidence
        )
    ]
    later = last is not None and any(
        came is not None and _moment(came, item.id) > _moment(last, before.id) for came in new
    )
    return later or any(last is None or came is None for came in new), later


def _changed(before: Obligation, after: Obligation) -> tuple[str, str]:
    if before.state != after.state:
        if after.state == "closed" and after.closure is not None:
            return "closed", f"Closed: {after.closure.evidence}"
        if not before.is_open and after.is_open:
            if _new_since(before, after)[1]:
                return "reopened", "Open again on later evidence."
            return "reopened", "Open again; when this evidence came is not known."
        return "updated", f"Now {after.state.replace('_', ' ')}."
    if before.accountable != after.accountable:
        return "reassigned", f"Now with {after.accountable or 'no confirmed owner'}."
    if before.due != after.due:
        return "updated", f"Date now {due_said(after.due)}; before, {due_said(before.due)}."
    if after.other_due and (
        before.other_due is None or before.other_due.day != after.other_due.day
    ):
        return "updated", f"The others now hold to {due_said(after.other_due)}."
    mine = {name: getattr(before, name) for name in Obligation.__slots__ if name not in _SAME}
    new = {name: getattr(after, name) for name in mine}
    told = [[one.text for one in item.evidence] for item in (before, after)]
    same = mine == new and told[0] == told[1]
    return ("unchanged", "") if same else ("updated", "New evidence.")


def _overruled(
    before: Obligation, recheck: Mapping[str, Any] | None, cutoff: datetime
) -> str | None:
    """The evidence that overrules what the owner wrote: only what came after the note."""
    if recheck is None:
        return None
    if set(recheck) != {"evidence", "available_at"} or not str(recheck["evidence"]).strip():
        _refuse("answer_without_evidence", before.id)
    came = _moment(recheck["available_at"], before.id)
    said = [
        _moment(one.available_at, before.id)
        for one in before.evidence
        if one.basis.startswith("owner_") and one.available_at is not None
    ]
    later = came < cutoff and all(came > moment for moment in said)
    return str(recheck["evidence"]) if later else None


def _researched(
    prior: Mapping[str, Obligation],
    proposals: Sequence[object],
    rechecks: Mapping[str, Mapping[str, Any]],
    cutoff: datetime,
) -> tuple[dict[str, Obligation], list[str]]:
    items: dict[str, Obligation] = {}
    late: list[str] = []
    for name in rechecks:
        if name not in prior:
            _refuse("recheck_of_an_unknown_obligation", name)
    for value in proposals:
        item = obligation_of(value)
        if item.id in items or item.id in late:
            _refuse("obligation_named_twice", item.id)
        if item.history or item.change != "unchanged" or item.earlier_dues or item.other_due:
            _refuse("history_is_not_proposed", item.id)
        if item.state in ("owner_reported_done", "withdrawn"):
            _refuse("only_a_note_says_this", item.id)
        proofs = [one.basis for one in item.evidence] + [item.closure.proof if item.closure else ""]
        if EARLIER_LIST in proofs:
            _refuse("earlier_list_is_no_finding", item.id)
        if _late(item.evidence, cutoff, item.id):
            late.append(item.id)
            continue
        before = prior.get(item.id)
        if before is None:
            items[item.id] = replace(item, change="new", change_said="New.")
            continue
        if before.state == "closed" and item.is_open and not _new_since(before, item)[0]:
            # An older record repeated: what closed it came after that.
            items[item.id] = replace(before, change="unchanged", change_said="")
            continue
        again = _overruled(before, rechecks.get(item.id), cutoff)
        # What the owner wrote stands until later evidence says otherwise.
        own = tuple(one for one in before.evidence if one.basis.startswith("owner_"))
        item = replace(item, evidence=(*item.evidence, *(o for o in own if o not in item.evidence)))
        if _by_note(before) and item.state not in ("closed", "blocked") and again is None:
            item = replace(item, state=before.state, blocker=before.blocker)
        if before.due is not None and before.due.kind == "owner_directed" and item.is_open:
            theirs = item.due if item.due and item.due.kind != "owner_directed" else None
            item = replace(item, due=before.due, other_due=theirs or before.other_due)
        item = _redated(before, item)
        change, said = _changed(before, item)
        if again is not None and item.state != before.state:
            change, said = "reopened", f"Open again: {again}"
        items[item.id] = replace(item, history=before.history, change=change, change_said=said)
    for name, before in prior.items():
        if name in items:
            continue
        again = _overruled(before, rechecks.get(name), cutoff) if _by_note(before) else None
        if again is not None:
            came = str(rechecks[name]["available_at"])
            against = Evidence(again, "KNOWLEDGE_CAPTURE", "record", came)
            opened = replace(before, state="open", blocker="", evidence=(*before.evidence, against))
            said = f"Open again: {again}"
            items[name] = replace(opened, change="reopened", change_said=said)
            continue
        said = "Not checked again today; carried as it was." if before.is_open else ""
        items[name] = replace(before, change="unchanged", change_said=said)
    return items, late


def _person(text: str, roster: Sequence[Mapping[str, Any]]) -> str | None:
    """The one verified person of that name; `None` when nobody or several."""
    wanted = text.casefold()
    found = {
        str(person["name"])
        for person in roster
        if wanted == str(person["name"]).casefold()
        or wanted == str(person["name"]).split()[0].casefold()
        or wanted in [str(other).casefold() for other in person.get("known_as", ())]
    }
    return found.pop() if len(found) == 1 else None


def _asked(value: Mapping[str, Any]) -> str:
    return f" The date you wrote ({value['when']}) is not clear." if value.get("when") else ""


def _written(note: Note) -> str:
    day = date.fromisoformat(note.operating_date)
    return f"Your note in the {day:%b} {day.day} notebook, {_page(note)}: {printable(note.text)}"


def _page(note: Note) -> str:
    return f"page {note.page}" if note.page > 0 else "an added page"


def _directed(note: Note) -> Due | None:
    return (
        Due(note.value["day"], "owner_directed", _written(note)) if note.value.get("day") else None
    )


def _apply(
    note: Note,
    item: Obligation,
    answer: Mapping[str, Any],
    roster: Sequence[Mapping[str, Any]],
) -> tuple[Obligation, list[Obligation], str, str]:
    """The obligation after one clear note: it, any new ones, the result, the reader's line."""
    finding, evidence = answer["finding"], answer.get("evidence") or ""
    mine = item.kind in PERSONAL
    owner_said = Evidence(_written(note), "KNOWLEDGE_CAPTURE", "owner_reported", note.available_at)
    kept = replace(item, evidence=(*item.evidence, owner_said))
    if note.directive == "attention":
        return kept, [], "noted", "You marked this for attention."
    if note.directive in ("done", "claim_closed") and not item.is_open:
        if item.state == "closed":
            return item, [], "confirmed", "Already closed on its own evidence."
        if finding != "contradicts":
            return item, [], "noted", "Already noted."
    if finding == "contradicts":
        # Later evidence is not undone by an earlier or mistaken note.
        back = replace(kept, state=item.state if item.is_open or item.closure else "open")
        said = f"Your note and the evidence differ: {evidence}"
        return back, [], "conflict", said
    if note.directive in ("block", "withdraw", "redate") and item.state == "closed":
        return item, [], "noted", "Already closed on its own evidence; your note changed nothing."
    if note.directive in ("done", "claim_closed"):
        if finding == "confirms" and item.closure is not None:
            return item, [], "confirmed", f"Confirmed: {evidence}"
        if note.directive == "done" and mine and not item.controlling_record:
            said = "You reported this done" + (f"; {evidence}" if evidence else ".")
            return replace(kept, state="owner_reported_done"), [], "applied", said
        what = item.controlling_record or "its own record"
        return kept, [], "noted", f"You noted it as closed; {what} does not show that yet."
    if note.directive == "withdraw":
        if mine and item.requester is None:
            return replace(kept, state="withdrawn"), [], "applied", "You no longer need this."
        who = item.requester or item.accountable or "the other party"
        said = f"You no longer need this; it stays open until {who} agrees."
        return replace(kept, state="unclear"), [], "applied", said
    if note.directive == "block":
        blocker = printable(note.value["until"])
        said = f"On hold: {blocker}"
        return replace(kept, state="blocked", blocker=blocker), [], "applied", said
    if note.directive == "redate":
        due = _directed(note)
        if due is None:
            return kept, [], "clarify", f"Which day do you mean by {note.value['when']}?"
        theirs = item.due if item.due and item.due.kind != "owner_directed" else item.other_due
        new = _redated(item, replace(kept, due=due, other_due=theirs))
        return new, [], "applied", f"Date now {due_said(due)}; before, {due_said(item.due)}."
    if note.directive == "delegate":
        person = _person(note.value["person"], roster)
        if person is None:
            who = printable(note.value["person"])
            said = f"Who is {who}? No single verified person has that name."
            return kept, [], "clarify", said
        asked = replace(
            _from_note(note, item.project, item.situation, kind="team_action"),
            accountable=person,
            owner_basis="verified",
            chaser=item.accountable if mine else item.chaser,
            due=_directed(note),
            change_said=f"You asked {person} for this; not yet accepted.",
        )
        said = f"New for {person}, {due_said(asked.due)}; not yet accepted."
        return kept, [asked], "applied", said + ("" if asked.due else _asked(note.value))
    _refuse("unknown_directive", note.key)


def _from_note(note: Note, project: str, situation: str, *, kind: str) -> Obligation:
    """A new obligation in the owner's own words; its id is the note's own."""
    task = printable(note.value["task"])
    return Obligation(
        id="NB-" + hashlib.sha256(f"{note.key}|{task}".encode()).hexdigest()[:12],
        project=project,
        situation=situation,
        title=task[:1].upper() + task[1:],
        kind=kind,
        category="Action",
        done_when="Not said in your note.",
        evidence=(
            Evidence(_written(note), "KNOWLEDGE_CAPTURE", "owner_directed", note.available_at),
        ),
        change="new",
        change_said="New from your note.",
    )


def advance(
    prior: Register,
    *,
    day: date,
    cutoff: datetime,
    owner: str,
    proposals: Sequence[object],
    notes: Sequence[object],
    answers: Mapping[str, Mapping[str, Any]],
    roster: Sequence[Mapping[str, Any]],
    rechecks: Mapping[str, Mapping[str, Any]] | None = None,
) -> Register:
    """The register of `day`: the prior one, the research and the owner's notes, in that order.

    Run twice on the same input it returns the same register; a note already in
    `prior.notes` changes nothing. `answers` says, for each clear note, whether the lanes'
    evidence confirms it; `rechecks`, what later overruled an earlier note.
    """
    if date.fromisoformat(prior.day) >= day:
        _refuse("register_is_not_earlier")
    earlier = {item.id: item for item in prior.items}
    items, late = _researched(earlier, proposals, rechecks or {}, cutoff)
    outcomes: list[Outcome] = []
    ended: dict[str, datetime] = {}  # by a note of this report: the action, and when it was read
    done = list(prior.notes)
    read = sorted((note_of(value) for value in notes), key=lambda note: note.order)
    in_time = [note for note in read if _moment(note.available_at, note.key) < cutoff]
    wiped = {
        note.value.get("key")
        for note in in_time
        if note.reason == "erased" and not _back(note, in_time)
    }
    for note in read:
        if note.key in done or note.reason == WORDS_GONE:  # that one says nothing by itself
            continue
        if note.reason == "erased" and _back(note, in_time):
            done.append(note.key)  # it stands there again: nothing to ask
            continue
        if (
            note.reason == "erased"
            and note.value.get("key") in wiped
            and note.value.get("key") not in prior.notes
        ):
            done.append(note.key)  # wiped before it was ever used: asked once, below
            continue
        if note.key in wiped:
            done.append(note.key)
            said = "You wrote this and then removed it. Should it be done all the same?"
            outcomes.append(Outcome(note, note.item, "clarify", said))
            continue
        if _moment(note.available_at, note.key) >= cutoff:
            outcomes.append(Outcome(note, note.item, "next_day", "Read after today's cutoff."))
            continue
        done.append(note.key)
        if note.reason == "unread_ink_gone":
            said = "Removed before it could be read; nothing was changed."
            outcomes.append(Outcome(note, note.item, "noted", said))
            continue
        if note.status == "held":
            outcomes.append(Outcome(note, note.item, "clarify", note.question))
            continue
        if note.directive == "new":
            made = replace(
                _from_note(note, "Not said", "Your notes", kind="personal_action"),
                accountable=owner,
                owner_basis="verified",
                due=_directed(note),
            )
            if made.id not in items:
                items[made.id] = made
            said = f"New for you, {due_said(made.due)}."
            outcomes.append(
                Outcome(note, made.id, "applied", said + ("" if made.due else _asked(note.value)))
            )
            continue
        if note.item is None:
            outcomes.append(Outcome(note, None, "clarify", "Which action is this about?"))
            continue
        if note.item not in items:
            _refuse("note_on_an_unknown_obligation", note.key)
        answer = answers.get(note.key)
        if answer is None or answer.get("finding") not in ANSWERS:
            _refuse("note_not_answered", note.key)
        if (answer["finding"] == "no_evidence") == bool(answer.get("evidence")):
            _refuse("answer_without_evidence", note.key)
        before = items[note.item]
        after, new, result, said = _apply(note, before, answer, roster)
        if after != before:
            change = "reopened" if not before.is_open and after.is_open else "updated"
            change = {"owner_reported_done": "owner-reported done", "blocked": "blocked"}.get(
                after.state if after.state != before.state else "", change
            )
            after = replace(after, change=change, change_said=said)
        if before.is_open and not after.is_open:
            ended[note.item] = _moment(note.available_at, note.key)
        items[note.item] = after
        items |= {one.id: one for one in new if one.id not in items}
        outcomes.append(Outcome(note, new[0].id if new else note.item, result, said))
    stamped = tuple(
        replace(item, history=(*item.history, Step(day.isoformat(), item.change_said)))
        if item.change != "unchanged"
        else item
        for item in items.values()
    )
    for item in stamped:
        _check(item)
    return Register(
        day.isoformat(),
        stamped,
        tuple(done),
        tuple(outcomes),
        asked=_asked_still(prior.asked, outcomes, answers, in_time, items, ended),
        next_day=tuple(late),
        not_taken_up=tuple(name for name in prior.next_day if name not in {*items, *late}),
    )


def _back(gone: Note, read: Sequence[Note]) -> bool:
    """Whether a later reading found the wiped words of `gone` on their page again."""
    since = _moment(gone.available_at, gone.key)
    return any(
        note.key == gone.value.get("key") and _moment(note.available_at, note.key) > since
        for note in read
    )


def _asked_still(
    earlier: Sequence[Outcome],
    outcomes: Sequence[Outcome],
    answers: Mapping[str, Mapping[str, Any]],
    read: Sequence[Note],
    items: Mapping[str, Obligation],
    ended: Mapping[str, datetime],
) -> tuple[Outcome, ...]:
    """The open questions: until a lane shows the answer, or a later note gives it.

    A later note gives it when it names the question, or when it answers it (`_gives`). Where
    that cannot be told the question stays: asked once too often is better than never. One whose
    words another note replaced is asked in one report, and then no more. So is one on an action
    that is over, which has no row to answer on any more. Not so ink that nobody read, which is
    still on its page to be read or wiped, nor what the owner wrote or wiped after the note
    that ended the action: that may take the note back, and silence must not decide it. Unless
    those words are gone again, or the wiped mark holds no more (`_undone`): one report more.

    `read` is every reading in time. Words read before are no new note, but reading them again
    can settle a question all the same."""
    settled = {
        key
        for one in outcomes
        if one.result != "next_day"
        for key in (one.note.value.get("key"), *one.note.value.get("settles", ()))
    } | {key for note in read for key in note.value.get("settles", ())}
    usable = [one.note for one in outcomes if one.result not in ("clarify", "next_day")]
    replaced = {
        key
        for one in outcomes
        if one.result != "next_day"
        for key in one.note.value.get("replaces", ())
    } | {key for note in read for key in note.value.get("replaces", ())}

    gone = {key for note in read for key in note.value.get("gone", ())}

    def over(question: Note) -> bool:
        name = question.item or ""
        if name not in items or question.reason in UNREAD:
            return False
        if items[name].is_open:
            return _undone(question, items[name])
        if items[name].state == "closed":  # on its own evidence, whatever the notes say
            return True
        if question.key in gone:
            return True
        return name in ended and _moment(question.available_at, question.key) <= ended[name]

    def last(one: Outcome) -> Outcome:
        return replace(one, note=replace(one.note, value={**one.note.value, _ONCE: True}))

    left = []
    for one in earlier:
        answer = answers.get(one.note.key)
        if answer is not None and answer.get("finding") not in ANSWERS:
            _refuse("note_not_answered", one.note.key)
        shown = answer is not None and answer["finding"] == "confirms" and answer.get("evidence")
        if (
            not shown
            and one.note.key not in settled | replaced
            and not one.note.value.get(_ONCE)
            and not (one.note.reason == "erased" and _back(one.note, read))
            and not any(_gives(note, one.note, shown=True) for note in usable)
        ):
            left.append(last(one) if over(one.note) else one)
    for one in outcomes:
        after = [note for note in usable if note.available_at > one.note.available_at]
        if (
            one.result == "clarify"
            and one.note.key not in settled
            and not any(_gives(note, one.note) for note in after)
        ):
            left.append(last(one) if one.note.key in replaced or over(one.note) else one)
    return tuple(left)


def _undone(question: Note, item: Obligation) -> bool:
    """Whether a wiped mark no longer holds on an open action, so that nothing is left to undo.

    Only of a mark that did change the action: "done" on another's work, or on a controlled
    record, never did, and a wiped date may still stand.
    """
    if question.reason != "erased":
        return False
    was, mine = question.value.get("was"), item.kind in PERSONAL
    return (
        (was == "done" and mine and not item.controlling_record)
        or (was == "withdraw" and mine and item.requester is None)
        or (was == "block" and item.state != "blocked")
    )


def _gives(note: Note, question: Note, *, shown: bool = False) -> bool:
    """Whether a usable note on an action answers an open question about the same action.

    A star says nothing. Whom to ask is answered only by asking somebody for the same thing, and
    whether a wiped note still holds only by what ends the action. Words that were not
    understood are answered by nearly the same words; struck out, also by what ends the action,
    and so are any once the owner has seen the question (`shown`) and writes in a notebook made
    after it was asked. Ink that nobody read is answered by no note but its own.
    """
    if note.item is None or note.item != question.item or note.status != "clear":
        return False
    if note.directive == "attention":
        return False
    if question.directive == "delegate":
        same = _same_task(note, question) or (
            question.reason == "read_otherwise_before" and same_words(note.text, question.text)
        )
        return note.directive == "delegate" and same
    ends = note.directive in ("done", "withdraw")
    if question.directive == "unknown" and question.reason != "erased":
        if same_words(note.text, question.text):
            return True
        seen = shown and question.reason not in UNREAD and _asked_before(note, question)
        return ends and (seen or question.reason == "struck_out")
    return ends or note.directive == question.directive


def _same_task(one: Note, other: Note) -> bool:
    said = [" ".join(str(n.value.get("task")).split()).casefold().strip(" .") for n in (one, other)]
    return said[0] == said[1]


def _asked_before(note: Note, question: Note) -> bool:
    """Whether the question was known by the cutoff of the notebook that `note` stands in."""
    known = _moment(question.available_at, question.key)
    return known < cutoff_of(date.fromisoformat(note.operating_date))


def check_inventory(
    inventory: Sequence[Mapping[str, Any]],
    threads: Mapping[str, object],
    register: Register,
    lanes: Sequence[str],
    *,
    held: bool = False,
) -> dict[str, int]:
    """Every candidate of every lane went somewhere; the count of each lane.

    `held`: some may be named as not settled, because the caller says so in the report.
    """
    settled = ("closed", "excluded", "held") if held else ("closed", "excluded")
    known = {item.id for item in register.items} | set(register.next_day)
    seen: set[str] = set()
    counts: Counter[str] = Counter()
    for one in inventory:
        if set(one) != {"candidate", "lane", "goes_to", "obligation", "reason"}:
            _refuse("wrong_fields", str(one.get("candidate")))
        name = one["candidate"]
        if name in seen or one["lane"] not in lanes:
            _refuse("candidate_named_twice" if name in seen else "unknown_lane", name)
        seen.add(name)
        counts[one["lane"]] += 1
        if one["goes_to"] in ("obligation", "duplicate"):
            if one["obligation"] not in known:
                _refuse("candidate_without_its_obligation", name)
        elif one["goes_to"] not in settled or not str(one["reason"]).strip():
            _refuse("candidate_not_disposed", name)
    placed = {one["obligation"] for one in inventory if one["goes_to"] == "obligation"}
    for item in register.items:
        if item.change == "new" and not item.id.startswith("NB-") and item.id not in placed:
            _refuse("obligation_without_a_candidate", item.id)
    if set(threads) != set(THREAD_CLASSES) or any(
        not isinstance(count, int) or count < 0 for count in threads.values()
    ):
        _refuse("thread_classes")
    return {lane: counts[lane] for lane in lanes}
