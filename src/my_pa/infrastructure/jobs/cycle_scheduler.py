"""The cycles plane's loop: poll, and run each due step once under its own lock.

ADR-010 amendment of 2026-11-20, served as `apps/worker.py run --plane cycles`;
generalized to a tuple of steps for communications WP3a (Manager ruling M2,
contract section 19). This module owns *when* and *single flight*; what a step
does is composed by the entry point and handed in as a callable (the daily
cycle lives in `application.daily_cycle` and the ingestion poll in
`application.ingestion`, neither of which infrastructure may import).

**Steps.** A `SchedulerStep` is a name, a lock key, a due rule and a run. Two
shapes exist:

* `DailyStep` -- the Morning Intelligence cycle. Due by
  `domain.intelligence.daily_cycle.due` on the injected clock; the last run
  date is this process's memory, so a process that starts runs at once for the
  current local date (the catch-up rule: one run for the latest missed date,
  never a backfill). Only a completed begin step (`run_for` answering True)
  advances the last run date, so a failed or raising run is retried on the
  next poll.
* `IntervalStep` -- a fixed-interval step (the communications ingestion poll,
  default 900 s). Due at once on start and then every `interval_seconds` after
  the previous *attempt* (success or not): the poll is idempotent and a failing
  source must not be hammered once a minute.
* `SlotStep` -- an ingestion poll at fixed local times (WP-POLLSCHED, rulings
  S-1 to S-6), used instead of `IntervalStep` when a plane's `*_POLL_AT` is
  set. Each slot starts a *slot run*: a poll, then, while that poll left a file
  `skipped_unstable` or `skipped_changing`, a confirming poll at least
  `settle_seconds` after that poll ended, up to `max_confirms` of them. The settle is not a
  sleep: between polls the step is simply not due, so the loop keeps serving
  every other step, and a confirm runs on the first loop poll at or after its
  time (so a settle is rounded up to the loop's poll interval). A process that
  starts runs one slot run at once (the start-up catch-up). Slot times are
  wall-clock times in `zone`: a time in a DST gap resolves to the first instant
  after the gap, a time in an overlap to its first occurrence. Each slot runs
  at most once per local date and runs are never stacked: a slot that passes
  while a run is still confirming runs once when that run ends, if the local
  date is unchanged. A failed or raising poll abandons the rest of its run.

**Single flight, per step.** A step runs holding a PostgreSQL *session*
advisory lock on its own key, on its own connection, for the whole run.
`pg_try_advisory_lock` does not wait: a step whose lock another process holds
is skipped for this poll (and stays due), and the other steps of the same
iteration run regardless.

**Bounded and never fatal.** A step that raises is counted and logged as a
code; nothing propagates out of the loop. Log lines carry an event, closed
codes and counts only.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, func, select

from my_pa.domain.intelligence.daily_cycle import due

__all__ = [
    "COMMS_INGEST_LOCK_KEY",
    "CYCLE_SCHEDULER_LOCK_KEY",
    "DEFAULT_COMMS_INGEST_POLL_SECONDS",
    "DEFAULT_CYCLE_POLL_SECONDS",
    "PREP_EXTRACTION_LOCK_KEY",
    "PREP_GRADING_LOCK_KEY",
    "PREP_LESSONS_LOCK_KEY",
    "PROJECT_REPORTS_POLL_LOCK_KEY",
    "VECTOR_INDEX_LOCK_KEY",
    "CycleSchedulerRun",
    "DailyStep",
    "IntervalStep",
    "SchedulerStep",
    "SlotPoll",
    "SlotStep",
    "StepCounts",
    "advisory_lock_key",
    "latest_slot",
    "run_cycle_scheduler",
    "run_scheduler_steps",
    "single_flight",
    "slot_instant",
]

#: How often an idle scheduler looks at the clock. A minute late at midnight is
#: immaterial, and the wait is on the stop event, so a signal does not wait it out.
DEFAULT_CYCLE_POLL_SECONDS: Final = 60.0

#: The communications ingestion poll's interval (contract section 19: 15 minutes).
DEFAULT_COMMS_INGEST_POLL_SECONDS: Final = 900


def advisory_lock_key(label: bytes) -> int:
    """The session advisory-lock key for `label`: the first 8 bytes of its SHA-256, signed."""
    return int.from_bytes(hashlib.sha256(label).digest()[:8], byteorder="big", signed=True)


#: The session advisory-lock key every daily-cycle step contends for.
CYCLE_SCHEDULER_LOCK_KEY: Final = advisory_lock_key(b"my-pa-daily-cycle-scheduler")

#: The session advisory-lock key every communications ingestion poll contends for.
COMMS_INGEST_LOCK_KEY: Final = advisory_lock_key(b"my-pa-ingest-poll")

#: The session advisory-lock key of the project-reports lifecycle (WP3P ruling D5):
#: its poll step (S5) and every bindings apply contend for it, never for the
#: communications key, so the two lifecycles never block each other.
PROJECT_REPORTS_POLL_LOCK_KEY: Final = advisory_lock_key(b"my-pa-project-reports-poll")

#: The session advisory-lock key of the vector index step (WP-LMR-1): its own, so
#: an index pass never holds up an ingestion poll's lock, nor waits on one.
VECTOR_INDEX_LOCK_KEY: Final = advisory_lock_key(b"my-pa-vector-index")

#: The session advisory-lock key of the prep extraction step (PREPLOOP WP3): its
#: own, so a judge pass never holds the index step's lock, nor waits on it.
PREP_EXTRACTION_LOCK_KEY: Final = advisory_lock_key(b"my-pa-prep-extraction")

#: The session advisory-lock key of the prep grading step (PREPLOOP WP4): its
#: own, so a grading pass never holds the extraction or index step's lock.
PREP_GRADING_LOCK_KEY: Final = advisory_lock_key(b"my-pa-prep-grading")

#: The session advisory-lock key of the prep lessons step (PREPLOOP WP5): its
#: own, so a lessons pass never holds the grading, extraction or index lock.
PREP_LESSONS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-prep-lessons")

type RunFor = Callable[[date], bool]
type Log = Callable[[Mapping[str, object]], None]


class SchedulerStep(Protocol):
    """One step of the cycles plane: a name, a lock key, a due rule and a run."""

    @property
    def name(self) -> str:
        """A closed token naming the step in counts."""
        ...

    @property
    def event(self) -> str:
        """The log-event prefix of this step's `skipped` and `failed` lines."""
        ...

    @property
    def lock_key(self) -> int:
        """The session advisory-lock key this step's single flight contends for."""
        ...

    def due(self, now: datetime) -> Mapping[str, object] | None:
        """The log context of the run due at `now`, or `None` when none is due."""
        ...

    def run(self, now: datetime, context: Mapping[str, object]) -> bool:
        """Run once (lock held); True when the run completed."""
        ...


@dataclass(slots=True)
class DailyStep:
    """The daily Morning Intelligence cycle: due once per local date (module docstring)."""

    zone: ZoneInfo
    run_for: RunFor
    lock_key: int = CYCLE_SCHEDULER_LOCK_KEY
    name: str = "daily_cycle"
    event: str = "cycle_scheduler"
    last_run: date | None = None

    def due(self, now: datetime) -> Mapping[str, object] | None:
        business_date = due(now, zone=self.zone, last_run=self.last_run)
        return None if business_date is None else {"business_date": business_date.isoformat()}

    def run(self, now: datetime, context: Mapping[str, object]) -> bool:
        business_date = date.fromisoformat(str(context["business_date"]))
        if not self.run_for(business_date):
            return False
        self.last_run = business_date
        return True


@dataclass(slots=True)
class IntervalStep:
    """A fixed-interval step: due on start, then `interval_seconds` after each attempt."""

    name: str
    event: str
    lock_key: int
    interval_seconds: float
    run_once: Callable[[], bool]
    last_attempt: datetime | None = None

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")

    def due(self, now: datetime) -> Mapping[str, object] | None:
        if self.last_attempt is not None and now - self.last_attempt < timedelta(
            seconds=self.interval_seconds
        ):
            return None
        return {}

    def run(self, now: datetime, context: Mapping[str, object]) -> bool:
        self.last_attempt = now
        return self.run_once()


def slot_instant(day: date, at: time, zone: ZoneInfo) -> datetime:
    """The UTC instant of the wall-clock time `at` on the local date `day` in `zone`.

    A time that occurs twice (a DST overlap) resolves to its first occurrence; a
    time that does not occur (a DST gap) to the first instant after the gap.
    """
    wall = datetime.combine(day, at)
    folds = [wall.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1)]
    real = [u for u in folds if u.astimezone(zone).replace(tzinfo=None) == wall]
    if real:
        return min(real)
    # In a gap: the earlier candidate is before it on the wall clock and the later
    # one after it; the gap's end is the first second whose wall time is >= `wall`.
    low, high = min(folds), max(folds)
    while high - low > timedelta(seconds=1):
        middle = low + timedelta(seconds=(high - low).total_seconds() // 2)
        if middle.astimezone(zone).replace(tzinfo=None) >= wall:
            high = middle
        else:
            low = middle
    return high


def latest_slot(now: datetime, slots: Sequence[time], zone: ZoneInfo) -> datetime | None:
    """The latest slot instant of `now`'s local date in `zone` at or before `now`."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    today = now.astimezone(zone).date()
    passed = [
        instant for instant in (slot_instant(today, at, zone) for at in slots) if instant <= now
    ]
    return max(passed, default=None)


@dataclass(frozen=True, slots=True)
class SlotPoll:
    """One poll inside a slot run: did it complete, and how many files did it leave unsettled."""

    completed: bool
    unsettled: int


@dataclass(slots=True)
class SlotStep:
    """An ingestion poll at fixed local times, each a slot run (module docstring)."""

    name: str
    event: str
    lock_key: int
    zone: ZoneInfo
    slots: tuple[time, ...]
    settle_seconds: float
    max_confirms: int
    poll_once: Callable[[], SlotPoll]
    log: Log
    #: Read after each poll: a settle is measured from the poll's end, so two
    #: observations of a file are always at least `settle_seconds` apart.
    clock: Callable[[], datetime]
    #: The latest slot instant a run was started for (`None`: none yet).
    consumed: datetime | None = None
    started: bool = False
    #: While a run is confirming: when its next poll is due, and its state.
    confirm_at: datetime | None = None
    trigger: str = ""
    slot_label: str | None = None
    polls: int = 0

    def __post_init__(self) -> None:
        if not self.slots:
            raise ValueError("slots must not be empty")
        if list(self.slots) != sorted(set(self.slots)):
            raise ValueError("slots must be distinct and sorted")
        if self.settle_seconds <= 0 or self.max_confirms < 1:
            raise ValueError("settle_seconds and max_confirms must be positive")

    def due(self, now: datetime) -> Mapping[str, object] | None:
        if self.confirm_at is not None:
            if now < self.confirm_at:
                return None
            return {"trigger": self.trigger, "confirm": self.polls}
        if not self.started:
            return {"trigger": "startup"}
        latest = latest_slot(now, self.slots, self.zone)
        if latest is None or (self.consumed is not None and latest <= self.consumed):
            return None
        return {"trigger": "slot", "slot": latest.astimezone(self.zone).strftime("%H:%M")}

    def run(self, now: datetime, context: Mapping[str, object]) -> bool:
        if self.confirm_at is None:
            # A new slot run: the slot it covers is spent before the first poll,
            # so a raising or failed poll never makes the same slot due again.
            self.started = True
            latest = latest_slot(now, self.slots, self.zone)
            if latest is not None and (self.consumed is None or latest > self.consumed):
                self.consumed = latest
            self.trigger = str(context["trigger"])
            self.slot_label = None if context.get("slot") is None else str(context["slot"])
            self.polls = 0
        self.confirm_at = None
        self.polls += 1
        result = self.poll_once()
        if not result.completed:
            self._close("failed", result.unsettled)
            return False
        if result.unsettled and self.polls <= self.max_confirms:
            self.confirm_at = self.clock() + timedelta(seconds=self.settle_seconds)
            return True
        self._close("completed", result.unsettled)
        return True

    def _close(self, outcome: str, unsettled: int) -> None:
        self.log(
            {
                "event": f"{self.event}.slot",
                "trigger": self.trigger,
                "slot": self.slot_label,
                "polls": self.polls,
                "left_unsettled": unsettled,
                "outcome": outcome,
            }
        )


@dataclass(frozen=True, slots=True)
class StepCounts:
    """What one step did across the loop. Counts only."""

    runs: int = 0
    skipped: int = 0
    failed: int = 0


@dataclass(frozen=True, slots=True)
class CycleSchedulerRun:
    """What one loop did: totals over every step, and each step's own counts."""

    iterations: int = 0
    runs: int = 0
    skipped: int = 0
    failed: int = 0
    steps: Mapping[str, StepCounts] = field(default_factory=dict)


@contextmanager
def single_flight(engine: Engine, *, key: int = CYCLE_SCHEDULER_LOCK_KEY) -> Iterator[bool]:
    """Yield True while this process holds the lock `key`, False if another does."""
    with engine.connect() as connection:
        held = bool(connection.execute(select(func.pg_try_advisory_lock(key))).scalar_one())
        connection.commit()
        try:
            yield held
        finally:
            if held:
                connection.execute(select(func.pg_advisory_unlock(key))).scalar_one()
                connection.commit()


def run_scheduler_steps(
    engine: Engine,
    *,
    steps: Sequence[SchedulerStep],
    stop: threading.Event,
    clock: Callable[[], datetime],
    log: Log,
    poll_seconds: float = DEFAULT_CYCLE_POLL_SECONDS,
    max_iterations: int | None = None,
) -> CycleSchedulerRun:
    """Poll until `stop` is set or `max_iterations` is reached; run each due step once.

    Every iteration asks each step, in order, whether it is due and runs it
    under its own lock. A bounded invocation (`max_iterations` set) does not
    wait between iterations, exactly as `infrastructure.jobs.worker.run_worker`
    does.
    """
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be positive")
    if max_iterations is not None and max_iterations < 0:
        raise ValueError("max_iterations cannot be negative")
    names = [step.name for step in steps]
    if len(set(names)) != len(names):
        raise ValueError("step names must be distinct")
    counts = {name: [0, 0, 0] for name in names}
    iterations = 0
    while not stop.is_set():
        if max_iterations is not None and iterations >= max_iterations:
            break
        iterations += 1
        for step in steps:
            _attempt(engine, step, clock=clock, log=log, counts=counts[step.name])
        if max_iterations is None:
            stop.wait(poll_seconds)
    per_step = {name: StepCounts(*values) for name, values in counts.items()}
    return CycleSchedulerRun(
        iterations=iterations,
        runs=sum(c.runs for c in per_step.values()),
        skipped=sum(c.skipped for c in per_step.values()),
        failed=sum(c.failed for c in per_step.values()),
        steps=per_step,
    )


def _attempt(
    engine: Engine,
    step: SchedulerStep,
    *,
    clock: Callable[[], datetime],
    log: Log,
    counts: list[int],
) -> None:
    """One step, once: due check, its own lock, the run; counts are runs, skipped, failed."""
    now = clock()
    context = step.due(now)
    if context is None:
        return
    try:
        with single_flight(engine, key=step.lock_key) as held:
            if not held:
                counts[1] += 1
                log({"event": f"{step.event}.skipped", **context, "reason": "lock_held"})
            elif step.run(now, context):
                counts[0] += 1
            else:
                counts[2] += 1
    except Exception:
        counts[2] += 1
        log({"event": f"{step.event}.failed", **context, "reason": "internal_error"})


def run_cycle_scheduler(
    engine: Engine,
    *,
    zone: ZoneInfo,
    run_for: RunFor,
    stop: threading.Event,
    clock: Callable[[], datetime],
    log: Log,
    poll_seconds: float = DEFAULT_CYCLE_POLL_SECONDS,
    max_iterations: int | None = None,
    lock_key: int = CYCLE_SCHEDULER_LOCK_KEY,
) -> CycleSchedulerRun:
    """The daily cycle alone: `run_scheduler_steps` over one `DailyStep`."""
    return run_scheduler_steps(
        engine,
        steps=(DailyStep(zone=zone, run_for=run_for, lock_key=lock_key),),
        stop=stop,
        clock=clock,
        log=log,
        poll_seconds=poll_seconds,
        max_iterations=max_iterations,
    )
