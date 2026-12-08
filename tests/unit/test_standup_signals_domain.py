# ruff: noqa: E501 - the notebook fixture keeps rows as the transcription writes them
"""WP-SUS-2: the pure half of standup signals -- notebook parser, matching, judge answers,
drafts and pack paging. Synthetic fixtures only."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

from my_pa.domain.meeting.standup_notebook import (
    NotebookSection,
    best_title_match,
    is_notebook_transcription_name,
    looks_like_action,
    normalise_title,
    parse_notebook,
    parse_project_map,
    read_notebook,
    same_person,
    split_project_prefix,
    strip_title,
    title_match_score,
)
from my_pa.domain.meeting.standup_signals import (
    MAX_PACK_PAGE_BYTES,
    NEW_ITEM_DUE_DAYS,
    Confidence,
    JudgedItem,
    Segment,
    StatusHint,
    draft_row,
    excerpt,
    item_judge_user_prompt,
    member_spans,
    overlaps,
    page_units,
    read_item_judgement,
    read_mail_judgement,
    read_new_items,
    speaker_matches,
    update_line,
)

NOTEBOOK = """# Standup — handwritten transcription

- Source: `synthetic.pdf`

## Page 4 — Avery Example

### Weekly objectives

- Row 02 · ALPHA: Update change events with vendor list | BLOCKED: no | DONE: no | CANCEL: no | Confidence: high
### Daily objectives

- Row +01 · ALPHA: Pump room ATP | BLOCKED: no | DONE: no | CANCEL: no | Confidence: high

## Page 5 — Jo Sample

### Daily objectives

- Row 01 · `SYN-0001`: (checkbox only) | BLOCKED: no | DONE: yes | CANCEL: no | Confidence: high
- Row 02 · `SYN-0002`: one remaining | a | b | BLOCKED: yes | DONE: no | CANCEL: no | Confidence: medium
- Row 03 · `bad key with spaces and way too long ok`: text | BLOCKED: no | DONE: no | CANCEL: yes
### Notes

- Row 01: Call the glazier | BLOCKED: no | DONE: no | CANCEL: no | Confidence: high
- Row 03: Today — printed reference: Elevator change order | BLOCKED: no | DONE: no | CANCEL: no | Confidence: high
- Not a row at all

## Unreadable

- Row 09 · `SYN-0099`: ignored after the pages | BLOCKED: no | DONE: yes | CANCEL: no
"""


def test_notebook_rows_parse_keys_flags_members_and_sections() -> None:
    rows = parse_notebook(NOTEBOOK)
    assert [row.label for row in rows] == ["02", "+01", "01", "02", "03", "01", "03"]
    first = rows[0]
    assert (first.page, first.member, first.section) == (4, "Avery Example", NotebookSection.WEEKLY)
    assert first.item_key is None and first.text == "ALPHA: Update change events with vendor list"
    done = rows[2]
    assert done.item_key == "SYN-0001" and done.text is None and done.done and not done.blocked
    blocked = rows[3]
    assert (
        blocked.item_key == "SYN-0002"
        and blocked.blocked
        and blocked.text == "one remaining | a | b"
    )
    assert blocked.confidence == "medium"
    cancelled = rows[4]
    assert cancelled.cancel and cancelled.confidence is None
    note = rows[5]
    assert note.section is NotebookSection.NOTES and note.text == "Call the glazier"
    printed = rows[6]
    assert printed.printed_reference == "Elevator change order" and printed.text == "Today"
    assert done.locator == "p5/daily_objectives/01"


def test_a_key_the_list_would_refuse_is_no_key() -> None:
    row = parse_notebook(
        "## Page 1 — A B\n### Notes\n"
        "- Row 01 · `bad\tkey`: x | BLOCKED: no | DONE: no | CANCEL: no\n"
    )
    assert row[0].item_key is None


def test_the_parser_never_raises_and_bounds_rows() -> None:
    assert parse_notebook("") == ()
    assert parse_notebook("garbage\n- Row 01 · x | BLOCKED: no | DONE: no | CANCEL: no") == ()
    many = "## Page 1 — A B\n" + "- Row 01 · t | BLOCKED: no | DONE: no | CANCEL: no\n" * 3000
    assert len(parse_notebook(many)) == 2000


def test_unreadable_row_like_lines_are_counted_never_guessed() -> None:
    parsed = read_notebook(NOTEBOOK)
    assert len(parsed.rows) == 7
    assert parsed.unparsed == 1  # the row after `## Unreadable`, outside any page
    broken = "## Page 1 — A B\n- Row 01 · no flags here\n- Row 02 · t | BLOCKED: no | DONE: no | CANCEL: no\n"
    assert read_notebook(broken).unparsed == 1 and len(read_notebook(broken).rows) == 1


@pytest.mark.parametrize(
    ("heading", "page", "member"),
    [
        ("## Page 3 — Jo Sample", 3, "Jo Sample"),
        ("## Page 3: Jo Sample", 3, "Jo Sample"),
        ("## Page 3 of 5 — Jo Sample", 3, "Jo Sample"),
        ("## Page 3 (Jo Sample)", 3, "Jo Sample"),
        ("# Page 3 — Jo Sample", 3, "Jo Sample"),
        ("## page 3 - Jo Sample (continued)", 3, "Jo Sample"),
        ("## Page 3", 3, None),
    ],
)
def test_page_headings_in_every_spelling(heading: str, page: int, member: str | None) -> None:
    text = f"{heading}\n### Daily objectives\n- Row 01 · t | BLOCKED: no | DONE: no | CANCEL: no\n"
    (row,) = parse_notebook(text)
    assert (row.page, row.member) == (page, member)


def test_a_continued_page_keeps_the_previous_member() -> None:
    text = (
        "## Page 3 — Jo Sample\n- Row 01 · a | BLOCKED: no | DONE: no | CANCEL: no\n"
        "## Page 4 (continued)\n- Row 02 · b | BLOCKED: no | DONE: no | CANCEL: no\n"
    )
    assert [row.member for row in parse_notebook(text)] == ["Jo Sample", "Jo Sample"]


def test_flag_and_confidence_tails_and_wrapped_rows_are_read() -> None:
    text = (
        "## Page 2 — Jo Sample\n### Daily objectives\n"
        "- Row 01 · `SYN-0001`: (checkbox only) | BLOCKED: no | DONE: yes (faint tick) "
        "| CANCEL: no | Confidence: medium — smudged\n"
        "- Row 02 · `SYN-0002`: one long line that the\n"
        "  transcription wrapped | BLOCKED: no | DONE: no | CANCEL: no\n"
        "  | Confidence: high\n"
        "- Row 03 · Order fence panels | Blocked: Yes | Done: no | Cancelled: no\n"
    )
    first, second, third = parse_notebook(text)
    assert first.done and first.confidence == "medium"
    assert second.text == "one long line that the transcription wrapped"
    assert second.confidence == "high"
    assert third.blocked and not third.cancel


PERSON_PAGES = """\
# Standup \u2014 Handwritten notes \u2014 2030-01-10

Source: `20300110-example-standup.annotated.pdf`

Handwriting only. DONE denotes a handwritten check. [?] denotes uncertain handwriting.

## Jo Sample \u2014 page 7

- 02 \u00b7 `K-1` \u00b7 Pump room ATP review \u00b7 **DONE \u2713**
- 04 \u00b7 `K-2` \u00b7 Fence permit to city: Due 1/17/30
  - second line of the same row
  extra wrapped words
- 05 \u00b7 `K-3` \u00b7 Pool heater [?] quote \u00b7 **BLOCKED**
- 06 \u00b7 `K-4` \u00b7 Glazing shop drawings \u00b7 **CANCELLED**

## Avery Example \u2014 page 8

- 01: Call the glazier about the mockup
- 02: Weather was nice today

## Reconciliation note

- 09 \u00b7 `K-9` \u00b7 not a row: it is after the pages
"""


def test_person_page_layout_reads_keys_marks_members_and_pages() -> None:
    parsed = read_notebook(PERSON_PAGES)
    assert parsed.unparsed == 0
    first, second, third, fourth, fifth, sixth = parsed.rows
    assert (first.item_key, first.page, first.member, first.label) == ("K-1", 7, "Jo Sample", "02")
    assert first.done and not first.blocked and not first.cancel
    assert first.title_in_text and first.section is NotebookSection.OTHER
    assert first.confidence == "high" and first.text == "Pump room ATP review"
    assert second.text is not None and second.text.startswith("Fence permit to city: Due 1/17/30")
    assert "second line of the same row" in second.text and "extra wrapped words" in second.text
    assert third.blocked and third.confidence == "medium"
    assert third.text == "Pool heater quote"
    assert fourth.cancel and not fourth.done
    assert (fifth.item_key, fifth.member, fifth.section) == (
        None,
        "Avery Example",
        NotebookSection.NOTES,
    )
    assert not fifth.title_in_text and fifth.text == "Call the glazier about the mockup"
    assert sixth.text == "Weather was nice today"
    assert [row.page for row in parsed.rows] == [7, 7, 7, 7, 8, 8]


def test_person_page_layout_never_raises_and_old_layout_still_reads() -> None:
    assert read_notebook("## Jo Sample \u2014 page 3\n- 99 \u00b7 `` \u00b7 x").unparsed == 0
    assert (
        read_notebook("## Jo Sample \u2014 page 3\n- 99 \u00b7 `bad\u200bkey` \u00b7 x")
        .rows[0]
        .item_key
        is None
    )
    assert len(parse_notebook(NOTEBOOK)) == len(parse_notebook(NOTEBOOK + PERSON_PAGES)) - 6


def test_strip_title_leaves_only_the_handwriting() -> None:
    assert strip_title("Fence permit to city: Due 1/17/30", "Fence permit to city") == "Due 1/17/30"
    assert strip_title("Pump room ATP review", "pump room ATP review") is None
    assert strip_title("Zo\u00eb's  pump (room): done", "Zoe's pump room") == "done"
    assert strip_title("Other words entirely", "Pump room") == "Other words entirely"
    assert strip_title("Pump", "Pump room") == "Pump"
    assert strip_title(None, "Pump room") is None and strip_title("", "x") is None


def test_transcription_file_names() -> None:
    assert is_notebook_transcription_name("20261204-tbr-standup.transcription.md")
    assert is_notebook_transcription_name("X Stand-Up.TRANSCRIPTION.md")
    assert not is_notebook_transcription_name("20261204-tbr-standup.annotated.pdf")
    assert not is_notebook_transcription_name("design-review.transcription.md")


def test_title_match_score_ignores_prefix_case_and_punctuation() -> None:
    assert split_project_prefix("ALPHA: Pump room ATP") == ("ALPHA", "Pump room ATP")
    assert normalise_title("ALPHA: Pump-Room  ATP!") == "pump room atp"
    assert title_match_score("ALPHA: Pump room ATP", "pump room atp") == 1.0
    assert title_match_score("Pump room ATP draft", "Pump room ATP") >= 0.6
    assert title_match_score("Glazing shop drawings", "Pump room ATP") < 0.6
    assert title_match_score(None, "x") == 0.0


def test_same_person_is_token_wise_and_exact() -> None:
    assert same_person("jo  sample", "Jo Sample")
    assert same_person("Bobby", "Bobby Fetting")
    assert same_person("Bobby Fetting", "bobby")
    assert not same_person("Jo Sample", "Jo Example")
    assert not same_person(None, "Jo Sample")
    # Never a prefix, a suffix or a substring.
    assert not same_person("Ann Sample", "Joann Sample")
    assert not same_person("Dan", "Jordan")
    assert not same_person("Jo", "John")
    assert not same_person("Jo Sample", "John Sample")
    assert not same_person("Isabella Sample", "Bella Sample")


def test_speaker_labels_match_whole_name_tokens_only() -> None:
    assert speaker_matches("Jo", "Jo Sample")
    assert speaker_matches("Sample", "Jo Sample")
    assert not speaker_matches("Jo", "John Sample")
    assert not speaker_matches("Ann", "Joann Sample")
    assert not speaker_matches("Speaker 2", "Jo Sample")


def test_names_and_titles_fold_accents_and_keep_any_script() -> None:
    assert same_person("José Núñez", "Jose Nunez")
    assert normalise_title("Café — Fußweg") == "cafe fussweg"
    assert normalise_title("Проверка насоса") == "проверка насоса"
    assert title_match_score("Проверка насоса", "проверка  насоса!") == 1.0


@pytest.mark.parametrize(
    ("handwritten", "printed"),
    [
        ("Unit 401 punch list", "Unit 402 punch list"),
        ("Fire alarm", "Fire sprinkler"),
        ("Pool permit", "Pool heater permit"),
        ("Call glazier", "Call plumber"),
        ("Pump room ATP", "Submittal"),
    ],
)
def test_titles_that_name_different_work_never_match(handwritten: str, printed: str) -> None:
    assert title_match_score(handwritten, printed) == 0.0
    assert best_title_match(handwritten, [("K-1", printed)], threshold=0.6) == (None, False)


def test_a_shortened_or_misspelt_title_still_matches() -> None:
    assert title_match_score("ALPHA: Fence permit to city", "Fence permit") >= 0.6
    assert title_match_score("Pump rom ATP", "Pump room ATP") >= 0.9
    assert title_match_score("Call the glazier", "call glazier") == 1.0


def test_the_best_title_match_must_clear_the_runner_up() -> None:
    candidates = [("K-1", "Fence permit"), ("K-2", "Crane date")]
    assert best_title_match("Fence permit to city", candidates, threshold=0.6) == ("K-1", False)
    twins = [("K-1", "Fence permit north"), ("K-2", "Fence permit south")]
    assert best_title_match("Fence permit", twins, threshold=0.6) == (None, True)
    assert best_title_match("Crane", [("K-2", "Tower crane date")], threshold=0.6) == (
        None,
        False,
    )


def test_a_notes_row_is_an_action_only_when_it_reads_as_one() -> None:
    assert looks_like_action("Call the glazier")
    assert looks_like_action("ALPHA: Send the RFI log")
    assert looks_like_action("TODO pricing for gate")
    assert not looks_like_action("Glazier was on site today")
    assert not looks_like_action("Owner happy with mockup")
    assert not looks_like_action(None)


def test_project_vocabulary_prefers_a_code_and_needs_one_answer() -> None:
    vocabulary = parse_project_map("North=ALPHA|north wing;South=BETA|south;")
    assert vocabulary.label_of("ALPHA: Pump room") == "North"
    assert vocabulary.label_of("Pump room for the south yard") == "South"
    assert vocabulary.label_of("north wing and south yard") is None
    assert vocabulary.label_of("nothing here") is None
    with pytest.raises(ValueError):
        parse_project_map("North")


# --- speaker spans ----------------------------------------------------------------------

TRANSCRIPT = (
    "[00:00:05] Avery Example: Morning all.\n"
    "[00:00:20] Jo: Pump room ATP is with the owner.\n"
    "continued line\n"
    "[00:01:10] Avery Example: Next.\n"
    "[00:01:30] Speaker 3: Not anyone.\n"
)


def test_member_spans_follow_named_speakers_only() -> None:
    spans = member_spans(TRANSCRIPT, "Jo Sample")
    assert len(spans) == 1
    start, end = spans[0]
    assert TRANSCRIPT[start:end].startswith("[00:00:20] Jo:")
    assert "continued line" in TRANSCRIPT[start:end] and "Next" not in TRANSCRIPT[start:end]
    assert member_spans(TRANSCRIPT, "Nobody Here") == []
    assert not speaker_matches("Speaker 3", "Jo Sample")
    assert overlaps(spans, start + 1, start + 2) and not overlaps(spans, 0, 5)


def test_member_spans_follow_person_headings() -> None:
    text = "# Standup\n### Jo Sample\n[00:10] A: x\n[00:20] B: y\n### Avery Example\n[00:30] C: z\n"
    (span,) = member_spans(text, "Jo Sample")
    assert "x" in text[span[0] : span[1]] and "z" not in text[span[0] : span[1]]


# --- the judges -------------------------------------------------------------------------

SEGMENTS = (
    Segment("S1", 20, 70, "[00:00:20] Jo: Pump room ATP is with the owner."),
    Segment("S2", 300, 360, "[00:05:00] Jo: other"),
)
ON = date(2030, 1, 10)


def test_a_mention_quoting_a_shown_range_is_believed() -> None:
    answer = read_item_judgement(
        {
            "mentioned": True,
            "status_hint": "pending_completion_review",
            "update_text": "12/31: ATP sent to the owner",
            "blocker": None,
            "quote_start_seconds": 20,
            "quote_end_seconds": 60,
            "confidence": "high",
        },
        SEGMENTS,
        ON,
    )
    assert answer is not None and answer.mentioned
    assert answer.status_hint is StatusHint.PENDING_COMPLETION_REVIEW
    assert answer.update_text == "01/10: ATP sent to the owner"
    assert answer.segment is SEGMENTS[0] and answer.confidence is Confidence.JUDGE_HIGH


@pytest.mark.parametrize(
    ("start", "end"),
    [(10, 30), (60, 80), (100, 120), (70, 20), (None, 30), ("20", 30), (True, 30)],
)
def test_a_quote_outside_every_shown_segment_is_dropped(start: object, end: object) -> None:
    answer = read_item_judgement(
        {"mentioned": True, "quote_start_seconds": start, "quote_end_seconds": end},
        SEGMENTS,
        ON,
    )
    assert answer is not None and not answer.mentioned and answer.range_rejected


def test_an_unknown_status_is_no_status_and_a_malformed_answer_is_none() -> None:
    answer = read_item_judgement(
        {
            "mentioned": True,
            "status_hint": "done!",
            "quote_start_seconds": 300,
            "quote_end_seconds": 300,
        },
        SEGMENTS,
        ON,
    )
    assert answer is not None and answer.status_hint is None
    assert answer.confidence is Confidence.JUDGE_MEDIUM
    assert read_item_judgement({"mentioned": "yes"}, SEGMENTS, ON) is None
    assert read_item_judgement({}, SEGMENTS, ON) is None
    not_mentioned = read_item_judgement({"mentioned": False}, SEGMENTS, ON)
    assert not_mentioned is not None and not not_mentioned.mentioned


def test_the_mail_answer() -> None:
    relevant = read_mail_judgement({"relevant": True, "gist": "x" * 500})
    assert relevant is not None and relevant.relevant and len(relevant.gist or "") <= 200
    assert read_mail_judgement({"relevant": False, "gist": "ignored"}) == read_mail_judgement(
        {"relevant": False}
    )
    assert read_mail_judgement({"relevant": "no"}) is None


def test_new_items_keep_only_shown_ranges() -> None:
    answer = read_new_items(
        {
            "items": [
                {"title": "Send the pump submittal", "start_seconds": 20, "end_seconds": 40},
                {"title": "Outside", "start_seconds": 1000, "end_seconds": 1001},
                "not an object",
                {"title": "", "start_seconds": 20, "end_seconds": 40},
            ]
        },
        SEGMENTS,
    )
    assert answer is not None
    kept, dropped = answer
    assert [mention.title for mention in kept] == ["Send the pump submittal"]
    assert dropped == 3
    assert read_new_items({"items": "x"}, SEGMENTS) is None


def test_the_prompt_carries_the_segments_but_bounded() -> None:
    item = JudgedItem("SYN-0001", "t" * 1000, "Jo Sample", "open", None, None)
    long = (Segment("S1", 0, 10, "y" * 5000),)
    prompt = item_judge_user_prompt(item, long)
    assert prompt.count("y") <= 1200 and prompt.count("t") <= 320


# --- drafts -----------------------------------------------------------------------------


def test_update_line_replaces_any_leading_date_and_bounds() -> None:
    assert update_line(ON, "12/04: did it") == "01/10: did it"
    assert update_line(ON, "12/4/2029 - did it") == "01/10: did it"
    line = update_line(ON, "z" * 1000)
    assert line is not None and len(line) <= 300 and line.startswith("01/10: ")
    assert update_line(ON, "   ") is None


def test_a_new_item_draft_is_a_whole_row_due_seven_days_after_the_meeting() -> None:
    row = draft_row(
        title="ALPHA: Pump room ATP",
        team_member="Avery Example",
        project="North",
        meeting_date=date(2030, 12, 28),
        source="synthetic | transcript 01:00\u201301:20",
    )
    assert NEW_ITEM_DUE_DAYS == 7
    assert row.as_dict() == {
        "title": "ALPHA: Pump room ATP",
        "team_member": "Avery Example",
        "project": "North",
        "status": "Open",
        "latest_update": None,
        "raised_date": "2030-12-28",
        "due_date": "2031-01-04",
        "source": "synthetic | transcript 01:00\u201301:20",
    }


def test_excerpt_is_one_bounded_line() -> None:
    assert excerpt("a\n b\tc") == "a b c"
    cut = excerpt("w" * 400)
    assert cut is not None and len(cut) == 300 and cut.endswith("…")
    assert excerpt("") is None


# --- paging -------------------------------------------------------------------------------


def _units(count: int, size: int) -> list[tuple[tuple[int, int, str], str, dict[str, object]]]:
    return [
        (
            (0, index, f"{index:012x}"),
            "items",
            {"item_key": f"K{index}", "draft_update": "u" * size},
        )
        for index in range(count)
    ]


def test_a_page_stays_inside_the_byte_budget_and_pages_cover_everything() -> None:
    units = _units(150, 1500)
    seen: list[object] = []
    after: tuple[int, int, str] | None = None
    pages = 0
    while True:
        sections, after = page_units(units, after=after, limit=200, reserved=600)
        size = len(json.dumps(sections, separators=(",", ":")).encode()) + 600
        assert size <= MAX_PACK_PAGE_BYTES
        seen.extend(entry["item_key"] for entry in sections["items"])
        pages += 1
        if after is None:
            break
    assert seen == [f"K{index}" for index in range(150)]
    assert pages > 1


def test_a_page_honours_the_unit_limit_and_always_moves() -> None:
    sections, after = page_units(_units(10, 10), after=None, limit=3)
    assert len(sections["items"]) == 3 and after == (0, 2, f"{2:012x}")
    huge = _units(2, MAX_PACK_PAGE_BYTES * 2)
    sections, after = page_units(huge, after=None, limit=10)
    assert len(sections["items"]) == 1 and after == (0, 0, f"{0:012x}")
    sections, after = page_units(_units(2, 1), after=(0, 0, f"{0:012x}"), limit=10)
    assert len(sections["items"]) == 1 and after is None


def test_a_unit_gone_between_pages_shifts_nothing() -> None:
    """Keyset paging: dropping a unit already shown (a decided signal) skips nothing."""
    units = _units(6, 10)
    first, after = page_units(units, after=None, limit=2)
    assert [e["item_key"] for e in first["items"]] == ["K0", "K1"]
    remaining = units[2:]  # K0 and K1 were decided and leave the pack
    second, _ = page_units(remaining, after=after, limit=2)
    assert [e["item_key"] for e in second["items"]] == ["K2", "K3"]


# --- the replay harness -------------------------------------------------------------------

_CSV_HEADER = (
    "ItemKey,Title,Team Member,Project,Status,Due Date,Latest Update,"
    "Blocker / Help Needed,Raised Date,Closed Date,Completion Requested By,"
    "Completion Requested On,Completion Approved By,Source,Modified\r\n"
)
_BEFORE = (
    _CSV_HEADER
    + "K-1,Alpha,Jo Sample,North,Open,,,,,,,,,,\r\n"
    + "K-2,Beta,Jo Sample,North,Open,,,,,,,,,,\r\n"
    + "K-3,Gamma,Jo Sample,North,Open,,,,,,,,,,\r\n"
    + "K-4,Delta,Jo Sample,North,Open,,,,,,,,,,\r\n"
    + "K-9,Old,Jo Sample,North,Closed,,,,,,,,,,\r\n"
).encode()
_AFTER = (
    _CSV_HEADER
    + "K-1,Alpha,Jo Sample,North,Closed,,12/04: done,,,,,,,,\r\n"
    + "K-2,Beta,Jo Sample,North,Open,,12/04: moved,,,,,,,,\r\n"
    + "K-3,Gamma,Jo Sample,North,Open,,,,,,,,,,\r\n"
    + "K-4,Delta,Jo Sample,North,Blocked,,,,,,,,,,\r\n"
    + "K-5,New,Jo Sample,North,Open,,,,,,,,,,\r\n"
).encode()
_SIGNALS = [
    {"item_key": "K-1", "signal_kind": "item_update", "suggested_status": "closed"},
    {"item_key": "K-2", "signal_kind": "item_update", "suggested_status": "closed"},
    {"item_key": "K-3", "signal_kind": "unaddressed"},
    {"item_key": "K-4", "signal_kind": "unaddressed"},
    {"item_key": None, "signal_kind": "new_item"},
]


def _replay() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "standup_signal_replay.py"
    spec = importlib.util.spec_from_file_location("standup_signal_replay", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("standup_signal_replay", module)
    spec.loader.exec_module(module)
    return module


def test_the_replay_harness_scores_a_run_in_counts_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    replay = _replay()
    document = replay.report(_BEFORE, _AFTER, _SIGNALS)
    assert document == {
        "live_items": 4,
        "changed_items": 3,
        "changed_with_signal": 2,
        "changed_with_matching_status": 1,
        "item_update_signals": 2,
        "status_hints": 2,
        "status_hint_precision": 0.5,
        "unaddressed_signals": 2,
        "unaddressed_false_rate": 0.5,
        "new_items_drafted": 1,
        "items_added": 1,
    }
    before, after, signals = tmp_path / "a.csv", tmp_path / "b.csv", tmp_path / "s.json"
    before.write_bytes(_BEFORE)
    after.write_bytes(_AFTER)
    signals.write_text(json.dumps({"signals": _SIGNALS}), encoding="utf-8")
    assert replay.main([str(before), str(after), str(signals)]) == 0
    out = capsys.readouterr().out
    assert "K-1" not in out and "Alpha" not in out and "12/04" not in out
    signals.write_text("{}", encoding="utf-8")
    assert replay.main([str(before), str(after), str(signals)]) == 2
    assert replay.main([str(tmp_path / "missing.csv"), str(after), str(signals)]) == 2
