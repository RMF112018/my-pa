"""MPI-DDEP 08: who is woken for a research request, when, and when to stop.

Six researchers and one synthesizer work outside My PA and serve the daily briefing and the
Meetings alike (owner, 2026-12-30). Each is started by an email with a subject of its own and by
nothing else. A request is a folder, and every file in it is written once:

| File | By | Says |
|---|---|---|
| `REQUEST.json` | My PA | what is asked |
| `READING_<ROLE>_<digest>.json` | My PA | all that this role has to read |
| `SUGGEST_<ROLE>.json` | a researcher | ids of what should be read next time |
| `TAKEN_<ROLE>_<N>.json` | the role | attempt N has begun; written before any work |
| `AGAIN_<ROLE>_2.json` | My PA | the first attempt broke off, a second may begin |
| `LANE_<ROLE>.json` | a researcher | its report |
| `CHECK_<ROLE>.json` | My PA | which claims of that report it cannot confirm |
| `SYNTHESIS.json`, `BRIEF.json` | the synthesizer | its result |
| `CLOSED.json` | My PA | nothing more is taken |
| `RESULT.json` | My PA | what became of a result that was handed in, with every reason |

`plan` is pure: it is given the requests, the names in their folders with their times, and the
wakes so far, and says what to do now. A wake is only a hint. One too many starts a run that finds
the work taken and stops; one that is lost is sent again, to that role alone.

**The provider starts 30 runs an hour from emails, over all tasks of the owner.** What is sent stays
below that with room for the daily briefing, and in the hour before it with more.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

from my_pa.domain.meeting.prep_roster import BRIEFING_UNTIL, is_open

__all__ = [
    "ATTEMPTS",
    "BRIEF",
    "CLOSED",
    "KEPT_LONGER",
    "MEETINGS_ONLY",
    "REQUEST",
    "RESULT",
    "SUBJECTS",
    "SYNTHESIS",
    "Act",
    "ActKind",
    "Asked",
    "ExchangePolicy",
    "FolderError",
    "OpenRequest",
    "Role",
    "Wake",
    "again",
    "check",
    "free_from",
    "lane",
    "may_wake",
    "plan",
    "reading",
    "room",
    "suggest",
    "taken",
]


class Role(StrEnum):
    DOCUMENTS = "DOCUMENTS"
    CORRESPONDENCE = "CORRESPONDENCE"
    MEETINGS = "MEETINGS"
    PROJECT_CONTROLS = "PROJECT_CONTROLS"
    KNOWLEDGE_CAPTURE = "KNOWLEDGE_CAPTURE"
    ENTITY_RELATIONSHIP = "ENTITY_RELATIONSHIP"
    SYNTHESIS = "SYNTHESIS"


#: Each task's filter waits for exactly one of these. Nothing else is in the subject.
SUBJECTS: Final[Mapping[Role, str]] = {
    Role.DOCUMENTS: "MYPA-RESEARCH-DOCUMENTS",
    Role.CORRESPONDENCE: "MYPA-RESEARCH-CORRESPONDENCE",
    Role.MEETINGS: "MYPA-RESEARCH-MEETINGS",
    Role.PROJECT_CONTROLS: "MYPA-RESEARCH-CONTROLS",
    Role.KNOWLEDGE_CAPTURE: "MYPA-RESEARCH-KNOWLEDGE",
    Role.ENTITY_RELATIONSHIP: "MYPA-RESEARCH-ENTITIES",
    Role.SYNTHESIS: "MYPA-SYNTHESIS",
}
REQUEST: Final = "REQUEST.json"
SYNTHESIS: Final = "SYNTHESIS.json"
BRIEF: Final = "BRIEF.json"
CLOSED: Final = "CLOSED.json"
RESULT: Final = "RESULT.json"
ATTEMPTS: Final = 2
#: The pipeline whose requests are planned here (`joint_research.MEETING_PIPELINE`).
MEETINGS_ONLY: Final = "MPI-DDEP"
_HOUR: Final = timedelta(hours=1)


def lane(role: Role) -> str:
    return f"LANE_{role.value}.json"


def suggest(role: Role) -> str:
    """What this role proposes to read next time. Nothing in this request depends on it."""
    return f"SUGGEST_{role.value}.json"


def check(role: Role) -> str:
    """What of this role's report My PA cannot confirm (`claim_check`)."""
    return f"CHECK_{role.value}.json"


def reading(role: Role, sha256: str) -> str:
    """What this role has to read. Named by its content, so that no other one takes its place."""
    return f"READING_{role.value}_{sha256[:12]}.json"


def taken(role: Role, attempt: int) -> str:
    return f"TAKEN_{role.value}_{attempt}.json"


def again(role: Role, attempt: int) -> str:
    return f"AGAIN_{role.value}_{attempt}.json"


#: What holds no text of a source: ids, times and what was asked (`research_cleaning`).
KEPT_LONGER: Final = frozenset(
    {REQUEST, CLOSED}
    | {suggest(role) for role in Role if role is not Role.SYNTHESIS}
    | {of(role, n) for of in (taken, again) for role in Role for n in range(1, ATTEMPTS + 1)}
)


@dataclass(frozen=True, slots=True)
class ExchangePolicy:
    zone: ZoneInfo = field(default_factory=lambda: ZoneInfo("America/New_York"))
    #: A wake that nobody took after this long is sent again.
    answer: timedelta = timedelta(minutes=5)
    #: Wakes for one attempt of one role that went out, or may have.
    max_wakes: int = 3
    #: Of the provider's 30 runs in an hour, over all tasks. The daily briefing needs 8 to 16.
    hourly: int = 22
    hourly_before_daily: int = 14
    #: The roles belong to the daily briefing from the first to the second, or until it is done.
    daily_from: time = time(3, 0)
    daily_until: time = BRIEFING_UNTIL


@dataclass(frozen=True, slots=True)
class Wake:
    request_id: str
    #: `None`: a task of the daily briefing alone. It counts in the hour.
    role: Role | None
    attempt: int
    at: datetime
    #: `False`: it certainly did not go out. Everything else counts.
    counts: bool = True


@dataclass(frozen=True, slots=True)
class OpenRequest:
    """`files`: the names in its folder, each with the moment it was written."""

    request_id: str
    roles: tuple[Role, ...]
    opened_at: datetime
    lanes_due: datetime
    synthesis_due: datetime
    files: Mapping[str, datetime]

    def __post_init__(self) -> None:
        if (
            not self.roles
            or len(set(self.roles)) != len(self.roles)
            or Role.SYNTHESIS in self.roles
        ):
            raise ValueError("a request asks for researchers, each once")
        if not self.opened_at < self.lanes_due < self.synthesis_due:
            raise ValueError("a request is opened before its lanes are due, and they before it is")


class FolderError(RuntimeError):
    """The folder could not be read or written now. `reason` is a closed word."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Asked:
    """One request as it is stored. `body` is what `REQUEST.json` holds, byte for byte."""

    request_id: str
    pipeline: str
    roles: tuple[Role, ...]
    body: bytes = field(repr=False)
    opened_at: datetime
    lanes_due: datetime
    synthesis_due: datetime
    job_id: str | None = None
    job_attempt: int | None = None

    def with_files(self, files: Mapping[str, datetime]) -> OpenRequest:
        return OpenRequest(
            self.request_id, self.roles, self.opened_at, self.lanes_due, self.synthesis_due, files
        )


class ActKind(StrEnum):
    WAKE = "wake"
    #: Write `AGAIN`: a second attempt may begin.
    AGAIN = "again"
    #: Everything asked for is there.
    COLLECT = "collect"
    #: Its time is over, or nobody researched anything.
    CLOSE = "close"
    #: Somebody has to be told; nothing is done.
    TELL = "tell"


@dataclass(frozen=True, slots=True)
class Act:
    kind: ActKind
    request_id: str
    role: Role | None = None
    attempt: int = 0
    reason: str = ""


def may_wake(now: datetime, policy: ExchangePolicy, daily_done: bool) -> str | None:
    """Why nobody is woken now, as a closed word. `None`: it is allowed."""
    local = now.astimezone(policy.zone)
    if not is_open(now, policy.zone):
        return "closed_day"
    if policy.daily_from <= local.time() < policy.daily_until and not daily_done:
        return "daily_briefing"
    return None


def free_from(
    at: datetime,
    work: timedelta,
    slack: timedelta,
    policy: ExchangePolicy,
    daily_done: Callable[[], bool],
) -> datetime:
    """From when work that would begin at `at` has its roles, all the way to its end.

    Work that runs into the hours of the daily briefing would be asked for and wake nobody, and
    would use up an attempt. It may begin `slack` before their end: what is read takes a while."""
    day = at.astimezone(policy.zone).date()
    first = datetime.combine(day, policy.daily_from, policy.zone).astimezone(UTC)
    until = datetime.combine(day, policy.daily_until, policy.zone).astimezone(UTC) - slack
    if not first - work - slack < at < until or daily_done():
        return at
    return until


def room(wakes: Iterable[Wake], now: datetime, policy: ExchangePolicy) -> int:
    """How many more wakes may go out in this hour."""
    local = now.astimezone(policy.zone)
    soon = (now + _HOUR).astimezone(policy.zone)
    before = local.time() < policy.daily_from <= soon.time()
    most = policy.hourly_before_daily if before else policy.hourly
    return max(0, most - sum(one.counts and now - one.at < _HOUR for one in wakes))


def plan(
    requests: Sequence[OpenRequest],
    wakes: Collection[Wake],
    policy: ExchangePolicy,
    now: datetime,
    *,
    daily_done: bool = False,
) -> tuple[Act, ...]:
    """What to do now, the most urgent request first. Wakes beyond the hour's room wait."""
    held = may_wake(now, policy, daily_done)
    left = 0 if held else room(wakes, now, policy)
    acts: list[Act] = []
    for one in sorted(requests, key=lambda r: (r.lanes_due, r.request_id)):
        mine = [wake for wake in wakes if wake.request_id == one.request_id]
        for act in _of(one, mine, policy, now):
            if act.kind is ActKind.WAKE:
                if not left:
                    continue
                left -= 1
            acts.append(act)
    return tuple(acts)


def _of(
    one: OpenRequest, wakes: Sequence[Wake], policy: ExchangePolicy, now: datetime
) -> list[Act]:
    if {SYNTHESIS, BRIEF} <= one.files.keys():
        return [Act(ActKind.COLLECT, one.request_id)]
    if now >= one.synthesis_due:
        return [Act(ActKind.CLOSE, one.request_id, reason="late")]
    missing = [role for role in one.roles if lane(role) not in one.files]
    if missing and now < one.lanes_due:
        acts = []
        for role in missing:
            acts += _role(one, role, one.opened_at, one.lanes_due, wakes, policy, now)
        return acts
    if len(missing) == len(one.roles):
        return [Act(ActKind.CLOSE, one.request_id, reason="no_research")]
    since = max((one.files[lane(r)] for r in one.roles if r not in missing), default=now)
    if missing:
        since = one.lanes_due
    return _role(one, Role.SYNTHESIS, since, one.synthesis_due, wakes, policy, now)


def _role(
    one: OpenRequest,
    role: Role,
    since: datetime,
    due: datetime,
    wakes: Sequence[Wake],
    policy: ExchangePolicy,
    now: datetime,
) -> list[Act]:
    """One role that has not finished. `since`: from when it could work."""
    attempt = max((n for n in range(2, ATTEMPTS + 1) if again(role, n) in one.files), default=1)
    begun = one.files.get(taken(role, attempt))
    if begun is not None:
        if now - begun < (due - since) / 2:
            return []
        # It has had half of the time there was. With the other half gone, too, a new
        # attempt could not end in time.
        if attempt < ATTEMPTS and due - now >= (due - since) / 4:
            return [Act(ActKind.AGAIN, one.request_id, role, attempt + 1)]
        return [Act(ActKind.TELL, one.request_id, role, attempt, "not_finished")]
    sent = [w for w in wakes if w.role is role and w.attempt == attempt]
    counted = [w for w in sent if w.counts]
    if sent and now - max(w.at for w in sent) < policy.answer:
        return []
    if len(counted) >= policy.max_wakes:
        return [Act(ActKind.TELL, one.request_id, role, attempt, "not_taken")]
    acts = [Act(ActKind.WAKE, one.request_id, role, attempt)]
    if len(sent) - len(counted) >= policy.max_wakes:  # the mail server is down, or refuses us
        acts.append(Act(ActKind.TELL, one.request_id, role, attempt, "mail_not_sent"))
    return acts
