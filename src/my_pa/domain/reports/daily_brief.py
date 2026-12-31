"""When a day's report may become a notebook: operating days, READY R06 and its manifest.

Pure: bytes and values in, an `Admitted` or a `DailyBriefHold` out. Two private files of the
day's folder, written by the producer once and in this order:

* the **manifest** (`tbr-daily-manifest/1.0`): the six research receipts, the synthesis
  receipt and projection, the placement count, the QA result, the report, the two registers
  and the preflight of the notebook;
* **`READY.json`** (`schema_version` `1.5`, `delivery_contract_revision` `R06`), last: the
  manifest by path and digest, and the report, the registers and the preflight again.

Whatever is not exactly this is a hold with a closed code, and a hold is no notebook. A
READY of an earlier revision (`R05` and before: the HTML, the PDFs and the e-mail) is never
one of these, and those readers refuse this one: a day has one delivery contract.

`manifest_document` and `ready_document` make the two files, so the producer that writes
them and the worker that reads them share one definition.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import cache
from typing import Any, Final, NoReturn
from zoneinfo import ZoneInfo

from my_pa.domain.meeting.notebook import PAGE_HEIGHT, Measure
from my_pa.domain.meeting.notebook_enriched import ContentHoldError
from my_pa.domain.reports.daily_accountability import (
    Register,
    advance,
    check_inventory,
    cutoff_of,
    read_register,
)
from my_pa.domain.reports.daily_brief_markdown import COMPOSER, Composed, compose
from my_pa.domain.reports.daily_brief_notebook import (
    MY_DAY_TOO_LONG,
    OPENING,
    PROFILE,
    REPORT_TITLE,
    Banner,
    ReportNotebook,
    build_report_notebook,
    changed_texts,
)
from my_pa.domain.reports.daily_candidates import (
    Ledger,
    follows,
    inventory,
    read_ledger,
    thread_counts,
    unknown_arrival,
    unknown_order,
    unsettled,
)
from my_pa.domain.reports.daily_feedback import (
    Anchor,
    Anchors,
    Note,
    NotesArea,
    anchors_document,
    read_feedback,
)
from my_pa.domain.reports.daily_opening import Coverage, Plan, plan

__all__ = [
    "ACCOUNTABILITY_SCHEMA",
    "CONTRACT_REVISION",
    "DATA_SCHEMA",
    "LANES",
    "MANIFEST_SCHEMA",
    "NEAR_DAYS",
    "READY_SCHEMA_VERSION",
    "REPORT_TYPE",
    "ZONE",
    "Admitted",
    "DailyBriefHold",
    "DayTimes",
    "FileRef",
    "Preflight",
    "RegisterRef",
    "ReportRef",
    "admit",
    "anchors_of",
    "canonical",
    "check_placed",
    "client_intent_id",
    "day_times",
    "is_operating_day",
    "manifest_document",
    "next_day",
    "notebook_of",
    "ready_document",
    "ready_manifest",
    "report_data",
    "report_title",
    "strict_json",
]

ZONE: Final = ZoneInfo("America/New_York")
CONTRACT_REVISION: Final = "R06"
READY_SCHEMA_VERSION: Final = "1.5"
MANIFEST_SCHEMA: Final = "tbr-daily-manifest/1.0"
DATA_SCHEMA: Final = "tbr-daily-brief-data/2.0"
#: What the synthesis writes about one day (`next_day`).
ACCOUNTABILITY_SCHEMA: Final = "tbr-daily-accountability/1.0"
#: How many working days ahead count as near.
NEAR_DAYS: Final = 3
REPORT_TYPE: Final = "tbr_daily_executive_briefing"
LANES: Final = (
    "DOCUMENTS",
    "CORRESPONDENCE",
    "MEETINGS",
    "PROJECT_CONTROLS",
    "KNOWLEDGE_CAPTURE",
    "ENTITY_RELATIONSHIP",
)
_STATUSES: Final = ("READY", "READY_WITH_LIMITATIONS")

_SHA: Final = re.compile(r"[0-9a-f]{64}")
_REPORT_ID: Final = re.compile(r"grpt_[A-Za-z0-9]{8,64}")
_VERSION_ID: Final = re.compile(r"grver_[A-Za-z0-9]{8,64}")
_RUN_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,99}")


class DailyBriefHold(ValueError):  # noqa: N818 - a hold is an answer, not a fault
    """No notebook for this day as things stand; `code` says why, in a closed word."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _hold(code: str) -> NoReturn:
    raise DailyBriefHold(code)


# --- the calendar --------------------------------------------------------------------------


def _nth(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def _holidays(year: int) -> set[date]:
    """The company holidays of `HOLIDAY_CALENDAR_R02.json` whose own date is in `year`."""
    thanksgiving = _nth(year, 11, 3, 4)
    may_31 = date(year, 5, 31)
    days = {
        may_31 - timedelta(days=may_31.weekday()),
        _nth(year, 9, 0, 1),
        thanksgiving,
        thanksgiving + timedelta(days=1),
        date(year, 12, 24),
        date(year, 12, 31),
    }
    for fixed in (date(year, 1, 1), date(year, 7, 4), date(year, 12, 25)):
        # Only these three move off a weekend.
        shift = {5: -1, 6: 1}.get(fixed.weekday(), 0)
        days.add(fixed + timedelta(days=shift))
    return days


def is_operating_day(day: date) -> bool:
    near = _holidays(day.year) | _holidays(day.year + 1)
    return day.weekday() < 5 and day not in near


@dataclass(frozen=True, slots=True)
class DayTimes:
    """One operating day's own moments, in UTC (the zone's offset of that day)."""

    #: Evidence is from before it.
    cutoff: datetime
    #: A research lane without its final receipt is not waited for any longer.
    lanes_due: datetime
    publish_by: datetime
    #: Nothing is made or sent for the day from here on.
    recovery_stops: datetime


def times_of(cutoff: datetime, latest: datetime) -> DayTimes:
    """The day's limits: the work follows its own cutoff, the end follows the latest one."""
    return DayTimes(
        cutoff,
        cutoff + timedelta(minutes=40),
        cutoff + timedelta(minutes=90),
        latest + timedelta(minutes=165),
    )


def day_times(day: date) -> DayTimes:
    """A day without a `START.json`: 2:45, 3:25, 4:15 and 5:30 a.m."""
    return times_of(cutoff_of(day), cutoff_of(day))


def client_intent_id(day: date) -> str:
    return f"tbr-briefing-{day.isoformat()}"


def report_title(day: date) -> str:
    """The native report's title: the body's own title, and the date."""
    return f"{REPORT_TITLE} - {day:%A, %B} {day.day}, {day.year}"


# --- the two files -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FileRef:
    path: str
    bytes: int
    sha256: str


@dataclass(frozen=True, slots=True)
class ReportRef:
    report_id: str
    version_id: str
    version_number: int
    #: The digest My PA keeps of the whole content (body and data together).
    content_sha256: str
    #: The digest and length of the body's own UTF-8 text.
    body_sha256: str
    body_bytes: int


@dataclass(frozen=True, slots=True)
class RegisterRef:
    report_id: str
    version_id: str
    version_number: int
    content_sha256: str


@dataclass(frozen=True, slots=True)
class Preflight:
    """The producer's own drawing of the notebook, before READY."""

    profile: str
    layout_sha256: str
    pages: int


@dataclass(frozen=True, slots=True)
class Admitted:
    day: date
    run_id: str
    status: str
    ready_at: datetime
    #: Evidence is from before this moment.
    cutoff: datetime
    #: Published after 04:15 New York time: delivered all the same, and said so.
    late: bool
    limitations: tuple[str, ...]
    #: The private file that lets a day with something missing be delivered; none on a whole one.
    qualification: FileRef | None
    #: Each lane's state, as the manifest gives it.
    lanes: Mapping[str, str]
    #: How many items the producer says it placed.
    placed: int
    report: ReportRef
    action_register: RegisterRef
    pulse_register: RegisterRef
    #: The synthesis's own receipt, and the projection that the report was composed from.
    synthesis: FileRef
    projection: FileRef
    preflight: Preflight
    ready_sha256: str
    manifest: FileRef


def canonical(document: Mapping[str, Any]) -> bytes:
    text = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=1, allow_nan=False)
    return (text + "\n").encode("utf-8")


def report_data(
    day: date, *, run_id: str, projection_sha256: str, composed: Composed
) -> dict[str, Any]:
    """The structured half of the native `mixed` report, bound to the same version as the body.

    `placements` is the one home of each item, `items` every place that shows an action.
    """
    return {
        "schema": DATA_SCHEMA,
        "operating_date": day.isoformat(),
        "run_id": run_id,
        "composer": COMPOSER,
        "projection_sha256": projection_sha256,
        "placements": [asdict(placement) for placement in composed.placements],
        "items": [asdict(item) for item in composed.items],
    }


def manifest_document(
    day: date,
    *,
    run_id: str,
    lanes: Mapping[str, Mapping[str, Any]],
    synthesis: FileRef,
    projection: FileRef,
    placed: int,
    expected: int,
    correspondence: Mapping[str, Any],
    report: ReportRef,
    action_register: RegisterRef,
    pulse_register: RegisterRef,
    preflight: Preflight,
    qa: FileRef,
    limitations: Sequence[str],
    qualification: FileRef | None,
    times: Mapping[str, str],
    cutoff: datetime | None = None,
) -> dict[str, Any]:
    """`lanes`: name to `{"status": "COMPLETE"|"QUALIFIED", "receipt": FileRef fields}`, or
    `{"status": "ABSENT", "receipt": None}` for one that gave no result that can be used."""
    return {
        "schema": MANIFEST_SCHEMA,
        "delivery_contract_revision": CONTRACT_REVISION,
        "operating_date": day.isoformat(),
        "run_id": run_id,
        "cutoff_at": (cutoff or day_times(day).cutoff).isoformat(),
        "lanes": {name: dict(value) for name, value in lanes.items()},
        "synthesis": {"receipt": asdict(synthesis), "projection": asdict(projection)},
        "coverage": {"placed": placed, "expected": expected},
        "correspondence": dict(correspondence),
        "composer": COMPOSER,
        "report": asdict(report),
        "action_register": asdict(action_register),
        "pulse_register": asdict(pulse_register),
        "preflight": asdict(preflight),
        "qa": {"status": "PASS", "receipt": asdict(qa)},
        "limitations": list(limitations),
        "qualification": None if qualification is None else asdict(qualification),
        "times": dict(times),
    }


def ready_document(
    manifest: Mapping[str, Any], *, manifest_ref: FileRef, ready_at: datetime
) -> dict[str, Any]:
    """READY, from the manifest already written and read back."""
    shared = ("operating_date", "run_id", "cutoff_at", "limitations")
    refs = ("report", "action_register", "pulse_register", "preflight")
    return {
        "schema_version": READY_SCHEMA_VERSION,
        "delivery_contract_revision": CONTRACT_REVISION,
        "timezone": ZONE.key,
        "status": _STATUSES[1] if manifest["limitations"] else _STATUSES[0],
        "ready_at": ready_at.astimezone(UTC).isoformat(),
        "manifest": asdict(manifest_ref),
        **{name: manifest[name] for name in (*shared, *refs)},
    }


# --- reading them --------------------------------------------------------------------------


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a name stands twice")
    return out


def _constant(_: str) -> NoReturn:
    raise ValueError("not a JSON number")


def strict_json(data: bytes, code: str) -> object:
    """One JSON document in which no name stands twice: the second would hide the first."""
    try:
        return json.loads(data, object_pairs_hook=_unique, parse_constant=_constant)
    except (ValueError, RecursionError):
        _hold(code)


def _document(data: bytes, code: str) -> dict[str, Any]:
    value = strict_json(data, code)
    if not isinstance(value, dict):
        _hold(code)
    return value


def _whole(value: object, *, least: int = 1) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _file(value: object, root: str, code: str) -> FileRef:
    if not isinstance(value, dict) or set(value) != {"path", "bytes", "sha256"}:
        _hold(code)
    path = value["path"]
    if (
        not isinstance(path, str)
        or not path.startswith(f"{root}/")
        or any(part in ("", ".", "..") for part in path.split("/"))
        or not _whole(value["bytes"])
        or not _sha(value["sha256"])
    ):
        _hold(code)
    return FileRef(**value)


def _version[Ref: (ReportRef, RegisterRef)](kind: type[Ref], value: object, code: str) -> Ref:
    names = set(kind.__dataclass_fields__)
    if not isinstance(value, dict) or set(value) != names:
        _hold(code)
    ids = (("report_id", _REPORT_ID), ("version_id", _VERSION_ID))
    if (
        any(not isinstance(value[n], str) or not p.fullmatch(value[n]) for n, p in ids)
        or any(not _sha(value[name]) for name in names if name.endswith("_sha256"))
        or any(not _whole(value[n]) for n in names & {"version_number", "body_bytes"})
    ):
        _hold(code)
    return kind(**value)


def _moment(value: object, code: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        _hold(code)
    return moment.astimezone(UTC)


_READY_FIELDS: Final = frozenset(
    [
        "schema_version",
        "delivery_contract_revision",
        "timezone",
        "status",
        "ready_at",
        "manifest",
        "operating_date",
        "run_id",
        "cutoff_at",
        "limitations",
        "report",
        "action_register",
        "pulse_register",
        "preflight",
    ]
)
_MANIFEST_FIELDS: Final = frozenset(
    [
        "schema",
        "delivery_contract_revision",
        "operating_date",
        "run_id",
        "cutoff_at",
        "lanes",
        "synthesis",
        "coverage",
        "correspondence",
        "composer",
        "report",
        "action_register",
        "pulse_register",
        "preflight",
        "qa",
        "limitations",
        "qualification",
        "times",
    ]
)


def ready_manifest(ready: bytes, *, day: date, root: str) -> FileRef:
    """The manifest a READY of this contract names; every other READY is a hold."""
    document = _document(ready, "ready_unreadable")
    if (
        document.get("delivery_contract_revision") != CONTRACT_REVISION
        or document.get("schema_version") != READY_SCHEMA_VERSION
    ):
        _hold("another_delivery_contract")
    if set(document) != _READY_FIELDS:
        _hold("ready_fields")
    if document["operating_date"] != day.isoformat() or document["timezone"] != ZONE.key:
        _hold("another_day")
    if document["status"] not in _STATUSES:
        _hold("not_ready")
    return _file(document["manifest"], root, "manifest_reference")


def admit(
    ready: bytes,
    manifest: bytes,
    *,
    day: date,
    root: str,
    now: datetime,
    times: DayTimes | None = None,
) -> Admitted:
    """This day's report, admitted for its one notebook; `root` is the day's own folder.

    `times` are those of the day's `START.json` (`daily_start.Start.times`). Without one the
    cutoff is 2:45 a.m., and READY may name no other.
    """
    ref = ready_manifest(ready, day=day, root=root)
    if len(manifest) != ref.bytes or hashlib.sha256(manifest).hexdigest() != ref.sha256:
        _hold("manifest_mismatch")
    said, held = _document(ready, "ready_unreadable"), _document(manifest, "manifest_unreadable")
    if held.get("schema") != MANIFEST_SCHEMA or set(held) != _MANIFEST_FIELDS:
        _hold("manifest_fields")
    if held["delivery_contract_revision"] != CONTRACT_REVISION:
        _hold("another_delivery_contract")
    for name in _READY_FIELDS & _MANIFEST_FIELDS:
        if said[name] != held[name]:
            _hold("ready_and_manifest_differ")
    if not isinstance(said["run_id"], str) or not _RUN_ID.fullmatch(said["run_id"]):
        _hold("run_id")

    times = times or day_times(day)
    cutoff = times.cutoff
    ready_at = _moment(said["ready_at"], "ready_time")
    if _moment(said["cutoff_at"], "cutoff_time") != cutoff:
        _hold("cutoff_time")
    if not cutoff < ready_at <= times.recovery_stops or ready_at > now:
        _hold("ready_time")

    limitations = said["limitations"]
    if not isinstance(limitations, list) or not all(
        isinstance(text, str) and text.strip() for text in limitations
    ):
        _hold("limitations")
    if (said["status"] == "READY_WITH_LIMITATIONS") != bool(limitations):
        _hold("limitations")
    _research(held, root, bool(limitations))
    qualification = held["qualification"]
    # The daily exception is one file: without it a limited day is no day, and a whole one has none.
    if (qualification is not None) != bool(limitations):
        _hold("qualification")
    if qualification is not None:
        qualification = _file(qualification, root, "qualification")

    preflight = said["preflight"]
    if (
        not isinstance(preflight, dict)
        or set(preflight) != {"profile", "layout_sha256", "pages"}
        or not _sha(preflight["layout_sha256"])
        or not _whole(preflight["pages"])
    ):
        _hold("preflight")
    if preflight["profile"] != PROFILE or held["composer"] != COMPOSER:
        _hold("another_renderer")
    return Admitted(
        day=day,
        run_id=said["run_id"],
        status=said["status"],
        ready_at=ready_at,
        cutoff=cutoff,
        late=ready_at > times.publish_by,
        limitations=tuple(limitations),
        qualification=qualification,
        lanes={name: lane["status"] for name, lane in held["lanes"].items()},
        placed=held["coverage"]["placed"],
        report=_version(ReportRef, said["report"], "report_reference"),
        action_register=_version(RegisterRef, said["action_register"], "register_reference"),
        pulse_register=_version(RegisterRef, said["pulse_register"], "register_reference"),
        synthesis=_file(held["synthesis"]["receipt"], root, "synthesis"),
        projection=_file(held["synthesis"]["projection"], root, "synthesis"),
        preflight=Preflight(**preflight),
        ready_sha256=hashlib.sha256(ready).hexdigest(),
        manifest=ref,
    )


def _research(held: Mapping[str, Any], root: str, limited: bool) -> None:
    """Six lanes accounted for, a synthesis, every placement and a passed QA; else a hold."""
    lanes = held["lanes"]
    if not isinstance(lanes, dict) or set(lanes) != set(LANES):
        _hold("research_lanes")
    qualified = False
    for lane in lanes.values():
        if not isinstance(lane, dict) or set(lane) != {"status", "receipt"}:
            _hold("research_lanes")
        if lane["status"] not in ("COMPLETE", "QUALIFIED", "ABSENT"):
            _hold("research_not_finished")
        qualified = qualified or lane["status"] != "COMPLETE"
        if lane["status"] == "ABSENT":
            if lane["receipt"] is not None:
                _hold("research_lanes")
            continue
        _file(lane["receipt"], root, "research_lanes")
    synthesis = held["synthesis"]
    if not isinstance(synthesis, dict) or set(synthesis) != {"receipt", "projection"}:
        _hold("synthesis")
    _file(synthesis["receipt"], root, "synthesis")
    coverage = held["coverage"]
    if not isinstance(coverage, dict) or set(coverage) != {"placed", "expected"}:
        _hold("coverage")
    if not _whole(coverage["placed"]) or coverage["placed"] != coverage["expected"]:
        _hold("coverage")
    letters = held["correspondence"]
    # An owed list that was not verified is not an empty one: it must say what is missing.
    if (
        not isinstance(letters, dict)
        or set(letters) != {"status", "limitation"}
        or letters["status"] not in ("VERIFIED", "QUALIFIED")
        or (letters["status"] == "QUALIFIED") != bool(letters["limitation"])
    ):
        _hold("correspondence")
    if (qualified or letters["status"] == "QUALIFIED") and not limited:
        _hold("limitation_not_said")
    qa = held["qa"]
    if not isinstance(qa, dict) or set(qa) != {"status", "receipt"} or qa["status"] != "PASS":
        _hold("qa")
    _file(qa["receipt"], root, "qa")


def check_placed(
    composed: Composed, drawn: ReportNotebook, *, limitations: Sequence[str], placed: int
) -> None:
    """The body is all of the projection, its coverage is the real one, its limits are said."""
    if placed != len(composed.placements):
        _hold("coverage")
    if any(" ".join(limit.split()) not in composed.texts for limit in limitations):
        _hold("limitation_not_said")
    if len(drawn.brief.blocks) != composed.blocks:
        _hold("blocks_differ")
    if changed_texts(drawn.brief, composed.texts):
        _hold("text_changed")


def notebook_of(
    day: date, body: str, measure: Measure, *, limited: bool, cutoff: datetime | None = None
) -> ReportNotebook:
    """The day's notebook, as the producer's preflight and the worker both draw it."""
    banner = Banner("BRIEFING WITH LIMITATIONS", "Verified items only") if limited else None
    until = (cutoff or day_times(day).cutoff).astimezone(ZONE)
    as_of = f"Information before {until.hour}:{until:%M} a.m. ET"
    return build_report_notebook(day, body, measure, as_of=as_of, banner=banner)


def anchors_of(composed: Composed, drawn: ReportNotebook, binding: Mapping[str, Any]) -> Anchors:
    """Where the drawn notebook shows each action, under the number printed for it."""
    blocks = drawn.brief.blocks
    labels = {
        shown.item: blocks[shown.block].rows[shown.row + 1][0]
        for shown in composed.items
        if shown.row is not None and blocks[shown.block].rows[0][0] == "No."
    }
    places: dict[tuple[int, int | None], list[Any]] = {}
    for bound in drawn.bounds:
        places.setdefault((bound.block, bound.row), []).append(bound)
    rows = [
        Anchor(labels[shown.item], shown.item, at.page, round(at.top, 2), round(at.bottom, 2))
        for shown in composed.items
        if shown.item in labels
        for at in places.get((shown.block, shown.row), ())
    ]
    if {shown.item for shown in composed.items} - {row.item for row in rows}:
        _hold("action_without_its_number")
    made = Anchors(
        binding=dict(binding),
        page_height=PAGE_HEIGHT,
        pages=len(drawn.layout.pages),
        rows=tuple(rows),
        notes=tuple(NotesArea(*area) for area in drawn.notes),
    )
    anchors_document(made)
    return made


_DAY_FIELDS: Final = frozenset(
    [
        "schema",
        "operating_date",
        "owner",
        "roster",
        "proposals",
        "answers",
        "rechecks",
        "inventory",
        "threads",
        "coverage",
        "pulse",
        "sections",
    ]
)


def _covered(
    said: Mapping[str, Any],
    ledger: Ledger | None,
    earlier: Ledger | None,
    *,
    first: bool,
    limitations: Sequence[str] = (),
) -> Coverage:
    """What the day says it covered. A candidate that is not settled makes it incomplete,
    whatever the day says: it may be anything, the owner's own action too. So does a lane that
    was not read to its end, and a ledger not compared with the one it was made on, or made on
    none though this is not the `first` day. A candidate of unknown arrival was read; the day
    only says so, and so of one whose two versions nobody can put in order. A register that
    holds nothing may be the first or that of an empty day: then the day says that its ledger
    begins with it."""
    covered = Coverage(**{**said, "gaps": tuple(said["gaps"])})
    if limitations:
        # The day's own decision comes first, and no answer above it is called complete.
        rest = [gap for gap in covered.gaps if gap not in limitations]
        covered = Coverage(actions=False, replies=False, others=False, gaps=(*limitations, *rest))
    if ledger is None:
        return covered

    def items(found: Mapping[str, int]) -> tuple[str, str]:
        many = sum(found.values())
        lanes = ", ".join(f"{_lane(lane)} {count}" for lane, count in found.items())
        return f"{many} item{'s' if many > 1 else ''}", lanes

    gaps = []
    if left := unsettled(ledger):
        many, lanes = items(left)
        gaps.append(f"{many} found and not settled yet ({lanes}).")
    if short := [lane for lane in LANES if lane not in ledger.enumerated]:
        gaps.append(f"Not read to the end: {', '.join(map(_lane, short))}.")
    compared = earlier is not None and earlier.digest == ledger.basis
    if not (compared if ledger.basis else first):
        gaps.append("The items were not compared with those of the day before.")
    if gaps:
        covered = Coverage(actions=False, replies=False, others=False, gaps=(*covered.gaps, *gaps))
    if first and not ledger.basis:
        said_ = "The list of items begins with this day: there was no earlier one to compare with."
        covered = replace(covered, gaps=(*covered.gaps, said_))
    if undated := unknown_arrival(ledger):
        many, lanes = items(undated)
        said_ = f"{many} used without knowing when received ({lanes})."
        covered = replace(covered, gaps=(*covered.gaps, said_))
    if unordered := unknown_order(ledger):
        many, lanes = items(unordered)
        said_ = f"{many} read again: which of two versions is newer is not known ({lanes})."
        covered = replace(covered, gaps=(*covered.gaps, said_))
    return covered


def _lane(name: str) -> str:
    return name.replace("_", " ").lower()


def _unknown_arrival(
    proposals: object, undated: Mapping[str, str], cutoff: datetime
) -> list[object]:
    """The proposals as the register keeps them: what the decision calls of unknown arrival has
    no time there either, whatever the synthesis says, so that a later day still marks it. A
    time after the cutoff stays: such a finding waits for the next day."""
    if not isinstance(proposals, list):
        _hold("accountability_fields")
    made: list[object] = []
    for one in proposals:
        if isinstance(one, dict) and one.get("id") in undated:
            evidence = one.get("evidence")
            rows = evidence if isinstance(evidence, list) else []
            times = [row.get("available_at") for row in rows if isinstance(row, dict)]
            if all(when is None or _moment(when, "bad_date") < cutoff for when in times):
                kept = [
                    row | {"available_at": None}
                    if isinstance(row, dict) and not str(row.get("basis")).startswith("owner_")
                    else row
                    for row in rows
                ]
                one = one | ({"evidence": kept} if rows else {})
        made.append(one)
    return made


def next_day(
    day: date,
    said: object,
    *,
    prior: object,
    feedback: Sequence[bytes],
    measure: Measure,
    limitations: Sequence[str] = (),
    absent: Collection[str] = (),
    undated: Mapping[str, str] | None = None,
    set_aside: int = 0,
    unchecked: Sequence[str] = (),
    earlier: object = None,
    cutoff: datetime | None = None,
) -> tuple[Register, Plan]:
    """The day's register and projection, from what the synthesis said and the owner wrote.

    `prior` is the previous register's own document, `feedback` the files of every notebook
    that the worker has read, `earlier` the candidate ledger of an earlier day, `limitations`
    those of the day's own decision, `absent` its lanes that gave nothing, `undated` what it
    uses of unknown arrival, `set_aside` how many the synthesis left out and `unchecked` the
    notes of the day's `START.json`. The refusals are
    `AccountabilityError`'s and `ProjectionError`'s.
    """
    if not isinstance(said, dict) or said.get("schema") != ACCOUNTABILITY_SCHEMA:
        _hold("accountability_fields")
    if set(said) - {"candidates"} != _DAY_FIELDS or said["operating_date"] != day.isoformat():
        _hold("accountability_fields")
    notes: list[Note] = [note for data in feedback for note in read_feedback(data)[1]]
    known = read_register(prior)
    until = cutoff or day_times(day).cutoff
    register = advance(
        known,
        day=day,
        cutoff=until,
        owner=said["owner"],
        proposals=_unknown_arrival(said["proposals"], undated or {}, until),
        notes=notes,
        answers=said["answers"],
        rechecks=said["rechecks"],
        roster=said["roster"],
    )
    ledger: Ledger | None = None
    before = None if earlier is None else read_ledger(earlier)
    if "candidates" in said:
        # The lanes' own ledger: what the day states of it is counted, never taken as said.
        ledger = read_ledger(said["candidates"])
        if (
            ledger.day != day.isoformat()
            or said["inventory"] != inventory(ledger)
            or said["threads"] != thread_counts(ledger)
        ):
            _hold("candidates_do_not_add_up")
        if before is not None:
            follows(before, ledger)
    elif before is not None:
        _hold("candidates_missing")
    measure = cache(measure)  # the opening is drawn until it fits, with the same words
    lanes = check_inventory(
        said["inventory"], said["threads"], register, LANES, held=ledger is not None
    )

    def fits(projection: dict[str, Any]) -> int | str:
        try:
            body = compose(projection, day=day).body
            return notebook_of(day, body, measure, limited=bool(limitations), cutoff=cutoff).opening
        except ContentHoldError as hold:
            if hold.code == MY_DAY_TOO_LONG:
                return OPENING[0]
            if hold.code == "opening_over_two_pages":
                return OPENING[1]
            raise

    made = plan(
        register,
        coverage=_covered(
            said["coverage"],
            ledger,
            before,
            first=known == Register(known.day, ()),
            limitations=limitations,
        ),
        threads=said["threads"],
        lanes={name: None if name in absent else count for name, count in lanes.items()},
        pulse=said["pulse"],
        sections=said["sections"],
        near_days=NEAR_DAYS,
        works=is_operating_day,
        fits=fits,
        undated=undated,
        set_aside=set_aside,
        unchecked=unchecked,
    )
    return register, made
