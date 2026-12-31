"""The candidates of each lane from day to day, at a real day's scale; all of it fictional.

499 threads (327 relevant, 134 excluded, 38 not settled), 692 meeting items, 60 tracker rows
and 36 earlier actions.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

import pytest

from my_pa.domain.reports.daily_accountability import (
    AccountabilityError,
    check_inventory,
    register_document,
)
from my_pa.domain.reports.daily_brief import LANES, DailyBriefHold
from my_pa.domain.reports.daily_candidates import (
    Finding,
    Ledger,
    Seen,
    Work,
    batch,
    counts,
    follows,
    inventory,
    ledger_document,
    plan,
    read_ledger,
    settle,
    thread_counts,
    unknown_arrival,
    unknown_order,
    unsettled,
)
from tests.daily_accountability_fixtures import DAY, empty_register, item, said
from tests.unit.test_daily_accountability import _planned

D1: Final = date(2027, 2, 9)
CUTOFF: Final = datetime(2027, 2, 9, 9, tzinfo=UTC)
EARLY: Final = (CUTOFF - timedelta(hours=9)).isoformat()
MAIL, MEETINGS, CONTROLS = "CORRESPONDENCE", "MEETINGS", "PROJECT_CONTROLS"
#: The five classes of the 327 relevant threads.
CLASSES: Final = {
    "action owed by me": 3,
    "reply owed by me": 2,
    "unclear": 242,
    "waiting on someone else": 34,
    "resolved": 46,
}
EMPTY: Final = Ledger("2027-02-08")


def _seen(name: str, lane: str, version: str = "v1", at: str | None = EARLY) -> Seen:
    return Seen(name, lane, version, at)


def _world() -> tuple[list[Seen], list[Finding]]:
    seen: list[Seen] = []
    found: list[Finding] = []
    n = 0
    for name, many in CLASSES.items():
        for _ in range(many):
            thread = f"thread-{n:04}"
            seen.append(_seen(thread, MAIL))
            if name == "resolved":
                one = Finding(thread, "resolved", (), "Sent item of Feb. 8.", thread_class=name)
            elif name == "unclear":
                why = "The body is cut."
                one = Finding(thread, "held", (), why, "Read the original.", thread_class=name)
            else:
                owed = tuple(f"OB-{thread}-{k}" for k in range(1 + (n % 5 == 0)))
                one = Finding(thread, "new", owed, thread_class=name)
            found.append(one)
            n += 1
    for k in range(134):
        seen.append(_seen(f"other-{k:04}", MAIL))
        found.append(Finding(f"other-{k:04}", "irrelevant", (), "Another job."))
    for k in range(38):
        seen.append(_seen(f"maybe-{k:04}", MAIL))
        found.append(Finding(f"maybe-{k:04}", "held", (), "No project named.", "Ask the owner."))
    for k in range(692):
        seen.append(_seen(f"meeting-{k:04}", MEETINGS))
        found.append(Finding(f"meeting-{k:04}", "new", (f"OB-meeting-{k:04}",)))
    for k in range(60):
        seen.append(_seen(f"row-{k:04}", CONTROLS))
        # Every second row is the same deliverable as a meeting item.
        same = "The same submittal number and date." if k % 2 else ""
        owed = (f"OB-meeting-{k:04}",) if k % 2 else (f"OB-row-{k:04}",)
        found.append(Finding(f"row-{k:04}", "new", owed, same_because=same))
    for k in range(36):
        seen.append(_seen(f"action-{k:04}", "KNOWLEDGE_CAPTURE"))
        found.append(Finding(f"action-{k:04}", "still_open", (f"HB-{k:02}",)))
    return seen, found


def _plan(prior: Ledger, seen: list[Seen], *, days: int = 0, **more: Any) -> Work:  # noqa: ANN401
    more.setdefault("enumerated", LANES)
    return plan(prior, seen, cutoff=CUTOFF + timedelta(days=days), **more)


def _first_day() -> tuple[Ledger, list[Seen]]:
    seen, found = _world()
    work = _plan(EMPTY, seen)
    return settle(EMPTY, work, found, day=D1, expected=EMPTY.digest), seen


def _next(ledger: Ledger, work: Work, found: list[Finding], days: int = 1) -> Ledger:
    return settle(ledger, work, found, day=D1 + timedelta(days=days), expected=ledger.digest)


def _refused(code: str) -> Any:  # noqa: ANN401
    return pytest.raises(AccountabilityError, match=code)


def test_every_known_candidate_stands_somewhere() -> None:
    ledger, seen = _first_day()
    assert len(ledger.lines) == len(seen) == 499 + 692 + 60 + 36
    assert thread_counts(ledger) == CLASSES
    assert sum(CLASSES.values()) == 327
    mail = counts(ledger)[MAIL]
    assert mail == {"held": 242 + 38, "irrelevant": 134, "new": 39, "resolved": 46}
    assert sum(mail.values()) == 499
    # A thread with two obligations keeps both, each under its own name.
    placed = Counter(name for line in ledger.lines for name in line.obligations)
    assert sum(len(line.obligations) == 2 for line in ledger.lines) == 8
    assert {name for name, many in placed.items() if many > 1} == {
        f"OB-meeting-{k:04}" for k in range(1, 60, 2)
    }
    assert read_ledger(json.loads(json.dumps(ledger_document(ledger)))) == ledger


def test_an_unchanged_day_reads_only_what_was_never_settled() -> None:
    ledger, seen = _first_day()
    work = _plan(ledger, seen, days=1)
    assert Counter(work.read.values()) == {"unresolved": 242 + 38}
    assert len(work.carried) == len(seen) - 280
    # New, changed and overlap come on top, and nothing else does.
    seen[300] = replace(seen[300], version="v2")
    seen.append(_seen("thread-new", MAIL))
    work = _plan(ledger, seen, days=1, overlap={"meeting-0001", "meeting-0002"})
    assert Counter(work.read.values()) == {
        "unresolved": 280,
        "changed": 1,
        "new": 1,
        "overlap": 2,
    }


def test_the_unread_wait_and_the_backlog_ends() -> None:
    seen, found = _world()
    said_of = {one.candidate: one for one in found if one.disposition != "held"}
    seen = [one for one in seen if one.candidate in said_of]
    seen[500] = replace(seen[500], due="2027-02-10")
    ledger, days, read = EMPTY, 0, Counter[str]()
    while True:
        work = _plan(ledger, seen, days=days)
        if not work.read:
            break
        names = batch(ledger, work, 250)
        assert days or names[0] == seen[500].candidate  # what is due comes first
        read.update(names)
        ledger = settle(
            ledger,
            work,
            [said_of[name] for name in names],
            day=D1 + timedelta(days=days),
            expected=ledger.digest,
        )
        assert len(ledger.lines) == len(seen)  # none is out of sight while it waits
        days += 1
    assert days == -(-len(seen) // 250)
    assert set(read.values()) == {1}  # and none is read twice


def test_the_same_day_again_gives_the_same_ledger_and_a_moved_one_refuses() -> None:
    seen, found = _world()
    work = _plan(EMPTY, seen)
    first = settle(EMPTY, work, found, day=D1, expected=EMPTY.digest)
    assert settle(EMPTY, work, found, day=D1, expected=EMPTY.digest) == first
    # Two at once: the second still holds the ledger of the day before.
    with _refused("ledger_moved"):
        settle(first, work, found, day=D1 + timedelta(days=1), expected=EMPTY.digest)
    with _refused("ledger_moved"):
        settle(first, work, found, day=D1 + timedelta(days=1), expected=first.digest)
    with _refused("register_is_not_earlier"):
        _next(first, _plan(first, seen), [], days=0)


def test_what_is_not_seen_is_never_closed() -> None:
    ledger, seen = _first_day()
    left = [one for one in seen if one.candidate != "meeting-0005"]
    work = _plan(ledger, left, days=1)
    assert work.not_observed == ("meeting-0005",)
    after = {line.candidate: line for line in _next(ledger, work, []).lines}
    assert after["meeting-0005"].disposition == "not_observed"
    assert after["meeting-0005"].obligations == ("OB-meeting-0005",)
    # A lane that was not read to the end says nothing about what it did not show.
    work = _plan(ledger, left, days=1, enumerated=[MAIL])
    assert (work.not_observed, work.unknown) == ((), ("meeting-0005",))
    # Seen again, it is read again.
    back = _next(ledger, _plan(ledger, left, days=1), [])
    assert _plan(back, seen, days=2).read["meeting-0005"] == "unresolved"


def test_late_and_older_versions_do_not_replace_the_ledgers() -> None:
    ledger, seen = _first_day()
    cutoff = CUTOFF + timedelta(days=1)
    seen[320] = _seen(seen[320].candidate, MAIL, "v2", cutoff.isoformat())
    work = _plan(ledger, seen, days=1)
    assert work.next_day == (seen[320].candidate,)
    assert seen[320].candidate not in work.read
    seen[320] = _seen(
        seen[320].candidate, MAIL, "v2", (cutoff - timedelta(microseconds=1)).isoformat()
    )
    assert _plan(ledger, seen, days=1).read[seen[320].candidate] == "changed"
    older = (CUTOFF - timedelta(days=3)).isoformat()
    seen[320] = _seen(seen[320].candidate, MAIL, "v0", older)
    assert _plan(ledger, seen, days=1).older == (seen[320].candidate,)


def test_what_arrived_nobody_knows_when_is_read_and_said() -> None:
    """The owner's decision of 2026-12-29: kept, and the report says that it is not known."""
    ledger, seen = _first_day()
    names = [seen[320].candidate, "meeting-new"]
    seen[320] = replace(seen[320], version="v2", readable_by=None)
    seen.append(_seen("meeting-new", MEETINGS, at=None))
    work = _plan(ledger, seen, days=1)
    assert (work.next_day, [work.read[name] for name in names]) == ((), ["unordered", "new"])
    found = [
        Finding(names[0], "irrelevant", (), "Another job."),
        Finding("meeting-new", "new", ("OB-new",)),
    ]
    after = _next(ledger, work, found)
    assert unknown_arrival(after) == {MAIL: 1, MEETINGS: 1}
    assert unknown_order(after) == {MAIL: 1}  # the new one has no earlier version
    assert read_ledger(json.loads(json.dumps(ledger_document(after)))) == after
    # Read and settled, it is said on that day only; a known version after it is a change.
    quiet = _next(after, _plan(after, seen, days=2), [], 2)
    assert (unknown_arrival(quiet), unknown_order(quiet)) == ({}, {})
    # The ledger's version is the one without an arrival now: which is newer is as unknown.
    seen[320] = replace(seen[320], version="v3", readable_by=EARLY)
    work = _plan(after, seen, days=2)
    assert work.read[names[0]] == "unordered"
    third = _next(after, work, [found[0]], 2)
    assert (unknown_arrival(third), unknown_order(third)) == ({}, {MAIL: 1})
    # Both known again: a change like any other.
    seen[320] = replace(seen[320], version="v4")
    work = _plan(third, seen, days=3)
    assert work.read[names[0]] == "changed"
    assert unknown_order(_next(third, work, [found[0]], 3)) == {}


def test_closed_and_opened_again_on_later_evidence() -> None:
    ledger, seen = _first_day()
    place = next(i for i, one in enumerate(seen) if one.candidate == "meeting-0007")
    owed = ("OB-meeting-0007",)
    for days, version, how in ((1, "v2", "resolved"), (2, "v3", "changed")):
        at = (CUTOFF + timedelta(hours=days * 20)).isoformat()
        seen[place] = _seen("meeting-0007", MEETINGS, version, at)
        work = _plan(ledger, seen, days=days)
        assert work.read["meeting-0007"] == "changed"
        proof = "Minutes, item 4." if how == "resolved" else ""
        found = [Finding("meeting-0007", how, owed, proof)]
        ledger = _next(ledger, work, found, days)
        line = next(one for one in ledger.lines if one.candidate == "meeting-0007")
        assert (line.disposition, line.obligations) == (how, owed)


def test_a_changed_candidate_that_nobody_read_is_not_settled() -> None:
    ledger, seen = _first_day()
    places = {one.candidate: i for i, one in enumerate(seen)}
    closed = next(line.candidate for line in ledger.lines if line.thread_class == "resolved")
    for name in (closed, "other-0001"):
        seen[places[name]] = replace(seen[places[name]], version="v2")
    # A second look at what is settled and unchanged leaves it settled when it is not reached.
    work = _plan(ledger, seen, days=1, overlap={"meeting-0001", "other-0002"})
    after = _next(ledger, work, [])
    lines = {line.candidate: line for line in after.lines}
    for name, stands in ((closed, "unclear"), ("other-0001", None)):
        line = lines[name]
        assert (line.disposition, line.reason, line.thread_class) == ("waiting", "", stands)
    assert (thread_counts(after)["resolved"], thread_counts(after)["unclear"]) == (45, 243)
    before = {line.candidate: line for line in ledger.lines}
    assert all(lines[name] == before[name] for name in ("meeting-0001", "other-0002"))
    reasons = {one["candidate"]: one["reason"] for one in inventory(after)}
    assert reasons[closed] == "Seen and not read, days waited: 1."
    assert unsettled(after) == {MAIL: 242 + 38 + 2}
    follows(ledger, after)


def test_a_ledger_that_lost_something_since_an_earlier_day_is_refused() -> None:
    ledger, seen = _first_day()
    after = _next(ledger, _plan(ledger, seen, days=1), [])
    for lost, code in (
        (after.lines[1:], "candidate_dropped"),
        (tuple(replace(line, obligations=()) for line in after.lines), "obligation_lost"),
    ):
        with _refused(code):
            follows(ledger, replace(after, lines=lost))
    with _refused("register_is_not_earlier"):
        follows(after, ledger)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"candidates": None}, "wrong_fields"),
        ({"candidates": ["t1"]}, "wrong_fields"),
        ({"operating_date": 5}, "bad_date"),
        ({"operating_date": "today"}, "bad_date"),
        ({"obligations": "OB-1"}, "wrong_fields"),
        ({"obligations": [1]}, "wrong_fields"),
        ({"reason": None}, "wrong_fields"),
        ({"waited": "1"}, "wrong_fields"),
        ({"unordered": 1}, "wrong_fields"),
        ({"thread_class": "done"}, "wrong_fields"),
        ({"disposition": "done"}, "wrong_fields"),
        ({"readable_by": "yesterday"}, "bad_date"),
        ({"basis": None}, "wrong_fields"),
        ({"schema": "tbr-daily-candidate-ledger/1.0"}, "another_ledger"),
        ({"enumerated": "MEETINGS"}, "wrong_fields"),
        ({"enumerated": [1]}, "wrong_fields"),
        ({"due": "soon"}, "bad_date"),
        ({"read_on": 3}, "bad_date"),
    ],
)
def test_a_malformed_ledger_is_refused_by_a_closed_code(change: dict[str, Any], code: str) -> None:
    ledger = settle(EMPTY, _plan(EMPTY, _ONE), [], day=D1, expected=EMPTY.digest)
    said_of = json.loads(json.dumps(ledger_document(ledger)))
    assert read_ledger(said_of) == ledger
    if set(change) <= set(said_of):
        said_of |= change
    else:
        said_of["candidates"][0] |= change
    with _refused(code):
        read_ledger(said_of)


_ONE: Final = [_seen("t1", MAIL), _seen("m1", MEETINGS), _seen("m2", MEETINGS)]


@pytest.mark.parametrize(
    ("found", "code"),
    [
        (Finding("m1", "resolved"), "candidate_not_disposed"),
        (Finding("m1", "irrelevant"), "candidate_not_disposed"),
        (Finding("m1", "held", (), "Cut."), "held_without_a_next_step"),
        (Finding("m1", "new"), "candidate_without_its_obligation"),
        (Finding("m1", "irrelevant", ("OB-1",), "Other job."), "irrelevant_with_an_obligation"),
        (Finding("m1", "done", ("OB-1",)), "unknown_disposition"),
        (Finding("m9", "new", ("OB-1",)), "finding_not_planned"),
        (Finding("t1", "new", ("OB-1",)), "thread_classes"),
        (Finding("t1", "new", ("OB-1",), thread_class="resolved"), "thread_classes"),
        (Finding("m1", "new", ("OB-1",), thread_class="unclear"), "thread_classes"),
    ],
)
def test_what_must_not_be_said_quietly_is_refused(found: Finding, code: str) -> None:
    with _refused(code):
        settle(EMPTY, _plan(EMPTY, _ONE), [found], day=D1, expected=EMPTY.digest)


def test_like_names_are_never_joined_without_a_reason() -> None:
    work = _plan(EMPTY, _ONE)
    pair = [Finding("m1", "new", ("OB-1",)), Finding("m2", "new", ("OB-1",))]
    with _refused("joined_without_a_reason at m2"):
        settle(EMPTY, work, pair, day=D1, expected=EMPTY.digest)
    pair[1] = replace(pair[1], same_because="Both name submittal 14, due Feb. 12.")
    joined = settle(EMPTY, work, pair, day=D1, expected=EMPTY.digest)
    assert [line.obligations for line in joined.lines][:2] == [("OB-1",), ("OB-1",)]


def test_a_changed_candidate_cannot_lose_an_obligation() -> None:
    work = _plan(EMPTY, _ONE)
    two = [Finding("m1", "new", ("OB-1", "OB-2"))]
    ledger = settle(EMPTY, work, two, day=D1, expected=EMPTY.digest)
    seen = [replace(_ONE[1], version="v2")]
    work = _plan(ledger, seen, days=1)
    with _refused("obligation_lost"):
        _next(ledger, work, [Finding("m1", "changed", ("OB-2",))])


def _reported(ledger: Ledger) -> dict[str, Any]:
    lanes = {"MEETINGS": "m", "PROJECT_CONTROLS": "r"}
    proposals = [item(f"HB-{lane}") for lane in lanes.values()]
    return said(proposals) | {
        "inventory": inventory(ledger),
        "threads": thread_counts(ledger),
        "candidates": ledger_document(ledger),
    }


def test_the_daily_report_counts_the_ledger_itself() -> None:
    seen = [
        _seen("t1", MAIL),
        _seen("m1", MEETINGS),
        _seen("r1", CONTROLS),
        _seen("r2", CONTROLS),
        _seen("r3", CONTROLS),
    ]
    work = _plan(EMPTY, seen)
    found = [
        Finding("t1", "held", (), "The body is cut.", "Read the export.", thread_class="unclear"),
        Finding("m1", "new", ("HB-m", "HB-r")),
        Finding("r1", "new", ("HB-r",), same_because="The same row number."),
        Finding("r2", "irrelevant", (), "Another job."),
    ]
    ledger = settle(EMPTY, work, found, day=DAY, expected=EMPTY.digest)
    entries = {one["candidate"]: one["goes_to"] for one in inventory(ledger)}
    assert entries == {
        "m1": "obligation",
        "m1#2": "obligation",
        "r1": "obligation",
        "r2": "excluded",
        "r3": "held",  # seen and not reached: named, not dropped
        "t1": "held",
    }
    day = _reported(ledger)
    register, made = _day(day)
    lanes = check_inventory(day["inventory"], day["threads"], register, LANES, held=True)
    assert lanes[CONTROLS] == 3
    # The day said it covered everything; two items are not settled, so it did not.
    assert day["coverage"]["gaps"] == []
    shown = json.dumps(made.projection)
    gap = "2 items found and not settled yet (correspondence 1, project controls 1)."
    assert f"Not complete: {gap}" in shown
    assert "all six research lanes, complete" not in shown
    assert "in all that was checked" not in shown
    # Without the ledger nothing counts them, so none may be left open.
    bare = {name: value for name, value in day.items() if name != "candidates"}
    with _refused("candidate_not_disposed"):
        _day(bare)
    # What the day says of itself is counted again, never taken as said.
    for planted in (
        {"threads": day["threads"] | {"unclear": 0, "resolved": 1}},
        {"inventory": day["inventory"][:-1]},
        {"candidates": day["candidates"] | {"operating_date": "2027-02-08"}},
    ):
        with pytest.raises(DailyBriefHold, match="candidates_do_not_add_up"):
            _day(day | planted)


def _day(day: dict[str, Any], **more: Any) -> Any:  # noqa: ANN401
    return _planned(day, DAY, prior=empty_register(), **more)


def test_an_older_report_without_a_ledger_is_read_as_before() -> None:
    assert "candidates" not in said([item("HB-A")])
    with pytest.raises(DailyBriefHold, match="candidates_missing"):
        _day(said([item("HB-A")]), earlier=ledger_document(EMPTY))
    register, _ = _day(said([item("HB-A")]))
    assert [one.id for one in register.items] == ["HB-A"]


def _shown(ledger: Ledger, **more: Any) -> str:  # noqa: ANN401
    _, made = _day(_reported(ledger), **more)
    return json.dumps(made.projection)


_BEGINS: Final = "The list of items begins with this day"
_BOTH: Final = [Finding("m1", "new", ("HB-m",)), Finding("r1", "new", ("HB-r",))]


def test_a_day_is_complete_only_when_its_ledger_says_so() -> None:
    """N4: a lane not read to its end, no earlier ledger to compare with, an unknown arrival."""
    seen = [_seen("m1", MEETINGS), _seen("r1", CONTROLS)]
    complete = "all six research lanes, complete"
    first = settle(EMPTY, _plan(EMPTY, seen), _BOTH, day=DAY, expected=EMPTY.digest)
    shown = _shown(first)
    # Nothing to compare the first with; nobody can tell it from one begun again.
    assert first.basis == "" and f"Not complete: {_BEGINS}" in shown and complete not in shown

    some = [lane for lane in LANES if lane != MEETINGS]
    short = settle(
        EMPTY, _plan(EMPTY, seen, enumerated=some), _BOTH, day=DAY, expected=EMPTY.digest
    )
    shown = _shown(short)
    assert "Not complete: Not read to the end: meetings." in shown and complete not in shown

    start = Ledger("2027-02-01")
    prior = settle(start, _plan(start, seen), _BOTH, day=DAY - _A_DAY, expected=start.digest)
    ledger = settle(prior, _plan(prior, seen), [], day=DAY, expected=prior.digest)
    shown = _shown(ledger, earlier=ledger_document(prior))
    assert complete in shown and _BEGINS not in shown
    other = replace(prior, lines=prior.lines[:1])  # not the ledger it was made on
    for more in ({}, {"earlier": ledger_document(other)}):
        shown = _shown(ledger, **more)
        assert "The items were not compared with those of the day before." in shown
        assert complete not in shown

    undated = [replace(seen[0], readable_by=None), seen[1]]
    ledger = settle(EMPTY, _plan(EMPTY, undated), _BOTH, day=DAY, expected=EMPTY.digest)
    shown = _shown(ledger)
    assert "1 item used without knowing when received (meetings 1)." in shown
    assert complete not in shown
    assert "read again" not in shown

    # Which of two versions is newer is not known: read again, and the report says why.
    prior = settle(start, _plan(start, seen), _BOTH, day=DAY - _A_DAY, expected=start.digest)
    prior = replace(prior, lines=(replace(prior.lines[0], readable_by=None), prior.lines[1]))
    work = _plan(prior, [replace(seen[0], version="v2"), seen[1]])
    ledger = settle(prior, work, _BOTH[:1], day=DAY, expected=prior.digest)
    shown = _shown(ledger, earlier=ledger_document(prior))
    assert "1 item read again: which of two versions is newer is not known (meetings 1)." in shown


def test_a_ledger_begun_afresh_on_a_later_day_was_compared_with_nothing() -> None:
    seen = [_seen("m1", MEETINGS), _seen("r1", CONTROLS)]
    ledger = settle(EMPTY, _plan(EMPTY, seen), _BOTH, day=DAY, expected=EMPTY.digest)
    register, _ = _planned(said([item("HB-A")]), DAY, prior=empty_register())
    assert register.items
    prior = register_document(replace(register, day=(DAY - _A_DAY).isoformat()))
    for more in ({}, {"earlier": ledger_document(EMPTY)}):
        _, made = _planned(_reported(ledger), DAY, prior=prior, **more)
        shown = json.dumps(made.projection)
        assert "The items were not compared with those of the day before." in shown
        assert "all six research lanes, complete" not in shown
        assert _BEGINS not in shown
    # No action, and yet no first day: something was dealt with, or put off, before.
    for more in ({"notes": ["ntf_" + "0" * 24]}, {"next_day": ["HB-A"]}):
        _, made = _planned(_reported(ledger), DAY, prior=empty_register() | more)
        shown = json.dumps(made.projection)
        assert "The items were not compared with those of the day before." in shown


_A_DAY: Final = timedelta(days=1)


def test_the_report_compares_its_ledger_with_the_earlier_one() -> None:
    seen = [_seen("m1", MEETINGS), _seen("r1", CONTROLS)]
    found = [
        Finding("m1", "new", ("HB-m",)),
        Finding("r1", "new", ("HB-r",)),
    ]
    ledger = settle(EMPTY, _plan(EMPTY, seen), found, day=DAY, expected=EMPTY.digest)
    _, made = _day(_reported(ledger), earlier=ledger_document(EMPTY))
    assert _BEGINS in json.dumps(made.projection)
    lost = ledger_document(replace(ledger, day=EMPTY.day))
    lost["candidates"] = [*lost["candidates"], lost["candidates"][0] | {"candidate": "gone"}]
    with _refused("candidate_dropped at gone"):
        _day(_reported(ledger), earlier=lost)
