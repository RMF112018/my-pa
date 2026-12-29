"""MPI-DDEP 07, correction R02: the frozen controls of what a brief may say of an item.

`item-forms.json` was written, and its digest taken, before the code. Fictional content only.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from my_pa.application.brief_items import check_items, project_item
from my_pa.domain.meeting.notebook_enriched import check_brief
from tests.ddep_integration.open_items import FOLDER, no_items, observed, sixty
from tests.unit.test_open_items import CUTOFF, GOOD, READ_ON, ZONE, detail, topic

CASES = json.loads((FOLDER / "item-forms.json").read_text())["lines"]
FOUR = next(
    line for line in (FOLDER / "SRC-MIN.txt").read_text().split("\n") if line.startswith("item 4: ")
)
NEXT = "\n## Name an owner\n"
PLAIN = "## Purpose\n\n- Agree on the list.\n\n## Notes\n\n{}\n\n## Next\n\n- Pour on time.\n"


def reasons(brief: str, title: str = "Fictional Standup") -> tuple[str, ...]:
    items = sixty(CUTOFF)
    return check_items(brief.encode(), items, observed(CUTOFF), ZONE, READ_ON, title).reasons


def agrees(found: tuple[str, ...], wanted: list[str]) -> bool:
    """Exactly the reasons that were written down, whatever their order."""
    return all(any(one.startswith(w) for one in found) for w in wanted) and all(
        any(one.startswith(w) for w in wanted) for one in found
    )


@pytest.mark.parametrize("coded", [False, True], ids=["plain", "coded"])
@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_a_line_gives_what_was_written_down_with_codes_and_without(
    case: dict[str, Any], coded: bool
) -> None:
    said = case["text"].replace("@MIN4@", FOUR)
    if coded and said.startswith("#"):
        # At the end of its section: what follows a heading stands below it.
        assert GOOD.count(NEXT) == 1
        brief = GOOD.replace(NEXT, f"\n{said}\n{NEXT}")
    elif coded:
        brief = (topic if case["where"] == "topic" else detail)(said)
    else:
        brief = PLAIN.format(said)
    assert agrees(reasons(brief), case["reasons"]), reasons(brief)


def test_every_item_in_the_form_that_the_product_writes_is_admitted_everywhere() -> None:
    lines = [project_item(item, ZONE) for item in sixty(CUTOFF).items]
    assert len(lines) == 60 and reasons(PLAIN.format("\n".join(f"- {x}" for x in lines))) == ()
    assert reasons(PLAIN.format("\n\n".join(lines))) == ()


def test_the_contract_of_the_layout_still_takes_the_coded_example() -> None:
    assert check_brief(GOOD, "Fictional Standup").title == "Fictional Standup"
    assert reasons(GOOD) == ()


@pytest.mark.parametrize(
    "said",
    [
        "Detail: Zoe Lind has FICT-001",
        "<!-- FICT-001 is with Zoe Lind -->",
        "<!-- note\nFICT-001 is with Zoe Lind\n-->",
        "> FICT-001 is with Zoe Lind.",
        "1. FICT-001 is with Zoe Lind.",
        "FICT&#45;001 is with Zoe Lind.",
        "FICT\\-001 is with Zoe Lind.",
        "FICT_001 is with Zoe Lind.",
        "[FICT-001](https://example.com) is with Zoe Lind.",
        "~~FICT-001~~ is with Zoe Lind.",
        "FICT-001 | Zoe Lind",
        "Item | Who\n--- | ---\nFICT-001 | Zoe Lind",
        "| Field | FICT-001 |\n| --- | --- |\n| Owner | Zoe Lind |",
        "### FICT-001\n\n| Field | Value |\n| --- | --- |\n| Owner | Zoe Lind |",
        "### FICT-001\n\n#### Zoe Lind has it",
        "### FICT-001 and FICT-002\n\nZoe Lind has both.",
        "FICT-001.\nOwner: Vance Mechanical, helped by Zoe Lind.",
        "FICT-001. Owner: Vance Mechanical. Owner: Zoe Lind.",
        "FICT-001. Status: Open since it was closed.",
        "FICT-001. Due: 03/23/27, moved to 03/30/27.",
        "FICT-001 to FICT-009 are closed.",
        "Overdue: Items: Zoe Lind, FICT-001.",
        "3% of the items are assigned.",
        "Half of the items are closed.",
        "FICT-<span>001</span> is with Zoe Lind.",
        "FICT<!-- x -->-001 is with Zoe Lind.",
        "<b title='FICT-001 is closed'>Read this.</b>",
        "FI\u0421T-001 is with Zoe Lind.",
        "FICT-OO1 is with Zoe Lind.",
        "F I C T-001 is with Zoe Lind.",
        "Sixty items are closed.",
        "Twenty-two items are closed.",
        "Confirm the anchor bolt pattern at grid C-4 with Zoe Lind.",
        "Nobody but Zoe Lind can confirm the anchor bolt pattern at grid C4.",
    ],
)
def test_no_other_way_to_write_it_passes(said: str) -> None:
    assert reasons(PLAIN.format(said)) != ()


@pytest.mark.parametrize(
    "said",
    [
        "Phase 2 complete. The crane leaves on Friday.",
        "Zoe Lind asked for a second pump.\n\nOwner: Zoe Lind. Due: 04/01/27.",
        "The gap is 5\u03bcm wide.",
        "3 of 8 trades have signed.",
        "Read RFI 114 and sheet A-201 first.",
        "| Trade | Crew |\n| --- | --- |\n| Steel | 12 |",
    ],
)
def test_text_that_names_no_item_is_free(said: str) -> None:
    assert reasons(PLAIN.format(said)) == ()


def test_the_title_of_the_meeting_is_not_the_authors_to_change() -> None:
    said = "# FICT-001 review\n\n## Purpose\n\n- Agree on the list.\n"
    assert reasons(said, "FICT-001 review") == () != reasons(said)


def test_a_closed_item_may_be_named_as_closed_only_and_a_code_of_numbers_is_one() -> None:
    from dataclasses import replace

    items = sixty(CUTOFF)
    numbered = replace(items.items[0], item_id="7.03")
    items = replace(items, items=(numbered,), others={"7.01": "closed"})

    def check(said: str) -> tuple[str, ...]:
        brief = PLAIN.format(said).encode()
        return check_items(brief, items, observed(CUTOFF), ZONE, date(2027, 3, 15)).reasons

    assert check("7.01. Status: Closed.") == check("7.03. Owner: Vance Mechanical.") == ()
    assert check("The job costs $7.03 more, or 17.03%.") == ()
    assert check("7.01. Owner: Vance Mechanical.") == ("open_item_owner_differs:7.01",)
    assert check("7.01 is open again.") == ("open_item_form:7.01",)
    assert check("7.03 is with Zoe Lind.") == ("open_item_form:7.03",)
    assert check("Constraint 7.99 is with Zoe Lind.")[0].startswith("open_item_not_in_the_record")


def test_a_project_without_open_items_admits_a_brief_and_no_count_of_them() -> None:
    items, at = no_items(CUTOFF), datetime(2027, 3, 15, tzinfo=UTC).date()

    def check(said: str) -> tuple[str, ...]:
        brief = PLAIN.format(said).encode()
        return check_items(brief, items, observed(CUTOFF), ZONE, at).reasons

    assert check("Bring the plan.") == check("No items are open.") == ()
    assert check("3 items are open.") != () and check("Two items are closed.") != ()
