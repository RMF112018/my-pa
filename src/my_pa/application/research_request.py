"""MPI-DDEP 08: writes what is to be researched for a Meeting, as its controller.

A prep worker that has claimed a job waits for a request. `RequestWriter.write` makes it from the
reading list (`reading_list`), the job and fixed rules, and stores it under the controller's own
login. No model and no researcher has a word in it. The files to read are laid first and named by
their content, so a request never points at something that is not there.

**The topics** are what the invitation lists as its agenda, word for word; the open points, when
there is an earlier Meeting or an open item; and one for all else. Each lane with a source reads
all of it for every topic. `title_kind` and `question_of` are the rule again, for the reader: it
judges a title or a question only by comparing it with this.

**A real Meeting is not written as an invented one.** The gate says how a request is marked and
whether
the owner approved research about real Meetings (`real_research`). It is asked before
anything of the Meeting is read.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Protocol

from my_pa.application.joint_research import (
    ALL_DATES,
    MEETING_PIPELINE,
    Plan,
    PlanError,
    digest,
    stored,
)
from my_pa.application.prep_handoff import PriorPrep
from my_pa.application.prep_service import REQUEST, WorkerRuns
from my_pa.application.reading_list import (
    ONLY_DATA,
    SCOPE,
    Listed,
    ReadingList,
    lane_file,
    passages,
    zulu,
)
from my_pa.application.real_research import Gate
from my_pa.domain.meeting.paragraphs import POINT
from my_pa.domain.meeting.prep_dispatch import Phase, PrepDispatchPolicy, PrepJob
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage
from my_pa.domain.meeting.prep_sources import OpenItemsError
from my_pa.domain.meeting.research_exchange import FolderError, Role, reading

__all__ = [
    "NOT_ASSESSED",
    "OPEN_POINTS",
    "RequestWriter",
    "agenda",
    "exchange_name",
    "question_of",
    "request_id_of",
]

OPEN_POINTS: Final = "Open points"
ANYTHING: Final = "Anything else that matters"
#: The standing topics, each with its question. They claim nothing.
STANDING: Final[Mapping[str, str]] = {
    OPEN_POINTS: "Which commitments, decisions and questions are still open?",
    ANYTHING: "Which other facts, changes, conflicts or risks in the sources matter here?",
}
#: What a researcher says of the meaning of something, which no comparison can show. The common
#: file form wants a text there, and the change page of an update would print it.
NOT_ASSESSED: Final = "What this means for the Meeting is not assessed."
#: A point of a list, also with what leads to it (`paragraphs`).
_BULLET: Final = re.compile(r"(?:.*\u2022\s+(?:\d{1,2}[.)]\s+)?|(?:[-*]|\d{1,2}[.)])\s+)(.+)")
_NAMED: Final = re.compile(r"(?:agenda|purpose|objective)s?\s*:\s*(.+)", re.IGNORECASE)
#: A line of a call's joining details is no topic, and neither is what no brief could show.
_NO_TOPIC: Final = re.compile(r"://|www\.|@|\"|[<>|`\\]|\b(?:passcode|meeting id|dial)\b", re.I)


class Jobs(Protocol):
    def get(self, job_id: str) -> PrepJob | None: ...


class Folder(Protocol):
    def write_new(self, request_id: str, name: str, body: bytes) -> bool: ...


#: Stores one record under the controller's login: name, body and request.
type Store = Callable[[str, bytes, str], None]


def agenda(lines: Sequence[str], most: int) -> list[tuple[int, str]]:
    """The items of an agenda with the index of their line, in the words of the invitation."""
    found: list[tuple[int, str]] = []
    for n, line in enumerate(lines):
        if hit := _BULLET.fullmatch(line):
            items = [hit[1]]
        elif hit := _NAMED.fullmatch(line):
            items = hit[1].split(";")
        else:
            continue
        for item in items:
            text = " ".join(item.split()).rstrip(".")
            known = {one.casefold() for _, one in found} | {one.casefold() for one in STANDING}
            if (
                3 <= len(text) <= 160
                and not _NO_TOPIC.search(text)
                and text.casefold() not in known
            ):
                found.append((n, text))
    return found[:most]


def question_of(title: str) -> str:
    return STANDING.get(title) or (
        f"What does the owner have to know, decide or ask about this: {title.rstrip('?')}?"
    )


def request_id_of(job: PrepJob) -> str:
    said = "\x1f".join((MEETING_PIPELINE, job.job_id, str(job.attempt)))
    return "req_" + hashlib.sha256(said.encode()).hexdigest()[:32]


def exchange_name(request_id: str, attempt: int | None) -> str:
    """Another attempt of the job has a folder of its own."""
    return f"{request_id}-{attempt}"


@dataclass
class RequestWriter:
    workers: Sequence[str]
    runs: WorkerRuns
    jobs: Jobs
    #: The request that was stored for this attempt, if there is one.
    stored: Callable[[str, int], bytes | None]
    reading: ReadingList
    folder: Folder
    store: Store
    prior: Callable[[PrepJob], PriorPrep | None]
    clock: Callable[[], datetime]
    #: Whether this Meeting may be researched, and how its request is marked. No default.
    gate: Gate
    policy: PrepDispatchPolicy = field(default_factory=PrepDispatchPolicy)

    def write(self) -> dict[str, int]:
        """What became of each worker that waits for a request, in closed words."""
        did: dict[str, int] = {}
        for name in self.workers:
            run = self.runs.open_run(name)
            if run is None or run.stage is not WorkerStage.WANTING_REQUEST:
                continue
            word = self._write(run)
            did[word] = did.get(word, 0) + 1
        return did

    def _write(self, run: WorkerRun) -> str:
        # Before anything of the Meeting is read.
        if why := self.gate.fault(self.gate.mark, MEETING_PIPELINE):
            return why
        assert run.job_id is not None and run.attempt is not None  # noqa: S101 - the table says so
        if self.stored(run.job_id, run.attempt) is not None:
            return "written_before"
        job, now = self.jobs.get(run.job_id), self.clock()
        if job is None or job.attempt != run.attempt:
            return "job_gone"
        if job.native_deadline - now < self.policy.budget(job.phase).work:
            return "too_late"  # the watchdog tells of a job that nobody finishes
        prior = self.prior(job)
        if (job.phase is Phase.REFRESH) is not (prior is not None):
            return "no_first_prep"
        try:
            listed = self.reading.make(job.meeting_id, now)
        except OpenItemsError:
            return "register_not_read"
        read = () if listed is None else listed.of("MEETINGS")
        if listed is None or not read or read[0].ref.source_id != job.meeting_id:
            # Changed in this very moment, perhaps. Another source is not taken for the invitation.
            return "meeting_not_read"
        request_id = request_id_of(job)
        name = exchange_name(request_id, run.attempt)
        files = {lane: lane_file(listed, lane, name) for lane in listed.lanes}
        names = {}
        for lane, body in files.items():
            sha = hashlib.sha256(body).hexdigest()
            file = reading(Role(lane), sha)
            names[lane] = {"file": file, "sha256": sha, "bytes": len(body)}
            try:
                self.folder.write_new(name, file, body)  # the same, if there is one
            except FolderError:
                return "folder_not_written"
        request = self._request(run, job, listed, prior, now, names)
        try:
            Plan.freeze(request, self.gate)
        except PlanError:
            return "request_refused"
        record = {
            "schema": REQUEST,
            "note": ONLY_DATA,
            "attempt": run.attempt,
            "request": request,
            "descriptors": [[lane, SCOPE, listed.descriptor(lane)] for lane in listed.lanes],
            "files": names,
            "reading": listed.record(),
        }
        body = json.dumps(record, sort_keys=True, ensure_ascii=False).encode()
        self.store(f"{run.job_id}/{run.attempt}", body, request_id)
        return "written"

    def _request(
        self,
        run: WorkerRun,
        job: PrepJob,
        listed: Listed,
        prior: PriorPrep | None,
        now: datetime,
        names: Mapping[str, object],
    ) -> dict[str, Any]:
        entry = json.loads(run.roster or "{}")["entry"]
        subject = listed.subject
        budget = self.policy.budget(job.phase)
        # Begun on the evening before, it still takes no longer than on the day.
        span = min(job.native_deadline - now, budget.work + budget.slack)

        def at(part: float) -> str:
            return zulu(now + timedelta(seconds=int(span.total_seconds() * part)))

        def pin(record: object, path: str) -> dict[str, Any]:
            data = stored(record)
            sha = hashlib.sha256(data).hexdigest()
            return {"workspace_id": "mcp", "path": path, "version": f"sha256:{sha}",
                    "sha256": sha, "bytes": len(data)}  # fmt: skip

        listing = pin({"files": names, "reading": listed.record()}, f"{job.job_id}/reading")
        roster = {"workspace_id": "mcp", "path": f"{job.job_id}/{run.attempt}/roster",
                  "version": f"sha256:{run.roster_sha256}", "sha256": run.roster_sha256,
                  "bytes": len((run.roster or "").encode())}  # fmt: skip
        return {
            "schema": "shared-research-v1",
            "kind": "request",
            "synthetic": self.gate.mark,
            "request_id": request_id_of(job),
            "pipeline_id": MEETING_PIPELINE,
            "pipeline_run_id": f"{MEETING_PIPELINE}/{job.job_id}",
            "revision": 1,
            "supersedes": None,
            "created_at": zulu(now),
            "requester": "My PA prep controller",
            "purpose": "Preparation for one Meeting",
            "priority": "normal",
            "binding": {
                "kind": "meeting_prep",
                "occurrence_id": job.meeting_id,
                "occurrence_version": str(entry["version"]),
                "schedule_revision": str(job.schedule_revision),
                "series_id": subject.series_id,
                "project_id": subject.project_id,
                "start_at": zulu(job.start_at),
                "end_at": _moment(entry["end_at"]),
                "zone": entry["timezone_name"],
                "roster_receipt": roster,
                "job_id": job.job_id,
                "phase": job.phase.value,
                "eligibility": "eligible",
                "eligibility_reason": "enrolled series, admitted by the dispatcher",
                "prior_prep": None if prior is None else _prior(prior, pin),
                "native_deadline_at": zulu(job.native_deadline),
                "device_target_at": zulu(job.device_deadline),
                "roster_receipt_id": f"{job.job_id}/{run.attempt}",
                "roster_observed_at": zulu(run.updated_at),
                "exclusions_checked": ["the dispatcher's own rules at the claim"],
                "capacity_plan_pin": pin(repr(budget), "prep-dispatch-policy"),
                "budget_basis": "provisional",
                "native_commit_reserve_seconds": None,
                "downstream_reserve_seconds": None,
            },
            "scope": [
                {
                    "scope_id": SCOPE,
                    "kind": "project" if subject.project_id else "meeting",
                    "subject_id": subject.project_id or subject.meeting_id,
                    "relationship": "what My PA put on the reading list of this Meeting",
                    "allowed_source_families": list(listed.lanes),
                    "exclusions": [],
                    "access_policy_ref": listing,
                }
            ],
            "authority_pins": [listing],
            "source_boundary": "my_pa_authorized_only",
            "deadlines": {
                "release_at": zulu(now),
                "cutoff_at": zulu(now),
                "initial_receipt_target_at": at(0.25),
                "followup_request_target_at": at(0.35),
                "lane_final_due_at": at(0.6),
                "synthesis_due_at": at(0.8),
                "producer_due_at": at(1),
                "hard_stop_at": zulu(job.start_at - self.policy.claim_cutoff),
            },
            "topics": self._topics(listed),
            "producer_id": "my-pa-prep-worker",
            "return_route_id": "research-exchange",
        }

    def _topics(self, listed: Listed) -> list[dict[str, Any]]:
        invitation = listed.of("MEETINGS")[0]
        places = passages(invitation)
        spots, lines = list(places), list(places.values())
        # The first line is the title of the Meeting.
        wanted = [
            (text, "explicit", "the invitation names it", "authoritative",
             [{"system": "my_pa", "record_id": invitation.ref.source_id,
               "version": invitation.version, "sha256": digest(lines[n]), "locator": spots[n]}])
            for n, text in agenda(lines, self.reading.limits.agenda)
            if n
        ]  # fmt: skip
        if len(listed.of("MEETINGS")) > 1 or "PROJECT_CONTROLS" in listed.lanes:
            wanted.append((OPEN_POINTS, "series", "there are records of before", "supported", []))
        wanted.append((ANYTHING, "standing", "asked for every Meeting", "supported", []))
        return [
            {
                "topic_id": f"T{n}",
                "topic_key": None,
                "title": title,
                "origin": {"kind": kind, "basis": basis, "refs": refs, "confidence": confidence},
                "scope_keys": [SCOPE],
                "decision_question": question_of(title),
                "priority": "normal",
                "required": True,
                "lead_lane": "MEETINGS",
                "assignments": [_assignment(lane) for lane in listed.lanes],
                "dependencies": [],
                "exclusions": [],
                "output_requirements": [
                    "each claim is one or more whole sentences of a source, word for word; where a "
                    f"passage has a {POINT}, all that stands before it is part of the claim. When "
                    "in doubt take the whole passage. A claim that My PA does not find so in its "
                    "source is shown as not confirmed",
                    "no claim names an id, or says it, they, this or the like for its subject; no "
                    "words of your own have an id, a path, a citation or a word on "
                    "what My PA confirmed, and what was overdue or counted is left to the items",
                    "the synthesizer reads each CHECK_<ROLE>.json that is there: `marked` are all "
                    "claims that will be shown as not confirmed, each with its `passages`, and a "
                    "quotable one can be the `quote` of the brief in place of the claim; "
                    "`refused` are claims that a brief must not use",
                    "in the coded layout no part of `key_topics` has a date or a page number: "
                    "take a conclusion without one there, and leave the claim with the date in "
                    "its section. Else My PA lays the brief out without key topics",
                    "each implication and decision_context is a conclusion in your own words that "
                    f"rests on the claims beside it, or exactly: {NOT_ASSESSED}",
                ],
            }
            for n, (title, kind, basis, confidence, refs) in enumerate(wanted, 1)
        ]


def _moment(said: str | None) -> str | None:
    return None if said is None else zulu(datetime.fromisoformat(said))


def _assignment(lane: str) -> dict[str, Any]:
    return {
        "lane": lane,
        "requirement": "required",
        "reason": "the whole reading list is read",
        "source_scope_ids": [SCOPE],
        "questions": [
            "What is the current state, and which source and version says so?",
            "What changed, when, and what contradicts it?",
            "Who has to do or decide what, by when, and on what basis?",
        ],
        "closure_criteria": ["every source in the reading file is read", "what is missing is said"],
        "search_window_start": None,
        "history_rule": ALL_DATES,
        "required_source_designations": [],
    }


def _prior(prior: PriorPrep, pin: Callable[[object, str], dict[str, Any]]) -> dict[str, Any]:
    assert prior.source_cutoff_at is not None  # noqa: S101 - a first prep that was written has one
    return {
        "occurrence_id": prior.occurrence_id,
        "prep_run_id": prior.prep_run_id,
        "prep_version": str(prior.prep_version),
        "body_sha256": prior.body_sha256,
        "source_cutoff_at": zulu(prior.source_cutoff_at),
        "receipt_sha256": prior.receipt_sha256,
        "primary_edition_id": prior.primary_edition_id,
        # The coverage receipt of the first prep names its synthesis; My PA keeps no other pin.
        "synthesis_pin": pin(prior.receipt_sha256, f"{prior.prep_run_id}/coverage"),
        "receipt_id": f"coverage-{prior.prep_run_id}",
    }
