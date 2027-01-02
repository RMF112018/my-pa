"""MPI-DDEP 07: the commands beside the prep service. Each is a process of its own.

    python -m my_pa.bootstrap.prep_watch watchdog      find, store and tell what is wrong
    python -m my_pa.bootstrap.prep_watch check         K3: may the new step own its series?
    python -m my_pa.bootstrap.prep_watch inbox         what was received and nobody has seen
    python -m my_pa.bootstrap.prep_watch acknowledge ID

`watchdog` does not need the worker: it finds that the worker is not there. Something else has to
start it, regularly; its own heartbeat is one of those that `check` asks for. With
`MY_PA_PREP_DISPATCH_ENABLED` off, `check` reads and writes nothing, and `watchdog` looks only after
the erasing of research, if its folder is set: that goes on.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import Engine

from my_pa.application.meeting_notebook_editions import UPLOAD_RULE_NOT_SET, is_wanted
from my_pa.application.notebook_notices import NotebookNotices, NoticeSink
from my_pa.application.prep_enrollment import ComingMeeting, EnrollmentFacts, judge_enrollment
from my_pa.application.prep_handover import is_basis_of
from my_pa.application.prep_watchdog import (
    ServiceSeen,
    Watchdog,
    WatchedMeeting,
    release_at,
)
from my_pa.application.research_stores import StoredBook
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.prep_ownership import (
    CHECK_IS_DUE,
    approval_fault,
    missing_roles,
    ownership,
    settings_sha256,
    volume_fault,
)
from my_pa.bootstrap.settings import Settings, SettingsError, load_settings
from my_pa.contracts.ports import NotebookDeliveryStatus
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.prep_dispatch import Phase, PrepDispatchPolicy, PrepJob
from my_pa.domain.meeting.prep_roster import (
    Disposition,
    RosterEntry,
    RosterPage,
    classify,
    roster_receipt,
)
from my_pa.domain.meeting.prep_sources import OpenItemsError
from my_pa.domain.meeting.prep_write import PrepWriteReceipt
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.meeting_notebook_editions import (
    SqlEditionStore,
    SqlNoticeStore,
)
from my_pa.infrastructure.persistence.prep_dispatch import (
    Provenance,
    SqlPrepJobLedger,
    SqlPrepRoster,
)
from my_pa.infrastructure.persistence.prep_service import SqlResearchBook
from my_pa.infrastructure.persistence.prep_sources import SqlOpenItemRegister
from my_pa.infrastructure.persistence.prep_watch import (
    EnrollmentCheck,
    SqlAlertStore,
    SqlEnrollments,
    SqlHeartbeats,
    SqlNoticeInbox,
)
from my_pa.infrastructure.persistence.prep_writes import SqlPrepReceipts

__all__ = ["check_enrollment", "compose_watchdog", "main", "renew_checks"]

#: As far as a check looks for coming Meetings.
_COMING: Final = timedelta(days=14)
_WATCHED: Final = timedelta(hours=24)
#: As far as the watchdog looks back for what it did not say while it was down itself.
_LOOK_BACK: Final = timedelta(days=3)
_NOTHING: Final = timedelta(0)
_MOMENT: Final = timedelta(seconds=1)
WATCHDOG: Final = "watchdog"
CLEANING: Final = "research_cleaning"
#: When the watchdog first looked for a turn of it and found none.
_EXPECTED: Final = "research_cleaning_expected"
#: The step turns every 15 minutes.
_CLEANING_PAUSE: Final = timedelta(hours=1)

type Log = Callable[[Mapping[str, object]], None]


def _watched_from(start_at: datetime, policy: PrepDispatchPolicy) -> datetime:
    """A day ahead, and earlier where the work begins earlier: on a Friday for a Monday."""
    latest = release_at(start_at, policy.initial)
    return min(start_at - _WATCHED, policy.opens(Phase.INITIAL, start_at, latest))


def _parts(settings: Settings, *, worker: bool) -> tuple[str, ...]:
    editions = ("notebook_editions", "notebook_notices")
    return (
        "prep_dispatch",
        *(("prep_worker",) if worker else ()),
        *(("research_exchange",) if worker and settings.research_exchange_enabled else ()),
        *(editions if settings.notebook_editions_enabled else ()),
    )


def _longest_pause(settings: Settings) -> timedelta:
    """A turn of the plane may be long, so more than one may be missed."""
    return max(
        timedelta(minutes=10), 5 * timedelta(seconds=settings.prep_dispatch_interval_seconds)
    )


class _Reading:
    """What is stored of the coming Meetings of the named series."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self.roster = SqlPrepRoster(engine, principal_id)
        self.jobs = SqlPrepJobLedger(engine, principal_id, Provenance.DISPATCH)
        self.store = SqlEditionStore(engine, principal_id)
        self.register = SqlOpenItemRegister(engine, principal_id)
        self.receipts = SqlPrepReceipts(engine, principal_id)
        self.book = StoredBook(SqlResearchBook(engine, principal_id))

    def coming(
        self,
        series: Iterable[str] | None,
        now: datetime,
        ahead: timedelta,
        back: timedelta = _NOTHING,
    ) -> tuple[bool, list[RosterEntry]]:
        first, last = now - back, now + ahead
        pages: list[RosterPage] = []
        after: str | None = None
        while not pages or pages[-1].has_more:
            page = self.roster.page(first, last, after)
            pages.append(page)
            after = page.entries[-1].meeting_id if page.entries else None
        read = roster_receipt(pages, window_from=first, window_until=last, observed_at=now)
        wanted = None if series is None else frozenset(series)
        return read.complete, [
            e for e in read.entries if wanted is None or e.meeting_series_id in wanted
        ]

    def wished(self, settings: Settings, now: datetime) -> frozenset[str]:
        """The series that the setting names. `all`: each that has a coming Meeting which no
        standing exclusion leaves out; it is asked anew in every turn."""
        if not settings.prep_enrolls_all:
            return settings.prep_enrolled_series()
        _, entries = self.coming(None, now, _COMING, _LOOK_BACK)
        # As if all were still to come: one that has begun would not say that it is left out.
        before = now - _LOOK_BACK - _LOOK_BACK
        found = classify(entries, settings.prep_dispatch_excluded(), before)
        return frozenset(
            e.meeting_series_id
            for e in entries
            if e.meeting_series_id is not None and found[e.meeting_id] is not Disposition.EXCLUDED
        )

    def older(self, entries: Iterable[RosterEntry]) -> set[str]:
        """Those that have a notebook of the older step, or may have one."""
        sent = (NotebookDeliveryStatus.DELIVERED, NotebookDeliveryStatus.UPLOADING)
        rows = self.store.older_deliveries([entry.meeting_id for entry in entries])
        return {one.meeting_id for one in rows if one.status in sent}

    def head(self, meeting_id: str) -> tuple[int, PrepWriteReceipt | None]:
        seen = self.store.occurrence(meeting_id)
        if seen is None or not seen.prep_version:
            return 0, None
        return seen.prep_version, self.receipts.receipt_of(meeting_id, seen.prep_version)

    def has_basis(self, jobs: Iterable[PrepJob]) -> bool:
        """What the refresh is compared with, as `PrepHandover` will ask for it."""
        first = next((job for job in jobs if job.phase is Phase.INITIAL), None)
        if first is None or not first.state.done:
            return True
        return is_basis_of(self.book.earlier(first.meeting_id), first)

    def register_of(self, meeting_id: str) -> tuple[str | None, str | None]:
        """Its version, or why there is none."""
        try:
            return self.register.of_meeting(meeting_id).version, None
        except OpenItemsError as error:
            return None, error.reason


def compose_watchdog(
    settings: Settings,
    engine: Engine,
    principal_id: str,
    *,
    sink: NoticeSink | None = None,
    clock: Callable[[], datetime] = utc_now,
    policy: PrepDispatchPolicy | None = None,
    log: Log = lambda fields: None,
) -> Watchdog:
    cleaning = {CLEANING: _CLEANING_PAUSE} if settings.research_exchange_folder else {}
    if not settings.prep_dispatch_enabled and not cleaning:
        raise SettingsError("MY_PA_PREP_DISPATCH_ENABLED is off")
    sink = sink or SqlNoticeInbox(engine, principal_id)
    beats = SqlHeartbeats(engine, principal_id)
    reading = _Reading(engine, principal_id)

    def look(now: datetime) -> tuple[ServiceSeen, list[WatchedMeeting]]:
        seen = dict(beats.last((*cleaning, _EXPECTED))) if cleaning else {}
        since = seen.pop(_EXPECTED, None)
        if cleaning and seen[CLEANING] is None:
            # It never ended a turn. That is a fault an hour after it was first looked for.
            if since is None:
                beats.beat(_EXPECTED)
            seen = {} if since is None or now - since <= _CLEANING_PAUSE else seen
        if not settings.prep_dispatch_enabled:
            return ServiceSeen(seen, _NOTHING, pauses=cleaning), []
        owned = ownership(settings, engine, principal_id, now)
        parts = _parts(settings, worker=bool(owned.series or owned.begun))
        service = ServiceSeen(
            {**beats.last(parts), **seen},
            _longest_pause(settings),
            volume_fault(settings),
            pauses=cleaning,
        )
        if not settings.notebook_editions_enabled:
            return service, []
        _, entries = reading.coming(reading.wished(settings, now), now, _COMING, _LOOK_BACK)
        spans = policy or PrepDispatchPolicy()
        entries = [e for e in entries if now >= _watched_from(e.start_at, spans)]
        found, older = [], reading.older(entries)
        rules = settings.prep_dispatch_excluded()
        for entry in entries:
            key = entry.meeting_id
            head, receipt = reading.head(key)
            editions = reading.store.editions([key])
            # As it was judged while it was still to come.
            answer = classify((entry,), rules, min(now, entry.start_at - _MOMENT))[key]
            jobs = reading.jobs.latest_revision(key)
            found.append(
                WatchedMeeting(
                    entry=entry,
                    # Once it has an edition it stays with the new step.
                    enrolled=owned.has(key, entry.meeting_series_id) or bool(editions),
                    older_step=settings.meeting_notebooks_enabled,
                    jobs=jobs,
                    head_version=head,
                    receipt=receipt,
                    editions=editions,
                    older_notebook=key in older,
                    wanted=is_wanted(reading.store, key),
                    register_version=None if receipt is None else reading.register_of(key)[0],
                    prepared=answer is Disposition.ELIGIBLE or answer.held,
                    basis=reading.has_basis(jobs),
                    lapsed=entry.meeting_series_id not in owned.series,
                    wakes=settings.prep_wake_enabled,
                    late_is_refused=settings.research_exchange_enabled,
                )
            )
        return service, found

    return Watchdog(
        look=look,
        alerts=(alerts := SqlAlertStore(engine, principal_id)),
        # What the worker found and could not tell any more is told here as well.
        notices=(
            NotebookNotices(alerts, sink, clock, log),
            NotebookNotices(SqlNoticeStore(engine, principal_id), sink, clock, log),
        ),
        policy=policy or PrepDispatchPolicy(),
        clock=clock,
        beat=lambda: beats.beat(WATCHDOG),
    )


def check_enrollment(
    settings: Settings,
    engine: Engine,
    principal_id: str,
    *,
    provider_admitted: bool | None = None,
    clock: Callable[[], datetime] = utc_now,
    policy: PrepDispatchPolicy | None = None,
    series_ids: Collection[str] | None = None,
    only_passed: bool = False,
) -> Mapping[str, EnrollmentCheck]:
    """Check each series that the setting names, and store the answer. `provider_admitted`:
    `None` is what the product has, the upload rule of its settings."""
    if not (settings.prep_dispatch_enabled and settings.notebook_editions_enabled):
        raise SettingsError("MY_PA_NOTEBOOK_EDITIONS_ENABLED is off")
    now, reading = clock(), _Reading(engine, principal_id)
    admitted = (
        bool(settings.notebook_editions_upload_rule)
        if provider_admitted is None
        else provider_admitted
    )
    enrollments = SqlEnrollments(engine, principal_id)
    beats = SqlHeartbeats(engine, principal_id)
    found = {}
    asked = reading.wished(settings, now) if series_ids is None else series_ids
    complete, every = reading.coming(asked, now, _COMING)
    for series in sorted(asked):
        entries = [entry for entry in every if entry.meeting_series_id == series]
        older = reading.older(entries)
        coming = []
        for entry in entries:
            head, receipt = reading.head(entry.meeting_id)
            coming.append(
                ComingMeeting(
                    entry=entry,
                    register_fault=reading.register_of(entry.meeting_id)[1],
                    jobs=reading.jobs.latest_revision(entry.meeting_id),
                    head_version=head,
                    receipt=receipt,
                    older_notebook=entry.meeting_id in older,
                    editions=reading.store.editions([entry.meeting_id]),
                )
            )
        facts = EnrollmentFacts(
            series_id=series,
            calendar_complete=complete,
            rules=settings.prep_dispatch_excluded(),
            policy=policy or PrepDispatchPolicy(),
            meetings=coming,
            provider_fault=None if admitted else UPLOAD_RULE_NOT_SET,
            volume_fault=volume_fault(settings),
            beats=beats.last((*_parts(settings, worker=True), WATCHDOG)),
            longest_pause=_longest_pause(settings),
            missing_roles=missing_roles(engine, principal_id),
            approval_fault=approval_fault(settings, engine, principal_id),
        )
        check = EnrollmentCheck(
            series, settings_sha256(settings), judge_enrollment(facts, now), now
        )
        if check.passed or not only_passed:
            enrollments.record(check)
        found[series] = check
    return found


def renew_checks(
    settings: Settings,
    engine: Engine,
    principal_id: str,
    *,
    provider_admitted: bool | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> Mapping[str, EnrollmentCheck]:
    """Make each check again that passed under these settings and is due. A series that never
    passed waits for a person (`check`), unless all are wished for: then each is tried, so that a
    new series needs nobody. One that does not pass now is tried again until the old check ends;
    what cannot wait for that ends the ownership at once (`prep_ownership`)."""
    if not settings.notebook_editions_enabled:
        return {}
    now, mine = clock(), settings_sha256(settings)
    last = SqlEnrollments(engine, principal_id).last()
    due = []
    for series in _Reading(engine, principal_id).wished(settings, now):
        one = last.get(series)
        passed = one is not None and one.passed and one.settings_sha256 == mine
        fresh = one is not None and now - one.checked_at < CHECK_IS_DUE
        if (passed or settings.prep_enrolls_all) and not (passed and fresh):
            due.append(series)
    if not due:
        return {}
    return check_enrollment(
        settings, engine, principal_id, provider_admitted=provider_admitted, clock=clock,
        series_ids=due, only_passed=True,
    )  # fmt: skip


# --------------------------------------------------------------------- the commands


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prep_watch", description=(__doc__ or "").split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("watchdog", "check", "inbox"):
        commands.add_parser(name)
    commands.add_parser("acknowledge").add_argument("notice_id")
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
    except SettingsError:
        return _say({"refused": "settings"}, 1)
    off = not settings.prep_dispatch_enabled
    if off and (
        args.command == "check"
        or (args.command == "watchdog" and not settings.research_exchange_folder)
    ):
        return _say({"off": True}, 0)
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        return _run(args, settings, engine, local_principal().principal_id)
    except SettingsError:
        return _say({"refused": "settings"}, 1)
    except Exception as error:
        # Never a traceback: a driver error can quote a row.
        return _say({"refused": "run_failed", "error": type(error).__name__}, 1)
    finally:
        engine.dispose()


def _run(args: argparse.Namespace, settings: Settings, engine: Engine, principal: str) -> int:
    inbox = SqlNoticeInbox(engine, principal)
    if args.command == "watchdog":
        on = settings.prep_dispatch_enabled
        renewed = renew_checks(settings, engine, principal, clock=utc_now) if on else {}
        new, waiting = compose_watchdog(settings, engine, principal, clock=utc_now).run()
        unseen = len(inbox.unseen())
        said = {"event": "prep_watchdog.run", "new": new, "waiting": waiting, "unseen": unseen,
                "checks_renewed": sum(one.passed for one in renewed.values()),
                "checks_due": sum(not one.passed for one in renewed.values())}  # fmt: skip
        return _say(said, 0)
    if args.command == "check":
        found = check_enrollment(settings, engine, principal, clock=utc_now)
        answers = {
            key: {"passed": one.passed, "reasons": one.reasons} for key, one in found.items()
        }
        return _say({"series": answers}, 0 if all(one.passed for one in found.values()) else 2)
    if args.command == "acknowledge":
        done = inbox.acknowledge(args.notice_id, "operator")
        return _say({"acknowledged": done}, 0 if done else 1)
    rows = [
        {"notice_id": one.notice_id, "received_at": one.received_at, "content": one.content}
        for one in inbox.unseen()
    ]
    return _say({"unseen": rows}, 0)


def _say(document: Mapping[str, object], code: int) -> int:
    print(json.dumps(document, sort_keys=True, default=str), flush=True)
    return code


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())
