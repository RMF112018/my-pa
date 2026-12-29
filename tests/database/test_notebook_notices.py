"""MPI-DDEP 07, SI-06: a held refresh is told once, whatever ends in between, in both ledgers.

Real: the store, the outbox and its teller over PostgreSQL. Invented: the Meetings, the clock,
the notebook cloud and the receiver of the notices.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, event, text

from my_pa.application.meeting_notebook_editions import read_status
from my_pa.application.notebook_notices import NotebookNotices, NoticeTick, NotToldError
from my_pa.contracts.ports import NotebookDeliveryStatus
from my_pa.domain.meeting.notebook_edition import EditionPolicy
from my_pa.domain.meeting.notebook_notice import Ledger, Notice, NoticeState
from my_pa.infrastructure.persistence.meeting_notebook_editions import SqlNoticeStore
from my_pa.infrastructure.persistence.meeting_notebooks import SqlMeetingNotebookRepository
from tests.database.test_meeting_notebook_editions_store import (
    OTHER,
    PRINCIPAL,
    Seen,
    engine,
    service,
)
from tests.unit.test_meeting_notebook_editions import (
    MINUTE,
    PREP,
    START,
    Clock,
    Provider,
    _older,
    mtg,
)

pytestmark = pytest.mark.database
__all__ = ["engine"]  # the fixture

MEETING = mtg(1)
#: The Meeting's own start in the fixture.
STARTS = START + MINUTE


@dataclass
class Sink:
    """The receiver: it keeps what it was told, by id."""

    has: dict[str, Mapping[str, object]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    #: `refuse`: certainly not told. `lose`: told, and the answer is lost. `drop`: neither.
    does: str = ""
    answers: bool = True

    def tell(self, notice_id: str, content: Mapping[str, object]) -> None:
        self.calls.append(notice_id)
        if self.does == "refuse":
            raise NotToldError("closed")
        if self.does != "drop":
            assert notice_id not in self.has, "told twice"
            self.has[notice_id] = dict(content)
        if self.does in ("lose", "drop"):
            raise ConnectionError

    def find(self, notice_id: str) -> bool | None:
        return notice_id in self.has if self.answers else None


class Held:
    """One Meeting whose notebook exists and whose newer prep cannot be compared."""

    def __init__(self, engine: Engine, ledger: Ledger) -> None:
        self.engine, self.ledger = engine, ledger
        self.clock = Clock(STARTS - 110 * MINUTE)
        self.store = Seen(engine)
        self.store.preps = {1: "# One title\n" + PREP}
        self.provider, self.sink = Provider(self.clock), Sink()
        with engine.begin() as connection:
            # Only this Meeting: the others are for other tests.
            connection.execute(
                text("UPDATE knowledge.meetings SET start_at = start_at + interval '9 days',"
                     " end_at = end_at + interval '9 days' WHERE meeting_id <> :id"),
                {"id": MEETING},
            )  # fmt: skip
            if ledger is Ledger.OLDER:
                SqlMeetingNotebookRepository(connection).save_delivery(
                    PRINCIPAL, _older(NotebookDeliveryStatus.DELIVERED)
                )
        self.tick()
        self.store.preps[2] = "# Another title\n" + PREP

    def tick(self) -> Any:  # noqa: ANN401
        """One tick of a new process."""
        return service(self.store, self.clock, self.provider).run()

    def tell(self, sink: Sink | None = None) -> NoticeTick:
        store = SqlNoticeStore(self.engine, PRINCIPAL)
        return NotebookNotices(store, sink or self.sink, self.clock).run()

    def rows(self) -> list[Notice]:
        return list(self.store.notices(MEETING))

    def states(self) -> list[tuple[str, str]]:
        return [(str(n.content["milestone"]), n.state.value) for n in self.rows()]

    def move(self, by: timedelta) -> None:
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE knowledge.meetings SET start_at = start_at + :by,"
                     " end_at = end_at + :by, version = version + 1 WHERE meeting_id = :id"),
                {"by": by, "id": MEETING},
            )  # fmt: skip


@pytest.fixture(params=list(Ledger), ids=lambda ledger: ledger.value)
def held(engine: Engine, request: pytest.FixtureRequest) -> Held:
    return Held(engine, request.param)


def test_each_milestone_is_told_once_and_every_ledger_keeps_its_hold(held: Held) -> None:
    before = held.store.older_deliveries([MEETING]), dict(held.provider.docs)
    for left in (109, 108, 45, 44, 0):
        held.clock.now = STARTS - left * MINUTE
        held.tick()
        held.tell()
        held.tell()
    assert held.states() == [
        ("found", "sent"), ("update_deadline", "sent"), ("meeting_start", "sent"),
    ]  # fmt: skip
    assert len(held.sink.calls) == len(held.sink.has) == 3
    assert {row.ledger for row in held.rows()} == {held.ledger}
    # The notebook, the older step's rows and the cloud are as they were.
    assert (held.store.older_deliveries([MEETING]), dict(held.provider.docs)) == before
    status = read_status(held.store, EditionPolicy(), MEETING, held.clock.now)
    assert status is not None and status["refresh"] == "held_unproven_comparison"
    notices = status["notices"]
    assert isinstance(notices, list) and [n["state"] for n in notices] == ["sent"] * 3
    recorded = status["held_refresh"]
    assert isinstance(recorded, dict) and recorded["recorded"] is True
    assert "title" not in str(held.sink.has)


def test_the_hold_and_its_notice_are_stored_together_or_not_at_all(held: Held) -> None:
    """The process dies after the hold was written and before its notice was."""

    def die(conn: object, cursor: object, statement: str, *_: object) -> None:
        if statement.startswith("INSERT INTO knowledge.meeting_notebook_notices"):
            raise KeyboardInterrupt

    event.listen(held.engine, "before_cursor_execute", die)
    try:
        with pytest.raises(KeyboardInterrupt):
            held.tick()
    finally:
        event.remove(held.engine, "before_cursor_execute", die)
    status = read_status(held.store, EditionPolicy(), MEETING, held.clock.now)
    assert held.rows() == [] and status is not None
    recorded = status["held_refresh"]
    assert isinstance(recorded, dict) and recorded["recorded"] is False
    # The next process finds the same and stores both.
    assert [n["milestone"] for n in held.tick().notices] == ["found"]
    assert held.states() == [("found", "pending")]


def test_a_process_that_ends_after_the_store_and_before_the_telling_loses_nothing(
    held: Held,
) -> None:
    held.tick()
    # Another process, later: the edition step has nothing new, and the outbox still has it.
    held.clock.now += 3 * MINUTE
    assert held.tick().notices == ()
    assert held.tell().outcomes == {"sent": 1}
    assert held.states() == [("found", "sent")]


def test_without_a_receiver_it_waits_and_the_heartbeat_says_so(held: Held) -> None:
    held.tick()
    held.clock.now += 10 * MINUTE
    said: list[Mapping[str, object]] = []
    store = SqlNoticeStore(held.engine, PRINCIPAL)
    NotebookNotices(store, None, held.clock, said.append).run()
    assert said == [
        {"event": "notebook_notices.tick", "sink": False, "pending": 1, "sending": 0,
         "uncertain": 0, "oldest_seconds": 600},
    ]  # fmt: skip
    assert SqlNoticeStore(held.engine, OTHER).counts().waiting == 0
    assert held.states() == [("found", "pending")]


def test_a_certain_refusal_is_tried_again_and_a_lost_answer_is_asked_about(held: Held) -> None:
    held.tick()
    held.sink.does = "refuse"
    assert held.tell().outcomes == {"pending": 1}
    assert held.tell().outcomes == {}  # not at once
    held.clock.now += 10 * MINUTE
    held.sink.does = "lose"
    assert held.tell().outcomes == {"uncertain": 1}
    held.sink.answers = False
    for _ in range(3):
        held.clock.now += timedelta(hours=2)
        tick = held.tell()
        assert (tick.outcomes, tick.left.uncertain) == ({"uncertain": 1}, 1)
    held.sink.answers = True
    held.clock.now += timedelta(hours=9)
    assert held.tell().outcomes == {"sent": 1}
    assert len(held.sink.calls) == 2 and len(held.sink.has) == 1
    (row,) = held.rows()
    assert row.reason == "found_by_its_id"


def test_what_the_receiver_says_it_does_not_have_is_told_again(held: Held) -> None:
    held.tick()
    held.sink.does = "drop"
    assert held.tell().outcomes == {"uncertain": 1}
    held.sink.does = ""
    assert [held.tell().outcomes, held.tell().outcomes] == [{"pending": 1}, {"sent": 1}]
    assert len(held.sink.has) == 1


def test_a_teller_that_dies_leaves_a_lease_and_the_next_one_asks_first(held: Held) -> None:
    held.tick()

    class Dies(Sink):
        def tell(self, notice_id: str, content: Mapping[str, object]) -> None:
            super().tell(notice_id, content)
            raise KeyboardInterrupt

    dies = Dies()
    with pytest.raises(KeyboardInterrupt):
        held.tell(dies)
    assert held.states() == [("found", "sending")]
    assert held.tell(dies).outcomes == {}  # the lease holds
    held.clock.now += 6 * MINUTE
    assert held.tell(dies).outcomes == {"sent": 1}
    assert len(dies.calls) == 1


def test_a_moved_meeting_has_a_new_deadline_and_a_new_notice(held: Held) -> None:
    held.clock.now = STARTS - 45 * MINUTE
    held.tick()
    held.tell()
    assert held.states() == [("update_deadline", "sent")]
    held.move(timedelta(hours=1))
    assert held.tick().notices == ()  # known, and the new deadline is not there yet
    held.clock.now = STARTS + 15 * MINUTE
    assert [n["milestone"] for n in held.tick().notices] == ["update_deadline"]
    held.tell()
    assert held.states() == [("update_deadline", "sent")] * 2
    first, second = held.rows()
    assert first.notice_id != second.notice_id
    assert first.content["update_deadline_at"] != second.content["update_deadline_at"]


def test_what_was_not_told_before_the_meeting_moved_is_not_told_with_the_old_time(
    held: Held,
) -> None:
    held.tick()
    held.clock.now = STARTS - 45 * MINUTE
    held.tick()
    assert held.states() == [("found", "pending"), ("update_deadline", "pending")]
    held.move(timedelta(hours=2))
    # Nobody has looked at the Meeting since: the teller leaves out what may be wrong.
    assert held.tell().outcomes == {}
    held.tick()
    assert held.states() == [("found", "pending"), ("update_deadline", "withdrawn")]
    assert held.tell().outcomes == {"sent": 1}
    ((_, content),) = held.sink.has.items()
    assert datetime.fromisoformat(str(content["meeting_start_at"])) == STARTS + timedelta(hours=2)
    # Moved back: the old deadline is true again, and nobody was ever told of it.
    held.move(-timedelta(hours=2))
    held.tick()
    assert held.states() == [("found", "sent"), ("update_deadline", "pending")]


@pytest.mark.parametrize("how", ["cancelled", "same_text_again"])
def test_a_hold_that_ends_withdraws_what_was_not_told(held: Held, how: str) -> None:
    held.tick()
    if how == "cancelled":
        with held.engine.begin() as connection:
            connection.execute(
                text("UPDATE knowledge.meetings SET status = 'cancelled', cancelled_at = now(),"
                     " version = version + 1 WHERE meeting_id = :id"),
                {"id": MEETING},
            )  # fmt: skip
        assert held.tell().outcomes == {}
    else:
        held.store.preps[3] = held.store.preps[1]
    held.tick()
    assert held.states() == [("found", "withdrawn")]
    assert held.tell().outcomes == {} and held.sink.calls == []


def test_two_tellers_and_a_withdrawal_never_both_win(held: Held) -> None:
    held.tick()
    store = SqlNoticeStore(held.engine, PRINCIPAL)
    (mine,) = store.to_tell(held.clock.now, 9)
    lease = held.clock.now + 5 * MINUTE

    def take(notice: Notice) -> bool:
        taken = replace(
            notice, state=NoticeState.SENDING, next_attempt_at=lease,
            row_version=notice.row_version + 1,
        )  # fmt: skip
        return store.move(taken, notice.row_version)

    assert (take(mine), take(mine)) == (True, False)
    # The hold ends while it is being told: that telling may have happened, so its row stays.
    held.store.preps[3] = held.store.preps[1]
    held.tick()
    assert held.states() == [("found", "sending")]


def test_an_older_row_that_appears_meanwhile_stops_the_hold(engine: Engine) -> None:
    held = Held(engine, Ledger.OLDER)

    class Late(Seen):
        def hold_older(self, *args: Any, **more: Any) -> bool:  # noqa: ANN401
            with engine.begin() as connection:
                newer = replace(_older(NotebookDeliveryStatus.DELIVERED), prep_version_number=2)
                SqlMeetingNotebookRepository(connection).save_delivery(PRINCIPAL, newer)
            return super().hold_older(*args, **more)

    store = Late(engine)
    store.preps = held.store.preps
    held.store = store
    assert held.tick().notices == () and held.rows() == []
    assert store.older_holds([MEETING]) == {}
