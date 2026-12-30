"""MPI-DDEP D3 R02B: the notebook edition ledger on real PostgreSQL.

The service over `SqlEditionStore` and a mock provider: what is read is what the tables
hold, one of several writers wins, nothing else is written, and another Principal sees
nothing. Every Meeting and prep is invented.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, Select, create_engine, event, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.meeting_notebook_editions import (
    EditionSettings,
    MeetingNotebookEditions,
    read_status,
)
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook_edition import EditionPolicy, EditionState, Occurrence
from my_pa.infrastructure.persistence.meeting_notebook_editions import SqlEditionStore
from tests.database.test_meeting_notebooks import NOW, World, _record, world
from tests.unit.test_meeting_notebook_editions import (
    MINUTE,
    NEWER,
    PREP,
    START,
    Clock,
    Nas,
    Pdf,
    Provider,
    mtg,
    occurrence,
)

pytestmark = pytest.mark.database

__all__ = ["world"]  # the fixture, over real Meetings

PRINCIPAL = "prn_editions0001"
OTHER = "prn_editions0002"


def put(connection: Connection, seen: Occurrence, principal: str = PRINCIPAL) -> None:
    meeting = seen.meeting
    at = START - timedelta(days=2)
    connection.execute(
        text(
            "INSERT INTO knowledge.meetings (meeting_id, principal_id, title, start_at, end_at,"
            " timezone_name, status, cancelled_at, version, created_at, updated_at) VALUES (:id,"
            " :principal, :title, :start, :end, :zone, :status, :cancelled, :version, :at, :at)"
        ),
        {
            "id": meeting.meeting_id,
            "principal": principal,
            "title": meeting.title,
            "start": meeting.start_at,
            "end": meeting.end_at,
            "zone": meeting.timezone_name,
            "status": seen.status.value,
            "cancelled": at if seen.status is MeetingStatus.CANCELLED else None,
            "version": seen.version,
            "at": at,
        },
    )


@pytest.fixture
def engine(cloned_database_url: str) -> Iterator[Engine]:
    made = create_engine(cloned_database_url, pool_size=10)
    with made.begin() as connection:
        # The ledger is what is tested; attendees and preps are given by `Seen` below.
        for n in range(1, 8):
            put(connection, occurrence(n, START + n * MINUTE))
        put(connection, occurrence(8, status=MeetingStatus.CANCELLED))
        put(connection, occurrence(9), OTHER)
    try:
        yield made
    finally:
        made.dispose()


class Seen(SqlEditionStore):
    """The real store, with one invented attendee and prep laid over each real Meeting."""

    preps: dict[int, str]

    def __init__(self, engine: Engine, principal: str = PRINCIPAL) -> None:
        super().__init__(engine, principal)
        self.preps = {1: PREP}

    def _occurrences(
        self, connection: Connection, statement: Select[Any]
    ) -> tuple[Occurrence, ...]:
        version = max(self.preps)
        return tuple(
            replace(
                seen,
                attendee_emails=("other@example.com",),
                prep_version=version,
                prep_markdown=self.preps[version],
                prep_recorded_at=START - timedelta(hours=5) + version * MINUTE,
            )
            for seen in super()._occurrences(connection, statement)
        )

    def prep(self, meeting_id: str, version: int) -> tuple[str, datetime] | None:
        return self.preps[version], START - timedelta(hours=5) + version * MINUTE


def service(store: SqlEditionStore, clock: Clock, provider: Provider) -> MeetingNotebookEditions:
    return MeetingNotebookEditions(
        store=store,
        nas=Nas(),
        pdf=Pdf(),
        provider=provider,
        settings=EditionSettings(folder="/Synthetic/Notebooks"),
        clock=clock,
    )


def _digest(engine: Engine, table: str) -> str:
    with engine.connect() as connection:
        rows = connection.execute(text(f"SELECT t::text FROM knowledge.{table} t ORDER BY 1"))  # noqa: S608
        return hashlib.sha256(repr(rows.all()).encode()).hexdigest()


def test_the_meetings_are_read_as_stored(engine: Engine) -> None:
    store = SqlEditionStore(engine, PRINCIPAL)
    window = (START - MINUTE, START + timedelta(hours=1))
    everything = store.occurrences(*window, None, 50)
    assert [seen.meeting_id for seen in everything] == [mtg(8), *(mtg(n) for n in range(1, 8))]
    pages, cursor = [], None
    while page := store.occurrences(*window, cursor, 3):
        pages.extend(page)
        cursor = (page[-1].start_at, page[-1].meeting_id)
    assert pages == list(everything)
    (cancelled, first, *_) = everything
    assert cancelled.status is MeetingStatus.CANCELLED
    assert (first.meeting.title, first.prep_version, first.prep_markdown, first.prep_run_id) == (
        "Synthetic scope review",
        0,
        None,
        None,
    )
    assert store.occurrence(mtg(9)) is None  # another Principal's
    assert (store.own_addresses(), store.prep(mtg(1), 1)) == ((), None)


def test_a_day_of_editions_survives_restarts_and_writes_one_table(engine: Engine) -> None:
    before = _digest(engine, "meetings")
    clock = Clock(START - 150 * MINUTE)
    provider = Provider(clock)
    store = Seen(engine)
    assert service(store, clock, provider).run().outcomes == {"confirmed": 7}
    store.preps[2] = NEWER
    clock.now += 5 * MINUTE
    assert service(store, clock, provider).run().outcomes == {"confirmed": 7}
    rows = store.editions([mtg(1)])
    assert [(row.phase.value, row.state) for row in rows] == [
        ("primary", EditionState.CONFIRMED),
        ("update", EditionState.CONFIRMED),
    ]
    assert rows[1].parent_id == rows[0].edition_id
    assert len(rows[0].events) == 4  # planned, sending, acknowledged, read back
    assert rows[0].created_at.astimezone(UTC) == rows[0].created_at
    clock.now += 5 * MINUTE
    assert service(store, clock, provider).run().outcomes == {}
    assert (len(provider.calls), _digest(engine, "meetings")) == (14, before)
    assert store.path_owner(rows[0].remote_path) == rows[0].edition_id
    stranger = SqlEditionStore(engine, OTHER)
    assert (stranger.editions([mtg(1)]), stranger.path_owner(rows[0].remote_path)) == ((), None)
    theirs = replace(rows[0], row_version=rows[0].row_version + 1)
    assert not stranger.replace(theirs, rows[0].row_version)
    assert store.editions([mtg(1)]) == rows


def test_what_changed_in_the_tables_is_not_sent(engine: Engine) -> None:
    clock = Clock(START - 150 * MINUTE)
    provider = Provider(clock)
    pdf = Pdf()

    def cancel() -> None:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE knowledge.meetings SET status = 'cancelled', cancelled_at = now(),"
                    " version = version + 1, updated_at = now() WHERE meeting_id = :id"
                ),
                {"id": mtg(1)},
            )
        pdf.after = lambda: None  # type: ignore[method-assign]

    pdf.after = cancel  # type: ignore[method-assign]
    built = MeetingNotebookEditions(
        store=Seen(engine),
        nas=Nas(),
        pdf=pdf,
        provider=provider,
        settings=EditionSettings(folder="/Synthetic/Notebooks"),
        clock=clock,
    )
    assert built.run().outcomes == {"changed_before_sending": 1, "confirmed": 6}
    assert built.run().outcomes == {"obsolete": 1}
    assert len(provider.calls) == 6


def test_of_many_senders_one_wins(engine: Engine) -> None:
    clock = Clock(START - 150 * MINUTE)
    provider = Provider(clock, admitted=False)
    store = Seen(engine)
    service(store, clock, provider).run()
    (held,) = store.editions([mtg(1)])
    seen = store.occurrence(mtg(1))
    assert seen is not None
    sending = replace(held, state=EditionState.SENDING, row_version=held.row_version + 1)
    with ThreadPoolExecutor(8) as pool:
        won = list(
            pool.map(lambda _: store.begin_send(sending, held.row_version, seen, ()), range(24))
        )
    assert won.count(True) == 1
    assert not store.begin_send(sending, sending.row_version, replace(seen, version=99), ())


def test_one_primary_and_one_edition_per_path(engine: Engine) -> None:
    clock = Clock(START - 150 * MINUTE)
    store = Seen(engine)
    service(store, clock, Provider(clock)).run()
    (row,) = store.editions([mtg(1)])
    second = replace(row, edition_id="ned_" + "b" * 32)
    assert not store.insert(second)  # the path
    assert not store.insert(replace(second, name="another"))  # a second primary
    assert not store.insert(row)


def test_postgresql_holds_the_status_read_to_reading(engine: Engine) -> None:
    clock = Clock(START - 150 * MINUTE)
    store = Seen(engine)
    service(store, clock, Provider(clock)).run()
    before = _digest(engine, "meeting_notebook_editions")
    begun: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda *a: begun.append(a[2]))
    status = read_status(store, EditionPolicy(), mtg(1), clock.now)
    assert status is not None
    assert not [s for s in begun if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert _digest(engine, "meeting_notebook_editions") == before
    with store._reading() as connection, pytest.raises(DBAPIError) as refused:
        connection.execute(text("DELETE FROM knowledge.meeting_notebook_editions"))
    assert getattr(refused.value.orig, "sqlstate", None) == "25006"


def test_real_attendees_and_preps_are_read_as_the_older_step_reads_them(world: World) -> None:
    """N03c among them: over real rows, with everyone else declined there is nobody else."""
    asked = world.meeting(emails=("someone@example.com",), declined=("no@example.com",))
    refused = world.meeting(emails=(), declined=("no@example.com",))
    bare = world.meeting(prep=None)
    foreign = world.meeting(world.theirs)
    world.prep(asked, "## Questions\n- second\n")
    store = SqlEditionStore(world.engine, world.mine)
    seen = {row.meeting_id: row for row in store.occurrences(NOW, NOW + timedelta(days=1), None, 9)}
    assert set(seen) == {asked, refused, bare}
    with world.ledger()() as unit:
        for meeting_id, row in seen.items():
            older = unit.meeting_notebooks.meeting_input(world.mine, meeting_id)
            assert (row.attendee_emails, row.prep_version, row.prep_markdown) == (
                older.attendee_emails,
                older.prep_version_number,
                older.prep_markdown,
            )
    assert seen[asked].attendee_emails == ("someone@example.com",)
    assert (seen[refused].attendee_emails, seen[bare].prep_version) == ((), 0)
    assert seen[asked].prep_version == 2
    assert store.prep(asked, 2) == (seen[asked].prep_markdown, seen[asked].prep_recorded_at)
    assert store.prep(asked, 1) is not None
    assert (store.prep(asked, 3), store.prep(foreign, 1)) == (None, None)
    clock = Clock(seen[asked].start_at - 100 * MINUTE)
    provider = Provider(clock)
    assert service(store, clock, provider).run().outcomes == {"confirmed": 1}
    assert [row.meeting_id for row in store.editions([asked, refused, bare])] == [asked]


def test_an_older_row_that_appears_meanwhile_stops_the_send(world: World) -> None:
    meeting = world.meeting()
    store = SqlEditionStore(world.engine, world.mine)
    seen = store.occurrence(meeting)
    assert seen is not None
    clock = Clock(seen.start_at - 100 * MINUTE)
    service(store, clock, Provider(clock, admitted=False)).run()
    (held,) = store.editions([meeting])
    sending = replace(held, state=EditionState.SENDING, row_version=held.row_version + 1)
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(world.mine, _record(meeting))
    assert not store.begin_send(sending, held.row_version, seen, ())
    older = store.older_deliveries([meeting])
    assert store.begin_send(sending, held.row_version, seen, older)
    assert [row.edition_id for row in store.unsettled(seen.start_at)] == [held.edition_id]
    assert store.unsettled(seen.start_at + MINUTE) == ()
