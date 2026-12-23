"""WP-NIX-7a/7c: the outline, and types and CSI codes from what the content says. Synthetic.

Owner direction (2026-12-23): classification and CSI identification are based
on the true contents of a document; most documents are about no single CSI
code, or none at all (a CV). So a document carries 0..N types and codes, each
evidenced by its content, with an explicit outcome when there are none; a path
is a hint, never the answer. Every document also gets an outline built from
its own passages. Synthetic documents and the synthetic catalog only.
"""

from __future__ import annotations

from typing import Final

import pytest

from my_pa.domain.project_documents.classification import (
    MAX_CSI_PHRASES,
    MAX_HEADINGS_PER_PASSAGE,
    MAX_OUTLINE,
    ClassificationStatus,
    ClassifiedValue,
    ContentBasis,
    DocumentInput,
    Evidence,
    Field,
    Label,
    Method,
    Outcome,
    OutlineKind,
    Passage,
    classify,
    csi_outcome,
    non_trade_type,
    ranked,
    signal_passages,
    status_of,
    type_outcome,
    withheld,
)
from my_pa.domain.project_documents.csi_catalog import (
    CsiCatalog,
    CsiEntry,
    phrase_hits,
)
from my_pa.domain.project_documents.register import RegisterRow, value_of
from tests.project_document_csi_samples import catalog

CATALOG: Final = catalog()
SCAN: Final = 100_000


def _doc(*passages: Passage, path: str = "Synthetic/doc.pdf") -> DocumentInput:
    return DocumentInput(ContentBasis.CONTENT, path, tuple(passages), catalog=CATALOG)


def _of(values: tuple[ClassifiedValue, ...], field_: Field) -> list[ClassifiedValue]:
    return [value for value in values if value.field is field_]


def _outline(values: tuple[ClassifiedValue, ...]) -> list[tuple[str | None, str]]:
    return [(value.qualifier, value.value) for value in _of(values, Field.OUTLINE)]


def _codes(values: tuple[ClassifiedValue, ...]) -> list[str]:
    return [value.value for value in _of(values, Field.CSI_DIVISION)]


# --- 7a: the outline ----------------------------------------------------------------


def test_an_email_outline_is_its_header_and_subject_lines() -> None:
    header = (
        "From: A Sender <a@example.invalid>\nTo: B\n"
        "Date: 2026-01-02 10:00:00 UTC\nSubject: Level 3 ceilings"
    )
    values = classify(
        _doc(Passage(1, "header", header), Passage(2, "body 1-4", "Please see attached.")),
        max_scan_chars=SCAN,
    )
    outline = _outline(values)
    assert outline[:4] == [
        ("header", "From: A Sender <a@example.invalid>"),
        ("header", "To: B"),
        ("header", "Date: 2026-01-02 10:00:00 UTC"),
        ("subject", "Subject: Level 3 ceilings"),
    ]
    for value in _of(values, Field.OUTLINE)[:4]:
        [ref] = value.evidence
        assert ref.passage == 1 and ref.start is not None and ref.end is not None
        assert header[ref.start : ref.end] == ref.quote == value.value
        assert (value.label, value.method) == (Label.CAPTURED, Method.LEXICAL_RULE)


def test_an_eml_subject_passage_is_the_subject() -> None:
    values = classify(_doc(Passage(1, "subject", "Pump room access\n")), max_scan_chars=SCAN)
    assert _outline(values)[0] == ("subject", "Pump room access")


def test_pages_and_slides_are_one_extent_entry_each() -> None:
    pages = [Passage(n, f"page {n}", "text") for n in range(1, 13)]
    assert ("extent", "pages 1-12 (12)") in _outline(classify(_doc(*pages), max_scan_chars=SCAN))
    slides = [
        Passage(1, "slide 1", "a"),
        Passage(2, "slide 1 notes", "b"),
        Passage(3, "slide 2", "c"),
    ]
    assert ("extent", "slides 1-2 (2)") in _outline(classify(_doc(*slides), max_scan_chars=SCAN))
    one = classify(_doc(Passage(1, "page 1", "x")), max_scan_chars=SCAN)
    assert ("extent", "pages 1") in _outline(one)


def test_sheets_tables_and_members_are_named_once_in_order() -> None:
    values = classify(
        _doc(
            Passage(1, "'Budget'!A1:K40", "a"),
            Passage(2, "'Budget'!A41:K80", "b"),
            Passage(3, "Summary!A1:C9", "c"),
            Passage(4, "TASK rows 1-40", "d"),
            Passage(5, "bundle/spec.pdf#page 1", "e"),
            Passage(6, "bundle/spec.pdf#page 2", "f"),
            Passage(7, "bundle/inner.zip#notes.txt#lines 1-3", "g"),
            Passage(8, "table 2 rows 1-9", "h"),
            Passage(9, "paragraphs 1-4", "i"),
        ),
        max_scan_chars=SCAN,
    )
    entries = [entry for entry in _outline(values) if entry[0] in ("unit", "member")]
    assert entries == [
        ("unit", "Budget"),
        ("unit", "Summary"),
        ("unit", "TASK"),
        ("member", "bundle/spec.pdf"),
        ("member", "bundle/inner.zip"),
        ("member", "notes.txt"),
    ]


def test_headings_are_numbered_or_capital_lines_in_document_order() -> None:
    text = (
        "SECTION 09 21 16\nGYPSUM BOARD ASSEMBLIES\nPART 1 - GENERAL\n"
        "1.1 Summary of work\nThe contractor shall install board.\n"
        "A. Related sections\nTotal 1,234,567.00 89,000\n"
    )
    values = classify(
        _doc(Passage(1, "page 1", text), Passage(2, "page 2", "2.1 Products\n")),
        max_scan_chars=SCAN,
    )
    headings = [text for kind, text in _outline(values) if kind == "heading"]
    assert headings == [
        "SECTION 09 21 16",
        "GYPSUM BOARD ASSEMBLIES",
        "PART 1 - GENERAL",
        "2.1 Products",
    ]
    assert MAX_HEADINGS_PER_PASSAGE == 3
    for value in _of(values, Field.OUTLINE):
        if value.qualifier == "heading":
            [ref] = value.evidence
            source = text if ref.passage == 1 else "2.1 Products\n"
            assert source[ref.start : ref.end] == value.value


@pytest.mark.parametrize(
    "line",
    [
        "The contractor shall install all board.",
        "Total 1,234,567.00 89,000",
        "see https://example.invalid/SPEC",
        "A | B | C | D",
        "ok",
        "WWW",
    ],
)
def test_body_lines_are_not_headings(line: str) -> None:
    values = classify(_doc(Passage(1, "body 1", line)), max_scan_chars=SCAN)
    assert [kind for kind, _ in _outline(values) if kind == "heading"] == []


def test_the_outline_is_bounded_and_deduplicated() -> None:
    passages = [
        Passage(
            n,
            f"page {n}",
            "INTRODUCTION\nSCOPE OF WORK\nTERMS AND CONDITIONS\n" + f"HEADING NUMBER {n}",
        )
        for n in range(1, 80)
    ]
    outline = _outline(classify(_doc(*passages), max_scan_chars=SCAN))
    assert len(outline) == MAX_OUTLINE
    texts = [text for _, text in outline]
    assert len(texts) == len(set(texts))


def test_the_outline_classifies_nothing_and_is_never_a_model_signal() -> None:
    values = classify(
        _doc(Passage(1, "page 1", "INTRODUCTION\nplain words only here")), max_scan_chars=SCAN
    )
    assert _of(values, Field.OUTLINE)
    outline_only = tuple(_of(values, Field.OUTLINE))
    assert status_of(ContentBasis.CONTENT, outline_only) is ClassificationStatus.UNRESOLVED
    assert signal_passages(outline_only) == {}


def test_no_content_no_outline() -> None:
    values = classify(
        DocumentInput(ContentBasis.NO_CONTENT, "Synthetic/RFI/x.pdf"), max_scan_chars=SCAN
    )
    assert _of(values, Field.OUTLINE) == []


def test_every_outline_value_fits_the_stored_bounds() -> None:
    long = "SECTION " + "X" * 400
    values = classify(_doc(Passage(1, "page 1", long)), max_scan_chars=SCAN)
    for value in _of(values, Field.OUTLINE):
        assert 1 <= len(value.value) <= 200 and value.qualifier in {k.value for k in OutlineKind}


# --- 7c: CSI from title phrases -----------------------------------------------------


def test_a_title_printed_twice_is_a_code_and_once_is_not() -> None:
    twice = classify(
        _doc(
            Passage(1, "page 1", "Notes for the lobby."),
            Passage(2, "page 2", "Install gypsum board assemblies at the core."),
            Passage(3, "page 3", "Gypsum-board assemblies need inspection."),
        ),
        max_scan_chars=SCAN,
    )
    [value] = _of(twice, Field.CSI_DIVISION)
    assert (value.value, value.rule_id, value.uncertainty) == (
        "09 21 16",
        "csi.title_phrase",
        "title_phrase",
    )
    assert value.method is Method.LEXICAL_RULE and value.label is Label.ADVISORY
    assert 0.5 <= value.confidence <= 0.75
    assert [ref.passage for ref in value.evidence] == [2, 3]
    once = classify(_doc(Passage(1, "page 1", "Gypsum board assemblies.")), max_scan_chars=SCAN)
    assert _codes(once) == []


def test_the_longest_title_wins_at_a_position() -> None:
    nested = CsiCatalog.of(
        "synthetic-nested",
        "0" * 64,
        [
            CsiEntry("08 11 13", "Hollow Metal Doors", 4, "08", "Openings"),
            CsiEntry("08 11 13.13", "Hollow Metal Doors and Frames", 5, "08", "Openings"),
        ],
    )
    hits = phrase_hits(nested, "hollow metal doors and frames; hollow-metal doors")
    assert [hit.code for hit in hits] == ["08 11 13.13", "08 11 13"]
    assert phrase_hits(CATALOG, "gypsum board shaft wall assemblies")[0].code == "09 21 16.23"


def test_general_requirements_and_division_titles_are_never_phrases() -> None:
    text = "Temporary hoists. " * 3 + "Synthetic Concrete. " * 2
    assert phrase_hits(CATALOG, text) == ()
    assert _codes(classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN)) == []


def test_a_document_about_two_trades_has_two_codes() -> None:
    text = "Membrane roofing over metal fabrications. " * 3
    codes = _codes(classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN))
    assert sorted(codes) == ["05 50 00", "07 54 00"]


def test_at_most_five_phrase_codes_most_printed_first() -> None:
    text = (
        "membrane roofing " * 6
        + "metal fabrications " * 5
        + "metal trusses " * 4
        + "cast concrete " * 3
        + "reinforcing steel " * 2
        + "acoustical ceilings " * 2
        + "painting and coating " * 2
    )
    codes = _codes(classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN))
    assert len(codes) == MAX_CSI_PHRASES
    by_code = {
        v.value: v
        for v in _of(
            classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN), Field.CSI_DIVISION
        )
    }
    assert by_code["07 54 00"].confidence >= by_code["05 44 00"].confidence


def test_a_numbered_heading_is_not_repeated_by_its_phrase() -> None:
    text = "SECTION 09 21 16 GYPSUM BOARD ASSEMBLIES\n" + "Gypsum board assemblies. " * 2
    values = _of(
        classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN), Field.CSI_DIVISION
    )
    assert [(v.value, v.rule_id) for v in values] == [("09 21 16", "csi.section_heading")]


def test_no_catalog_no_phrase_codes() -> None:
    document = DocumentInput(
        ContentBasis.CONTENT, "x.pdf", (Passage(1, "page 1", "membrane roofing " * 4),)
    )
    assert _codes(classify(document, max_scan_chars=SCAN)) == []
    assert (
        phrase_hits(
            CsiCatalog.of(
                "synthetic-empty", "0" * 64, [CsiEntry("09 00 00", "Finishes", 1, "09", "Finishes")]
            ),
            "finishes finishes",
        )
        == ()
    )


# --- 7c: a CV, a policy: CSI not applicable ---------------------------------------


CV: Final = (
    "RESUME\nJane Example\nPROFESSIONAL EXPERIENCE\nSuperintendent: membrane roofing, "
    "membrane roofing and gypsum board assemblies, gypsum board assemblies.\nEDUCATION\nB.S."
)


def test_a_cv_serves_no_csi_code_and_keeps_its_codes_withheld() -> None:
    values = classify(
        _doc(Passage(1, "page 1", CV), path="Submittals/09 21 16 Gypsum Board Assemblies/cv.pdf"),
        max_scan_chars=SCAN,
    )
    assert "Resume" in [v.value for v in _of(values, Field.DOC_TYPE)]
    assert non_trade_type(values) == "Resume"
    assert csi_outcome(ContentBasis.CONTENT, values) is Outcome.NOT_APPLICABLE
    assert ranked(ContentBasis.CONTENT, values, Field.CSI_DIVISION) == ((), ())
    # The gate never deletes: what it held back stays stored and is served apart.
    assert {"07 54 00", "09 21 16"} <= set(_codes(values))
    assert {v.value for v in withheld(ContentBasis.CONTENT, values)} == set(_codes(values))


#: WP-NIX-7c review (2026-12-23): ordinary trade documents whose running text
#: says "experience", "education", "resume" or "policy" are never gated.
_SPEC_HEAD: Final = "SECTION 09 21 16 - GYPSUM BOARD ASSEMBLIES\n"


@pytest.mark.parametrize(
    "tail",
    [
        "1.4 QUALITY ASSURANCE\nInstaller Qualifications: experience of 5 years. "
        "Continuing education credits.",
        "Contractor shall have five years experience. Project: Palm Beach Education Center.",
        "Department of Education project. Installer experience: minimum ten years.",
        "PROPOSAL\nWe propose to furnish drywall.\nProject manager experience: 20 years. "
        "Education: BS.",
        "Submittal 09 21 16\nManufacturer policy statement attached.",
        "SUBCONTRACT AGREEMENT\nSubcontractor shall follow the code of conduct and policies "
        "and procedures.",
        "Work will resume Monday after inspection.",
        "Concrete pour to resume Tuesday.",
    ],
)
def test_a_trade_document_is_never_gated_by_words_in_its_text(tail: str) -> None:
    values = classify(_doc(Passage(1, "page 1", _SPEC_HEAD + tail)), max_scan_chars=SCAN)
    types = [v.value for v in _of(values, Field.DOC_TYPE) if v.method is Method.LEXICAL_RULE]
    assert "Resume" not in types and "Policy" not in types
    assert non_trade_type(values) is None
    assert csi_outcome(ContentBasis.CONTENT, values) is Outcome.EVIDENCED
    answer, _ = ranked(ContentBasis.CONTENT, values, Field.CSI_DIVISION)
    assert [v.value for v in answer] == ["09 21 16"]
    assert withheld(ContentBasis.CONTENT, values) == ()


@pytest.mark.parametrize(
    "text",
    [
        "JANE DOE\nCurriculum Vitae\nProfessional Experience\nEducation\nBS Civil.",
        "Résumé of John Example\nSuperintendent, membrane roofing.",
        "JOHN EXAMPLE\nWORK EXPERIENCE\nForeman, 2010-2020\nEDUCATION:\nTrade school",
    ],
)
def test_a_real_cv_still_gates(text: str) -> None:
    values = classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN)
    assert non_trade_type(values) == "Resume"
    assert csi_outcome(ContentBasis.CONTENT, values) is Outcome.NOT_APPLICABLE


def test_a_cv_with_any_trade_type_is_not_gated() -> None:
    values = classify(_doc(Passage(1, "page 1", "SUBMITTAL NO. 4\n" + CV)), max_scan_chars=SCAN)
    assert {"Resume", "Submittal"} <= {v.value for v in _of(values, Field.DOC_TYPE)}
    assert non_trade_type(values) is None
    assert csi_outcome(ContentBasis.CONTENT, values) is Outcome.EVIDENCED


def test_a_cv_that_prints_a_section_heading_is_not_gated() -> None:
    values = classify(_doc(Passage(1, "page 1", _SPEC_HEAD + CV)), max_scan_chars=SCAN)
    assert non_trade_type(values) is None
    assert "09 21 16" in [
        v.value for v in ranked(ContentBasis.CONTENT, values, Field.CSI_DIVISION)[0]
    ]


def test_a_proposal_with_staff_resumes_keeps_its_trade_codes() -> None:
    text = (
        "PROPOSAL\nWe are pleased to submit our quotation for membrane roofing.\n"
        "Membrane roofing scope.\nKey staff\nExperience: 20 years. Education: B.S.\n"
    )
    values = classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN)
    assert non_trade_type(values) is None
    assert _codes(values) == ["07 54 00"]
    assert csi_outcome(ContentBasis.CONTENT, values) is Outcome.EVIDENCED


def test_a_policy_is_a_non_trade_type() -> None:
    values = classify(
        _doc(Passage(1, "page 1", "EMPLOYEE HANDBOOK\nPolicies and procedures.")),
        max_scan_chars=SCAN,
    )
    assert non_trade_type(values) == "Policy"
    assert csi_outcome(ContentBasis.CONTENT, values) is Outcome.NOT_APPLICABLE


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("CONSTRUCTION COST ESTIMATE\nTotals", "Estimate"),
        ("OPERATION AND MAINTENANCE MANUAL\nPumps", "Manual"),
        ("MANUFACTURER'S WARRANTY\nTwenty years", "Warranty"),
        ("Curriculum Vitae\nJohn Example", "Resume"),
    ],
)
def test_the_new_types_are_read_from_the_title_area(text: str, expected: str) -> None:
    values = classify(_doc(Passage(1, "page 1", text)), max_scan_chars=SCAN)
    assert expected in [
        v.value for v in _of(values, Field.DOC_TYPE) if v.method is Method.LEXICAL_RULE
    ]


# --- 7c: outcomes and ranking: content first, path a hint ------------------------


def test_outcomes_are_explicit() -> None:
    plain = classify(_doc(Passage(1, "page 1", "a note about lunch")), max_scan_chars=SCAN)
    assert type_outcome(ContentBasis.CONTENT, plain) is Outcome.NONE_FOUND
    assert csi_outcome(ContentBasis.CONTENT, plain) is Outcome.NONE_FOUND
    path_only = classify(
        DocumentInput(
            ContentBasis.NO_CONTENT,
            "Synthetic/RFI/Section 07.5400 Membrane Roofing/x.pdf",
            catalog=CATALOG,
        ),
        max_scan_chars=SCAN,
    )
    assert type_outcome(ContentBasis.NO_CONTENT, path_only) is Outcome.PATH_ONLY
    assert csi_outcome(ContentBasis.NO_CONTENT, path_only) is Outcome.PATH_ONLY
    nothing = classify(
        DocumentInput(ContentBasis.NO_CONTENT, "Synthetic/x.pdf", catalog=CATALOG),
        max_scan_chars=SCAN,
    )
    assert type_outcome(ContentBasis.NO_CONTENT, nothing) is Outcome.NO_CONTENT
    assert csi_outcome(ContentBasis.UNSUPPORTED, nothing) is Outcome.NO_CONTENT


def test_content_outranks_path_and_a_path_is_only_a_hint() -> None:
    values = classify(
        _doc(Passage(1, "page 1", "SUBMITTAL NO. 4\nProduct data"), path="Synthetic/RFI/x.pdf"),
        max_scan_chars=SCAN,
    )
    answer, hints = ranked(ContentBasis.CONTENT, values, Field.DOC_TYPE)
    assert [v.value for v in answer] == ["Submittal"]
    assert [v.value for v in hints] == ["RFI"]
    no_content = classify(
        DocumentInput(ContentBasis.NO_CONTENT, "Synthetic/RFI/x.pdf"), max_scan_chars=SCAN
    )
    answer, hints = ranked(ContentBasis.NO_CONTENT, no_content, Field.DOC_TYPE)
    assert answer == () and [v.value for v in hints] == ["RFI"]


def test_ranked_values_are_surest_first_and_unique() -> None:
    def value(
        text: str, confidence: float, method: Method = Method.LEXICAL_RULE
    ) -> ClassifiedValue:
        return ClassifiedValue(
            Field.DOC_TYPE,
            text,
            method,
            confidence,
            Label.ADVISORY,
            "rule_match",
            (Evidence(passage=1, locator="page 1"),),
        )

    values = (value("Proposal", 0.6), value("Submittal", 0.9), value("Proposal", 0.7))
    answer, _ = ranked(ContentBasis.CONTENT, values, Field.DOC_TYPE)
    assert [(v.value, v.confidence) for v in answer] == [("Submittal", 0.9), ("Proposal", 0.7)]


# --- the register record ----------------------------------------------------------


def _row(values: tuple[ClassifiedValue, ...], basis: str | None = "content") -> RegisterRow:
    return RegisterRow(
        drive_id="d",
        root_kind="native",
        root_name="r",
        workspace_id="work",
        path="p/x.pdf",
        size=1,
        version="v",
        sha256="0" * 64,
        observation_state="hashed",
        observation_reason=None,
        extractor_id="pdf",
        extraction_status="staged",
        extraction_reason=None,
        coverage="full",
        pages=1,
        ocr_pages=0,
        chars=10,
        truncated=False,
        gaps=(),
        classification_state="classified",
        classification_status="content_classified",
        model_state="not_requested",
        model_name=None,
        content_basis=basis,
        values=values,
        csi_titles={"07 54 00": "Membrane Roofing", "05 50 00": "Metal Fabrications"},
        summary=None,
        observed_at=None,
    )


def test_the_register_serves_every_type_code_outcome_and_the_outline() -> None:
    values = classify(
        _doc(
            Passage(
                1,
                "page 1",
                "PROPOSAL\nWe are pleased to submit membrane roofing and metal fabrications.",
            ),
            Passage(2, "page 2", "Membrane roofing. Metal fabrications."),
            path="Synthetic/RFI/x.pdf",
        ),
        max_scan_chars=SCAN,
    )
    payload = _row(values).payload()
    classification = payload["classification"]
    assert isinstance(classification, dict)
    assert classification["doc_type"] == "Proposal"
    assert [t["value"] for t in classification["doc_types"]] == ["Proposal"]
    assert classification["doc_type_outcome"] == "evidenced"
    assert classification["doc_type_path_hints"] == ["RFI"]
    codes = {c["value"]: c["title"] for c in classification["csi_codes"]}
    assert codes == {"07 54 00": "Membrane Roofing", "05 50 00": "Metal Fabrications"}
    assert classification["csi_division"] in codes
    assert classification["csi_outcome"] == "evidenced"
    outline = payload["outline"]
    assert isinstance(outline, list)
    assert {"kind": "extent", "text": "pages 1-2 (2)", "locator": "page 1"} in outline
    assert {"kind": "heading", "text": "PROPOSAL", "locator": "page 1"} in outline


def test_a_cv_row_says_not_applicable_and_serves_its_codes_only_as_withheld() -> None:
    values = classify(
        _doc(Passage(1, "page 1", CV), path="Submittals/07.5400 Membrane Roofing/cv.pdf"),
        max_scan_chars=SCAN,
    )
    classification = _row(values).payload()["classification"]
    assert isinstance(classification, dict)
    assert (classification["csi_codes"], classification["csi_division"]) == ([], None)
    assert classification["csi_outcome"] == "not_applicable"
    held = {c["value"]: c["title"] for c in classification["csi_withheld"]}
    assert held["07 54 00"] == "Membrane Roofing" and "09 21 16" in held


def test_an_unclassified_row_serves_no_outcome() -> None:
    row = _row((), basis=None)
    classification = row.payload()["classification"]
    assert isinstance(classification, dict)
    assert classification["doc_type_outcome"] is None and classification["csi_outcome"] is None
    assert row.payload()["outline"] == []


def test_a_stored_value_round_trips_through_its_served_json() -> None:
    [value] = [
        v
        for v in classify(
            _doc(Passage(1, "page 1", "REQUEST FOR INFORMATION")), max_scan_chars=SCAN
        )
        if v.field is Field.DOC_TYPE
    ]
    raw: dict[str, object] = {
        "field": value.field.value,
        "value": value.value,
        "qualifier": value.qualifier,
        "method": value.method.value,
        "confidence": value.confidence,
        "label": value.label.value,
        "uncertainty": value.uncertainty,
        "evidence": [ref.to_json() for ref in value.evidence],
        "rule_id": value.rule_id,
        "rule_version": value.rule_version,
        "prompt_version": None,
        "model_name": None,
    }
    assert value_of(raw) == value
