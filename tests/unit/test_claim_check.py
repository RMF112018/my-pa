"""MPI-DDEP 08: what My PA cannot confirm of a report is named at once, with what can be quoted."""

from __future__ import annotations

import json
from typing import Any

import pytest

from my_pa.application.claim_check import check_report
from my_pa.domain.meeting.research_exchange import Role

GATE, MORE = "Gate B opens on January 22.", "We refuse: \u2026 \u2022 The crane is paid."
READING = {"sources": [{"row": {"record_id": "m1", "version": "v1"},
                        "passages": [["line:1", GATE], ["line:3", MORE]]}]}  # fmt: skip


def checked(*claims: tuple[str, str], of: str = "m1") -> dict[str, Any]:
    """Each claim with its place."""
    report = {
        "sources": [{"source_ref_id": place, "record_id": of, "version": "v1", "locator": place}
                    for place in ("line:1", "line:3")],
        "claims": [{"claim_id": f"C{n}", "assertion": words, "source_ref_ids": [place] if place
                    else []} for n, (words, place) in enumerate(claims, 1)],
    }  # fmt: skip
    body = check_report(Role.MEETINGS, json.dumps(report).encode(), json.dumps(READING).encode())
    found: dict[str, Any] = json.loads(body)
    return found


def test_all_that_will_be_marked_is_named_at_once_with_its_passage() -> None:
    said = checked((GATE, "line:1"), ("Gate B opens soon.", "line:1"),
                   ("The crane is paid.", "line:3"))  # fmt: skip
    assert said["refused"] == [] and said["readable"] and said["role"] == "MEETINGS"
    assert [(one["claim_id"], one["reason"]) for one in said["marked"]] == [
        ("C2", "not_confirmed"), ("C3", "not_confirmed"),
    ]  # fmt: skip
    assert [one["passages"] for one in said["marked"]] == [
        [{"source_id": "m1", "version": "v1", "locator": "line:1", "text": GATE, "quotable": True}],
        [{"source_id": "m1", "version": "v1", "locator": "line:3", "text": MORE,
          "quotable": False}],
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("words", "place", "why"),
    [
        ("They open it soon.", "line:1", "subject_not_named"),
        ("See mtg_synthetic0a01b for it.", "line:1", "subject_not_named"),
        ("See mtg_synthetic0a01b.", "line:1", "text_names_an_id"),
        ("Two\nlines.", "line:1", "text_not_one_line"),
        (GATE, "", "source_not_on_the_list"),
    ],
)
def test_what_would_refuse_the_brief_is_named_apart(words: str, place: str, why: str) -> None:
    said = checked((words, place))
    assert said["marked"] == [] and [one["reason"] for one in said["refused"]] == [why]


def test_a_source_that_is_not_on_the_list_refuses() -> None:
    (one,) = checked((GATE, "line:1"), of="m9")["refused"]
    assert (one["reason"], one["passages"]) == ("source_not_on_the_list", [])


@pytest.mark.parametrize("report", [b"no json", b"[]", b'{"claims": [1], "sources": []}', b"\xff"])
def test_a_report_that_cannot_be_read_says_so(report: bytes) -> None:
    said = json.loads(check_report(Role.DOCUMENTS, report, json.dumps(READING).encode()))
    assert (said["readable"], said["marked"], said["refused"]) == (False, [], [])
