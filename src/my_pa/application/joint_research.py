"""MPI-DDEP 07: one research request, answered by lanes, checked before a producer may use it.

This is the checking half of the common research contract SRR-V1 (request, extension, lane
report, synthesis). The shape of each record is checked by its JSON Schema first; here
is what the schema cannot say. It knows two pipelines, a Meeting's prep and the daily
briefing, and lets neither answer for the other.

**What was asked is frozen first.** `Plan` holds the request, its additive extensions and
the cells (topic, lane, scope) that follow from them. An extension adds topics and changes
nothing; anything else needs a new revision of the request.

**What was read is observed by somebody else.** `Evidence` is made by a reader that opened the
sources itself. A lane report is compared with it: a source that was not found there, another
digest, a place that does not exist, a source left out, or a wrong count is refused. A worker
can so not make its own proof. It can still draw a wrong conclusion from a real passage: that
is for the grader, and `numbers_to_review` only points at it.

**The cutoff is exclusive.** A source counts only when it was available before it. The older
handoff check is inclusive; this one runs first, so the stricter rule holds for both.

**From when, too.** Each assignment says from when its lane is read, or in the exact words of
`ALL_DATES` that no limit applies; only a Meeting may ask that. The report has to say the same,
and the reader has to have read that window to its end. A start that is missing, another one,
or one that the reader did not cover holds the cell. No start is ever filled in afterwards:
`coverage_rows` tells the assigned, the stated and the read window apart, row by row.

**A lane is not a slot.** `ChildSlots` counts the workers that a parent has started, apart from
the parent's own claim, and starts none before the release, without a live parent, or twice.

Nothing here writes, fetches or grants anything. `real_research.Gate` says which mark a request
must carry, and all that belongs to it carries the same; without a gate only `synthetic: true`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Final, NamedTuple
from zoneinfo import ZoneInfo

from my_pa.application.prep_handoff import canonical
from my_pa.application.real_research import INVENTED, MEETING_PIPELINE, Gate
from my_pa.application.research_receipts import (
    authorization_faults,
    coverage_faults,
    instant,
)
from my_pa.domain.meeting.prep_sources import SourceReceipt

__all__ = [
    "ALL_DATES",
    "DAILY_PIPELINE",
    "LANES",
    "LATE",
    "MEETING_PIPELINE",
    "PULSE_KEYS",
    "STANDING_KEYS",
    "Cell",
    "ChildSlots",
    "Enumeration",
    "Evidence",
    "HistoricalCheck",
    "Plan",
    "PlanError",
    "ResearchReceipts",
    "SourceReceipt",
    "Verdict",
    "Window",
    "cell_terms",
    "check_historical",
    "check_research",
    "coverage_rows",
    "digest",
    "moment",
    "not_admitted",
    "numbers_to_review",
    "receipt_faults",
    "same_but_for_form",
    "stored",
    "subject_of",
]

LANES: Final = (
    "DOCUMENTS", "CORRESPONDENCE", "MEETINGS", "PROJECT_CONTROLS", "KNOWLEDGE_CAPTURE",
    "ENTITY_RELATIONSHIP",
)  # fmt: skip
DAILY_PIPELINE: Final = "SCI-EB"
_BINDINGS: Final = {MEETING_PIPELINE: "meeting_prep", DAILY_PIPELINE: "daily_briefing"}
PULSE_KEYS: Final = frozenset({
    "TBRR.rfi_outstanding", "TBRR.coord_open", "TBRR.coord_unknown", "TBRR.observation_records",
    "TBRG.ce_open_pending_lines", "TBRG.ce_open_pending_cost", "TBRG.ce_open_pending_revenue",
    "TBRG.prime_approved", "TBRG.prime_pending", "TBRG.commitment_approved",
    "TBRG.commitment_pending", "TBRG.labor_hours", "TBRG.worker_entries",
})  # fmt: skip
STANDING_KEYS: Final = frozenset(
    f"EB.STANDING.{name}"
    for name in (
        "DEVELOPMENTS", "RECONCILE", "CORRESPONDENCE", "MEETING_OUTCOMES", "DOCUMENT_CHANGE",
        "SCHEDULE_CONSTRAINT", "PULSE", "CAPTURE", "ENTITY",
    )
)  # fmt: skip
#: The daily contract's own times, New York, on the operating date.
_DAILY_TIMES: Final = {
    "release_at": time(2, 45), "cutoff_at": time(2, 45), "initial_receipt_target_at": time(3, 0),
    "followup_request_target_at": time(3, 10), "lane_final_due_at": time(3, 25),
    "synthesis_due_at": time(3, 35), "producer_due_at": time(4, 0), "hard_stop_at": time(4, 15),
}  # fmt: skip
_ORDER: Final = (
    "initial_receipt_target_at", "followup_request_target_at", "lane_final_due_at",
    "synthesis_due_at", "producer_due_at", "hard_stop_at",
)  # fmt: skip
#: The one history rule that asks for no start. Its reason stands in the frozen request.
ALL_DATES: Final = "all dates; no limit back in time"
#: What needs a source. The other classes are labelled as what they are.
_SOURCED: Final = frozenset({"confirmed_primary", "reported", "derived"})
_KINDS: Final = {
    ("meeting_prep", "initial"): frozenset({"initial"}),
    ("meeting_prep", "refresh"): frozenset({"material_delta", "verified_no_change"}),
    ("daily_briefing", None): frozenset({"daily"}),
}


class PlanError(ValueError):
    """The request or an extension breaks the contract. Every reason found."""

    def __init__(self, reasons: Iterable[str]) -> None:
        self.reasons = tuple(dict.fromkeys(reasons))
        super().__init__(", ".join(self.reasons))


class Cell(NamedTuple):
    topic_id: str
    lane: str
    scope_id: str


class Window(NamedTuple):
    """From when, and until just before when. `start is None`: over all dates."""

    start: datetime | None
    end: datetime

    def covers(self, other: Window) -> bool:
        late = self.start is not None and (other.start is None or self.start > other.start)
        return not late and self.end >= other.end


def stored(record: object) -> bytes:
    """The bytes of a record as every pin counts them: canonical JSON and one line end."""
    return canonical(record) + b"\n"


def digest(record: object) -> str:
    return hashlib.sha256(stored(record)).hexdigest()


def moment(value: object) -> datetime:
    """In UTC. The one rule for a moment is the shared one."""
    return instant(value)


# ------------------------------------------------------------------- what was asked


def _topic_faults(
    topics: Sequence[Mapping[str, Any]], scopes: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    reasons = []
    ids = [topic["topic_id"] for topic in topics]
    reasons += [f"topic_twice:{name}" for name, n in Counter(ids).items() if n > 1]
    for topic in topics:
        name = topic["topic_id"]
        lanes = [a["lane"] for a in topic["assignments"]]
        required = {a["lane"] for a in topic["assignments"] if a["requirement"] == "required"}
        if len(lanes) != len(set(lanes)):
            reasons.append(f"lane_twice:{name}")
        if topic["lead_lane"] not in lanes or (
            topic["required"] and topic["lead_lane"] not in required
        ):
            reasons.append(f"no_lead_lane:{name}")
        if set(topic["scope_keys"]) - scopes.keys():
            reasons.append(f"unknown_scope:{name}")
        for asked in topic["assignments"]:
            for scope in asked["source_scope_ids"]:
                if scope not in scopes or scope not in topic["scope_keys"]:
                    reasons.append(f"unknown_scope:{name}")
                elif asked["lane"] not in scopes[scope]["allowed_source_families"]:
                    reasons.append(f"lane_not_allowed:{name}:{asked['lane']}:{scope}")
    # No topic waits for itself, directly or through others.
    waits = {topic["topic_id"]: set(topic["dependencies"]) for topic in topics}
    if any(needs - waits.keys() for needs in waits.values()):
        reasons.append("unknown_dependency")
    while free := [name for name, needs in waits.items() if not needs & waits.keys()]:
        for name in free:
            del waits[name]
    if waits:
        reasons.append("circular_dependency")
    return reasons


def _request_faults(request: Mapping[str, Any], gate: Gate) -> list[str]:
    if (request["schema"], request["kind"]) != ("shared-research-v1", "request"):
        return ["not_a_request"]
    reasons = []
    if why := gate.fault(request["synthetic"], request["pipeline_id"]):
        reasons.append(why)
    if (request["revision"] == 1) is not (request["supersedes"] is None):
        reasons.append("revision_without_its_predecessor")
    binding, times = request["binding"], request["deadlines"]
    if _BINDINGS.get(request["pipeline_id"]) != binding["kind"]:
        reasons.append("pipeline_of_another_kind")
    scopes = {scope["scope_id"]: scope for scope in request["scope"]}
    if len(scopes) != len(request["scope"]):
        reasons.append("scope_twice")
    reasons += _topic_faults(request["topics"], scopes)
    at = {name: moment(value) for name, value in times.items()}
    if at["release_at"] > at["cutoff_at"]:
        reasons.append("released_after_the_cutoff")
    steps = [at[name] for name in _ORDER]
    if steps != sorted(steps) or at["lane_final_due_at"] < at["cutoff_at"]:
        reasons.append("deadlines_out_of_order")
    if binding["kind"] == "meeting_prep":
        reasons += _meeting_faults(binding, at)
    elif binding["kind"] == "daily_briefing":
        reasons += _daily_faults(request, binding, at)
    return reasons


def _meeting_faults(binding: Mapping[str, Any], at: Mapping[str, datetime]) -> list[str]:
    reasons = []
    if binding["eligibility"] != "eligible":
        reasons.append("not_eligible")
    if at["producer_due_at"] > moment(binding["native_deadline_at"]):
        reasons.append("composed_after_the_native_deadline")
    if at["hard_stop_at"] > moment(binding["start_at"]):
        reasons.append("stops_after_the_start")
    if moment(binding["roster_observed_at"]) > at["cutoff_at"]:
        reasons.append("roster_after_the_cutoff")
    prior = binding["prior_prep"]
    if (binding["phase"] == "refresh") is not (prior is not None):
        reasons.append("phase_and_prior_disagree")
    if prior is not None:
        if prior["occurrence_id"] != binding["occurrence_id"]:
            reasons.append("prior_of_another_occurrence")
        if moment(prior["source_cutoff_at"]) >= at["cutoff_at"]:
            reasons.append("cutoff_not_after_the_prior")
    return reasons


def _daily_faults(
    request: Mapping[str, Any], binding: Mapping[str, Any], at: Mapping[str, datetime]
) -> list[str]:
    reasons = []
    day, zone = date.fromisoformat(binding["operating_date"]), ZoneInfo(binding["timezone"])
    wrong = [n for n, t in _DAILY_TIMES.items() if at[n] != datetime.combine(day, t, zone)]
    if wrong:
        reasons.append("daily_times_changed")
    if set(binding["baseline_metric_keys"]) != PULSE_KEYS:
        reasons.append("metric_keys_changed")
    if STANDING_KEYS - {topic["topic_key"] for topic in request["topics"]}:
        reasons.append("standing_topic_missing")
    lanes = {
        asked["lane"]
        for topic in request["topics"]
        for asked in topic["assignments"]
        if asked["requirement"] == "required"
    }
    if lanes != set(LANES):
        reasons.append("daily_lane_missing")
    return reasons


@dataclass(frozen=True, slots=True)
class Plan:
    """The request and its extensions as they were frozen. Made only by `freeze` and `extend`."""

    request: Mapping[str, Any]
    extensions: tuple[Mapping[str, Any], ...] = ()

    @classmethod
    def freeze(cls, request: Mapping[str, Any], gate: Gate = INVENTED) -> Plan:
        try:
            reasons = _request_faults(request, gate)
        except (KeyError, TypeError, ValueError, AttributeError):
            reasons = ["malformed"]
        if reasons:
            raise PlanError(reasons)
        copy: Mapping[str, Any] = json.loads(canonical(request))  # nobody else holds this one
        return cls(copy)

    def marks(self, record: Mapping[str, Any]) -> bool:
        """Whether a record says the same of itself as the request: invented, or real."""
        mine: bool = self.request["synthetic"]
        return record["synthetic"] is mine

    def extend(self, extension: Mapping[str, Any]) -> Plan:
        """The same plan with topics added. Whatever would change a topic is refused."""
        reasons = []
        try:
            link = extension["link"]
            if extension["kind"] != "extension" or not self.marks(extension):
                reasons.append("not_an_extension")
            reasons += self.link_faults(link, self.head)
            if extension["previous_plan_pin"]["sha256"] != self.head:
                reasons.append("extension_of_another_plan")
            if extension["sequence"] != len(self.extensions) + 1:
                reasons.append("extension_out_of_order")
            reasons += _topic_faults([*self.topics, *extension["added_topics"]], self.scopes)
        except (KeyError, TypeError, ValueError, AttributeError):
            reasons = ["malformed"]
        if reasons:
            raise PlanError(reasons)
        return Plan(self.request, (*self.extensions, json.loads(canonical(extension))))

    @property
    def chain(self) -> tuple[str, ...]:
        """The digest of each state of the plan, the newest last."""
        return (digest(self.request), *(digest(extension) for extension in self.extensions))

    @property
    def head(self) -> str:
        return self.chain[-1]

    @property
    def topics(self) -> list[Mapping[str, Any]]:
        return [
            *self.request["topics"],
            *(topic for extension in self.extensions for topic in extension["added_topics"]),
        ]

    @property
    def scopes(self) -> dict[str, Mapping[str, Any]]:
        return {scope["scope_id"]: scope for scope in self.request["scope"]}

    @property
    def cutoff(self) -> datetime:
        return moment(self.request["deadlines"]["cutoff_at"])

    def cells(self, lane: str | None = None, *, required: bool = False) -> frozenset[Cell]:
        return frozenset(
            Cell(topic["topic_id"], asked["lane"], scope)
            for topic in self.topics
            for asked in topic["assignments"]
            for scope in asked["source_scope_ids"]
            if (lane is None or asked["lane"] == lane)
            and (not required or asked["requirement"] == "required")
        )

    def window(self, cell: Cell) -> Window | None:
        """The window that was asked for before anybody read; `None`: none that is valid."""
        for topic in self.topics:
            for asked in topic["assignments"]:
                if topic["topic_id"] != cell.topic_id or asked["lane"] != cell.lane:
                    continue
                start = asked["search_window_start"]
                if start is not None:
                    window = Window(moment(start), self.cutoff)
                    return window if moment(start) < self.cutoff else None
                whole = self.request["pipeline_id"] == MEETING_PIPELINE
                if whole and asked["history_rule"] == ALL_DATES:
                    return Window(None, self.cutoff)
                return None
        return None

    def link_faults(self, link: Mapping[str, Any], *plans: str) -> list[str]:
        """Whether a record answers this request at one of these states of the plan."""
        request = self.request
        said = [link[k] for k in ("request_id", "pipeline_id", "pipeline_run_id")]
        reasons = []
        if said != [request[k] for k in ("request_id", "pipeline_id", "pipeline_run_id")]:
            reasons.append("another_request")
        if link["request_revision"] != request["revision"]:
            reasons.append("another_revision")
        if link["request_pin"]["sha256"] != self.chain[0]:
            reasons.append("another_request_text")
        if link["plan_pin"]["sha256"] not in plans:
            reasons.append("another_plan")
        return reasons


# ------------------------------------------------------------------- what was read


@dataclass(frozen=True, slots=True)
class Enumeration:
    """What one lane holds in one scope: found by the reader, to the end or not."""

    lane: str
    scope_id: str
    descriptor: str
    sources: tuple[str, ...]
    terminal: bool
    #: Sources that should be there and could not be opened, by name.
    unavailable: tuple[str, ...]
    observed_at: datetime
    #: The dates over which the reader itself went through it; `None`: it cannot tell.
    window: Window | None = None


@dataclass(frozen=True, slots=True)
class Evidence:
    """All that the reader found for one request, bound to that request."""

    request_sha256: str
    receipts: tuple[SourceReceipt, ...]
    enumerations: tuple[Enumeration, ...]

    def __post_init__(self) -> None:
        keys = [(r.lane, r.scope_id, r.key) for r in self.receipts]
        places = [(e.lane, e.scope_id) for e in self.enumerations]
        if len(keys) != len(set(keys)) or len(places) != len(set(places)):
            raise ValueError("each source and each lane of a scope is found once")

    def of(self, lane: str, scope_id: str) -> tuple[SourceReceipt, ...]:
        return tuple(r for r in self.receipts if (r.lane, r.scope_id) == (lane, scope_id))

    def before(self, cutoff: datetime, lane: str, scope_id: str) -> tuple[SourceReceipt, ...]:
        """What counts: there before the cutoff, and not at it."""
        return tuple(r for r in self.of(lane, scope_id) if r.available_at < cutoff)

    def listing(self, lane: str, scope_id: str) -> Enumeration | None:
        for found in self.enumerations:
            if (found.lane, found.scope_id) == (lane, scope_id):
                return found
        return None


_EMPHASIS: Final = re.compile(r"[*_`~]+|^\s*#+\s+", re.MULTILINE)
_TYPOGRAPHY: Final = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
     "\u00a0": " "}
)  # fmt: skip


def same_but_for_form(text: str) -> str:
    """The words, numbers and punctuation in their order, without how they are set.

    Two versions with one answer differ in form only. A date written in another way is
    another answer: whether it means the same is a judgement, not a comparison.
    """
    bare = _EMPHASIS.sub("", text.translate(_TYPOGRAPHY)).casefold()
    return hashlib.sha256(" ".join(bare.split()).encode()).hexdigest()


# ------------------------------------------------------------- whether they agree


#: A result that is only late may still be used on its own day; `to_daily` decides on it.
LATE: Final = ("late:", "synthesis_late")


class Verdict(tuple[str, ...]):
    """Every reason against a result, and what was judged.

    `subject` names the plan, the reports and the synthesis that were compared. `proof` is set
    only by `research_admission`, when the receipts were opened and nothing but its lateness
    speaks against the result. Without it nothing is handed over as finished, also when there
    is no reason.
    """

    subject: str
    proof: str | None

    def __new__(cls, reasons: Iterable[str], subject: str, proof: str | None = None) -> Verdict:
        made = super().__new__(cls, tuple(dict.fromkeys(reasons)))
        made.subject = subject
        made.proof = proof if all(why.startswith(LATE) for why in made) else None
        return made

    def and_also(self, *reasons: str) -> Verdict:
        """The same judgement with more against it."""
        return Verdict((*reasons, *self), self.subject, self.proof)


class HistoricalCheck(tuple[str, ...]):
    """What a run of before `research-receipts-v1` left open. It never admits anything."""


def subject_of(
    plan: Plan, reports: Sequence[Mapping[str, Any]], synthesis: Mapping[str, Any]
) -> str:
    return digest([plan.head, [digest(report) for report in reports], digest(synthesis)])


def not_admitted(
    checked: object,
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
) -> str | None:
    """Why this judgement lets nothing through, when it names no reason itself."""
    if not isinstance(checked, Verdict) or checked.proof is None:
        return "not_admitted_by_its_receipts"
    if checked.subject != subject_of(plan, reports, synthesis):
        return "admitted_for_other_records"
    return None


def check_research(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    evidence: Evidence,
    *,
    parent_attempt_id: str | None,
    used_attempts: Collection[str],
    now: datetime,
    receipts: ResearchReceipts | None = None,
) -> Verdict:
    """Every reason why this result may not go to a producer as a finished one.

    `receipts`: what the controller and the reader recorded (`research-receipts-v1`). Without
    them there is no finished result. Here the records are only compared with each other, so
    the answer has no `proof`: `research_admission.admit_research` opens what they point at.

    `used_attempts` are the child attempts whose reports were taken before: a report counts
    once. The result may be fine as a *held* one all the same; that is the producer's bridge.
    """
    try:
        reasons = _reports(plan, reports, evidence, parent_attempt_id, used_attempts, now)
        reasons += _synthesis(plan, reports, synthesis, parent_attempt_id, now)
        reasons += _receipted(plan, reports, evidence, receipts)
        return Verdict(reasons, subject_of(plan, reports, synthesis))
    except (KeyError, TypeError, ValueError, AttributeError):
        return Verdict(("malformed",), "")


def check_historical(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    evidence: Evidence,
    *,
    parent_attempt_id: str | None,
    used_attempts: Collection[str],
    now: datetime,
) -> HistoricalCheck:
    """What was asked of the runs of before the receipts, for reading them again.

    Their verdicts stay as they were. The answer is of another kind than `Verdict`: also an
    empty one is no admission, and `to_handoff` and `to_daily` refuse it.
    """
    try:
        reasons = _reports(plan, reports, evidence, parent_attempt_id, used_attempts, now)
        reasons += _synthesis(plan, reports, synthesis, parent_attempt_id, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        return HistoricalCheck(("malformed",))
    return HistoricalCheck(dict.fromkeys(reasons))


@dataclass(frozen=True, slots=True)
class ResearchReceipts:
    """The records of `research-receipts-v1` for one request, none of them by its workers."""

    policy: Mapping[str, Any] | None = None
    authorizations: tuple[Mapping[str, Any], ...] = ()
    reads: tuple[Mapping[str, Any], ...] = ()
    #: By every name under which a worker of this request is known.
    workers: frozenset[str] = frozenset()


def _named(rows: Iterable[Mapping[str, Any]], cell: Cell) -> list[Mapping[str, Any]]:
    return [r for r in rows if (r.get("topic_id"), r.get("lane"), r.get("scope_id")) == cell]


def cell_terms(
    plan: Plan, cell: Cell, report: Mapping[str, Any] | None, read: Mapping[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """What the frozen plan asks of one cell, in the words of the shared rule. The second part
    is what has to be authorized, and `None` for a cell that the request itself had."""
    window = plan.window(cell)
    asked = {
        "request_id": plan.request["request_id"],
        "attempt_id": None if report is None else report["attempt_id"],
        **cell._asdict(),
        "window_start": next(
            a["search_window_start"]
            for t in plan.topics
            if t["topic_id"] == cell.topic_id
            for a in t["assignments"]
            if a["lane"] == cell.lane
        ),
        "all_dates": window is not None and window.start is None,
        "cutoff_at": plan.request["deadlines"]["cutoff_at"],
    }
    before = {
        topic["topic_id"]: extension["previous_plan_pin"]["sha256"]
        for extension in plan.extensions
        for topic in extension["added_topics"]
    }
    if cell.topic_id not in before:
        return asked, None
    return asked, {
        **{name: value for name, value in asked.items() if name != "all_dates"},
        "request_revision": plan.request["revision"],
        "plan_sha256": before[cell.topic_id],
        "project_id": plan.scopes[cell.scope_id]["subject_id"],
        "source_ids": [] if read is None else [s["source_id"] for s in read["sources"]],
        "added_topics": len(before),
    }


def receipt_faults(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    evidence: Evidence,
    receipts: ResearchReceipts,
) -> dict[Cell, tuple[str, ...]]:
    """For each cell of the plan what its receipts leave unproven, by the shared rule."""
    final = {r["lane"]: r for r in reports if r["phase"] == "final"}
    workers = receipts.workers | {r["attempt_id"] for r in reports}
    sha = None if receipts.policy is None else digest(receipts.policy)
    answer = {}
    for cell in sorted(plan.cells()):
        reads, given = _named(receipts.reads, cell), _named(receipts.authorizations, cell)
        read = reads[0] if len(reads) == 1 else None
        report = final.get(cell.lane)
        asked, added = cell_terms(plan, cell, report, read)
        faults = list(coverage_faults(asked, _stated(report, cell), read, workers=workers))
        if read is not None and _keys(read["sources"]) != {
            (one.source_id, one.version, one.content_sha256)
            for one in evidence.before(plan.cutoff, cell.lane, cell.scope_id)
        }:
            faults.append("receipt_of_other_evidence")
        if added is not None:
            faults += authorization_faults(
                given[0] if len(given) == 1 else None,
                added,
                receipts.policy,
                policy_sha256=sha,
                workers=workers,
                first_read_at=None if read is None else read["started_at"],
            )
        answer[cell] = tuple(dict.fromkeys(faults))
    return answer


def _keys(rows: Iterable[Mapping[str, Any]]) -> set[tuple[str, str, str]]:
    return {(row["source_id"], row["version"], row["sha256"]) for row in rows}


def _stated(report: Mapping[str, Any] | None, cell: Cell) -> dict[str, Any] | None:
    """What the worker's own row says of this cell, with its sources as it cites them."""
    if report is None:
        return None
    sources = {s["source_ref_id"]: s for s in report["sources"]}
    for row in report["coverage"]:
        if (row["topic_id"], row["scope_id"]) == (cell.topic_id, cell.scope_id):
            return {
                "coverage_start_at": row["coverage_start_at"],
                "coverage_end_at": row["coverage_end_at"],
                "sources": [
                    {
                        "source_id": sources[ref]["record_id"],
                        "version": sources[ref]["version"],
                        "sha256": sources[ref]["content_sha256"],
                    }
                    for ref in row["source_ref_ids"]
                ],
            }
    return None


def _receipted(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    evidence: Evidence,
    receipts: ResearchReceipts | None,
) -> list[str]:
    if receipts is None:
        return ["no_receipts"]
    return [
        f"{why}:{cell.lane}:{cell.topic_id}:{cell.scope_id}"
        for cell, faults in receipt_faults(plan, reports, evidence, receipts).items()
        for why in faults
    ]


def _reports(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    evidence: Evidence,
    parent: str | None,
    used: Collection[str],
    now: datetime,
) -> list[str]:
    times = plan.request["deadlines"]
    release, due = moment(times["release_at"]), moment(times["lane_final_due_at"])
    reasons = []
    if evidence.request_sha256 != plan.chain[0]:
        reasons.append("evidence_of_another_request")
    final = [report for report in reports if report["phase"] == "final"]
    attempts = [report["attempt_id"] for report in reports]
    if len(attempts) != len(set(attempts)) or set(attempts) & set(used):
        reasons.append("attempt_used_before")
    given = Counter(report["lane"] for report in final)
    asked = {cell.lane for cell in plan.cells(required=True)}
    reasons += [f"lane_missing:{lane}" for lane in sorted(asked - given.keys())]
    reasons += [f"lane_twice:{lane}" for lane, n in sorted(given.items()) if n > 1]
    reasons += [f"lane_not_asked:{lane}" for lane in sorted(given.keys() - {
        cell.lane for cell in plan.cells()
    })]  # fmt: skip
    for report in final:
        lane = report["lane"]
        # A report of an earlier state of the plan stands while its own cells are the same.
        before = Plan(plan.request)
        states = [before]
        for extension in plan.extensions:
            states.append(Plan(plan.request, (*states[-1].extensions, extension)))
        good = [s.head for s in states if s.cells(lane) == plan.cells(lane)]
        reasons += [f"{why}:{lane}" for why in plan.link_faults(report["link"], *good)]
        if report["link"]["parent_attempt_id"] != parent:
            reasons.append(f"another_parent:{lane}")
        if not plan.marks(report):
            reasons.append(f"another_mark_than_the_request:{lane}")
        started, finished = moment(report["started_at"]), moment(report["finished_at"])
        if started < release:
            reasons.append(f"began_before_its_release:{lane}")
        if not started <= finished <= now:
            reasons.append(f"impossible_times:{lane}")
        if finished > due:
            reasons.append(f"late:{lane}")
        if moment(report["cutoff_at"]) != plan.cutoff:
            reasons.append(f"another_cutoff:{lane}")
        confirmed = report["cutoff_confirmed_at"]
        if confirmed is None or not plan.cutoff <= moment(confirmed) <= finished:
            reasons.append(f"cutoff_not_confirmed:{lane}")
        if report["disposition"] != "complete":
            reasons.append(f"lane_{report['disposition']}:{lane}")
        reasons += _sources(plan, report, evidence)
        reasons += _coverage(plan, report, evidence, finished)
        reasons += _claims(plan, report)
    for report in reports:
        if report["phase"] != "final":  # what a proposal rests on was found too
            reasons += _sources(plan, report, evidence)
    return reasons


def _sources(plan: Plan, report: Mapping[str, Any], evidence: Evidence) -> list[str]:
    lane, reasons = report["lane"], []
    ids = [source["source_ref_id"] for source in report["sources"]]
    if len(ids) != len(set(ids)):
        reasons.append(f"reference_twice:{lane}")
    allowed = {cell.scope_id for cell in plan.cells(lane)}
    for source in report["sources"]:
        name = f"{lane}:{source['record_id']}@{source['version']}"
        found = next(
            (
                r
                for r in evidence.of(lane, source["scope_id"])
                if (r.source_id, r.version) == (source["record_id"], source["version"])
            ),
            None,
        )
        if source["family"] != lane or source["scope_id"] not in allowed:
            reasons.append(f"source_outside_the_assignment:{name}")
        if found is None:
            reasons.append(f"source_not_found:{name}")
            continue
        effective = source["effective_at"]
        same = (
            (source["content_sha256"], found.content_sha256),
            (moment(source["available_at"]), found.available_at),
            (None if effective is None else moment(effective), found.effective_at),
            (source["origin_id"], found.origin_id),
            (source["origin_relation"], found.origin_relation),
        )
        if any(said != true for said, true in same):
            reasons.append(f"source_is_not_as_found:{name}")
        if source["locator"] not in dict(found.places):
            reasons.append(f"place_not_found:{name}")
        if found.available_at >= plan.cutoff:
            reasons.append(f"source_not_before_the_cutoff:{name}")
        if not found.available_at <= moment(source["observed_at"]) <= moment(report["finished_at"]):
            reasons.append(f"seen_at_an_impossible_time:{name}")
        if source["verification_class"] == "metadata_only":
            reasons.append(f"source_not_read:{name}")
    return reasons


def _coverage(
    plan: Plan, report: Mapping[str, Any], evidence: Evidence, finished: datetime
) -> list[str]:
    lane = report["lane"]
    rows = [(Cell(row["topic_id"], lane, row["scope_id"]), row) for row in report["coverage"]]
    cells = Counter(cell for cell, _ in rows)
    reasons = [f"cell_twice:{lane}"] if any(n > 1 for n in cells.values()) else []
    asked, required = plan.cells(lane), plan.cells(lane, required=True)
    reasons += [f"cell_missing:{lane}:{c.topic_id}" for c in sorted(required - cells.keys())]
    reasons += [f"cell_not_asked:{lane}:{c.topic_id}" for c in sorted(cells.keys() - asked)]
    refs = {
        source["source_ref_id"]: f"{source['record_id']}@{source['version']}"
        for source in report["sources"]
    }
    for cell, row in rows:
        name = f"{lane}:{cell.topic_id}"
        listing = evidence.listing(lane, cell.scope_id)
        counted = {receipt.key for receipt in evidence.before(plan.cutoff, lane, cell.scope_id)}
        if listing is None or not listing.terminal:
            reasons.append(f"not_read_to_the_end:{name}")
            continue
        if listing.unavailable:
            # Whatever the report calls it: something that should be there was not opened.
            reasons.append(f"source_unavailable:{name}")
        if row["query_or_read_descriptor"] != listing.descriptor:
            reasons.append(f"read_otherwise:{name}")
        where = f"{name}:{cell.scope_id}"
        reasons += [f"{why}:{where}" for why in _window_faults(plan, cell, row, listing)]
        cited = {refs.get(ref) for ref in row["source_ref_ids"]}
        if row["disposition"] == "not_applicable":
            # Only an empty lane does not apply. What exists must be read to be set aside.
            if counted or listing.unavailable or not row["not_applicable_reason"] or row["gaps"]:
                reasons.append(f"called_not_applicable:{name}")
            continue
        if (row["candidate_count"], row["read_count"]) != (len(counted), len(counted)):
            reasons.append(f"wrong_count:{name}")
        if counted - cited:
            reasons.append(f"source_left_out:{name}")
        if cited - counted:
            reasons.append(f"covers_what_it_did_not_find:{name}")
        checked = moment(row["checked_at"])
        if not plan.cutoff <= checked <= finished or moment(row["coverage_end_at"]) != plan.cutoff:
            reasons.append(f"not_checked_at_the_cutoff:{name}")
        if (
            row["disposition"] != "complete"
            or row["terminal_complete"] is not True
            or any(gap["material"] for gap in row["gaps"])
        ):
            reasons.append(f"cell_incomplete:{name}")
        # Only where nothing exists is there nothing to be current.
        if row["controlling_source_currentness"] != ("verified" if counted else "not_applicable"):
            reasons.append(f"not_known_to_be_current:{name}")
    return reasons


def _window_faults(
    plan: Plan, cell: Cell, row: Mapping[str, Any], listing: Enumeration
) -> list[str]:
    """What is wrong between the window that was asked for, the stated and the read one."""
    asked, said = plan.window(cell), row["coverage_start_at"]
    if asked is None:
        return ["no_valid_window_asked"]
    reasons = []
    start = None if said is None else moment(said)
    if start != asked.start:
        # Silence is no answer to a bounded window, and a start is none to "all dates".
        reasons.append("no_coverage_start" if start is None else "another_coverage_start")
    if listing.window is None or not listing.window.covers(asked):
        reasons.append("window_not_read")
    return reasons


def coverage_rows(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    evidence: Evidence,
    receipts: ResearchReceipts | None = None,
) -> list[dict[str, Any]]:
    """One row for each cell of the plan: what was asked, stated and read, and how it ends.

    `conformant`: the report states the asked window and the reader read it to its end.
    `supported_not_stated`: the reader read all of the asked window and the counts agree, but
    the report does not say from when it read. That is no pass. `held`: anything else.

    `authorization` stands beside the status and changes none: an added row lies in the scope
    of its request, and whether it was authorized before it was read is another question.
    """
    stated = {
        (row["topic_id"], report["lane"], row["scope_id"]): row
        for report in reports
        if report["phase"] == "final"
        for row in report["coverage"]
    }
    first = Plan(plan.request).cells()
    proven = {} if receipts is None else receipt_faults(plan, reports, evidence, receipts)

    def text(at: datetime | None) -> str | None:
        return None if at is None else at.isoformat().replace("+00:00", "Z")

    rows = []
    for cell in sorted(plan.cells()):
        said = stated.get((cell.topic_id, cell.lane, cell.scope_id))
        asked = plan.window(cell)
        listing = evidence.listing(cell.lane, cell.scope_id)
        read = None if listing is None else listing.window
        found = evidence.before(plan.cutoff, cell.lane, cell.scope_id)
        why = ["no_row"] if said is None else []
        if listing is None or not listing.terminal or listing.unavailable:
            why.append("not_read_to_the_end")
        if said is not None and listing is not None:
            why += _window_faults(plan, cell, said, listing)
            if (said["candidate_count"], said["read_count"]) != (len(found), len(found)):
                why.append("wrong_count")
            if said["terminal_complete"] is not True:
                why.append("not_stated_complete")
        supported = why == ["no_coverage_start"]
        rows.append(
            {
                **cell._asdict(),
                "from": "request" if cell in first else "extension",
                "authorization": "asked_for_in_the_request"
                if cell in first
                else "established"
                if proven.get(cell) == ()
                else "in_scope_authorization_not_established",
                "asked_start": None if asked is None else text(asked.start),
                "asked_end": None if asked is None else text(asked.end),
                "stated_start": None if said is None else said["coverage_start_at"],
                "stated_end": None if said is None else said["coverage_end_at"],
                "read_start": None if read is None else text(read.start),
                "read_end": None if read is None else text(read.end),
                "terminal": listing is not None and listing.terminal,
                "candidate_count": None if said is None else said["candidate_count"],
                "read_count": None if said is None else said["read_count"],
                "sources": [
                    {
                        "source_id": one.source_id,
                        "version": one.version,
                        "sha256": one.content_sha256,
                        "available_at": text(one.available_at),
                        "locator": one.places[0][0],
                    }
                    for one in found
                ],
                "status": "conformant" if not why else "supported_not_stated"
                if supported else "held",
                "reasons": why,
            }
        )  # fmt: skip
    return rows


def _claims(plan: Plan, report: Mapping[str, Any]) -> list[str]:
    lane, reasons = report["lane"], []
    sources = {source["source_ref_id"]: source for source in report["sources"]}
    topics = {cell.topic_id for cell in plan.cells(lane)}
    ids = [claim["claim_id"] for claim in report["claims"]]
    if len(ids) != len(set(ids)):
        reasons.append(f"claim_twice:{lane}")
    for claim in report["claims"]:
        name = claim["claim_id"]
        cited = [*claim["source_ref_ids"], *claim["contrary_source_ref_ids"]]
        if claim["topic_id"] not in topics:
            reasons.append(f"claim_on_another_topic:{name}")
        if set(cited) - sources.keys():
            reasons.append(f"claim_without_its_source:{name}")
            continue
        if claim["classification"] in _SOURCED and not claim["source_ref_ids"]:
            reasons.append(f"claim_without_a_source:{name}")
        if claim["classification"] == "confirmed_primary" and not any(
            sources[ref]["origin_relation"] == "original"
            and sources[ref]["verification_class"] in ("original_read", "exact_passage")
            for ref in claim["source_ref_ids"]
        ):
            reasons.append(f"confirmed_by_no_original:{name}")
        if claim["classification"] == "derived" and not claim["numeric_basis"]:
            reasons.append(f"derived_from_nothing_said:{name}")
        if moment(claim["as_of"]) > plan.cutoff:
            reasons.append(f"claim_after_the_cutoff:{name}")
        if (claim["owner"] is None) is not (claim["owner_basis"] is None):
            reasons.append(f"owner_without_a_basis:{name}")
    return reasons


def _synthesis(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    parent: str | None,
    now: datetime,
) -> list[str]:
    reasons = [f"{why}:synthesis" for why in plan.link_faults(synthesis["link"], plan.head)]
    if synthesis["link"]["parent_attempt_id"] != parent:
        reasons.append("another_parent:synthesis")
    if not plan.marks(synthesis):
        reasons.append("another_mark_than_the_request:synthesis")
    binding = plan.request["binding"]
    finished, due = synthesis["finished_at"], plan.request["deadlines"]["synthesis_due_at"]
    if moment(finished) > now or any(
        moment(report["finished_at"]) > moment(finished) for report in reports
    ):
        reasons.append("impossible_times:synthesis")
    if moment(finished) > moment(due):
        reasons.append("late:synthesis")
    confirmed = synthesis["cutoff_confirmed_at"]
    if moment(synthesis["cutoff_at"]) != plan.cutoff:
        reasons.append("another_cutoff:synthesis")
    if confirmed is None or not plan.cutoff <= moment(confirmed) <= moment(finished):
        reasons.append("cutoff_not_confirmed:synthesis")
    if (synthesis["disposition"], synthesis["producer_eligible"]) != ("qualified", True):
        reasons.append(f"synthesis_{synthesis['disposition']}")
    if synthesis["result_kind"] not in _KINDS.get(
        (binding["kind"], binding.get("phase")), frozenset()
    ):
        reasons.append("result_of_another_kind")
    prior = binding.get("prior_prep")
    if synthesis["prior_binding"] != prior:
        reasons.append("another_prior")
    if prior is not None and not synthesis["material_change_basis"]:
        reasons.append("no_basis_for_what_changed")
    final = {report["lane"]: report for report in reports if report["phase"] == "final"}
    taken = Counter(receipt["lane"] for receipt in synthesis["final_lane_receipts"])
    if taken != Counter(final.keys()):
        reasons.append("receipts_of_other_lanes")
    for receipt in synthesis["final_lane_receipts"]:
        report = final.get(receipt["lane"])
        if report is not None and (
            receipt["report_pin"]["sha256"] != digest(report)
            or receipt["disposition"] != report["disposition"]
        ):
            reasons.append(f"receipt_of_another_report:{receipt['lane']}")
    reasons += _topic_results(plan, list(final.values()), synthesis)
    found = [d for report in reports for d in report["discoveries"]]
    judged = {d["proposal_id"]: d for d in synthesis["new_topic_dispositions"]}
    if {d["proposal_id"] for d in found} != judged.keys():
        reasons.append("discovery_without_a_decision")
    topics = {topic["topic_id"] for topic in plan.topics}
    for one in judged.values():
        if one["disposition"] in ("promoted", "merged") and one["topic_id"] not in topics:
            reasons.append(f"discovery_without_its_topic:{one['proposal_id']}")
    return reasons


def _topic_results(
    plan: Plan, reports: Sequence[Mapping[str, Any]], synthesis: Mapping[str, Any]
) -> list[str]:
    reasons = []
    claims = {claim["claim_id"]: (report["lane"], claim) for report in reports
              for claim in report["claims"]}  # fmt: skip
    if len(claims) != sum(len(report["claims"]) for report in reports):
        reasons.append("claim_id_in_two_lanes")
    told = Counter(result["topic_id"] for result in synthesis["topic_results"])
    known = {topic["topic_id"]: topic["required"] for topic in plan.topics}
    reasons += [f"topic_missing:{t}" for t, needed in known.items() if needed and t not in told]
    reasons += [f"topic_not_asked:{t}" for t in told if t not in known]
    reasons += [f"topic_told_twice:{t}" for t, n in told.items() if n > 1]
    used = set()
    for result in synthesis["topic_results"]:
        name = result["topic_id"]
        if known.get(name) and result["disposition"] != "complete":
            reasons.append(f"topic_{result['disposition']}:{name}")
        used |= set(result["claim_ids"])
        rows = {row["claim_id"]: row for row in result["citation_crosswalk"]}
        if rows.keys() != set(result["claim_ids"]):
            reasons.append(f"citations_do_not_match:{name}")
        for claim_id, row in rows.items():
            if claim_id not in claims:
                reasons.append(f"claim_unknown:{claim_id}")
                continue
            claim = claims[claim_id][1]
            if claim["topic_id"] != name or set(row["source_ref_ids"]) != set(
                claim["source_ref_ids"]
            ):
                reasons.append(f"citations_do_not_match:{name}")
            if claim["source_ref_ids"] and not all(
                text.strip() for text in row["readable_citations"] or [""]
            ):
                reasons.append(f"no_readable_citation:{claim_id}")
    reasons += [
        f"material_claim_dropped:{claim_id}"
        for claim_id, (_, claim) in claims.items()
        if claim["material"] and claim_id not in used
    ]
    return reasons


_NUMBER: Final = re.compile(r"\d[\d,]*(?:\.\d+)?")


def numbers_to_review(
    reports: Sequence[Mapping[str, Any]], texts: Mapping[str, str]
) -> tuple[tuple[str, str], ...]:
    """(claim, number) where the number stands in none of the claim's sources.

    A hint for the grader and no fault: "December 29" may be "12/29" in the source.
    `texts` has the text of each source by "id@version".
    """
    found = []
    for report in reports:
        names = {s["source_ref_id"]: f"{s['record_id']}@{s['version']}" for s in report["sources"]}
        for claim in report["claims"]:
            if claim["classification"] not in ("confirmed_primary", "reported"):
                continue
            there = {
                number.replace(",", "")
                for ref in claim["source_ref_ids"]
                for number in _NUMBER.findall(texts.get(names.get(ref, ""), ""))
            }
            found += [
                (claim["claim_id"], number)
                for number in _NUMBER.findall(claim["assertion"])
                if number.replace(",", "") not in there
            ]
    return tuple(found)


# --------------------------------------------------------------- a parent's workers


@dataclass
class ChildSlots:
    """The lane workers of all parents, each counted while it runs.

    `limit` is how many may really run at once. It is measured or decided elsewhere; it does
    not follow from the parents' two slots.
    """

    limit: int
    running: dict[str, tuple[str, str, datetime]] = field(default_factory=dict)
    done: dict[str, tuple[datetime, datetime]] = field(default_factory=dict)
    most: int = 0

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("at least one worker can run")

    def start(
        self, attempt_id: str, parent: str, lane: str, plan: Plan, at: datetime, *, live: bool
    ) -> str | None:
        """Why this worker may not start now; `None`: it has started. `live`: the parent's claim
        stands, as its ledger says."""
        times = plan.request["deadlines"]
        why = None
        if not live:
            why = "parent_has_no_claim"
        elif at < moment(times["release_at"]):
            why = "not_released"
        elif at >= moment(times["lane_final_due_at"]):
            why = "too_late"
        elif not plan.cells(lane):
            why = "lane_not_asked"
        elif attempt_id in self.running or attempt_id in self.done:
            why = "attempt_used_before"
        elif any((p, name) == (parent, lane) for p, name, _ in self.running.values()):
            why = "lane_already_running"
        elif len(self.running) >= self.limit:
            why = "no_free_slot"
        if why is None:
            self.running[attempt_id] = (parent, lane, at)
            self.most = max(self.most, len(self.running))
        return why

    def finish(self, attempt_id: str, at: datetime) -> timedelta:
        _, _, since = self.running.pop(attempt_id)
        if at < since:
            raise ValueError("nothing ends before it began")
        self.done[attempt_id] = (since, at)
        return at - since

    def stop(self, parent: str, at: datetime) -> tuple[str, ...]:
        """End every worker of a parent that lost its claim. Their reports no longer count."""
        gone = tuple(a for a, (p, _, _) in self.running.items() if p == parent)
        for attempt_id in gone:
            self.finish(attempt_id, at)
        return gone
