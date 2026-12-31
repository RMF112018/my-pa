"""Whether one day's research may become a daily briefing, whole or with limitations (R05D).

Pure: the day's case (what the synthesis found, in one private document) and the bytes of the
files it names in, a `Decision` out. Three answers:

* **QUALIFIED**: all six lanes are complete and nothing that applies is missing. A quiet day
  is one of these, and so is a question that was looked into and stays open;
* **QUALIFIED_WITH_LIMITATIONS**: something is missing, and what is left was checked item by
  item, is useful, and says what is missing. Only the same day's briefing producer may use it;
* **BLOCKED**: the day's own control, order or identity cannot be trusted, or nothing useful
  is left.

**The shared research packet is not touched.** Its rule stays: one lane that is not complete
makes it unusable (`ordinary`), with `consumer_eligible` false, `result_kind` none and no
`complete_through`. The daily answer stands beside that, in a file of its own
(`DAILY_LIMITED_QUALIFICATION.json`), and never changes a flag, a receipt or a watermark.

An item is used only when all of it holds: its lane gave a valid final receipt; the evidence
file was read back and is named by that receipt; one record of that file holds the exact record
and version together, and does not say that it was refused; the source is an original or a native
record; nothing says that it came after the cutoff. When that record gives no time itself, nobody
knows when it arrived, whatever the synthesis says: the item is used, marked "arrival time
unknown" where it stands, and counted on page 1 (the owner's ruling of December 29, 2026).
The date of a source and its passage are always the synthesis's word. What fails is left out
with its reason. What fails and cannot be separated blocks the day.

`decide` is run twice, by the synthesis and again by the producer (`daily_notebook_check`), on the
same files: a record that was edited in between is not the one that comes out.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Any, Final, NoReturn

from my_pa.domain.reports.daily_accountability import AccountabilityError, Register, read_register
from my_pa.domain.reports.daily_authority import Standing
from my_pa.domain.reports.daily_brief import (
    LANES,
    ZONE,
    DailyBriefHold,
    DayTimes,
    canonical,
    day_times,
    is_operating_day,
    strict_json,
)
from my_pa.domain.reports.daily_opening import NOTHING_NEW, PULSE_KEYS, UNDATED, is_undated_count
from my_pa.domain.reports.daily_start import Start

__all__ = [
    "AMENDMENT_SHA256",
    "CASE_SCHEMA",
    "EFFECTIVE_FROM",
    "HEADS",
    "OVERLAY_SHA256",
    "RECORD_NAME",
    "RECORD_SCHEMA",
    "Decision",
    "Disposition",
    "Files",
    "check_record",
    "decide",
    "lane_states",
    "ordinary",
    "pin_of",
]

CASE_SCHEMA: Final = "tbr-daily-qualification-case/1.0"
RECORD_SCHEMA: Final = "tbr-daily-limited-qualification/1.0"
RECORD_NAME: Final = "DAILY_LIMITED_QUALIFICATION.json"
#: The two documents that allow a limited day, by their exact bytes.
OVERLAY_SHA256: Final = "6220a25feec6c088b24a197744d7cae065a93d14bdcd5581a0e1bfaa6531d074"
AMENDMENT_SHA256: Final = "8fa76a12d1f4217937ea0337f2877c2a66490d9575e1cbc453bfd920c4c625b7"
#: The first operating day they apply to; no earlier day is judged again.
EFFECTIVE_FROM: Final = date(2027, 1, 4)

#: The native registers whose last version must still be the one the day was made on.
HEADS: Final = ("action_register", "pulse_register", "synthesis_register")

_READY: Final = "RESEARCH_READY"
_LIMITED: Final = "RESEARCH_READY_WITH_LIMITATIONS"
_USEFUL: Final = frozenset({"action", "decision", "risk", "change", "open_issue"})
_SHA: Final = re.compile(r"[0-9a-f]{64}")
#: A measure as plain digits: no exponent, no separator, no other script.
_VALUE: Final = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
#: The words a refused receipt may use when its evidence is sound and only too little was read.
_COVERAGE_WORDS: Final = frozenset(
    (
        *("BLOCKED", "QUALIFIED", "PARTIAL", "NON", "CONSUMABLE", "COVERAGE", "INCOMPLETE"),
        *("WITH", "LIMITATIONS", "SOURCE", "SOURCES", "GAP", "GAPS", "LATE", "STALE"),
        *("UNAVAILABLE", "ACCESS", "PERMISSION", "PENDING", "UNREAD"),
    )
)
_NOT_FINAL: Final = re.compile(r"INITIAL|DRAFT|PROVISIONAL|INTERIM|PRELIMINARY", re.IGNORECASE)
#: Where a receipt says what kind of receipt it is.
_KIND_OF_RECEIPT: Final = (
    *("receipt_kind", "receipt_type", "kind", "type", "stage", "phase", "version_state"),
)
#: Where, or as what, an evidence file names a record that it did not take.
_REFUSED: Final = re.compile(
    r"not[ _-]?admitted|reject|exclud|withheld|refused|(?<!not[ _-])superseded"
    r"|out[ _-]of[ _-]scope",
    re.IGNORECASE,
)
#: Fields that say it outright, by a plain yes or no.
_REFUSED_FLAG: Final = re.compile(
    r"(?:is_|was_)?(?:not_admitted|rejected|excluded|withheld|refused|superseded)"
)
#: A field or part that tells of another, older version or run: no proof of the one it is in.
#: Today's own check of the items that were open before is no older run.
_OLDER: Final = re.compile(
    r"supersed|previous|predecessor|prior(?!it|_open_)|replac|former|earlier(?!_open_)"
    r"|(?:^|_)old(?:_|$)",
    re.IGNORECASE,
)
#: Fields that describe a record and never name it, or that name another record or version.
_NO_NAME: Final = re.compile(
    r"locator|title|(?:^|_)(?:lane|status|state|run_id|base|from|parent|compared|reply)(?:_|$)"
    r"|(?:^|_)(?:original|last)_version",
    re.IGNORECASE,
)
#: The names under which an evidence file says from when its record could be read.
_READABLE: Final = ("available_at", "available_by", "readable_by")
#: Other times that nothing can be older than: what was captured late was not there before.
_CAME: Final = (*_READABLE, "captured_at", "first_seen_at", "recorded_at")
_FILE_VERSION: Final = re.compile(r"fv1_[0-9a-f]{64}")
#: What no reader's sentence holds: a machine's name or digest of something.
_MACHINE: Final = re.compile(r"\b[a-z][a-z0-9]*_[0-9a-f]{12,}\b|\b[0-9a-f]{32,}\b|/[\w.-]+\.json\b")


#: The weight of a remark on what a finding rests on; every lighter one is a missing part.
_REMARK: Final = 6
#: Of what comes before everything that is missing.
_FIRST: Final = -1


class Disposition(StrEnum):
    QUALIFIED = "QUALIFIED"
    LIMITED = "QUALIFIED_WITH_LIMITATIONS"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True, slots=True)
class Decision:
    disposition: Disposition
    #: Why it is blocked, in closed words, each with the place; empty otherwise.
    reasons: tuple[str, ...]
    #: Every limitation as the reader sees it, the most consequential first.
    limitations: tuple[str, ...]
    #: The items that may be used, and those left out with the reason.
    included: tuple[Mapping[str, Any], ...]
    excluded: Mapping[str, str]
    #: What the shared packet's own rule says of this day.
    ordinary: Mapping[str, Any]
    #: The 13 measures as they may be shown.
    metrics: tuple[Mapping[str, Any], ...]
    #: Every earlier item of the register the day was made on: its id, and what became of it
    #: (`open_checked`, `open_not_checked`, `closed`), or `over` when it was not open before.
    earlier: Mapping[str, str]
    #: The digest of that register's file, and every title in it.
    register_sha256: str
    register_titles: tuple[str, ...]
    #: What is used though nobody knows when it arrived: each finding's id with its title, and
    #: `pulse:` with its key for each measure. The page marks every one.
    undated: Mapping[str, str]
    #: How many findings the synthesis itself left out, each with its reason in the case.
    set_aside: int
    #: The heads the day was made on, by register.
    heads: Mapping[str, str]
    #: Each lane as COMPLETE, QUALIFIED or ABSENT, for the notebook's manifest.
    lanes: Mapping[str, str]
    #: The private file of a limited day; `None` for every other.
    record: bytes | None = None


def _malformed(where: str) -> NoReturn:
    raise DailyBriefHold(f"case_{where}")


def _fields(value: object, names: str, where: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(names.split()):
        _malformed(where)
    return value


def _list(value: object, where: str) -> list[Any]:
    return value if isinstance(value, list) else _malformed(where)


def _text(value: object, where: str) -> str:
    """A sentence for the reader: something, all of it to be seen, and nothing only a machine
    reads. The soft hyphen is the one invisible sign allowed: it is a place to break a word."""
    if (
        not isinstance(value, str)
        or not any(one.isalnum() for one in value)
        or any(unicodedata.category(one) in ("Cf", "Cs") for one in value if one != "\u00ad")
        or _MACHINE.search(value)
    ):
        _malformed(where)
    return " ".join(value.split())


def _count(value: object, where: str) -> int:
    if type(value) is not int or value < 0:
        _malformed(where)
    return value


def _flag(value: object, where: str) -> bool:
    return value if isinstance(value, bool) else _malformed(where)


def _one_of(value: object, known: Iterable[str], where: str) -> str:
    if not isinstance(value, str) or value not in known:
        _malformed(where)
    return value


def _moment(value: object, where: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        moment = None
    # A year far from any real one has no moment in another zone.
    if moment is None or moment.tzinfo is None or not 1900 < moment.year < 2200:
        _malformed(where)
    return moment.astimezone(UTC)


def _day(value: object, where: str) -> date:
    try:
        day = date.fromisoformat(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        _malformed(where)
    return day if day.isoformat() == value else _malformed(where)


def _name(value: object, where: str) -> str:
    return value if isinstance(value, str) and value.strip() else _malformed(where)


def _lane_name(lane: str) -> str:
    return lane.replace("_", " ").capitalize()


def _clock(moment: datetime) -> str:
    here = moment.astimezone(ZONE)
    return f"{here:%B} {here.day}, {here.hour % 12 or 12}:{here:%M} {'ap'[here.hour > 11]}.m. ET"


@dataclass(frozen=True, slots=True)
class Files:
    """The files that were read back, by digest: a pin holds only for bytes that are here."""

    held: Mapping[str, bytes]

    @classmethod
    def of(cls, data: Iterable[bytes]) -> Files:
        return cls({hashlib.sha256(one).hexdigest(): one for one in data})

    def read(self, pin: Mapping[str, Any]) -> bytes | None:
        data = self.held.get(pin["sha256"])
        return data if data is not None and len(data) == pin["bytes"] else None

    def document(self, pin: Mapping[str, Any]) -> dict[str, Any] | None:
        data = self.read(pin)
        try:
            value = None if data is None else strict_json(data, "not_json")
        except DailyBriefHold:
            return None
        return value if isinstance(value, dict) else None


def pin_of(value: object, where: str) -> dict[str, Any]:
    """`path`, `version`, `bytes` and `sha256` of one exact file version."""
    pin = _fields(value, "path version bytes sha256", where)
    path = pin["path"]
    if (
        not isinstance(path, str)
        or any(part in ("", ".", "..") for part in path.split("/"))
        or not isinstance(pin["version"], str)
        or not _FILE_VERSION.fullmatch(pin["version"])
        or type(pin["bytes"]) is not int
        or not isinstance(pin["sha256"], str)
        or not _SHA.fullmatch(pin["sha256"])
    ):
        _malformed(where)
    return pin


def _strings(value: object) -> Iterable[str]:
    waiting = [value]
    while waiting:
        one = waiting.pop()
        if isinstance(one, str):
            yield one
        elif isinstance(one, Mapping):
            waiting += one.values()
        elif isinstance(one, list):
            waiting += one


def _refuses(one: Mapping[str, Any]) -> bool:
    """Whether a record says of itself that it was not taken."""
    states = (one.get(key) for key in ("status", "state", "disposition", "admission"))
    answers = (one.get(key) for key in ("outcome", "decision", "verdict"))
    return (
        any(isinstance(said, str) and _REFUSED.search(said) for said in states)
        or any(isinstance(said, str) and _REFUSED.match(said.strip()) for said in answers)
        or any(one.get(key) is False for key in ("admitted", "accepted", "eligible"))
        or any(said is True and _REFUSED_FLAG.fullmatch(str(key)) for key, said in one.items())
        or bool(one.get("superseded_by"))
    )


@dataclass(frozen=True, slots=True)
class _Seen:
    """One record of a file, and what the places around it say of it."""

    record: Mapping[str, Any]
    #: The file refuses it: by the name of a list that it stands in, or by a word of its own.
    refused: bool
    #: It is told as another version or run than the one that this part is about.
    older: bool
    #: The times that the parts around it give, as they stand there.
    around: tuple[object, ...]


def _records(value: object, *, root_counts: bool = True) -> Iterable[_Seen]:
    """Every record of a file. With `root_counts` false the file's own state is no part of it:
    a receipt that is refused as a whole is judged elsewhere."""
    waiting: list[tuple[object, bool, bool, tuple[object, ...]]] = [(value, False, False, ())]
    while waiting:
        one, refused, older, around = waiting.pop()
        if isinstance(one, Mapping):
            refused = refused or ((root_counts or one is not value) and _refuses(one))
            yield _Seen(one, refused, older, around)
            here = (*around, *(one[key] for key in _READABLE if one.get(key) is not None))
            waiting += [
                (v, refused or bool(_REFUSED.search(k)), older or bool(_OLDER.search(k)), here)
                for k, v in one.items()
            ]
        elif isinstance(one, list):
            waiting += [(v, refused, older, around) for v in one]


def _within(record: Mapping[str, Any]) -> Iterable[object]:
    """The times that a record gives for itself, in its own fields and in its parts."""
    waiting = [record]
    while waiting:
        one = waiting.pop()
        yield from (one[key] for key in _CAME if one.get(key) is not None)
        waiting += [
            part
            for key, part in one.items()
            if isinstance(part, Mapping) and not _OLDER.search(key) and not _REFUSED.search(key)
        ]


def _names_both(record: Mapping[str, Any], name: str, version: str) -> bool:
    """Whether two fields of the record give the name and the version. The lanes call these
    fields differently, so any field counts but one that tells of another version, or that only
    describes: `supersedes` names a version that this record is not."""
    told = {
        key: one
        for key, one in record.items()
        if isinstance(one, str) and not _OLDER.search(key) and not _NO_NAME.search(key)
    }
    names = {key for key, one in told.items() if one == name}
    versions = {key for key, one in told.items() if one == version}
    return bool(names) and bool(versions) and len(names | versions) > 1


# --- the shared packet's own rule ----------------------------------------------------------


def ordinary(complete: Mapping[str, bool], *, synthesis_eligible: bool) -> dict[str, Any]:
    """The rule every other reader keeps: all of the six lanes, or no packet at all.

    Nothing of the daily answer is an argument here, so none of it can open the packet.
    """
    if set(complete) == set(LANES) and all(complete.values()) and synthesis_eligible:
        return {"consumer_eligible": True}
    return {"consumer_eligible": False, "result_kind": "none", "complete_through": None}


# --- the parts of a day --------------------------------------------------------------------


@dataclass(slots=True)
class _Lane:
    #: A valid final receipt of this lane, day, run and cutoff was read back.
    trusted: bool = False
    #: Its items may be looked at one by one.
    usable: bool = False
    complete: bool = False
    #: The digests of the files that it vouches for.
    named: frozenset[str] = frozenset()
    said: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class _Found:
    #: Evidence is from before their cutoff (`daily_start`; without a start, 2:45 a.m.).
    times: DayTimes
    #: `(weight, text)`: lighter ones first.
    limits: list[tuple[int, str]] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)

    @property
    def cutoff(self) -> datetime:
        return self.times.cutoff

    def limit(self, weight: int, text: str) -> None:
        self.limits.append((weight, text))


def _until(moment: datetime) -> str:
    local = moment.astimezone(ZONE)
    return f"{local.hour}:{local:%M} a.m. ET"


def _cutoff_right(document: Mapping[str, Any], cutoff: datetime) -> bool | None:
    """Whether every cutoff that a file gives is this day's; `None` when it gives none."""
    names = ("source_cutoff", "source_cutoff_exclusive", "cutoff_at")
    said = [document[name] for name in names if isinstance(document.get(name), str)]
    return all(_same_moment(one) == cutoff for one in said) if said else None


def _same_run(document: Mapping[str, Any], day: date, run_id: str, cutoff: datetime) -> bool:
    return (
        document.get("operating_date") == day.isoformat()
        and document.get("run_id") == run_id
        and _cutoff_right(document, cutoff) is True
    )


_REVIEW: Final = "found reviewed unresolved not_applicable excluded unperformed"
_CELL: Final = ("complete", "partial", "stale", "unavailable", "not_enrolled", "held", "optional")


def _reviewed(lane: str, slot: Mapping[str, Any], found: _Found) -> bool:
    """The lane's parts, today's review and the older work that waits; whether all is done."""
    done, name, asked = True, _lane_name(lane), False
    for one in _list(slot["cells"], "cells"):
        cell = _fields(one, "name required state known read reason", "cells")
        what = _text(cell["name"], "cells")
        state = _one_of(cell["state"], _CELL, "cells")
        required = _flag(cell["required"], "cells")
        asked = asked or required
        counts = [None if cell[k] is None else _count(cell[k], "cells") for k in ("known", "read")]
        if state == "complete":
            # Nothing found is a finding only of a part that was read to its end.
            if None in counts or counts[0] != counts[1]:
                _malformed("cells")
            continue
        if state in ("not_enrolled", "unavailable", "held") and counts[1] == 0 == counts[0]:
            _malformed("unavailable_is_not_empty")
        reason = _text(cell["reason"], "cells")
        if required:
            done = False
            read = "" if None in counts else f" ({counts[1]} of {counts[0]} read)"
            found.limit(3, f"{name}: {what} is {state.replace('_', ' ')}{read}. {reason}")
    if not asked:
        done = False
        found.limit(3, f"{name}: what had to be read today is not stated.")
    review = _fields(slot["review"], _REVIEW, "review")
    parts = [_count(review[key], "review") for key in _REVIEW.split()]
    if parts[0] != sum(parts[1:]):
        _malformed("review")
    if unperformed := review["unperformed"]:
        done = False
        found.limit(3, f"{name}: {unperformed} of {parts[0]} items of today are not checked yet.")
    return _debt(name, slot["debt"], found) and done


def _debt(name: str, value: object, found: _Found) -> bool:
    """Older work, by name and number. Only what may change today's answers limits the day."""
    done, seen = True, set()
    for one in _list(value, "debt"):
        debt = _fields(one, "id what count last_checked next material because", "debt")
        if not isinstance(debt["id"], str) or not debt["id"] or debt["id"] in seen:
            _malformed("debt")
        seen.add(debt["id"])
        what, because = _text(debt["what"], "debt"), _text(debt["because"], "debt")
        _text(debt["next"], "debt")
        if debt["last_checked"] is not None:
            _day(debt["last_checked"], "debt")
        if _count(debt["count"], "debt") and _flag(debt["material"], "debt"):
            done = False
            found.limit(5, f"{name}: {debt['count']} older {what} still to be checked. {because}")
    return done


def _lane(
    lane: str, value: object, files: Files, day: date, run_id: str, decided: datetime, out: _Found
) -> _Lane:
    name = _lane_name(lane)
    state = value.get("state") if isinstance(value, dict) else None
    if state in ("missing", "failed", "late"):
        slot = _fields(
            value, "state observed_at waited_until reason scope known_items effect", "lanes"
        )
        observed = _moment(slot["observed_at"], "lanes")
        waited = _moment(slot["waited_until"], "lanes")
        due = out.times.lanes_due
        # A lane that says itself that it failed is not waited for.
        since = out.cutoff if state == "failed" else due
        if not since <= waited <= observed <= decided:
            _malformed("lane_not_waited_for")
        known = slot["known_items"]
        many = "How many items it had is not known."
        if known is not None:
            many = f"{_count(known, 'lanes')} items known, none used."
        word = {"missing": "gave no result", "failed": "failed", "late": "came too late"}[state]
        out.limit(
            1,
            f"{name} {word}: {_text(slot['reason'], 'lanes')} Not covered: "
            f"{_text(slot['scope'], 'lanes')} {many} {_text(slot['effect'], 'lanes')}",
        )
        return _Lane(said=slot)
    slot = _fields(value, "state receipt rejected_for because cells review debt", "lanes")
    _one_of(state, ("receipt",), "lanes")
    pin = pin_of(slot["receipt"], "lanes")
    rejected = slot["rejected_for"]
    if rejected is not None:
        _one_of(rejected, ("coverage", "integrity"), "lanes")
    document = files.document(pin)
    status = "" if document is None else str(document.get("status"))
    names = [] if document is None else [document[k] for k in ("lane", "role") if k in document]
    valid = (
        document is not None
        and bool(names)
        and all(one == lane for one in names)
        and document.get("final") in (None, True)
        and document.get("superseded") is not True
        and not document.get("superseded_by")
        and not any(
            isinstance(document.get(key), str) and _NOT_FINAL.search(document[key])
            for key in _KIND_OF_RECEIPT
        )
        and _same_run(document, day, run_id, out.cutoff)
        and (
            status in (_READY, _LIMITED)
            or (status.startswith("BLOCKED") and set(status.split("_")) <= _COVERAGE_WORDS)
        )
        and rejected != "integrity"
    )
    # A rejected lane is opened item by item only when somebody says coverage was the reason
    # and its own receipt gives no other.
    if document is None or not valid or (status.startswith("BLOCKED") and rejected != "coverage"):
        out.limit(1, f"{name}: its result could not be verified and is not used.")
        return _Lane(said=slot)
    flagged = document.get("consumer_eligible")
    through = document.get("complete_through")
    done = _reviewed(lane, slot, out)
    complete = done and rejected is None and status == _READY and flagged is True
    if complete:
        moment = _moment(through, "lanes") if through is not None else None
        complete = moment is not None and moment <= out.cutoff
    if not complete:
        because = slot["because"]
        if because is not None:
            out.limit(2, f"{name} is not complete: {_text(because, 'lanes')}")
        elif done:
            _malformed("lane_without_its_reason")
    made = dict(slot) | {"status": status}
    if status != _READY and flagged is True:
        # The receipt calls an incomplete lane complete: the rule here answers, not the flag.
        made["flag_refused"] = True
    return _Lane(
        True, True, complete, _vouched(lane, document, files, day, run_id, out.cutoff), made
    )


def _same_path(one: str, other: str) -> bool:
    return one == other or one.endswith(f"/{other}") or other.endswith(f"/{one}")


def _digests(document: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """The file digests that a receipt or manifest names, and those that it refuses. One told
    of an earlier version or run is neither."""
    named: set[str] = set()
    refused: set[str] = set()
    for one in _records(document, root_counts=False):
        for key, value in one.record.items():
            told = value if isinstance(value, list) else [value]
            shas = {sha for sha in told if isinstance(sha, str) and _SHA.fullmatch(sha)}
            if one.refused or _REFUSED.search(key):
                refused |= shas
            elif not one.older and not _OLDER.search(key):
                named |= shas
    return named, refused


def _rows(manifest: Mapping[str, Any], run_id: str) -> Iterable[tuple[str, str]]:
    """The files that a manifest lists as its run's own: each path with its digest. A row that
    refuses its own file is in `_digests`."""
    for name in ("files", "entries", "artifacts"):
        rows = manifest.get(name)
        pairs: list[tuple[str, Any]] = []
        if isinstance(rows, dict):
            pairs = list(rows.items())
        elif isinstance(rows, list):
            pairs = [("", row) for row in rows]
        for key, row in pairs:
            if not isinstance(row, dict) or row.get("run_id", run_id) != run_id:
                continue
            path, sha = row.get("path", key), row.get("sha256")
            if (
                isinstance(path, str)
                and isinstance(sha, str)
                and not any(part in ("", ".", "..") for part in path.split("/"))
                and not _REFUSED.search(path)
                and not _REFUSED.search(key)
            ):
                yield path, sha


def _vouched(
    lane: str,
    receipt: Mapping[str, Any],
    files: Files,
    day: date,
    run_id: str,
    cutoff: datetime,
) -> frozenset[str]:
    """The digests of the files that a lane's final receipt vouches for: those it names itself,
    and those that its own output manifest lists, when the receipt pins that manifest.

    One step and no more: the manifest is the lane's own, of this run, and only its list of
    files counts, not what it says of earlier runs. Where the receipt itself names another
    version of a file, the receipt rules; where two rows of the list disagree, neither counts.
    What either of them refuses is not vouched for, and a manifest is never evidence itself.
    """
    named, refused = _digests(receipt)
    pinned = [
        (one.record["path"], one.record["sha256"])
        for one in _records(receipt, root_counts=False)
        if not one.refused
        and not one.older
        and isinstance(one.record.get("path"), str)
        and isinstance(one.record.get("sha256"), str)
    ]
    rows: list[tuple[str, str]] = []
    manifests: set[str] = set()
    for key in ("manifest", "output_manifest"):
        pin = receipt.get(key)
        if not isinstance(pin, dict) or not isinstance(pin.get("sha256"), str):
            continue
        manifests.add(pin["sha256"])
        data = files.held.get(pin["sha256"])
        if data is None or any(pin.get(k, len(data)) != len(data) for k in ("bytes", "size")):
            continue
        try:
            listed = strict_json(data, "not_json")
        except DailyBriefHold:
            continue
        if not isinstance(listed, dict) or listed.get("run_id") != run_id or _refuses(listed):
            continue
        names = [listed[k] for k in ("lane", "role") if k in listed]
        if not names or any(one != lane for one in names):
            continue
        if listed.get("operating_date", day.isoformat()) != day.isoformat():
            continue
        if _cutoff_right(listed, cutoff) is False:
            continue
        refused |= _digests(listed)[1]
        rows += _rows(listed, run_id)
    for path, sha in rows:
        ruled = {other for place, other in pinned if _same_path(place, path)}
        rivals = {other for place, other in rows if _same_path(place, path)}
        if sha in ruled or (not ruled and rivals == {sha}):
            named.add(sha)
    return frozenset(named - refused - manifests)


_SOURCE: Final = (
    "name family lane workspace cadence cycle proved_at expected_through captured_through "
    "last_date gaps unsupported material effect"
)


def _sources(value: object, day: date, out: _Found) -> list[dict[str, Any]]:
    """Each source by its own timetable; the mail's 2 a.m. one is not everybody's."""
    cutoff, made, seen = out.cutoff, [], set()
    for one in _list(value, "sources"):
        source = _fields(one, _SOURCE, "sources")
        name, effect = _text(source["name"], "sources"), _text(source["effect"], "sources")
        family, lane = source["family"], _one_of(source["lane"], LANES, "sources")
        space = _one_of(source["workspace"], ("mcp", "work"), "sources")
        cadence = _one_of(source["cadence"], ("known", "unknown", "none"), "sources")
        if not isinstance(family, str) or (name, space) in seen:
            _malformed("sources")
        seen.add((name, space))
        material = _flag(source["material"], "sources")
        faults: list[str] = []
        if family == "mail" and cadence != "known":
            faults.append("whether last night's mail update ran is not known.")
        state = "as_last_seen"
        if cadence == "known":
            cycle = source["cycle"]
            _one_of(cycle, ("succeeded", "failed", "missing", "partial", "late"), "sources")
            expected = _moment(source["expected_through"], "sources")
            start = datetime.combine(day, time(0), tzinfo=ZONE).astimezone(UTC)
            if expected >= cutoff or (family == "mail" and expected < start):
                _malformed("sources")
            proved, held = source["proved_at"], source["captured_through"]
            proven = proved is not None and _moment(proved, "sources") < cutoff
            through = None if held is None else _moment(held, "sources")
            state = "on_time"
            if cycle != "succeeded":
                faults.append(f"its last expected update is {cycle}.")
            elif not proven:
                faults.append(
                    f"it is not proven that its last update was in before {_until(cutoff)}."
                )
            elif through is None or through < expected:
                faults.append("its last update does not reach as far as expected.")
            if faults:
                state = "behind"
            if through is not None and faults:
                faults[-1] = f"{faults[-1][:-1]}; it holds what came up to {_clock(through)}."
        elif cadence == "unknown":
            state = "timing_unknown"
            if source["last_date"] is not None:
                _day(source["last_date"], "sources")
            if material:
                last = source["last_date"]
                since = "no date is known" if last is None else f"last dated {last}"
                faults.append(f"how often it is updated is not known ({since}).")
        for gap in _list(source["gaps"], "sources"):
            window = _fields(gap, "from to", "sources")
            start, end = (_moment(window[k], "sources") for k in ("from", "to"))
            if start > end:
                start, end = end, start
            held = source["captured_through"]
            if held is not None and start >= _moment(held, "sources") and state == "on_time":
                continue  # the hours since the last update that came in time: no gap
            faults.append(f"nothing from {_clock(start)} to {_clock(end)}.")
        if source["unsupported"] is not None:
            faults.append(_text(source["unsupported"], "sources"))
        for fault in faults:
            out.limit(4, f"{name}: {fault} {effect}")
        made.append(dict(source) | {"state": state, "gap": bool(faults), "lane": lane})
    return made


def _meetings(value: object, out: _Found) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Only a recording that was expected can be missing: not every meeting is recorded, and
    not every one attended. What was not proven about a meeting is said as not known."""
    made, seen = [], set()
    counts = {"expected": 0, "expected_missing": 0, "not_expected": 0, "unknown": 0}
    for one in _list(value, "meetings"):
        meeting = _fields(one, "id name held attended recording because records effect", "meetings")
        if not isinstance(meeting["id"], str) or meeting["id"] in seen:
            _malformed("meetings")
        seen.add(meeting["id"])
        name, because = _text(meeting["name"], "meetings"), meeting["because"]
        held = _one_of(meeting["held"], ("held", "cancelled", "unknown"), "meetings")
        came = _one_of(meeting["attended"], ("yes", "no", "unknown"), "meetings")
        asked = _one_of(meeting["recording"], ("expected", "not_expected", "unknown"), "meetings")
        records = _list(meeting["records"], "meetings")
        kinds = ("transcript", "partial_transcript", "notes", "minutes", "tracker", "mail", "task")
        for record in records:
            _one_of(record, kinds, "meetings")
        # Each of these says something happened: it needs a record or a stated reason.
        if because is None and (
            asked == "expected"
            or held == "cancelled"
            or ((held == "held" or came != "unknown") and not records)
        ):
            _malformed("meeting_said_without_proof")
        if because is not None:
            _text(because, "meetings")
        counts[asked] += 1
        missing = asked == "expected" and "transcript" not in records and held != "cancelled"
        if missing:
            counts["expected_missing"] += 1
            part = "is only partly there" if "partial_transcript" in records else "is missing"
            said = f"Meeting {name}: a recording was expected and {part}."
            out.limit(4, f"{said} {_text(meeting['effect'], 'meetings')}")
        made.append(dict(meeting) | {"missing": missing})
    return made, counts


#: Where a day begins first.
_FIRST_ZONE: Final = timezone(timedelta(hours=14))
_ORIGIN: Final = "record version locator basis workspace available_at as_of"


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _origin_fault(
    value: object,
    evidence: bytes | None,
    named: frozenset[str],
    sha: str,
    day: date,
    cutoff: datetime,
) -> tuple[str | None, bool]:
    """Why this source does not carry a statement, in one closed word, or `None` when it does;
    and whether the evidence itself says when the record could be read. When it does not, the
    time of arrival is unknown: a time that only the case gives is its word, and no proof."""
    source = _fields(value, _ORIGIN, "source")
    _one_of(source["workspace"], ("mcp", "work"), "source")
    basis = _one_of(
        source["basis"],
        ("original", "native_record", "index", "summary", "earlier_report"),
        "source",
    )
    for name in ("record", "version", "locator"):
        _name(source[name], "source")
    if evidence is None:
        return "evidence_not_read_back", False
    if sha not in named:
        return "evidence_not_named_by_the_receipt", False
    try:
        held = strict_json(evidence, "not_json")
    except DailyBriefHold:
        return "evidence_not_read_back", False
    # Record and version stand together in one record, not somewhere in the same file.
    found = [
        one
        for one in _records(held)
        if not one.older
        and _names_both(one.record, source["record"], source["version"])
        and (
            not isinstance(one.record.get("locator"), str)
            or _plain(one.record["locator"]) == _plain(source["locator"])
        )
    ]
    if not found:
        return "source_not_in_the_evidence", False
    if any(one.refused for one in found):
        return "refused_in_the_evidence", False
    if basis not in ("original", "native_record"):
        # A stale list of files takes nothing from an exact original, and adds nothing alone.
        return f"{basis}_alone", False
    claimed = None if source["available_at"] is None else _moment(source["available_at"], "source")
    if claimed is not None and claimed >= cutoff:
        return "readable_only_after_the_cutoff", False
    given = [
        one.record[key] for one in found for key in _READABLE if one.record.get(key) is not None
    ]
    # "Unknown", nothing, a date alone or a time without its zone is no moment: the time of
    # arrival is then not known, which is said, and is no other time.
    known = [moment for one in given if (moment := _same_moment(one)) is not None]
    if claimed is not None and any(one != claimed for one in known):
        return "another_time_in_the_evidence", False
    # The record itself, its parts and the parts around it may say that it came later.
    if any(_after(t, cutoff) for one in found for t in (*_within(one.record), *one.around)):
        late = "readable_only_after_the_cutoff"
        return late if claimed is None else "another_time_in_the_evidence", False
    if source["as_of"] is None:
        return "without_a_date", False
    if _day(source["as_of"], "source") > day:
        return "dated_after_today", False
    return None, bool(known) and len(known) == len(given)


def _after(value: object, cutoff: datetime) -> bool:
    """Whether a time is surely not before the cutoff: a date alone, or a time without its
    zone, only when it is so wherever on earth it was written."""
    if (moment := _same_moment(value)) is not None:
        return moment >= cutoff
    try:
        bare = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return False
    if bare is None or bare.tzinfo is not None or not 1900 < bare.year < 2200:
        return False
    return bare.replace(tzinfo=_FIRST_ZONE) >= cutoff


def _same_moment(text: object) -> datetime | None:
    try:
        return _moment(text, "source")
    except DailyBriefHold:
        return None


_ITEM: Final = (
    "id lane kind title evidence source review needs_current source_current "
    "authority owed owner owner_basis due rests_on separable use reason"
)
_FAULTS: Final = {
    "evidence_not_named_by_the_receipt": "its lane's receipt does not name the evidence file",
    "evidence_not_read_back": "its evidence file could not be read back",
    "source_not_in_the_evidence": "its source is not in the evidence",
    "lane_not_usable": "its lane gave no usable result",
    "older_source_shown_as_current": "it needs a current source and rests on an older one",
    "authority_not_shown": "the authority it claims is not shown",
    "rests_on_what_is_left_out": "it rests on something left out",
    "same_passage_other_duty": "the same words are already used for another duty",
    "owner_not_verified": "who owes it is not verified",
}


def _items(
    case: Mapping[str, Any], lanes: Mapping[str, _Lane], files: Files, day: date, out: _Found
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    """The findings that are used, those that are not with the reason, and those of the first
    whose time of arrival nobody knows, with their titles."""
    items: dict[str, dict[str, Any]] = {}
    excluded: dict[str, str] = {}
    passages: dict[tuple[str, ...], list[tuple[str, tuple[object, object]]]] = {}
    untimed: set[str] = set()
    prior = set(case["prior"]["open"])
    for one in _list(case["items"], "items"):
        item = _fields(one, _ITEM, "items")
        name = item["id"]
        if not isinstance(name, str) or not name:
            _malformed("items")
        if name in items:
            out.blocks.append(f"item_named_twice:{name}")
            continue
        items[name] = item
        lane = lanes[_one_of(item["lane"], LANES, "items")]
        _one_of(item["kind"], (*_USEFUL, "context"), "items")
        review = _one_of(item["review"], ("new", "changed", "known_open", "unchanged"), "items")
        _text(item["title"], "items")
        _one_of(item["source_current"], ("current", "older", "unknown"), "items")
        for flag in ("needs_current", "separable"):
            _flag(item[flag], "items")
        if item["owed"] is not None:
            _one_of(item["owed"], ("reply", "action", "team", "waiting"), "items")
        basis = _one_of(item["owner_basis"], ("verified", "unverified", "unknown"), "items")
        if (item["owner"] is None) != (basis == "unknown"):
            _malformed("items")
        if item["owner"] is not None:
            _text(item["owner"], "items")
        if item["due"] is not None:
            _day(item["due"], "items")
        for other in _list(item["rests_on"], "items"):
            if not isinstance(other, str):
                _malformed("items")
        if _one_of(item["use"], ("include", "exclude"), "items") == "exclude":
            excluded[name] = f"left_out_by_the_synthesis: {_text(item['reason'], 'items')}"
            continue
        # A known obligation under a new name would stand twice; the other way it would be lost.
        if (name in prior) if review == "new" else (review == "known_open" and name not in prior):
            out.blocks.append(f"item_identity:{name}")
        pin = pin_of(item["evidence"], "items")
        origin, timed = _origin_fault(
            item["source"], files.read(pin), lane.named, pin["sha256"], day, out.cutoff
        )
        fault = "lane_not_usable" if not lane.usable else origin
        authority = item["authority"]
        if authority is not None:
            _one_of(authority, set(Standing), "items")
            if authority != Standing.AUTHORIZED:
                fault = fault or "authority_not_shown"
        if item["needs_current"] and item["source_current"] != "current":
            fault = fault or "older_source_shown_as_current"
        if item["owed"] in ("reply", "action") and basis != "verified":
            # Nobody is said to owe something when nobody checked that it is theirs.
            fault = fault or "owner_not_verified"
        source = item["source"]
        place = tuple(_plain(source[key]) for key in ("record", "version", "locator"))
        # The same statement under another kind or name. One passage may hold several duties, so
        # other words or another person are another finding, and the same words with another
        # duty of the same person are a loss. A name that nobody checked beside none at all is
        # no other person.
        who, duty = _plain(item["owner"] or ""), (item["owed"], item["due"])
        kept = passages.setdefault((*place, _plain(item["title"])), [])
        alike = [
            one
            for other, one in kept
            if other == who or not who or (not other and basis != "verified")
        ]
        if fault is None and alike:
            fault = "same_evidence_twice" if duty in alike else "same_passage_other_duty"
        if fault is None:
            kept.append((who, duty))
            untimed |= set() if timed else {name}
        else:
            excluded[name] = fault
    # What rests on something left out goes too, however long the chain.
    while late := {
        name
        for name, item in items.items()
        if name not in excluded
        and any(other in excluded or other not in items for other in item["rests_on"])
    }:
        excluded |= dict.fromkeys(late, "rests_on_what_is_left_out")
    failed = {name for name, why in excluded.items() if not why.startswith("left_out_by")}
    out.blocks += [f"cannot_be_separated:{n}" for n in sorted(failed) if not items[n]["separable"]]
    # A later version is the next day's work, and a second copy no loss: neither is a gap.
    quiet = ("readable_only_after_the_cutoff", "same_evidence_twice", "lane_not_usable")
    lost = [excluded[name] for name in failed if excluded[name] not in quiet]
    if lost:
        kinds = Counter(_FAULTS.get(why, why.replace("_", " ")) for why in lost)
        words = [f"{w} ({n})" if len(kinds) > 1 else w for w, n in sorted(kinds.items())]
        many = "1 finding is" if len(lost) == 1 else f"{len(lost)} findings are"
        out.limit(5, f"{many} left out because the proof is not enough: {'; '.join(words)}.")
    used = [item for name, item in items.items() if name not in excluded]
    for item in used:
        if item["source_current"] == "current":
            continue
        dated = date.fromisoformat(item["source"]["as_of"])
        why = "rests on an older source"
        if item["source_current"] == "unknown":
            why = "may rest on an older source"
        text = f"{_text(item['title'], 'items').rstrip('.')}: {why}, dated {dated:%B} {dated.day}"
        out.limit(_REMARK, f"{text}, {dated.year}.")
    undated = {name: str(item["title"]) for name, item in items.items() if name in untimed}
    return used, excluded, {n: title for n, title in undated.items() if n not in excluded}


def _undated_said(findings: int, measures: int) -> str | None:
    """How much is used of which nobody knows when it arrived; the page marks each."""
    said = [
        f"{many} {noun}{'s' if many > 1 else ''}"
        for many, noun in ((findings, "finding"), (measures, "measure"))
        if many
    ]
    if not said:
        return None
    each = "each is" if findings + measures > 1 else "it is"
    return f"{UNDATED.capitalize()} for {' and '.join(said)}; {each} marked."


def _still_undated(
    register: Register | None, included: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """The open items that the register carries on, not checked today, of which nobody knew when
    they arrived: with their titles, for the same mark as on their first day."""
    checked = {item["id"] for item in included}
    made = {}
    for item in () if register is None else register.items:
        came = [one.available_at for one in item.evidence if not one.basis.startswith("owner_")]
        if item.is_open and item.id not in checked and came and not any(came):
            made[item.id] = item.title
    return made


def _carried(case: Mapping[str, Any], included: Sequence[Mapping[str, Any]], out: _Found) -> None:
    """Every obligation open before is still here: checked, waiting, or closed with its proof.

    The proof is today's finding about that very obligation, so it has the same id: a finding
    about something else proves nothing of this one. One that closes it is a change.
    """
    known, used = set(case["prior"]["open"]), {item["id"]: item for item in included}
    seen: set[str] = set()
    waiting = 0
    for one in _list(case["carried"], "carried"):
        line = _fields(one, "id state proof because", "carried")
        name = _name(line["id"], "carried")
        if name in seen or name not in known:
            out.blocks.append(f"prior_item_unknown:{name}")
        seen.add(name)
        state = _one_of(line["state"], ("open_checked", "open_not_checked", "closed"), "carried")
        if line["proof"] is not None and not isinstance(line["proof"], str):
            _malformed("carried")
        proof = used.get(name) if line["proof"] == name else None
        if state == "closed" and (
            proof is None or proof["review"] != "changed" or proof["kind"] == "open_issue"
        ):
            out.blocks.append(f"closed_without_proof:{name}")
        # A check whose proof was left out is no check: the item stays open, and says so.
        waiting += state == "open_not_checked" or (state == "open_checked" and proof is None)
        if state == "open_not_checked":
            _text(line["because"], "carried")
    out.blocks += [f"prior_item_lost:{name}" for name in sorted(known - seen)]
    if waiting:
        noun = "item" if waiting == 1 else "items"
        text = f"{waiting} earlier open {noun} could not be checked again today; still open."
        out.limit(4, text)


_METRIC: Final = "key label state value unit as_of evidence source reason"


def _metrics(
    value: object, lane: _Lane, files: Files, day: date, out: _Found
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """All 13 measures, each with its value or the reason why it has none; never a made-up 0;
    and those shown whose time of arrival nobody knows."""
    metrics = [_fields(one, _METRIC, "metrics") for one in _list(value, "metrics")]
    if sorted(str(one["key"]) for one in metrics) != sorted(PULSE_KEYS):
        out.blocks.append("not_the_13_measures")
        return [], {}
    for one in metrics:
        _text(one["label"], "metrics")
    made, undated = [], {}
    for one in metrics:
        state = _one_of(one["state"], ("reported", "unknown", "unavailable"), "metrics")
        if (state == "reported") != (one["value"] is not None):
            _malformed("metrics")
        shown = dict(one)
        if state == "reported":
            if not isinstance(one["value"], str) or not _VALUE.fullmatch(one["value"]):
                _malformed("metrics")
            late = _day(one["as_of"], "metrics") > day
            pin = pin_of(one["evidence"], "metrics")
            origin, timed = _origin_fault(
                one["source"], files.read(pin), lane.named, pin["sha256"], day, out.cutoff
            )
            fault = "lane_not_usable" if not lane.usable else origin
            fault = fault or ("dated_after_today" if late else None)
            if fault is not None:
                why = _FAULTS.get(fault, fault.replace("_", " "))
                shown |= {"state": "unavailable", "value": None}
                shown["reason"] = f"Not shown: {why}."
            elif not timed:
                undated[f"pulse:{one['key']}"] = str(one["label"])
        else:
            _text(one["reason"], "metrics")
        made.append(shown)
    order = {key: place for place, key in enumerate(PULSE_KEYS)}
    made.sort(key=lambda one: order[one["key"]])
    if missing := [one["label"] for one in made if one["state"] == "unavailable"]:
        verb = "is" if len(missing) == 1 else "are"
        text = f"{len(missing)} of the 13 measures {verb} not available: {', '.join(missing)}."
        out.limit(4, text)
    return made, undated


# --- the day -------------------------------------------------------------------------------


_CASE: Final = (
    "schema operating_date run_id cutoff_at decided_at policy control heads synthesis prior "
    "lanes sources meetings items carried metrics useful_because"
)


def _control(
    case: Mapping[str, Any], lanes: Mapping[str, _Lane], files: Files, day: date, out: _Found
) -> bool:
    """The day's own order: its controls, its registers and its synthesis. True when the
    synthesis calls the shared packet complete."""
    policy = _fields(case["policy"], "overlay_sha256 amendment_sha256", "policy")
    if policy != {"overlay_sha256": OVERLAY_SHA256, "amendment_sha256": AMENDMENT_SHA256}:
        out.blocks.append("another_policy")
    for pin in _list(case["control"], "control"):
        if files.read(pin_of(pin, "control")) is None:
            out.blocks.append(f"control_not_verified:{pin['path'].rpartition('/')[2]}")
    held = {OVERLAY_SHA256, AMENDMENT_SHA256} <= {pin["sha256"] for pin in case["control"]}
    if not held:
        out.blocks.append("policy_not_read_back")
    heads = {
        _name(one["name"], "heads"): one
        for one in (
            _fields(o, "name expected found", "heads") for o in _list(case["heads"], "heads")
        )
    }
    if set(heads) != set(HEADS) or len(case["heads"]) != len(HEADS):
        _malformed("heads")
    for one in heads.values():
        for key in ("expected", "found"):
            _name(one[key], "heads")
    out.blocks += [f"head_moved:{n}" for n, one in heads.items() if one["expected"] != one["found"]]
    prior = _fields(case["prior"], "register open", "prior")
    names = {_name(one, "prior") for one in _list(prior["open"], "prior")}
    if len(names) != len(prior["open"]):
        out.blocks.append("prior_item_twice")
    register = _prior(files.document(pin_of(prior["register"], "prior")))
    if register is None:
        out.blocks.append("prior_register_not_verified")
    elif (made_on := date.fromisoformat(register.day)) >= day:
        out.blocks.append("prior_register_of_another_day")
    else:
        if made_on < _working_day_before(day):
            # A day without a briefing leaves the register as it was: no reason to stop for
            # ever, but nobody may take it for yesterday's.
            text = f"The last action register is of {made_on:%B} {made_on.day}, {made_on.year}."
            out.limit(1, f"{text} What came up on the working days since then may be missing.")
        states = {item.id: item.is_open for item in register.items}
        # The register itself says what was open: nothing is left out of the case, or put in.
        were_open = {name for name, is_open in states.items() if is_open}
        out.blocks += [f"prior_item_not_stated:{name}" for name in sorted(were_open - names)]
        out.blocks += [f"prior_item_not_open:{name}" for name in sorted(names - were_open)]

    made = _fields(case["synthesis"], "receipt projection crosswalk", "synthesis")
    pins = {name: pin_of(pin, "synthesis") for name, pin in made.items()}
    receipt = files.document(pins["receipt"])
    if receipt is None or not _same_run(receipt, day, case["run_id"], out.cutoff):
        out.blocks.append("synthesis_receipt")
        return False
    named = set(_strings(receipt))
    for name in ("projection", "crosswalk"):
        if files.document(pins[name]) is None or pins[name]["sha256"] not in named:
            out.blocks.append(f"synthesis_{name}")
    listed = receipt.get("source_final_receipts")
    rows = listed if isinstance(listed, list) else []
    # A row may say that a lane gave none; it is then no receipt that was used.
    said = {
        row["role"]: None if row.get("receipt") is None else row["receipt"].get("sha256")
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("role"), str)
        and isinstance(row.get("receipt"), dict | None)
    }
    there = {
        name: lane.said["receipt"]["sha256"]
        for name, lane in lanes.items()
        if "receipt" in lane.said
    }
    used = {name: sha for name, sha in said.items() if sha is not None}
    if used != there or len(rows) != len(said) or not set(said) <= set(LANES):
        out.blocks.append("synthesis_of_other_receipts")
    return receipt.get("consumer_eligible") is True


def _prior(document: dict[str, Any] | None) -> Register | None:
    """The earlier action register; `None` when the file is no such register."""
    try:
        return read_register(document)
    except (AccountabilityError, AttributeError, KeyError, TypeError, ValueError):
        return None


def _working_day_before(day: date) -> date:
    earlier = (day - timedelta(days=back) for back in range(1, 15))
    return next((one for one in earlier if is_operating_day(one)), day - timedelta(days=1))


def _in_projection(
    case: Mapping[str, Any], included: Iterable[Mapping[str, Any]], files: Files, out: _Found
) -> None:
    for name in ("projection", "crosswalk"):
        document = files.document(case["synthesis"][name])
        held = set(_strings(document))
        out.blocks += [
            f"not_in_the_{name}:{item['id']}" for item in included if item["id"] not in held
        ]


def lane_states(decided: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """The notebook manifest's word for each lane of a decision."""
    return {
        name: "COMPLETE" if one["complete"] else "QUALIFIED" if one["usable"] else "ABSENT"
        for name, one in decided.items()
    }


_RECORD: Final = frozenset(
    (
        *("schema", "use", "disposition", "ordinary", "operating_date", "run_id", "cutoff_at"),
        *("decided_at", "policy", "control", "heads", "synthesis", "prior", "lanes", "sources"),
        *("meetings", "recordings", "included", "excluded", "carried", "metrics", "limitations"),
        *("useful_because", "shared_flag_refused", "case_sha256", "arrival_unknown"),
    )
)


def _arrivals_said(said: Mapping[str, Any], limitations: Sequence[str]) -> bool:
    """Whether what the file calls of unknown arrival is a finding, an open earlier item or a
    measure of this very file, each once, and the limitations give exactly their number."""

    def ids(name: str, key: str) -> set[object]:
        rows = said[name] if isinstance(said[name], list) else []
        return {str(one.get(key)) for one in rows if isinstance(one, dict)}

    names = said["arrival_unknown"]
    if not isinstance(names, list) or not all(isinstance(one, str) for one in names):
        return False
    measures = {one for one in names if one.startswith("pulse:")}
    findings = set(names) - measures
    if (
        names != sorted(measures | findings)
        or not measures <= {f"pulse:{key}" for key in ids("metrics", "key")}
        or not findings <= ids("included", "id") | ids("carried", "id")
    ):
        return False
    count = _undated_said(len(findings), len(measures))
    told = [one for one in limitations if is_undated_count(one)]
    return told == ([] if count is None else [count])


def check_record(
    data: bytes,
    *,
    day: date,
    run_id: str,
    limitations: Sequence[str],
    lanes: Mapping[str, str],
    synthesis_sha256: str,
    cutoff: datetime,
) -> None:
    """The private file is this very day's, of the synthesis that the manifest names, and says
    what READY and the manifest say. Its case itself is not here, so it is not judged again."""
    said = strict_json(data, "qualification_unreadable")
    # Six complete lanes and a mere remark leave the shared packet as it is: it may be open.
    whole = {}
    if isinstance(said, dict) and said.get("ordinary") == {"consumer_eligible": True}:
        whole = {name: state == "COMPLETE" for name, state in lanes.items()}
    if (
        not isinstance(said, dict)
        or set(said) != _RECORD
        or said["schema"] != RECORD_SCHEMA
        or said["disposition"] != Disposition.LIMITED.value
        or said["ordinary"] != ordinary(whole, synthesis_eligible=bool(whole))
        or said["policy"]
        != {"overlay_sha256": OVERLAY_SHA256, "amendment_sha256": AMENDMENT_SHA256}
        or (said["operating_date"], said["run_id"]) != (day.isoformat(), run_id)
        or not isinstance(said["cutoff_at"], str)
        or _same_moment(said["cutoff_at"]) != cutoff
        or not isinstance(said["decided_at"], str)
        or _same_moment(said["decided_at"]) is None
        or not isinstance(said["synthesis"], dict)
        or not isinstance(said["synthesis"].get("receipt"), dict)
        or said["synthesis"]["receipt"].get("sha256") != synthesis_sha256
        or not isinstance(said["heads"], list)
        or [one.get("name") for one in said["heads"] if isinstance(one, dict)] != list(HEADS)
        or not isinstance(said["included"], list)
        or not _arrivals_said(said, limitations)
        or (not said["included"] and NOTHING_NEW not in limitations)
        or said["limitations"] != list(limitations)
        or not isinstance(said["lanes"], dict)
        or not all(isinstance(one, dict) for one in said["lanes"].values())
        or any(not {"complete", "usable"} <= set(one) for one in said["lanes"].values())
        or lane_states(said["lanes"]) != dict(lanes)
    ):
        raise DailyBriefHold("another_qualification")


def decide(case: object, files: Files, start: Start | None = None) -> Decision:
    """The one answer for this day. A case that is not well formed is a `DailyBriefHold`.

    `start` is the day's own `START.json`: its cutoff rules, and what My PA could not
    confirm in the night comes before what the research lacks.
    """
    said = _fields(case, _CASE, "fields")
    if said["schema"] != CASE_SCHEMA:
        _malformed("schema")
    day = _day(said["operating_date"], "day")
    times = day_times(day) if start is None else start.times
    decided = _moment(said["decided_at"], "decided_at")
    if start is not None and start.day != day:
        _malformed("start_of_another_day")
    out = _Found(times)
    for text in () if start is None else start.limitations:
        out.limit(0, text)
    if not isinstance(said["run_id"], str) or not said["run_id"].endswith(day.isoformat()):
        _malformed("run_id")
    if _moment(said["cutoff_at"], "cutoff") != out.cutoff:
        out.blocks.append("another_cutoff")
    if not is_operating_day(day):
        out.blocks.append("not_an_operating_day")
    if not out.cutoff < decided <= times.recovery_stops:
        out.blocks.append("decided_outside_the_day")
    slots = _fields(said["lanes"], " ".join(LANES), "lanes")
    lanes = {
        lane: _lane(lane, slots[lane], files, day, said["run_id"], decided, out) for lane in LANES
    }
    claims_all = _control(said, lanes, files, day, out)
    sources = _sources(said["sources"], day, out)
    seen = {(one["lane"], one["workspace"]) for one in sources}
    if lanes["CORRESPONDENCE"].usable and not any(one["family"] == "mail" for one in sources):
        out.limit(4, "Correspondence: when its mail was last updated is not stated.")
    for space, name in (("mcp", "own"), ("work", "work")):
        if space not in {where for _, where in seen}:
            out.limit(4, f"My PA's {name} workspace is not accounted for in today's research.")
    meetings, recorded = _meetings(said["meetings"], out)
    included, excluded, undated = _items(said, lanes, files, day, out)
    _in_projection(said, included, files, out)
    _carried(said, included, out)
    metrics, bare = _metrics(said["metrics"], lanes["PROJECT_CONTROLS"], files, day, out)
    register = _prior(files.document(said["prior"]["register"]))
    undated |= _still_undated(register, included)
    if (count := _undated_said(len(undated), len(bare))) is not None:
        out.limit(_REMARK, count)

    complete = {name: lane.complete for name, lane in lanes.items()}
    whole = all(complete.values()) and not out.limits
    if claims_all and not all(complete.values()):
        out.blocks.append("incomplete_day_called_complete")
    # Every lane is complete, but a source, an item or a measure is not: no lane is wrong, and
    # the shared packet's flag is. It cannot be changed here, so the briefing says it.
    # A mere remark on what a finding rests on is no missing part.
    missing = any(weight < _REMARK for weight, _ in out.limits)
    flag_refused = claims_all and missing and all(complete.values())
    if flag_refused:
        out.limit(2, "The synthesis calls today's research complete; it is not.")
    if not claims_all and whole:
        out.limit(2, "The synthesis itself does not call today's research complete.")
        whole = False
    # A remark takes nothing from the shared packet: its lanes are complete and it says so.
    shared = ordinary(complete, synthesis_eligible=claims_all and not missing)
    useful = [i for i in included if i["kind"] in _USEFUL and i["review"] != "unchanged"]
    if not whole:
        if day < EFFECTIVE_FROM:
            out.blocks.append("before_the_first_limited_day")
        because = said["useful_because"]
        if not useful:
            # The owner still gets a page: silence would look like a failure, or like a quiet
            # day. It is first, and page 1 then names everything that is missing.
            out.limit(_FIRST, NOTHING_NEW)
        elif because is None or not str(because).strip():
            out.blocks.append("no_reason_why_it_is_useful")
        if because is not None and str(because).strip():
            _text(because, "useful_because")
    limits = tuple(dict.fromkeys(text for _, text in sorted(out.limits, key=lambda one: one[0])))
    disposition = Disposition.QUALIFIED if whole else Disposition.LIMITED
    if out.blocks:
        disposition = Disposition.BLOCKED
        shared = ordinary({}, synthesis_eligible=False)
    before = () if register is None else register.items
    earlier = dict.fromkeys((item.id for item in before), "over") | {
        o["id"]: o["state"] for o in said["carried"]
    }
    record = None
    if disposition is Disposition.LIMITED:
        record = canonical(
            {
                "schema": RECORD_SCHEMA,
                "use": "The same day's executive briefing producer, and nobody else.",
                "disposition": disposition.value,
                "ordinary": shared,
                "operating_date": day.isoformat(),
                **{key: said[key] for key in ("run_id", "cutoff_at", "decided_at", "policy")},
                **{key: said[key] for key in ("control", "synthesis", "prior")},
                "heads": sorted(said["heads"], key=lambda one: HEADS.index(one["name"])),
                "lanes": {
                    name: lane.said
                    | {"usable": lane.usable, "complete": lane.complete, "watermark": None}
                    for name, lane in lanes.items()
                },
                "sources": sources,
                "meetings": meetings,
                "recordings": recorded,
                "included": included,
                "excluded": excluded,
                "carried": said["carried"],
                "metrics": metrics,
                "limitations": list(limits),
                "useful_because": said["useful_because"],
                "shared_flag_refused": flag_refused,
                "arrival_unknown": sorted([*undated, *bare]),
                "case_sha256": hashlib.sha256(canonical(said)).hexdigest(),
            }
        )
    return Decision(
        disposition=disposition,
        reasons=tuple(dict.fromkeys(out.blocks)),
        limitations=limits,
        included=tuple(included),
        excluded=excluded,
        ordinary=shared,
        metrics=tuple(metrics),
        earlier=earlier,
        register_sha256=said["prior"]["register"]["sha256"],
        register_titles=tuple(item.title for item in before),
        undated=undated | bare,
        set_aside=sum(why.startswith("left_out_by_the_synthesis") for why in excluded.values()),
        heads={one["name"]: one["expected"] for one in said["heads"]},
        lanes=lane_states(
            {n: {"complete": one.complete, "usable": one.usable} for n, one in lanes.items()}
        ),
        record=record,
    )
