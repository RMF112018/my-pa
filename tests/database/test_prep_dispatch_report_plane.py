"""MPI-DDEP D2-LEDGER-SHADOW: the real command and cycles step on a migrated database.

The Meetings are invented. What matters most here: a run changes the job ledger and not
one row of any other table, opens no network connection, takes no lock but its own, and
prints no title.
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import apps.worker as worker
import pytest
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.prep_dispatch_report import Outlook
from my_pa.bootstrap import prep_dispatch_report as plane
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep_dispatch import (
    JobState,
    Phase,
    PrepDispatchPolicy,
    new_job,
    transition,
)
from my_pa.domain.meeting.prep_roster import SourceUnavailableError, is_business_day
from my_pa.infrastructure.jobs.cycle_scheduler import run_scheduler_steps, single_flight
from my_pa.infrastructure.persistence.prep_dispatch import (
    Provenance,
    SqlPrepJobLedger,
    SqlPrepRoster,
)
from tests.database.test_prep_dispatch_ledger import put_meeting
from tests.unit.test_prep_dispatch import MINUTE, MONDAY_8, meeting

pytestmark = pytest.mark.database

ME = local_principal().principal_id
OTHER = "prn_prepledger02"
EXCLUSIONS = json.dumps({"titles": ["Hidden Title"], "series_titles": ["Hidden Series"]})
NOW = MONDAY_8 - timedelta(days=3)


def soon() -> datetime:
    """14:00 UTC on a business day in two to seven days: the command has the real clock."""
    day = datetime.now(UTC).replace(hour=14, minute=0, second=0, microsecond=0)
    return next(at for n in range(2, 8) if is_business_day((at := day + timedelta(days=n)).date()))


@pytest.fixture
def url(cloned_database_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("MY_PA_DATABASE_URL", cloned_database_url)
    monkeypatch.setenv("MY_PA_PREP_DISPATCH_EXCLUSIONS", EXCLUSIONS)
    return cloned_database_url


@pytest.fixture
def engine(url: str) -> Iterator[Engine]:
    made = create_engine(url)
    try:
        yield made
    finally:
        made.dispose()


def settings(url: str, **changes: object) -> Settings:
    return Settings(database_url=url, prep_dispatch_exclusions=EXCLUSIONS, **changes)  # type: ignore[arg-type]


def fill(engine: Engine, *, count: int = 12, at: datetime = MONDAY_8) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_series (meeting_series_id, principal_id, title,"
                " created_at, updated_at) VALUES ('mser_prepledger01', :p, 'Hidden Series',"
                " now(), now())"
            ),
            {"p": ME},
        )
        for n in range(1, count + 1):
            put_meeting(connection, meeting(n, at + n * MINUTE, title=f"Secret {n}"), ME)
        for n, changes in {
            901: {"title": "Hidden Title"},
            902: {"meeting_series_id": "mser_prepledger01"},
            903: {"status": MeetingStatus.CANCELLED},
        }.items():
            put_meeting(connection, meeting(n, at, **changes), ME)
        put_meeting(connection, meeting(904, at, title="Someone else"), OTHER)


def contents(engine: Engine) -> dict[str, str]:
    """A digest of every row of every table and every sequence in the database."""
    with engine.connect() as connection:
        names = connection.execute(
            text(
                "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables"
                " WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
            )
        ).scalars()
        found = {
            name: str(
                connection.exec_driver_sql(
                    "SELECT count(*) || coalesce(md5(string_agg(t::text, '|' ORDER BY t::text))"  # noqa: S608
                    f", '') FROM {name} t"
                ).scalar()
            )
            for name in list(names)
        }
        found["sequences"] = str(
            connection.exec_driver_sql(
                "SELECT string_agg(schemaname || sequencename || coalesce(last_value, 0), ','"
                " ORDER BY 1) FROM pg_sequences"
            ).scalar()
        )
    return found


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Every connection attempt from Python. libpq's own unix socket is not one."""
    tried: list[object] = []

    def refuse(self: object, address: object) -> None:
        tried.append(address)
        raise AssertionError("a report opened a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    return tried


def test_the_command_changes_the_ledger_and_not_one_other_row(
    engine: Engine, no_network: list[object], capsys: pytest.CaptureFixture[str]
) -> None:
    fill(engine, at=soon())
    before = contents(engine)
    assert plane.main([]) == 0
    out = capsys.readouterr()
    after = contents(engine)
    assert {n for n in after if after[n] != before[n]} == {"knowledge.prep_dispatch_jobs"}
    assert before.keys() == after.keys() and len(before) > 100
    assert no_network == []
    document = json.loads(out.out)
    assert document["mode"] == "report_only" and document["faults"] == []
    assert document["roster"]["rows"] == document["roster"]["unique"] == 15
    assert document["roster"]["by_disposition"]["excluded"] == 2
    for word in ("Secret", "Hidden", "Someone", meeting(904).meeting_id, "Synthetic"):
        assert word not in out.out + out.err
    assert out.err == ""


def test_the_command_refuses_without_exclusions_with_the_lock_held_and_in_use(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused() -> str:
        assert plane.main([]) == 1
        return str(json.loads(capsys.readouterr().out)["refused"])

    fill(engine)
    before = contents(engine)
    with single_flight(engine, key=plane.PREP_DISPATCH_REPORT_LOCK_KEY) as held:
        assert held and refused() == "lock_held"
    for wrong in ("", "[]", "{}", '{"titles": ["a "], "series_titles": []}', '{"titles": []}',
                  '{"titles": "ab", "series_titles": []}'):  # fmt: skip
        monkeypatch.setenv("MY_PA_PREP_DISPATCH_EXCLUSIONS", wrong)
        assert refused() == "settings"
    monkeypatch.setenv("MY_PA_PREP_DISPATCH_EXCLUSIONS", EXCLUSIONS)
    assert contents(engine) == before
    job = new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), NOW)
    offered = transition(job, JobState.OFFERED, "offered", NOW)
    with pytest.raises(DBAPIError, match="a_reported_prep_job_is_never_worked_on"):
        SqlPrepJobLedger(engine, ME, Provenance.REPORT_ONLY).insert(offered)
    assert contents(engine) == before
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE knowledge.prep_dispatch_jobs")
    assert refused() == "run_failed"


def test_the_step_is_off_by_default_and_logs_counts_only_when_on(
    url: str, engine: Engine, monkeypatch: pytest.MonkeyPatch, no_network: list[object]
) -> None:
    assert Settings(database_url=url).prep_dispatch_report_enabled is False
    assert worker.prep_dispatch_report_steps(settings(url), engine, ME) == []
    fill(engine, at=soon())
    lines: list[dict[str, object]] = []
    monkeypatch.setattr(worker, "_log_line", lambda line: lines.append(dict(line)))
    before = contents(engine)
    held: set[int] = set()

    @event.listens_for(engine, "before_cursor_execute")
    def _locks(_c: object, _cur: object, sql: str, params: object, *_: object) -> None:
        if "advisory" in sql:
            held.update(params.values())  # type: ignore[attr-defined]

    steps = worker.prep_dispatch_report_steps(
        settings(url, prep_dispatch_report_enabled=True), engine, ME
    )
    run = run_scheduler_steps(
        engine,
        steps=steps,
        stop=threading.Event(),
        clock=lambda: NOW,
        log=lambda line: lines.append(dict(line)),
        max_iterations=2,
    )
    event.remove(engine, "before_cursor_execute", _locks)
    assert (run.runs, run.failed) == (1, 0)
    assert held == {plane.PREP_DISPATCH_REPORT_LOCK_KEY}
    after = contents(engine)
    assert {n for n in after if after[n] != before[n]} == {"knowledge.prep_dispatch_jobs"}
    assert no_network == []
    (line,) = lines
    assert line["event"] == "prep_dispatch_report.run" and line["faults"] == []
    assert set(line) == {"event", "faults", "counts"}
    counts = line["counts"]
    assert isinstance(counts, dict) and all(isinstance(value, int) for value in counts.values())
    assert (counts["rows"], counts["eligible"], counts["forecasts"]) == (15, 12, 24)


def test_a_failed_pass_is_one_closed_line(
    url: str, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[dict[str, object]] = []
    monkeypatch.setattr(worker, "_log_line", lambda line: lines.append(dict(line)))
    (step,) = worker.prep_dispatch_report_steps(
        settings(url, prep_dispatch_report_enabled=True), engine, ME
    )
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE knowledge.prep_dispatch_jobs")
    assert step.run_once()
    assert lines == [
        {
            "event": "prep_dispatch_report.run",
            "counts": {"run_failed": 1},
            "error": "ProgrammingError",
        }
    ]


def test_the_roster_is_paged_whole_in_order_and_is_one_principals(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with engine.begin() as connection:
        for n in range(1, 231):
            entry = meeting(n, MONDAY_8 + (n % 7) * MINUTE)
            put_meeting(connection, entry, ME)
        put_meeting(connection, meeting(904), OTHER)
    roster = SqlPrepRoster(engine, ME)
    seen: list[tuple[datetime, str]] = []
    sizes, after = [], None
    while True:
        page = roster.page(NOW, NOW + timedelta(days=14), after)
        sizes.append(len(page.entries))
        seen += [(e.start_at, e.meeting_id) for e in page.entries]
        if not page.has_more:
            break
        after = page.entries[-1].meeting_id
    assert (sizes, len(set(seen))) == ([100, 100, 30], 230)
    assert seen == sorted(seen)
    assert roster.occurrence(meeting(3).meeting_id) == meeting(3, MONDAY_8 + 3 * MINUTE)
    assert roster.occurrence(meeting(904).meeting_id) is None
    with pytest.raises(SourceUnavailableError):
        roster.page(NOW, NOW + timedelta(days=14), meeting(904).meeting_id)
    # PostgreSQL itself refuses a write on the roster's connections.
    with roster._engine.connect() as connection, pytest.raises(DBAPIError) as refused:
        connection.execute(text("UPDATE knowledge.meetings SET version = version + 1"))
    assert getattr(refused.value.orig, "sqlstate", None) == "25006"


def test_days_of_reports_survive_restarts_moves_and_cancellations(url: str, engine: Engine) -> None:
    fill(engine, count=6)

    def report(now: datetime) -> plane.Report:
        fresh = create_engine(url)  # a new process each time
        try:
            return plane.prep_dispatch_report(settings(url), fresh, ME, clock=lambda: now).run()
        finally:
            fresh.dispose()

    first = report(NOW)
    ledger = contents(engine)["knowledge.prep_dispatch_jobs"]
    again = report(NOW)
    assert replace(again, elapsed=first.elapsed) == first
    assert contents(engine)["knowledge.prep_dispatch_jobs"] == ledger
    assert first.outlooks[Outlook.IMPOSSIBLE] == 0 and len(first.forecasts) == 12
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.meetings SET start_at = start_at + interval '2 days',"
                " end_at = end_at + interval '2 days', version = 2 WHERE meeting_id = :id"
            ),
            {"id": meeting(1).meeting_id},
        )
        connection.execute(
            text(
                "UPDATE knowledge.meetings SET status = 'cancelled', cancelled_at = now()"
                " WHERE meeting_id = :id"
            ),
            {"id": meeting(2).meeting_id},
        )
    second = report(NOW + timedelta(hours=1))
    assert len(second.forecasts) == 10 and second.faults == ()
    moved = [f for f in second.forecasts if f.meeting_id == meeting(1).meeting_id]
    assert {f.schedule_revision for f in moved} == {2}
    last = report(MONDAY_8 + timedelta(hours=1))
    assert (last.elapsed_jobs, len(last.forecasts), last.faults) == (8, 2, ())


def test_a_meeting_moved_between_two_pages_hides_no_other(url: str, engine: Engine) -> None:
    with engine.begin() as connection:
        for n in range(1, 251):
            put_meeting(connection, meeting(n, MONDAY_8 + n * MINUTE), ME)
    roster = SqlPrepRoster(engine, ME)
    until = NOW + timedelta(days=14)
    first = roster.page(NOW, until, None)
    last = first.entries[-1].meeting_id
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.meetings SET start_at = start_at + interval '8 days',"
                " end_at = end_at + interval '8 days', version = 2 WHERE meeting_id = :m"
            ),
            {"m": last},
        )
    second = roster.page(NOW, until, last)
    third = roster.page(NOW, until, second.entries[-1].meeting_id)
    rows = [entry.meeting_id for page in (first, second, third) for entry in page.entries]
    assert (len(rows), len(set(rows)), third.has_more) == (250, 250, False)
    # The next report sees the move, and an unknown place in the list is refused.
    assert roster.page(NOW, until, None).entries[-1].meeting_id != last
    with pytest.raises(SourceUnavailableError):
        roster.page(NOW, until, "mtg_unknown")
    with pytest.raises(SourceUnavailableError):
        SqlPrepRoster(engine, ME).page(NOW, until, last)
