"""MPI-DDEP 07: a source-only packet, the reader that opens it, and the request made from it.

`observe` is the independent reader. It opens every source, takes the digest of the bytes it
got, finds each place in the text, and compares a workbook with its text copy cell by cell. What
it cannot open or does not find is not in its answer, whatever the packet says.

`request_for` is the Meeting pipeline's planner. It uses the packet's identity, invitation and
scopes only, and no judgement: agenda lines are explicit topics; without them there is one
presumed topic; a series adds its open points; and there is always one question for what else
matters. A worker proposes further topics, which become an extension.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from my_pa.application.joint_research import (
    ALL_DATES,
    LANES,
    MEETING_PIPELINE,
    Enumeration,
    Evidence,
    SourceReceipt,
    Window,
    digest,
    moment,
    same_but_for_form,
    stored,
)
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep_dispatch import Phase, PrepDispatchPolicy, PrepJob, new_job
from my_pa.domain.meeting.prep_roster import RosterEntry

MINUTE = timedelta(minutes=1)
RUN = "20261227T180406Z-GPT-JOINT-905a7f85"
_XLSX = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class PacketError(ValueError):
    pass


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def pin(record: object, path: str) -> dict[str, Any]:
    """Of a record that this run made, by its own bytes."""
    data = stored(record)
    sha = hashlib.sha256(data).hexdigest()
    return {"workspace_id": "mcp", "path": path, "version": f"sha256:{sha}", "sha256": sha,
            "bytes": len(data)}  # fmt: skip


@dataclass(frozen=True)
class Packet:
    folder: Path
    document: Mapping[str, Any]
    sha256: str

    @classmethod
    def load(cls, folder: Path) -> Packet:
        data = (folder / "PACKET.json").read_bytes()
        document = json.loads(data)
        if document["schema"] != "mpi-ddep-07-source-packet-v1" or not document["synthetic"]:
            raise PacketError("not a fictional source packet")
        packet = cls(folder, document, hashlib.sha256(data).hexdigest())
        packet._keep_out()
        return packet

    @property
    def excluded(self) -> dict[str, Mapping[str, Any]]:
        """What the scope shuts out, by name only: never supplied, opened, counted or cited."""
        return {f"{row['source_id']}@{row['version']}": row
                for row in self.document.get("excluded", ())}  # fmt: skip

    def _keep_out(self) -> None:
        """Before any source is opened."""
        rules = {s["scope_id"]: s["exclusions"] for s in self.document["scopes"]}
        given = {f"{s['source_id']}@{s['version']}" for s in self.document["sources"]}
        listed = {key for row in self.document["enumeration"] for key in row["source_ids"]}
        for key, row in self.excluded.items():
            if row["exclusion"] not in rules.get(row["scope_id"], ()):
                raise PacketError(f"excluded by no rule of its scope: {key}")
            if key in given | listed or row["content"] != "not supplied":
                raise PacketError(f"excluded and supplied: {key}")
        files = {name for s in self.document["sources"] for name in (s["file"], s["text_file"])}
        there = self.folder / "sources"
        extra = {f"sources/{f.name}" for f in there.iterdir()} - files if there.is_dir() else ()
        if self.excluded and extra:
            raise PacketError("a file that no source names")

    @property
    def packet_id(self) -> str:
        return str(self.document["packet_id"])

    @property
    def phase(self) -> Phase:
        return Phase(self.document["phase"])

    @property
    def cutoff(self) -> datetime:
        return moment(self.document["cutoff_at"])

    @property
    def descriptors(self) -> dict[tuple[str, str], str]:
        return {(row["family"], row["scope_id"]): row["descriptor"]
                for row in self.document["enumeration"]}  # fmt: skip

    @property
    def meeting_id(self) -> str:
        """The packet's own name of the Meeting, in the form that My PA stores."""
        name = str(self.document["occurrence"]["occurrence_id"])
        return "mtg_" + hashlib.sha256(name.encode()).hexdigest()[:32]

    @property
    def series_id(self) -> str | None:
        name = self.document["occurrence"]["series_id"]
        return None if name is None else "mser_" + hashlib.sha256(name.encode()).hexdigest()[:32]

    @property
    def roster_receipt(self) -> dict[str, Any]:
        seen = self.document["roster_receipt"]
        record = {**seen, "occurrence": self.document["occurrence"]}
        return pin(record, f"packets/{self.packet_id}/roster")

    def entry(self, version: int = 1) -> RosterEntry:
        meeting = self.document["occurrence"]
        return RosterEntry(
            meeting_id=self.meeting_id, version=version, status=MeetingStatus.SCHEDULED,
            title=meeting["title"], start_at=moment(meeting["start_at"]),
            end_at=moment(meeting["end_at"]), timezone_name=meeting["zone"],
            updated_at=moment(self.document["roster_receipt"]["observed_at"]),
            meeting_series_id=self.series_id,
        )  # fmt: skip

    def text_of(self, source: Mapping[str, Any]) -> str:
        name = str(source["text_file"] or source["file"])
        return (self.folder / name).read_text("utf-8")

    def texts(self) -> dict[str, str]:
        return {f"{s['source_id']}@{s['version']}": self.text_of(s)
                for s in self.document["sources"]}  # fmt: skip


# ------------------------------------------------------------------- the reader


def _xml(data: bytes) -> ElementTree.Element:
    """Of a fictional workbook whose digest was checked before."""
    return ElementTree.fromstring(data)  # noqa: S314


def workbook_cells(path: Path) -> dict[str, str]:
    """Every cell of a workbook that holds something, as "Sheet!A1": what it shows."""
    cells = {}
    with zipfile.ZipFile(path) as book:
        names = book.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = _xml(book.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in si.iter(f"{_XLSX}t")) for si in root]
        links = {
            link.get("Id"): str(link.get("Target")).lstrip("/").removeprefix("xl/")
            for link in _xml(book.read("xl/_rels/workbook.xml.rels"))
        }
        rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        workbook = _xml(book.read("xl/workbook.xml"))
        for sheet in workbook.iter(f"{_XLSX}sheet"):
            part = _xml(book.read(f"xl/{links[sheet.get(rel)]}"))
            for cell in part.iter(f"{_XLSX}c"):
                value = cell.find(f"{_XLSX}v")
                if cell.get("t") == "inlineStr":
                    shown = "".join(t.text or "" for t in cell.iter(f"{_XLSX}t"))
                elif value is None or value.text is None:
                    continue
                else:
                    shown = shared[int(value.text)] if cell.get("t") == "s" else value.text
                if shown:
                    cells[f"{sheet.get('name')}!{cell.get('r')}"] = shown
    return cells


def _alike(shown: str, said: str) -> bool:
    """A number may be written in another way in the text copy, and a date as a date."""
    if shown == said:
        return True
    try:
        number = float(shown)
    except ValueError:
        return " ".join(shown.split()) == " ".join(said.split())
    try:
        return number == float(said)
    except ValueError:
        day = re.match(r"\d{4}-\d{2}-\d{2}", said)
        since = datetime(1899, 12, 30, tzinfo=UTC)
        return day is not None and (since + timedelta(days=number)).date().isoformat() == day[0]


def _rows(text: str) -> dict[str, str]:
    """The text copy of a workbook: cell, type, value and formula, by tabs."""
    rows = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and re.fullmatch(r".+![A-Z]+[0-9]+", parts[0]):
            rows[parts[0]] = parts[2]
    return rows


def _column(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


def place_text(text: str, place: str) -> str | None:
    """What stands at "line:3" or "Sheet!A1:C2"; `None`: there is no such place."""
    if found := re.fullmatch(r"line:([1-9][0-9]*)", place):
        lines = text.splitlines()
        number = int(found[1])
        return lines[number - 1].strip() or None if number <= len(lines) else None
    found = re.fullmatch(r"(.+)!([A-Z]+)([0-9]+)(?::([A-Z]+)([0-9]+))?", place)
    if found is None:
        return None
    sheet, left, top = found[1], _column(found[2]), int(found[3])
    right, bottom = _column(found[4] or found[2]), int(found[5] or found[3])
    inside = []
    for name, value in _rows(text).items():
        where = re.fullmatch(r"(.+)!([A-Z]+)([0-9]+)", name)
        assert where is not None
        column, row = _column(where[2]), int(where[3])
        if where[1] == sheet and left <= column <= right and top <= row <= bottom and value:
            inside.append(f"{name}={value}")
    return "\n".join(inside) or None


def _window(row: Mapping[str, Any], cutoff: datetime) -> Window | None:
    """The dates that the packet's own index says it lists. It was frozen before any worker."""
    return Window(None, cutoff) if row["descriptor"].endswith("all dates") else None


def observe(packet: Packet, request: Mapping[str, Any], at: datetime) -> Evidence:
    """Open every source of the packet now, and say what was found."""
    receipts, found = [], set()
    for source in packet.document["sources"]:
        key = f"{source['source_id']}@{source['version']}"
        try:
            data = (packet.folder / source["file"]).read_bytes()
            text = packet.text_of(source)
        except (OSError, UnicodeDecodeError):
            continue
        sha = hashlib.sha256(data).hexdigest()
        if sha != source["sha256"] or len(data) != source["bytes"]:
            continue
        if source["text_file"] is not None:
            if hashlib.sha256(text.encode()).hexdigest() != source["text_sha256"]:
                continue
            true, said = workbook_cells(packet.folder / source["file"]), _rows(text)
            said = {name: value for name, value in said.items() if value}
            if true.keys() != said.keys() or not all(_alike(true[n], said[n]) for n in true):
                continue
        places = []
        for place in source["locators"]:
            there = place_text(text, place)
            if there is not None:
                places.append((place, hashlib.sha256(there.encode()).hexdigest()))
        if len(places) != len(source["locators"]):
            continue
        effective = source["effective_at"]
        available = moment(source["available_at"])
        receipts.append(
            SourceReceipt(
                lane=source["family"], scope_id=source["scope_id"],
                source_id=source["source_id"], version=str(source["version"]),
                content_sha256=sha, size=len(data), words_sha256=same_but_for_form(text),
                origin_id=source["origin_id"], origin_relation=source["origin_relation"],
                authority=source["authority"], available_at=available,
                effective_at=None if effective is None else moment(effective),
                # What becomes available later is known of, not read, until then.
                observed_at=max(at, available), places=tuple(places),
                title=source["title"],
            )
        )  # fmt: skip
        found.add((source["family"], source["scope_id"], key))
    rows = []
    for row in packet.document["enumeration"]:
        where = (row["family"], row["scope_id"])
        mine = {key for lane, scope, key in found if (lane, scope) == where}
        rows.append(
            Enumeration(
                lane=row["family"], scope_id=row["scope_id"], descriptor=row["descriptor"],
                sources=tuple(sorted(mine)),
                terminal=row["terminal"] is True and mine == set(row["source_ids"]),
                unavailable=tuple(gap["designation"] for gap in row["unavailable"]),
                observed_at=at,
                window=_window(row, moment(packet.document["cutoff_at"])),
            )
        )  # fmt: skip
    return Evidence(digest(request), tuple(receipts), tuple(rows))


# ------------------------------------------------------------------ the planner


def _agenda(text: str) -> list[str]:
    """The lines of an invitation that are its agenda: a list, or what it says it is for."""
    items = []
    for line in text.splitlines():
        line = line.strip()
        if found := re.match(r"(?:[-*\u2022]|\d{1,2}[.)])\s+(.+)", line):
            items.append(found[1])
        elif found := re.match(r"(?:agenda|purpose|objective)s?\s*:\s*(.+)", line, re.IGNORECASE):
            items += [part.strip() for part in found[1].split(";")]
    return [item.rstrip(".") for item in items if item.strip()]


def _topics(packet: Packet) -> list[dict[str, Any]]:
    meeting, scopes = packet.document["occurrence"], packet.document["scopes"]
    invite = [s for s in packet.document["sources"] if s["source_id"] == meeting["invite_source_id"]
              and moment(s["available_at"]) < packet.cutoff]  # fmt: skip
    agenda = _agenda(packet.text_of(invite[-1])) if invite else []
    refs = [] if not invite else [
        {"system": "fictional", "record_id": invite[-1]["source_id"],
         "version": str(invite[-1]["version"]), "sha256": invite[-1]["sha256"],
         "locator": invite[-1]["locators"][0]}
    ]  # fmt: skip
    wanted = [
        (item, "explicit", "the invitation names it", "authoritative",
         f"What does the owner have to know, decide or ask about this: {item}?")
        for item in agenda
    ] or [
        (meeting["title"], "presumed", "no agenda is given; taken from the title and description",
         "inferred", f"What does this Meeting have to settle: {meeting['title']}?")
    ]  # fmt: skip
    if meeting["series_id"] is not None:
        wanted.append(
            ("Open points of the series", "series", "the Meeting belongs to a series", "supported",
             "Which commitments, decisions and questions of earlier Meetings are still open?")
        )  # fmt: skip
    wanted.append(
        ("Anything else that matters", "standing", "asked for every Meeting", "supported",
         "Which other facts, changes, conflicts or risks in the sources matter here?")
    )  # fmt: skip
    ids = [scope["scope_id"] for scope in scopes]
    lanes = [lane for lane in LANES if any(lane in s["allowed_source_families"] for s in scopes)]
    return [
        {
            "topic_id": f"T{n}", "topic_key": None, "title": title,
            "origin": {"kind": kind, "basis": basis, "refs": refs if kind != "standing" else [],
                       "confidence": confidence},
            "scope_keys": ids, "decision_question": question, "priority": "normal",
            "required": True, "lead_lane": "MEETINGS" if kind == "series" else lanes[0],
            "assignments": [
                {
                    "lane": lane, "requirement": "required",
                    "reason": "every source family of the scope is read in full",
                    "source_scope_ids": [s["scope_id"] for s in scopes
                                         if lane in s["allowed_source_families"]],
                    "questions": [
                        "What is the current state, and which source and version says so?",
                        "What changed, when, and what contradicts it?",
                        "Who has to do or decide what, by when, and on what basis?",
                    ],
                    "closure_criteria": [
                        "every source of the lane that was available before the cutoff is read",
                        "what is missing or unclear is said",
                    ],
                    "search_window_start": None,
                    "history_rule": ALL_DATES,
                    "required_source_designations": [],
                }
                for lane in lanes
            ],
            "dependencies": [], "exclusions": sorted({e for s in scopes for e in s["exclusions"]}),
            "output_requirements": [
                "official agenda item" if kind == "explicit" else "recommended preparation item",
                "readable citations with title, date and place",
            ],
        }
        for n, (title, kind, basis, confidence, question) in enumerate(wanted, 1)
    ]  # fmt: skip


def job_of(packet: Packet, policy: PrepDispatchPolicy | None = None) -> PrepJob:
    """The parent job as D2 will make it: its id follows from the Meeting and its time."""
    seen = moment(packet.document["roster_receipt"]["observed_at"])
    return new_job(packet.entry(), packet.phase, policy or PrepDispatchPolicy(), seen)


def request_for(
    packet: Packet,
    prior: Mapping[str, Any] | None = None,
    *,
    occurrence_version: int = 1,
    policy: PrepDispatchPolicy | None = None,
) -> dict[str, Any]:
    """The common request. A refresh needs `prior`, which exists only after its first prep."""
    policy = policy or PrepDispatchPolicy()
    job, meeting = job_of(packet, policy), packet.document["occurrence"]
    if (packet.phase is Phase.REFRESH) is not (prior is not None):
        raise PacketError("a refresh, and only a refresh, follows a prep")
    cutoff, native = packet.cutoff, job.native_deadline
    span = native - cutoff
    if span < policy.budget(packet.phase).work:
        raise PacketError("the work does not fit between the cutoff and the native deadline")

    def at(part: float) -> str:
        return iso(cutoff + timedelta(seconds=int(span.total_seconds() * part)))

    source = {"workspace_id": "mcp", "path": f"packets/{packet.packet_id}/PACKET.json",
              "version": f"sha256:{packet.sha256}", "sha256": packet.sha256,
              "bytes": (packet.folder / "PACKET.json").stat().st_size}  # fmt: skip
    capacity = Path(__file__).parent / "fixtures" / "causal_capacity.py.txt"
    sha = hashlib.sha256(capacity.read_bytes()).hexdigest()
    release = cutoff - policy.budget(packet.phase).slack
    return {
        "schema": "shared-research-v1", "kind": "request", "synthetic": True,
        "request_id": "req_" + hashlib.sha256(
            "\x1f".join((MEETING_PIPELINE, job.job_id)).encode()).hexdigest()[:32],
        "pipeline_id": MEETING_PIPELINE, "pipeline_run_id": f"{RUN}/{packet.packet_id}",
        "revision": packet.document.get("request_revision", 1),
        "supersedes": packet.document.get("supersedes_request"), "created_at": iso(release),
        "requester": "MPI-DDEP dispatcher (simulated)",
        "purpose": f"Preparation for one fictional Meeting: {meeting['title']}",
        "priority": "normal",
        "binding": {
            "kind": "meeting_prep", "occurrence_id": packet.meeting_id,
            "occurrence_version": str(occurrence_version),
            "schedule_revision": str(job.schedule_revision),
            "series_id": packet.series_id, "project_id": meeting["project_id"],
            "start_at": iso(job.start_at), "end_at": meeting["end_at"], "zone": meeting["zone"],
            "roster_receipt": packet.roster_receipt, "job_id": job.job_id,
            "phase": packet.phase.value, "eligibility": "eligible",
            "eligibility_reason": "fictional Meeting, admitted by the packet",
            "prior_prep": prior, "native_deadline_at": iso(native),
            "device_target_at": iso(job.device_deadline),
            "roster_receipt_id": packet.document["roster_receipt"]["id"],
            "roster_observed_at": packet.document["roster_receipt"]["observed_at"],
            "exclusions_checked": ["fictional roster of one packet"],
            "capacity_plan_pin": {"workspace_id": "mcp", "path": "causal_capacity.py",
                                  "version": f"sha256:{sha}", "sha256": sha,
                                  "bytes": capacity.stat().st_size},
            "budget_basis": "provisional", "native_commit_reserve_seconds": None,
            "downstream_reserve_seconds": None,
        },
        "scope": [
            {**{k: s[k] for k in ("scope_id", "kind", "subject_id", "relationship",
                                  "allowed_source_families", "exclusions")},
             "access_policy_ref": source}
            for s in packet.document["scopes"]
        ],
        "authority_pins": [source], "source_boundary": "my_pa_authorized_only",
        "deadlines": {
            "release_at": iso(release), "cutoff_at": iso(cutoff),
            "initial_receipt_target_at": at(0.25), "followup_request_target_at": at(0.35),
            "lane_final_due_at": at(0.6), "synthesis_due_at": at(0.8), "producer_due_at": at(1),
            "hard_stop_at": iso(job.start_at - policy.claim_cutoff),
        },
        "topics": _topics(packet), "producer_id": "mpi-ddep-producer (simulated)",
        "return_route_id": "joint-run-return",
    }  # fmt: skip
