"""MPI-DDEP 08: a passage is a whole paragraph, and only whole sentences of it stand."""

from __future__ import annotations

import time

import pytest

from my_pa.domain.meeting.paragraphs import is_whole, paragraphs, stands_in


def stands(words: str, text: str | list[tuple[str, str]]) -> bool:
    """As a claim, at any place of the source."""
    parts = [("", text)] if isinstance(text, str) else text
    return any(stands_in(words, one) for one in paragraphs(parts).values())


UNDER_TWO = "We do not accept:\n\nGate B:\n\nWe pay the cost.\n\nGate C:\n\nWe work on Sunday."
OVER_TWO = "The change order was not\napproved by the owner on January 14.\n"


@pytest.mark.parametrize(
    ("words", "text"),
    [
        ("approved by the owner on January 14.", OVER_TWO),
        ("approved by the owner on January 14.", OVER_TWO.replace("\n", "\n\n", 1)),
        ("The crane lift is approved", "The crane lift is approved\nonly if the wind stays low."),
        ("The crane lift is approved", "The crane lift is approved\x0cnever"),
        ("the crane lift is approved.", "It is false that\nthe crane lift is approved."),
        ("Smith approved the crane lift.", "Nobody but Mr. Smith approved the crane lift."),
        ("4 is approved.", "None of the changes up to No. 4 is approved."),
        ("20 days are accepted.", "The owner denies that approx. 20 days are accepted."),
        ("Moss agreed.", "Nobody but J. Moss agreed."),
        ("Gate B opens.", "It is not so that at 5 p.m. Gate B opens."),
        ("Gate B opens.", "Not true:\n- Gate B opens."),
        ("Gate B opens.", "Not true:\n\n- Gate B opens."),
        ("Gate B opens.", "These are refused\n- Gate B opens."),
        ("Change order 12", "## Not approved\n\n- Change order 12\n"),
        ("Bode ships it.", "# No decisions\n- Steel is bought. Bode ships it."),
        ("Steel by Bode", "- Refused\n  - Steel by Bode\n"),
        ("Gate B opens.", "Not true:\n- The crane is here. Gate B opens."),
        ("The gate opens.", 'He was wrong to say "No. The gate opens. Go."'),
        ("The gate opens.", "Nobody said (Wait. The gate opens. Go.) today."),
        ("Lift approved", "Gate B is open. Lift approved"),
        ("Bode agreed.", "All but Evan,\nBode agreed."),
        ("as of today approved.", "The change was not\n- as of today approved."),
        ("Jones approved the pour.", "Nobody except Supt. Jones approved the pour."),
        ("Jones approved the pour.", "Nobody except supt. Jones approved the pour."),
        ("Jones approved the pour.", "Nobody except Fmn. Jones approved the pour."),
        ("Bode approved it.", "All but Engr. Moss, Asst. Bode approved it."),
        ("Hall approved the pour.", "Nobody at Arch. Hall approved the pour."),
        ("We pay the extra cost.", "We do not accept the following:\n\nWe pay the extra cost."),
        (
            "We work on Sunday.",
            "We do not accept the following:\n\nWe pay the extra cost.\n\nWe work on Sunday.",
        ),
        ("We pay the extra cost.", "**Not accepted:**\n\n**Gate B:**\n\nWe pay the extra cost."),
        (
            "We pay the extra cost.",
            f"{'It rained. ' * 40}We refuse this:\n\nWe pay the extra cost.",
        ),
        ("Lee approved the pour.", "Bode denied that\n\nLee approved the pour."),
        ("Lee approved the pour.", "Bode denied that\n\n---\n\nLee approved the pour."),
        ("Jones approved the pour.", "Nobody except Supt.\n\nJones approved the pour."),
        ("The gate opens.", "He was wrong to say 'No. The gate opens. Go.'"),
        ("The gate opens.", "Wrong is \u2018It rained. The gate opens. Don\u2019t go.\u2019"),
        ("The gate opens.", "Wrong is \u00abIt rained. The gate opens. It rains.\u00bb"),
        ("The gate opens on January 2.", "Ada wrote:\n> The gate opens on January 2."),
        # P1 of the review of 5c4023ae4: a numbered line, and a text with a colon under another.
        ("We pay the extra cost.", "3. We do not accept the following:\n\nWe pay the extra cost."),
        ("We pay the extra cost.", "b) Excluded:\n\nWe pay the extra cost."),
        ("We pay the extra cost.", "- Excluded:\n\nWe pay the extra cost."),
        ("We work.", "3. Excluded:\n\nWe pay.\n\nWe work."),
        ("Glass", "3. Excluded:\n- Steel\n- Glass"),
        ("The stone is approved.", "3. Not agreed\n\nThe stone is approved."),
        ("Gate C: \u2022 We work on Sunday.", UNDER_TWO),
        ("We work on Sunday.", UNDER_TWO),
        ("We pay.", "We refuse:\n\n1. Steel\n2. Glass\n\nWe pay."),
        ("We pay the cost.", [("page 1", "3. We refuse:"), ("page 2", "We pay the cost.")]),
        (
            "We refuse: \u2022 2. Glass \u2022 We pay.",
            "We refuse:\n\n1. Steel\n2. Glass\n\nWe pay.",
        ),
        (
            "Gate C: \u2022 We work on Sunday.",
            "We do not accept:\n\nWe pay.\n\nGate C:\n\nWe work on Sunday.",
        ),
        ("We work.", [("page 1", "3. We refuse:"), ("page 2", "We pay.\n\nWe work.")]),
        ("We refuse: \u2026 \u2022 We work.", "We refuse:\n\nWe pay.\n\nWe work. Ada left."),
        # Whether the first text still holds for the second paragraph, nobody can say.
        ("We refuse: \u2022 We work on Sunday.", "We refuse:\n\nWe pay.\n\nWe work on Sunday."),
        ("We refuse: \u2026 \u2022 We work.", "We refuse:\n\nWe pay.\n\nWe work."),
        ("We refuse: \u2022 Lift.", "We refuse:\n\nWe pay.\n\n- Lift.\n"),
        ("Gate B opens.", "Here is the list of what is wrong:\n\nGate B opens."),
    ],
)
def test_a_part_that_can_say_the_opposite_does_not_stand(
    words: str, text: str | list[tuple[str, str]]
) -> None:
    assert not stands(words, text)


@pytest.mark.parametrize(
    ("words", "text"),
    [
        ("The change order was not approved by the owner on January 14.", OVER_TWO),
        ("The change order was not approved by the owner on January 14.",
         OVER_TWO.replace("\n", "\n\n", 1)),
        ("Nobody but Mr. Smith approved the crane lift.",
         "It rained. Nobody but Mr. Smith approved the crane lift. Ada left."),
        ("Not true: \u2022 Gate B opens.", "Not true:\n- Gate B opens."),
        ("Not approved \u2022 Change order 12", "## Not approved\n\n- Change order 12\n"),
        ("Refused \u2022 Steel by Bode", "- Refused\n  - Steel\n    by Bode\n"),
        ("Gate B opens", "- Gate B opens\n- Gate C does not"),
        ("Gate C does not", "- Gate B opens\n- Gate C does not"),
        ("Ada Moss: yes", "Ada Moss: yes\nEvan Bode: no"),
        ("The gate opens.", 'He said "no." The gate opens.'),
        ("the gate opens.", "It is done.\n\nthe gate opens."),
        ("Steel is bought. Bode ships it.", "# Notes\n- Steel is bought. Bode ships it."),
        ("Bode ships it.", "# Notes\nDecisions:\n- Steel is bought. Bode ships it."),
        ("The gate opens.", "Hi Ada,\nThe gate opens."),
        ("We refuse: \u2022 We pay.", "We refuse:\n\nWe pay. Ada left.\n\nWe work on Sunday."),
        ("3. Excluded: \u2022 We pay.", "3. Excluded:\n\nWe pay.\n"),
        ("3. Not agreed \u2022 The stone is here.",
         "2. Budget\n\nIt is used up.\n\n3. Not agreed\n\nThe stone is here."),
        ("It is late.", "3. Budget\n\nIt is used up.\n\nIt is late."),
        ("Steel is here.", "3. Excluded:\n\nWe pay.\n\n4. Steel is here."),
        ("Steel", "3. Excluded:\n- Glass\n4. Steel"),
        ("3. Excluded: \u2022 b) Steel", "3. Excluded:\na) Glass\nb) Steel\n4. Doors"),
        ("Cost: \u2022 We pay.", "Schedule:\n\nIt is late.\n\nCost:\n\nWe pay."),
        ("Gate C opens.",
         "Here is the update for this week:\n\nGate B opens.\n\nGate C opens."),
        ("Ada left.", "Bode denied that\n\nLee approved the pour.\n\nAda left."),
        ("Evan Bode: no", "Ada Moss: yes\n\nEvan Bode: no"),
        ("Gate B opens.", "Refused:\n\n- Steel\n\nGate B opens."),
        ("Gate B opens.", "Refused:\n\nSteel.\n\n## Agreed\nGate B opens."),
        ("Gate B opens.", "It rained.\n\nMeeting notes:\n\nGate B opens."),
        ("Gate B opens.", "Team,\n\nGate B opens."),
        ("The gate opens.", "Ada\u2019s lift is the owners\u2019 lift. The gate opens."),
        ("The gate opens.", "He said \u2018no.\u2019 The gate opens."),
        ("It opens on May 2.", "It opens on May 2. Ada left."),
        ("Gate B opens.", "It is so.\nGate B opens.\nAda left."),
    ],
)  # fmt: skip
def test_whole_sentences_stand_over_the_lines_and_with_what_leads_to_them(
    words: str, text: str
) -> None:
    assert stands(words, text)


def test_a_list_ends_with_the_text_after_it() -> None:
    text = "Refused:\n- Steel\n- Glass\n\nThe rest is agreed.\n\n- Doors\n"
    assert list(paragraphs([("", text)]).items()) == [
        ("line:1", "Refused:"),
        ("line:2", "Refused: \u2022 Steel"),
        ("line:3", "Refused: \u2022 Glass"),
        ("line:5", "The rest is agreed."),
        ("line:7", "- Doors"),
    ]


def test_of_a_long_text_the_last_sentence_leads_to_what_follows() -> None:
    made = paragraphs([("", f"{'It rained. ' * 40}We refuse this:\n\nWe pay.")])
    assert made["line:3"] == "We refuse this: \u2022 We pay."


def test_a_lead_that_is_too_long_is_not_repeated_and_nothing_under_it_stands() -> None:
    made = paragraphs([("", f"{'Never ' * 60}these:\n- Gate B opens.")])
    assert made["line:2"] == "\u2026 \u2022 Gate B opens."
    assert not is_whole(made["line:2"])
    assert not stands_in(made["line:2"], made["line:2"])
    assert not stands_in("Gate B opens.", made["line:2"])


def test_a_text_that_leads_to_what_follows_is_repeated_before_it() -> None:
    made = paragraphs(
        [
            ("page:1", "We refuse:\n\nWe pay.\n\nIt rained.\n"),
            ("page:2", "We work on Sunday.\n\nAccepted:\n\nGate B\n\nIt opens.\n\nAda left."),
        ]
    )
    assert list(made.values()) == [
        "We refuse:",
        "We refuse: \u2022 We pay.",
        "We refuse: \u2026 \u2022 It rained.",
        "We refuse: \u2026 \u2022 We work on Sunday.",
        "We refuse: \u2026 \u2022 Accepted:",
        "Accepted: \u2022 Gate B",
        "Accepted: \u2022 Gate B \u2022 It opens.",
        "Accepted: \u2026 \u2022 Ada left.",
    ]


def test_more_texts_than_are_repeated_leave_nothing_whole_under_them() -> None:
    made = paragraphs([("", "We refuse this and the other one:\n\n" * 30 + "Gate B opens.")])
    assert list(made.values())[-1].endswith(" \u2022 Gate B opens.")
    assert not is_whole(list(made.values())[-1])


def test_the_turn_of_a_page_is_not_the_end_of_a_sentence() -> None:
    made = paragraphs(
        [
            ("page:1", "All is well.\n\nThe lift was not\n\nPage 1 of 2"),
            ("page:2", "Fern Hall\n\napproved by the owner. Ada left."),
        ]
    )
    assert made == {
        "page:1, line 1": "All is well.",
        "page:1, line 3": "The lift was not \u2026",
        "page:1, line 5": "The lift was not \u2022 Page 1 of 2 \u2026",
        "page:2, line 1": "\u2026 Fern Hall approved by the owner. Ada left.",
    }
    cut = made["page:2, line 1"]
    assert stands_in("Ada left.", cut) and stands_in("All is well.", made["page:1, line 1"])
    for words in ("approved by the owner.", "Fern Hall approved by the owner.", cut):
        assert not stands_in(words, cut)
    # Nothing goes on with a small letter, but the page before is not finished.
    made = paragraphs([("page:1", "Nobody thinks that"), ("page:2", "Ada left.")])
    assert not any(stands_in("Ada left.", one) for one in made.values())
    # The cells of a sheet are no running text.
    made = paragraphs([("sheet:A#1", "Gate B"), ("sheet:A#2", "open")])
    assert list(made.values()) == ["Gate B", "open"]


def test_the_check_of_a_long_line_takes_no_time() -> None:
    line = " ".join(f"Ab{n} opens." for n in range(40_000))
    began = time.process_time()
    assert not stands_in("zz", line) and stands_in("Ab39999 opens.", line)
    assert time.process_time() - began < 2
    began = time.process_time()
    for one in ("We refuse:\n\n", "Gate B\n\n", "We pay. It rains.\n\n", "We refuse:\n\nNo.\n\n",
                "3. We refuse:\n\nNo.\n\n", "We do refuse this:\n\nGate:\n\nNo.\n\n"):  # fmt: skip
        assert len(paragraphs([("", one * 20_000)])) >= 20_000
    assert time.process_time() - began < 8
