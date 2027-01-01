"""The daily briefing's start: composition and operator CLI (`application.daily_start`).

```text
PYTHONPATH=src python -m my_pa.bootstrap.daily_start check
PYTHONPATH=src python -m my_pa.bootstrap.daily_start calendar
```

An operator command, not a capability. `check` prints what My PA's own records say of the
sources and of its unfinished work now, and whether the day would be confirmed: only between
the two times of the start (3:00 to 4:00 a.m.) can it be. It writes no file and sends nothing;
no command does. `calendar` judges only the last record of the calendar sync of this New York day,
at any hour and also while the owner lets days be confirmed without the calendar. Exit `0`
confirmed (or a good record), `1` not (yet), `2` usage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final

from sqlalchemy import Engine

from my_pa.application.daily_calendar import CalendarSyncs
from my_pa.application.daily_open_work import Folder, OpenWork
from my_pa.application.daily_start import DailyStart, DailyStartSettings, Tell, WakeSender
from my_pa.application.day_files import DayFiles
from my_pa.application.prep_wake import WakeDesk
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work, ingest_workspace_stores
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.prep_notebooks import wake_mail
from my_pa.bootstrap.settings import Settings, load_settings
from my_pa.contracts.ports import FileWorkspaceStore
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.research_exchange import Role
from my_pa.domain.reports.daily_brief import ZONE
from my_pa.domain.reports.daily_start import Stage, decide_start, start_document, unmet
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key
from my_pa.infrastructure.persistence.daily_open_work import SqlOpenWork
from my_pa.infrastructure.persistence.prep_watch import SqlNoticeInbox
from my_pa.infrastructure.persistence.research_exchange import SqlResearchExchange
from my_pa.infrastructure.prep_wake_mail import RefusedLogin

__all__ = ["DAILY_START_LOCK_KEY", "SUBJECTS", "daily_start", "main", "tell_somebody"]

DAILY_START_LOCK_KEY: Final = advisory_lock_key(b"my-pa-daily-start")
#: What the tasks of each stage watch for. Never the preparation's own subject.
SUBJECTS: Final[Mapping[Stage, str]] = {stage: f"MYPA-BRIEFING-{stage.value}" for stage in Stage}
#: A message still waiting then is dropped; the step gives its sender a new one.
_TTL: Final = timedelta(minutes=5)


#: Whom the one message of a stage starts. `None`: the task that makes the notebook.
_ROLES: Final[Mapping[Stage, tuple[Role | None, ...]]] = {
    Stage.RESEARCH: tuple(role for role in Role if role is not Role.SYNTHESIS),
    Stage.SYNTHESIS: (Role.SYNTHESIS,),
    Stage.BRIEFING: (None,),
}


@dataclass(frozen=True, slots=True)
class _Counted:
    """A sender whose wakes the requests for Meetings know of: they share the hour's runs."""

    sender: WakeSender
    roles: tuple[Role | None, ...]
    count: Callable[[str, Sequence[Role | None], datetime], None]
    clock: Callable[[], datetime]

    def emit(self, nonce: str) -> None:
        # Before the message, and also for one that will not go out: rather one too many.
        with suppress(Exception):  # the day does not wait for a count, whatever is wrong with it
            self.count(nonce, self.roles, self.clock())
        self.sender.emit(nonce)

    def outcomes(self) -> Mapping[str, int]:
        return self.sender.outcomes()

    def unsent(self) -> Mapping[str, str]:
        return self.sender.unsent()


def daily_start(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
    eager: bool = False,
    senders: Mapping[Stage, WakeSender] | None = None,
    refused: RefusedLogin | None = None,
) -> DailyStart:
    """`ValueError`: the settings name no account that can wake anybody."""
    unit_of_work = ingest_unit_of_work(engine)
    stores = ingest_workspace_stores(settings, engine, eager=eager)
    me = local_principal().principal_id
    # One wrong password is one refused login, not one for each stage and each kind of work.
    refused = [] if refused is None else refused
    senders = senders or {
        stage: WakeDesk(wake_mail(settings, subject, refused), _TTL)
        for stage, subject in SUBJECTS.items()
    }
    if settings.research_exchange_enabled:
        count = SqlResearchExchange(engine, me).count_daily
        senders = {
            stage: _Counted(sender, _ROLES[stage], count, clock)
            for stage, sender in senders.items()
        }
    return DailyStart(
        unit_of_work=unit_of_work,
        files=DayFiles(
            unit_of_work=unit_of_work,
            stores=stores,
            workspace_id=settings.meeting_notebooks_workspace_id,
        ),
        senders=senders,
        settings=DailyStartSettings(
            days_root=settings.report_notebooks_days_root,
            research_root=settings.daily_start_research_root,
            first_day=settings.daily_start_first_day,
            window=settings.daily_start_window(),
            without=settings.daily_start_families_without(),
        ),
        pending=_pending(settings, engine, stores),
        clock=clock,
        tell=tell_somebody(engine, clock),
        last_meeting_entry=SqlOpenWork(engine, me).last_meeting_entry,
        calendar=_calendar(settings, stores),
    )


def tell_somebody(engine: Engine, clock: Callable[[], datetime] = utc_now) -> Tell:
    """Into the inbox of notices, `python -m my_pa.bootstrap.prep_watch inbox`. No e-mail: the
    mail may be what fails. One fact of one day is one notice, whichever process finds it."""
    inbox = SqlNoticeInbox(engine, local_principal().principal_id)

    def tell(day: date, what: str, stage: str | None, reason: str | None) -> None:
        fact = ["daily_start", day.isoformat(), what, stage, reason]
        inbox.tell(
            "ntc_" + hashlib.sha256(json.dumps(fact).encode()).hexdigest()[:32],
            {
                "kind": f"daily_briefing_{what}",
                "operating_date": day.isoformat(),
                "stage": stage,
                "reason": reason,
                "found_at": clock().isoformat(),
            },
        )

    return tell


def _calendar(settings: Settings, stores: Callable[[str], FileWorkspaceStore]) -> CalendarSyncs:
    root = settings.daily_start_calendar_root
    return CalendarSyncs(
        stores=stores, folder=Folder(settings.meeting_notebooks_workspace_id, root)
    )


def _pending(
    settings: Settings, engine: Engine, stores: Callable[[str], FileWorkspaceStore]
) -> OpenWork:
    """Only what is switched on is asked: nobody waits for a feature that does not run."""
    ingest, meetings = settings.communications_ingest_enabled, settings.transcript_retry_enabled
    kinds = {
        "meeting": settings.notebook_reads_enabled,
        "daily_report": settings.report_notebook_reads_enabled,
    }
    attachments = settings.daily_start_attachments_root
    return OpenWork(
        counts=SqlOpenWork(engine, local_principal().principal_id),
        stores=stores,
        attachments=Folder(settings.meeting_notebooks_workspace_id, attachments)
        if ingest and attachments
        else None,
        meetings=Folder(
            settings.meeting_transcripts_workspace_id, settings.meeting_transcripts_prefix
        )
        if meetings
        else None,
        notebooks=[kind for kind, on in kinds.items() if on],
    )


class _Nobody:
    """The check's sender: it is never asked to send."""

    def emit(self, nonce: str) -> None:
        raise RuntimeError("the check sends nothing")

    def outcomes(self) -> Mapping[str, int]:
        return {}

    def unsent(self) -> Mapping[str, str]:
        return {}


def _said_of_the_calendar(settings: Settings, engine: Engine) -> int:
    """Before the switch-on: is what the sync leaves a record that the start would take?"""
    now = utc_now()
    day = now.astimezone(ZONE).date()
    found = _calendar(settings, ingest_workspace_stores(settings, engine))(day, now)
    wrong = unmet(found, day)
    said = {
        "day": day.isoformat(),
        "calendar": "good" if wrong is None else wrong,
        "ended": found.through if wrong is None else None,
        "covers": found.covers,
    }
    print(json.dumps(said, sort_keys=True, default=str), flush=True)
    return 0 if wrong is None else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="daily_start", description=(__doc__ or "").split("\n")[0])
    parser.add_argument("command", choices=("check", "calendar"))
    command = parser.parse_args(argv).command
    settings = load_settings()
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    if command == "calendar":
        try:
            return _said_of_the_calendar(settings, engine)
        finally:
            engine.dispose()
    try:
        service = daily_start(settings, engine, senders={stage: _Nobody() for stage in Stage})
        now = utc_now()
        day = now.astimezone(ZONE).date()
        sources = service.sources(local_principal().principal_id, day)
    finally:
        engine.dispose()
    # Taken as if the look before had also found nothing: one look is all that a command has.
    start = decide_start(day, now, sources, settings.daily_start_window(), clear_before=True)
    said: dict[str, object] = {
        "day": day.isoformat(),
        "now": now.isoformat(),
        "not_current": [text for one in sources if (text := unmet(one, day)) is not None],
        "families": [one.family for one in sources],
        "noted": {one.family: one.noted for one in sources if one.noted},
        "start": None if start is None else start_document(start, sources),
    }
    print(json.dumps(said, sort_keys=True, default=str), flush=True)
    return 0 if start is not None and start.confirmed else 1


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())
