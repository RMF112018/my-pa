"""MPI-DDEP 07, K3: may the new notebook step own a series? Asked before it does.

A series that the setting names is only a wish. The new step owns it while its last stored check
passed; until then the older step keeps it, so that a Meeting always has one owner. Every reason
against is stored, not only the first. A prep or a notebook that does not exist yet is no reason;
one that somebody else made is.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final

from my_pa.application.prep_watchdog import release_at
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook_edition import Edition
from my_pa.domain.meeting.prep_dispatch import PrepDispatchPolicy, PrepJob
from my_pa.domain.meeting.prep_roster import Disposition, EligibilityRules, RosterEntry, classify
from my_pa.domain.meeting.prep_write import PrepWriteReceipt

__all__ = ["ComingMeeting", "EnrollmentFacts", "judge_enrollment"]


_LEFT_OUT: Final = frozenset(
    {
        Disposition.CANCELLED,
        Disposition.ALL_DAY,
        Disposition.EXCLUDED,
        Disposition.EXCLUDED_ON_DATE,
        Disposition.NON_BUSINESS_DAY,
    }
)


@dataclass(frozen=True, slots=True)
class ComingMeeting:
    entry: RosterEntry
    #: Why its register could not be read; `None`: it was, also when it is empty or not applicable.
    register_fault: str | None = None
    jobs: Sequence[PrepJob] = ()
    head_version: int = 0
    receipt: PrepWriteReceipt | None = None
    #: The older step has a notebook of it, or may have.
    older_notebook: bool = False
    editions: Sequence[Edition] = ()


@dataclass(frozen=True, slots=True)
class EnrollmentFacts:
    series_id: str
    calendar_complete: bool
    rules: EligibilityRules
    policy: PrepDispatchPolicy
    meetings: Sequence[ComingMeeting]
    #: Why the provider may not be used, and why its attempts' folder may not.
    provider_fault: str | None
    volume_fault: str | None
    #: Of each part that has to run, when it last ended a turn. `None`: never.
    beats: Mapping[str, datetime | None]
    longest_pause: timedelta
    #: The parts that nobody holds: owner, controller, reader. That the worker's own login is
    #: no more than a worker, the running `prep_worker` proves: it is not composed otherwise.
    missing_roles: Collection[str] = ()
    #: Why no real Meeting may be researched (`real_research`).
    approval_fault: str | None = None


def judge_enrollment(facts: EnrollmentFacts, now: datetime) -> tuple[str, ...]:
    """Every reason against, as closed words with ids. None: the series may be owned."""
    reasons = [] if facts.calendar_complete else ["calendar_not_read_completely"]
    planned = [
        one
        for one in facts.meetings
        if one.entry.status is MeetingStatus.SCHEDULED and one.entry.start_at > now
    ]
    if not planned:
        reasons.append("no_coming_meeting")
    # One that gets no prep by the rules is no reason against its series, while others get one.
    answers = _answers(facts, now)
    planned = [one for one in planned if answers[one.entry.meeting_id] not in _LEFT_OUT] or planned
    for one in planned:
        reasons += [f"{why}:{one.entry.meeting_id}" for why in _meeting(one, facts, now)]
    if facts.provider_fault is not None:
        reasons.append(f"provider:{facts.provider_fault}")
    if facts.volume_fault is not None:
        reasons.append(f"volume:{facts.volume_fault}")
    for part, at in sorted(facts.beats.items()):
        if at is None or now - at > facts.longest_pause:
            reasons.append(f"not_running:{part}")
    reasons += [f"nobody_is:{one}" for one in facts.missing_roles]
    if facts.approval_fault is not None:
        reasons.append(facts.approval_fault)
    return tuple(dict.fromkeys(reasons))


def _answers(facts: EnrollmentFacts, now: datetime) -> Mapping[str, Disposition]:
    rules = replace(facts.rules, enrolled_series_ids=frozenset({facts.series_id}))
    return classify([one.entry for one in facts.meetings], rules, now)


def _meeting(one: ComingMeeting, facts: EnrollmentFacts, now: datetime) -> list[str]:
    entry, reasons = one.entry, []
    answer = _answers(facts, now)[entry.meeting_id]
    if answer is not Disposition.ELIGIBLE:
        reasons.append(f"not_eligible_{answer.value}")
    if now >= release_at(entry.start_at, facts.policy.initial) and not (
        # What was begun in time is not too late when the check is made once more.
        one.editions or any(job.attempt for job in one.jobs)
    ):
        reasons.append("too_late_to_plan")
    if one.register_fault is not None:
        reasons.append(f"register_{one.register_fault}")
    if one.head_version and one.receipt is None:
        reasons.append("prep_of_another_writer")
    if one.older_notebook:
        reasons.append("notebook_of_the_older_step")
    if any(edition.state.unsettled for edition in one.editions):
        reasons.append("delivery_not_settled")
    return reasons
