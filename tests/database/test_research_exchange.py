"""MPI-DDEP 08: the rows of the exchange, and a request that lives through a new process."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine

from my_pa.bootstrap.daily_start import _ToRole
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    SYNTHESIS,
    ExchangePolicy,
    Role,
    Wake,
    room,
    taken,
)
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.research_exchange import SqlResearchExchange
from tests.research_exchange_world import MINUTE, NOW, TWO, World, asked

pytestmark = pytest.mark.database

ME, OTHER = "prn_exchange0001", "prn_exchange0002"


@pytest.fixture
def engine(cloned_database_url: str) -> Iterator[Engine]:
    built = create_database_engine(cloned_database_url)
    try:
        yield built
    finally:
        built.dispose()


class _Silent:
    def __init__(self) -> None:
        self.codes: list[str] = []

    def emit(self, nonce: str) -> None:
        self.codes.append(nonce)

    def outcomes(self) -> dict[str, int]:
        return {}

    def unsent(self) -> dict[str, str]:
        return {}


def test_a_request_is_kept_as_it_was_asked_and_once(engine: Engine) -> None:
    rows = SqlResearchExchange(engine, ME)
    one = asked(job_id="pdj_" + "a" * 32, job_attempt=1)
    assert rows.add(one)
    assert not rows.add(asked(body=b"another\n"))
    assert not rows.add(asked("req_synthetic2", job_id=one.job_id, job_attempt=1))
    assert rows.add(asked("req_synthetic2", job_id=one.job_id, job_attempt=2))
    assert rows.add(asked("req_synthetic3"))
    assert rows.open()[0] == one
    assert [row.request_id[-1] for row in rows.open()] == ["1", "2", "3"]


def test_the_first_end_stands(engine: Engine) -> None:
    rows = SqlResearchExchange(engine, ME)
    rows.add(asked())
    rows.close(asked().request_id, "accepted", NOW)
    rows.close(asked().request_id, "late", NOW + MINUTE)
    assert rows.open() == ()
    with engine.connect() as link:
        found = link.exec_driver_sql("SELECT outcome FROM knowledge.research_exchanges").all()
    assert [row.outcome for row in found] == ["accepted"]


def test_answers_that_were_taken_a_short_time_ago_are_found_for_their_result(
    engine: Engine,
) -> None:
    rows = SqlResearchExchange(engine, ME)
    for n, (outcome, at) in enumerate([("handed_in", NOW), ("handed_in", NOW - 9 * MINUTE),
                                       ("malformed", NOW), ("", NOW)], 1):  # fmt: skip
        rows.add(asked(f"req_synthetic{n}"))
        if outcome:
            rows.close(f"req_synthetic{n}", outcome, at)
    assert rows.handed_in(NOW - 5 * MINUTE) == (asked("req_synthetic1"),)
    assert SqlResearchExchange(engine, OTHER).handed_in(NOW - 5 * MINUTE) == ()


def test_wakes_are_those_of_the_hour_and_of_every_open_request(engine: Engine) -> None:
    rows = SqlResearchExchange(engine, ME)
    for name in ("req_synthetic1", "req_synthetic2"):
        rows.add(asked(name))
    old = Wake("req_synthetic1", Role.DOCUMENTS, 1, NOW - 90 * MINUTE)
    ended = Wake("req_synthetic2", Role.MEETINGS, 2, NOW - 90 * MINUTE)
    late = Wake("req_synthetic2", Role.SYNTHESIS, 1, NOW)
    for n, wake in enumerate((old, ended, late)):
        rows.lay(f"synthetic-wake-{n}", wake)
    rows.close("req_synthetic2", "late", NOW)
    assert rows.wakes(NOW - 60 * MINUTE) == (old, late)
    rows.not_sent("synthetic-wake-0", "server_unreachable")
    assert [wake.counts for wake in rows.wakes(NOW - 60 * MINUTE)] == [False, True]


def test_the_daily_briefing_is_counted_in_the_hour_and_never_planned(engine: Engine) -> None:
    rows = SqlResearchExchange(engine, ME)
    assert rows.add(asked("req_synthetic9", pipeline="SCI-EB"))
    with engine.begin() as link:
        link.exec_driver_sql(
            "INSERT INTO knowledge.research_exchange_wakes"
            " (principal_id, nonce, request_id, role, attempt, laid_at)"
            " SELECT principal_id, 'synthetic-wake-9', request_id, 'BRIEFING', 1, opened_at"
            " FROM knowledge.research_exchanges"
        )
    assert rows.open() == ()
    wakes = rows.wakes(NOW - MINUTE)
    assert wakes == (Wake("req_synthetic9", None, 1, NOW),)
    assert room(wakes, NOW, ExchangePolicy()) == ExchangePolicy().hourly - 1


def test_the_daily_start_leaves_its_runs_for_the_hour(engine: Engine) -> None:
    rows, other = SqlResearchExchange(engine, ME), SqlResearchExchange(engine, OTHER)
    six = [role for role in Role if role is not Role.SYNTHESIS]
    for _ in range(2):  # the same message, said twice
        rows.count_daily("synthetic-code", six, NOW)
    rows.count_daily("synthetic-code", six, NOW + 30 * MINUTE)  # the reminder starts them again
    rows.count_daily("synthetic-other", [None], NOW + 40 * MINUTE)
    now, most = NOW + 45 * MINUTE, ExchangePolicy().hourly
    assert room(rows.wakes(now - 60 * MINUTE), now, ExchangePolicy()) == most - 13
    later = NOW + 61 * MINUTE
    assert room(rows.wakes(later - 60 * MINUTE), later, ExchangePolicy()) == most - 7
    assert (rows.open(), other.wakes(NOW - MINUTE)) == ((), ())


def test_six_messages_with_one_code_in_one_second_are_six_runs(engine: Engine) -> None:
    rows, sent = SqlResearchExchange(engine, ME), _Silent()
    researchers = [role for role in Role if role is not Role.SYNTHESIS]
    for role in (*researchers, "BRIEFING"):
        _ToRole(sent, str(role), lambda _now: None, lambda: NOW, rows.count_daily).emit("synthetic")
    assert sorted(str(wake.role) for wake in rows.wakes(NOW - MINUTE)) == sorted(
        [*map(str, researchers), "None"]
    )
    assert (rows.open(), sent.codes) == ((), ["synthetic"] * 7)


def test_a_principal_sees_and_changes_only_its_own(engine: Engine) -> None:
    mine, other = SqlResearchExchange(engine, ME), SqlResearchExchange(engine, OTHER)
    mine.add(asked())
    mine.lay("synthetic-wake-0", Wake(asked().request_id, Role.DOCUMENTS, 1, NOW))
    assert (other.open(), other.wakes(NOW - MINUTE)) == ((), ())
    nothing = {"requests": {}, "wakes_not_sent": {}}
    mine.not_sent("synthetic-wake-0", "server_unreachable")
    seen = {"requests": {"MPI-DDEP:open": 1}, "wakes_not_sent": {"server_unreachable": 1}}
    assert (mine.seen(NOW - MINUTE), other.seen(NOW - MINUTE)) == (seen, nothing)
    assert mine.seen(NOW + MINUTE)["wakes_not_sent"] == {}  # only since then
    mine.lay("synthetic-wake-1", Wake(asked().request_id, Role.MEETINGS, 1, NOW))
    other.close(asked().request_id, "late", NOW)
    other.not_sent("synthetic-wake-1", "x")
    assert len(mine.open()) == 1
    assert [wake.counts for wake in mine.wakes(NOW - MINUTE)] == [False, True]
    mine.close(asked().request_id, "late", NOW)
    assert (mine.ended(asked().request_id), other.ended(asked().request_id)) == ("late", None)
    assert other.add(asked())


def test_a_request_goes_on_in_a_new_process(engine: Engine, tmp_path: Path) -> None:
    one = asked()
    first = World(tmp_path / "w", SqlResearchExchange(engine, ME))
    assert first.exchange.ask(one)
    first.turn()
    assert first.woken() == list(TWO)
    first.research(one)

    again = World(tmp_path / "w", SqlResearchExchange(engine, ME))
    again.exchange.token = iter(f"second-process-{n:04d}" for n in range(9)).__next__
    again.turn(1)
    assert again.woken() == [Role.SYNTHESIS]
    for name in (taken(Role.SYNTHESIS, 1), SYNTHESIS, BRIEF):
        again.put(one, name)
    assert again.turn(2).did == {"closed:accepted": 1}
    assert again.turn(3).open == 0
