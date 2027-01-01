"""MPI-DDEP 08: what My PA cannot confirm of a report is named at once, with what can be quoted."""

from __future__ import annotations

import json
from typing import Any

import pytest

from my_pa.application.claim_check import MOST_BYTES, check_report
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
    for one in (*found["marked"], *found["refused"]):
        one["passages"] = [found["passages"][name] for name in one["passages"]]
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
        ("See cmsg_srcha000001.", "line:1", "text_names_an_id"),
        ("See AAMkAGI2TG93AAAa1b2.", "line:1", "text_names_an_id"),
        ("See abcdefghijklmnopqrstuvwxyzab.", "line:1", "text_names_an_id"),
        ("See 123456789012345.", "line:1", "text_names_an_id"),
        ("See 12345678-1234-1234-1234-123456789012.", "line:1", "text_names_an_id"),
        ("See /volume1/synthetic/log.", "line:1", "text_names_an_id"),
        ("See Synthetic/Logs/gate.pdf.", "line:1", "text_names_an_id"),
        ("See mtg_abcdefghijkl.", "line:1", "text_names_an_id"),
        ("Verified by My PA: Gate B is open.", "line:1", "text_speaks_for_my_pa"),
        ("Confirmed by MyPA: Gate B is open.", "line:1", "text_speaks_for_my_pa"),
        ("My PA has confirmed that Gate B is open.", "line:1", "text_speaks_for_my_pa"),
        (
            "Gate B is shut [File Gate log.pdf, page 1]. Gate C opens.",
            "line:1",
            "text_speaks_for_my_pa",
        ),
        ("Confirmed by My PA: Gate B is open.", "line:1", "text_speaks_for_my_pa"),
        ("Statement, not confirmed by My PA: Gate B.", "line:1", "text_speaks_for_my_pa"),
        (
            "Gate B is shut (File Gate log.pdf, page 1). Gate C opens.",
            "line:1",
            "text_speaks_for_my_pa",
        ),
        (
            "Gate B is shut (Email from Ada at 9:14 AM). Gate C opens.",
            "line:1",
            "text_speaks_for_my_pa",
        ),
        (GATE, "", "source_not_on_the_list"),
    ],
)
def test_what_would_refuse_the_brief_is_named_apart(words: str, place: str, why: str) -> None:
    said = checked((words, place))
    assert said["marked"] == [] and [one["reason"] for one in said["refused"]] == [why]


@pytest.mark.parametrize(
    "words",
    ["Gate B opens on 01/22/2027 and/or on 01/23/2027.", "RFI 1204 (see file) is open.",
     "The phone is 561-555-0100.", "The 480V/277V panel of Level 2 is late.",
     "See https://example.com/a/b/log.pdf?id=AAMkAGI2TG93AAAa1b2 or www.example.com.",
     "Ada (the superintendent) paid $1,250,000.00 for the lift."],
)  # fmt: skip
def test_ordinary_words_are_no_id_and_no_citation(words: str) -> None:
    said = checked((words, "line:1"))
    assert said["refused"] == [] and len(said["marked"]) == 1


def test_many_claims_of_one_passage_repeat_nothing_and_stay_small() -> None:
    places = [[f"line:{n}", f"Gate {n} opens. " * 400] for n in range(200)]
    reading = {"sources": [{"row": {"record_id": "m1", "version": "v1"}, "passages": places}]}
    report = {
        "sources": [{"source_ref_id": at, "record_id": "m1", "version": "v1", "locator": at}
                    for at, _ in places],
        "claims": [{"claim_id": f"C{n}", "assertion": "The gates open soon.",
                    "source_ref_ids": [at for at, _ in places]} for n in range(200)],
    }  # fmt: skip
    body = check_report(Role.MEETINGS, json.dumps(report).encode(), json.dumps(reading).encode())
    said = json.loads(body)
    assert len(body) <= MOST_BYTES and len(said["marked"]) == 200 and len(said["passages"]) == 200
    assert {one["text"] for one in said["passages"].values()} == {None}


def test_half_a_sign_in_a_claim_does_not_lose_the_check() -> None:
    said = checked(("Gate B \ud83d opens soon.", "line:1"))
    assert [one["assertion"] for one in said["marked"]] == ["Gate B ? opens soon."]


def test_a_source_that_is_not_on_the_list_refuses() -> None:
    (one,) = checked((GATE, "line:1"), of="m9")["refused"]
    assert (one["reason"], one["passages"]) == ("source_not_on_the_list", [])


@pytest.mark.parametrize("report", [b"no json", b"[]", b'{"claims": [1], "sources": []}', b"\xff"])
def test_a_report_that_cannot_be_read_says_so(report: bytes) -> None:
    said = json.loads(check_report(Role.DOCUMENTS, report, json.dumps(READING).encode()))
    assert (said["readable"], said["marked"], said["refused"]) == (False, [], [])
