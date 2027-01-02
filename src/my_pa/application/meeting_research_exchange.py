"""MPI-DDEP 08: a Meeting's research through the exchange: out from a prep worker, and back to it.

**Out.** A prep worker that has come to `researching` holds a frozen request. From its cutoff on,
`ask_open` gives it to the exchange, once for each attempt of the job. `REQUEST.json` holds the
request itself and what a researcher would otherwise have to work out: the `link` that each
record repeats, the roles, and an `attempt_id` for every role and attempt.

**Back.** `deliver` puts the files together as the one return that the worker reads. Its read
receipts are not taken from the researchers. They are made from what My PA's own reader stored
when it opened the sources again, so without that reader nothing is ever handed in.

Nothing is judged here. The hand-over admits a return or refuses it, with every reason.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol

from my_pa.application.claim_check import check_report
from my_pa.application.joint_research import (
    LANES,
    MEETING_PIPELINE,
    Plan,
    PlanError,
    moment,
    stored,
)
from my_pa.application.prep_dispatch import CommitOutcome
from my_pa.application.prep_handover import Research
from my_pa.application.prep_service import ResearchQueue, WorkerRuns, research_of
from my_pa.application.real_research import INVENTED, Gate
from my_pa.application.research_codec import return_bytes
from my_pa.application.research_exchange import ResearchExchange, Returned
from my_pa.application.research_receipts import READ
from my_pa.application.research_request import exchange_name
from my_pa.application.research_stores import EvidenceNotReadError
from my_pa.application.source_reader import SourceReader, Worker
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage
from my_pa.domain.meeting.research_exchange import ATTEMPTS, Asked, Role
from my_pa.domain.meeting.research_record import Kept

__all__ = ["BRIEF_SCHEMA", "REQUEST_SCHEMA", "MeetingResearch", "Returns"]

REQUEST_SCHEMA: Final = "research-exchange-request-v1"
_NOT_USABLE: Final = "return_not_usable"
BRIEF_SCHEMA: Final = "research-exchange-brief-v1"
RESULT_SCHEMA: Final = "research-exchange-result-v1"
_ACCEPTED: Final = frozenset(
    {CommitOutcome.VERIFIED.value, CommitOutcome.NO_CHANGE.value,
     CommitOutcome.REVIEWED_UNCHANGED.value}
)  # fmt: skip
_SAME: Final = (
    "request_id", "attempt_id", "topic_id", "lane", "scope_id", "reader", "read_from",
    "all_dates", "read_end", "started_at", "finished_at", "terminal",
)  # fmt: skip


class Returns(Protocol):
    def hand_in(self, job_id: str, attempt: int, body: bytes) -> bool:
        """`False`: something was handed in for this attempt before, and it stands."""
        ...


@dataclass(frozen=True, slots=True)
class MeetingResearch:
    workers: Sequence[str]
    runs: WorkerRuns
    returns: Returns
    #: What the reader stored of a request, with who wrote it and when.
    kept_reads: Callable[[str], Sequence[Kept]]
    #: My PA's own reader. `None`: another process reads, and its records are waited for.
    reader: SourceReader | None = None
    #: What was handed in, and what the reader has finished. Only a `reader` needs it.
    queue: ResearchQueue | None = None
    gate: Gate = INVENTED

    def ask_open(self, exchange: ResearchExchange, now: datetime) -> int:
        """How many requests were given out now."""
        asked = (request_of(run, now, self.gate) for run in self._waiting())
        return sum(exchange.ask(one) for one in asked if one is not None)

    def wanted(self, asked: Asked) -> bool:
        return any(
            (run.job_id, run.attempt) == (asked.job_id, asked.job_attempt)
            for run in self._waiting()
        )

    def deliver(self, returned: Returned) -> str | None:
        """`None`: the reader has not opened every source yet."""
        try:
            request = json.loads(returned.asked.body)["request"]
            reports = [_record(body) for body in returned.lanes.values()]
            if not reports:
                return "no_lane"
            if any(report["phase"] != "final" for report in reports):
                return "malformed"
            synthesis, brief = _record(returned.synthesis), _record(returned.brief)
            if any(
                (report["kind"], report["lane"]) != ("lane_report", role.value)
                for role, report in zip(returned.lanes, reports, strict=True)
            ):
                return "lane_of_another_role"
            if synthesis["kind"] != "synthesis" or brief["schema"] != BRIEF_SCHEMA:
                return "not_a_synthesis"
            document, aside = brief["document"], brief["set_aside"]
            attempts = {report["lane"]: report["attempt_id"] for report in reports}
            plan = Plan.freeze(request, self.gate)
        except (KeyError, TypeError, ValueError, AttributeError):
            return "malformed"
        reads = _reads(plan, attempts, self.kept_reads(request["request_id"]))
        try:
            looked = (
                reads is None
                and self.reader is not None
                and self._look(returned, plan, reports, document, synthesis)
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return "malformed"  # such as a source without its place: waiting makes it no better
        if looked:
            reads = _reads(plan, attempts, self.kept_reads(request["request_id"]))
        if reads is None:
            return None
        try:
            body = return_bytes(
                Research(
                    plan,
                    reports,
                    synthesis,
                    reads,
                    None if document is None else stored(document),
                    None,
                    aside,
                )
            )
        except (TypeError, ValueError, AttributeError):
            return "malformed"
        asked = returned.asked
        assert asked.job_id is not None and asked.job_attempt is not None  # noqa: S101 - `request_of`
        # `False` after a crash between this and the closing: the first one stands.
        self.returns.hand_in(asked.job_id, asked.job_attempt, body)
        return "handed_in"

    def _look(
        self,
        returned: Returned,
        plan: Plan,
        reports: Sequence[Mapping[str, Any]],
        document: Mapping[str, Any] | None,
        synthesis: Mapping[str, Any],
    ) -> bool:
        """The sources as they are now. The list is the one that the worker's run has frozen."""
        assert self.reader is not None  # noqa: S101 - `deliver`
        for run in self._waiting():
            if (run.job_id, run.attempt) != (returned.asked.job_id, returned.asked.job_attempt):
                continue
            kept = json.loads(run.request or "{}")
            said = {lane: text for lane, _, text in kept["descriptors"]}
            self.reader.look(plan, kept["reading"], said, reports, document, synthesis)
            return True
        return False

    def check(self, asked: Asked, role: Role, report: bytes, reading: bytes) -> bytes:
        """`CHECK_<ROLE>.json`, with the open items if they can be read now."""
        items = None
        if self.reader is not None:
            with suppress(Exception):
                items = self.reader.items(Plan.freeze(json.loads(asked.body)["request"], self.gate))
        return check_report(role, report, reading, items)

    def judged(self, asked: Asked) -> bytes | None:
        """What the hand-over made of this answer: closed words and ids, and no text."""
        runs = self.runs.of_job(asked.job_id) if asked.job_id else ()
        for run in runs:
            if run.attempt == asked.job_attempt and run.outcome is not None:
                # `settled:`: the process died after the write, and the next one saw how it ended.
                well = run.outcome.removeprefix("settled:") in _ACCEPTED
                return stored(
                    {
                        "schema": RESULT_SCHEMA,
                        "request_id": asked.request_id,
                        "result": "accepted" if well else "refused",
                        "outcome": run.outcome,
                        "reasons": list(run.reasons),
                    }
                )
        return None

    def finish(self, workers: Sequence[Worker], ended: Callable[[str], str | None]) -> int:
        """What was handed in and is not read to the end yet: the finished brief of each.

        `ended`: how the exchange closed a request. A run whose request came to another end than
        `handed_in` ends too, and says so. Its job is then asked for once more while there is
        time, and a third attempt ends before it is asked."""
        done = 0
        for worker in workers:
            run = self.runs.open_run(worker.name)
            try:
                plan = None if run is None else research_of(run, self.gate)
            except PlanError:
                worker.give_up("research_not_approved")
                continue
            if run is not None and self._asked_twice(run):
                worker.give_up("research_asked_twice")
                continue
            if run is None or plan is None:
                continue
            outcome = ended(exchange_name(plan.request["request_id"], run.attempt))
            if outcome not in (None, "handed_in"):
                worker.give_up(f"research_{outcome}")
                continue
            if self.reader is None or self.queue is None:
                continue
            assert run.job_id is not None and run.attempt is not None  # noqa: S101 - `research_of`
            body = self.queue.handed_in(run.job_id, run.attempt)
            if body is None or self.queue.finished(
                plan.request["request_id"], run.job_id, run.attempt
            ):
                continue
            try:
                self.reader.finish(plan, hashlib.sha256(body).hexdigest(), worker)
            except (KeyError, TypeError, ValueError, AttributeError, EvidenceNotReadError):
                # Of this one answer nothing can be made. The others go on.
                worker.give_up(_NOT_USABLE)
            done += 1
        return done

    def _asked_twice(self, run: WorkerRun) -> bool:
        if run.stage is not WorkerStage.WANTING_REQUEST or run.job_id is None:
            return False
        before = [one.outcome or "" for one in self.runs.of_job(run.job_id) if one != run]
        return sum(one.startswith("research_") or one == _NOT_USABLE for one in before) > 1

    def _waiting(self) -> list[WorkerRun]:
        found = [self.runs.open_run(name) for name in self.workers]
        return [run for run in found if run is not None and self._may_go_on(run)]

    def _may_go_on(self, run: WorkerRun) -> bool:
        """Not after the approval has ended: then nobody is asked or woken, and
        the exchange closes what was asked (`wanted`)."""
        try:
            return research_of(run, self.gate) is not None
        except PlanError:
            return False


def request_of(run: WorkerRun, now: datetime, gate: Gate = INVENTED) -> Asked | None:
    """`None`: not yet at its cutoff, or too late for a researcher."""
    plan = research_of(run, gate)
    assert plan is not None and run.job_id is not None  # noqa: S101 - `_waiting`
    request, times = plan.request, plan.request["deadlines"]
    lanes_due, synthesis_due = moment(times["lane_final_due_at"]), moment(times["synthesis_due_at"])
    if not plan.cutoff <= now < lanes_due < synthesis_due:
        return None
    asked = {cell.lane for cell in plan.cells()}
    roles = tuple(Role(lane) for lane in LANES if lane in asked)
    name = exchange_name(request["request_id"], run.attempt)
    text = stored(request)
    pin = {"workspace_id": "mcp", "path": f"{name}/REQUEST.json#request",
           "version": f"sha256:{plan.head}", "sha256": plan.head, "bytes": len(text)}  # fmt: skip
    body = {
        "schema": REQUEST_SCHEMA,
        "exchange_id": name,
        "roles": [role.value for role in roles],
        "lane_due_at": times["lane_final_due_at"],
        "synthesis_due_at": times["synthesis_due_at"],
        "attempt_ids": {
            role.value: [f"{name}:{role.value}:{n}" for n in range(1, ATTEMPTS + 1)]
            for role in roles
        },
        "link": {
            "request_id": request["request_id"],
            "pipeline_id": request["pipeline_id"],
            "pipeline_run_id": request["pipeline_run_id"],
            "request_revision": request["revision"],
            "request_pin": pin,
            "plan_pin": pin,
            "parent_attempt_id": f"{run.job_id}#{run.attempt}",
        },
        # What each role has to read, by the digest of the file (`research_request`).
        "reading": json.loads(run.request or "{}").get("files", {}),
        "request": request,
    }
    return Asked(
        name,
        MEETING_PIPELINE,
        roles,
        stored(body),
        now,
        lanes_due,
        synthesis_due,
        run.job_id,
        run.attempt,
    )


def _record(body: bytes) -> dict[str, Any]:
    found = json.loads(body)
    if not isinstance(found, dict):
        raise ValueError("no record")
    return found


def _reads(
    plan: Plan, attempts: Mapping[str, str], kept: Sequence[Kept]
) -> list[dict[str, Any]] | None:
    """A read receipt for every cell of the lanes that came, from the reader's last capture."""
    last: dict[tuple[str, str, str], dict[str, Any]] = {}
    for one in kept:
        body = json.loads(one.body)
        if body["attempt_id"] != attempts.get(body["lane"]):
            continue  # of an attempt that did not hand in
        last[(body["topic_id"], body["lane"], body["scope_id"])] = {
            "schema": READ,
            "simulation": plan.request["synthetic"],
            **{name: body[name] for name in _SAME},
            "basis": "observed",
            "trace_sha256": one.sha256,
            "sources": [
                {name: row[name] for name in ("source_id", "version", "sha256")}
                for row in body["sources"]
                if moment(row["available_at"]) < plan.cutoff
            ],
        }
    wanted = sorted(cell for cell in plan.cells() if cell.lane in attempts)
    return [last[cell] for cell in wanted] if set(wanted) <= last.keys() else None
