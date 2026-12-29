"""MPI-DDEP I03: the shared envelope against the real job, Meeting and prep.

Everything is invented. The job comes out of the real dispatcher, and what is accepted goes
through its real commit.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from my_pa.application.prep_dispatch import CommitOutcome, NativePrepVersion
from my_pa.application.prep_handoff import (
    Accepted,
    AssignedLane,
    Assignment,
    NoWrite,
    Refused,
    canonical,
    check_handoff,
)
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.domain.meeting.refresh_result import RefreshResult
from tests.ddep_integration.assignments import assignment_for
from tests.ddep_integration.envelopes import (
    ROSTER_RECEIPT,
    Ref,
    envelope_for,
    newer,
    reseal,
    sha,
    spoiled,
)
from tests.ddep_integration.open_items import held_to
from tests.ddep_integration.reader import nothing_but_form
from tests.unit.test_prep_dispatch import FRIDAY_NOON, MINUTE, MONDAY_8, World, meeting

BRIEF = "## Decisions\n- Budget is $750k for package A [cmsg_a1 | email_Crane_Alice_01/08/27]\n"
LOG = Ref("log-1", "v1", FRIDAY_NOON)
MAIL = Ref("mail-1", "v1", FRIDAY_NOON)
LANES = {"project_log": (LOG,), "mail": (MAIL,)}


PROJECT = "prj_" + "5" * 32
PRIMARY = "synthetic-primary-notebook-1"


class Asked(World):
    """The dispatcher's side: it freezes what each attempt was asked for when it is claimed."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: dict[tuple[str, int], Assignment] = {}

    def freeze(self, job: PrepJob, project: str | None = None, primary: str | None = None) -> None:
        assert (job.job_id, job.attempt) not in self.asked
        prior = self.job(1) if job.phase is Phase.REFRESH else None
        self.asked[(job.job_id, job.attempt)] = assignment_for(
            job, project=project, prior=prior, primary=primary
        )


def ask(
    world: Asked,
    job: PrepJob,
    envelope: dict[str, Any],
    body: str | None = BRIEF,
    entry: RosterEntry | None = None,
    assignment: Assignment | None = None,
    compared: RefreshResult | None = None,
) -> Accepted | NoWrite | Refused:
    entry = entry or world.source.rows[job.meeting_id]
    history = world.native.history(job.meeting_id)
    initial = world.job(1) if job.phase is Phase.REFRESH else None
    return check_handoff(
        envelope,
        assignment=assignment or world.asked[(job.job_id, job.attempt)],
        job=job,
        entry=entry,
        head=history[-1] if history else None,
        initial=initial,
        roster_receipts={ROSTER_RECEIPT},
        now=world.clock.now,
        body=None if body is None else body.encode(),
        compared=compared,
        items=None if body is None else held_to(body, None, entry.timezone_name, entry.start_at),
    )


def first(project: str | None = None) -> tuple[Asked, PrepJob, dict[str, Any]]:
    world = Asked()
    job = world.claimed()
    world.freeze(job, project)
    world.clock.now += 30 * MINUTE
    entry = world.source.rows[job.meeting_id]
    now = world.clock.now
    return world, job, envelope_for(job, entry, now=now, lanes=LANES, body=BRIEF, project=project)


def refresh(
    lanes: dict[str, tuple[Ref, ...]] = LANES,
    body: str | None = None,
    kind: str | None = None,
    project: str | None = None,
    primary: str | None = None,
) -> tuple[Asked, PrepJob, dict[str, Any]]:
    world, job, envelope = first(project)
    accepted = ask(world, job, envelope)
    assert isinstance(accepted, Accepted) and job.claim_token
    outcome = world.service.commit(job.job_id, job.claim_token, accepted.draft)
    assert outcome is CommitOutcome.VERIFIED
    world.at(MONDAY_8 - 80 * MINUTE)
    again = world.service.claim_next()
    assert again is not None and again.phase is Phase.REFRESH
    world.freeze(again, project, primary)
    world.clock.now += 15 * MINUTE
    entry = world.source.rows[job.meeting_id]
    made = envelope_for(
        again, entry, now=world.clock.now, lanes=lanes, body=body, kind=kind,
        prior=world.job(1), project=project, primary=primary,
    )  # fmt: skip
    return world, again, made


def test_a_matching_first_prep_becomes_a_draft_that_the_real_commit_takes() -> None:
    world, job, envelope = first()
    accepted = ask(world, job, envelope)
    assert isinstance(accepted, Accepted)
    assert accepted.envelope_sha256 == hashlib.sha256(canonical(envelope)).hexdigest()
    assert job.claim_token is not None
    outcome = world.service.commit(job.job_id, job.claim_token, accepted.draft)
    assert outcome is CommitOutcome.VERIFIED
    done = world.job(1)
    assert (done.prep_version, done.body_sha256) == (1, sha(BRIEF))
    assert done.coverage_receipt == envelope["source_coverage"]["coverage_receipt_sha256"]
    assert done.evidence_cutoff == datetime.fromisoformat(envelope["cutoff_at"])


def test_a_meeting_that_moved_after_the_check_is_still_refused_by_the_commit() -> None:
    world, job, envelope = first()
    accepted = ask(world, job, envelope)
    assert isinstance(accepted, Accepted) and job.claim_token
    entry = world.source.rows[job.meeting_id]
    world.source.put(replace(entry, start_at=entry.start_at + 30 * MINUTE, version=2))
    outcome = world.service.commit(job.job_id, job.claim_token, accepted.draft)
    assert outcome is CommitOutcome.SOURCE_CHANGED and world.native.sent == []


FUTURE = (MONDAY_8 + timedelta(days=1)).isoformat()
LONG_AGO = (FRIDAY_NOON - timedelta(days=9)).isoformat()
LANE = ("source_coverage", "lanes", 0)
WRONG: list[tuple[str, tuple[str | int, ...], object, bool]] = [
    # reason, where, what it says instead, whether the receipts are computed again
    ("not_a_synthetic_handoff", ("schema",), "another", False),
    ("not_a_synthetic_handoff", ("synthetic",), False, False),
    ("wrong_occurrence", ("occurrence_id",), "mtg_" + "9" * 32, True),
    ("wrong_series", ("series_id",), "mser_1", False),
    ("wrong_occurrence_version", ("occurrence_version",), 2, False),
    ("wrong_schedule_revision", ("schedule_revision",), 2, False),
    ("wrong_start", ("start_at",), FUTURE, False),
    ("wrong_end", ("end_at",), None, False),
    ("wrong_zone", ("zone",), "UTC", False),
    ("wrong_job", ("job_id",), "pdj_" + "9" * 32, True),
    ("wrong_phase", ("phase",), "refresh", True),
    ("wrong_attempt", ("attempt", "number"), 2, False),
    ("wrong_attempt", ("attempt", "claim_token"), "token-9", False),
    ("wrong_deadline", ("deadline_native_at",), FUTURE, False),
    ("wrong_deadline", ("deadline_device_at",), FUTURE, False),
    ("not_eligible", ("eligibility",), False, False),
    ("not_eligible", ("disposition",), "excluded_series", False),
    ("unknown_roster_receipt", ("roster_receipt_sha256",), "0" * 64, False),
    ("observed_in_the_future", ("observed_at",), FUTURE, False),
    ("cutoff_before_the_roster", ("observed_at",), FUTURE, False),
    ("cutoff_in_the_future", ("cutoff_at",), FUTURE, True),
    ("result_of_another_phase", ("result_kind",), "material_delta", False),
    ("prior_prep_unknown", ("prior_prep",), {"prep_version": 1}, False),
    ("no_brief", ("brief",), None, False),
    ("brief_is_another", ("brief", "body_sha256"), "0" * 64, False),
    ("controlling_source_not_current", ("source_coverage", "controlling_source_currentness"),
     "unknown", True),
    ("source_manifest_mismatch", ("source_coverage", "manifest_sha256"), "0" * 64, False),
    ("coverage_receipt_mismatch", ("source_coverage", "coverage_receipt_sha256"), "0" * 64, False),
    ("missing_lane:mail", ("source_coverage", "lanes", 1, "lane_id"), "other", True),
    ("a_lane_twice", ("source_coverage", "lanes", 1, "lane_id"), "project_log", True),
    ("no_required_lane", ("source_coverage", "required_lanes"), [], True),
    ("lane_label:project_log", (*LANE, "required"), False, True),
    ("lane_incomplete:project_log", (*LANE, "terminal_complete"), False, True),
    ("lane_incomplete:project_log", (*LANE, "gaps"), ["page 2 not read"], True),
    ("checked_in_the_future:project_log", (*LANE, "checked_at"), FUTURE, True),
    ("checked_before_the_cutoff:project_log", (*LANE, "checked_at"), LONG_AGO, True),
    ("not_covered_to_the_cutoff:project_log", (*LANE, "coverage_end_at"), LONG_AGO, True),
    ("source_after_the_cutoff:project_log", (*LANE, "source_refs", 0, "available_at"),
     FUTURE, True),
    ("malformed", ("cutoff_at",), "yesterday", False),
    ("malformed", ("cutoff_at",), "2027-01-11T06:00:00", False),
    ("malformed", ("cutoff_at",), "2027-01-11T06:00:00-05:00", False),
    ("malformed", ("source_coverage",), None, False),
]  # fmt: skip


@pytest.mark.parametrize(("reason", "where", "says", "sealed"), WRONG)
def test_one_wrong_thing_is_refused_by_its_own_name(
    reason: str, where: tuple[str | int, ...], says: object, sealed: bool
) -> None:
    world, job, envelope = first()
    wrong = spoiled(envelope, *where, to=says)
    answer = ask(world, job, reseal(wrong) if sealed else wrong)
    assert isinstance(answer, Refused) and reason in answer.reasons, answer
    assert world.native.sent == []


@pytest.mark.parametrize("key", sorted(first()[2]))
def test_no_part_of_the_envelope_may_be_left_out(key: str) -> None:
    world, job, envelope = first()
    del envelope[key]
    assert ask(world, job, envelope) == Refused((f"missing:{key}",))


@pytest.mark.parametrize(
    ("reason", "spoil"),
    [
        ("claim_not_live", lambda job, now: replace(job, state=JobState.PLANNED)),
        ("schedule_moved", lambda job, now: replace(job, schedule_digest="0" * 64)),
        ("started", lambda job, now: replace(job, start_at=now)),
    ],
)
def test_a_job_that_is_no_longer_the_one_is_refused(
    reason: str, spoil: Callable[[PrepJob, datetime], PrepJob]
) -> None:
    world, job, envelope = first()
    answer = ask(world, spoil(job, world.clock.now), envelope)
    assert isinstance(answer, Refused) and reason in answer.reasons


def test_a_job_of_another_meeting_is_refused() -> None:
    world, job, envelope = first()
    answer = ask(world, job, envelope, entry=meeting(9))
    assert isinstance(answer, Refused)
    assert {"wrong_occurrence", "job_of_another_occurrence"} <= set(answer.reasons)


@pytest.mark.parametrize(
    ("body", "reason"), [(None, "brief_not_found"), (BRIEF + "x", "brief_is_another")]
)
def test_the_brief_is_read_and_compared_byte_for_byte(body: str | None, reason: str) -> None:
    world, job, envelope = first()
    assert ask(world, job, envelope, body) == Refused((reason,))


def test_an_empty_brief_is_none() -> None:
    world, job, envelope = first()
    envelope["brief"]["body_sha256"] = sha(" \n")
    assert ask(world, job, envelope, " \n") == Refused(("brief_empty",))


@pytest.mark.parametrize("kind", ["held", "late", "cancelled", "superseded"])
def test_a_result_that_writes_nothing_says_why_and_brings_no_brief(kind: str) -> None:
    world, job, envelope = first()
    says = {**envelope, "result_kind": kind, "brief": None, "reason": "a synthetic reason"}
    assert ask(world, job, says, None) == NoWrite(kind, "a synthetic reason")
    answer = ask(world, job, {**says, "reason": None}, None)
    assert answer == Refused(("no_reason",))
    answer = ask(world, job, says, BRIEF)
    assert answer == Refused(("a_brief_with_no_write_asked_for",))


# ------------------------------------------------------------------ the refresh


def test_no_change_is_accepted_when_every_source_is_as_it_was_and_sends_nothing() -> None:
    world, job, envelope = refresh()
    accepted = ask(world, job, envelope, None)
    assert isinstance(accepted, Accepted) and job.claim_token
    sent = list(world.native.sent)
    outcome = world.service.commit(job.job_id, job.claim_token, accepted.draft)
    assert (outcome, world.native.sent) == (CommitOutcome.NO_CHANGE, sent)
    done = world.job(1, Phase.REFRESH)
    assert (done.body_sha256, done.prep_version) == (sha(BRIEF), 1)


CHANGED: dict[str, dict[str, tuple[Ref, ...]]] = {
    "new_version": {**LANES, "mail": (newer(MAIL, version="v2"),)},
    "new_content": {**LANES, "mail": (newer(MAIL, content="content-2"),)},
    "another_place": {**LANES, "mail": (newer(MAIL, locator="item-2"),)},
    "another_authority": {**LANES, "mail": (newer(MAIL, version="v2", authority="superseded"),)},
    "withdrawn": {**LANES, "mail": (newer(MAIL, version="v2", authority="withdrawn"),)},
    # Written long before the first prep, and added to the source only since.
    "old_fact_added_late": {
        **LANES,
        "mail": (
            MAIL,
            Ref("mail-0", "v1", MONDAY_8 - 120 * MINUTE, event_at=FRIDAY_NOON - 9999 * MINUTE),
        ),
    },
}


@pytest.mark.parametrize("change", CHANGED)
def test_no_change_is_refused_when_any_source_differs(change: str) -> None:
    world, job, envelope = refresh(CHANGED[change])
    assert ask(world, job, envelope, None) == Refused(("no_change_but_a_source_differs",))


@pytest.mark.parametrize("change", CHANGED)
def test_a_difference_that_the_reader_found_to_be_no_change_is_kept_apart(change: str) -> None:
    """One result all the way: the envelope and the job say "no change", and the job of what."""
    world, job, envelope = refresh(CHANGED[change])
    compared = nothing_but_form(envelope, world.job(1))
    accepted = ask(world, job, envelope, None, compared=compared)
    assert isinstance(accepted, Accepted) and accepted.draft.reviewed and job.claim_token
    assert (accepted.draft.result_kind, accepted.draft.digest) == ("verified_no_change", None)
    sent = list(world.native.sent)
    outcome = world.service.commit(job.job_id, job.claim_token, accepted.draft)
    assert outcome is CommitOutcome.REVIEWED_UNCHANGED and world.native.sent == sent
    done = world.job(1, Phase.REFRESH)
    assert done.changed_sources and done.result_kind == "verified_no_change"


@pytest.mark.parametrize("change", CHANGED)
def test_a_change_with_the_brief_that_still_stands_contradicts_itself(change: str) -> None:
    world, job, envelope = refresh(CHANGED[change], BRIEF)
    assert ask(world, job, envelope, BRIEF) == Refused(("material_change_without_an_update",))


def test_the_envelope_says_what_the_comparison_found_and_of_the_same_prep() -> None:
    text = BRIEF.replace("$750k", "$870k")
    world, job, envelope = refresh(CHANGED["new_version"], text)
    said = nothing_but_form(envelope, world.job(1))
    for compared, reason in (
        (said, "another_result_than_compared"),
        (replace(said, occurrence_id="mtg_other"), "compared_for_another_occurrence"),
        (replace(said, prior_body_sha256="0" * 64), "compared_with_another_prep"),
    ):
        answer = ask(world, job, envelope, text, compared=compared)
        assert isinstance(answer, Refused) and reason in answer.reasons
    # A difference that the comparison does not know of is not covered by it.
    world, job, envelope = refresh(CHANGED["new_version"])
    blind = replace(nothing_but_form(envelope, world.job(1)), changes={}, set_aside={})
    assert ask(world, job, envelope, None, compared=blind) == Refused(
        ("no_change_but_a_source_differs",)
    )


def test_a_draft_that_is_called_one_thing_and_asks_for_another_is_not_committed() -> None:
    text = BRIEF.replace("$750k", "$870k")
    world, job, envelope = refresh(CHANGED["new_version"], text)
    accepted = ask(world, job, envelope, text)
    assert isinstance(accepted, Accepted) and job.claim_token
    sent = list(world.native.sent)
    for wrong in ({"result_kind": "verified_no_change"}, {"material": False}, {"digest": None}):
        draft = replace(accepted.draft, **wrong)  # type: ignore[arg-type]
        assert world.service.commit(job.job_id, job.claim_token, draft) is CommitOutcome.REFUSED
    assert world.native.sent == sent


def test_a_new_text_after_a_change_is_written_as_the_next_version() -> None:
    text = BRIEF.replace("$750k", "$870k")
    world, job, envelope = refresh(CHANGED["new_version"], text)
    accepted = ask(world, job, envelope, text)
    assert isinstance(accepted, Accepted) and job.claim_token
    outcome = world.service.commit(job.job_id, job.claim_token, accepted.draft)
    assert outcome is CommitOutcome.VERIFIED
    assert world.job(1, Phase.REFRESH).prep_version == 2


@pytest.mark.parametrize("body", [None, BRIEF, BRIEF + "- More\n"])
def test_a_source_that_is_silently_gone_is_never_taken_for_read(body: str | None) -> None:
    world, job, envelope = refresh({"project_log": (LOG,)}, body)
    answer = ask(world, job, envelope, body)
    assert isinstance(answer, Refused) and "a_known_source_is_gone" in answer.reasons


def test_a_new_text_that_no_source_explains_is_refused() -> None:
    world, job, envelope = refresh(LANES, BRIEF + "- More\n")
    answer = ask(world, job, envelope, BRIEF + "- More\n")
    assert answer == Refused(("a_change_that_no_source_shows",))


@pytest.mark.parametrize(
    ("field", "says"),
    [
        ("occurrence_id", "mtg_" + "9" * 32), ("prep_version", 2), ("body_sha256", "0" * 64),
        ("receipt_sha256", "0" * 64), ("source_cutoff_at", FRIDAY_NOON.isoformat()),
    ],
)  # fmt: skip
def test_the_earlier_prep_is_named_exactly(field: str, says: object) -> None:
    world, job, envelope = refresh()
    answer = ask(world, job, spoiled(envelope, "prior_prep", field, to=says), None)
    assert isinstance(answer, Refused) and "wrong_prior_prep" in answer.reasons


def test_a_refresh_from_no_later_evidence_than_the_first_prep_is_refused() -> None:
    world, job, _ = refresh()
    entry, before = world.source.rows[job.meeting_id], world.job(1)
    assert before.evidence_cutoff is not None
    stale = envelope_for(
        job, entry, now=world.clock.now, lanes=LANES, prior=before, cutoff=before.evidence_cutoff
    )
    answer = ask(world, job, stale, None)
    assert isinstance(answer, Refused) and "cutoff_not_after_the_first" in answer.reasons


def test_a_prep_that_somebody_else_wrote_since_is_not_refreshed_over() -> None:
    world, job, envelope = refresh()
    world.native.versions[job.meeting_id].append(NativePrepVersion(2, "0" * 64, world.clock.now))
    answer = ask(world, job, envelope, None)
    assert isinstance(answer, Refused) and "prior_prep_is_not_current" in answer.reasons


def test_the_encoding_is_the_declared_one() -> None:
    assert canonical({"b": 1, "a": "é"}) == b'{"a":"\xc3\xa9","b":1}'
    with pytest.raises(ValueError, match="JSON"):
        canonical(float("nan"))
    assert json.loads(canonical(first()[2])) == first()[2]


def test_a_source_that_came_after_its_lane_was_read_is_refused_in_an_optional_lane_too() -> None:
    """A required lane is read after the cutoff; an optional one need not be."""
    world, job, envelope = first()
    lanes = envelope["source_coverage"]["lanes"]
    cutoff = datetime.fromisoformat(envelope["cutoff_at"])
    extra = copy.deepcopy(lanes[0])
    extra |= {"lane_id": "optional", "required": False}
    extra["checked_at"] = (cutoff - 20 * MINUTE).isoformat()
    extra["coverage_end_at"] = extra["checked_at"]
    extra["source_refs"][0]["available_at"] = (cutoff - 30 * MINUTE).isoformat()
    lanes.append(extra)
    # A lane that nobody asked for is refused; asked for as an optional one it is read.
    assert ask(world, job, reseal(envelope)) == Refused(("lane_not_assigned:optional",))
    asked = world.asked[(job.job_id, job.attempt)]
    optional = replace(asked.lanes[0], lane_id="optional", required=False)
    asked = replace(asked, lanes=(*asked.lanes, optional))
    assert isinstance(ask(world, job, envelope, assignment=asked), Accepted)
    extra["source_refs"][0]["available_at"] = (cutoff - 10 * MINUTE).isoformat()
    answer = ask(world, job, reseal(envelope), assignment=asked)
    assert answer == Refused(("source_after_its_check:optional",))


# ------------------------------------------------------------------ what was asked


REF = (*LANE, "source_refs", 0)
CUTOFF = first()[2]["cutoff_at"]
NOT_AS_ASKED: list[tuple[str, tuple[str | int, ...], object]] = [
    ("wrong_run", ("run_id",), "synthetic-run-9"),
    ("wrong_project", ("project_id",), PROJECT),
    ("wrong_roster_receipt", ("roster_receipt_id",), "synthetic-roster-other"),
    ("wrong_synthesis_revision", ("synthesis_revision",), 2),
    ("wrong_synthesis_revision", ("synthesis_revision",), True),
    ("wrong_occurrence_version", ("occurrence_version",), 1.0),
    ("wrong_attempt", ("attempt", "number"), True),
    ("no_fixture", ("fixture_id",), " "),
    ("reason_is_no_text", ("reason",), {"a": 1}),
    ("other_required_lanes", ("source_coverage", "required_lanes"), ["project_log", "mail"]),
    ("another_scope:project_log", (*LANE, "source_scope_id"), "fictional-another-project"),
    ("read_otherwise:project_log", (*LANE, "query_or_read_descriptor"), "the first page"),
    ("not_covered_from_the_start:project_log", (*LANE, "coverage_start_at"), CUTOFF),
    ("covered_past_its_check:project_log", (*LANE, "coverage_end_at"), FUTURE),
    ("covered_backwards:project_log", (*LANE, "coverage_start_at"), FUTURE),
    ("unclear_completeness:project_log", (*LANE, "gaps"), None),
    ("unclear_completeness:project_log", (*LANE, "terminal_complete"), 1),
    ("source_without_fictional_source_id:project_log", (*REF, "fictional_source_id"), ""),
    ("source_without_version:project_log", (*REF, "version"), 1),
    ("source_without_locator:project_log", (*REF, "locator"), None),
    ("source_without_digest:project_log", (*REF, "content_sha256"), "A" * 64),
    ("source_without_digest:project_log", (*REF, "content_sha256"), "a" * 64 + "\n"),
    ("event_at_is_no_moment:project_log", (*REF, "event_at"), "2027-01-08"),
    ("event_at_is_no_moment:project_log", (*REF, "event_at"), 1799000000),
    ("unknown_authority:project_log/log-1", (*REF, "authority"), "banana"),
    ("withdrawn_without_a_new_version:project_log/log-1", (*REF, "authority"), "withdrawn"),
    ("unchecked_field:envelope.tool_versions", ("tool_versions",), {"renderer": None}),
    ("unchecked_field:brief.html", ("brief", "html"), {"sha256": "0" * 64}),
    ("unchecked_field:brief.path", ("brief", "path"), "brief.md"),
    ("unchecked_field:attempt.host", ("attempt", "host"), "x"),
    ("unchecked_field:source_coverage.topics", ("source_coverage", "topics"), []),
    ("unchecked_field:lane.count", (*LANE, "count"), 0),
    ("unchecked_field:source_ref.quote", (*REF, "quote"), "x"),
]


@pytest.mark.parametrize(("reason", "where", "says"), NOT_AS_ASKED)
def test_what_was_not_asked_for_or_is_not_checked_is_refused(
    reason: str, where: tuple[str | int, ...], says: object
) -> None:
    world, job, envelope = first()
    answer = ask(world, job, reseal(spoiled(envelope, *where, to=says)))
    assert isinstance(answer, Refused) and reason in answer.reasons, answer


def test_a_null_claims_nothing_and_an_event_may_be_planned_or_unknown() -> None:
    world, job, envelope = first()
    envelope["brief"] |= {"html_sha256": None, "entry_count": None}
    refs = envelope["source_coverage"]["lanes"][0]["source_refs"]
    refs[0]["event_at"] = FUTURE
    assert isinstance(ask(world, job, reseal(envelope)), Accepted)
    refs[0]["event_at"] = None
    assert isinstance(ask(world, job, reseal(envelope)), Accepted)


def without_mail(envelope: dict[str, Any]) -> dict[str, Any]:
    """As a worker would that never read it and says nothing of it: all receipts agree."""
    coverage = envelope["source_coverage"]
    coverage["required_lanes"].remove("mail")
    coverage["lanes"] = [lane for lane in coverage["lanes"] if lane["lane_id"] != "mail"]
    return reseal(envelope)


def test_a_lane_that_was_left_out_is_missed_in_either_phase() -> None:
    world, job, envelope = first()
    answer = ask(world, job, without_mail(envelope))
    assert answer == Refused(("missing_lane:mail", "other_required_lanes"))
    world, job, envelope = refresh({**LANES, "mail": (newer(MAIL, version="v2"),)})
    answer = ask(world, job, without_mail(envelope), None)
    assert isinstance(answer, Refused) and "missing_lane:mail" in answer.reasons


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"job_id": "pdj_" + "9" * 32}, "assignment_of_another_job"),
        ({"attempt": 2}, "assignment_of_another_job"),
        ({"phase": Phase.REFRESH}, "assignment_of_another_job"),
        ({"occurrence_id": "mtg_" + "9" * 32}, "assignment_of_another_job"),
        ({"schedule_revision": 2}, "assignment_of_another_schedule"),
        ({"schedule_digest": "0" * 64}, "assignment_of_another_schedule"),
    ],
)
def test_an_assignment_counts_for_its_own_attempt_only(change: dict[str, Any], reason: str) -> None:
    world, job, envelope = first()
    other = replace(world.asked[(job.job_id, job.attempt)], **change)
    assert ask(world, job, envelope, assignment=other) == Refused((reason,))


def test_an_assignment_without_a_clear_task_cannot_be_made() -> None:
    world, job, _ = first()
    asked = world.asked[(job.job_id, job.attempt)]
    lane = asked.lanes[0]
    for change in (
        {"lanes": ()}, {"lanes": (lane, lane)}, {"lanes": (replace(lane, required=False),)},
        {"run_id": ""}, {"roster_receipt_id": " "}, {"roster_receipt_sha256": "x"},
    ):  # fmt: skip
        with pytest.raises(ValueError, match=r"assign|roster"):
            replace(asked, **change)  # type: ignore[arg-type]
    since = lane.coverage_start_at
    for bad in (("", "s", "d", since), ("a/b", "s", "d", since), ("a", "", "d", since),
                ("a", "s", " ", since), ("a", "s", "d", since.replace(tzinfo=None))):  # fmt: skip
        with pytest.raises(ValueError, match="lane"):
            AssignedLane(*bad)


def test_a_result_that_writes_nothing_is_held_to_its_assignment_too() -> None:
    world, job, envelope = refresh()
    held = {**envelope, "result_kind": "held", "brief": None, "reason": "a synthetic reason"}
    unavailable = {**held, "prior_prep": None, "source_coverage": None}
    assert ask(world, job, unavailable, None) == NoWrite("held", "a synthetic reason")
    wrong = spoiled(held, "prior_prep", "prep_run_id", to="wrong")
    assert ask(world, job, wrong, None) == Refused(("wrong_prior:prep_run_id",))
    assert ask(world, job, {**held, "reason": 1}, None) == Refused(
        ("reason_is_no_text", "no_reason")
    )


def test_a_whole_refresh_of_a_project_with_a_known_primary_notebook_is_written() -> None:
    text = BRIEF.replace("$750k", "$870k")
    world, job, envelope = refresh(CHANGED["new_version"], text, project=PROJECT, primary=PRIMARY)
    prior = envelope["prior_prep"]
    assert (envelope["project_id"], prior["primary_edition_id"]) == (PROJECT, PRIMARY)
    assert world.job(1).edition_id not in (None, PRIMARY)
    for field, says in (
        ("prep_run_id", "wrong"), ("prep_run_id", None), ("primary_edition_id", None),
        ("primary_edition_id", world.job(1).edition_id),
    ):  # fmt: skip
        answer = ask(world, job, spoiled(envelope, "prior_prep", field, to=says), text)
        assert answer == Refused((f"wrong_prior:{field}",))
    assert ask(world, job, {**envelope, "project_id": None}, text) == Refused(("wrong_project",))
    accepted = ask(world, job, envelope, text)
    assert isinstance(accepted, Accepted) and job.claim_token
    outcome = world.service.commit(job.job_id, job.claim_token, accepted.draft)
    assert outcome is CommitOutcome.VERIFIED and world.job(1, Phase.REFRESH).prep_version == 2


def test_a_primary_that_nobody_knows_is_not_named() -> None:
    world, job, envelope = refresh()
    wrong = spoiled(envelope, "prior_prep", "primary_edition_id", to=world.job(1).edition_id)
    assert ask(world, job, wrong, None) == Refused(("wrong_prior:primary_edition_id",))


@pytest.mark.parametrize("says", ["superseded", None, "withdrawn"])
@pytest.mark.parametrize("content", ["content-1", "content-2"])
def test_another_authority_without_a_new_version_is_refused(says: str | None, content: str) -> None:
    text = BRIEF.replace("$750k", "$870k")
    world, job, envelope = refresh({**LANES, "mail": (newer(MAIL, content=content),)}, text)
    envelope["source_coverage"]["lanes"][1]["source_refs"][0]["authority"] = says
    word = "withdrawn" if says == "withdrawn" else "authority_changed"
    answer = ask(world, job, reseal(envelope), text)
    assert answer == Refused((f"{word}_without_a_new_version:mail/mail-1",))


def test_an_absent_authority_is_the_same_as_null() -> None:
    world, job, envelope = first()
    ref = envelope["source_coverage"]["lanes"][0]["source_refs"][0]
    ref["authority"] = None
    null = ask(world, job, reseal(envelope))
    del ref["authority"]
    absent = ask(world, job, reseal(envelope))
    assert isinstance(null, Accepted) and isinstance(absent, Accepted)
    assert null.draft.dependencies == absent.draft.dependencies


def test_the_stored_fixtures_are_the_bytes_that_the_code_builds() -> None:
    from tests.ddep_integration.fixture_bytes import HERE, built

    assert {path.name: path.read_bytes() for path in HERE.iterdir()} == built()
