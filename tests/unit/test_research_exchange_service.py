"""MPI-DDEP 08: a turn of the exchange, over a real files workspace and stand-ins outside."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.research_exchange import Returned
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    CLOSED,
    REQUEST,
    RESULT,
    SYNTHESIS,
    ActKind,
    Asked,
    FolderError,
    Role,
    again,
    check,
    lane,
    reading,
    taken,
)
from tests.research_exchange_world import MINUTE, TWO, World, asked


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "workspace")


def test_a_request_goes_from_its_folder_to_what_came_back(world: World) -> None:
    one = asked()
    assert world.exchange.ask(one)
    assert world.path(one, REQUEST).read_bytes() == one.body
    world.turn()
    assert world.woken() == list(TWO)
    world.turn(1)
    world.research(one)
    world.turn(12)
    assert world.woken() == [Role.SYNTHESIS]
    assert world.put(one, taken(Role.SYNTHESIS, 1))
    world.put(one, SYNTHESIS, b"synthesis\n")
    assert world.turn(20).did == {}
    world.put(one, BRIEF, b"brief\n")
    assert world.turn(21).did == {"closed:accepted": 1}
    (back,) = world.delivered
    assert back.lanes == {role: f"lane of {role.value}\n".encode() for role in TWO}
    assert (back.synthesis, back.brief) == (b"synthesis\n", b"brief\n")
    assert json.loads(world.path(one, CLOSED).read_text())["outcome"] == "accepted"
    assert world.turn(22).open == 0
    assert world.woken() == []


def test_nothing_is_asked_twice(world: World) -> None:
    assert world.exchange.ask(asked())
    assert not world.exchange.ask(asked(body=b"another\n"))
    assert world.path(asked(), REQUEST).read_bytes() == asked().body


def test_nobody_is_woken_before_the_request_is_there(world: World) -> None:
    one = asked()
    world.rows.add(one)  # the process died here
    world.turn()
    assert world.path(one, REQUEST).read_bytes() == one.body
    assert world.woken() == list(TWO)


def test_a_folder_that_holds_another_request_wakes_nobody(world: World) -> None:
    one = asked()
    world.put(one, REQUEST, b"another\n")
    world.rows.add(one)
    assert world.turn().did == {"folder:request_of_another": 1}
    assert world.woken() == []
    world.turn(60)
    assert world.rows.over == {one.request_id: "late"}


def test_a_lost_email_is_sent_again_to_that_role_alone(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    world.turn()
    world.woken()
    world.now += MINUTE
    world.put(one, taken(Role.DOCUMENTS, 1))
    world.turn(4)
    assert world.woken() == []
    world.turn(5)
    assert world.woken() == [Role.MEETINGS]


def test_while_the_mail_server_is_down_no_wake_is_used_up(world: World) -> None:
    world.exchange.ask(asked())
    world.mail.down = True
    for minutes in range(0, 25, 5):
        told = {act.reason for act in world.turn(minutes).alerts}
        # M3 of the review of 70eeeab2b: a whole request went by and nobody was told.
        assert told == (set() if minutes < 15 else {"mail_not_sent"})
    assert world.woken() == []
    world.mail.down = False
    world.turn(25)
    assert world.woken() == list(TWO)


def test_a_desk_that_takes_no_wake_uses_none_up(world: World) -> None:
    world.exchange.ask(asked())
    world.mail.full = True
    assert world.turn().did == {"wake:too_many_waiting": 2}
    assert [wake.counts for wake in world.rows.laid.values()] == [False, False]


def test_a_task_that_broke_off_gets_a_second_attempt(world: World) -> None:
    one = asked(roles=(Role.DOCUMENTS,))
    world.exchange.ask(one)
    world.turn()
    world.put(one, taken(Role.DOCUMENTS, 1))
    world.woken()
    world.turn(19)
    assert not world.path(one, again(Role.DOCUMENTS, 2)).exists()
    assert world.turn(20).did == {"again": 1}
    assert json.loads(world.path(one, again(Role.DOCUMENTS, 2)).read_text())["attempt"] == 2
    world.turn(21)
    assert world.woken() == [Role.DOCUMENTS]


def test_a_role_that_never_answers_is_told_and_its_gap_goes_to_the_synthesis(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    world.turn()
    world.research(one, Role.DOCUMENTS)
    for minutes in (5, 10):
        world.turn(minutes)
    (told,) = world.turn(15).alerts
    assert (told.kind, told.role, told.reason) == (ActKind.TELL, Role.MEETINGS, "not_taken")
    world.woken()
    world.turn(40)
    assert world.woken() == [Role.SYNTHESIS]
    world.put(one, SYNTHESIS)
    world.put(one, BRIEF)
    world.turn(45)
    assert world.delivered[0].lanes.keys() == {Role.DOCUMENTS}


def test_a_request_that_nobody_waits_for_any_more_is_closed_and_wakes_nobody(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    world.exchange.wanted = lambda _: False
    assert world.turn().did == {"closed:not_wanted": 1}
    assert world.woken() == []
    assert json.loads(world.path(one, CLOSED).read_text())["outcome"] == "not_wanted"


def test_a_return_that_cannot_be_taken_yet_waits_also_past_its_time(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    world.research(one)
    world.put(one, SYNTHESIS)
    world.put(one, BRIEF)
    world.exchange.deliver = lambda _: None
    for minutes in (20, 70):
        assert world.turn(minutes).did == {"waits": 1}
    assert not world.path(one, CLOSED).exists()
    world.exchange.deliver = lambda _: "accepted"
    assert world.turn(71).did == {"closed:accepted": 1}


@pytest.mark.parametrize(("end", "told"), [("handed_in", False), ("late", True), ("x", True)])
def test_an_end_without_a_result_is_told(world: World, end: str, told: bool) -> None:
    one = asked()
    world.exchange.ask(one)
    world.research(one)
    world.put(one, SYNTHESIS)
    world.put(one, BRIEF)
    world.exchange.deliver = lambda _: end
    assert tuple(world.turn(20).ended) == (((one.request_id, end),) if told else ())


def test_what_comes_after_the_end_is_not_taken(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    assert world.turn(40).did == {"closed:no_research": 1}
    world.research(one)
    world.put(one, SYNTHESIS)
    world.put(one, BRIEF)
    assert world.turn(41).open == 0
    assert world.delivered == []


def test_a_crash_between_the_closing_file_and_the_row_ends_the_same_way(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    world.put(one, CLOSED, b"there\n")
    world.turn(40)
    assert world.rows.over == {one.request_id: "no_research"}


def test_a_return_that_nobody_can_take_holds_up_no_other_request(world: World) -> None:
    bad, good = asked(), asked("req_synthetic2", lanes_due=asked().lanes_due + MINUTE)
    for one in (bad, good):
        world.exchange.ask(one)
        world.research(one)
        world.put(one, SYNTHESIS)
        world.put(one, BRIEF)

    def answer(returned: Returned) -> str:
        if returned.asked == bad:
            raise ValueError("synthetic")
        return "accepted"

    world.answer = answer
    assert world.turn(20).did == {"closed:accepted": 1, "deliver_failed": 1}
    assert world.turn(59).did == {"deliver_failed": 1}
    last = world.turn(60)
    assert last.did == {"closed:not_delivered": 1}
    assert last.ended == ((bad.request_id, "not_delivered"),)


def test_a_file_that_is_too_large_ends_the_request_and_is_not_read(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    world.research(one)
    world.put(one, SYNTHESIS)
    world.put(one, BRIEF, b"x" * (4 * 1024 * 1024 + 1))
    assert world.turn(20).did == {"folder:too_large": 1}
    assert world.rows.over == {one.request_id: "not_readable"}
    assert world.delivered == []


def test_other_files_in_the_folder_are_not_looked_at(world: World) -> None:
    one = asked()
    world.exchange.ask(one)
    world.path(one, "LANE_OTHER.json").write_text("{}")
    world.path(one, "notes.txt").write_text("x")
    world.path(one, lane(Role.DOCUMENTS)).mkdir()
    assert world.folder.files(one.request_id).keys() == {REQUEST}
    with pytest.raises(FolderError, match="name_refused"):
        world.folder.read(one.request_id, "notes.txt")
    with pytest.raises(FolderError, match="name_refused"):
        world.folder.write_new(one.request_id, "../x", b"")
    with pytest.raises(FolderError, match="request_id_refused"):
        world.folder.files("../other")


def test_each_report_is_checked_before_the_synthesizer_is_woken(world: World) -> None:
    file = reading(Role.MEETINGS, "0" * 64)
    one = asked(body=json.dumps({"reading": {"MEETINGS": {"file": file}}}).encode())
    asked_of: list[tuple[Asked, Role, bytes, bytes]] = []

    def checked(*of: Any) -> bytes:  # noqa: ANN401
        asked_of.append(of)
        return b'{"said":1}\n'

    world.exchange.checked = checked
    world.exchange.ask(one)
    world.turn()
    world.woken()
    world.put(one, file, b"what is read")
    world.put(one, lane(Role.MEETINGS), b"the report")
    world.put(one, lane(Role.DOCUMENTS), b"its reading file is not there")
    assert world.turn(6).did == {"checked": 1, "wake": 1}
    assert world.woken() == [Role.SYNTHESIS]
    assert asked_of == [(one, Role.MEETINGS, b"the report", b"what is read")]
    assert world.path(one, check(Role.MEETINGS)).read_bytes() == b'{"said":1}\n'
    assert not world.path(one, check(Role.DOCUMENTS)).exists()
    world.turn(7)
    assert len(asked_of) == 1


def test_what_became_of_an_answer_is_told_once_and_when_it_is_known(world: World) -> None:
    one = asked()
    world.answer = lambda returned: "handed_in"
    world.exchange.ask(one)
    world.research(one)
    world.put(one, SYNTHESIS)
    world.put(one, BRIEF)
    assert world.turn(2).did == {"closed:handed_in": 1}
    assert world.exchange.tell_results() == 0 and not world.path(one, RESULT).exists()
    world.exchange.judged = lambda asked: b'{"result":"refused"}\n'
    assert [world.exchange.tell_results() for _ in range(2)] == [1, 0]
    assert world.path(one, RESULT).read_bytes() == b'{"result":"refused"}\n'


def test_a_check_that_fails_holds_up_nobody(world: World) -> None:
    def checked(*_: object) -> bytes:
        raise RuntimeError("synthetic")

    one = asked(body=b'{"reading": {"MEETINGS": {"file": "REQUEST.json"}}}')
    world.exchange.checked = checked
    world.exchange.ask(one)
    world.research(one)
    world.woken()
    assert world.turn(2).did == {"wake": 1} and world.woken() == [Role.SYNTHESIS]


def test_a_file_is_never_replaced(world: World) -> None:
    one = asked()
    assert world.put(one, BRIEF, b"first\n")
    assert not world.put(one, BRIEF, b"second\n")
    assert world.path(one, BRIEF).read_bytes() == b"first\n"


def test_a_clock_of_the_files_that_is_ahead_does_not_make_work_look_younger(world: World) -> None:
    one = asked(roles=(Role.DOCUMENTS,))
    world.exchange.ask(one)
    world.now += 300 * MINUTE
    world.put(one, taken(Role.DOCUMENTS, 1))
    assert world.turn(5).did == {}
    assert all(at <= world.now for at in world.exchange._files(one, world.now).values())


def test_during_the_daily_briefing_a_meeting_waits_and_says_so(world: World) -> None:
    early = world.now.replace(hour=8)
    one = asked(opened_at=early, lanes_due=early + 40 * MINUTE, synthesis_due=early + 60 * MINUTE)
    world.exchange.ask(one)
    world.now = early
    assert (world.exchange.run().held, world.woken()) == ("daily_briefing", [])
    world.daily = True
    assert (world.exchange.run().held, world.woken()) == (None, list(TWO))
