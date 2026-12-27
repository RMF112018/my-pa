"""EIX-1: the pure half of document enrichment, the planner, the checks and the merge.

FAST, synthetic passages only. The planner reads every passage once, splits a
long one, orders the notes calls across sections and records coverage; every
model value is refused with a closed reason unless the shown passages print it;
merged facts keep every span and never reconcile differing values.
"""

from __future__ import annotations

from datetime import date
from typing import Final

import pytest

from my_pa.domain.project_documents.classification import Evidence, Passage
from my_pa.domain.project_documents.enrichment import (
    EnrichmentKey,
    Fact,
    FactKind,
    Modality,
    Polarity,
    Tier,
    Unit,
    coverage_of,
    digest_groups,
    fact_id,
    merge_facts,
    outline_of,
    plan_document,
    section_of,
    units_chars,
)
from my_pa.domain.project_documents.enrichment_model import (
    MAX_FACTS,
    ModelOutputError,
    Shown,
    notes_prompt,
    parse_digest,
    parse_notes,
    parse_summary,
    shown_pieces,
    shown_units,
    summary_prompt,
)

MODEL: Final = "synthetic-judge:1b"
KEY: Final[EnrichmentKey] = (
    "prj_enrichunit0001",
    "a" * 64,
    "pdf",
    "pdi-pdf-v1",
    "pdi-enrich",
    "pdi-enrich-v1",
)
BID: Final = (
    "BID FORM\nContract sum: $1,500,000 for the base scope.\n"
    "Completion within 120 calendar days. Bid due 2026-03-04 (March 4, 2026).\n"
    "Retainage 10% unless waived."
)


def _pages(count: int, size: int = 100) -> list[Passage]:
    return [
        Passage(n, f"page {n}", f"Page {n} text " + "x" * (size - len(f"Page {n} text ")))
        for n in range(1, count + 1)
    ]


# --- the planner ---------------------------------------------------------------------


def test_a_short_document_is_one_whole_call_and_a_long_one_hierarchical() -> None:
    whole = plan_document(_pages(3), chunk_chars=1000)
    assert whole.tier is Tier.WHOLE and len(whole.chunks) == 1
    long = plan_document(_pages(30), chunk_chars=1000)
    # Eight 100-character pages and their `[P<n>] (page <n>)` lines fit 1,000; nine do not.
    assert long.tier is Tier.HIERARCHICAL and len(long.chunks) == 4
    assert all(len(notes_prompt(shown_pieces(c.pieces))) <= 1000 for c in long.chunks)


def _archive(count: int) -> list[Passage]:
    """Many short passages under long archive-member locators (the review's probe)."""
    member = "Synthetic/very/long/member/path/for/an/archive/" + "d" * 180
    return [
        Passage(n, f"{member}/file-{n}.txt#page 1", f"a short passage of text {n}")
        for n in range(1, count + 1)
    ]


@pytest.mark.parametrize("chunk_chars", [4000, 16_000])
def test_no_planned_prompt_is_longer_than_chunk_chars(chunk_chars: int) -> None:
    for passages in (_archive(700), _pages(300, size=10), _pages(5, size=9000)):
        plan = plan_document(passages, chunk_chars)
        for chunk in plan.chunks:
            assert len(notes_prompt(shown_pieces(chunk.pieces))) <= chunk_chars
        if plan.tier is Tier.WHOLE:
            (only,) = plan.chunks
            shown = shown_pieces(only.pieces)
            prompt = summary_prompt(Tier.WHOLE, outline_of(passages), shown)
            assert len(prompt) <= chunk_chars
    # The block lines are most of such a prompt: counting text alone would overrun.
    plan = plan_document(_archive(700), 16_000)
    assert sum(chunk.chars for chunk in plan.chunks) < len(plan.chunks) * 16_000 // 5


def test_a_document_whose_outline_does_not_fit_with_it_is_hierarchical() -> None:
    passages = [Passage(n, f"page {n}", f"SECTION 0{n} 00 00\n" + "y" * 300) for n in range(1, 4)]
    one = plan_document(passages, 4000)
    assert one.tier is Tier.WHOLE
    shown = shown_pieces(one.chunks[0].pieces)
    exact = len(summary_prompt(Tier.WHOLE, outline_of(passages), shown))
    assert plan_document(passages, exact).tier is Tier.WHOLE
    tight = plan_document(passages, exact - 1)
    assert tight.tier is Tier.HIERARCHICAL and len(tight.chunks) == 1


def test_every_passage_is_read_once_in_order_and_empty_ones_are_skipped() -> None:
    passages = [*_pages(25, size=170), Passage(26, "page 26", "   \n ")]
    plan = plan_document(passages, chunk_chars=500)
    seen = [piece.ordinal for chunk in plan.chunks for piece in chunk.pieces]
    assert seen == list(range(1, 26))
    rebuilt = "".join(piece.text for chunk in plan.chunks for piece in chunk.pieces)
    assert rebuilt == "".join(p.text for p in passages[:25])
    assert sorted(plan.order) == list(range(len(plan.chunks)))
    assert plan.passages_total == 25


def test_a_long_passage_is_split_and_labelled_by_part() -> None:
    text = ("word " * 600).strip()  # about 3,000 characters
    plan = plan_document([Passage(7, "page 7", text)], chunk_chars=1000)
    pieces = [piece for chunk in plan.chunks for piece in chunk.pieces]
    assert [piece.label for piece in pieces] == ["P7.1", "P7.2", "P7.3", "P7.4"][: len(pieces)]
    assert len(pieces) >= 3
    assert "".join(piece.text for piece in pieces) == text
    assert all(len(piece.text) <= 1000 for piece in pieces)
    assert [text[p.start : p.end] for p in pieces] == [p.text for p in pieces]


def test_notes_run_across_sections_first_last_then_inward() -> None:
    # Forty pages, ten per section, one page per chunk.
    plan = plan_document(_pages(40), chunk_chars=100)
    sections = [plan.chunks[index].section for index in plan.order[:4]]
    assert sections == ["pages 1-10", "pages 31-40", "pages 11-20", "pages 21-30"]
    # Each section's own chunks stay in document order.
    first = [i for i in plan.order if plan.chunks[i].section == "pages 31-40"]
    assert first == sorted(first)


@pytest.mark.parametrize(
    ("locator", "ordinal", "section"),
    [
        ("page 12", 12, "pages 11-20"),
        ("image page 3", 3, "pages 1-10"),
        ("slide 4 notes", 9, "slides 1-10"),
        ("'Bid Tab'!A1:K40", 2, "sheet 'Bid Tab'"),
        ("table 2 rows 1-40", 5, "table 2"),
        ("attachment:2:spec.pdf#page 3", 40, "attachment:2:spec.pdf#pages 1-10"),
        ("body", 1, "body"),
        ("paragraphs 41-60", 45, "passages window 3"),
    ],
)
def test_sections_come_from_the_locator_or_a_window(
    locator: str, ordinal: int, section: str
) -> None:
    assert section_of(locator, ordinal) == section


def test_every_part_read_without_the_synthesis_is_never_called_complete() -> None:
    plan = plan_document(_pages(9), chunk_chars=300)
    assert plan.tier is Tier.HIERARCHICAL
    read = coverage_of(plan, range(len(plan.chunks)), synthesized=False)
    assert read.chars_read == read.chars_total and not read.complete
    assert read.scope == f"Based on 99% of the document; 0 of {len(plan.chunks)} parts not yet read"


def test_coverage_counts_what_was_read_and_a_gap_stays_visible() -> None:
    text = ("word " * 300).strip()  # one passage split in two parts
    passages = [Passage(1, "page 1", text), *_pages(9)[1:]]
    plan = plan_document(passages, chunk_chars=1000)
    assert plan.tier is Tier.HIERARCHICAL
    first = plan.chunks[0]
    assert first.pieces[0].label == "P1.1"
    partial = coverage_of(plan, [0], synthesized=False)
    assert partial.chunks_done == 1 and partial.chars_read == first.chars
    # P1's second part is in chunk 1: P1 is not read until both are.
    split_whole = all(p.ordinal == 1 for p in first.pieces)
    assert partial.passages_read == (0 if split_whole else partial.passages_read)
    assert not partial.complete
    assert partial.scope.startswith("Based on ") and "parts not yet read" in partial.scope
    assert f"{partial.unread_chunks} of {len(plan.chunks)} parts" in partial.scope
    done = coverage_of(plan, range(len(plan.chunks)), synthesized=True)
    assert done.complete and done.chars_read == done.chars_total == plan.chars_total
    assert done.passages_read == 9 and done.sections_read == done.sections_total
    assert done.scope == "Based on 100% of 9 passages"
    # Every chunk read but the synthesis not over all of them: not complete.
    assert not coverage_of(plan, range(len(plan.chunks)), synthesized=False).complete


def test_an_incomplete_scope_never_rounds_up_to_everything() -> None:
    plan = plan_document(_pages(200, size=100), chunk_chars=140)
    assert len(plan.chunks) == 200
    almost = coverage_of(plan, range(199), synthesized=False)
    assert almost.scope == "Based on 99% of the document; 1 of 200 parts not yet read"


def test_an_unreadable_part_is_a_visible_gap_and_never_complete() -> None:
    plan = plan_document(_pages(30), chunk_chars=1000)
    total = len(plan.chunks)
    gap = coverage_of(plan, range(1, total), synthesized=True, failed=[0])
    assert not gap.complete and gap.chunks_failed == 1 and gap.unread_chunks == 0
    assert gap.chunks_done == total - 1 and gap.chars_read < gap.chars_total
    assert gap.scope.endswith(f"; 1 of {total} parts could not be read")
    both = coverage_of(plan, range(2, total), synthesized=True, failed=[0])
    assert both.scope.endswith(
        f"; 1 of {total} parts not yet read; 1 of {total} parts could not be read"
    )
    # A part both read and once failed is read.
    assert coverage_of(plan, range(total), synthesized=True, failed=[0]).complete


def test_the_plan_marker_changes_with_the_chunking() -> None:
    passages = _pages(30)
    assert plan_document(passages, 1000).marker == plan_document(passages, 1000).marker
    assert plan_document(passages, 1000).marker != plan_document(passages, 500).marker


def test_digests_fold_notes_until_they_fit() -> None:
    units = [Unit(f"C{n}", 1, n - 1, n, n, "n" * 300) for n in range(1, 21)]
    assert units_chars(units) > 2000
    groups = digest_groups(units, 2000)
    assert all(units_chars(group) <= 2000 for group in groups)
    assert [u.label for group in groups for u in group] == [u.label for u in units]


def test_the_outline_is_deterministic_and_bounded() -> None:
    passages = [Passage(n, f"page {n}", f"SECTION 0{n} 00 00\nBody text.") for n in range(1, 4)]
    outline = outline_of(passages)
    assert outline and all(isinstance(line, str) for line in outline)
    assert sum(len(line) + 1 for line in outline) <= 4000


# --- the checks -----------------------------------------------------------------------


def _shown(text: str = BID, *, locator: str = "page 1") -> tuple[Shown, ...]:
    plan = plan_document([Passage(1, locator, text)], chunk_chars=16_000)
    return shown_pieces(plan.chunks[0].pieces)


def _fact(**override: object) -> dict[str, object]:
    fact: dict[str, object] = {
        "kind": "amount",
        "subject": "Contract sum",
        "value": "$1,500,000",
        "unit": "USD",
        "date": None,
        "condition": None,
        "modality": "stated",
        "polarity": "affirmed",
        "quote": "Contract sum: $1,500,000",
        "evidence": ["P1"],
    }
    fact.update(override)
    return fact


def _notes(*facts: dict[str, object], text: str = "A bid form [P1].") -> dict[str, object]:
    return {"notes": {"text": text, "evidence": ["P1"]}, "facts": list(facts)}


def test_a_grounded_fact_is_kept_with_its_exact_span() -> None:
    parsed = parse_notes(_notes(_fact()), _shown(), model=MODEL)
    assert parsed.dropped == {} and parsed.text == "A bid form [P1]."
    (fact,) = parsed.facts
    (ref,) = fact.evidence
    assert ref.passage == 1 and ref.locator == "page 1"
    assert ref.start is not None and ref.end is not None
    assert BID[ref.start : ref.end] == ref.quote == "Contract sum: $1,500,000"
    assert (fact.model, fact.prompt_version) == (MODEL, "pdi-enrich-prompt-v2")


def test_a_split_passage_span_is_an_offset_in_the_whole_passage() -> None:
    text = "lead " * 400 + "Retainage 10% unless waived."
    plan = plan_document([Passage(3, "page 3", text)], chunk_chars=1000)
    last = plan.chunks[-1]
    shown = shown_pieces(last.pieces)
    label = shown[-1].label
    fact = _fact(
        kind="percentage",
        subject="Retainage",
        value="10%",
        unit=None,
        # EIX-1b C3: the qualifier of the quote's sentence travels with the fact.
        condition="unless waived",
        quote="Retainage 10%",
        evidence=[label],
    )
    output = {"notes": {"text": "Retainage.", "evidence": [label]}, "facts": [fact]}
    parsed = parse_notes(output, shown, model=MODEL)
    (ref,) = parsed.facts[0].evidence
    assert ref.start is not None and ref.end is not None
    assert text[ref.start : ref.end] == "Retainage 10%"


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"evidence": ["P9"]}, "unshown_ref"),
        ({"evidence": []}, "unevidenced"),
        ({"quote": "Contract sum: $2,000,000"}, "quote_not_found"),
        ({"value": "1", "quote": "Completion within 120 calendar days"}, "value_not_in_quote"),
        ({"value": "500", "unit": None}, "value_not_in_quote"),
        ({"subject": "Liquidated damages"}, "subject_unsupported"),
        ({"value": "Approved"}, "assertion_refused"),
        ({"subject": "Approved contract sum"}, "assertion_refused"),
        ({"subject": "s" * 121}, "value_bounds"),
        ({"value": "9" * 201}, "value_bounds"),
        ({"condition": "c" * 161}, "value_bounds"),
        ({"kind": "price"}, "not_in_vocabulary"),
        ({"modality": "binding"}, "not_in_vocabulary"),
        ({"polarity": "maybe"}, "not_in_vocabulary"),
    ],
)
def test_each_check_drops_the_fact_with_its_code(override: dict[str, object], code: str) -> None:
    parsed = parse_notes(_notes(_fact(**override)), _shown(), model=MODEL)
    assert parsed.facts == ()
    assert parsed.dropped == {code: 1}


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"date": "2026-02-30"}, "date_invalid"),
        ({"date": "03/04/2026"}, "date_invalid"),
        ({"date": "20260304"}, "date_invalid"),
        (
            {
                "subject": "Bid due",
                "unit": None,
                "value": "2026-03-04",
                "date": "2026-03-05",
                "quote": "Bid due 2026-03-04",
            },
            "date_not_in_quote",
        ),
    ],
)
def test_an_unsupported_date_is_cleared_and_the_fact_kept(
    override: dict[str, object], code: str
) -> None:
    parsed = parse_notes(_notes(_fact(**override)), _shown(), model=MODEL)
    assert parsed.dropped == {code: 1}
    (fact,) = parsed.facts
    assert fact.date is None


DATES: Final = (
    "Due 5/2026. Section 26 05 05. Issued 01/02/2026. Signed 25/12/2026. "
    "Start 07/07/2026. Bond 2026/08/09. Notice May 15th, 2026. Meeting 6 June 2026. "
    "Award 05-Sep-26. Close 3.4.2026."
)


@pytest.mark.parametrize(
    ("stamp", "kept"),
    [
        ("2026-05-05", False),  # "5/2026" has no day; "26 05 05" is a section number
        ("2026-01-02", False),  # "01/02/2026" reads as January 2 or February 1
        ("2026-02-01", False),
        ("2026-12-25", True),  # "25/12/2026" reads only day first
        ("2026-07-07", True),  # both readings are the same date
        ("2026-08-09", True),
        ("2026-05-15", True),
        ("2026-06-06", True),
        ("2026-09-05", True),
        ("2026-04-03", False),  # "3.4.2026" is ambiguous too
        ("2026-12-26", False),
    ],
)
def test_a_date_is_kept_only_when_the_quote_prints_it_as_one_date(stamp: str, kept: bool) -> None:
    fact = _fact(kind="date", subject="Due", value="2026", unit=None, date=stamp, quote=DATES)
    parsed = parse_notes(_notes(fact), _shown(DATES), model=MODEL)
    (found,) = parsed.facts
    assert (found.date is not None) is kept
    assert parsed.dropped == ({} if kept else {"date_not_in_quote": 1})


@pytest.mark.parametrize(
    ("quote", "stamp"),
    [
        ("Notice May 5th, 2026", "2026-05-05"),
        ("Notice 5 May 2026", "2026-05-05"),
        ("Notice 5th of May, 2026", "2026-05-05"),
        ("Notice Sept. 30, 2026", "2026-09-30"),
        ("Notice 12/25/26", "2026-12-25"),
        ("Notice 2026-05-05", "2026-05-05"),
    ],
)
def test_the_supported_date_forms(quote: str, stamp: str) -> None:
    fact = _fact(kind="date", subject="Notice", value="2026", unit=None, date=stamp, quote=quote)
    fact["value"] = quote.split()[-1].strip(",")
    parsed = parse_notes(_notes(fact), _shown(quote), model=MODEL)
    assert parsed.dropped == {} and parsed.facts[0].date == date.fromisoformat(stamp)


@pytest.mark.parametrize("char", ["\x00", "\ud800"])
def test_text_postgresql_cannot_store_is_refused_and_counted(char: str) -> None:
    notes = parse_notes(_notes(text=f"A bid{char} form."), _shown(), model=MODEL)
    assert notes.text is None and notes.dropped == {"unstorable_text": 1}
    for field in ("subject", "value", "condition", "quote", "unit", "date"):
        parsed = parse_notes(_notes(_fact(**{field: f"Contract{char}"})), _shown(), model=MODEL)
        assert parsed.facts == () and parsed.dropped == {"unstorable_text": 1}, field
    output = {
        "summary": {"text": "A bid form.", "evidence": ["P1"]},
        "topics": [f"bid{char}", "scope"],
        "facts": [],
    }
    summary = parse_summary(output, _shown(), Tier.WHOLE, model=MODEL)
    assert summary.topics == ("scope",) and summary.dropped == {"unstorable_text": 1}
    bad = dict(output, summary={"text": f"x{char}", "evidence": ["P1"]})
    assert parse_summary(bad, _shown(), Tier.WHOLE, model=MODEL).text is None


def test_a_quote_under_the_wrong_label_is_kept_with_the_passage_that_prints_it() -> None:
    plan = plan_document(
        [Passage(1, "page 1", "Cover sheet."), Passage(2, "page 2", BID)], chunk_chars=16_000
    )
    shown = shown_pieces(plan.chunks[0].pieces)
    parsed = parse_notes(_notes(_fact(evidence=["P1"])), shown, model=MODEL)
    (fact,) = parsed.facts
    (ref,) = fact.evidence
    assert ref.passage == 2 and ref.quote == "Contract sum: $1,500,000"
    assert BID[ref.start : ref.end] == ref.quote


def test_a_quote_two_other_passages_print_is_ambiguous_and_dropped() -> None:
    plan = plan_document(
        [
            Passage(1, "page 1", "Cover sheet."),
            Passage(2, "page 2", BID),
            Passage(3, "page 3", BID),
        ],
        chunk_chars=16_000,
    )
    shown = shown_pieces(plan.chunks[0].pieces)
    parsed = parse_notes(_notes(_fact(evidence=["P1"])), shown, model=MODEL)
    assert parsed.facts == () and parsed.dropped == {"quote_not_found": 1}


def test_a_table_header_supports_the_unit_and_subject_outside_the_quoted_cell() -> None:
    table = "Item | Unit price (USD)\nConcrete footing | 1,250"
    fact = _fact(subject="Concrete footing unit price", value="1,250", unit="USD", quote="1,250")
    # EIX-1b B1: the header is the table's (a word-processor table's row 1).
    parsed = parse_notes(_notes(fact), _shown(table, locator="table 1 rows 1-2"), model=MODEL)
    assert parsed.dropped == {}
    (kept,) = parsed.facts
    assert kept.evidence[0].quote == "1,250"


def test_a_row_name_outside_the_quote_and_heading_never_supports_the_subject() -> None:
    # EIX-1b B2 reverses EIX-1's relaxation (R02 SUBJ_WRONG_REFERENT): a name on
    # another line of the passage is another row's.
    table = "SCHEDULE OF VALUES\nLine 4: Concrete footings\nScheduled value 48,000"
    fact = _fact(subject="Concrete footings", value="48,000", unit=None, quote="value 48,000")
    parsed = parse_notes(_notes(fact), _shown(table), model=MODEL)
    assert parsed.dropped == {"subject_unsupported": 1} and parsed.facts == ()


def test_a_unit_the_passage_never_prints_is_cleared_and_the_fact_kept() -> None:
    parsed = parse_notes(_notes(_fact(unit="EUR")), _shown(), model=MODEL)
    assert parsed.dropped == {"unit_not_in_quote": 1}
    (fact,) = parsed.facts
    assert fact.unit is None and fact.value == "$1,500,000"


def test_a_value_is_whole_tokens_never_part_of_a_number() -> None:
    shown = _shown("Quantity: 12 units; duration 1.5 hours.")
    for quote in ("Quantity: 12 units", "duration 1.5 hours"):
        fact = _fact(kind="quantity", subject="Quantity", value="1", unit=None, quote=quote)
        parsed = parse_notes(_notes(fact), shown, model=MODEL)
        assert parsed.dropped == {"value_not_in_quote": 1}
    fact = _fact(
        kind="quantity", subject="Quantity", value="12", unit="units", quote="Quantity: 12 units"
    )
    assert len(parse_notes(_notes(fact), shown, model=MODEL).facts) == 1


@pytest.mark.parametrize("value", ["1500000", "1,500,000", "$1,500,000", "$ 1,500,000"])
def test_numbers_compare_without_separators_or_currency(value: str) -> None:
    parsed = parse_notes(_notes(_fact(value=value)), _shown(), model=MODEL)
    assert len(parsed.facts) == 1 and parsed.dropped == {}


def test_a_date_needs_each_of_its_parts_in_the_quote() -> None:
    kept = parse_notes(
        _notes(
            _fact(
                kind="date",
                subject="Bid due",
                value="March 4, 2026",
                unit=None,
                date="2026-03-04",
                quote="(March 4, 2026)",
            )
        ),
        _shown(),
        model=MODEL,
    )
    assert kept.facts[0].date == date(2026, 3, 4)
    iso = parse_notes(
        _notes(
            _fact(
                kind="date",
                subject="Bid due",
                value="2026-03-04",
                unit=None,
                date="2026-03-04",
                quote="Bid due 2026-03-04",
            )
        ),
        _shown(),
        model=MODEL,
    )
    assert len(iso.facts) == 1


def test_a_subject_may_be_supported_by_the_passage_heading() -> None:
    parsed = parse_notes(
        _notes(_fact(subject="Bid form", value="$1,500,000", quote="$1,500,000")),
        _shown(),
        model=MODEL,
    )
    assert len(parsed.facts) == 1


def test_a_currency_unit_matches_its_symbol() -> None:
    parsed = parse_notes(_notes(_fact(unit="USD")), _shown(), model=MODEL)
    assert len(parsed.facts) == 1


def test_notes_that_assert_a_decision_or_run_long_are_refused() -> None:
    asserted = parse_notes(_notes(text="The bid was approved [P1]."), _shown(), model=MODEL)
    assert asserted.text is None and asserted.dropped == {"assertion_refused": 1}
    long = parse_notes(_notes(text="n" * 801), _shown(), model=MODEL)
    assert long.text is None and long.dropped == {"notes_bounds": 1}
    unshown = parse_notes(
        {"notes": {"text": "Notes.", "evidence": ["P2"]}, "facts": []}, _shown(), model=MODEL
    )
    assert unshown.text is None and unshown.dropped == {"unshown_ref": 1}


@pytest.mark.parametrize(
    "output",
    [
        {"notes": {"text": "x", "evidence": ["P1"]}},
        {"notes": {"text": "x", "evidence": ["P1"]}, "facts": [], "extra": 1},
        {"notes": {"text": True, "evidence": ["P1"]}, "facts": []},
        {"notes": {"text": "x", "evidence": "P1"}, "facts": []},
        {"notes": {"text": "x", "evidence": [1]}, "facts": []},
        {"notes": {"text": "x", "evidence": ["P1"]}, "facts": {}},
        {"notes": {"text": "x", "evidence": ["P1"]}, "facts": None},
    ],
    ids=[
        "missing_facts",
        "extra_key",
        "bool_text",
        "string_evidence",
        "number_label",
        "facts_object",
        "facts_null",
    ],
)
def test_an_answer_outside_the_schema_is_refused_whole(output: dict[str, object]) -> None:
    with pytest.raises(ModelOutputError):
        parse_notes(output, _shown(), model=MODEL)


@pytest.mark.parametrize(
    "bad",
    [
        _fact(value=True),
        _fact(unit=5),
        _fact(evidence=[False]),
        _fact(evidence="P1"),
        {"kind": "amount"},
        {**_fact(), "extra": "x"},
        "a fact",
        None,
    ],
    ids=[
        "bool_value",
        "number_unit",
        "bool_label",
        "string_evidence",
        "partial",
        "extra_key",
        "string",
        "null",
    ],
)
def test_one_malformed_fact_is_dropped_alone(bad: object) -> None:
    output = {"notes": {"text": "A bid form.", "evidence": ["P1"]}, "facts": [_fact(), bad]}
    parsed = parse_notes(output, _shown(), model=MODEL)
    assert parsed.text == "A bid form." and len(parsed.facts) == 1
    assert parsed.dropped == {"fact_malformed": 1}
    whole = {
        "summary": {"text": "A bid form.", "evidence": ["P1"]},
        "topics": [],
        "facts": [bad, _fact()],
    }
    summary = parse_summary(whole, _shown(), Tier.WHOLE, model=MODEL)
    assert len(summary.facts) == 1 and summary.dropped == {"fact_malformed": 1}


def test_facts_past_the_bound_are_dropped_and_counted() -> None:
    retainage = _fact(
        kind="percentage", subject="Retainage", value="10%", unit=None, condition="unless waived"
    )
    retainage["quote"] = "Retainage 10%"
    facts = [retainage, *[_fact()] * (MAX_FACTS + 1)]
    parsed = parse_notes(_notes(*facts), _shown(), model=MODEL)
    assert parsed.text == "A bid form [P1]."
    assert parsed.dropped == {"facts_over_limit": 2}
    assert len(parsed.facts) == MAX_FACTS and parsed.facts[0].subject == "Retainage"


def test_a_whole_summary_keeps_cited_text_topics_and_facts() -> None:
    output = {
        "summary": {"text": "A synthetic bid form [P1].", "evidence": ["P1"]},
        "topics": ["bid form", "Bid Form", "", "approved scope", "t" * 81],
        "facts": [_fact()],
    }
    parsed = parse_summary(output, _shown(), Tier.WHOLE, model=MODEL)
    assert parsed.text == "A synthetic bid form [P1]." and parsed.evidence == ("P1",)
    assert parsed.topics == ("bid form",)
    assert parsed.dropped == {"assertion_refused": 1, "topic_bounds": 2}
    assert len(parsed.facts) == 1
    too_long = dict(output, summary={"text": "s" * 1501, "evidence": ["P1"]})
    assert parse_summary(too_long, _shown(), Tier.WHOLE, model=MODEL).text is None


def test_a_notes_summary_has_no_facts_and_cites_parts() -> None:
    units = [Unit("C1", 1, 0, 1, 4, "Bid form notes."), Unit("C2", 1, 1, 5, 9, "Scope notes.")]
    shown = shown_units(units)
    with pytest.raises(ModelOutputError):
        parse_summary(
            {"summary": {"text": "x", "evidence": ["C1"]}, "topics": [], "facts": []},
            shown,
            Tier.HIERARCHICAL,
            model=MODEL,
        )
    parsed = parse_summary(
        {"summary": {"text": "A bid and its scope.", "evidence": ["C1", "C2"]}, "topics": []},
        shown,
        Tier.HIERARCHICAL,
        model=MODEL,
    )
    assert parsed.evidence == ("C1", "C2")


def test_a_fact_may_never_quote_a_note() -> None:
    units = [Unit("C1", 1, 0, 1, 1, "Contract sum: $1,500,000")]
    parsed = parse_notes(_notes(_fact(evidence=["C1"])), shown_units(units), model=MODEL)
    # The notes cite P1 (unshown here) and the fact cites a note: both refused.
    assert parsed.facts == () and parsed.dropped == {"unshown_ref": 2}


def test_a_digest_cites_the_notes_it_folds() -> None:
    units = [Unit("C1", 1, 0, 1, 4, "Bid."), Unit("C2", 1, 1, 5, 9, "Scope.")]
    parsed = parse_digest(
        {"notes": {"text": "Bid and scope.", "evidence": ["C1", "C2"]}},
        shown_units(units),
        model=MODEL,
    )
    assert parsed.text == "Bid and scope." and parsed.evidence == ("C1", "C2")
    with pytest.raises(ModelOutputError):
        parse_digest(
            {"notes": {"text": "x", "evidence": []}, "facts": []}, shown_units(units), model=MODEL
        )


# --- the merge ------------------------------------------------------------------------


def _merged(value: str, start: int, *, condition: str | None = None) -> Fact:
    return Fact(
        kind=FactKind.AMOUNT,
        subject="Contract sum",
        value=value,
        unit="USD",
        date=None,
        condition=condition,
        modality=Modality.STATED,
        polarity=Polarity.AFFIRMED,
        evidence=(Evidence(passage=start, locator=f"page {start}", start=0, end=5, quote="q"),),
        model=MODEL,
        prompt_version="pdi-enrich-prompt-v1",
    )


def test_the_same_fact_twice_is_one_fact_with_every_span() -> None:
    merged = merge_facts(KEY, [_merged("$1,500,000", 1), _merged("$1,500,000 ", 7)])
    (only,) = merged
    assert [ref.passage for ref in only.fact.evidence] == [1, 7]
    assert only.conflict_group is None
    assert only.fact_id == fact_id(KEY, _merged("$1,500,000", 3))


def test_differing_values_are_both_kept_and_share_a_conflict_group() -> None:
    merged = merge_facts(
        KEY,
        [
            _merged("$1,500,000", 1),
            _merged("$1,650,000", 9),
            _merged("$1,700,000", 4, condition="if the alternate is accepted"),
        ],
    )
    by_value = {item.fact.value: item for item in merged}
    assert set(by_value) == {"$1,500,000", "$1,650,000", "$1,700,000"}
    group = by_value["$1,500,000"].conflict_group
    assert group is not None and by_value["$1,650,000"].conflict_group == group
    assert by_value["$1,700,000"].conflict_group is None


def test_several_parties_of_one_subject_are_no_conflict() -> None:
    def party(value: str, kind: FactKind) -> Fact:
        return Fact(
            kind=kind,
            subject="Bidder",
            value=value,
            unit=None,
            date=None,
            condition=None,
            modality=Modality.STATED,
            polarity=Polarity.AFFIRMED,
            evidence=(Evidence(passage=1, locator="page 1", start=0, end=5, quote="q"),),
            model=MODEL,
            prompt_version="pdi-enrich-prompt-v1",
        )

    for kind in (FactKind.PARTY, FactKind.PLACE, FactKind.REQUIREMENT, FactKind.OTHER):
        merged = merge_facts(KEY, [party("Acme Builders", kind), party("Beta Civil", kind)])
        assert len(merged) == 2 and all(item.conflict_group is None for item in merged), kind
    for kind in (FactKind.IDENTIFIER, FactKind.DATE, FactKind.QUANTITY):
        merged = merge_facts(KEY, [party("A-1", kind), party("A-2", kind)])
        assert merged[0].conflict_group is not None, kind
        assert merged[0].conflict_group == merged[1].conflict_group


def test_a_fact_round_trips_through_its_json() -> None:
    fact = _merged("$1,500,000", 2)
    assert Fact.from_json(fact.to_json()) == fact
