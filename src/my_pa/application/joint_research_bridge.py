"""MPI-DDEP 07: from a checked research result to one of the two producers.

`to_handoff` turns the result for a Meeting into the envelope that `prep_handoff` already
checks (INTEROP_CONTRACT_V1, unchanged), and `to_daily` into the six lane receipts that the
daily producer waits for. Neither takes the other's request.

**The envelope has one entry per lane and scope; the research has one per topic too.** What
does not fit is kept in the sidecar (`mpi-ddep-07-crosswalk-v1`): the topics of each lane, each
claim with its sources and places, older versions, and records that came after the cutoff.
Nothing is dropped in silence.

**The sources in the envelope are those of the independent reader**, never the worker's list.

**What changed is compared, not believed.** Between a prep and its refresh each source is the
same, another form of the same words, of another standing (authority, effective date, origin),
of other content, new, or gone:

* "nothing changed" stands when all are the same;
* it also stands when some differ in form only, or a new record was set aside with a reason.
  The envelope still says "nothing changed" and names the brief that stands; the comparison
  goes beside it (`Bridged.compared`), and nobody gets a new prep or notebook;
* anything else refuses "nothing changed";
* a change needs a source that differs in more than form, a material claim that cites it, and
  a brief that is another one.

**What changed is told from the passages.** `_delta` takes the material claims that rest on a
passage which the earlier evidence did not have, by the digests of the independent reader. A
claim that only cites a passage at its new place says nothing new. So neither the worker's
wording nor its numbering makes a change, and each item has an id that depends on neither.

**Two digests of one brief stay two.** `submitted` is what the native write was given;
`stored` is of the text that My PA kept. A refresh names the stored one as its prior; a brief that
is handed over unchanged is the submitted one.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from my_pa.application.brief_items import ItemCheck
from my_pa.application.joint_research import (
    DAILY_PIPELINE,
    LANES,
    LATE,
    MEETING_PIPELINE,
    Evidence,
    Plan,
    PlanError,
    SourceReceipt,
    digest,
    moment,
    not_admitted,
)
from my_pa.application.notebook_preflight import LayoutCheck
from my_pa.application.open_items import is_of
from my_pa.application.prep_handoff import (
    SCHEMA,
    AssignedLane,
    Assignment,
    PriorPrep,
    coverage_receipt,
    manifest_digest,
)
from my_pa.domain.meeting.prep import PrepItemInput, PrepItemKind
from my_pa.domain.meeting.prep_dispatch import Phase, PrepJob
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.domain.meeting.refresh_result import (
    Delta,
    DeltaItem,
    DeltaKind,
    RefreshKind,
    RefreshResult,
)

__all__ = [
    "Bridged",
    "DailyAdmission",
    "Earlier",
    "assignment_of",
    "compare",
    "parent_attempt",
    "prep_items",
    "to_daily",
    "to_handoff",
]

SIDECAR: Final = "mpi-ddep-07-crosswalk-v1"
#: A result that says itself that it is not finished, and what the producer is told.
_NOT_FINISHED: Final = {
    "partial": "held", "held": "held", "uncertain": "held", "late": "late",
    "cancelled": "cancelled", "superseded": "superseded",
}  # fmt: skip
#: Reasons that make even "held" the answer to something else.
_FOREIGN: Final = ("another_", "malformed", "not_synthetic", "attempt_used_before", "evidence_of")


@dataclass(frozen=True, slots=True)
class Earlier:
    """What a refresh follows: the reader's evidence for the first prep, and its brief."""

    evidence: Evidence
    cutoff: datetime
    submitted: bytes
    #: Its lane reports, so that what no longer stands can be told.
    reports: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class Bridged:
    """`envelope` is `None` when nothing may be handed over; `reasons` then says why."""

    envelope: Mapping[str, Any] | None
    body: bytes | None
    sidecar: Mapping[str, Any]
    reasons: tuple[str, ...]
    #: Of a finished refresh: the one result that every later step has to say as well.
    compared: RefreshResult | None = None


@dataclass(frozen=True, slots=True)
class DailyAdmission:
    admitted: bool
    #: Finished after its time on the same day. Never turned into "on time".
    late: bool
    receipts: Mapping[str, str]
    reasons: tuple[str, ...]


def parent_attempt(job: PrepJob) -> str:
    """The one attempt of the parent job, without its secret claim token."""
    return f"{job.job_id}#{job.attempt}"


def _lane_id(lane: str, scope_id: str) -> str:
    return f"{lane}@{scope_id}"


def _places(plan: Plan) -> list[tuple[str, str, bool]]:
    """Each lane of each scope, once, and whether any topic requires it."""
    required = {(cell.lane, cell.scope_id) for cell in plan.cells(required=True)}
    asked = {(cell.lane, cell.scope_id) for cell in plan.cells()}
    return [(lane, scope, (lane, scope) in required) for lane, scope in sorted(asked)]


def assignment_of(
    plan: Plan,
    job: PrepJob,
    *,
    descriptors: Mapping[tuple[str, str], str],
    run_id: str,
    synthesis_revision: int,
    prior: PriorPrep | None,
) -> Assignment:
    """What the dispatcher's side asks of this attempt, from the frozen plan and its own job.

    From when each lane is read stands in the plan. Without a valid window nothing is asked.
    """
    binding = plan.request["binding"]
    if plan.request["pipeline_id"] != MEETING_PIPELINE:
        raise PlanError(["request_of_another_pipeline"])
    same = {
        "another_occurrence": (binding["occurrence_id"], job.meeting_id),
        "another_job": (binding["job_id"], job.job_id),
        "another_phase": (binding["phase"], job.phase.value),
        "another_schedule": (binding["schedule_revision"], str(job.schedule_revision)),
        "another_start": (moment(binding["start_at"]), job.start_at),
        "another_deadline": (moment(binding["native_deadline_at"]), job.native_deadline),
        "another_prior": (
            _prior_of(binding["prior_prep"]),
            None if job.phase is Phase.INITIAL else _prior_of(_document(prior)),
        ),
    }
    if wrong := [why for why, (said, true) in same.items() if said != true]:
        raise PlanError(wrong)
    starts = _starts(plan)
    return Assignment(
        job_id=job.job_id,
        attempt=job.attempt,
        phase=job.phase,
        occurrence_id=job.meeting_id,
        schedule_revision=job.schedule_revision,
        schedule_digest=job.schedule_digest,
        run_id=run_id,
        lanes=tuple(
            AssignedLane(
                _lane_id(lane, scope),
                scope,
                descriptors[(lane, scope)],
                starts[lane, scope],
                needed,
            )
            for lane, scope, needed in _places(plan)
        ),
        project_id=binding["project_id"],
        roster_receipt_id=binding["roster_receipt_id"],
        roster_receipt_sha256=binding["roster_receipt"]["sha256"],
        synthesis_revision=synthesis_revision,
        prior=prior,
    )


def _starts(plan: Plan) -> dict[tuple[str, str], datetime | None]:
    """The earliest start asked of each lane and scope; `None`: over all dates."""
    starts: dict[tuple[str, str], datetime | None] = {}
    for cell in sorted(plan.cells()):
        window, key = plan.window(cell), (cell.lane, cell.scope_id)
        if window is None:
            raise PlanError([f"no_valid_window_asked:{cell.topic_id}:{cell.lane}"])
        known = starts.get(key, window.start)
        both = known is not None and window.start is not None
        starts[key] = min(known, window.start) if both else None  # type: ignore[type-var]
    return starts


def prep_items(plan: Plan, synthesis: Mapping[str, Any]) -> tuple[PrepItemInput, ...]:
    """The structured items of a checked prep: one for each topic that was answered in full.

    Whether an item will be discussed is known only of what the invitation names. A prep with
    no agenda therefore has no such number, and does not say 0 (`expected_known`).
    """
    answered = {
        result["topic_id"]
        for result in synthesis["topic_results"]
        if result["disposition"] == "complete"
    }
    return tuple(
        PrepItemInput(
            kind=PrepItemKind.TOPIC,
            title=topic["title"],
            rationale=topic["decision_question"],
            expected_discussion=topic["origin"]["kind"] == "explicit",
            evidence=(),
        )
        for topic in plan.topics
        if topic["topic_id"] in answered
    )


def _document(prior: PriorPrep | None) -> dict[str, Any] | None:
    if prior is None:
        return None
    cutoff = prior.source_cutoff_at
    return {
        "occurrence_id": prior.occurrence_id,
        "prep_run_id": prior.prep_run_id,
        "prep_version": prior.prep_version,
        "body_sha256": prior.body_sha256,
        "source_cutoff_at": None if cutoff is None else cutoff.isoformat(),
        "receipt_sha256": prior.receipt_sha256,
        "primary_edition_id": prior.primary_edition_id,
    }


def _prior_of(document: Mapping[str, Any] | None) -> tuple[object, ...] | None:
    """The fields that both contracts have, in one form."""
    if document is None:
        return None
    return (
        document["occurrence_id"], document["prep_run_id"], str(document["prep_version"]),
        document["body_sha256"], datetime.fromisoformat(document["source_cutoff_at"]),
        document["receipt_sha256"], document["primary_edition_id"],
    )  # fmt: skip


def _current(
    evidence: Evidence, cutoff: datetime, lane: str, scope: str
) -> tuple[dict[str, SourceReceipt], list[SourceReceipt], list[str]]:
    """The version of each source that stands at the cutoff, the older ones, and doubts."""
    newest: dict[str, SourceReceipt] = {}
    older, doubts = [], []
    for one in sorted(evidence.before(cutoff, lane, scope), key=lambda r: r.available_at):
        held = newest.get(one.source_id)
        if held is not None:
            older.append(held)
            if held.available_at == one.available_at:
                doubts.append(f"two_current_versions:{lane}:{one.source_id}")
        newest[one.source_id] = one
    return newest, older, doubts


def compare(
    before: Evidence, first_cutoff: datetime, after: Evidence, cutoff: datetime, plan: Plan
) -> dict[str, str]:
    """What became of each source since the first prep, by "lane:scope:source"."""
    changes = {}
    for lane, scope, _ in _places(plan):
        old, _, _ = _current(before, first_cutoff, lane, scope)
        new, _, _ = _current(after, cutoff, lane, scope)
        for name in sorted(old.keys() | new.keys()):
            changes[f"{lane}:{scope}:{name}"] = _change(old.get(name), new.get(name))
    return changes


def _change(old: SourceReceipt | None, new: SourceReceipt | None) -> str:
    if old is None:
        return "new"
    if new is None:
        return "gone"

    def standing(one: SourceReceipt) -> tuple[object, ...]:
        return one.authority, one.effective_at, one.origin_id, one.origin_relation

    if old.version == new.version:
        same = (old.content_sha256, standing(old), old.places[0][0]) == (
            new.content_sha256, standing(new), new.places[0][0],
        )  # fmt: skip
        return "same" if same else "changed_without_a_new_version"
    if old.words_sha256 != new.words_sha256:
        return "content"
    return "form" if standing(old) == standing(new) else "standing"


def _cites_a_change(
    reports: Sequence[Mapping[str, Any]], changes: Mapping[str, str]
) -> tuple[bool, set[str]]:
    """Whether a material claim rests on something that changed; and every source cited."""
    cited, told = set(), False
    for report in reports:
        refs = {
            source["source_ref_id"]: f"{report['lane']}:{source['scope_id']}:{source['record_id']}"
            for source in report["sources"]
        }
        for claim in report["claims"]:
            keys = {refs[r] for r in (*claim["source_ref_ids"], *claim["contrary_source_ref_ids"])}
            cited |= keys
            told |= claim["material"] and any(
                changes.get(key) in ("content", "standing", "new") for key in keys
            )
    return told, cited


def _judge(
    kind: str,
    changes: Mapping[str, str],
    reports: Sequence[Mapping[str, Any]],
    body: bytes | None,
    earlier: Earlier,
    stored_sha256: str,
    set_aside: Mapping[str, str],
) -> tuple[str, bytes | None, list[str]]:
    """The envelope's kind and brief for a refresh, or why there is none."""
    told, cited = _cites_a_change(reports, changes)
    real = {key: change for key, change in changes.items() if change not in ("same", "form")}
    reasons = [
        f"{change}:{key}"
        for key, change in real.items()
        if change in ("gone", "changed_without_a_new_version")
    ]
    if kind == "verified_no_change":
        if body is not None:
            reasons.append("no_change_with_a_brief")
        for key, change in real.items():
            aside = change == "new" and key not in cited and set_aside.get(key, "").strip()
            if not aside:
                reasons.append(f"no_change_but_{change}:{key}")
        return kind, None, reasons
    if not real:
        reasons.append("a_change_only_in_form" if "form" in changes.values() else "no_change_found")
    elif not told:
        reasons.append("change_not_explained_by_a_claim")
    if body is None or hashlib.sha256(body).hexdigest() in (
        stored_sha256, hashlib.sha256(earlier.submitted).hexdigest(),
    ):  # fmt: skip
        reasons.append("material_change_without_an_update")
    return kind, body, reasons


def _compared(
    plan: Plan,
    job: PrepJob,
    kind: str,
    changes: Mapping[str, str],
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    evidence: Evidence,
    earlier: Earlier,
    stored_sha256: str,
    set_aside: Mapping[str, str],
) -> RefreshResult:
    """The one result of a refresh. It raises `ValueError` rather than contradict itself."""

    def key(name: str) -> str:
        lane, scope, source = name.split(":", 2)
        return f"{_lane_id(lane, scope)}/{source}"

    said = RefreshKind(kind)
    return RefreshResult(
        kind=said,
        occurrence_id=job.meeting_id,
        prior_body_sha256=stored_sha256,
        changes={key(name): change for name, change in changes.items()},
        set_aside={key(name): why for name, why in set_aside.items()},
        delta=_delta(plan, changes, reports, synthesis, evidence, earlier)
        if said is RefreshKind.MATERIAL_CHANGE
        else None,
    )


_Passage = tuple[str, str]  # a source, by "lane:scope:source", and the digest of a passage


def _passages(evidence: Evidence, cutoff: datetime) -> set[_Passage]:
    return {
        (f"{one.lane}:{one.scope_id}:{one.source_id}", sha)
        for one in evidence.receipts
        if one.available_at < cutoff
        for _, sha in one.places
    }


def _rests_on(
    report: Mapping[str, Any], claim: Mapping[str, Any], evidence: Evidence
) -> set[_Passage]:
    """Each passage that a claim cites, as the independent reader found it."""
    at = {one["source_ref_id"]: one for one in report["sources"]}
    places = {(r.lane, r.scope_id, r.key): dict(r.places) for r in evidence.receipts}
    found = set()
    for ref in (*claim["source_ref_ids"], *claim["contrary_source_ref_ids"]):
        one = at[ref]
        where = (report["lane"], one["scope_id"], f"{one['record_id']}@{one['version']}")
        sha = places.get(where, {}).get(one["locator"])
        if sha is not None:
            found.add((f"{report['lane']}:{one['scope_id']}:{one['record_id']}", sha))
    return found


def _finals(reports: Sequence[Mapping[str, Any]]) -> list[tuple[Any, Any]]:
    return [(r, c) for r in reports if r["phase"] == "final" for c in r["claims"] if c["material"]]


def _delta(
    plan: Plan,
    changes: Mapping[str, str],
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    evidence: Evidence,
    earlier: Earlier,
) -> Delta:
    """What the changed sources say that the earlier prep did not know."""
    known = _passages(earlier.evidence, earlier.cutoff)
    now = {
        (f"{lane}:{scope}:{one.source_id}", sha)
        for lane, scope, _ in _places(plan)
        for one in _current(evidence, plan.cutoff, lane, scope)[0].values()
        for _, sha in one.places
    }
    titles = {topic["topic_id"]: topic["title"] for topic in plan.topics}
    readable = {
        row["claim_id"]: tuple(dict.fromkeys(row["readable_citations"]))
        for result in synthesis["topic_results"]
        for row in result["citation_crosswalk"]
    }
    results = {result["topic_id"]: result for result in synthesis["topic_results"]}
    told: set[str] = set()
    items: list[DeltaItem] = []
    ids: Counter[str] = Counter()

    def add(kind: DeltaKind, claim: Mapping[str, Any], rests: set[_Passage], topic: str,
            before: str, cited: tuple[str, ...]) -> None:  # fmt: skip
        name = digest([plan.request["binding"]["occurrence_id"], kind.value, sorted(rests)])
        ids[name] += 1
        if ids[name] > 1:  # two statements on one passage: told apart by what they say
            name = digest([name, claim["assertion"]])
        # What it means for the decision is said once, by the synthesis, with the first item.
        result = results.get(claim["topic_id"], {}) if kind is not DeltaKind.REMOVED else {}
        first = kind is not DeltaKind.OPEN and claim["topic_id"] not in told
        means = result.get("decision_context") if first else None
        if first:
            told.add(claim["topic_id"])
        items.append(
            DeltaItem(
                f"dlt_{name[:32]}", kind, topic, claim["assertion"],
                means or claim["implication"] or "", claim["next_question"] or "", before, cited,
                tuple(result.get("options", ())) if first else (),
            )
        )  # fmt: skip

    untouched = 0
    for report, claim in _finals(reports):
        rests = _rests_on(report, claim, evidence)
        # Of a source with another standing every passage counts, also the same words.
        fresh = {
            one for one in rests
            if (one not in known and one in now) or changes.get(one[0]) == "standing"
        }  # fmt: skip
        if not fresh:
            untouched += 1
            continue
        sources = sorted({name for name, _ in fresh})
        rules = [_ruling(evidence, plan.cutoff, name) for name in sources]
        if claim["classification"] == "unresolved":
            kind = DeltaKind.OPEN
        elif any(
            changes[name] != "new" and rule for name, rule in zip(sources, rules, strict=True)
        ):
            kind = DeltaKind.GOVERNING
        elif all(changes[name] == "new" for name in sources):
            kind = DeltaKind.NEW
        else:
            kind = DeltaKind.CHANGED
        before = "; ".join(
            "Your notebook was made before this record was available"
            if changes[name] == "new"
            else f"Your notebook rests on version {_version(earlier, plan, name)} of this record"
            for name in sources
        )
        add(kind, claim, fresh, titles.get(claim["topic_id"], ""), before,
            readable.get(claim["claim_id"], ()))  # fmt: skip
    for report, claim in _finals(earlier.reports):
        rested = _rests_on(report, claim, earlier.evidence)
        if rested and not rested & now and claim["classification"] != "unresolved":
            add(DeltaKind.REMOVED, claim, rested, "", "Your notebook says this",
                tuple(one["citation"] for one in report["sources"]
                      if one["source_ref_id"] in claim["source_ref_ids"]))  # fmt: skip
    order = list(DeltaKind)
    items.sort(key=lambda item: order.index(item.kind))
    same = sum(change in ("same", "form") for change in changes.values())
    return Delta(tuple(items), untouched, same)


def _named(evidence: Evidence, cutoff: datetime, name: str) -> SourceReceipt:
    lane, scope, source = name.split(":", 2)
    return _current(evidence, cutoff, lane, scope)[0][source]


def _ruling(evidence: Evidence, cutoff: datetime, name: str) -> bool:
    return _named(evidence, cutoff, name).authority is not None


def _version(earlier: Earlier, plan: Plan, name: str) -> str:
    return _named(earlier.evidence, earlier.cutoff, name).version


def to_handoff(
    plan: Plan,
    *,
    job: PrepJob,
    entry: RosterEntry,
    asked: Assignment,
    fixture_id: str,
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    evidence: Evidence,
    reasons: Sequence[str],
    body: bytes | None,
    earlier: Earlier | None = None,
    set_aside: Mapping[str, str] | None = None,
    layout: LayoutCheck | None = None,
    items: ItemCheck | None = None,
) -> Bridged:
    """`reasons` is what `admit_research` said of exactly these records, `body` the new brief.
    A judgement without its proof lets no finished result through, also when it is empty.

    `set_aside`: new records that the synthesis judged not relevant, each with its reason, by
    "lane:scope:source". The common contract has no field for it, so the sidecar keeps it.
    `layout`: of a brief with layout codes, where each topic is on its pages. The same holds.
    `items`: what the brief says of tracked items, and the version of the register it was held
    to, which has to be one that this research read.
    """
    aside = dict(set_aside or {})
    sidecar: dict[str, Any] = {
        "schema": SIDECAR,
        "request_sha256": plan.chain[0],
        "plan_sha256": plan.head,
        "synthesis_sha256": digest(synthesis),
        "lane_reports": {r["attempt_id"]: {"lane": r["lane"], "phase": r["phase"],
                                           "sha256": digest(r)} for r in reports},
        "parent_attempt_id": parent_attempt(job),
        "research_said": {k: synthesis.get(k) for k in ("disposition", "result_kind")},
    }  # fmt: skip
    said = synthesis.get("disposition")
    if plan.request["pipeline_id"] != MEETING_PIPELINE:
        return Bridged(None, None, sidecar, ("request_of_another_pipeline",))
    if said in _NOT_FINISHED:
        foreign = tuple(why for why in reasons if why.startswith(_FOREIGN))
        if foreign:
            return Bridged(None, None, sidecar, foreign)
        why = "; ".join(synthesis["limitations"]) or f"the research is {said}"
        sidecar["checks"] = list(reasons)
        made = _envelope(plan, job, entry, asked, fixture_id, _NOT_FINISHED[str(said)], why)
        return Bridged(_sealed(made, sidecar), None, sidecar, ())
    if reasons:
        return Bridged(None, None, sidecar, tuple(reasons))
    if (why_not_yet := not_admitted(reasons, plan, reports, synthesis)) is not None:
        return Bridged(None, None, sidecar, (why_not_yet,))
    kind, found = synthesis["result_kind"], []
    compared: RefreshResult | None = None
    lanes, older, doubts = _lanes(
        plan, evidence, {lane.lane_id: lane.coverage_start_at for lane in asked.lanes}
    )
    found += doubts
    if job.phase is Phase.REFRESH:
        if earlier is None or asked.prior is None:
            return Bridged(None, None, sidecar, ("nothing_to_compare_with",))
        changes = compare(earlier.evidence, earlier.cutoff, evidence, plan.cutoff, plan)
        kind, body, why_not = _judge(
            kind, changes, reports, body, earlier, asked.prior.body_sha256, aside
        )
        found += why_not
        if not found:
            try:
                compared = _compared(
                    plan, job, kind, changes, reports, synthesis, evidence, earlier,
                    asked.prior.body_sha256, aside,
                )  # fmt: skip
            except ValueError as error:
                found.append(f"no_one_result:{error}")
        sidecar["changes"] = changes
        sidecar["set_aside"] = aside
        sidecar["prior_digests"] = {
            "submitted": hashlib.sha256(earlier.submitted).hexdigest(),
            "stored": asked.prior.body_sha256,
        }
    elif body is None:
        found.append("no_brief")
    if found:
        return Bridged(None, None, sidecar, tuple(found))
    shown = asked.prior.body_sha256 if body is None and asked.prior is not None else None
    if body is not None:
        shown = hashlib.sha256(body).hexdigest()
    sidecar["submitted_sha256"] = None if body is None else shown
    sidecar["topics"] = {
        _lane_id(lane, scope): sorted(
            cell.topic_id for cell in plan.cells(lane) if cell.scope_id == scope
        )
        for lane, scope, _ in _places(plan)
    }
    sidecar["claims"] = _claim_places(reports)
    if layout is not None and body is not None:
        sidecar["layout"] = {**layout.record, "reasons": list(layout.reasons)}
    if items is not None and body is not None:
        sidecar["open_items"] = {**items.record, "reasons": list(items.reasons)}
        if not is_of(items.record, evidence):
            return Bridged(None, None, sidecar, ("open_items_of_other_evidence",))
    sidecar["older_versions"] = [_told(one) for one in older]
    sidecar["next_run"] = [
        _told(one) for one in evidence.receipts if one.available_at >= plan.cutoff
    ]
    made = _envelope(plan, job, entry, asked, fixture_id, kind, None)
    made["source_coverage"] = {
        "required_lanes": [_lane_id(lane, s) for lane, s, needed in _places(plan) if needed],
        "lanes": lanes,
        "controlling_source_currentness": "current",
    }
    made["source_coverage"]["manifest_sha256"] = manifest_digest(made["source_coverage"])
    made["brief"] = {"body_sha256": shown}
    made["source_coverage"]["coverage_receipt_sha256"] = coverage_receipt(made)
    return Bridged(_sealed(made, sidecar), body, sidecar, (), compared)


def _sealed(envelope: dict[str, Any], sidecar: dict[str, Any]) -> dict[str, Any]:
    sidecar["envelope_sha256"] = digest(envelope)
    return envelope


def _told(one: SourceReceipt) -> dict[str, object]:
    return {
        "lane": one.lane, "scope_id": one.scope_id, "source": one.key,
        "content_sha256": one.content_sha256, "available_at": one.available_at.isoformat(),
        "authority": one.authority,
    }  # fmt: skip


def _claim_places(reports: Sequence[Mapping[str, Any]]) -> list[dict[str, object]]:
    rows = []
    for report in reports:
        refs = {
            s["source_ref_id"]: [s["scope_id"], f"{s['record_id']}@{s['version']}", s["locator"]]
            for s in report["sources"]
        }
        rows += [
            {
                "claim_id": claim["claim_id"], "topic_id": claim["topic_id"],
                "lane": report["lane"], "classification": claim["classification"],
                "sources": [refs[ref] for ref in claim["source_ref_ids"]],
                "contrary": [refs[ref] for ref in claim["contrary_source_ref_ids"]],
            }
            for claim in report["claims"]
        ]  # fmt: skip
    return rows


def _lanes(
    plan: Plan, evidence: Evidence, since: Mapping[str, datetime | None]
) -> tuple[list[dict[str, Any]], list[SourceReceipt], list[str]]:
    rows: list[dict[str, Any]] = []
    older: list[SourceReceipt] = []
    doubts: list[str] = []
    for lane, scope, needed in _places(plan):
        listing = evidence.listing(lane, scope)
        if listing is None:
            doubts.append(f"not_read_to_the_end:{lane}")
            continue
        current, before, unclear = _current(evidence, plan.cutoff, lane, scope)
        older += before
        doubts += unclear
        rows.append(
            {
                "lane_id": _lane_id(lane, scope), "required": needed, "source_scope_id": scope,
                "query_or_read_descriptor": listing.descriptor,
                "terminal_complete": listing.terminal,
                "checked_at": listing.observed_at.isoformat(),
                "coverage_start_at": _iso(since[_lane_id(lane, scope)]),
                "coverage_end_at": plan.cutoff.isoformat(),
                "source_refs": [
                    {
                        "fictional_source_id": one.source_id, "version": one.version,
                        "content_sha256": one.content_sha256,
                        "available_at": one.available_at.isoformat(),
                        "event_at": None if one.effective_at is None
                        else one.effective_at.isoformat(),
                        "locator": one.places[0][0], "authority": one.authority,
                    }
                    for one in current.values()
                ],
                "gaps": [f"unavailable: {name}" for name in listing.unavailable],
            }
        )  # fmt: skip
    return rows, older, doubts


def _iso(at: datetime | None) -> str | None:
    return None if at is None else at.isoformat()


def _envelope(
    plan: Plan,
    job: PrepJob,
    entry: RosterEntry,
    asked: Assignment,
    fixture_id: str,
    kind: str,
    reason: str | None,
) -> dict[str, Any]:
    binding = plan.request["binding"]
    return {
        "schema": SCHEMA, "run_id": asked.run_id, "synthetic": True, "fixture_id": fixture_id,
        "occurrence_id": binding["occurrence_id"], "series_id": binding["series_id"],
        "project_id": binding["project_id"],
        "occurrence_version": int(binding["occurrence_version"]),
        "schedule_revision": job.schedule_revision, "start_at": binding["start_at"],
        "end_at": binding["end_at"], "zone": binding["zone"],
        "observed_at": binding["roster_observed_at"],
        "roster_receipt_id": binding["roster_receipt_id"],
        "roster_receipt_sha256": binding["roster_receipt"]["sha256"],
        "eligibility": binding["eligibility"] == "eligible", "disposition": "eligible",
        "reason": reason, "phase": binding["phase"], "job_id": binding["job_id"],
        "attempt": {"number": job.attempt, "claim_token": job.claim_token},
        "deadline_native_at": binding["native_deadline_at"],
        "deadline_device_at": binding["device_target_at"],
        "cutoff_at": plan.request["deadlines"]["cutoff_at"], "prior_prep": _document(asked.prior),
        "synthesis_revision": asked.synthesis_revision, "result_kind": kind,
        "source_coverage": None, "brief": None,
    }  # fmt: skip


def to_daily(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    reasons: Sequence[str],
) -> DailyAdmission:
    """Whether the daily producer may start on this, and the six receipts it asks for.

    It renders, registers and publishes nothing: that contract is the daily pipeline's own.
    A result that is only late may still be used on its own day, marked as late.
    """
    if plan.request["pipeline_id"] != DAILY_PIPELINE:
        return DailyAdmission(False, False, {}, ("request_of_another_pipeline",))
    late = [why for why in reasons if why.startswith(LATE)]
    stopping = [why for why in reasons if why not in late]
    if not stopping:
        unproven = not_admitted(reasons, plan, reports, synthesis)
        stopping += [] if unproven is None else [unproven]
    final = {r["lane"]: digest(r) for r in reports if r["phase"] == "final"}
    if final.keys() != set(LANES):
        stopping.append("six_final_receipts_needed")
    done = moment(synthesis["finished_at"]).date() if not stopping else None
    if late and done != plan.cutoff.date():
        stopping.append("too_late_for_its_day")
    if late and not stopping and synthesis["disposition"] != "late":
        stopping.append("late_but_not_said")
    return DailyAdmission(not stopping, bool(late), final, (*stopping, *late))
