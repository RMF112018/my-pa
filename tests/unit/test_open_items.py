"""COR/NCS R02, F3: the 60-item list against its admitted record. Fictional content only."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime

import pytest

from my_pa.application.brief_items import ItemCheck, check_items
from my_pa.application.open_items import OpenItemsError, admitted_items
from tests.ddep_integration.enriched import BRIEFS, OLD_STANDUP
from tests.ddep_integration.open_items import FOLDER, RECORD, observed, passages, sixty

CUTOFF = datetime(2027, 3, 15, 10, 45, tzinfo=UTC)
ZONE = "America/New_York"
#: A Monday: "by Friday" is 03/19/27.
READ_ON = date(2027, 3, 15)
GOOD = BRIEFS["Fictional Standup"]
ROW = next(line for line in GOOD.split("\n") if line.startswith("| FICT-001 "))
OTHER = next(line for line in GOOD.split("\n") if line.startswith("| FICT-011 "))
NOBODY = next(line for line in GOOD.split("\n") if line.startswith("| FICT-003 "))
TIMED = next(line for line in GOOD.split("\n") if line.startswith("| FICT-015 "))


def checked(brief: str, read_on: date = READ_ON) -> ItemCheck:
    items, seen = sixty(CUTOFF), observed(CUTOFF)
    return check_items(brief.encode(), items, seen, ZONE, read_on, "Fictional Standup")


def faults(brief: str) -> tuple[str, ...]:
    return checked(brief).reasons


def cell(row: str, at: int, value: str) -> str:
    cells = row.split(" | ")
    cells[at] = value
    return GOOD.replace(row, " | ".join(cells))


def test_every_row_says_what_the_record_says() -> None:
    found = checked(GOOD)
    crosswalk = found.record["rows"]
    assert isinstance(crosswalk, list)
    assert found.reasons == () and len(crosswalk) == 60 and all(row["agrees"] for row in crosswalk)
    assert {row["owner_known"] for row in crosswalk} == {True, False}
    assert {row["due_known"] for row in crosswalk} == {True, False}


def test_the_fixtures_anchors_are_true() -> None:
    """Each item's passage stands in its source at the place, and says the same fields."""
    for item in json.loads((FOLDER / "open-items.json").read_text())["items"]:
        source = item["source"]
        lines = (FOLDER / f"{source['source_id']}.txt").read_text().splitlines()
        (line,) = [x for x in lines if x.startswith(f"{source['locator']}: ")]
        for said in (item["item_id"], item["asks"], item["owner"] or "nobody is named",
                     item["status"], item["due"] or "no date is given"):  # fmt: skip
            assert said in line


def test_another_form_of_the_same_words_is_no_fault() -> None:
    cells = ROW.split(" | ")
    form = [cells[0], f"**{cells[1].upper()}**.", cells[2].lower(), f"_{cells[3]}_", *cells[4:]]
    assert faults(GOOD.replace(ROW, " | ".join(form))) == ()
    year = cells[4].replace("/27", "/2027")
    assert faults(cell(ROW, 4, year)) == () and faults(cell(NOBODY, 2, "unknown")) == ()


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda: cell(ROW, 1, "Confirm something else"), "open_item_asks_differs:FICT-001"),
        (lambda: cell(ROW, 2, "Ruth Sandoval"), "open_item_owner_differs:FICT-001"),
        (lambda: cell(ROW, 2, "Not known"), "open_item_owner_differs:FICT-001"),
        (lambda: cell(ROW, 2, ""), "open_item_owner_differs:FICT-001"),
        (lambda: cell(NOBODY, 2, "Alice Crane"), "open_item_owner_differs:FICT-003"),
        (lambda: cell(ROW, 3, "Closed"), "open_item_status_differs:FICT-001"),
        (lambda: cell(ROW, 4, "03/30/27"), "open_item_due_differs:FICT-001"),
        (lambda: cell(ROW, 4, "Not known"), "open_item_due_differs:FICT-001"),
        (lambda: cell(TIMED, 4, "03/23/27"), "open_item_due_differs:FICT-015"),
        (lambda: cell(ROW, 5, OTHER.split(" | ")[5]), "open_item_source_differs:FICT-001"),
        (lambda: cell(ROW, 5, "Fictional RFI log, rev 3, row 1 |"),
         "open_item_source_differs:FICT-001"),
        (lambda: cell(ROW, 5, "Fictional RFI log |"), "open_item_source_differs:FICT-001"),
        (lambda: GOOD.replace(ROW + "\n", ""), "open_item_missing:FICT-001"),
        (lambda: GOOD.replace(ROW, f"{ROW}\n{ROW}"), "open_item_twice:"),
        (lambda: GOOD.replace(ROW, f"{ROW}\n{ROW.replace('FICT-001', 'FICT-099')}"),
         "open_item_not_in_the_record:"),
        (lambda: GOOD.replace("51 of 60 items", "45 of 60 items"),
         "open_item_sum_differs:part-"),
        (lambda: GOOD.replace("| Assigned | 51 | items |", "| Assigned | 45 | items |"),
         "open_item_sum_differs:part-"),
        (lambda: GOOD.replace("| Assigned | 51 | items |", "| Assigned | 45 | of 60 |"),
         "open_item_sum_differs:part-"),
        (lambda: GOOD.replace("| Assigned |", "| Settled |"), "open_item_sum_not_known:part-"),
        (lambda: GOOD.replace("| Blocked | 9 |", "| Blocked | 2 |"),
         "open_item_sum_differs:part-"),
        (lambda: GOOD.replace("grid. Owner: Alice Crane.", "grid. Owner: Evan Bode.", 1),
         "open_item_owner_differs:FICT-016"),
        (lambda: GOOD.replace("Ruth Sandoval. Due: 03/16/27", "Ruth Sandoval. Due: 03/18/27", 1),
         "open_item_due_differs:FICT-004"),
        (lambda: GOOD.replace("| Owner | Status | Due | Source |", "| Owner | Status | Due | X |"),
         "open_item_column_"),
    ],
)  # fmt: skip
def test_a_row_or_a_sum_that_differs_is_refused(change: Callable[[], str], why: str) -> None:
    brief = change()
    assert brief != GOOD
    found = faults(brief)
    assert found and all(one.startswith(why) for one in found)


def test_two_rows_that_swap_their_fields_are_both_refused() -> None:
    for at, field in ((2, "owner"), (3, "status"), (4, "due"), (5, "source")):
        rows = [x for x in GOOD.split("\n") if x.startswith("| FICT-")]
        a, b = rows[0], next(x for x in rows if x.split(" | ")[at] != rows[0].split(" | ")[at])
        left, right = a.split(" | "), b.split(" | ")
        left[at], right[at] = right[at], left[at]
        swapped = GOOD.replace(a, " | ".join(left)).replace(b, " | ".join(right))
        ids = {a.split(" | ")[0][2:], b.split(" | ")[0][2:]}
        assert set(faults(swapped)) == {f"open_item_{field}_differs:{one}" for one in ids}


def test_the_old_example_is_refused() -> None:
    found = faults(OLD_STANDUP)
    assert "open_item_column_missing:source" in found
    assert any(one.startswith("open_item_sum_differs") for one in found)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda b: b["items"][0].update(owner="Somebody"), "record_not_admitted"),
        (lambda b: b["items"][0].pop("owner"), "item_not_complete"),
        (lambda b: b["items"][0]["source"].update(version="rev 9"), "item_without_its_passage"),
        (lambda b: b["items"][0]["source"].update(locator="row 2"), "item_without_its_passage"),
        (lambda b: b["items"].append(b["items"][0]), "item_twice_in_the_record"),
        (lambda b: b["items"][0].update(due="2027-03-23T14:30:00"), "record_not_readable"),
        (lambda b: b.update(schema="x"), "another_schema"),
    ],
)  # fmt: skip
def test_only_a_record_that_the_reader_opened_counts(
    change: Callable[[dict[str, object]], object], why: str
) -> None:
    body = json.loads((FOLDER / "open-items.json").read_text())
    change(body)
    record = json.dumps(body).encode()
    # The first case keeps the receipt of the true record; the others are faults of a record.
    evidence = observed(CUTOFF, None if why == "record_not_admitted" else record)
    with pytest.raises(OpenItemsError, match=why):
        admitted_items(record, *RECORD, evidence, CUTOFF, passages())


@pytest.mark.parametrize(
    "change",
    [
        lambda item: item.update(owner="Alice Crane"),
        lambda item: item.update(owner=None),
        lambda item: item.update(status="Closed"),
        lambda item: item.update(due="2027-03-30"),
        lambda item: item.update(due=None),
        lambda item: item.update(asks="Confirm something else"),
        lambda item: item.update(item_id="FICT-099"),
    ],
)
def test_a_record_that_its_own_passage_contradicts_is_refused(
    change: Callable[[dict[str, object]], object],
) -> None:
    body = json.loads((FOLDER / "open-items.json").read_text())
    change(body["items"][0])
    record = json.dumps(body).encode()
    with pytest.raises(OpenItemsError, match="item_differs_from_its_passage"):
        admitted_items(record, *RECORD, observed(CUTOFF, record), CUTOFF, passages())


def test_a_passage_or_title_that_the_reader_did_not_find_is_refused() -> None:
    record = (FOLDER / "open-items.json").read_bytes()
    evidence = observed(CUTOFF)
    other = passages({("SRC-RFI@rev 4", "row 1"): "row 1: FICT-001. Something else."})
    with pytest.raises(OpenItemsError, match="passage_not_read"):
        admitted_items(record, *RECORD, evidence, CUTOFF, other)
    body = json.loads(record)
    body["items"][0]["source"]["title"] = "Another log"
    changed = json.dumps(body).encode()
    with pytest.raises(OpenItemsError, match="item_of_another_title"):
        admitted_items(changed, *RECORD, observed(CUTOFF, changed), CUTOFF, passages())


FRIDAY = "15 are due by Friday. Confirm that each can close."
LINE = "## Name an owner\n"


def topic(text: str) -> str:
    assert FRIDAY in GOOD
    return GOOD.replace(FRIDAY, text)


def detail(text: str) -> str:
    assert LINE in GOOD
    return GOOD.replace(LINE, f"{LINE}\n{text}\n")


#: FICT-001 has Vance Mechanical, Open, 03/23/27. FICT-024 has nobody, Open, 03/16/27.
#: FICT-002 has Harlow Steel, Blocked and no date.
@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda: topic("FICT-001 is with Ruth Sandoval."), "open_item_owner_differs:FICT-001"),
        (lambda: topic("FICT-001. Owner: Somebody New."), "open_item_owner_differs:FICT-001"),
        (lambda: topic("Somebody New owns FICT-001."), "open_item_owner_differs:FICT-001"),
        (lambda: topic("FICT-024. Owner: Somebody New."), "open_item_owner_differs:FICT-024"),
        (lambda: detail("FICT-001 is due 03/30/27."), "open_item_due_differs:FICT-001"),
        (lambda: detail("FICT-001 is due March 30."), "open_item_due_differs:FICT-001"),
        (lambda: detail("FICT-001 is due 2027-03-30."), "open_item_due_differs:FICT-001"),
        (lambda: topic("FICT-001 is overdue."), "open_item_due_differs:FICT-001"),
        (lambda: detail("FICT-002 was promised 03/16/27."), "open_item_due_differs:FICT-002"),
        (lambda: topic("FICT-001 is closed."), "open_item_status_differs:FICT-001"),
        (lambda: topic("Confirm the anchor bolt pattern at grid C4. Owner: Ruth Sandoval."),
         "open_item_owner_differs:FICT-001"),
        (lambda: topic("The owner of FICT-001 is easy: owner not known."),
         "open_item_owner_differs:FICT-001"),
        (lambda: detail("**Decision:** FICT-001 stays with Alice Crane."),
         "open_item_owner_differs:FICT-001"),
        (lambda: detail("FICT-001 and FICT-002 are with Alice Crane."),
         "open_item_owner_differs:FICT-00"),
        (lambda: detail("- **FICT-001:**\n  - Owner: Alice Crane"),
         "open_item_owner_differs:FICT-001"),
        (lambda: detail("| Step | Who | Item |\n| --- | --- | --- |\n"
                        "| Call first | Alice Crane | FICT-001 |"),
         "open_item_owner_differs:FICT-001"),
        (lambda: detail("| Step | Item | When |\n| --- | --- | --- |\n"
                        "| Call first | FICT-001 | 03/30/27 |"),
         "open_item_due_differs:FICT-001"),
        (lambda: detail("| Step | Note |\n| --- | --- |\n"
                        "| Call first | FICT-001, held by Alice Crane |"),
         "open_item_owner_differs:FICT-001"),
        (lambda: detail("| Step | Item | Status |\n| --- | --- | --- |\n"
                        "| Call first | FICT-001 | Blocked |"),
         "open_item_status_differs:FICT-001"),
        (lambda: topic("25 are due by Friday."), "open_item_sum_differs:topic-3"),
        (lambda: topic("Fourteen are due by Friday."), "open_item_sum_differs:topic-3"),
        (lambda: topic("3 items are overdue."), "open_item_sum_differs:topic-3"),
        (lambda: topic("15 are due soon."), "open_item_sum_not_known:topic-3"),
        (lambda: topic("3 items are open."), "open_item_sum_differs:topic-3"),
        (lambda: topic("Three items remain outstanding."), "open_item_sum_differs:topic-3"),
        (lambda: detail("Only 12 items are due by 03/19/27."), "open_item_sum_differs:part-"),
    ],
)  # fmt: skip
def test_what_was_refused_before_the_fixed_forms_still_is(
    change: Callable[[], str], why: str
) -> None:
    """The reviewed cases of R02. The reason may be another now: a line is read as fields."""
    assert faults(GOOD) == () != faults(change()), why


@pytest.mark.parametrize(
    "change",
    [
        lambda: topic("Fifteen items are due by Friday; none may slip."),
        lambda: detail("15 are due by 03/19/27. 14 are due on March 16. No items are overdue."),
        lambda: detail("15 are due this week."),
    ],
)
def test_a_sum_that_the_record_also_has_is_no_fault(change: Callable[[], str]) -> None:
    assert faults(change()) == ()


def test_a_timed_sum_is_told_for_the_day_on_which_it_is_read() -> None:
    later = checked(GOOD, date(2027, 1, 11)).reasons  # the day of the first printed example
    assert len(later) == 1 and later[0].startswith("open_item_sum_differs:part-")
