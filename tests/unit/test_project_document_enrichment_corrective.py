"""EIX-1b: the enrichment corrective's checks, prompts, inventory and families.

FAST, synthetic passages only (never project content). Each rule has its R02
negative control (the defect the second pilot review coded) and a kept control
(the earlier correct behaviour the rule must not break):

- A instantiation: placeholders and masked values (`not_instantiated`); option
  groups with none, several or unreadable marks (`option_unselected`);
- B binding: the subject in the quote's row or the table header (a label on
  another row never supports it), the header shown with every table part, a
  compound basis (`unit_basis`), a schedule row's task identity
  (`subject_unanchored`);
- C force, time and qualifiers: a requirement without a normative cue
  (`requirement_unsupported`, `modality_downgraded`), a modal inside an example,
  a qualifier the fact drops (`condition_lost`), tense, a negation before the
  value (`polarity_mismatch`) and the bounds that are not negations;
- D the prompts (document type first, quality mark, part inventory, strict retry);
- E OCR identifiers and amounts withheld (`ocr_unverified`);
- the family mapping the serving gates use.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import pytest

from my_pa.domain.project_documents.classification import Passage
from my_pa.domain.project_documents.enrichment import (
    EXTRACTOR_IDS,
    FAMILIES,
    FAMILY_BY_EXTRACTOR,
    Modality,
    PartStatus,
    Polarity,
    Quality,
    Tier,
    coverage_of,
    family_of,
    inventory_block,
    outline_of,
    part_statuses,
    plan_document,
    table_headers,
    text_quality,
)
from my_pa.domain.project_documents.enrichment_model import (
    PROMPT_VERSION,
    ParsedNotes,
    Shown,
    notes_prompt,
    parse_notes,
    shown_pieces,
    summary_prompt,
    system_prompt,
)
from my_pa.domain.project_documents.extraction import EXTRACTORS

MODEL: Final = "synthetic-judge:1b"


def _shown(
    *passages: Passage, family: str = "other", chunk_chars: int = 16_000
) -> tuple[Shown, ...]:
    plan = plan_document(list(passages), chunk_chars, family=family)
    return tuple(shown for chunk in plan.chunks for shown in shown_pieces(chunk.pieces))


def _fact(**override: object) -> dict[str, object]:
    fact: dict[str, object] = {
        "kind": "amount",
        "subject": "Contract sum",
        "value": "$1,500,000",
        "unit": None,
        "date": None,
        "condition": None,
        "modality": "stated",
        "polarity": "affirmed",
        "quote": "Contract sum: $1,500,000",
        "evidence": ["P1"],
    }
    fact.update(override)
    return fact


def _check(
    text: str,
    *,
    locator: str = "page 1",
    family: str = "other",
    method: str = "",
    **override: object,
) -> ParsedNotes:
    shown = _shown(Passage(1, locator, text, method), family=family)
    output = {"notes": {"text": "Notes [P1].", "evidence": ["P1"]}, "facts": [_fact(**override)]}
    return parse_notes(output, shown, model=MODEL)


def _kept(parsed: ParsedNotes) -> bool:
    return len(parsed.facts) == 1 and parsed.counts.admitted == 1


def _refused(parsed: ParsedNotes, code: str) -> bool:
    return parsed.facts == () and dict(parsed.counts.refused) == {code: 1}


def test_the_prompt_version_is_v2() -> None:
    assert PROMPT_VERSION == "pdi-enrich-prompt-v2"


# --- A: instantiation -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value", "kind"),
    [
        ("Contract sum: $X,XXX,XXX", "$X,XXX,XXX", "amount"),
        ("Bid date: 00/00/0000", "00/00/0000", "date"),
        ("Owner: \u00abOWNER_NAME\u00bb", "\u00abOWNER_NAME\u00bb", "party"),
        ("Bidder: {{BidderName}}", "{{BidderName}}", "party"),
        ("Bid bond: [Amount]", "[Amount]", "amount"),
        ("Permit no. ##-####", "##-####", "identifier"),
        # A reusable form: the label's value is the fill-in line after it.
        ("Contract number 1234 ________ (to be assigned)", "1234", "identifier"),
    ],
)
def test_a_placeholder_is_never_a_fact(text: str, value: str, kind: str) -> None:
    parsed = _check(text, kind=kind, subject=text.split()[0], value=value, quote=text)
    assert _refused(parsed, "not_instantiated")


def test_an_instantiated_value_is_kept() -> None:
    for text, value in (
        ("Contract sum: $1,500,000", "$1,500,000"),
        ("Bid date: 03/04/2026", "03/04/2026"),
        ("Bidder: Synthetic Builders LLC", "Synthetic Builders LLC"),
    ):
        parsed = _check(text, kind="other", subject=text.split()[0], value=value, quote=text)
        assert _kept(parsed), text


@pytest.mark.parametrize(
    ("line", "value", "kept"),
    [
        ("Bond: \u2612 Yes \u2610 No", "Yes", True),  # single selection
        ("Bond: \u2612 Yes \u2610 No", "No", False),  # the unmarked option
        ("Bond: \u2610 Yes \u2610 No", "Yes", False),  # none marked
        ("Bond: \u2612 Yes \u2612 No", "Yes", False),  # several marked
        ("Bond: \ufffd Yes \u2610 No", "Yes", False),  # an unreadable mark
        ("Bond: \u2612 Yes \ufffd No", "Yes", False),  # the other mark unreadable
        ("Bond: [X] Yes [ ] No", "Yes", True),
        ("Payment: Monthly [X] Quarterly [ ]", "Monthly", True),  # marks after options
        ("Payment: Monthly [X] Quarterly [ ]", "Quarterly", False),
        ("Bond: Yes / No", "Yes", False),  # the bare option list, nothing marked
    ],
)
def test_an_option_needs_exactly_its_own_mark(line: str, value: str, kept: bool) -> None:
    parsed = _check(line, kind="other", subject=line.split(":")[0], value=value, quote=line)
    assert _kept(parsed) if kept else _refused(parsed, "option_unselected")


# --- B: binding -----------------------------------------------------------------------


def test_a_label_on_another_line_never_supports_the_subject() -> None:
    # EIX-1 accepted a row name anywhere in the passage; R02 SUBJ_WRONG_REFERENT.
    text = "SCHEDULE OF VALUES\nLine 4: Concrete footings\nScheduled value 48,000"
    parsed = _check(text, subject="Concrete footings", value="48,000", quote="value 48,000")
    assert _refused(parsed, "subject_unsupported")
    kept = _check(text, subject="Scheduled value", value="48,000", quote="value 48,000")
    assert _kept(kept)
    # The heading line still supports it (the EIX-1 rule kept).
    assert _kept(_check(text, subject="Schedule of values", value="48,000", quote="48,000"))


def test_a_repeated_value_binds_to_its_own_row_only() -> None:
    text = "Item | Qty\nFootings | 12\nWalls | 12"
    locator = "table 1 rows 1-3"
    wrong = _check(
        text, locator=locator, kind="quantity", subject="Walls", value="12", quote="Footings | 12"
    )
    assert _refused(wrong, "subject_unsupported")
    right = _check(
        text, locator=locator, kind="quantity", subject="Walls qty", value="12", quote="Walls | 12"
    )
    assert _kept(right)


def _sheet() -> list[Passage]:
    return [
        Passage(
            1,
            "'Bid'!A1:C2",
            "A1: Item\nB1: Unit price\nC1: Unit\nA2: Concrete\nB2: 145.00\nC2: CY",
        ),
        Passage(2, "'Bid'!A3:C4", "A3: Rebar\nB3: 1.10\nC3: LB\nA4: Mesh\nB4: 0.85\nC4: SF"),
    ]


def test_every_part_of_a_table_shows_its_header() -> None:
    passages = _sheet()
    headers = table_headers(passages)
    assert headers[1] == headers[2] == ("A1: Item", "B1: Unit price", "C1: Unit")
    shown = _shown(*passages)
    # The first passage starts with its header (not repeated); the later one shows it.
    assert [s.shows_header for s in shown] == [False, True]
    prompt = notes_prompt(shown)
    assert prompt.count("(column headers) A1: Item | B1: Unit price | C1: Unit") == 1
    # A long table split into parts shows the header with each part.
    long = Passage(1, "table 1 rows 1-1200", "Item | Qty\n" + "Footing | 1\n" * 1200)
    parts = _shown(long, chunk_chars=4000)
    assert len(parts) > 2
    assert all(s.header == ("Item | Qty",) for s in parts)
    assert [s.shows_header for s in parts][1:] == [True] * (len(parts) - 1)


def test_a_later_sheet_row_binds_subject_and_unit_through_the_header() -> None:
    shown = _shown(*_sheet())
    output = {
        "notes": {"text": "Prices [P2].", "evidence": ["P2"]},
        "facts": [
            _fact(
                kind="amount",
                subject="Rebar unit price",
                value="1.10",
                unit="LB",
                quote="B3: 1.10",
                evidence=["P2"],
            )
        ],
    }
    parsed = parse_notes(output, shown, model=MODEL)
    assert parsed.counts.admitted == 1 and parsed.facts[0].unit == "LB"
    # A subject from another row of the sheet is not this row's.
    output["facts"] = [
        _fact(kind="amount", subject="Mesh", value="1.10", quote="B3: 1.10", evidence=["P2"])
    ]
    assert dict(parse_notes(output, shown, model=MODEL).counts.refused) == {
        "subject_unsupported": 1
    }


@pytest.mark.parametrize(
    ("text", "locator", "unit"),
    [
        ("Item | Unit price ($/SF)\nCarpet | 4.25", "table 1 rows 1-2", "USD"),
        ("Item | Unit price ($/SF)\nCarpet | 4.25", "table 1 rows 1-2", None),
        ("Carpet allowance 4.25 $/SF installed", "page 1", "USD"),
        ("Carpet allowance 4.25 per SF installed", "page 1", None),
        ("Carpet allowance 4.25 USD", "page 1", "USD per SF"),  # a basis never printed
    ],
)
def test_a_rate_is_never_flattened_into_an_amount(
    text: str, locator: str, unit: str | None
) -> None:
    quote = "Carpet | 4.25" if "|" in text else text
    parsed = _check(text, locator=locator, subject="Carpet", value="4.25", unit=unit, quote=quote)
    assert _refused(parsed, "unit_basis")


def test_a_rate_with_its_basis_is_kept() -> None:
    text = "Item | Unit price ($/SF)\nCarpet | 4.25"
    parsed = _check(
        text,
        locator="table 1 rows 1-2",
        subject="Carpet unit price",
        value="4.25",
        unit="$/SF",
        quote="Carpet | 4.25",
    )
    assert _kept(parsed) and parsed.facts[0].unit == "$/SF"
    inline = _check(
        "Liquidated damages: $2,500 per calendar day.",
        subject="Liquidated damages",
        value="$2,500",
        unit="per calendar day",
        quote="Liquidated damages: $2,500 per calendar day",
    )
    assert _kept(inline)
    # A plain amount with no basis is kept as before.
    assert _kept(_check("Contract sum: $1,500,000", unit="USD"))


SCHEDULE: Final = (
    "unique_id=12 | id=5 | name=Pour level 2 deck | duration=5d\n"
    "unique_id=13 | id=6 | name=Strip forms | duration=3d"
)


@pytest.mark.parametrize(
    ("subject", "kept"),
    [
        ("Duration", False),
        ("Pour level 2 deck duration", True),
        ("Task 12 duration", True),
    ],
)
def test_a_schedule_fact_names_its_task(subject: str, kept: bool) -> None:
    parsed = _check(
        SCHEDULE,
        locator="tasks rows 1-2",
        family="schedule",
        kind="duration",
        subject=subject,
        value="5d",
        quote="duration=5d",
    )
    assert _kept(parsed) if kept else _refused(parsed, "subject_unanchored")


def test_the_task_anchor_applies_to_schedules_only() -> None:
    parsed = _check(
        SCHEDULE,
        locator="tasks rows 1-2",
        family="other",
        kind="duration",
        subject="Duration",
        value="5d",
        quote="duration=5d",
    )
    assert _kept(parsed)


# --- C: force, time and qualifiers ----------------------------------------------------


def test_a_requirement_needs_a_normative_cue() -> None:
    bare = _check(
        "Retainage 10% of each payment.",
        kind="requirement",
        subject="Retainage",
        value="10%",
        modality="requirement",
        quote="Retainage 10%",
    )
    assert _refused(bare, "requirement_unsupported")
    cued = _check(
        "Retainage of 10% shall be withheld.",
        kind="requirement",
        subject="Retainage",
        value="10%",
        modality="requirement",
        quote="Retainage of 10% shall be withheld",
    )
    assert _kept(cued) and cued.facts[0].modality is Modality.REQUIREMENT


def test_a_requirement_modality_without_a_cue_is_downgraded_and_counted() -> None:
    parsed = _check(
        "Retainage 10% of each payment.",
        kind="percentage",
        subject="Retainage",
        value="10%",
        modality="requirement",
        quote="Retainage 10%",
    )
    assert _kept(parsed) and parsed.facts[0].modality is Modality.UNKNOWN
    assert dict(parsed.counts.downgraded) == {"modality_downgraded": 1}


def test_a_modal_inside_an_example_is_no_cue() -> None:
    text = 'Provide 3 copies (e.g. "the contractor shall bind 3 copies").'
    parsed = _check(
        text,
        kind="requirement",
        subject="Copies",
        value="3",
        modality="requirement",
        quote="Provide 3 copies",
    )
    assert _refused(parsed, "requirement_unsupported")
    such_as = _check(
        "Provide 3 copies such as those that shall be bound.",
        kind="quantity",
        subject="Copies",
        value="3",
        modality="requirement",
        quote="Provide 3 copies",
    )
    assert _kept(such_as) and such_as.facts[0].modality is Modality.UNKNOWN


def test_a_qualifier_must_travel_with_the_fact() -> None:
    text = "Retainage 10% unless waived."
    lost = _check(text, kind="percentage", subject="Retainage", value="10%", quote="Retainage 10%")
    assert _refused(lost, "condition_lost")
    kept = _check(
        text,
        kind="percentage",
        subject="Retainage",
        value="10%",
        condition="unless waived",
        quote="Retainage 10%",
    )
    assert _kept(kept) and kept.facts[0].condition == "unless waived"
    # A condition the clause never states is the model's own.
    made_up = _check(
        text,
        kind="percentage",
        subject="Retainage",
        value="10%",
        condition="if approved by owner",
        quote="Retainage 10%",
    )
    assert _refused(made_up, "condition_lost")
    # The qualifier of another sentence on the line is not this fact's.
    other = _check(
        "Retainage 10%. Waived when complete.",
        kind="percentage",
        subject="Retainage",
        value="10%",
        quote="Retainage 10%",
    )
    assert _kept(other)


def test_an_obligation_with_an_exception_keeps_the_exception() -> None:
    text = "Contractor shall provide 2 bonds except for work under $10,000."
    base = {
        "kind": "requirement",
        "subject": "Contractor bonds",
        "value": "2",
        "modality": "requirement",
        "quote": "Contractor shall provide 2 bonds",
    }
    assert _refused(_check(text, **base), "condition_lost")
    kept = _check(text, **base, condition="except for work under $10,000")
    assert _kept(kept) and kept.facts[0].modality is Modality.REQUIREMENT


def test_a_conditional_requirement_without_a_condition_is_refused() -> None:
    parsed = _check(
        "Contractor shall provide 2 bonds.",
        kind="requirement",
        subject="Contractor bonds",
        value="2",
        modality="conditional_requirement",
        quote="Contractor shall provide 2 bonds",
    )
    assert _refused(parsed, "condition_lost")


@pytest.mark.parametrize(
    ("text", "stated"),
    [
        ("Crew size will be 12 workers.", False),  # prospective
        ("Crew size was 12 workers.", False),  # retrospective
        ("Crew size shall be 12 workers.", False),  # an obligation, not a statement
        ("Crew size 12 workers.", True),
    ],
)
def test_a_stated_fact_with_tense_or_force_is_downgraded(text: str, stated: bool) -> None:
    parsed = _check(
        text, kind="quantity", subject="Crew size", value="12", unit="workers", quote=text[:-1]
    )
    assert _kept(parsed)
    if stated:
        assert parsed.facts[0].modality is Modality.STATED and not parsed.counts.downgraded
    else:
        assert parsed.facts[0].modality is Modality.UNKNOWN
        assert dict(parsed.counts.downgraded) == {"modality_downgraded": 1}


def test_a_negation_before_the_value_is_never_affirmed() -> None:
    text = "The bid does not include 12 alternates."
    base = {"kind": "quantity", "subject": "Bid alternates", "value": "12", "quote": text[:-1]}
    assert _refused(_check(text, **base), "polarity_mismatch")
    negated = _check(text, **base, polarity="negated")
    assert _kept(negated) and negated.facts[0].polarity is Polarity.NEGATED


@pytest.mark.parametrize(
    ("text", "value", "subject"),
    [
        ("Bid No. 12 opened.", "12", "Bid"),
        ("Bid No: 12 opened.", "12", "Bid"),
        ("Delay not to exceed 5 days.", "5", "Delay"),
        ("Submit no later than 10 days.", "10", "Submit"),
    ],
)
def test_a_number_sign_or_a_bound_is_no_negation(text: str, value: str, subject: str) -> None:
    parsed = _check(text, kind="quantity", subject=subject, value=value, quote=text[:-1])
    assert _kept(parsed) and parsed.facts[0].polarity is Polarity.AFFIRMED


# --- E: OCR ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "value", "withheld"),
    [
        ("identifier", "4471", True),
        ("amount", "4471", True),
        ("quantity", "4471", False),
    ],
)
def test_an_ocr_identifier_or_amount_is_withheld(kind: str, value: str, withheld: bool) -> None:
    text = "Permit 4471 issued."
    ocr = _check(
        text, method="ocr_tesseract_v1", kind=kind, subject="Permit", value=value, quote=text[:-1]
    )
    assert _kept(ocr)
    assert ocr.facts[0].withheld == ("ocr_unverified" if withheld else None)
    assert dict(ocr.counts.withheld) == ({"ocr_unverified": 1} if withheld else {})
    native = _check(
        text, method="pdf_text", kind=kind, subject="Permit", value=value, quote=text[:-1]
    )
    assert _kept(native) and native.facts[0].withheld is None


# --- D: quality, the inventory and the prompts ----------------------------------------


NOISY: Final = (
    "Tbe C0ntr@ct0r sh@ll pr0v1de ~~ rn@ter1als ## |||| q x z w v "
    "lnstaII@ti0n 0f §§ ¤¤ rcqu1red ¦¦ w0rk ¬¬ p r o v i d e d "
) * 3


def test_text_quality_marks_garbled_text_and_never_a_clean_or_numeric_one() -> None:
    assert text_quality(NOISY) is Quality.LOW
    assert text_quality("The contractor shall provide all materials and labour. " * 4) is (
        Quality.HIGH
    )
    assert text_quality("A1: 12\nB1: 13.5\nC1: 1,250\n" * 20) is Quality.HIGH


def test_a_low_quality_passage_is_marked_and_limits_the_scope() -> None:
    plan = plan_document(
        [Passage(1, "page 1", NOISY), Passage(2, "page 2", "Clean text " * 5)], 16_000
    )
    shown = shown_pieces(plan.chunks[0].pieces)
    prompt = notes_prompt(shown)
    assert "[P1] (page 1) (text quality: low)" in prompt
    assert "[P2] (page 2)\n" in prompt
    coverage = coverage_of(plan, [0], synthesized=True)
    assert coverage.low_quality and "readable text limited" in coverage.scope
    clean = plan_document([Passage(1, "page 1", "Clean text " * 9)], 16_000)
    assert "readable text limited" not in coverage_of(clean, [0], synthesized=True).scope


def _archive() -> list[Passage]:
    return [
        Passage(1, "plans/a.pdf#page 1", "Sheet A101 floor plan."),
        Passage(2, "specs/b.docx#paragraphs 1-4", "Section 03 30 00 concrete."),
    ]


def test_a_mixed_readable_and_unreadable_document_lists_its_parts() -> None:
    gaps = ["zip:locked/c.xlsx: encrypted_member", "page 3: ocr_failed"]
    plan = plan_document(_archive(), 16_000, family="zip", gaps=gaps)
    assert [(p.name, p.reason) for p in plan.parts] == [
        ("plans/a.pdf", None),
        ("specs/b.docx", None),
        ("locked/c.xlsx", "encrypted_member"),
    ]
    statuses = part_statuses(plan, {1, 2}, set())
    assert statuses == {
        "plans/a.pdf": PartStatus.READ,
        "specs/b.docx": PartStatus.READ,
        "locked/c.xlsx": PartStatus.NOT_EXTRACTED,
    }
    block = inventory_block(plan.parts, statuses)
    assert block.startswith("Parts of the document:\n")
    assert "- locked/c.xlsx: not extracted (encrypted_member)" in block
    coverage = coverage_of(plan, [0], synthesized=True)
    assert "1 of 3 document parts not read" in coverage.scope
    assert not coverage.complete or coverage.parts_not_read == 1
    # The whole-tier synthesis prompt carries the inventory before the passages.
    prompt = summary_prompt(
        Tier.WHOLE, outline_of(_archive()), shown_pieces(plan.chunks[0].pieces), inventory=block
    )
    assert prompt.index("Parts of the document:") < prompt.index("[P1]")


def test_a_single_part_document_has_no_inventory() -> None:
    plan = plan_document([Passage(1, "page 1", "Text " * 10)], 16_000, gaps=["page 2: blank"])
    assert plan.parts == () and inventory_block(plan.parts, {}) == ""


def test_an_unavailable_summary_names_itself_in_the_scope_and_is_never_complete() -> None:
    plan = plan_document([Passage(1, "page 1", "Text " * 10)], 16_000)
    coverage = coverage_of(plan, [0], synthesized=True, summary_available=False)
    assert coverage.summary_unavailable and not coverage.complete
    assert coverage.scope.startswith("Based on 100% of 1 passage")
    assert coverage.scope.endswith("; summary unavailable")


def test_the_summary_prompt_asks_for_type_and_purpose_first_and_the_strict_retry() -> None:
    whole = system_prompt("summary_whole")
    assert "what kind of document this is and its main purpose" in whole
    assert "text quality: low" in whole
    refused = "Your previous summary was refused."
    assert refused not in whole and refused not in system_prompt("summary_notes")
    assert refused in system_prompt("summary_whole_strict")
    assert refused in system_prompt("summary_notes_strict")


# --- the families ---------------------------------------------------------------------


def test_every_extractor_has_one_documented_family() -> None:
    assert set(FAMILY_BY_EXTRACTOR) == set(EXTRACTORS) == set(EXTRACTOR_IDS)
    assert set(FAMILY_BY_EXTRACTOR.values()) <= set(FAMILIES)
    expected = {
        "eml": "email",
        "msg": "email",
        "image": "image",
        "pdf": "pdf",
        "mpp": "schedule",
        "xer": "schedule",
        "xlsx": "sheet",
        "xlsb": "sheet",
        "text": "text",  # the text extractor reads csv files too
        "docx": "word",
        "zip": "zip",
        "pptx": "other",
    }
    for extractor, family in expected.items():
        assert family_of(extractor) == family, extractor
    assert family_of("an-extractor-not-yet-written") == "other"


def _labels(shown: Sequence[Shown]) -> list[str]:
    return [s.label for s in shown]


def test_the_family_reaches_every_shown_piece() -> None:
    shown = _shown(Passage(1, "tasks rows 1-2", SCHEDULE), family="schedule")
    assert _labels(shown) == ["P1"] and shown[0].family == "schedule"


def test_a_long_inventory_is_bounded_and_counts_the_rest() -> None:
    passages = [
        Passage(n, f"members/{'d' * 60}/file-{n}.txt#lines 1-2", f"text {n}") for n in range(1, 301)
    ]
    plan = plan_document(passages, 4000, family="zip", gaps=["zip:x.xlsx: encrypted_member"])
    assert len(plan.parts) == 301
    statuses = part_statuses(plan, range(1, 301), ())
    block = inventory_block(plan.parts, statuses, 4000 // 8)
    assert len(block) <= 500 and block.startswith("Parts of the document:\n")
    assert "more parts (" in block and "1 not extracted" in block
    assert inventory_block(plan.parts, statuses, 10) == ""


def test_the_column_header_alone_never_names_the_row() -> None:
    # Review R01 item 1: a header word alone names no row (EIX-1b first admitted it).
    shown = _shown(*_sheet())
    output = {
        "notes": {"text": "Prices [P2].", "evidence": ["P2"]},
        "facts": [_fact(subject="Unit price", value="1.10", quote="B3: 1.10", evidence=["P2"])],
    }
    assert dict(parse_notes(output, shown, model=MODEL).counts.refused) == {
        "subject_unsupported": 1
    }
    output["facts"] = [
        _fact(subject="Rebar unit price", value="1.10", quote="B3: 1.10", evidence=["P2"])
    ]
    assert parse_notes(output, shown, model=MODEL).counts.admitted == 1


def test_a_unit_printed_on_another_row_is_cleared() -> None:
    text = "Concrete 145.00\nRebar 1.10 LB"
    parsed = _check(
        text, kind="amount", subject="Concrete", value="145.00", unit="LB", quote="Concrete 145.00"
    )
    assert _kept(parsed) and parsed.facts[0].unit is None
    assert dict(parsed.counts.downgraded) == {"unit_not_in_quote": 1}


# --- review R01: rows and columns, conditions, wrapped lines, true values --------------

DOORS: Final = (
    "Door,Quantity,Unit price,Vendor\nD-101,4,250.00,Acme Doors\nD-102,9,310.00,Best Glass\n"
)


@pytest.mark.parametrize("delimiter", [",", "|", "\t", " | "], ids=["csv", "pipe", "tab", "spaced"])
@pytest.mark.parametrize(
    ("kind", "subject", "value", "cells", "code"),
    [
        # kept controls: the subject names this row and the value's column
        ("quantity", "Door D-102 quantity", "9", ("D-102", "9", "310.00"), None),
        ("party", "Vendor of door D-102", "Best Glass", ("310.00", "Best Glass"), None),
        ("amount", "D-102 unit price", "310.00", ("D-102", "9", "310.00"), None),
        # another row named, though it shares a header word
        ("quantity", "Door D-101 quantity", "9", ("D-102", "9", "310.00"), "subject_unsupported"),
        # this row, but another column
        (
            "amount",
            "Door D-102 quantity",
            "310.00",
            ("D-102", "9", "310.00"),
            "subject_unsupported",
        ),
        # a header word only: no row named
        ("quantity", "Quantity", "9", ("D-102", "9", "310.00"), "subject_unsupported"),
        # the vendor of another row
        (
            "party",
            "Vendor of door D-101",
            "Best Glass",
            ("310.00", "Best Glass"),
            "subject_unsupported",
        ),
    ],
    ids=[
        "right_row",
        "right_vendor",
        "right_price",
        "wrong_row",
        "wrong_column",
        "header_only",
        "wrong_vendor",
    ],
)
def test_a_table_subject_names_its_own_row_and_column(
    delimiter: str, kind: str, subject: str, value: str, cells: tuple[str, ...], code: str | None
) -> None:
    text = DOORS.replace(",", delimiter)
    parsed = _check(
        text,
        locator="lines 1-3",
        kind=kind,
        subject=subject,
        value=value,
        quote=delimiter.join(cells),
    )
    assert _kept(parsed) if code is None else _refused(parsed, code)


@pytest.mark.parametrize(
    ("delimiter", "value"),
    [
        (",", "9,310.00"),
        (",", "9310.00"),
        ("\t", "9 310.00"),  # reads as a spaced thousands figure
        ("|", "9|310.00"),
        (" | ", "9 | 310.00"),
    ],
)
def test_two_table_cells_are_never_one_value(delimiter: str, value: str) -> None:
    parsed = _check(
        DOORS.replace(",", delimiter),
        locator="lines 1-3",
        kind="quantity",
        subject="Door D-102",
        value=value,
        quote=delimiter.join(["D-102", "9", "310.00"]),
    )
    assert _refused(parsed, "value_not_in_quote")


def test_a_sheet_subject_naming_another_row_is_refused() -> None:
    shown = _shown(*_sheet())
    output = {
        "notes": {"text": "Prices [P2].", "evidence": ["P2"]},
        "facts": [
            _fact(subject="Mesh rebar unit price", value="1.10", quote="B3: 1.10", evidence=["P2"])
        ],
    }
    assert dict(parse_notes(output, shown, model=MODEL).counts.refused) == {
        "subject_unsupported": 1
    }


ANCHORS: Final = "Provide 12 anchors where the slab is cracked."
PANELS: Final = "Install 24 panels unless the engineer directs otherwise."


@pytest.mark.parametrize(
    ("text", "value", "subject", "condition", "kept"),
    [
        (ANCHORS, "12", "anchors", "where the slab is cracked", True),
        (ANCHORS, "12", "anchors", "where", False),  # no content word
        (ANCHORS, "12", "anchors", "-", False),  # punctuation
        (ANCHORS, "12", "anchors", "anchors", False),  # clause words, not the qualifier's
        (ANCHORS, "12", "anchors", "where the slab", False),  # part of what it governs
        (PANELS, "24", "panels", "unless the engineer directs otherwise", True),
        (PANELS, "24", "panels", "panels", False),  # drops the exception
        ("Provide 12 anchors, if any.", "12", "anchors", "if any", True),  # governs no word
        ("Provide 12 anchors, if any.", "12", "anchors", "-", False),
    ],
)
def test_a_condition_covers_what_its_qualifier_governs(
    text: str, value: str, subject: str, condition: str, kept: bool
) -> None:
    parsed = _check(
        text,
        kind="quantity",
        subject=subject,
        value=value,
        condition=condition,
        quote=text.rstrip("."),
    )
    assert _kept(parsed) if kept else _refused(parsed, "condition_lost")


def test_a_condition_without_a_qualifier_needs_content_words() -> None:
    text = "Contractor shall provide 2 bonds."
    base = {
        "kind": "requirement",
        "subject": "Contractor bonds",
        "value": "2",
        "modality": "conditional_requirement",
        "quote": "Contractor shall provide 2 bonds",
    }
    assert _refused(_check(text, **base, condition="-"), "condition_lost")
    assert _kept(_check(text, **base, condition="contractor"))


_SLAB: Final = "Where the slab is not cracked, provide 12 anchors."


@pytest.mark.parametrize(
    ("text", "subject", "value", "quote", "condition", "code"),
    [
        (
            "The bidder shall not provide\n12 anchors.",
            "anchors",
            "12",
            "12 anchors.",
            None,
            "polarity_mismatch",
        ),
        (
            "Provide 12 anchors\nunless noted otherwise.",
            "anchors",
            "12",
            "Provide 12 anchors",
            None,
            "condition_lost",
        ),
        (
            "The contractor shall not be entitled to the 14 days.",
            "contractor",
            "14",
            "The contractor shall not be entitled to the 14 days.",
            None,
            "polarity_mismatch",
        ),
        # kept controls: a blank line, a new item, a field line or a sentence end
        ("The bidder shall not provide\n\n12 anchors.", "anchors", "12", "12 anchors.", None, None),
        ("Scope:\n- sealant not included\n- 12 anchors", "anchors", "12", "12 anchors", None, None),
        ("Delivery: not required\nAnchors: 12", "anchors", "12", "Anchors: 12", None, None),
        (
            "The bid does not include alternates.\n12 anchors are included.",
            "anchors",
            "12",
            "12 anchors",
            None,
            None,
        ),
        # a negation inside a qualifier that closes before the value is the condition's
        (_SLAB, "anchors", "12", "provide 12 anchors", "where the slab is not cracked", None),
    ],
)
def test_the_clause_runs_across_wrapped_lines_and_a_negation_at_any_distance(
    text: str, subject: str, value: str, quote: str, condition: str | None, code: str | None
) -> None:
    parsed = _check(
        text, kind="quantity", subject=subject, value=value, quote=quote, condition=condition
    )
    assert _kept(parsed) if code is None else _refused(parsed, code)


def test_a_wrapped_negated_fact_is_kept_as_negated() -> None:
    parsed = _check(
        "The bidder shall not provide\n12 anchors.",
        kind="quantity",
        subject="anchors",
        value="12",
        quote="12 anchors.",
        polarity="negated",
    )
    assert _kept(parsed) and parsed.facts[0].polarity is Polarity.NEGATED
    wrapped = _check(
        "Provide 12 anchors\nunless noted otherwise.",
        kind="quantity",
        subject="anchors",
        value="12",
        quote="Provide 12 anchors",
        condition="unless noted otherwise",
    )
    assert _kept(wrapped)


def test_a_table_line_never_joins_the_prose_below() -> None:
    parsed = _check(
        "Sealant | not included\nprovide 12 anchors.",
        kind="quantity",
        subject="anchors",
        value="12",
        quote="provide 12 anchors",
    )
    assert _kept(parsed) and parsed.facts[0].polarity is Polarity.AFFIRMED


def test_a_table_row_never_joins_the_row_above() -> None:
    text = "Item | Included\nSealant | no\nAnchors | 12"
    parsed = _check(
        text,
        locator="table 1 rows 1-3",
        kind="quantity",
        subject="Anchors",
        value="12",
        quote="Anchors | 12",
    )
    assert _kept(parsed) and parsed.facts[0].polarity is Polarity.AFFIRMED


@pytest.mark.parametrize(
    ("text", "value", "kind", "kept"),
    [
        ("Blocking size: 2x4", "2x4", "other", True),
        ("Balance due: 0.00", "0.00", "amount", True),
        ("Rebar size: #5", "#5", "identifier", True),
        ("Bid date: 12/XX/2026", "12/XX/2026", "date", False),
        ("Bid date: XX/XX/XXXX", "XX/XX/XXXX", "date", False),
        ("Bid date: 00/00/0000", "00/00/0000", "date", False),
    ],
)
def test_a_true_value_is_no_mask(text: str, value: str, kind: str, kept: bool) -> None:
    subject = text.split(":")[0]
    parsed = _check(text, kind=kind, subject=subject, value=value, quote=text)
    assert _kept(parsed) if kept else _refused(parsed, "not_instantiated")


def test_a_csv_rate_after_a_numeric_cell_keeps_its_column_basis() -> None:
    # The value's span is its own cell, so the column's basis is read (unit_basis).
    text = "Item,Qty,Unit price ($/SF)\nCarpet,12,4.25\n"
    base = {"kind": "amount", "subject": "Carpet unit price", "value": "4.25"}
    flattened = _check(text, locator="lines 1-2", unit="USD", quote="Carpet,12,4.25", **base)
    assert _refused(flattened, "unit_basis")
    kept = _check(text, locator="lines 1-2", unit="$/SF", quote="Carpet,12,4.25", **base)
    assert _kept(kept) and kept.facts[0].unit == "$/SF"


# --- review R02: rows with no detected header, a second table, negation after ---------


@pytest.mark.parametrize("delimiter", [",", "|", "\t", " | "], ids=["csv", "pipe", "tab", "spaced"])
@pytest.mark.parametrize(
    ("before", "locator"),
    [
        ("Door schedule\n", "lines 1-9"),  # a title line above the header
        ("Door schedule\n\n", "lines 1-9"),  # a title and a blank line
        ("", "section 1"),  # a locator with no table header
        ("", "page 1"),
    ],
    ids=["title", "title_blank", "section", "page"],
)
@pytest.mark.parametrize(
    ("kind", "subject", "value", "cells", "code"),
    [
        ("quantity", "Door D-102 quantity", "9", ("D-102", "9", "310.00"), None),
        ("amount", "D-102 unit price", "310.00", ("D-102", "9", "310.00"), None),
        ("quantity", "Door D-101 quantity", "9", ("D-102", "9", "310.00"), "subject_unsupported"),
        (
            "amount",
            "Door D-102 quantity",
            "310.00",
            ("D-102", "9", "310.00"),
            "subject_unsupported",
        ),
        (
            "party",
            "Vendor of door D-101",
            "Best Glass",
            ("310.00", "Best Glass"),
            "subject_unsupported",
        ),
    ],
    ids=["right_row", "right_price", "wrong_row", "wrong_column", "wrong_vendor"],
)
def test_a_row_is_bound_when_the_extractor_found_no_header(
    delimiter: str,
    before: str,
    locator: str,
    kind: str,
    subject: str,
    value: str,
    cells: tuple[str, ...],
    code: str | None,
) -> None:
    text = before + DOORS.replace(",", delimiter)
    parsed = _check(
        text, locator=locator, kind=kind, subject=subject, value=value, quote=delimiter.join(cells)
    )
    assert _kept(parsed) if code is None else _refused(parsed, code)


TWO_TABLES: Final = "Door,Quantity\nD-101,4\n\nWindow,Area\nW-1,30\n"


@pytest.mark.parametrize(
    ("subject", "kept"),
    [
        ("W-1", True),
        ("Window W-1 area", True),
        ("W-1 quantity", False),  # the first table's column
    ],
)
def test_a_second_table_is_read_under_its_own_header(subject: str, kept: bool) -> None:
    parsed = _check(
        TWO_TABLES,
        locator="lines 1-5",
        kind="quantity",
        subject=subject,
        value="30",
        quote="W-1,30",
    )
    assert _kept(parsed) if kept else _refused(parsed, "subject_unsupported")


@pytest.mark.parametrize("delimiter", [",", "|"], ids=["csv", "pipe"])
@pytest.mark.parametrize(
    ("subject", "quote", "code"),
    [
        ("D-102", ("D-102", "9", "Best"), None),
        ("D-101", ("D-102", "9", "Best"), "subject_unsupported"),  # another row
        ("D-102 quantity", ("D-102", "9", "Best"), "subject_unsupported"),  # no column known
    ],
)
def test_a_row_with_no_header_line_names_no_column(
    delimiter: str, subject: str, quote: tuple[str, ...], code: str | None
) -> None:
    text = "D-101,4,Acme\nD-102,9,Best\n".replace(",", delimiter)
    parsed = _check(
        text,
        locator="page 1",
        kind="quantity",
        subject=subject,
        value="9",
        quote=delimiter.join(quote),
    )
    assert _kept(parsed) if code is None else _refused(parsed, code)


def test_a_headerless_comma_row_that_may_hold_a_thousands_mark_is_prose() -> None:
    # `9,310.00` may be one number: with no header line the row is not split, and a
    # cell value is refused (a lost fact, never a wrong one).
    parsed = _check(
        "D-101,4,250.00\nD-102,9,310.00\n",
        kind="quantity",
        subject="D-102",
        value="9",
        quote="D-102,9,310.00",
    )
    assert _refused(parsed, "value_not_in_quote")


def test_a_comma_prose_line_is_no_table() -> None:
    # Wrapped prose with equal comma counts: still prose, so the clause runs on.
    text = "The 12 anchors, as listed,\nare, per note, not required."
    parsed = _check(text, kind="quantity", subject="anchors", value="12", quote="The 12 anchors")
    assert _refused(parsed, "polarity_mismatch")
    amounts = _check(
        "Totals\n1,200\n3,400", kind="amount", subject="Totals", value="1,200", quote="1,200"
    )
    assert _kept(amounts)


def test_a_header_row_quote_is_no_fact() -> None:
    parsed = _check(
        DOORS,
        locator="lines 1-3",
        kind="party",
        subject="Door",
        value="Vendor",
        quote="Unit price,Vendor",
    )
    assert _refused(parsed, "subject_unsupported")
    # A two-column table's first row is kept (a key and its value).
    pair = _check(
        "Owner | Acme Corp\nArchitect | Smith Design",
        locator="table 1 rows 1-2",
        kind="party",
        subject="Owner",
        value="Acme Corp",
        quote="Owner | Acme Corp",
    )
    assert _kept(pair)


def test_self_labelled_cells_are_no_table() -> None:
    text = "Mark: D-1 | Width: 3 ft | Qty: 4\nMark: D-2 | Width: 4 ft | Qty: 6"
    parsed = _check(
        text,
        kind="quantity",
        subject="Door D-1 qty",
        value="4",
        quote="Mark: D-1 | Width: 3 ft | Qty: 4",
    )
    assert _kept(parsed)


@pytest.mark.parametrize(
    ("text", "value", "subject", "condition", "kept"),
    [
        ("The 12 anchors are not required.", "12", "anchors", None, False),
        ("A deposit of 5 percent shall not apply.", "5", "deposit", None, False),
        ("The 12 anchors aren't required.", "12", "anchors", None, False),
        ("The 12 anchors are no longer required.", "12", "anchors", None, False),
        # kept controls: a bound, a qualifier's own negation, a noun's `no`, a number sign
        ("Provide 12 anchors, not to exceed 14.", "12", "anchors", None, True),
        ("Deliver 12 anchors not later than May 1.", "12", "anchors", None, True),
        (
            "Provide 12 anchors where the slab is not cracked.",
            "12",
            "anchors",
            "where the slab is not cracked",
            True,
        ),
        ("Provide 12 anchors, no washers.", "12", "anchors", None, True),
        ("Provide 12 anchors as in detail No. 5.", "12", "anchors", None, True),
    ],
)
def test_a_negation_after_the_value_is_never_affirmed(
    text: str, value: str, subject: str, condition: str | None, kept: bool
) -> None:
    parsed = _check(
        text,
        kind="quantity",
        subject=subject,
        value=value,
        condition=condition,
        quote=text.rstrip("."),
    )
    assert _kept(parsed) if kept else _refused(parsed, "polarity_mismatch")
    if not kept:
        negated = _check(
            text,
            kind="quantity",
            subject=subject,
            value=value,
            polarity="negated",
            quote=text.rstrip("."),
        )
        assert _kept(negated)


def test_a_negation_in_another_cell_is_another_column() -> None:
    parsed = _check(
        "Item | Qty | Note\nAnchors | 12 | not galvanized",
        locator="table 1 rows 1-2",
        kind="quantity",
        subject="Anchors qty",
        value="12",
        quote="Anchors | 12 | not galvanized",
    )
    assert _kept(parsed) and parsed.facts[0].polarity is Polarity.AFFIRMED


_CONTACTS = (
    "Project contacts\nRole,Company\nRoofing lead,Acme Doors\n"
    "Glazing lead,Best Glass\nSteel lead,City Steel\n"
)


@pytest.mark.parametrize("delimiter", [",", ";"])
def test_a_words_only_table_binds_its_row(delimiter: str) -> None:
    # Review R03: a comma or semicolon list with no numbers, below a title line.
    text = _CONTACTS.replace(",", delimiter)
    quote = f"Glazing lead{delimiter}Best Glass"
    right = _check(
        text,
        locator="lines 1-9",
        kind="party",
        subject="Glazing lead",
        value="Best Glass",
        quote=quote,
    )
    assert _kept(right)
    wrong = _check(
        text,
        locator="lines 1-9",
        kind="party",
        subject="Roofing lead",
        value="Best Glass",
        quote=quote,
    )
    assert _refused(wrong, "subject_unsupported")


def test_a_words_only_table_from_a_later_part_binds_its_row() -> None:
    # The header line is in an earlier part: the rows alone still bind.
    text = "D-101,Acme Doors\nD-102,Best Glass\nD-103,City Steel\n"
    wrong = _check(
        text,
        locator="lines 40-60",
        kind="party",
        subject="Vendor of door D-101",
        value="Best Glass",
        quote="D-102,Best Glass",
    )
    assert wrong.facts == ()


def test_wrapped_prose_with_one_comma_per_line_is_no_word_table() -> None:
    # Wrapped prose ends its sentence, so the clause still runs across lines.
    text = "Provide 12 anchors, as listed\nin the schedule, at each door\nand frame, not required."
    parsed = _check(
        text, kind="quantity", subject="anchors", value="12", quote="Provide 12 anchors"
    )
    assert _refused(parsed, "polarity_mismatch")


def test_wrapped_prose_with_long_cells_and_no_sentence_end_is_no_word_table() -> None:
    # No line ends a sentence, but each comma part runs long: prose, not a list.
    text = (
        "Provide 12 anchors at each door frame, as listed in the schedule\n"
        "for the east wing and the west wing, which are not required\n"
        "for the north wing or the south wing, by the owner"
    )
    parsed = _check(
        text, kind="quantity", subject="anchors", value="12", quote="Provide 12 anchors"
    )
    assert _refused(parsed, "polarity_mismatch")
