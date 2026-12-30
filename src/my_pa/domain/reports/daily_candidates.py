"""What each research lane has looked at, and what is left to look at, from day to day.

Pure. The register (`daily_accountability`) holds the obligations. This holds the candidates
they came from -- mail threads, meeting items, tracker rows, earlier actions -- so that a day
reads only what it has to and no known candidate ever drops out:

* `plan` compares what the lanes see now with the ledger of the day before. To be read are
  the new, the changed, the asked-for overlap and what was never settled. An unchanged,
  settled candidate is carried and not read again;
* `settle` puts the day's findings on the ledger. What was not reached waits, older ones
  first the next day; so a backlog of any size ends, in as many days as it takes.

It refuses, with a closed code, what must not happen quietly: a settled candidate without its
proof or reason, an obligation that a candidate loses, two candidates joined without saying
why they are the same, and a ledger that somebody else has moved on (`expected`).

A candidate nobody sees any more is `not_observed`, never resolved. One whose source came at or
after the cutoff waits for the next day. One whose arrival nobody knows is read and kept, and
the ledger says so (owner decision of 2026-12-29); so it does of a lane not read to its end, and
of a candidate read again because nobody knows which of its two versions is the newer.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime
from typing import Any, Final, NoReturn

from my_pa.domain.reports.daily_accountability import THREAD_CLASSES, AccountabilityError

__all__ = [
    "LEDGER_SCHEMA",
    "Finding",
    "Ledger",
    "Line",
    "Seen",
    "Work",
    "batch",
    "counts",
    "follows",
    "inventory",
    "ledger_document",
    "plan",
    "read_ledger",
    "settle",
    "thread_counts",
    "unknown_arrival",
    "unknown_order",
    "unsettled",
]

LEDGER_SCHEMA: Final = "tbr-daily-candidate-ledger/1.1"

#: What a reader may find about a candidate.
_OPEN: Final = ("new", "changed", "still_open")
_FOUND: Final = (*_OPEN, "resolved", "held", "irrelevant")
#: What the ledger adds: seen and not read yet; settled before and not seen now.
_UNSETTLED: Final = ("held", "waiting", "not_observed")
_DISPOSITIONS: Final = (*_FOUND, "waiting", "not_observed")
#: The lane whose candidates are mail threads, each with exactly one class.
THREADS: Final = "CORRESPONDENCE"


def _refuse(code: str, where: str = "") -> NoReturn:
    raise AccountabilityError(code, where)


@dataclass(frozen=True, slots=True)
class Seen:
    """One candidate as its lane sees it now; `version` changes when its source does."""

    candidate: str
    lane: str
    version: str
    #: When this version was proven readable, as an ISO moment; `None` is not known.
    readable_by: str | None
    #: The nearest date it names, for the order of the work.
    due: str | None = None


@dataclass(frozen=True, slots=True)
class Finding:
    """What reading one candidate showed."""

    candidate: str
    disposition: str
    obligations: tuple[str, ...] = ()
    #: The proof of a resolution, or the reason it is held or irrelevant.
    reason: str = ""
    #: What to try next, for a held one.
    probe: str = ""
    #: What shows that an obligation another candidate also carries is the same one: the
    #: deliverable and its evidence, never a like name.
    same_because: str = ""
    thread_class: str | None = None


@dataclass(frozen=True, slots=True)
class Line:
    candidate: str
    lane: str
    version: str
    #: `None`: when it arrived is not known.
    readable_by: str | None
    disposition: str
    obligations: tuple[str, ...] = ()
    reason: str = ""
    probe: str = ""
    same_because: str = ""
    thread_class: str | None = None
    due: str | None = None
    #: The last day it was read, and on how many days since it was not reached.
    read_on: str | None = None
    waited: int = 0
    #: Read then because its version was another one, of which nobody knows whether it is newer.
    unordered: bool = False


@dataclass(frozen=True, slots=True)
class Ledger:
    day: str
    lines: tuple[Line, ...] = ()
    #: The digest of the ledger it was settled on; empty when that one held nothing.
    basis: str = ""
    #: The lanes that were read to their end that day.
    enumerated: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        said = json.dumps(ledger_document(self), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(said.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Work:
    """One day's reading, before anything is read."""

    #: The ledger it was planned on.
    basis: str
    #: What to read, and why: `new`, `changed`, `unordered` (another version, and nobody knows
    #: which is the newer), `overlap` or `unresolved`.
    read: Mapping[str, str]
    #: As seen now, for every candidate to be read.
    seen: Mapping[str, Seen]
    #: Settled, unchanged and not read again.
    carried: tuple[str, ...]
    #: On the ledger, not seen, though its lane was enumerated to the end.
    not_observed: tuple[str, ...]
    #: On the ledger, not seen, in a lane that was not: that says nothing about them.
    unknown: tuple[str, ...]
    #: Readable only at or after the cutoff: for the next day.
    next_day: tuple[str, ...]
    #: An older version than the ledger's, arriving late: the newer one stands.
    older: tuple[str, ...]
    #: The lanes read to their end.
    enumerated: tuple[str, ...] = ()


def _moment(value: str, where: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        _refuse("bad_date", where)
    return moment if moment.tzinfo is not None else _refuse("bad_date", where)


def plan(
    prior: Ledger,
    seen: Sequence[Seen],
    *,
    cutoff: datetime,
    enumerated: Collection[str],
    overlap: Collection[str] = (),
) -> Work:
    """`enumerated` names the lanes read to the end; `overlap`, what to read again anyway."""
    before = {line.candidate: line for line in prior.lines}
    read: dict[str, str] = {}
    current: dict[str, Seen] = {}
    carried: list[str] = []
    next_day: list[str] = []
    older: list[str] = []
    named: set[str] = set()
    for one in seen:
        name = one.candidate
        if name in named:
            _refuse("candidate_named_twice", name)
        named.add(name)
        line = before.get(name)
        if line is not None and line.lane != one.lane:
            _refuse("candidate_changed_its_lane", name)
        at = None if one.readable_by is None else _moment(one.readable_by, name)
        if at is not None and at >= cutoff:
            next_day.append(name)
            continue
        if line is None:
            why = "new"
        elif one.version != line.version:
            # Which of two came first is known only when both arrivals are.
            if at is None or line.readable_by is None:
                why = "unordered"
            elif at < _moment(line.readable_by, name):
                older.append(name)
                continue
            else:
                why = "changed"
        elif line.disposition in _UNSETTLED:
            why = "unresolved"
        elif name in overlap:
            why = "overlap"
        else:
            carried.append(name)
            continue
        read[name], current[name] = why, one
    missing = [line for line in prior.lines if line.candidate not in named]
    return Work(
        basis=prior.digest,
        read=read,
        seen=current,
        carried=tuple(carried),
        not_observed=tuple(line.candidate for line in missing if line.lane in enumerated),
        unknown=tuple(line.candidate for line in missing if line.lane not in enumerated),
        next_day=tuple(next_day),
        older=tuple(older),
        enumerated=tuple(sorted(set(enumerated))),
    )


def batch(prior: Ledger, work: Work, limit: int) -> tuple[str, ...]:
    """The next candidates to read: by date, then the longest waiting, then by name."""
    before = {line.candidate: line for line in prior.lines}

    def order(name: str) -> tuple[date, int, str]:
        line, due = before.get(name), work.seen[name].due
        waited = 0 if line is None else line.waited
        return (date.max if due is None else date.fromisoformat(due), -waited, name)

    return tuple(sorted(work.read, key=order)[:limit])


def _checked(found: Finding, lane: str, before: Line | None) -> None:
    where = found.candidate
    if found.disposition not in _FOUND:
        _refuse("unknown_disposition", where)
    if len(set(found.obligations)) != len(found.obligations):
        _refuse("obligation_named_twice", where)
    if found.disposition in _OPEN and not found.obligations:
        _refuse("candidate_without_its_obligation", where)
    if found.disposition not in _OPEN and not found.reason.strip():
        _refuse("candidate_not_disposed", where)
    if found.disposition == "held" and not found.probe.strip():
        _refuse("held_without_a_next_step", where)
    if found.disposition == "irrelevant" and found.obligations:
        _refuse("irrelevant_with_an_obligation", where)
    if before is not None and not set(before.obligations) <= set(found.obligations):
        # Its obligations are resolved, moved or held by name; they never just go.
        _refuse("obligation_lost", where)
    known = found.thread_class in THREAD_CLASSES
    if lane != THREADS or found.disposition == "irrelevant":
        allowed = found.thread_class is None
    elif found.disposition == "held":
        # Held without a class: not even its relevance is settled.
        allowed = known or found.thread_class is None
    else:
        allowed = known and (found.disposition == "resolved") == (found.thread_class == "resolved")
    if not allowed:
        _refuse("thread_classes", where)


def settle(
    prior: Ledger, work: Work, findings: Sequence[Finding], *, day: date, expected: str
) -> Ledger:
    """The ledger of `day`. The same input gives the same ledger, so a retry is harmless.

    `expected` is the digest of the ledger the findings were made on. When the stored one
    has moved on, nothing is settled: plan again on that one.
    """
    if expected != prior.digest or work.basis != prior.digest:
        _refuse("ledger_moved")
    if date.fromisoformat(prior.day) >= day:
        _refuse("register_is_not_earlier")
    before = {line.candidate: line for line in prior.lines}
    lines = dict(before)
    found = {one.candidate: one for one in findings}
    if len(found) != len(findings):
        _refuse("candidate_named_twice")
    for name in found:
        if name not in work.read:
            _refuse("finding_not_planned", name)
    for name in work.read:
        seen, line = work.seen[name], before.get(name)
        one = found.get(name)
        if one is None and line is not None and work.read[name] == "overlap":
            continue  # settled and unchanged: only the second look is missing
        if one is None:
            waiting = line or Line(name, seen.lane, seen.version, seen.readable_by, "waiting")
            if waiting.disposition != "held":
                # Its source has changed: no longer settled, and what settled it is not
                # shown for the new version. Its obligations stay.
                waiting = replace(
                    waiting,
                    disposition="waiting",
                    reason="",
                    thread_class="unclear" if waiting.thread_class is not None else None,
                )
            lines[name] = replace(waiting, due=seen.due, waited=waiting.waited + 1)
            continue
        _checked(one, seen.lane, line)
        lines[name] = Line(
            name,
            seen.lane,
            seen.version,
            seen.readable_by,
            one.disposition,
            one.obligations,
            one.reason,
            one.probe,
            one.same_because,
            one.thread_class,
            seen.due,
            day.isoformat(),
            unordered=work.read[name] == "unordered",
        )
    for name in work.not_observed:
        if before[name].disposition not in ("resolved", "irrelevant"):
            lines[name] = replace(before[name], disposition="not_observed")
    _joined(lines.values(), before)
    return Ledger(
        day.isoformat(),
        tuple(lines[name] for name in sorted(lines)),
        basis=prior.digest if prior.lines else "",
        enumerated=work.enumerated,
    )


def _joined(lines: Collection[Line], before: Mapping[str, Line]) -> None:
    """A candidate that joins an obligation another one carries says why it is the same."""
    carriers: dict[str, set[str]] = {}
    earlier: set[tuple[str, str]] = {
        (line.candidate, name) for line in before.values() for name in line.obligations
    }
    for line in lines:
        for name in line.obligations:
            carriers.setdefault(name, set()).add(line.candidate)
    for line in lines:
        for name in line.obligations:
            if (line.candidate, name) in earlier or line.same_because.strip():
                continue
            others = carriers[name] - {line.candidate}
            # Of several that bring a new obligation on one day, the first by name brings it.
            first = not any((one, name) in earlier for one in others) and all(
                line.candidate < one for one in others
            )
            if others and not first:
                _refuse("joined_without_a_reason", line.candidate)


def counts(ledger: Ledger) -> dict[str, dict[str, int]]:
    """Per lane, how many candidates stand where; every candidate counts once."""
    lanes: dict[str, Counter[str]] = {}
    for line in ledger.lines:
        lanes.setdefault(line.lane, Counter())[line.disposition] += 1
    return {lane: dict(sorted(found.items())) for lane, found in sorted(lanes.items())}


def thread_counts(ledger: Ledger) -> dict[str, int]:
    """The five classes of the relevant threads, counted from the lines themselves."""
    found = Counter(line.thread_class for line in ledger.lines if line.lane == THREADS)
    return {name: found[name] for name in THREAD_CLASSES}


def unsettled(ledger: Ledger) -> dict[str, int]:
    """Per lane, how many candidates are held, not read yet or not seen any more."""
    found = Counter(line.lane for line in ledger.lines if line.disposition in _UNSETTLED)
    return dict(sorted(found.items()))


def unknown_arrival(ledger: Ledger) -> dict[str, int]:
    """Per lane, how many candidates were read that day though nobody knows when they arrived."""
    found = Counter(
        line.lane
        for line in ledger.lines
        if line.readable_by is None and line.read_on == ledger.day
    )
    return dict(sorted(found.items()))


def unknown_order(ledger: Ledger) -> dict[str, int]:
    """Per lane, how many were read again that day as nobody knows which version is newer."""
    found = Counter(
        line.lane for line in ledger.lines if line.unordered and line.read_on == ledger.day
    )
    return dict(sorted(found.items()))


def follows(earlier: Ledger, ledger: Ledger) -> None:
    """Refuses a ledger that lost a candidate, or an obligation, of an earlier day's."""
    if date.fromisoformat(earlier.day) >= date.fromisoformat(ledger.day):
        _refuse("register_is_not_earlier")
    now = {line.candidate: line for line in ledger.lines}
    for line in earlier.lines:
        if line.candidate not in now:
            _refuse("candidate_dropped", line.candidate)
        if not set(line.obligations) <= set(now[line.candidate].obligations):
            _refuse("obligation_lost", line.candidate)


def inventory(ledger: Ledger) -> list[dict[str, Any]]:
    """The ledger as `daily_accountability.check_inventory` reads it.

    A thread with several obligations is one entry for each, named `candidate#2` and on.
    """
    said: list[dict[str, Any]] = []
    for line in ledger.lines:
        open_still = line.disposition in (*_OPEN, "not_observed", "waiting", "held")
        if line.obligations and open_still:
            for place, name in enumerate(line.obligations, 1):
                candidate = line.candidate if place == 1 else f"{line.candidate}#{place}"
                said.append(_entry(candidate, line.lane, "obligation", name, line.reason))
            continue
        goes_to = {"resolved": "closed", "irrelevant": "excluded"}.get(line.disposition, "held")
        said.append(_entry(line.candidate, line.lane, goes_to, None, line.reason or _since(line)))
    return said


def _since(line: Line) -> str:
    if line.disposition == "not_observed":
        return f"Not seen any more; last read {line.read_on or 'never'}."
    return f"Seen and not read, days waited: {line.waited}."


def _entry(
    candidate: str, lane: str, goes_to: str, obligation: str | None, reason: str
) -> dict[str, Any]:
    return {
        "candidate": candidate,
        "lane": lane,
        "goes_to": goes_to,
        "obligation": obligation,
        "reason": reason,
    }


def ledger_document(ledger: Ledger) -> dict[str, Any]:
    return {
        "schema": LEDGER_SCHEMA,
        "operating_date": ledger.day,
        "basis": ledger.basis,
        "enumerated": list(ledger.enumerated),
        "candidates": [asdict(line) for line in ledger.lines],
    }


def read_ledger(value: object) -> Ledger:
    if not isinstance(value, Mapping) or value.get("schema") != LEDGER_SCHEMA:
        _refuse("another_ledger")
    if set(value) != {"schema", "operating_date", "basis", "enumerated", "candidates"}:
        _refuse("wrong_fields")
    lanes = value["enumerated"]
    if (
        not isinstance(value["candidates"], list)
        or not isinstance(value["basis"], str)
        or not isinstance(lanes, list)
        or not all(isinstance(lane, str) for lane in lanes)
    ):
        _refuse("wrong_fields")
    lines = [_line(one) for one in value["candidates"]]
    if len({line.candidate for line in lines}) != len(lines):
        _refuse("candidate_named_twice")
    day = _day(value["operating_date"], "operating_date")
    return Ledger(day, tuple(lines), value["basis"], tuple(lanes))


def _day(value: object, where: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()  # type: ignore[arg-type]
    except (TypeError, ValueError):
        _refuse("bad_date", where)


_TEXTS: Final = frozenset(
    {"candidate", "lane", "version", "disposition", "reason", "probe"} | {"same_because"}
)


def _line(one: object) -> Line:
    names = {field.name for field in fields(Line)}
    if not isinstance(one, Mapping) or set(one) != names:
        _refuse("wrong_fields")
    name, owed, waited = str(one["candidate"]), one["obligations"], one["waited"]
    if (
        not all(isinstance(one[field], str) for field in _TEXTS)
        or one["disposition"] not in _DISPOSITIONS
        or one["thread_class"] not in (None, *THREAD_CLASSES)
        or not isinstance(owed, list | tuple)
        or not all(isinstance(each, str) for each in owed)
        or type(waited) is not int
        or waited < 0
        or type(one["unordered"]) is not bool
    ):
        _refuse("wrong_fields", name)
    if one["readable_by"] is not None:
        _moment(one["readable_by"], name)
    for field in ("due", "read_on"):
        if one[field] is not None:
            _day(one[field], name)
    return Line(**{**one, "obligations": tuple(owed)})
