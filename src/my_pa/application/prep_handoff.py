"""MPI-DDEP: what a prep worker hands over, checked before anything can come of it.

The worker's result arrives as the envelope `mpi-ddep-synthetic-handoff-v1`
(INTEROP_CONTRACT_V1). `check_handoff` compares it with what the worker was asked for, the
job that was claimed, the Meeting and the prep as they are now, and the brief's own bytes. The
answer is one of three:

* `Accepted`: a `Draft` for `PrepDispatch.commit`, which reads the Meeting again itself;
* `NoWrite`: the worker says that there is nothing to write (held, late, cancelled,
  superseded);
* `Refused`: every reason found, not only the first. Nothing is corrected, filled in or
  guessed.

**What was asked is never read from the answer.** The dispatcher's side freezes an
`Assignment` when the job is claimed, before the worker starts: the lanes, what to read in
each and from when, the project, the roster, the run and the prep that this one follows.
Receipts that agree with an envelope that left something out prove nothing.

**No change is a finding.** It needs every required lane read to its end, up to the cutoff.
What the brief says is not compared here: a source whose version, content, place or
authority differs from what the first prep read is a change although the wording is the same
(`dependencies`), and so is a record that is old but was added since.

**A refresh has one result.** `compared` is the reader's own comparison of the sources with
those of the first prep (`refresh_result`). The envelope has to say the same. "Nothing
changed" with a source that differs is accepted only when that comparison found the difference
to be one of form, or set the new record aside with a reason. "Something changed" never comes
with the brief that still stands: such an envelope contradicts itself and goes no further.

**Authority** is one of `AUTHORITIES`, or absent (null is the same): then nothing was said of
it. It never changes alone. Without a new version of its source, another authority or a
withdrawal is refused, and a source that was never read before cannot be withdrawn.

**Times** are compared as given: nothing is checked before it was available, or later than now,
and nothing is covered past the moment of its check.

**Layout codes** in the brief are accepted only with `layout`, the check of exactly these
bytes by the renderer that will draw them (`notebook_preflight`), and only when that found
nothing. Without it nobody knows whether there will be a notebook. Codes never turn a brief
into a change: `material_delta` still needs a source that differs.

**A field that is not checked here says nothing.** Outside `_FIELDS` a value must be null or
absent, so an accepted envelope carries no digest, path, count or tool version on trust.

`real_research.Gate` says which mark is accepted; without a gate only `synthetic: true`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, TypeGuard

from my_pa.application.brief_items import ItemCheck
from my_pa.application.notebook_preflight import LayoutCheck
from my_pa.application.prep_dispatch import Draft, NativePrepVersion
from my_pa.application.real_research import INVENTED, MEETING_PIPELINE, Gate
from my_pa.domain.meeting.notebook_enriched import has_codes
from my_pa.domain.meeting.prep_dispatch import DependencyCheck, JobState, Phase, PrepJob
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.domain.meeting.prep_sources import AUTHORITIES
from my_pa.domain.meeting.refresh_result import RefreshKind, RefreshResult

__all__ = [
    "AUTHORITIES",
    "SCHEMA",
    "Accepted",
    "AssignedLane",
    "Assignment",
    "NoWrite",
    "PriorPrep",
    "Refused",
    "canonical",
    "check_handoff",
    "coverage_receipt",
    "manifest_digest",
]

SCHEMA: Final = "mpi-ddep-synthetic-handoff-v1"
_WRITES: Final = {
    "initial": Phase.INITIAL,
    "material_delta": Phase.REFRESH,
    "verified_no_change": Phase.REFRESH,
}
_NO_WRITE: Final = frozenset({"held", "late", "cancelled", "superseded"})
_REQUIRED: Final = (
    "schema", "run_id", "synthetic", "fixture_id", "occurrence_id", "series_id", "project_id",
    "occurrence_version", "schedule_revision", "start_at", "end_at", "zone", "observed_at",
    "roster_receipt_id", "roster_receipt_sha256", "eligibility", "disposition", "reason",
    "phase", "job_id", "attempt", "deadline_native_at", "deadline_device_at", "cutoff_at",
    "prior_prep", "synthesis_revision", "result_kind", "source_coverage", "brief",
)  # fmt: skip
#: Every field that is checked, by where it stands. No other may carry a value.
_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "envelope": frozenset(_REQUIRED),
    "attempt": frozenset({"number", "claim_token"}),
    "prior_prep": frozenset({
        "occurrence_id", "prep_run_id", "prep_version", "body_sha256", "source_cutoff_at",
        "receipt_sha256", "primary_edition_id",
    }),
    "source_coverage": frozenset({
        "required_lanes", "lanes", "controlling_source_currentness", "manifest_sha256",
        "coverage_receipt_sha256",
    }),
    "lane": frozenset({
        "lane_id", "required", "source_scope_id", "query_or_read_descriptor",
        "terminal_complete", "checked_at", "coverage_start_at", "coverage_end_at",
        "source_refs", "gaps",
    }),
    "source_ref": frozenset({
        "fictional_source_id", "version", "content_sha256", "available_at", "event_at",
        "locator", "authority",
    }),
    "brief": frozenset({"body_sha256"}),
}  # fmt: skip
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")


def _is_text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _is_digest(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class AssignedLane:
    """One lane that the worker was told to read, and from when at the latest."""

    lane_id: str
    source_scope_id: str
    query_or_read_descriptor: str
    #: `None`: all dates, because the frozen request says so. Never "not known".
    coverage_start_at: datetime | None
    required: bool = True

    def __post_init__(self) -> None:
        # A source is known by "lane/source": a "/" in the lane would make that ambiguous.
        if not _is_text(self.lane_id) or "/" in self.lane_id:
            raise ValueError("a lane has a name without a slash")
        if not _is_text(self.source_scope_id) or not _is_text(self.query_or_read_descriptor):
            raise ValueError("a lane says what to read, and where")
        start = self.coverage_start_at
        if start is not None and start.utcoffset() != UTC.utcoffset(None):
            raise ValueError("a lane is read from a moment in UTC")


@dataclass(frozen=True, slots=True)
class PriorPrep:
    """The prep that this one follows, as the dispatcher's side knows it. `None`: not known."""

    occurrence_id: str
    prep_run_id: str | None
    prep_version: int
    body_sha256: str
    source_cutoff_at: datetime | None
    receipt_sha256: str | None
    #: Of the primary notebook. Never the `edition_id` of a job, which is another thing.
    primary_edition_id: str | None


@dataclass(frozen=True, slots=True)
class Assignment:
    """What one attempt of one job was asked for. Made when it is claimed, never from a result.

    An initial prep and its refresh each have their own.
    """

    job_id: str
    attempt: int
    phase: Phase
    occurrence_id: str
    schedule_revision: int
    schedule_digest: str
    run_id: str
    lanes: tuple[AssignedLane, ...]
    project_id: str | None
    roster_receipt_id: str
    roster_receipt_sha256: str
    synthesis_revision: int
    prior: PriorPrep | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "lanes", tuple(self.lanes))  # whatever was given: frozen
        names = [lane.lane_id for lane in self.lanes]
        if len(names) != len(set(names)):
            raise ValueError("each lane is assigned once")
        if not any(lane.required for lane in self.lanes):
            raise ValueError("an assignment has a required lane")
        if not _is_text(self.run_id) or not _is_text(self.roster_receipt_id):
            raise ValueError("an assignment names its run and its roster")
        if not _is_digest(self.roster_receipt_sha256):
            raise ValueError("the roster receipt has a digest")


@dataclass(frozen=True, slots=True)
class Accepted:
    draft: Draft
    envelope_sha256: str


@dataclass(frozen=True, slots=True)
class NoWrite:
    kind: str
    reason: str


@dataclass(frozen=True, slots=True)
class Refused:
    reasons: tuple[str, ...]


def canonical(value: object) -> bytes:
    """The declared encoding: sorted keys, no spaces, UTF-8, no NaN."""
    text = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return text.encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_digest(coverage: Mapping[str, Any]) -> str:
    """Of the lanes that were asked for and every source they gave."""
    lanes = {lane["lane_id"]: lane["source_refs"] for lane in coverage["lanes"]}
    return _sha(canonical({"required_lanes": coverage["required_lanes"], "sources": lanes}))


def coverage_receipt(envelope: Mapping[str, Any]) -> str:
    """Of the whole coverage and of what it was for."""
    coverage = {
        k: v for k, v in envelope["source_coverage"].items() if k != "coverage_receipt_sha256"
    }
    bound = {k: envelope[k] for k in ("occurrence_id", "job_id", "phase", "cutoff_at")}
    return _sha(canonical({**bound, "source_coverage": coverage}))


def _at(value: object) -> datetime:
    """An ISO 8601 moment in UTC. Anything else is no moment."""
    if not isinstance(value, str):
        raise ValueError("not a moment")
    at = datetime.fromisoformat(value)
    if at.tzinfo is None or at.utcoffset() != UTC.utcoffset(None):
        raise ValueError("not in UTC")
    return at


def _is_moment(value: object) -> bool:
    try:
        _at(value)
    except ValueError:
        return False
    return True


def _same(said: object, true: object) -> bool:
    """Equal, and of one type: `True` is not 1, and 1.0 is not 1."""
    if isinstance(said, tuple) and isinstance(true, tuple):
        return len(said) == len(true) and all(map(_same, said, true))
    return type(said) is type(true) and said == true


def check_handoff(
    envelope: Mapping[str, Any],
    *,
    assignment: Assignment,
    job: PrepJob,
    entry: RosterEntry,
    head: NativePrepVersion | None,
    initial: PrepJob | None,
    roster_receipts: Collection[str],
    now: datetime,
    body: bytes | None,
    compared: RefreshResult | None = None,
    layout: LayoutCheck | None = None,
    items: ItemCheck | None = None,
    gate: Gate = INVENTED,
) -> Accepted | NoWrite | Refused:
    """`assignment` was frozen when this attempt was claimed; its maker never saw `envelope`.
    `job`, `entry`, `head` and `initial` are what the ledger and My PA say now; `body` is
    the brief as found where the envelope says, `None` when there is none. `compared` is the
    independent comparison of a refresh, never the worker's; `None`: nobody made one. `layout`
    is needed only of a brief with layout codes, `items` of every brief that is brought."""
    missing = [f"missing:{key}" for key in _REQUIRED if key not in envelope]
    if missing:
        return Refused(tuple(missing))
    if envelope["schema"] != SCHEMA:
        return Refused(("not_a_handoff",))
    if why := gate.fault(envelope["synthetic"], MEETING_PIPELINE):
        return Refused((why,))
    try:
        reasons = _unchecked(envelope)
        reasons += _bound(envelope, job, entry, roster_receipts, now)
        reasons += _assigned(envelope, assignment, job)
        kind = envelope["result_kind"]
        if kind in _NO_WRITE:
            if envelope["brief"] is not None or body is not None:
                reasons.append("a_brief_with_no_write_asked_for")
            if not _is_text(envelope["reason"]):
                reasons.append("no_reason")
            return Refused(tuple(reasons)) if reasons else NoWrite(kind, envelope["reason"])
        if _WRITES.get(kind) is not job.phase:
            reasons.append("result_of_another_phase")
        cutoff = _at(envelope["cutoff_at"])
        reasons += _covered(envelope, assignment, cutoff, now)
        reasons += _prior(envelope, job, head, initial, cutoff)
        reasons += _brief(envelope, body, layout, items)
        dependencies = _dependencies(envelope["source_coverage"])
        known = {} if initial is None else {d.key: d.version for d in initial.dependencies}
        reasons += _authority(envelope["source_coverage"], known)
        found = {d.key: d.version for d in dependencies}
        changed = known != found
        if known.keys() - found.keys():
            # Withdrawn is something a lane says of a source (`authority`), not silence.
            reasons.append("a_known_source_is_gone")
        differing = {key for key in known.keys() | found.keys() if known.get(key) != found.get(key)}
        if kind == "verified_no_change" and not _explained(differing, compared):
            reasons.append("no_change_but_a_source_differs")
        if kind == "material_delta" and not changed:
            reasons.append("a_change_that_no_source_shows")
        if kind == "material_delta" and _same_brief(envelope, head):
            reasons.append("material_change_without_an_update")
        reasons += _as_compared(envelope, compared)
    except (KeyError, TypeError, ValueError, AttributeError):
        return Refused(("malformed",))
    if reasons:
        return Refused(tuple(dict.fromkeys(reasons)))
    digest = envelope["brief"]["body_sha256"]
    draft = Draft(
        digest=None if kind == "verified_no_change" else digest,
        source_version=entry.version,
        expected_head=0 if head is None else head.version,
        evidence_cutoff=cutoff,
        dependencies=dependencies,
        material=kind != "verified_no_change",
        # A source is not as it was and the brief stands: compared, and said so.
        reviewed=kind == "verified_no_change" and changed,
        new_records=0 if job.phase is Phase.INITIAL else len(found.keys() - known.keys()),
        body_sha256=digest,
        coverage_receipt=envelope["source_coverage"]["coverage_receipt_sha256"],
        result_kind=kind,
        delta=None if compared is None else compared.delta,
    )
    return Accepted(draft, _sha(canonical(envelope)))


def _same_brief(envelope: Mapping[str, Any], head: NativePrepVersion | None) -> bool:
    brief = envelope["brief"]
    return (
        head is not None
        and brief is not None
        and brief["body_sha256"]
        in (
            head.digest,
            _text(head),
        )
    )


def _explained(differing: Collection[str], compared: RefreshResult | None) -> bool:
    """Whether the comparison knows of every source that differs, and none is a change."""
    return not differing or (
        compared is not None
        and compared.kind is RefreshKind.VERIFIED_NO_CHANGE
        and compared.differing.issuperset(differing)
    )


def _as_compared(envelope: Mapping[str, Any], compared: RefreshResult | None) -> list[str]:
    """Whether the envelope says what the comparison of the sources found."""
    if compared is None:
        return []
    prior = envelope["prior_prep"] or {}
    same = {
        "another_result_than_compared": (envelope["result_kind"], compared.kind.value),
        "compared_for_another_occurrence": (envelope["occurrence_id"], compared.occurrence_id),
        "compared_with_another_prep": (prior.get("body_sha256"), compared.prior_body_sha256),
    }
    return [reason for reason, (said, true) in same.items() if said != true]


def _unchecked(envelope: Mapping[str, Any]) -> list[str]:
    """Every value that nothing here checks. Where a part is null there is none in it."""
    coverage = envelope["source_coverage"]
    lanes = [] if coverage is None else coverage["lanes"]
    places: list[tuple[str, Mapping[str, Any] | None]] = [
        ("envelope", envelope),
        *((name, envelope[name]) for name in ("attempt", "prior_prep", "brief")),
        ("source_coverage", coverage),
        *(("lane", lane) for lane in lanes),
        *(("source_ref", ref) for lane in lanes for ref in lane["source_refs"]),
    ]
    return [
        f"unchecked_field:{where}.{name}"
        for where, part in places
        if part is not None
        for name, value in part.items()
        if name not in _FIELDS[where] and value is not None
    ]


def _assigned(envelope: Mapping[str, Any], asked: Assignment, job: PrepJob) -> list[str]:
    """Whether it answers what this attempt was asked for, apart from the sources."""
    same: dict[str, tuple[object, object]] = {
        "assignment_of_another_job": (
            (asked.job_id, asked.attempt, asked.phase, asked.occurrence_id),
            (job.job_id, job.attempt, job.phase, job.meeting_id),
        ),
        "assignment_of_another_schedule": (
            (asked.schedule_revision, asked.schedule_digest),
            (job.schedule_revision, job.schedule_digest),
        ),
        "wrong_run": (envelope["run_id"], asked.run_id),
        "wrong_project": (envelope["project_id"], asked.project_id),
        "wrong_roster_receipt": (
            (envelope["roster_receipt_id"], envelope["roster_receipt_sha256"]),
            (asked.roster_receipt_id, asked.roster_receipt_sha256),
        ),
        "wrong_synthesis_revision": (envelope["synthesis_revision"], asked.synthesis_revision),
    }
    reasons = [reason for reason, (said, true) in same.items() if not _same(said, true)]
    if not _is_text(envelope["fixture_id"]):
        reasons.append("no_fixture")
    if envelope["reason"] is not None and not isinstance(envelope["reason"], str):
        reasons.append("reason_is_no_text")
    prior, true_prior = envelope["prior_prep"], asked.prior
    if prior is None:
        if true_prior is not None and envelope["result_kind"] not in _NO_WRITE:
            reasons.append("prior_prep_not_named")
        return reasons
    if true_prior is None:
        return [*reasons, "prior_prep_unknown"]
    for name in sorted(_FIELDS["prior_prep"]):
        said = prior[name]
        if name == "source_cutoff_at" and said is not None:
            said = _at(said)
        if not _same(said, getattr(true_prior, name)):
            reasons.append(f"wrong_prior:{name}")
    return reasons


def _bound(
    envelope: Mapping[str, Any],
    job: PrepJob,
    entry: RosterEntry,
    roster_receipts: Collection[str],
    now: datetime,
) -> list[str]:
    """Whether this is the answer to exactly this claim on exactly this Meeting."""
    attempt = envelope["attempt"]
    same: dict[str, tuple[object, object]] = {
        "wrong_occurrence": (envelope["occurrence_id"], entry.meeting_id),
        "job_of_another_occurrence": (job.meeting_id, entry.meeting_id),
        "wrong_series": (envelope["series_id"], entry.meeting_series_id),
        "wrong_occurrence_version": (envelope["occurrence_version"], entry.version),
        "wrong_schedule_revision": (envelope["schedule_revision"], job.schedule_revision),
        "schedule_moved": (job.schedule_digest, entry.schedule_digest()),
        "wrong_start": (_at(envelope["start_at"]), entry.start_at),
        "wrong_end": (
            None if envelope["end_at"] is None else _at(envelope["end_at"]),
            entry.end_at,
        ),
        "wrong_zone": (envelope["zone"], entry.timezone_name),
        "wrong_job": (envelope["job_id"], job.job_id),
        "wrong_phase": (envelope["phase"], job.phase.value),
        "wrong_attempt": (
            (attempt["number"], attempt["claim_token"]),
            (job.attempt, job.claim_token),
        ),
        "claim_not_live": (job.state, JobState.CLAIMED),
        "wrong_deadline": (
            (_at(envelope["deadline_native_at"]), _at(envelope["deadline_device_at"])),
            (job.native_deadline, job.device_deadline),
        ),
        "not_eligible": ((envelope["eligibility"], envelope["disposition"]), (True, "eligible")),
    }
    if envelope["result_kind"] in _NO_WRITE:
        del same["not_eligible"]
    reasons = [reason for reason, (said, true) in same.items() if not _same(said, true)]
    if envelope["roster_receipt_sha256"] not in roster_receipts:
        reasons.append("unknown_roster_receipt")
    if _at(envelope["observed_at"]) > now:
        reasons.append("observed_in_the_future")
    if job.start_at <= now:
        reasons.append("started")
    return reasons


def _covered(
    envelope: Mapping[str, Any], asked: Assignment, cutoff: datetime, now: datetime
) -> list[str]:
    """Whether every lane asked for was read as asked, to its end, up to the cutoff."""
    coverage = envelope["source_coverage"]
    lanes: Sequence[Mapping[str, Any]] = coverage["lanes"]
    ids = [lane["lane_id"] for lane in lanes]
    named = coverage["required_lanes"]
    assigned = {lane.lane_id: lane for lane in asked.lanes}
    required = {lane.lane_id for lane in asked.lanes if lane.required}
    reasons = [f"missing_lane:{lane}" for lane in sorted(required - set(ids))]
    reasons += [f"lane_not_assigned:{lane}" for lane in sorted(set(ids) - assigned.keys())]
    if not isinstance(named, list) or sorted(named) != sorted(required):
        reasons.append("other_required_lanes")
    if not named:
        reasons.append("no_required_lane")
    if len(ids) != len(set(ids)):
        reasons.append("a_lane_twice")
    if cutoff > now:
        reasons.append("cutoff_in_the_future")
    if _at(envelope["observed_at"]) > cutoff:
        reasons.append("cutoff_before_the_roster")
    if coverage["controlling_source_currentness"] != "current":
        reasons.append("controlling_source_not_current")
    for lane in lanes:
        name = lane["lane_id"]
        if lane["required"] is not (name in required):
            reasons.append(f"lane_label:{name}")
        checked = _at(lane["checked_at"])
        end = _at(lane["coverage_end_at"])
        start = None if lane["coverage_start_at"] is None else _at(lane["coverage_start_at"])
        if checked > now:
            reasons.append(f"checked_in_the_future:{name}")
        if end > checked:
            reasons.append(f"covered_past_its_check:{name}")
        if start is not None and start >= end:
            reasons.append(f"covered_backwards:{name}")
        if type(lane["terminal_complete"]) is not bool or not isinstance(lane["gaps"], list):
            reasons.append(f"unclear_completeness:{name}")
        if (ask := assigned.get(name)) is not None:
            if not _same(lane["source_scope_id"], ask.source_scope_id):
                reasons.append(f"another_scope:{name}")
            if not _same(lane["query_or_read_descriptor"], ask.query_or_read_descriptor):
                reasons.append(f"read_otherwise:{name}")
            asked_from = ask.coverage_start_at
            if (start is None) is not (asked_from is None):
                # A lane without a start is one that was to be read over all dates.
                reasons.append(
                    f"no_coverage_start:{name}" if start is None else f"not_all_dates:{name}"
                )
            elif ask.required and start is not None and asked_from and start > asked_from:
                reasons.append(f"not_covered_from_the_start:{name}")
        refs = [(ref["fictional_source_id"]) for ref in lane["source_refs"]]
        if len(refs) != len(set(refs)):
            reasons.append(f"ambiguous_source:{name}")
        for ref in lane["source_refs"]:
            for part in ("fictional_source_id", "version", "locator"):
                if not _is_text(ref[part]):
                    reasons.append(f"source_without_{part}:{name}")
            if not _is_digest(ref["content_sha256"]):
                reasons.append(f"source_without_digest:{name}")
            if not (ref["event_at"] is None or _is_moment(ref["event_at"])):
                reasons.append(f"event_at_is_no_moment:{name}")
            if _at(ref["available_at"]) > cutoff:
                reasons.append(f"source_after_the_cutoff:{name}")
            if _at(ref["available_at"]) > checked:
                reasons.append(f"source_after_its_check:{name}")
        if name not in required:
            continue
        if lane["terminal_complete"] is not True or lane["gaps"]:
            reasons.append(f"lane_incomplete:{name}")
        if checked < cutoff:
            reasons.append(f"checked_before_the_cutoff:{name}")
        if end < cutoff:
            reasons.append(f"not_covered_to_the_cutoff:{name}")
    if coverage["manifest_sha256"] != manifest_digest(coverage):
        reasons.append("source_manifest_mismatch")
    if coverage["coverage_receipt_sha256"] != coverage_receipt(envelope):
        reasons.append("coverage_receipt_mismatch")
    return reasons


def _prior(
    envelope: Mapping[str, Any],
    job: PrepJob,
    head: NativePrepVersion | None,
    initial: PrepJob | None,
    cutoff: datetime,
) -> list[str]:
    """Whether the prep that this one follows is the current one, and the one it names."""
    prior = envelope["prior_prep"]
    if job.phase is Phase.INITIAL:
        if prior is None:
            return [] if head is None else ["prior_prep_not_named"]
        if head is None:
            return ["prior_prep_unknown"]
        first = (prior["occurrence_id"], prior["prep_version"], prior["body_sha256"])
        current = (job.meeting_id, head.version, _text(head))
        return [] if _same(first, current) else ["wrong_prior_prep"]
    if prior is None or initial is None or initial.state is not JobState.VERIFIED:
        return ["no_verified_first_prep"]
    reasons = []
    if (head and (head.version, _text(head))) != (initial.prep_version, initial.body_sha256):
        reasons.append("prior_prep_is_not_current")
    named = (
        prior["occurrence_id"],
        prior["prep_version"],
        prior["body_sha256"],
        prior["receipt_sha256"],
        _at(prior["source_cutoff_at"]),
    )
    true = (
        initial.meeting_id,
        initial.prep_version,
        initial.body_sha256,
        initial.coverage_receipt,
        initial.evidence_cutoff,
    )
    if not _same(named, true):
        reasons.append("wrong_prior_prep")
    if initial.evidence_cutoff is None or cutoff <= initial.evidence_cutoff:
        reasons.append("cutoff_not_after_the_first")
    return reasons


def _text(head: NativePrepVersion) -> str:
    """Of the text as stored. A store that keeps what it is given has one digest for both."""
    return head.body_sha256 or head.digest


def _brief(
    envelope: Mapping[str, Any],
    body: bytes | None,
    layout: LayoutCheck | None,
    items: ItemCheck | None,
) -> list[str]:
    brief = envelope["brief"]
    if brief is None:
        return ["no_brief"]
    if envelope["result_kind"] == "verified_no_change":
        # It names the brief that still stands and brings none.
        prior = envelope["prior_prep"] or {}
        if brief["body_sha256"] != prior.get("body_sha256"):
            return ["no_change_with_another_brief"]
        return [] if body is None else ["no_change_with_a_brief"]
    if body is None:
        return ["brief_not_found"]
    try:
        text = body.decode()
    except UnicodeDecodeError:
        return ["brief_not_utf8"]
    if not text.strip():
        return ["brief_empty"]
    if _sha(body) != brief["body_sha256"]:
        return ["brief_is_another"]
    reasons = []
    if has_codes(text):
        if layout is None or layout.brief_sha256 != brief["body_sha256"]:
            reasons.append("layout_not_checked")
        else:
            reasons += [f"layout:{reason}" for reason in layout.reasons]
    # With or without codes: what it says of tracked items was held to the register.
    if items is None or items.brief_sha256 != brief["body_sha256"]:
        return [*reasons, "items_not_checked"]
    return reasons + [f"items:{reason}" for reason in items.reasons]


def _dependencies(coverage: Mapping[str, Any]) -> tuple[DependencyCheck, ...]:
    """Each lane, and each source by all that can matter in it: not by its wording alone."""
    checks = []
    for lane in coverage["lanes"]:
        name = lane["lane_id"]
        scope = [lane["source_scope_id"], lane["query_or_read_descriptor"]]
        checks.append(DependencyCheck(f"lane:{name}", _sha(canonical(scope))))
        for ref in lane["source_refs"]:
            said = (ref["version"], [ref["content_sha256"], ref["locator"]], ref.get("authority"))
            # Three digests, so that a later check can tell which of the three is another.
            version = ".".join(_sha(canonical(part)) for part in said)
            checks.append(DependencyCheck(f"{name}/{ref['fictional_source_id']}", version))
    return tuple(checks)


def _authority(coverage: Mapping[str, Any], known: Mapping[str, str | None]) -> list[str]:
    """What is said of a source's standing: a known word, and never without a new version."""
    reasons = []
    for lane in coverage["lanes"]:
        for ref in lane["source_refs"]:
            key, says = f"{lane['lane_id']}/{ref['fictional_source_id']}", ref.get("authority")
            if says is not None and says not in AUTHORITIES:
                reasons.append(f"unknown_authority:{key}")
            before = (known.get(key) or "").split(".")
            same_version = before[0] == _sha(canonical(ref["version"]))
            if says == "withdrawn" and (key not in known or same_version):
                reasons.append(f"withdrawn_without_a_new_version:{key}")
            elif same_version and before[-1] != _sha(canonical(says)):
                reasons.append(f"authority_changed_without_a_new_version:{key}")
    return reasons
