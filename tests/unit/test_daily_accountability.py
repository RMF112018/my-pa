"""The daily report's obligations, priorities, notes and opening: the pure rules.

`tests.daily_accountability_fixtures.EXPECTED` was fixed before these rules were first run.
Every name, record and number is fictional.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Final

import pytest

from my_pa.application.daily_notebook_feedback import feedback_of
from my_pa.domain.meeting.notebook import PAGE_HEIGHT
from my_pa.domain.reports.daily_accountability import (
    AccountabilityError,
    Register,
    advance,
    firm,
    latest_evidence,
    read_register,
    register_document,
    tier,
    working_days_after,
)
from my_pa.domain.reports.daily_brief import (
    anchors_of,
    day_times,
    is_operating_day,
    next_day,
    notebook_of,
)
from my_pa.domain.reports.daily_brief_markdown import compose
from my_pa.domain.reports.daily_brief_notebook import OPENING, changed_texts, missing_words
from my_pa.domain.reports.daily_feedback import (
    Anchor,
    Anchors,
    AnchorsError,
    Note,
    NotesArea,
    anchors_document,
    erased,
    feedback_document,
    ink_bands,
    interpret,
    printable,
    read_anchors,
    read_feedback,
    resolved,
    same_words,
)
from my_pa.domain.reports.daily_opening import ADDITIONAL
from my_pa.infrastructure.meeting_notebooks.pages import compare_pages, grayscale_png
from tests.daily_accountability_fixtures import (
    DAY,
    EXPECTED,
    OWNER,
    busy_day,
    empty_register,
    full_day,
    item,
    quiet_day,
    said,
)
from tests.meeting_notebook_fixtures import notebook_pdf

NEXT = DAY + timedelta(days=1)
CUTOFF = day_times(NEXT).cutoff
BEFORE_DAY = "2027-02-08T20:00:00+00:00"
BEFORE = (CUTOFF - timedelta(hours=8)).isoformat()


def _planned(found: dict[str, Any], day: date = DAY, **more: Any) -> tuple[Register, Any]:  # noqa: ANN401
    arguments: dict[str, Any] = {"prior": empty_register(), "feedback": [], "limited": False} | more
    return next_day(day, found, measure=notebook_pdf().measure, **arguments)


def _refused(code: str, found: dict[str, Any]) -> None:
    with pytest.raises(AccountabilityError) as refused:
        _planned(found)
    assert refused.value.code == code


# --- priority and place ----------------------------------------------------------------------


def test_every_action_is_where_a_careful_reader_put_it() -> None:
    _, plan = _planned(full_day())
    for name, (level, section) in EXPECTED.items():
        assert plan.tiers[name] == level, name
        assert plan.homes[name] == (section or "Accountability register", section is not None), name
    assert sorted(plan.numbers.values()) == list(range(1, len(EXPECTED) + 1))


def _rows(plan: Any, title: str) -> list[list[str]]:  # noqa: ANN401
    (section,) = [s for s in plan.projection["sections"] if s["title"] == title]
    return [row for b in section["blocks"] if b["type"] == "table" for row in b["rows"]]


def test_the_opening_says_who_what_when_and_why() -> None:
    _, plan = _planned(full_day())
    rows = {row[0]: row for title in OPENING for row in _rows(plan, title)}
    number = {name: str(n) for name, n in plan.numbers.items()}
    assert rows[number["HB-TANK"]][1:5] == [
        "Dana Reyes",
        "Release or stop the tank pad pour.",
        "Due today, 2 p.m. ET (committed)",
        "Concrete is booked for 2 p.m. and the design reply covers the old load.",
    ]
    assert rows[number["HB-PRICE"]][2] == "Overdue: Feb 5 (committed)"
    # A recommendation is said to be one, beside the plan's own date.
    assert rows[number["HB-BUYOUT"]][2] == "Act today (recommended); Feb 19 (target)"
    assert rows[number["HB-REPLY1"]][1] == "Lee Arden"
    assert rows[number["HB-OWNERLESS"]][1] == "No owner confirmed"
    assert rows[number["HB-OWNERLESS"]][3] == "Verify today; no confirmed date"
    text = str(plan.projection["sections"][0])
    assert f"1 more open response, not for today: No. {number['HB-REPLY3']}" in text


def test_a_quiet_day_is_one_page_and_an_unchecked_one_is_no_all_clear() -> None:
    measure = notebook_pdf().measure
    _, plan = _planned(quiet_day())
    composed = compose(plan.projection, day=DAY)
    drawn = notebook_of(DAY, composed.body, measure, limited=False)
    assert drawn.opening == 1 and drawn.layout.pages[0].kind == "opening"
    empty = said([], gaps=("The mail of Feb. 8 was read only in part.",))
    _, plan = _planned(empty)
    opening = str(plan.projection["sections"][:2])
    assert "Not complete: The mail of Feb. 8 was read only in part." in opening
    assert opening.count("this is no all-clear") == 4
    assert "in all that was checked" not in opening
    _, plan = _planned(said([]))
    assert "no all-clear" not in str(plan.projection["sections"][:2])
    unsaid = said([])
    unsaid["coverage"]["replies"] = False
    _refused("gap_not_said", unsaid)


@pytest.mark.parametrize("many", [12, 60, 150])
def test_a_high_volume_is_grouped_and_nothing_is_lost(many: int) -> None:
    measure = notebook_pdf().measure
    _, plan = _planned(busy_day(many))
    composed = compose(plan.projection, day=DAY)
    drawn = notebook_of(DAY, composed.body, measure, limited=False)
    assert drawn.opening == 2
    texts = [op.text for p in drawn.layout.pages for op in p.operations if hasattr(op, "text")]
    assert missing_words(drawn.brief, texts) == ()
    assert changed_texts(drawn.brief, composed.texts) == ()
    # Each action of today has its own row in the opening or right after it, never both.
    today = {str(plan.numbers[name]) for name, tier in plan.tiers.items() if tier <= 1}
    shown = [row[0] for title in OPENING for row in _rows(plan, title) if row[0].isdigit()]
    more = [row[0] for row in _rows(plan, ADDITIONAL)]
    assert sorted(shown + more) == sorted(today)
    assert str(plan.numbers["HB-TANK"]) in shown
    # The groups count every row that is not shown, by exact number.
    counted = 0
    for title in OPENING:
        for row in _rows(plan, title):
            if row[-1].startswith("More: "):
                counted += int(row[1].split(",")[0])
    assert counted == len(more)
    # Every obligation is in the register section, and each has one home.
    placed = [p.placement for p in composed.placements if p.placement.startswith("home:")]
    assert sorted(placed) == sorted(f"home:{name}" for name in plan.numbers)
    register = [row[0] for row in _rows(plan, "Accountability register")]
    assert sorted(register) == sorted(str(n) for n in plan.numbers.values())


def test_what_must_be_seen_now_is_never_grouped() -> None:
    now = {"why": "It stops the site. " * 6, "evidence": "Site log.", "verify": False}
    many = [item(f"HB-NOW{n:02}", intervene=now, situation="Site") for n in range(20)]
    _refused("opening_does_not_fit", said(many))


def test_all_13_measures_with_their_own_digits() -> None:
    _, plan = _planned(full_day())
    rows = {row[0]: row[1:4] for row in _rows(plan, "Project Pulse")}
    assert len(rows) == 13
    assert rows["Prime approved (USD)"] == [
        "-$12,500.50",
        "-$16,500.50 since Feb. 5 (-412.5%)",
        "Feb. 8",
    ]
    # Nothing before: a change, and no share of zero.
    assert rows["Commitment pending (USD)"][1] == "+$3 since Feb. 5"
    assert rows["Coord unknown (count)"] == ["Unknown", "Not comparable", "No date"]
    short = full_day()
    short["pulse"] = short["pulse"][:12]
    _refused("not_the_13_measures", short)


# --- what research may and may not say -------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"accountable": "Dana Reyes"}, "owner_and_its_basis_differ"),
        ({"owner_basis": "verified"}, "owner_and_its_basis_differ"),
        (
            {"due": {"day": "2027-02-09", "kind": "committed", "evidence": ""}},
            "due_without_its_basis",
        ),
        ({"due": {"day": "soon", "kind": "committed", "evidence": "Mail."}}, "bad_date"),
        ({"act_today": {"why": "It is urgent.", "evidence": " "}}, "urgent_without_a_reason"),
        ({"state": "closed"}, "closed_without_proof"),
        (
            {
                "state": "closed",
                "closure": {"proof": "sent_item", "evidence": "Mail sent."},
                "controlling_record": "RFI 114",
            },
            "record_not_closed_by_this",
        ),
        ({"state": "owner_reported_done"}, "only_a_note_says_this"),
        ({"kind": "personal_reply"}, "reply_without_a_recipient"),
        ({"evidence": []}, "no_evidence"),
        ({"change": "new"}, "history_is_not_proposed"),
        ({"colour": "red"}, "wrong_fields"),
    ],
)
def test_an_obligation_that_is_not_whole_is_refused(change: dict[str, Any], code: str) -> None:
    one = item("HB-X")
    found = said([one])
    found["proposals"] = [one | change]
    _refused(code, found)


def test_every_candidate_goes_somewhere() -> None:
    for change, code in (
        ({"goes_to": "obligation", "obligation": "HB-NOWHERE"}, "candidate_without_its_obligation"),
        ({"goes_to": "excluded", "reason": " "}, "candidate_not_disposed"),
        ({"lane": "RUMOUR"}, "unknown_lane"),
    ):
        found = quiet_day()
        found["inventory"][-1] |= change
        _refused(code, found)
    found = quiet_day()
    del found["inventory"][0]
    _refused("obligation_without_a_candidate", found)
    found = quiet_day()
    del found["threads"]["unclear"]
    _refused("thread_classes", found)


def test_evidence_after_the_cutoff_waits_for_the_next_report() -> None:
    late = item("HB-LATE")
    late["evidence"][0]["available_at"] = day_times(DAY).cutoff.isoformat()
    register, plan = _planned(said([late]))
    assert register.next_day == ("HB-LATE",) and plan.numbers == {}
    assert "1 found after today's cutoff" in str(plan.projection)


def test_evidence_of_an_unknown_arrival_says_so() -> None:
    one = item("HB-X", kind="personal_action")
    one["evidence"][0]["available_at"] = None
    _, plan = _planned(said([one]))
    text = str(plan.projection)
    assert (
        text.count("(when it reached us is not known)") == 2
    )  # the details, and the register or the owed list
    _, plan = _planned(full_day())
    assert "reached us" not in str(plan.projection)


_MAIL = {
    "text": "Mail of Feb. 8.",
    "lane": "CORRESPONDENCE",
    "basis": "record",
    "available_at": BEFORE_DAY,
}

#: What a source may say, and the state it leaves: name, the finding, the state, or a refusal.
_SOURCES: tuple[tuple[str, dict[str, Any], str], ...] = (
    # A log row marked done while the record itself is open: the record decides.
    (
        "log row against its record",
        {
            "controlling_record": "Submittal 07-1",
            "state": "closed",
            "closure": {"proof": "recipient_confirmation", "evidence": "Log row says done."},
        },
        "record_not_closed_by_this",
    ),
    (
        "record disposition",
        {
            "controlling_record": "Submittal 07-1",
            "state": "closed",
            "closure": {"proof": "record_disposition", "evidence": "Returned, no exceptions."},
        },
        "closed",
    ),
    # An answered RFI is not a closed one, and a sent promise is no delivery.
    ("answered, not closed", {"controlling_record": "RFI 9", "facts": ["Answered."]}, "open"),
    ("a promise in sent mail", {"kind": "personal_reply", "recipient": "Jo Finch"}, "open"),
    ("a partial reply", {"state": "unclear", "facts": ["Two of three points."]}, "unclear"),
    (
        "the whole answer in sent mail",
        {
            "kind": "personal_reply",
            "recipient": "Jo Finch",
            "state": "closed",
            "closure": {"proof": "sent_item", "evidence": "Sent Feb. 8 with all three points."},
        },
        "closed",
    ),
    (
        "a newer request in its place",
        {"state": "closed", "closure": {"proof": "superseded", "evidence": "Asked anew."}},
        "closed",
    ),
    ("a meeting that was cancelled", {"state": "closed", "closure": None}, "closed_without_proof"),
    (
        "said in a meeting's notes",
        {"state": "closed", "closure": {"proof": "calendar", "evidence": "It took place."}},
        "closed_without_proof",
    ),
    ("a copied recipient is no owner", {"accountable": "Kim Sato"}, "owner_and_its_basis_differ"),
    (
        "a role that is only likely",
        {"accountable": "Kim Sato", "owner_basis": "unverified"},
        "open",
    ),
    ("another firm's part", {"kind": "external_wait", "state": "waiting"}, "waiting"),
)


@pytest.mark.parametrize(
    ("change", "expected"), [s[1:] for s in _SOURCES], ids=[s[0] for s in _SOURCES]
)
def test_a_source_says_what_it_can_prove(change: dict[str, Any], expected: str) -> None:
    given = {"evidence": [_MAIL]} | change
    if "accountable" not in given and given.get("kind") == "personal_reply":
        given |= {"accountable": OWNER, "owner_basis": "verified"}
    found = said([item("HB-X", **given)])
    if expected in ("open", "closed", "unclear", "waiting"):
        register, _ = _planned(found)
        assert [made.state for made in register.items] == [expected]
    else:
        _refused(expected, found)


def test_one_thread_can_hold_an_action_and_a_reply() -> None:
    both = [
        item("HB-DO", kind="personal_action", requester="Jo Finch", evidence=[_MAIL]),
        item("HB-SAY", kind="personal_reply", recipient="Jo Finch", evidence=[_MAIL]),
    ]
    found = said(both)
    again = {"candidate": "cand-forward", "lane": "CORRESPONDENCE", "reason": ""}
    found["inventory"].append(again | {"goes_to": "duplicate", "obligation": "HB-SAY"})
    found["threads"] = dict.fromkeys(found["threads"], 0) | {"action owed by me": 1}
    register, plan = _planned(found)
    assert len(register.items) == 2  # the forwarded copy is no third one
    owed = str(_rows(plan, "Correspondence follow-up"))
    assert owed.count("Jo Finch") == 2


def test_what_nobody_looked_at_is_carried_and_says_so() -> None:
    old = item("HB-OLD", kind="personal_reply", recipient="Jo Finch")
    first, _ = _planned(said([old]))
    register, plan = _planned(said([], day=NEXT), NEXT, prior=register_document(first))
    assert [(made.id, made.state) for made in register.items] == [("HB-OLD", "open")]
    assert register.items[0].change_said == "Not checked again today; carried as it was."
    assert "Jo Finch" in str(_rows(plan, "Correspondence follow-up"))


def test_near_days_skip_weekends_and_holidays() -> None:
    assert working_days_after(date(2027, 5, 27), 3, is_operating_day) == date(2027, 6, 2)


# --- the owner's notes -----------------------------------------------------------------------


def _note(name: str, directive: str, **more: Any) -> Note:  # noqa: ANN401
    made = Note(
        key=f"ntf_{name}_{directive}",
        operating_date=DAY.isoformat(),
        page=1,
        label="1",
        item=name,
        text=directive,
        directive=directive,
        status="clear",
        reason="",
        question="",
        confidence="high",
        observed_at=BEFORE,
        available_at=BEFORE,
        read_version=1,
    )
    return replace(made, **more)


def _after(
    note: Note,
    one: dict[str, Any],
    finding: str = "no_evidence",
    **more: Any,  # noqa: ANN401
) -> tuple[Any, Any, Register]:
    """The obligation after one note on it, the note's outcome, and the register."""
    first = advance(
        read_register(empty_register()),
        day=DAY,
        cutoff=day_times(DAY).cutoff,
        owner=OWNER,
        proposals=[one],
        notes=(),
        answers={},
        roster=(),
    )
    answer = {"finding": finding} | (
        {} if finding == "no_evidence" else {"evidence": "Log of Feb. 9."}
    )
    arguments: dict[str, Any] = {
        "day": NEXT,
        "cutoff": CUTOFF,
        "owner": OWNER,
        "proposals": [one],
        "notes": [note],
        "answers": {note.key: answer},
        "roster": [{"name": "Kim Sato"}, {"name": "Kim Osei"}, {"name": "Al Moor"}],
    }
    register = advance(first, **(arguments | more))
    assert advance(first, **(arguments | more)) == register
    # Through its document and back, and with the same note again, nothing moves.
    again = advance(
        read_register(copy.deepcopy(register_document(register))),
        **(arguments | more | {"day": NEXT + timedelta(days=1), "proposals": []}),
    )
    assert again.outcomes == ()
    assert [i.state for i in again.items] == [i.state for i in register.items]
    found = {made.id: made for made in register.items}
    return found[one["id"]], register.outcomes[0], register


_MINE = item("HB-A", kind="personal_action")
_ASKED = item("HB-A", kind="personal_action", requester="Lee Arden")
_RFI = item("HB-A", kind="personal_action", controlling_record="RFI 9")
_THEIRS = item("HB-A", accountable="Al Moor", owner_basis="verified")


@pytest.mark.parametrize(
    ("directive", "one", "finding", "state", "result"),
    [
        ("done", _MINE, "no_evidence", "owner_reported_done", "applied"),
        # The owner cannot close another's work, or a controlled record, by saying so.
        ("done", _THEIRS, "no_evidence", "open", "noted"),
        ("done", _RFI, "no_evidence", "open", "noted"),
        ("claim_closed", _RFI, "no_evidence", "open", "noted"),
        ("done", _MINE, "contradicts", "open", "conflict"),
        ("withdraw", _MINE, "no_evidence", "withdrawn", "applied"),
        ("withdraw", _ASKED, "no_evidence", "unclear", "applied"),
        ("attention", _MINE, "no_evidence", "open", "noted"),
    ],
)
def test_a_note_is_the_owners_word_and_no_proof(
    directive: str, one: dict[str, Any], finding: str, state: str, result: str
) -> None:
    made, outcome, _ = _after(_note("HB-A", directive), one, finding)
    assert (made.state, outcome.result) == (state, result)


def test_a_new_date_keeps_the_old_one() -> None:
    due = {"day": "2027-02-09", "kind": "contractual", "evidence": "Contract, art. 4."}
    note = _note("HB-A", "redate", value={"when": "2/12", "day": "2027-02-12"})
    made, _, _ = _after(note, _MINE | {"due": due})
    assert made.due is not None
    assert (made.due.day, made.due.kind) == ("2027-02-12", "owner_directed")
    assert [old.kind for old in made.earlier_dues] == ["contractual"]
    unclear = _note("HB-A", "redate", value={"when": "friday", "day": None})
    made, outcome, _ = _after(unclear, _MINE | {"due": due})
    assert made.due is not None and made.due.day == "2027-02-09"
    assert outcome.result == "clarify" and "Which day" in outcome.said


def test_a_person_is_asked_only_by_one_known_name() -> None:
    value = {"person": "Kim", "task": "check the slab"}
    _, outcome, register = _after(_note("HB-A", "delegate", value=value), _MINE)
    assert outcome.result == "clarify" and len(register.items) == 1
    value = {"person": "Al", "task": "check the slab", "when": "2/11", "day": "2027-02-11"}
    _, outcome, register = _after(_note("HB-A", "delegate", value=value), _MINE)
    new = register.items[1]
    assert (new.accountable, new.kind, new.chaser) == ("Al Moor", "team_action", OWNER)
    assert "not yet accepted" in new.change_said and new.due is not None


def test_only_later_evidence_reopens_what_the_owner_reported() -> None:
    note = _note("HB-A", "done")
    _, _, register = _after(note, _MINE)
    arguments: dict[str, Any] = {
        "day": NEXT + timedelta(days=1),
        "cutoff": day_times(NEXT + timedelta(days=1)).cutoff,
        "owner": OWNER,
        "proposals": [_MINE],
        "notes": [],
        "answers": {},
        "roster": [],
    }
    stands = advance(register, **arguments)
    assert stands.items[0].state == "owner_reported_done"
    old = {"evidence": "Mail of Feb. 8.", "available_at": "2027-02-08T12:00:00+00:00"}
    assert advance(register, **arguments, rechecks={"HB-A": old}).items[0].state != "open"
    new = {"evidence": "It came back Feb. 10.", "available_at": "2027-02-10T15:00:00+00:00"}
    again = advance(register, **arguments, rechecks={"HB-A": new}).items[0]
    assert (again.state, again.change) == ("open", "reopened")
    assert "It came back Feb. 10." in again.change_said


def _on(register: Register, days: int, *proposals: dict[str, Any], **more: Any) -> Register:  # noqa: ANN401
    day = NEXT + timedelta(days=days)
    arguments: dict[str, Any] = {
        "day": day,
        "cutoff": day_times(day).cutoff,
        "owner": OWNER,
        "proposals": proposals,
        "notes": [],
        "answers": {},
        "roster": [],
    }
    return advance(register, **arguments | more)


def test_later_evidence_counts_on_an_item_nobody_proposed_again() -> None:
    _, _, register = _after(_note("HB-A", "done"), _MINE)
    new = {"evidence": "Lee wrote that nothing came.", "available_at": "2027-02-10T15:00:00+00:00"}
    made = _on(register, 1, rechecks={"HB-A": new}).items[0]
    assert (made.state, made.change) == ("open", "reopened")
    assert "nothing came" in made.change_said and "nothing came" in latest_evidence(made).text
    with pytest.raises(AccountabilityError, match="recheck_of_an_unknown_obligation"):
        _on(register, 1, rechecks={"HB-ZZ": new})


def _closed() -> tuple[Register, dict[str, Any]]:
    """An item closed on its own evidence, and the proposal it once was."""
    register = _on(read_register(empty_register()), 0, _MINE)
    sent = [_seen("Sent mail of Feb. 10.", "2027-02-10T20:00:00+00:00")]
    proof = {"proof": "sent_item", "evidence": "Sent mail of Feb. 10."}
    over = _MINE | {"state": "closed", "closure": proof, "evidence": sent}
    return _on(register, 1, over), _MINE


def _seen(text: str, at: str | None) -> dict[str, Any]:
    return {"text": text, "lane": "CORRESPONDENCE", "basis": "record", "available_at": at}


def test_an_older_record_does_not_open_a_closed_item_again() -> None:
    register, old = _closed()
    assert register.items[0].state == "closed"
    made = _on(register, 2, old).items[0]
    assert (made.state, made.change) == ("closed", "unchanged")
    back = old | {"evidence": [_seen("It bounced on Feb. 11.", "2027-02-11T20:00:00+00:00")]}
    made = _on(register, 2, back).items[0]
    assert (made.state, made.change) == ("open", "reopened")


@pytest.mark.parametrize("directive", ["block", "withdraw", "redate"])
def test_a_note_on_an_item_closed_since_does_not_stop_the_day(directive: str) -> None:
    register, _ = _closed()
    value = {"block": {"until": "until May"}, "redate": {"when": "2/20", "day": "2027-02-20"}}
    note = _note("HB-A", directive, value=value.get(directive, {}))
    made = _on(register, 2, notes=[note], answers={note.key: {"finding": "no_evidence"}})
    assert made.items[0].state == "closed" and made.items[0].due == register.items[0].due
    assert (made.outcomes[0].result, made.items[0].change) == ("noted", "unchanged")


def test_the_owner_report_stands_whatever_open_state_a_lane_repeats() -> None:
    _, _, register = _after(_note("HB-A", "done"), _MINE)
    assert _on(register, 1, _MINE | {"state": "waiting"}).items[0].state == "owner_reported_done"
    # A hold that a lane reported ends when the lane says so.
    held = _on(register, 1, item("HB-B", state="blocked", blocker="No crane."))
    states = {one.id: one.state for one in _on(held, 2, item("HB-B")).items}
    assert states == {"HB-A": "owner_reported_done", "HB-B": "open"}


def test_a_contract_date_still_binds_beside_the_owners_later_one() -> None:
    due = {"day": "2027-02-12", "kind": "contractual", "evidence": "Contract, art. 4."}
    mine = _MINE | {"due": due}
    note = _note("HB-A", "redate", value={"when": "2/25", "day": "2027-02-25"})
    made, _, register = _after(note, mine)
    assert made.due is not None and made.due.day == "2027-02-25"
    assert firm(made) == date(2027, 2, 12)
    late = _on(register, 3, mine).items[0]
    assert tier(late, date(2027, 2, 13), horizon=date(2027, 2, 16)) == 1
    # A date the others move is kept and said, and the owner's own stands beside it.
    moved = _on(register, 1, mine | {"due": due | {"day": "2027-02-11"}}).items[0]
    assert firm(moved) == date(2027, 2, 11) and moved.due == made.due
    assert "Feb 11 (contract date)" in moved.change_said
    assert "2027-02-12" in [old.day for old in moved.earlier_dues]


def test_a_week_or_month_is_overdue_when_it_is_over() -> None:
    for given, precision, last in (
        ("2027-01-18", "week", date(2027, 1, 24)),
        ("2027-02-10", "month", date(2027, 2, 28)),
    ):
        due = {"day": given, "kind": "committed", "evidence": "Mail.", "precision": precision}
        made = _on(read_register(empty_register()), 0, _MINE | {"due": due}).items[0]
        assert firm(made) == last
        assert tier(made, last + timedelta(days=1), horizon=last + timedelta(days=3)) == 1


def test_a_question_is_asked_until_it_is_settled() -> None:
    held = _note("HB-A", "unknown", text="blue", status="held", reason="x", question="What is it?")
    first = _on(read_register(empty_register()), 0, _MINE, notes=[held])
    again = _on(read_register(json.loads(json.dumps(register_document(first)))), 1, notes=[held])
    assert again.outcomes == () and [one.said for one in again.asked] == ["What is it?"]
    shown = {held.key: {"finding": "confirms", "evidence": "Pat said so."}}
    assert _on(again, 2, answers=shown).asked == ()
    later = _note("HB-A", "attention", available_at="2027-02-11T20:00:00+00:00", key="ntf_later")
    answers = {later.key: {"finding": "no_evidence"}}
    # Another note on the action is no answer; one that names the question is.
    assert [one.said for one in _on(again, 2, notes=[later], answers=answers).asked] == [
        "What is it?"
    ]
    named = replace(later, value={"key": held.key})
    assert _on(again, 2, notes=[named], answers=answers).asked == ()
    when = {"when": "friday", "day": None}
    vague = _note("HB-A", "redate", value=when, key="ntf_vague")
    none = {"finding": "no_evidence"}
    first = _on(read_register(empty_register()), 0, _MINE, notes=[vague], answers={vague.key: none})
    assert len(first.asked) == 1
    clear = replace(vague, key="ntf_clear", value={"when": "2/12", "day": "2027-02-12"})
    assert _on(first, 1, notes=[clear], answers={clear.key: none}).asked == ()


def _entry(text: str | None, row: str | None = None, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "section": "notes" if row is None else "open_action_items",
        "row": row,
        "text": text,
        "blocked": False,
        "done": False,
        "cancel": False,
        "confidence": "high",
    } | more


def _settled(question: Note, later: Note, *, together: bool, **known_: Any) -> bool:  # noqa: ANN401
    """Whether the later note ends the question, read on another day or on the same one."""
    later = replace(later, available_at="2027-02-10T01:00:00+00:00")
    clear = [note for note in (question, later) if note.status == "clear"]
    more: dict[str, Any] = {"answers": {note.key: {"finding": "no_evidence"} for note in clear}}
    more |= known_
    known = [] if together else [question]
    first = _on(read_register(empty_register()), 0, _MINE, notes=known, **more)
    assert together or [one.note.key for one in first.asked] == [question.key]
    return question.key not in [
        one.note.key for one in _on(first, 1, notes=[question, later], **more).asked
    ]


@pytest.mark.parametrize("together", [True, False])
def test_the_owner_answers_a_question_by_writing(together: bool) -> None:
    (doubt,) = _notes(_entry("Done?", "1"))
    (done,) = _notes(_entry("Done", "1"), fresh=((495, 480),), before=(doubt,))
    (star,) = _notes(_entry("★", "1"))
    (date_,) = _notes(_entry("2/12", "1"))
    assert _settled(doubt, done, together=together)
    assert not _settled(doubt, date_, together=together)
    assert not _settled(doubt, star, together=together)
    # Who is meant is told by asking somebody; a wiped note by what ends the action.
    who = _note("HB-A", "delegate", value={"person": "Nobody", "task": "call"}, key="ntf_who")
    assert not _settled(who, done, together=together)


@pytest.mark.parametrize("together", [True, False])
@pytest.mark.parametrize(
    "words",
    [
        _entry("Pat has the old drawings", "1"),
        _entry("Dona", "1", confidence="low"),
        _entry("price the pump", "1", cancel=True),
        _entry("Lee called", "1", done=True),
    ],
)
def test_another_note_on_the_action_is_no_answer(words: dict[str, Any], together: bool) -> None:
    """D1: the owner's words stay in the report until something answers them."""
    (question,) = _notes(words)
    assert question.status == "held"
    more: dict[str, Any] = {"fresh": ((495, 480),), "before": (question,)}
    for said_ in ("Friday", "hold until Lee calls", "RFI closed", "Al to call Lee"):
        later = _notes(words, _entry(said_, "1"), **more)[-1]
        assert later.status == "clear" and "settles" not in later.value
        assert not _settled(question, later, together=together), said_
    (done,) = _notes(_entry("Done", "1"))
    # What is struck out was asked about: done or dropped. The rest says something of its own.
    struck = question.reason == "struck_out"
    assert _settled(question, done, together=together) == struck or question.text == "Dona"


def _next(register: Register, days: int, *notes: Note) -> Register:
    none = {note.key: {"finding": "no_evidence"} for note in notes}
    return _on(register, days, notes=notes, answers=none)


def test_done_in_a_later_notebook_ends_a_question_the_owner_has_seen() -> None:
    (question,) = _notes(_entry("Pat has the old drawings", "1"))
    first = _on(read_register(empty_register()), 0, _MINE, notes=[question])
    assert len(first.asked) == 1
    done = _note("HB-A", "done", available_at="2027-02-10T23:00:00+00:00")
    assert len(_next(first, 2, done).asked) == 1  # in the notebook that asks nothing yet
    later = replace(done, operating_date="2027-02-10")
    assert _next(first, 2, later).asked == ()
    # Both first known to one report: no report has asked it yet.
    start = _on(read_register(empty_register()), 0, _MINE)
    assert len(_next(start, 2, question, later).asked) == 1
    # Known only after that notebook was made: it did not ask, so nothing in it answers.
    late = replace(question, available_at="2027-02-10T12:00:00+00:00")
    start = _on(read_register(empty_register()), 0, _MINE)
    asked = _next(start, 2, late)
    late_done = replace(later, available_at="2027-02-11T23:00:00+00:00")
    assert len(_next(asked, 3, late_done).asked) == 1
    # Ink that nobody read may say anything: only reading it ends that.
    (ink,) = _all_notes(bands=((495, 480),))
    first = _on(read_register(empty_register()), 0, _MINE, notes=[ink])
    assert len(_next(first, 2, later).asked) == 1


def test_the_notebook_that_asks_is_told_by_its_cutoff() -> None:
    """S2: words read at 1 a.m. are asked in that day's notebook, and `Done` there ends them."""
    (question,) = _notes(_entry("Pat has the old drawings", "1"))
    start = _on(read_register(empty_register()), 0, _RFI)  # `Done` does not close an RFI
    done = _note(
        "HB-A", "done", operating_date="2027-02-10", available_at="2027-02-10T23:00:00+00:00"
    )
    for hour, left in (("06:00", 0), ("07:44", 0), ("07:45", 1)):  # 2:45 a.m. in New York
        read = replace(question, available_at=f"2027-02-10T{hour}:00+00:00")
        asked = _on(start, 1 if left == 0 else 2, notes=[read])
        assert len(asked.asked) == 1
        assert len(_next(asked, 3, done).asked) == left, hour


@pytest.mark.parametrize("directive", ["done", "withdraw"])
def test_a_question_on_an_action_that_is_over_is_asked_once_more(directive: str) -> None:
    """S2: there is no row left to answer it on."""
    who = _note("HB-A", "delegate", value={"person": "Zed", "task": "call"}, key="ntf_who")
    (ink,) = _all_notes(bands=((495, 480),))
    first = _next(_on(read_register(empty_register()), 0, _MINE), 1, who, ink)
    assert len(first.asked) == 2
    end = _note("HB-A", directive, available_at="2027-02-10T23:00:00+00:00")
    over = _next(first, 2, end)
    assert not over.items[0].is_open and len(over.asked) == 2
    kept = read_register(json.loads(json.dumps(register_document(over))))
    # Unread ink is still on its page, to be read or wiped.
    assert [one.note.key for one in _next(kept, 3).asked] == [ink.key]


def test_a_note_that_ended_an_action_can_still_be_taken_back() -> None:
    """N1: silence does not decide against the owner's last mark."""
    for words in ("Done", "no longer needed"):
        first, one = _fed(1, {1: (_ROW, None)}, {1: [_entry(words, "1")]})
        _, wiped = _fed(2, {1: ([], _ROW)}, {}, earlier=(first,))
        _, changed = _fed(
            2, {1: (_ROW, _ROW)}, {1: [_entry("not approved", "1")]}, earlier=(first,)
        )
        assert {note.reason for note in changed} == {"in_doubt", "erased"}
        for after in (wiped, changed):
            later = [replace(n, available_at="2027-02-10T23:00:00+00:00") for n in after]
            start = _on(read_register(empty_register()), 0, _MINE)
            day = _next(_next(start, 1, *one), 2, *later)
            assert not day.items[0].is_open and len(day.asked) == len(after)
            for days in (3, 4, 9):
                day = _next(read_register(json.loads(json.dumps(register_document(day)))), days)
                assert len(day.asked) == len(after), (words, days)
            # Proof of its own ends it: the action is closed, whatever the notes say.
            closed = item(
                "HB-A",
                kind="personal_action",
                state="closed",
                closure={"proof": "sent_item", "evidence": "Your mail of Feb. 11."},
            )
            shown = _on(day, 10, closed)
            assert shown.items[0].state == "closed"
            assert _next(shown, 11).asked == ()
    # Both on one morning: what was written after `Done` stays, what was written before ends.
    before = _note("HB-A", "unknown", status="held", reason="in_doubt", question="?", key="ntf_b")
    done = replace(_note("HB-A", "done"), available_at="2027-02-10T01:00:00+00:00")
    after_ = replace(before, key="ntf_a", text="x", available_at="2027-02-10T02:00:00+00:00")
    star = replace(_note("HB-A", "attention"), available_at="2027-02-10T03:00:00+00:00")
    # A star later still says nothing, so it does not end the question either.
    day = _next(_on(read_register(empty_register()), 0, _MINE), 1, before, done, after_, star)
    assert "ntf_a" in [one.note.key for one in day.asked]
    assert [one.note.key for one in _next(day, 2).asked] == ["ntf_a"]


def _days(register: Register, first: int, last: int, *notes: Note) -> list[int]:
    """How many questions each of these mornings asks."""
    asked = []
    for days in range(first, last + 1):
        document = json.loads(json.dumps(register_document(register)))
        register = _next(read_register(document), days, *notes)
        asked.append(len(register.asked))
    return asked


def test_a_wiped_mark_that_holds_no_more_is_not_asked_about_for_ever() -> None:
    """REVIEW-R03 P1: a lane opened the action again, so the wiped "Done" is taken back."""
    new = {"evidence": "Lee wrote that nothing came.", "available_at": "2027-02-11T15:00:00+00:00"}
    for words in ("Done", "no longer needed", "hold until Lee calls"):
        first, one = _fed(1, {1: (_ROW, None)}, {1: [_entry(words, "1")]})
        _, wiped = _fed(2, {1: ([], _ROW)}, {}, earlier=(first,))
        gone = [replace(note, available_at="2027-02-10T23:00:00+00:00") for note in wiped]
        day = _next(_on(read_register(empty_register()), 0, _MINE), 1, *one)
        day = _next(day, 2, *gone)
        assert [note.note.reason for note in day.asked] == ["erased"]
        assert _days(day, 3, 5) == [1, 1, 1], words  # nothing has taken it back yet
        opened = _on(day, 3, rechecks={"HB-A": new})
        assert (opened.items[0].state, opened.items[0].change) == ("open", "reopened")
        assert len(opened.asked) == 1 and _days(opened, 4, 5) == [0, 0], words


@pytest.mark.parametrize(
    ("words", "one"),
    [("Done", _THEIRS), ("Done", _RFI), ("no longer needed", _ASKED), ("due 2/12", _MINE)],
)
def test_a_wiped_mark_on_an_action_it_left_open_is_asked_about(
    words: str, one: dict[str, Any]
) -> None:
    first, notes = _fed(1, {1: (_ROW, None)}, {1: [_entry(words, "1")]})
    _, wiped = _fed(2, {1: ([], _ROW)}, {}, earlier=(first,))
    gone = [replace(note, available_at="2027-02-10T23:00:00+00:00") for note in wiped]
    day = _next(_on(read_register(empty_register()), 0, one), 1, *notes)
    assert day.items[0].is_open
    assert _days(_next(day, 2, *gone), 3, 5) == [1, 1, 1]


def test_unclear_words_wiped_from_an_action_that_is_over_end_their_question() -> None:
    """REVIEW-R03 P1: "Done" stands, and only the words written after it are wiped."""
    unclear = _entry("Pat has the old drawings", "1")
    first, done = _fed(1, {1: (_ROW, None)}, {1: [_entry("Done", "1")]})
    both = {1: [_entry("Done", "1"), unclear]}
    second, added = _fed(2, {1: (_ROW, _ROW)}, both, earlier=(first,))
    third, wiped = _fed(3, {1: (_ROW, _ROW)}, {1: [_entry("Done", "1")]}, earlier=(second, first))
    (question,) = [note for note in added if note.status == "held"]
    (gone,) = [note for note in wiped if note.reason == "held_words_gone"]
    assert (gone.value, gone.question) == ({"gone": [question.key]}, "")

    def at(day: int, *notes: Note) -> list[Note]:
        return [replace(note, available_at=f"2027-02-{day:02}T23:00:00+00:00") for note in notes]

    start = _next(_on(read_register(empty_register()), 0, _MINE), 1, *done)
    asked = _next(start, 2, *at(10, question))
    assert not asked.items[0].is_open
    assert _days(asked, 3, 5) == [1, 1, 1]
    assert _days(asked, 3, 5, *at(11, gone)) == [1, 0, 0]
    late = _next(asked, 3, *at(12, gone))  # read after that day's cutoff: no word of it yet
    assert len(late.asked) == 1 and late.outcomes == ()
    # On an open action the question stays: there is a row to answer on.
    open_ = _next(_on(read_register(empty_register()), 0, _MINE), 2, *at(10, question))
    assert _days(open_, 3, 5, *at(11, gone)) == [1, 1, 1]

    # Written once more, the same words are a new question, and the same one ever after.
    fourth, again = _fed(4, {1: (_ROW, _ROW)}, both, earlier=(third, second, first))
    (new,) = [note for note in again if note.status == "held" and note.reason != gone.reason]
    assert new.text == question.text and new.key != question.key
    assert _days(_next(asked, 3, *at(11, gone)), 4, 6, *at(12, new)) == [1, 1, 1]
    _, fifth = _fed(5, {1: (_ROW, _ROW)}, both, earlier=(fourth, third, second, first))
    assert new.key in {note.key for note in fifth}


def test_held_words_that_may_only_be_left_out_are_not_called_gone() -> None:
    first, (question,) = _fed(1, {1: (_ROW, None)}, {1: [_entry("Pat has the drawings", "1")]})
    done = {1: [_entry("Done", "1")]}
    for fresh in ([], None):  # no new ink on that row, or nobody knows where it is
        _, notes = _fed(2, {1: (_ROW, fresh)}, done, earlier=(first,))
        assert "held_words_gone" not in {note.reason for note in notes}
    # Read a little differently: the words are still there, and the question is settled.
    other = {1: [_entry("Pat has the drawing", "1")]}
    _, notes = _fed(2, {1: (_ROW, _ROW)}, other, earlier=(first,))
    assert [note.value for note in notes] == [{"settles": [question.key]}]


def test_a_request_is_answered_only_by_the_same_request() -> None:
    def to(person: str, task: str) -> Note:
        value = {"person": person, "task": task}
        return _note("HB-A", "delegate", value=value, key=f"ntf_{person}_{task}")

    question = to("Zed", "price the pump")
    lee = to("Lee", "call Al")
    roster = [{"name": "Lee Park"}]
    for together in (True, False):
        for other in (lee, to("Lee", "paint the pump")):
            assert not _settled(question, other, together=together, roster=roster)
        same = to("Lee", "price the pump")
        assert _settled(question, same, together=together, roster=roster)
        # A8: read a little differently before, it is the same request.
        otherwise = replace(question, reason="read_otherwise_before", text="Lee to price the pump")
        near = replace(to("Lee", "price the pumps"), text="Lee to price the pumps")
        assert _settled(otherwise, near, together=together, roster=roster)
        assert not _settled(question, near, together=together, roster=roster)


@pytest.mark.parametrize("together", [True, False])
def test_words_another_note_replaced_are_asked_about_once(together: bool) -> None:
    (old,) = _notes(_entry("Pat has the old drawings", "1"))
    (new,) = _notes(_entry("2/12", "1"), fresh=((495, 480),), before=(old,))
    assert new.value["replaces"] == [old.key] and "settles" not in new.value
    new = replace(new, available_at="2027-02-10T01:00:00+00:00")
    start = read_register(empty_register())
    first = _on(start, 0, _MINE, notes=[] if together else [old])
    second = _next(first, 1, *([old] if together else []), new)
    # Never seen by the owner: asked today, and not tomorrow. Seen yesterday: not again.
    assert [one.note.key for one in second.asked] == ([old.key] if together else [])
    kept = read_register(json.loads(json.dumps(register_document(second))))
    assert _next(kept, 2).asked == ()
    # A star replaces nothing, and nothing replaces a request.
    (star,) = _notes(_entry("★", "1"), fresh=((495, 480),), before=(old,))
    asked = replace(old, directive="delegate")
    (other,) = _notes(_entry("2/12", "1"), fresh=((495, 480),), before=(asked,))
    assert star.value == {} and "replaces" not in other.value


def test_words_read_better_later_settle_their_question() -> None:
    (old,) = _notes(_entry("hold untl Lee calls", "1", confidence="low"))
    (new,) = _notes(_entry("hold until Lee calls", "1"), fresh=((495, 480),), before=(old,))
    assert new.value["settles"] == [old.key]


def test_a_note_after_the_cutoff_replaces_nothing_yet() -> None:
    """A14."""
    (old,) = _notes(_entry("Pat has the old drawings", "1"))
    (new,) = _notes(_entry("2/12", "1"), fresh=((495, 480),), before=(old,))
    first = _on(read_register(empty_register()), 0, _MINE, notes=[old])
    late = replace(new, available_at="2027-02-11T08:00:00+00:00")
    second = _next(first, 1, late)
    assert [one.result for one in second.outcomes] == ["next_day"]
    assert [one.note.key for one in second.asked] == [old.key]
    assert _next(second, 2, late).asked == ()


def test_a_note_and_its_opposite_are_not_the_same_words() -> None:
    """S4."""
    assert not same_words("RFI 12 not approved", "RFI 12 approved")
    assert not same_words("Lee can't send the drawings", "Lee can send the drawings")
    for one, other in (("unapproved", "approved"), ("disapproved", "approved"), ("able", "unable")):
        assert not same_words(f"RFI 12 is {one} now", f"RFI 12 is {other} now")
    assert not same_words("the set is incomplete", "the set is complete")
    for one, other in (
        ("Un-approved", "approved"),
        ("dis-approved", "approved"),
        ("illegal", "legal"),
        ("il-legal", "legal"),
        ("without", "with"),
        ("with", "without"),
        ("non-compliant", "compliant"),
        *((f"un{dash}approved", "approved") for dash in ("\u2010", "\u2013", " ", " - ")),
        ("non compliant", "compliant"),
        ("in\u2013complete", "complete"),
        ("atypical", "typical"),
        ("typical", "a-typical"),
    ):
        assert not same_words(f"RFI 12 is {one} drawings", f"RFI 12 is {other} drawings")
    assert same_words("pour without the pump truck", "pour without the pump truk")
    assert same_words("the under slab drawings", "the undr slab drawings")
    assert same_words("RFI 12 is un approved", "RFI 12 is unapproved")
    assert same_words("RFI 12 is un\u2013approved", "RFI 12 is un-approved")
    assert same_words("run the pipe across the hall", "run the pipe cross the hall")
    assert same_words("send a typical detail", "send typical detail")
    assert same_words("RFI 12 approved?", "RFI 12 approved")
    assert same_words("RFI No. 12 approved", "RFI No 12 approved")
    (no,) = _notes(_entry("RFI 12 not approved", "1"))
    (yes,) = _notes(_entry("RFI 12 approved", "1"), fresh=((495, 480),), before=(no,))
    yes = replace(yes, available_at="2027-02-10T01:00:00+00:00")
    start = _on(read_register(empty_register()), 0, _MINE)
    morning = _next(start, 1, no, yes)
    assert [one.note.key for one in morning.asked] == [no.key]  # shown once
    assert _next(morning, 2).asked == ()


def test_another_number_is_another_thing() -> None:
    (doubt,) = _notes(_entry("RFI 12 closed?", "1"))
    (other,), (same,) = _notes(_entry("RFI 13 closed", "1")), _notes(_entry("RFI 12 closed", "1"))
    assert not _settled(doubt, other, together=False) and _settled(doubt, same, together=False)


def test_an_earlier_note_does_not_answer_a_later_question() -> None:
    """D3: read on one morning, `Done` and then `Done?`: the doubt came last."""
    (done,), (doubt,) = _notes(_entry("Done", "1")), _notes(_entry("Done?", "1"))
    doubt = replace(doubt, available_at="2027-02-10T01:00:00+00:00")
    first = _on(read_register(empty_register()), 0, _MINE)
    assert [one.note.key for one in _next(first, 1, done, doubt).asked] == [doubt.key]
    # A4: at one moment nobody knows which came first.
    same = replace(done, available_at=doubt.available_at)
    assert [one.note.key for one in _next(first, 1, same, doubt).asked] == [doubt.key]
    done = replace(done, available_at="2027-02-10T02:00:00+00:00")
    assert _next(first, 1, done, doubt).asked == ()


def test_a_wiped_note_is_settled_only_by_what_ends_the_action() -> None:
    (old,) = _notes(_entry("★", "1"))
    (gone,) = erased(_ANCHORS, (old,), (), fresh={1: ((495, 480),)}, pages=[1], available_at=BEFORE)
    (date_,), (done,) = _notes(_entry("2/12", "1")), _notes(_entry("Done", "1"))
    none = {note.key: {"finding": "no_evidence"} for note in (old, date_, done)}
    first = _on(read_register(empty_register()), 0, _MINE, notes=[old], answers=none)
    asked = _on(first, 1, notes=[gone], answers=none)
    assert [one.note.key for one in asked.asked] == [gone.key]
    assert len(_on(asked, 2, notes=[date_], answers=none).asked) == 1
    assert _on(asked, 2, notes=[done], answers=none).asked == ()


def _fed(
    version: int,
    pages: dict[int, tuple[list[list[float]], list[list[float]] | None]],
    said_: dict[int, list[dict[str, Any]]],
    *,
    unreadable: tuple[int, ...] = (),
    earlier: tuple[bytes, ...] = (),
) -> tuple[bytes, tuple[Note, ...]]:
    """One read through `feedback_of`, its bands as the table keeps them: lists."""
    at = datetime(2027, 2, 9, 12 + version, tzinfo=UTC)
    read: Any = SimpleNamespace(
        operating_date=DAY,
        daily_pages=[
            {"page": n, "page_id": f"p{n}", "printed": n, "ink": "i" if b else "", "bands": b}
            | {"fresh": fresh}
            for n, (b, fresh) in pages.items()
        ],
        created_at=at,
        version=version,
        read_id="r",
        ink_set_sha256="d" * 64,
        document_id="doc",
    )
    transcription: Any = SimpleNamespace(
        document={
            "pages": [{"page": n, "entries": entries} for n, entries in said_.items()],
            "unreadable": [{"page": n, "note": None} for n in unreadable],
        },
        created_at=at,
        transcription_id=f"t{version}",
        document_sha256="e" * 64,
    )
    data = feedback_of(
        read,
        transcription,
        (),
        anchors=json.dumps(anchors_document(_ANCHORS)).encode(),
        pdf_sha256="c" * 64,
        earlier=earlier,
    )
    return data, read_feedback(data)[1]


_ROW: Final = [[495.0, 480.0]]


@pytest.mark.parametrize("listed", [True, False])
def test_a_wiped_page_is_no_unreadable_one(listed: bool) -> None:
    both = {1: (_ROW, None), 2: (_ROW, None)}
    first, notes = _fed(1, both, {1: [_entry("Done", "1")], 2: [_entry("Done", "3")]})
    wiped = {1: (_ROW, []), 2: ([], _ROW)}
    entries = {1: [_entry("Done", "1")]} | ({2: []} if listed else {})
    _, after = _fed(2, wiped, entries, earlier=(first,))
    assert [(n.label, n.reason) for n in after] == [("1", ""), ("3", "erased")]
    assert after[1].value["key"] == notes[1].key


def test_a_page_is_asked_about_once_and_no_more_when_read_or_wiped() -> None:
    first, (question,) = _fed(1, {2: (_ROW, None)}, {}, unreadable=(2,))
    second, again = _fed(2, {2: (_ROW, _ROW)}, {}, earlier=(first,))
    assert question.reason == "page_not_read" and again == (question,)
    _, (read,) = _fed(3, {2: (_ROW, _ROW)}, {2: [_entry("Done", "3")]}, earlier=(second, first))
    assert (read.directive, read.value) == ("done", {"settles": [question.key]})
    third, (gone,) = _fed(3, {2: ([], _ROW)}, {}, earlier=(second, first))
    assert (gone.reason, gone.value) == ("unread_ink_gone", {"settles": [question.key]})
    # The register asks until then, and not after.
    asked = _on(read_register(empty_register()), 0, item("HB-C"), notes=[question])
    assert len(asked.asked) == 1
    late = replace(gone, available_at="2027-02-10T01:00:00+00:00")
    assert _on(asked, 1, notes=[question, late]).asked == ()
    # Marked again after that: only the new ink counts.
    _, (new,) = _fed(4, {2: (_ROW, _ROW)}, {2: [_entry("Done", "3")]}, earlier=(third,))
    assert (new.directive, new.value) == ("done", {})


def _open(*reads: tuple[Note, ...]) -> list[tuple[str | None, str]]:
    """What is still asked after these reads, on one morning and on one after another alike."""
    all_ = [
        tuple(replace(n, available_at=f"2027-02-{9 + at:02d}T23:00:00+00:00") for n in read)
        for at, read in enumerate(reads)
    ]
    start = _on(read_register(empty_register()), 0, _MINE, item("HB-B"), item("HB-C"))
    # Every file's notes, as the producer hands them over: a note read twice is there twice.
    once = _next(start, len(reads) + 1, *(note for read in all_ for note in read))
    apart = start
    for at, read in enumerate(all_):
        apart = _next(apart, at + 1, *read)
    left = [(one.note.label, one.note.reason) for one in once.asked]
    assert left == [(one.note.label, one.note.reason) for one in apart.asked]
    return left


_TWO: Final = [[495.0, 480.0], [465.0, 445.0]]
_SIDE: Final = [[150.0, 100.0]]


@pytest.mark.parametrize("text", ["Done", "★"])
def test_ink_beside_the_rows_is_not_read_by_a_note_on_one(text: str) -> None:
    """D2 (a)."""
    first, asked = _fed(1, {1: (_SIDE, None)}, {1: []})
    both = {1: (_ROW + _SIDE, _ROW)}
    second, after = _fed(2, both, {1: [_entry(text, "1")]}, earlier=(first,))
    assert _open(asked, after) == [(None, "ink_not_read")]
    _, read = _fed(
        3, {1: (_ROW + _SIDE, _SIDE)}, {1: [_entry("Call Noor")]}, earlier=(second, first)
    )
    assert _open(asked, after, read) == []


def test_a_page_half_read_leaves_the_other_row_a_question() -> None:
    """D2 (b): also where the row was read before, and marked again when nobody could read."""
    first, asked = _fed(1, {1: (_TWO, None)}, {}, unreadable=(1,))
    _, after = _fed(2, {1: (_TWO, _ROW)}, {1: [_entry("Done", "1")]}, earlier=(first,))
    assert _open(asked, after) == [("2", "ink_not_read")]
    whole = {1: [_entry("Done", "1"), _entry("Done", "2")]}
    _, after = _fed(2, {1: (_TWO, _ROW)}, whole, earlier=(first,))
    assert _open(asked, after) == []
    # Row 1 was read, then marked again on an unread page: its new words are not passed over.
    first, one = _fed(1, {1: (_ROW, None)}, {1: [_entry("Done", "1")]})
    second, two = _fed(2, {1: (_ROW, _ROW)}, {}, unreadable=(1,), earlier=(first,))
    said_ = {1: [_entry("Done; Pat has the drawings", "1"), _entry("Done", "2")]}
    _, three = _fed(3, {1: (_TWO, [_TWO[1]])}, said_, earlier=(second, first))
    assert _open(one, two, three) == [("1", "not_understood")]


def test_a_page_still_unreadable_keeps_its_question() -> None:
    """D2 (c)."""
    first, asked = _fed(1, {1: (_TWO, None)}, {}, unreadable=(1,))
    said_ = {1: [_entry("Done", "1")]}
    _, after = _fed(2, {1: (_TWO, _ROW)}, said_, unreadable=(1,), earlier=(first,))
    assert (None, "page_not_read") in _open(asked, after)


def test_the_same_words_read_again_settle_the_questions_about_their_ink() -> None:
    """S1: the register has the note already; what its later reading settles still counts."""
    first, one = _fed(1, {1: (_ROW, None)}, {1: [_entry("Done", "1")]})
    second, two = _fed(2, {1: (_ROW, _ROW)}, {1: []}, earlier=(first,))
    assert {note.reason for note in two} == {"ink_not_read", "erased"}
    third, three = _fed(3, {1: (_ROW, _ROW)}, {1: [_entry("Done", "1")]}, earlier=(second, first))
    assert three[0].key == one[0].key and _open(one, two, three) == []
    # Wiped after that, it is asked about again, under a key of its own.
    _, four = _fed(4, {1: ([], _ROW)}, {}, earlier=(third, second, first))
    assert [note.reason for note in four] == ["erased"]
    assert four[0].key not in {note.key for note in two}
    start = _on(read_register(empty_register()), 0, _MINE)
    for at, read in enumerate((one, two, three, four)):
        seen = [replace(note, available_at=f"2027-02-{9 + at:02d}T23:00:00+00:00") for note in read]
        start = _next(start, at + 1, *seen)
    assert [one.note.key for one in start.asked] == [four[0].key]


def test_a_page_read_again_with_nothing_new_is_a_page_read() -> None:
    """S1: `Done` was read, and the page was listed as unreadable too."""
    said_ = {1: [_entry("Done", "1")]}
    first, one = _fed(1, {1: (_ROW, None)}, said_, unreadable=(1,))
    assert _open(one) == [(None, "page_not_read")]
    second, two = _fed(2, {1: (_ROW, None)}, said_, earlier=(first,))
    assert _open(one, two) == []
    # Unreadable, then without row 1, then whole.
    first, one = _fed(1, {1: (_ROW, None)}, said_)
    second, two = _fed(2, {1: (_ROW, _ROW)}, {}, unreadable=(1,), earlier=(first,))
    third, three = _fed(3, {1: (_ROW, [])}, {1: []}, earlier=(second, first))
    assert _open(one, two, three) == [("1", "ink_not_read")]
    _, four = _fed(4, {1: (_ROW, [])}, said_, earlier=(third, second, first))
    assert _open(one, two, three, four) == []


def test_only_the_ink_of_an_unread_page_is_new_again() -> None:
    """B4: page 1 was not read; what page 2 said is not read a second time."""
    first, one = _fed(1, {1: (_ROW, None), 2: (_ROW, None)}, {2: [_entry("Done", "3")]})
    _, two = _fed(2, {1: (_ROW, []), 2: (_ROW, [])}, {1: [], 2: []}, earlier=(first,))
    assert _open(one, two) == [("1", "ink_not_read")]


def test_a_note_on_another_page_reads_no_ink_of_this_one() -> None:
    """B14."""
    first, one = _fed(1, {1: (_SIDE, None), 2: ([], None)}, {1: [], 2: []})
    _, two = _fed(
        2, {1: (_SIDE, []), 2: (_ROW, _ROW)}, {1: [], 2: [_entry("Done", "3")]}, earlier=(first,)
    )
    assert _open(one, two) == [(None, "ink_not_read")]


def test_a_wiped_note_that_is_back_is_no_question() -> None:
    """S1: only a later reading brings it back, not the first one handed over again."""
    star = {1: [_entry("★", "1")]}
    first, one = _fed(1, {1: (_ROW, None)}, star)
    second, two = _fed(2, {1: ([], _ROW)}, {}, earlier=(first,))
    _, three = _fed(3, {1: (_ROW, _ROW)}, star, earlier=(second, first))
    assert [note.reason for note in two] == ["erased"] and three[0].key == one[0].key
    day = _next(_on(read_register(empty_register()), 0, _MINE), 1, *one)
    asked = _next(day, 2, *one, *two)
    assert [one.note.key for one in asked.asked] == [two[0].key]
    assert _next(asked, 3, *one, *two, *three).asked == ()
    assert _next(day, 2, *one, *two, *three).outcomes == ()
    # G17: at the moment it was found wiped, it is not back.
    same = [replace(note, available_at=two[0].available_at) for note in one]
    assert len(_next(day, 2, *two, *same).asked) == 1


def test_only_a_clear_note_on_the_row_replaces_words() -> None:
    """B10, B12: not other held words, and not a note beside the rows that names the action."""
    (old,) = _notes(_entry("Pat has the old drawings", "1"))
    (held,) = _notes(_entry("blue", "1"), fresh=((495, 480),), before=(old,))
    (free,) = _notes(_entry("No. 1: due 2/12"), fresh=((150, 100),), before=(old,))
    assert held.status == "held" and (free.label, free.status) == ("1", "clear")
    for note in (held, free):
        assert not {"replaces", "settles"} & set(note.value)


def test_a_note_can_settle_two_questions() -> None:
    (row,) = _all_notes(bands=((495, 480),))
    page = replace(row, key="ntf_page", label=None, item=None, reason="page_not_read", free=True)
    (read,) = _all_notes(_entry("Done", "1"), bands=((495, 480),), before=(row, page))
    assert read.value["settles"] == [row.key, "ntf_page"]
    first = _on(read_register(empty_register()), 0, _MINE, notes=[row, page])
    assert len(first.asked) == 2
    later = replace(read, available_at="2027-02-10T01:00:00+00:00")
    answers = {read.key: {"finding": "no_evidence"}}
    assert _on(first, 1, notes=[later], answers=answers).asked == ()


def test_a_free_note_without_an_action_is_asked_about() -> None:
    note = replace(_note("HB-A", "block", value={"until": "until May"}), item=None, label=None)
    made = _on(read_register(empty_register()), 0, _MINE, notes=[note])
    assert [one.result for one in made.outcomes] == ["clarify"]


def test_what_came_too_late_is_missed_when_nobody_takes_it_up() -> None:
    late = item("HB-LATE", evidence=[_seen("Mail.", "2027-02-10T20:00:00+00:00")])
    first = _on(read_register(empty_register()), 0, late)
    kept = read_register(json.loads(json.dumps(register_document(first))))
    assert kept.next_day == ("HB-LATE",)
    assert _on(kept, 1).not_taken_up == ("HB-LATE",)
    assert _on(kept, 1, late).not_taken_up == ()


def test_the_only_action_is_not_followed_by_an_all_clear() -> None:
    now = {"why": "It ends at noon.", "evidence": "Mail."}
    _, plan = _planned(said([item("HB-A", kind="personal_action", intervene=now)]))
    text = str(plan.projection["sections"][:2])
    assert "No other action of yours is due" in text and "No response is due" in text


def test_a_note_without_an_answer_stops_the_day() -> None:
    note = _note("HB-A", "done")
    with pytest.raises(AccountabilityError, match="note_not_answered"):
        _after(note, _MINE, answers={})
    with pytest.raises(AccountabilityError, match="answer_without_evidence"):
        _after(note, _MINE, answers={note.key: {"finding": "confirms"}})


# --- reading the ink -------------------------------------------------------------------------

_ROWS = (
    Anchor("1", "HB-A", 1, 500, 470),
    Anchor("2", "HB-B", 1, 470, 440),
    Anchor("3", "HB-C", 2, 500, 470),
)
_BINDING = {
    "operating_date": DAY.isoformat(),
    "run_id": "r",
    "report_id": "grpt_Fictional01",
    "version_id": "grver_Fictional01",
    "version_number": 1,
    "body_sha256": "a" * 64,
    "profile": "p",
    "layout_sha256": "b" * 64,
    "pdf_sha256": "c" * 64,
}
_ANCHORS = Anchors(_BINDING, 594.0, 2, _ROWS, (NotesArea(1, 200, 60),))


def _notes(*entries: dict[str, Any], **more: Any) -> tuple[Note, ...]:  # noqa: ANN401
    """The notes of the entries, without the questions about ink none of them speaks of."""
    return tuple(note for note in _all_notes(*entries, **more) if note.reason != "ink_not_read")


def _all_notes(
    *entries: dict[str, Any],
    bands: Any = ((495, 480), (150, 100)),  # noqa: ANN401
    typed: str = "",
    fresh: Any = None,  # noqa: ANN401
    before: tuple[Note, ...] = (),
) -> tuple[Note, ...]:
    return interpret(
        _ANCHORS,
        {"pages": [{"page": 1, "entries": list(entries)}]},
        ink={1: bands},
        fresh={1: fresh},
        before=before,
        typed={1: typed},
        observed=DAY,
        observed_at=BEFORE,
        available_at=BEFORE,
        read_version=1,
    )


@pytest.mark.parametrize(
    ("entry", "directive", "reason"),
    [
        (_entry(None, "1", done=True), "done", ""),
        (_entry("Done", "No. 1"), "done", ""),
        (_entry("★", "1"), "attention", ""),
        (_entry("due 2/12", "1"), "redate", ""),
        (_entry("not needed", "1", cancel=True), "withdraw", ""),
        (_entry("RFI closed", "1"), "claim_closed", ""),
        (_entry("the RFI No. 114 is now closed", "1"), "claim_closed", ""),
        (_entry("checked", "1"), "done", ""),
        (_entry("done", "1", done=True), "done", ""),
        (_entry("hold until Lee calls", "1"), "block", ""),
        (_entry("#3 done"), "done", ""),
        (_entry("Call Noor by Friday"), "new", ""),
        # What cannot be told is asked, and never guessed.
        (_entry("Done", "2"), "unknown", "no_ink_on_this_row"),
        (_entry("Done", "3"), "unknown", "number_not_on_this_page"),
        (_entry("Done", "1-2"), "unknown", "several_actions"),
        (_entry("not done", "1"), "unknown", "in_doubt"),
        (_entry("Done?", "1"), "unknown", "in_doubt"),
        (_entry("RFI cannot be closed", "1"), "unknown", "in_doubt"),
        (_entry("RFI can\u2019t be closed", "1"), "unknown", "in_doubt"),
        (_entry("RFI still has to be approved", "1"), "unknown", "not_understood"),
        (_entry("Check", "1"), "unknown", "not_understood"),
        (_entry("Friday", "1", done=True), "unknown", "tick_and_words"),
        (_entry("★", "1", done=True), "unknown", "tick_and_words"),
        (_entry("not needed", "1", done=True), "unknown", "tick_and_words"),
        (_entry("Done", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("Sent", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("★", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("not needed", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("Done!", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("all done", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("Sent to Lee", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("RFI 12 closed", "1", blocked=True), "unknown", "hold_and_words"),
        (_entry("until the pour is done", "1", blocked=True), "block", ""),
        (_entry("wait for Lee, sent Monday", "1", blocked=True), "block", ""),
        (_entry("inspection to be completed", "1", blocked=True), "block", ""),
        (_entry("Lee's answer", "1", blocked=True), "block", ""),
        (_entry("for Lee's answer", "1", blocked=True), "block", ""),
        (_entry("needs approved submittal", "1", blocked=True), "block", ""),
        (_entry("on hold, invoice not paid", "1", blocked=True), "unknown", "in_doubt"),
        *(
            (_entry(words, "1", blocked=True), "block", "")
            for words in (
                "approved drawings from Lee",
                "approved shop drawings from Lee",
                "no approved drawings",
                "no paid invoice yet",
                "Lee to have it released",
                "Dana ok first",
                "Dana ok first.",
                "approved drawings from the architect by Friday",
                "Lee to have it released by Friday",
                "Lee to have it released Friday",
                "no approved shop drawings yet",
            )
        ),
        *(
            (_entry(words, "1", blocked=True), "unknown", "hold_and_words")
            for words in (
                "Email to Lee sent",
                "Reply to Dana sent 2/9",
                "Invoice for the pump done",
                "RFI to architect sent",
                "For Lee: done",
                "To Lee: sent",
                "RFI 12 closed!",
                "Resolved",
                "closed",
                "Paid",
                "approved",
                "released",
                "hold released",
                "ok",
                "no hold",
                "go ahead",
                "cancelled",
                # Like reasons to wait, and yet it may be over: asked.
                "approved drawings",
                "approved the drawings from Lee",
                "approved my drawings from Lee",
                "approved drawings from Lee received",
                "sent drawings from Lee",
                "approved per Lee",
                "no approved drawings, go ahead",
                "Lee was able to have it released",
                "Lee to have it released, done",
                "Dana ok",
                "ok first",
                "Dana ok first, sent",
                "completed report from Lee",
                "Lee paid first",
                "got ok first",
                "got it approved first",
                "going to have it released today",
                "Lee going to have it released today",
                "no closed items left",
                "no approved drawings left",
                "approved drawings from Lee arrived",
                "approved drawings from Lee today",
                "approved drawings from Lee by mail",
            )
        ),
        (_entry("Done", "1", confidence="low"), "unknown", "low_confidence"),
        (_entry("(line)", "1", cancel=True), "unknown", "struck_out"),
        (_entry("blue", "1"), "unknown", "not_understood"),
        (_entry("steel looks tight"), "unknown", "not_understood"),
        (_entry("see 1 and #2 #3 done"), "unknown", "several_actions"),
    ],
)
def test_each_mark_is_read_or_asked_about(
    entry: dict[str, Any], directive: str, reason: str
) -> None:
    (note,) = _notes(entry)
    assert (note.directive, note.reason) == (directive, reason)
    assert (note.status == "held") == bool(reason) == bool(note.question)


def test_one_note_with_two_things_is_two_notes() -> None:
    made = _notes(_entry("Done; hold until Lee calls", "1"))
    assert [note.directive for note in made] == ["done", "block"]


def test_ink_that_cannot_be_placed_changes_nothing() -> None:
    (note,) = _notes(_entry("Done", "1"), bands=None)
    assert (note.status, note.reason) == ("held", "ink_not_located")


def test_the_printed_page_is_not_handwriting() -> None:
    typed = "1 Release or stop the tank pad pour. Dana Reyes"
    printed = _entry("Release or stop the tank pad pour", "2")
    free = _entry("Release or stop the tank pad pour.")
    assert _notes(printed, free, typed=typed, bands=((495, 480),)) == ()
    # With ink beside the rows, the owner may have written the same words.
    for bands, reason in ((((150, 100),), "as_printed"), (None, "ink_not_located")):
        (note,) = _notes(free, typed=typed, bands=bands)
        assert (note.status, note.reason, note.directive) == ("held", reason, "unknown")


@pytest.mark.parametrize("text", ["#3 done", "No. 1: no longer needed", "Call Noor by Friday"])
def test_a_free_note_needs_ink_too(text: str) -> None:
    for bands, reason in (((), "no_ink_on_this_row"), (None, "ink_not_located")):
        (note,) = _notes(_entry(text), bands=bands)
        assert (note.status, note.reason) == ("held", reason)


def test_ink_nobody_speaks_of_is_asked_about() -> None:
    def asked(*entries: dict[str, Any], **more: Any) -> list[tuple[str | None, str]]:  # noqa: ANN401
        return [(n.item, n.reason) for n in _all_notes(*entries, **more) if n.label not in ("9",)]

    two = ((495, 480), (465, 445))
    assert asked(_entry("Done", "1"), bands=two) == [("HB-A", ""), ("HB-B", "ink_not_read")]
    assert asked(_entry("Done", "1")) == [("HB-A", ""), (None, "ink_not_read")]
    assert asked(_entry("Done", "1"), _entry("Call Noor")) == [("HB-A", ""), (None, "")]
    # A dot of the row's own writing, ink read before, and ink wiped since are no new writing.
    assert asked(_entry("Done", "1"), bands=((495, 472), (467, 465))) == [("HB-A", "")]
    assert asked(_entry("Done", "1"), bands=two, fresh=((495, 480),)) == [("HB-A", "")]
    assert asked(bands=(), fresh=((495, 480),)) == []
    # A stroke through a row is thin, and no dot of the row beside it.
    assert asked(_entry("Done", "1"), bands=((495, 480), (456, 454)))[1:] == [
        ("HB-B", "ink_not_read")
    ]
    assert asked(bands=None) == [(None, "ink_not_read")]
    # Words in the margin answer for ink beside the rows or across them, not for one row's.
    margin = _entry("call Lee", section="prep_margin")
    assert asked(margin, bands=two)[1:] == [("HB-A", "ink_not_read"), ("HB-B", "ink_not_read")]
    assert len(asked(margin, bands=((150, 100),))) == 1
    assert len(asked(margin, bands=((490, 450),))) == 1
    # One mark across two rows is one question.
    assert asked(_entry("Done", "1-2"), bands=two) == [(None, "several_actions")]


def test_words_read_later_answer_the_question_about_their_ink() -> None:
    (question,) = _all_notes(bands=((495, 480),))
    assert (question.label, question.reason) == ("1", "ink_not_read")
    more = {"bands": ((495, 480), (465, 445)), "fresh": ((465, 445),), "before": (question,)}
    read, other = _all_notes(_entry("Done", "1"), _entry("Done", "2"), **more)
    assert (read.directive, read.value["settles"]) == ("done", [question.key])
    assert "settles" not in other.value
    # Words beside the rows that name the action are not the ink on its row.
    beside = {"bands": ((495, 480), (150, 100)), "fresh": ((150, 100),), "before": (question,)}
    free, kept = _all_notes(_entry("No. 1: due 2/12"), **beside)
    assert (free.directive, free.value.get("settles")) == ("redate", None) and kept == question
    # Left out again: the question is kept, and asked no second time.
    assert question in _all_notes(_entry("Done", "2"), **more)
    first = _on(read_register(empty_register()), 0, _MINE, notes=[question])
    answers = {read.key: {"finding": "no_evidence"}}
    later = replace(read, available_at="2027-02-10T01:00:00+00:00")
    settled = _on(first, 1, _MINE, notes=[question, later], answers=answers)
    assert settled.asked == () and settled.items[0].state == "owner_reported_done"


def test_a_row_without_new_ink_says_what_it_said() -> None:
    (first,) = _notes(_entry("Done", "1"))
    (same,) = _notes(_entry("Dome", "1"), fresh=(), before=(first,))
    assert same == first
    (new,) = _notes(_entry("Hold until May", "1"), fresh=((495, 480),), before=(first,))
    assert new.directive == "block"
    (free,) = _notes(_entry("Call Noor by Friday"))
    (other,) = _notes(_entry("Call Moor by Friday"), before=(free,))
    assert (other.status, other.reason) == ("held", "read_otherwise_before")
    assert other.value["before"] == "Call Noor by Friday"


def test_a_second_free_note_on_one_action_is_kept() -> None:
    (first,) = _notes(_entry("No. 1: due 2/12"), bands=((150, 140),))
    both = [_entry("No. 1: due 2/12"), _entry("No. 1: hold until Pat confirms")]
    made = _notes(*both, bands=((150, 140), (120, 110)), fresh=((120, 110),), before=(first,))
    assert [note.directive for note in made] == ["redate", "block"] and made[0].key == first.key


@pytest.mark.parametrize("text", ["Hold until Pat confirms", "Done", "2/12"])
def test_a_free_word_for_an_action_asks_which(text: str) -> None:
    (note,) = _notes(_entry(text))
    assert (note.status, note.reason, note.item) == ("held", "no_action_named", None)


def test_the_number_of_another_thing_is_no_action() -> None:
    for text in (
        *("RFI #3 closed", "Submittal No. 3 approved", "RFI #1, #3 closed"),
        *("RFI: #3 closed", "RFI (#3) closed", "RFI-#3 closed", "Submittal: No. 3 approved"),
    ):
        (note,) = _notes(_entry(text))
        assert (note.status, note.item) == ("held", None), text
    (task,) = _notes(_entry("Check pump #3 by Friday"))
    assert (task.directive, task.item) == ("new", None)


def test_a_short_word_or_a_tick_on_the_wrong_row_is_asked_about() -> None:
    typed = "What is presented here. Done when Lee agrees."
    for entry in (_entry("Sent", "2"), _entry(None, "2", done=True), _entry("Done", "2")):
        (note,) = _notes(entry, typed=typed)
        assert (note.status, note.reason) == ("held", "no_ink_on_this_row")


def test_a_row_read_twice_asks_nobody_twice() -> None:
    (first,) = _notes(_entry("Alex to get the revised package", "1"))
    assert first.directive == "delegate"
    again = _entry("Alex to get revised package", "1")
    made = _notes(again, _entry("★", "1"), fresh=((495, 480),), before=(first,))
    assert [(n.status, n.reason) for n in made] == [
        ("held", "read_otherwise_before"),
        ("clear", ""),
    ]
    (dated,) = _notes(_entry("Alex to obtain the package by Thu", "1"))
    assert dated.value["day"] == "2027-02-11" and dated.value["task"] == "obtain the package"


def test_a_date_written_again_after_another_counts_again() -> None:
    read = {"bands": ((495, 480),), "fresh": ((495, 480),)}
    (first,) = _notes(_entry("2/12", "1"))
    (second,) = _notes(_entry("2/15", "1"), **read, before=(first,))
    (third,) = _notes(_entry("2/12", "1"), **read, before=(second,))
    (same,) = _notes(_entry("2/12", "1"), **read, before=(third,))
    assert len({first.key, second.key, third.key}) == 3 and same.key == third.key
    gone = {"fresh": {1: ((495, 480),)}, "pages": [1], "available_at": BEFORE}
    assert erased(_ANCHORS, (first,), (second,), **gone) == ()


def test_a_day_named_by_words_is_one_day_or_none() -> None:
    assert resolved("Friday", DAY, DAY) == date(2027, 2, 12)
    # Written some time in ten days: which Friday, nobody knows.
    assert resolved("Friday", DAY, DAY + timedelta(days=10)) is None
    assert resolved("tomorrow", DAY, NEXT) is None
    assert resolved("Jan. 4", date(2026, 12, 28), date(2026, 12, 29)) == date(2027, 1, 4)
    assert resolved("2/30", DAY, DAY) is None
    # Never a day before the notebook's; one just gone by may be meant, so it is asked about.
    assert resolved("7/15", date(2026, 12, 28), date(2026, 12, 28)) == date(2027, 7, 15)
    assert resolved("8/1", date(2027, 1, 4), date(2027, 1, 4)) == date(2027, 8, 1)
    assert resolved("12/20", date(2027, 1, 4), date(2027, 1, 4)) is None


def test_ink_is_found_where_it_is() -> None:
    width, height = 100, 594
    blank = bytearray(b"\xff" * width * height)
    marked = bytearray(blank)
    for line in range(100, 110):
        marked[line * width + 20 : line * width + 40] = b"\x00" * 20
    marked[300 * width] = 0  # one dark pixel is no mark
    (band,) = ink_bands(
        bytes(blank), bytes(marked), width=width, height=height, page_height=PAGE_HEIGHT
    )
    line_height = PAGE_HEIGHT / height
    assert band == pytest.approx((PAGE_HEIGHT - 100 * line_height, PAGE_HEIGHT - 110 * line_height))
    before, after = (grayscale_png(bytes(p), width, height) for p in (blank, marked))
    assert compare_pages(before, after, True) == (band,)
    assert compare_pages(before, grayscale_png(b"\xff" * 400, 20, 20), True) is None
    # The header and the footer both differ: the two images are not in register.
    for line in (10, 590):
        marked[line * width : line * width + 30] = b"\x00" * 30
    moved = grayscale_png(bytes(marked), width, height)
    assert compare_pages(before, moved, True) is None
    assert compare_pages(before, moved, False) is not None


def test_the_documents_are_read_back_whole_or_refused() -> None:
    document = anchors_document(_ANCHORS)
    assert read_anchors(json.dumps(document).encode()) == _ANCHORS
    twice = replace(_ANCHORS, rows=(*_ROWS, Anchor("1", "HB-Z", 2, 9, 1)))
    with pytest.raises(AnchorsError):
        anchors_document(twice)
    notes = _notes(_entry("Done", "1"))
    data = json.dumps(feedback_document(_BINDING, notes)).encode()
    assert read_feedback(data) == (_BINDING, notes)
    bad = feedback_document(_BINDING, notes)
    bad["notes"][0]["directive"] = "release"
    for wrong in (b"{}", b"[]", b"\xff", json.dumps(bad).encode()):
        with pytest.raises(AnchorsError):
            read_feedback(wrong)


def test_the_owners_words_can_always_be_printed() -> None:
    text = r"call *Lee* re `C:\x` [2] notebook: ⭐ 🙂 # >"
    assert printable(text) == "call Lee re 'C:/x' (2) notebook : ★ ?"
    note = _note("HB-SIGN", "unknown", text=text, status="held", reason="x", question="What?")
    register, _ = _planned(full_day())
    data = [_feedback(note)]
    _, plan = _planned(
        said(full_day()["proposals"], day=NEXT),
        NEXT,
        prior=register_document(register),
        feedback=data,
    )
    assert "call Lee re" in compose(plan.projection, day=NEXT).body


@pytest.mark.parametrize(
    "text",
    ["Notebook: ask Pat", "NOTEBOOK: x", "note\u200bbook: x", "note\u00adbook: x", "| a | <b>"],
)
@pytest.mark.parametrize("held", [True, False])
def test_no_words_of_the_owner_stop_the_report(text: str, held: bool) -> None:
    register, _ = _planned(full_day())
    note = _note("HB-SIGN", "block", text=text, value={"until": text})
    if held:
        note = replace(note, directive="unknown", status="held", reason="x", question="What?")
    answers = {} if held else {"answers": {note.key: {"finding": "no_evidence"}}}
    _, plan = _planned(
        said(full_day()["proposals"], day=NEXT) | answers,
        NEXT,
        prior=register_document(register),
        feedback=[_feedback(note)],
    )
    assert compose(plan.projection, day=NEXT).body


def _feedback(note: Note) -> bytes:
    return json.dumps(feedback_document(_BINDING, [note])).encode()


def _headed(drawn: Any, row: Anchor) -> str:  # noqa: ANN401
    """The number of the last `No. 7: ...` heading at or above the anchor's own top."""
    found = ""
    for number, page in enumerate(drawn.layout.pages[: row.page], start=1):
        for op in page.operations:
            said = re.match(r"No\. (\d+): ", getattr(op, "text", ""))
            if said and (number < row.page or op.y >= row.bottom):
                found = said.group(1)
    return found


def test_each_number_is_where_the_map_says() -> None:
    measure = notebook_pdf().measure
    _, plan = _planned(busy_day())
    composed = compose(plan.projection, day=DAY)
    drawn = notebook_of(DAY, composed.body, measure, limited=False)
    made = anchors_of(composed, drawn, _BINDING)
    assert {row.item: int(row.label) for row in made.rows} == dict(plan.numbers)
    for row in made.rows:
        texts = [
            op.text
            for op in drawn.layout.pages[row.page - 1].operations
            if hasattr(op, "text") and row.bottom <= op.y <= row.top
        ]
        # A row of a table has the bare number; an action's own details stand under its heading.
        assert row.label in texts or _headed(drawn, row) == row.label, asdict(row)
    for area in made.notes:
        assert not [
            op
            for op in drawn.layout.pages[area.page - 1].operations
            if getattr(op, "text", "Notes") != "Notes" and area.bottom < op.y < area.top
        ]
