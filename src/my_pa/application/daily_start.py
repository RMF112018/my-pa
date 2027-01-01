"""The step that starts the day's briefing: data check, `START.json`, one wake per stage.

`DailyStart.run_due` is a step of the cycles plane, every tick. Its rules are
`domain.reports.daily_start`; it reads My PA's own ingestion records, writes create-only
files into the day's folder and asks a sender for the messages. It has no table: the files
are the ledger, so a restart goes on where the files stand.

A message is never proof. A stage's tasks each write `WAKES/<ROLE>.TAKEN.json` first, and
one that finds its own there stops. So a repeated message is harmless, and one that started
nobody can be seen: it is repeated once, for a task that has not begun after ten minutes. One
that may have gone out counts as sent.

What keeps the owner from a briefing is told once for each day (`Tell`), beside the log and
never by e-mail: the mail may be what fails.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final, Protocol

from my_pa.application.communications_ingest import coverage_facts
from my_pa.application.day_files import DayFiles
from my_pa.contracts.ports import (
    IngestConsumer,
    IngestRunOutcome,
    IngestSourceRecord,
    UnitOfWork,
)
from my_pa.domain.communications.availability import complete_through
from my_pa.domain.communications.coverage import summarize_coverage
from my_pa.domain.reports.daily_brief import (
    ZONE,
    DailyBriefHold,
    canonical,
    strict_json,
)
from my_pa.domain.reports.daily_start import (
    CAPTURE_SLACK,
    ROLES,
    START_NAME,
    WINDOW,
    SourceState,
    Stage,
    Start,
    Wake,
    Window,
    clear,
    decide_start,
    expected_sync,
    is_over,
    last_call,
    may_start,
    previous_operating_day,
    read_start,
    read_wake,
    results_of,
    roles_of,
    sent_name,
    stage_ready,
    start_document,
    taken_name,
    unmet,
    wake_document,
    wake_name,
)

__all__ = ["DailyStart", "DailyStartRun", "DailyStartSettings", "Tell", "WakeSender"]

#: Between two tries of a message that did not go out: a refused login is not hammered.
_RETRY: Final = timedelta(minutes=5)
#: A task that has not begun by then gets the message once more.
_REPEAT: Final = timedelta(minutes=10)
_UNSETTLED: Final = ("skipped_unstable", "skipped_changing", "skipped_unreadable")


class PendingWork(Protocol):
    """What has arrived in My PA and is not done (`application.daily_open_work.OpenWork`)."""

    def __call__(self, now: datetime, since: datetime) -> tuple[SourceState, ...]: ...


class WakeSender(Protocol):
    """Takes a code and returns at once; what became of it is asked at a later tick."""

    def emit(self, nonce: str) -> None: ...

    def outcomes(self) -> Mapping[str, int]: ...

    def unsent(self) -> Mapping[str, str]:
        """The codes whose message certainly did not go out since the last call, and why."""
        ...


class Tell(Protocol):
    """Somebody has to know this: closed words only, the same fact once for each day."""

    def __call__(self, day: date, what: str, stage: str | None, reason: str | None) -> None: ...


@dataclass(frozen=True, slots=True)
class DailyStartSettings:
    #: The workspace folders that hold a folder for each day.
    days_root: str
    research_root: str
    #: The first day of this start; `None`: no day is.
    first_day: date | None
    window: Window = WINDOW
    #: Source families that My PA may have no source for; the notebook then says so.
    without: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class DailyStartRun:
    """One tick: `idle`, `waiting`, `started`, `offered`, `sent`, `unconfirmed` (it may have
    gone out), `not_sent`, `too_late` or `held`."""

    outcome: str
    day: date | None = None
    stage: Stage | None = None
    reason: str | None = None


_IDLE: Final = DailyStartRun("idle")
_TOLD: Final = frozenset({"held", "not_sent", "too_late", "unconfirmed"})
#: What the tick says of a stage whose tasks stand differently: the last of these.
_WEIGHT: Final = ("too_late", "waiting", "offered", "sent", "unconfirmed", "not_sent")


class DailyStart:
    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        files: DayFiles,
        senders: Mapping[str, WakeSender],
        settings: DailyStartSettings,
        pending: PendingWork,
        clock: Callable[[], datetime],
        code: Callable[[], str] = lambda: secrets.token_urlsafe(24),
        tell: Tell = lambda day, what, stage, reason: None,
        last_meeting_entry: Callable[[], datetime | None] = lambda: None,
        calendar: Callable[[date, datetime], SourceState] | None = None,
    ) -> None:
        if set(senders) != set(ROLES):
            raise ValueError("every task has a sender of its own")
        self._unit_of_work = unit_of_work
        self._files = files
        self._senders = senders
        self._settings = settings
        self._pending = pending
        self._clock = clock
        self._code = code
        self._tell = tell
        self._last_meeting_entry = last_meeting_entry
        self._calendar = calendar
        self._told: set[tuple[date, str, str | None, str | None]] = set()
        #: When this process last gave a task's message to its sender.
        self._asked: dict[tuple[date, str], datetime] = {}
        #: The day whose last look found nothing missing. A new process looks twice again.
        self._clear: date | None = None

    def run_due(self, principal_id: str) -> DailyStartRun:
        try:
            run = self._run(principal_id)
        except Exception:
            self._say(self._clock().astimezone(ZONE).date(), "run_failed", None, None)
            raise
        self._tell_of(run)
        return run

    def _tell_of(self, run: DailyStartRun) -> None:
        if run.day is not None and run.outcome in _TOLD:
            stage = None if run.stage is None else run.stage.value
            self._say(run.day, run.outcome, stage, run.reason)

    def _say(self, day: date, what: str, stage: str | None, reason: str | None) -> None:
        fact = (day, what, stage, reason)
        if fact in self._told:
            return
        # What cannot be told is in the log, and is tried again at the next tick.
        with suppress(Exception):
            self._tell(day, what, stage, reason)
            self._told.add(fact)

    def _run(self, principal_id: str) -> DailyStartRun:
        now = self._clock()
        day = now.astimezone(ZONE).date()
        first = self._settings.first_day
        if first is None or day < first:
            return _IDLE
        try:
            if is_over(day, now, self._settings.window):
                return self._look_back(day)
            if not may_start(day, now, self._settings.window):
                return _IDLE
            said = self._files.read(self._day_path(day, START_NAME))
            if said is None:
                if self._files.there(self._day_path(day, wake_name(Stage.RESEARCH))):
                    # Somebody took it away after the message: another cutoff would not fit it.
                    raise DailyBriefHold("start_missing")
                if now >= last_call(day, self._settings.window):
                    return DailyStartRun("too_late", day, reason="not_started")
                return self._start(principal_id, day)
            return self._wake(read_start(said, day), now)
        except DailyBriefHold as hold:
            return DailyStartRun("held", day, reason=hold.code)

    def _look_back(self, day: date) -> DailyStartRun:
        """After the day's last moment: a day that ended without a notebook is told once,
        also by a worker that was away all morning. Nothing is started or sent."""
        if set(results_of(Stage.BRIEFING)) <= (found := self._results(day)):
            return _IDLE
        if self._files.read(self._day_path(day, START_NAME)) is None:
            run = DailyStartRun("too_late", day, reason="not_started")
        elif not any(
            self._files.there(self._sent_path(day, role, 1)) for role in roles_of(Stage.RESEARCH)
        ):
            run = DailyStartRun("too_late", day, Stage.RESEARCH, "nobody_was_asked")
        else:
            made = set(results_of(Stage.SYNTHESIS)) <= found
            stage = Stage.BRIEFING if made else Stage.SYNTHESIS
            run = DailyStartRun("too_late", day, stage, "no_notebook")
        stage_name = None if run.stage is None else run.stage.value
        told = (day, run.outcome, stage_name, run.reason) in self._told
        return _IDLE if told else run

    # ---- the check --------------------------------------------------------------------

    def _start(self, principal_id: str, day: date) -> DailyStartRun:
        sources = self.sources(principal_id, day)
        # The sources were read after `now`: the cutoff must not be earlier than the reading.
        now, before = self._clock(), self._clear == day
        start = decide_start(day, now, sources, self._settings.window, clear_before=before)
        self._clear = day if clear(day, sources) else None
        if start is None:
            left = [one.family for one in sources if unmet(one, day) is not None]
            return DailyStartRun("waiting", day, reason=",".join(left) or None)
        if start.confirmed and self._broken_since(sources, day):
            self._clear = None
            return DailyStartRun("waiting", day, reason="calendar")
        self._files.keep(self._day_path(day, START_NAME), canonical(start_document(start, sources)))
        # The message goes to its sender at once: what comes now is after the cutoff anyway.
        self._wake(start, self._clock())
        return DailyStartRun(
            "started", day, reason="confirmed" if start.confirmed else "not_confirmed"
        )

    def sources(self, principal_id: str, day: date) -> tuple[SourceState, ...]:
        """What My PA's own records say, each family once; nothing is written.

        A family that cannot be asked is one that is not known to be current. It never keeps
        the day from starting at its latest time.
        """
        since = expected_sync(previous_operating_day(day))
        found = []
        for family, consumer, through in (
            ("mail", IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, _mail_through),
            ("calendar", IngestConsumer.MEETING_SYNC_V1, _calendar_through),
            ("measures", IngestConsumer.PULSE_CSV_EXPORT, _measures_through),
        ):
            try:
                one = self._source(principal_id, day, since, family, consumer, through)
            except Exception:
                one = SourceState(family, None, completed=False)
            if one is None and family in self._settings.without:
                one = self._instead(family)
            elif one is None and family == "calendar" and self._calendar is not None:
                one = self._synced(self._calendar, day)
            # Without either, the day is not confirmed: nobody could look.
            if one is not None:
                found.append(one)
        try:
            pending = self._pending(self._clock(), since)
        except Exception:
            pending = (SourceState("work", None, completed=False),)
        return (*found, *pending)

    def _broken_since(self, sources: Sequence[SourceState], day: date) -> bool:
        """The calendar's record once more, right before the start is written: the other sources
        took their time to read, and a later run may have broken off meanwhile."""
        if self._calendar is None or not any(one.covers for one in sources):
            return False
        return unmet(self._synced(self._calendar, day), day) is not None

    def _synced(self, calendar: Callable[[date, datetime], SourceState], day: date) -> SourceState:
        try:
            return calendar(day, self._clock())
        except Exception:
            return SourceState("calendar", None, completed=False)

    def _instead(self, family: str) -> SourceState:
        if family != "calendar":
            return SourceState(family, None, excluded=True)
        try:
            return SourceState(family, None, through=self._last_meeting_entry(), excluded=True)
        except Exception:
            return SourceState(family, None, completed=False, excluded=True)

    def _source(
        self,
        principal_id: str,
        day: date,
        since: datetime,
        family: str,
        consumer: IngestConsumer,
        through: _Reader,
    ) -> SourceState | None:
        with self._unit_of_work() as unit:
            enabled = unit.ingestion.list_sources(principal_id, enabled_only=True)
            mine = [one for one in enabled if one.consumer is consumer]
            if not mine:
                return None
            names = [one.ingest_source_id for one in mine]
            runs = [unit.ingestion.latest_finished_run(principal_id, name) for name in names]
            ended = [run for run in runs if run is not None]
            moment, waiting = through(unit, principal_id, mine, day)
            return SourceState(
                family=family,
                looked_at=min(run.started_at for run in ended) if len(ended) == len(mine) else None,
                completed=all(run.outcome is IngestRunOutcome.COMPLETED for run in ended),
                unsettled=sum(
                    (run.counts or {}).get(name, 0) for run in ended for name in _UNSETTLED
                ),
                through=moment,
                waiting=waiting,
                refused=sum(
                    unit.ingestion.count_refused(principal_id, name, since) for name in names
                ),
            )

    # ---- the wakes --------------------------------------------------------------------

    def _wake(self, start: Start, now: datetime) -> DailyStartRun:
        """The latest stage that may start; an earlier one is no longer called."""
        found, asked = self._results(start.day), self._research_asked(start.day)
        stage = Stage.RESEARCH
        for one in Stage:
            if stage_ready(one, start, now, found, asked):
                stage = one
        if set(results_of(stage)) <= found:
            return _IDLE
        path = self._day_path(start.day, wake_name(stage))
        said = self._files.read(path)
        if said is None:
            before = {Stage.SYNTHESIS: Stage.RESEARCH, Stage.BRIEFING: Stage.SYNTHESIS}.get(stage)
            missing = [n for n in (results_of(before) if before else ()) if n not in found]
            said = wake_document(start, stage, self._code(), at=now, missing=missing)
            self._files.keep(path, said)
        return self._send(start, read_wake(said, start, stage), now)

    def _send(self, start: Start, wake: Wake, now: datetime) -> DailyStartRun:
        """Each task of the stage by itself: what becomes of one message says nothing of another."""
        runs = [self._call(start, wake, role, now) for role in roles_of(wake.stage)]
        for run in runs:
            # A single task that nobody could ask in time is missing in the briefing, and named
            # there. Only when it is so for all of them is it the stage's own outcome.
            if run.outcome != "too_late":
                self._tell_of(run)
        # `begun` is said of the stage only when all of its tasks have begun.
        return max(runs, key=lambda run: (_WEIGHT.index(run.outcome), run.reason != "begun"))

    def _call(self, start: Start, wake: Wake, role: str, now: datetime) -> DailyStartRun:
        day, stage, sender = start.day, wake.stage, self._senders[role]
        first, second = (self._sent_path(day, role, number) for number in (1, 2))
        sent = self._files.read(first)
        outcomes, unsent = sender.outcomes(), sender.unsent()
        asked = self._asked.get((day, role))
        if asked is not None and outcomes and (outcomes.get("sent") or wake.code not in unsent):
            path = first if sent is None else second
            return self._went_out(path, day, wake, role, asked, outcomes)
        if self._files.there(self._day_path(day, taken_name(role))):
            if sent is None:
                # Whatever became of the message: the task works, and its time runs.
                self._keep_sent(first, wake, role, wake.offered_at, "begun")
            return DailyStartRun("waiting", day, stage, "begun")
        if sent is not None and (now - _asked_at(sent) < _REPEAT or self._files.there(second)):
            return DailyStartRun("waiting", day, stage, "sent")
        if asked is not None and now - asked < _RETRY:
            if outcomes:
                return DailyStartRun("not_sent", day, stage, ",".join(sorted(outcomes)))
            return DailyStartRun("waiting", day, stage, "on_its_way")
        if stage is Stage.RESEARCH and sent is None and now >= last_call(day, start.window):
            return DailyStartRun("too_late", day, stage, "nobody_was_asked")
        self._asked[(day, role)] = now
        try:
            sender.emit(wake.code)
        except Exception as error:
            # The reason is a closed word of the sender's; an exception's own text is not logged.
            reason = getattr(error, "reason", None) or "failed"
            if getattr(error, "maybe_sent", True):
                path = first if sent is None else second
                return self._went_out(path, day, wake, role, now, {reason: 1})
            return DailyStartRun("not_sent", day, stage, reason)
        return DailyStartRun("offered", day, stage)

    def _went_out(
        self,
        path: str,
        day: date,
        wake: Wake,
        role: str,
        asked: datetime,
        outcomes: Mapping[str, int],
    ) -> DailyStartRun:
        """It was sent, or may have been: counted as one of the two that a task gets."""
        sure = bool(outcomes.get("sent"))
        reason = None if sure else ",".join(sorted(outcomes))
        # Dated by the asking: the message left between that and now.
        self._keep_sent(path, wake, role, asked, "sent" if reason is None else reason)
        del self._asked[(day, role)]
        return DailyStartRun("sent" if sure else "unconfirmed", day, wake.stage, reason)

    def _keep_sent(self, path: str, wake: Wake, role: str, asked: datetime, result: str) -> None:
        said = {"stage": wake.stage.value, "role": role, "code": wake.code}
        self._files.keep(path, canonical(said | {"asked_at": asked.isoformat(), "result": result}))

    def _research_asked(self, day: date) -> datetime | None:
        """When the first lane was asked: from then on the lanes' time runs."""
        found = [self._files.read(self._sent_path(day, r, 1)) for r in roles_of(Stage.RESEARCH)]
        return min((_asked_at(data) for data in found if data is not None), default=None)

    def research_done(self) -> bool:
        """Whether today's synthesis is there, and the researchers are free for other work.
        What cannot be read is not done."""
        try:
            day = self._clock().astimezone(ZONE).date()
            return set(results_of(Stage.SYNTHESIS)) <= self._results(day)
        except Exception:
            return False

    def _results(self, day: date) -> set[str]:
        research = f"{self._settings.research_root}/{day.isoformat()}"
        found = {
            name
            for stage in (Stage.RESEARCH, Stage.SYNTHESIS)
            for name in results_of(stage)
            if self._files.there(f"{research}/{name}")
        }
        ready = results_of(Stage.BRIEFING)
        return found | {n for n in ready if self._files.there(self._day_path(day, n))}

    def _day_path(self, day: date, name: str) -> str:
        return f"{self._settings.days_root}/{day.isoformat()}/{name}"

    def _sent_path(self, day: date, role: str, number: int) -> str:
        return self._day_path(day, sent_name(role, number))


def _asked_at(sent: bytes) -> datetime:
    said = strict_json(sent, "sent_unreadable")
    try:
        return datetime.fromisoformat(said["asked_at"] if isinstance(said, dict) else "")
    except (KeyError, TypeError, ValueError):
        raise DailyBriefHold("sent_unreadable") from None


type _Through = tuple[datetime | None, int]
type _Reader = Callable[[UnitOfWork, str, Sequence[IngestSourceRecord], date], _Through]


def _mail_through(
    unit: UnitOfWork, principal_id: str, sources: Sequence[IngestSourceRecord], day: date
) -> _Through:
    """Up to where every mailbox is covered without a gap since the previous day's own check,
    which asked for the mail up to that day's sync. Each for itself: one does not fill the hole
    of another.

    Only batches that another transaction has seen committed count: the others are not
    proven to be readable before a cutoff taken now.
    """
    names = [one.ingest_source_id for one in sources]
    clocks = unit.ingestion.list_snapshot_clocks(principal_id, names)
    proven = {one.snapshot_id for one in clocks if one.proven_at is not None}
    since = expected_sync(previous_operating_day(day)) - CAPTURE_SLACK
    reached = []
    for name in names:
        facts = coverage_facts(unit, principal_id, [name], only=proven)
        intervals = summarize_coverage(facts, now=expected_sync(day)).intervals
        reached.append(complete_through(intervals, since))
    known = [moment for moment in reached if moment is not None]
    return (min(known) if len(known) == len(reached) else None), 0


def _calendar_through(
    unit: UnitOfWork, principal_id: str, sources: Sequence[IngestSourceRecord], day: date
) -> _Through:
    newest: list[datetime | None] = []
    waiting = 0
    for one in sources:
        held = unit.meeting_sync.list_publications(principal_id, one.ingest_source_id)
        newest.append(max((each.generated_at_utc for each in held), default=None))
        waiting += sum(each.applied_at is None for each in held)
    known = [moment for moment in newest if moment is not None]
    return (min(known) if len(known) == len(newest) else None), waiting


def _measures_through(
    unit: UnitOfWork, principal_id: str, sources: Sequence[IngestSourceRecord], day: date
) -> _Through:
    seen = [
        each.first_seen_at
        for one in sources
        for each in unit.ingestion.list_snapshots(principal_id, one.ingest_source_id)
    ]
    return max(seen, default=None), 0
