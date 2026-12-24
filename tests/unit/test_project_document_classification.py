"""WP-PDI-11: the pure native classifier, model parse and selector (PDI-PLAT-22).

Rules first with their ids and versions; content values only from staged
passages with exact locators; no content, no content classification; the model
answer parsed strictly and never trusted beyond the passages it was shown; the
native-versus-legacy selection explainable and never "newest wins". Synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.domain.project_documents.classification import (
    CLASSIFIER_VERSION,
    Candidate,
    ClassificationStatus,
    ClassifiedValue,
    ContentBasis,
    DocumentInput,
    Evidence,
    Field,
    JobRow,
    JobState,
    KnownParty,
    Label,
    Method,
    ModelState,
    Passage,
    backoff,
    basis_of,
    classify,
    input_marker,
    model_due,
    schedule,
    status_of,
)
from my_pa.domain.project_documents.classification_model import (
    PROMPT_VERSION,
    ModelLimits,
    ModelOutputError,
    ShownPassage,
    parse_output,
    select_passages,
    user_prompt,
)
from my_pa.domain.project_documents.classification_selection import LegacyFields, select
from my_pa.domain.project_documents.extraction import JobStatus
from tests.project_document_csi_samples import catalog

CATALOG: Final = catalog()

NOW: Final = datetime(2026, 12, 12, 12, tzinfo=UTC)
PATH: Final = "Synthetic/Mirror/Team/03 Submittals/Acme Steel/RFI-012 rebar.pdf"
HEAD: Final = (
    "REQUEST FOR INFORMATION\nRFI No. 12\nFrom: Acme Steel Supply\n"
    "SECTION 03 21 00 Reinforcing Steel\nDate: 2026-03-04\n"
    "Exclusions: winter heat and hoisting\nTotal $12,500.00"
)
PASSAGES: Final = (
    Passage(1, "page 1", HEAD),
    Passage(2, "page 2", "Rebar rebar rebar spacing spacing detail"),
)
PARTIES: Final = (KnownParty("ent_synthetic01", "Acme Steel Supply"),)


def _doc(basis: ContentBasis = ContentBasis.CONTENT, path: str = PATH) -> DocumentInput:
    return DocumentInput(
        basis, path, PASSAGES if basis is ContentBasis.CONTENT else (), PARTIES, CATALOG
    )


def _by(values: tuple[ClassifiedValue, ...], field: Field, method: Method) -> list[str]:
    return [v.value for v in values if v.field is field and v.method is method]


# --- deterministic rules ------------------------------------------------------------------


def test_content_rules_cite_the_exact_passage_span_with_rule_id_and_version() -> None:
    values = classify(_doc(), max_scan_chars=100_000)
    rfi = next(v for v in values if v.field is Field.DOC_TYPE and v.method is Method.LEXICAL_RULE)
    assert (rfi.value, rfi.rule_id, rfi.rule_version) == ("RFI", "doctype.rfi", "v1")
    ref = rfi.evidence[0]
    assert len(rfi.evidence) <= 3
    assert (ref.passage, ref.locator) == (1, "page 1")
    assert ref.start is not None and ref.end is not None
    assert HEAD[ref.start : ref.end] == ref.quote == "REQUEST FOR INFORMATION"
    # Judgements are advisory; only literal quotes (identifiers, observations) are captured.
    for value in values:
        literal = value.field in (Field.IDENTIFIER, Field.OBSERVATION, Field.OUTLINE)
        assert value.label is (Label.CAPTURED if literal else Label.ADVISORY)
    assert _by(values, Field.VENDOR, Method.LEXICAL_RULE) == ["Acme Steel Supply"]
    assert "03 21 00" in _by(values, Field.CSI_DIVISION, Method.LEXICAL_RULE)
    assert "12" in _by(values, Field.IDENTIFIER, Method.LEXICAL_RULE)
    assert status_of(ContentBasis.CONTENT, values) is ClassificationStatus.CONTENT_CLASSIFIED


def test_trade_is_only_classified_when_evidenced() -> None:
    plain = DocumentInput(ContentBasis.CONTENT, "Synthetic/x.pdf", (Passage(1, "page 1", "x y"),))
    values = classify(plain, max_scan_chars=1000)
    assert not [v for v in values if v.field is Field.CSI_DIVISION]
    assert status_of(ContentBasis.CONTENT, values) is ClassificationStatus.UNRESOLVED


def test_no_content_is_never_content_classified_even_with_passages_offered() -> None:
    offered = DocumentInput(ContentBasis.NO_CONTENT, PATH, PASSAGES, PARTIES)
    values = classify(offered, max_scan_chars=100_000)
    assert values
    assert {v.method for v in values} == {Method.PATH_METADATA}
    assert status_of(ContentBasis.NO_CONTENT, values) is ClassificationStatus.PATH_FALLBACK
    assert status_of(ContentBasis.NO_CONTENT, ()) is ClassificationStatus.UNRESOLVED
    assert status_of(ContentBasis.UNSUPPORTED, values) is ClassificationStatus.UNSUPPORTED


def test_path_values_alone_never_make_a_content_document_content_classified() -> None:
    values = classify(_doc(ContentBasis.NO_CONTENT), max_scan_chars=1000)
    assert values and {v.method for v in values} == {Method.PATH_METADATA}
    assert status_of(ContentBasis.CONTENT, values) is ClassificationStatus.UNRESOLVED


def test_path_values_carry_the_path_and_segment_they_were_read_from() -> None:
    values = classify(_doc(ContentBasis.NO_CONTENT), max_scan_chars=1000)
    for value in values:
        [ref] = value.evidence
        assert ref.path == PATH
        assert ref.segment and ref.segment in PATH
        assert value.confidence <= 0.5


def test_the_scan_is_bounded() -> None:
    long = DocumentInput(
        ContentBasis.CONTENT,
        "Synthetic/x.pdf",
        (Passage(1, "page 1", "filler " * 100), Passage(2, "page 2", "REQUEST FOR INFORMATION")),
    )
    unbounded = classify(long, max_scan_chars=100_000)
    bounded = classify(long, max_scan_chars=50)
    assert any(ref.passage == 2 for v in unbounded for ref in v.evidence)
    rules = [v for v in bounded if v.field is not Field.OUTLINE]
    assert all(ref.passage != 2 for v in rules for ref in v.evidence)
    # WP-NIX-7a: the outline is the whole document's, past the rules' scan bound.
    outline = [v for v in bounded if v.field is Field.OUTLINE]
    assert any(ref.passage == 2 for v in outline for ref in v.evidence)


def test_a_value_needs_evidence_and_a_bounded_confidence() -> None:
    with pytest.raises(ValueError, match="evidence"):
        ClassifiedValue(Field.DOC_TYPE, "RFI", Method.LEXICAL_RULE, 0.9, Label.ADVISORY, "x", ())
    with pytest.raises(ValueError, match="confidence"):
        ClassifiedValue(
            Field.DOC_TYPE, "RFI", Method.LEXICAL_RULE, 1.2, Label.ADVISORY, "x", (Evidence(1),)
        )


def test_the_input_marker_follows_the_staged_attempt() -> None:
    assert basis_of(JobStatus.UNSUPPORTED, 0) is ContentBasis.UNSUPPORTED
    assert basis_of(JobStatus.DEFERRED, 0) is ContentBasis.NO_CONTENT
    assert basis_of(JobStatus.PARTIAL, 3) is ContentBasis.CONTENT
    assert input_marker(JobStatus.STAGED, 4, 2) == "content:2"
    assert input_marker(JobStatus.FAILED, 0, None) == "no_content:0"


# --- the model stage ------------------------------------------------------------------------


def _shown() -> tuple:  # type: ignore[type-arg]
    return select_passages(PASSAGES, {2: 1}, ModelLimits(first_passages=1, max_passages=2))


def _answer(**overrides: object) -> dict[str, object]:
    answer: dict[str, object] = {
        "doc_type": {"value": "RFI", "evidence": ["P1"], "confidence": "high"},
        "csi_division": {"value": None, "evidence": [], "confidence": "low"},
        "vendor": {"value": "Acme Steel Supply", "evidence": ["P1"], "confidence": "medium"},
        "roles": [],
        "identifiers": [{"kind": "rfi_number", "value": "12", "evidence": ["P1"]}],
        "keywords": [{"value": "rebar", "evidence": ["P2"]}],
        "summary": {"text": "A synthetic RFI about rebar.", "evidence": ["P1"]},
    }
    answer.update(overrides)
    return answer


def test_the_model_input_is_bounded_and_labelled() -> None:
    passages = tuple(Passage(i, f"page {i}", "x" * 4000) for i in range(1, 20))
    shown = select_passages(passages, {10: 5, 12: 1}, ModelLimits())
    assert len(shown) <= 6
    assert sum(len(p.text) for p in shown) <= 6000
    assert all(len(p.text) <= 1500 for p in shown)
    assert [p.label for p in shown] == [f"P{i}" for i in range(1, len(shown) + 1)]
    assert 10 in {p.ordinal for p in shown}
    assert "[P1] (page 1)" in user_prompt(shown)


def test_the_model_answer_keeps_only_values_cited_to_shown_passages() -> None:
    parsed = parse_output(_answer(), _shown(), model="synthetic-judge")
    kept = {(v.field, v.value) for v in parsed.values}
    assert (Field.DOC_TYPE, "RFI") in kept
    assert (Field.VENDOR, "Acme Steel Supply") in kept
    assert (Field.KEYWORD, "rebar") in kept
    for value in parsed.values:
        assert value.method is Method.LOCAL_MODEL
        assert value.prompt_version == PROMPT_VERSION
        assert value.model == "synthetic-judge"
        assert value.label is Label.ADVISORY
        assert all(ref.passage in (1, 2) and ref.locator for ref in value.evidence)


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"keywords": [{"value": "rebar", "evidence": ["P9"]}]}, "unshown_ref"),
        ({"keywords": [{"value": "rebar", "evidence": []}]}, "unevidenced"),
        (
            {"vendor": {"value": "Other Co", "evidence": ["P1"], "confidence": "high"}},
            "not_in_evidence",
        ),
        (
            {"doc_type": {"value": "Poem", "evidence": ["P1"], "confidence": "high"}},
            "not_in_vocabulary",
        ),
        (
            {"summary": {"text": "The submittal is approved by the owner.", "evidence": ["P1"]}},
            "assertion_refused",
        ),
    ],
    ids=["unshown", "unevidenced", "not_in_text", "vocabulary", "approval"],
)
def test_the_model_answer_drops_what_it_cannot_evidence(
    override: dict[str, object], code: str
) -> None:
    parsed = parse_output(_answer(**override), _shown(), model="synthetic-judge")
    assert parsed.dropped.get(code, 0) >= 1


@pytest.mark.parametrize(
    "output",
    [
        {"doc_type": "RFI"},
        {**_answer(), "extra": 1},
        _answer(doc_type={"value": 3, "evidence": ["P1"], "confidence": "high"}),
        _answer(doc_type={"value": "RFI", "evidence": ["P1"], "confidence": "sure"}),
    ],
    ids=["missing_keys", "extra_key", "wrong_type", "bad_confidence"],
)
def test_an_answer_outside_the_schema_is_refused_whole(output: dict[str, object]) -> None:
    with pytest.raises(ModelOutputError):
        parse_output(output, _shown(), model="synthetic-judge")


def test_the_model_stage_is_due_only_when_on_for_content_and_on_schedule() -> None:
    current = (PROMPT_VERSION, "judge")

    def due(**kw: object) -> bool:
        args: dict[str, object] = {
            "enabled": True,
            "basis": ContentBasis.CONTENT,
            "state": ModelState.NOT_REQUESTED,
            "next_attempt_at": None,
            "recorded": current,
            "current": current,
            "now": NOW,
        }
        args.update(kw)
        return model_due(**args)  # type: ignore[arg-type]

    assert due()
    assert not due(enabled=False)
    assert not due(basis=ContentBasis.NO_CONTENT)
    assert not due(state=ModelState.RETRY, next_attempt_at=NOW + timedelta(minutes=1))
    assert due(state=ModelState.RETRY, next_attempt_at=NOW)
    assert not due(state=ModelState.DONE)
    assert not due(state=ModelState.BAD_OUTPUT)
    assert due(state=ModelState.DONE, recorded=("pdi-classify-prompt-v0", "judge"))
    assert due(state=ModelState.EXHAUSTED, recorded=(PROMPT_VERSION, "other"))
    assert backoff(1, NOW) - NOW == timedelta(minutes=15)
    assert backoff(30, NOW) - NOW == timedelta(hours=24)


# --- scheduling -------------------------------------------------------------------------------


def _candidate(n: int, drive: str, *, verified: bool, failures: int = 0) -> Candidate:
    key = ("prj_synthetic01", f"{n:064x}", "pdf", "pdi-pdf-v1", "pdi-native", CLASSIFIER_VERSION)
    return Candidate(
        key=key,
        job=JobRow(key, JobState.ELIGIBLE, "content:1", failures=failures),
        deterministic=True,
        model=False,
        extraction_status=JobStatus.STAGED,
        extraction_passages=1,
        drive_id=drive,
        path=f"Synthetic/{n}.pdf",
        verified=verified,
        fresh=True,
        seen_at=NOW,
    )


def test_verified_first_fresh_before_retries_and_round_robin_across_libraries() -> None:
    ordered = schedule(
        [
            _candidate(1, "b!a", verified=False),
            _candidate(2, "b!a", verified=True, failures=1),
            _candidate(3, "b!a", verified=True),
            _candidate(4, "b!a", verified=True),
            _candidate(5, "b!b", verified=True),
        ]
    )
    assert [int(c.key[1], 16) for c in ordered] == [3, 5, 4, 2, 1]


# --- selection ---------------------------------------------------------------------------------


def _native(field: Field, value: str, method: Method, confidence: float = 0.9) -> ClassifiedValue:
    if method is Method.PATH_METADATA:
        ref = Evidence(path=PATH, segment="03 Submittals")
    else:
        ref = Evidence(passage=1, locator="page 1", start=0, end=3, quote=value)
    return ClassifiedValue(
        field,
        value,
        method,
        confidence,
        Label.ADVISORY,
        "rule_match",
        (ref,),
        rule_id="r" if method is not Method.LOCAL_MODEL else None,
        rule_version=CLASSIFIER_VERSION if method is not Method.LOCAL_MODEL else None,
        prompt_version=PROMPT_VERSION if method is Method.LOCAL_MODEL else None,
        model="judge" if method is Method.LOCAL_MODEL else None,
    )


def _legacy(method: str = "content_llm", **fields: str) -> LegacyFields:
    base: dict[str, str | None] = {
        "doc_type": "Submittal",
        "csi_division": None,
        "vendor": None,
        "keywords": "steel",
        "summary": "A legacy summary.",
    }
    base.update(fields)
    return LegacyFields(method=method, confidence="high", **base)  # type: ignore[arg-type]


def test_evidenced_native_content_outranks_legacy_and_keeps_the_conflict_visible() -> None:
    result = select(
        legacy=_legacy(),
        native=[_native(Field.DOC_TYPE, "RFI", Method.LEXICAL_RULE)],
        bound_path=PATH,
    )
    doc_type = result.fields["doc_type"]
    assert doc_type is not None
    assert doc_type.selected["origin"] == "native"
    assert doc_type.selected["evidence_quality"] == "content_rule"
    assert doc_type.uncertainty == "competing_values"
    [legacy] = doc_type.competing
    assert (legacy["origin"], legacy["value"], legacy["agrees"]) == ("legacy", "Submittal", False)
    # The legacy summary stands: nothing native competes; nothing is concatenated.
    summary = result.fields["summary"]
    assert summary is not None and summary.selected["value"] == "A legacy summary."


def test_legacy_content_outranks_a_native_path_value_without_uncertainty() -> None:
    result = select(
        legacy=_legacy(),
        native=[_native(Field.DOC_TYPE, "RFI", Method.PATH_METADATA, 0.4)],
        bound_path=PATH,
    )
    doc_type = result.fields["doc_type"]
    assert doc_type is not None
    assert doc_type.selected["origin"] == "legacy"
    assert doc_type.uncertainty is None
    assert doc_type.competing[0]["agrees"] is False


def test_a_path_value_from_another_copys_path_and_non_contract_fields_are_not_selected() -> None:
    result = select(
        legacy=None,
        native=[
            _native(Field.DOC_TYPE, "Submittal", Method.PATH_METADATA, 0.4),
            _native(Field.IDENTIFIER, "12", Method.LEXICAL_RULE),
        ],
        bound_path="Synthetic/Mirror/Team/elsewhere.pdf",
    )
    assert result.fields["doc_type"] is None
    assert result.not_selected == {"native_only": 1, "path_mismatch": 1}


def test_a_legacy_path_fallback_summary_is_never_evidence() -> None:
    result = select(legacy=_legacy("path_fallback"), native=None, bound_path=None)
    assert result.fields["summary"] is None
    doc_type = result.fields["doc_type"]
    assert doc_type is not None and doc_type.selected["evidence_quality"] == "legacy_path_fallback"


def test_keywords_select_one_origins_list_and_never_merge() -> None:
    result = select(
        legacy=_legacy(keywords="steel; concrete"),
        native=[
            _native(Field.KEYWORD, "rebar", Method.LEXICAL_RULE, 0.4),
            _native(Field.KEYWORD, "spacing", Method.LEXICAL_RULE, 0.4),
        ],
        bound_path=PATH,
    )
    keywords = result.fields["keywords"]
    assert keywords is not None
    assert keywords.selected["value"] == ["rebar", "spacing"]
    assert keywords.competing[0]["value"] == ["steel", "concrete"]
    assert keywords.uncertainty is None


def test_the_selection_is_order_independent() -> None:
    values = [
        _native(Field.DOC_TYPE, "RFI", Method.LEXICAL_RULE, 0.9),
        _native(Field.DOC_TYPE, "Submittal", Method.LEXICAL_RULE, 0.9),
        _native(Field.DOC_TYPE, "Proposal", Method.LOCAL_MODEL, 0.8),
    ]
    first = select(legacy=None, native=values, bound_path=PATH)
    second = select(legacy=None, native=list(reversed(values)), bound_path=PATH)
    assert first == second
    doc_type = first.fields["doc_type"]
    assert doc_type is not None
    assert doc_type.selected["value"] == "RFI"
    assert doc_type.uncertainty == "competing_values"


def test_a_legacy_keyword_string_agrees_with_the_same_native_list() -> None:
    result = select(
        legacy=_legacy(keywords="Rebar; SPACING"),
        native=[
            _native(Field.KEYWORD, "rebar", Method.LEXICAL_RULE, 0.4),
            _native(Field.KEYWORD, "spacing", Method.LEXICAL_RULE, 0.4),
        ],
        bound_path=PATH,
    )
    keywords = result.fields["keywords"]
    assert keywords is not None
    [legacy] = keywords.competing
    assert legacy["value"] == ["Rebar", "SPACING"]
    assert legacy["agrees"] is True
    assert keywords.uncertainty is None


# --- model evidence is token-bounded (cycle 2) --------------------------------------------


def _one(text: str) -> tuple[ShownPassage, ...]:
    return (ShownPassage("P1", 1, "page 1", text),)


def _only(**override: object) -> dict[str, object]:
    empty: dict[str, object] = {
        "doc_type": {"value": None, "evidence": [], "confidence": "low"},
        "csi_division": {"value": None, "evidence": [], "confidence": "low"},
        "vendor": {"value": None, "evidence": [], "confidence": "low"},
        "roles": [],
        "identifiers": [],
        "keywords": [],
        "summary": {"text": None, "evidence": []},
    }
    empty.update(override)
    return empty


def _csi(value: str) -> dict[str, object]:
    return _only(csi_division={"value": value, "evidence": ["P1"], "confidence": "high"})


def test_a_csi_division_is_never_read_out_of_a_date_or_an_amount() -> None:
    shown = _one("Issued 09/14/2026, total $1,509.00, call 555-0909")
    parsed = parse_output(_csi("09"), shown, model="judge", catalog=CATALOG)
    assert parsed.values == ()
    assert parsed.dropped == {"not_in_evidence": 1}
    kept = parse_output(_csi("09"), _one("SECTION 09 - FINISHES"), model="judge", catalog=CATALOG)
    [value] = kept.values
    # WP-NIX-5: a division is its catalog code.
    assert (value.value, value.evidence[0].quote) == ("09 00 00", "SECTION 09")
    full = parse_output(
        _csi("09 21 16"), _one("Refer to 09 21 16 gypsum board"), model="judge", catalog=CATALOG
    )
    [value] = full.values
    assert value.evidence[0].quote == "09 21 16"
    inside = parse_output(_csi("09 21 16"), _one("Ref 1092116 4"), model="judge", catalog=CATALOG)
    assert inside.values == ()


def _identifier(kind: str, value: str) -> dict[str, object]:
    return _only(identifiers=[{"kind": kind, "value": value, "evidence": ["P1"]}])


def test_a_short_identifier_needs_its_own_cue_and_whole_tokens() -> None:
    assert (
        parse_output(_identifier("revision", "1"), _one("Rev. 12 of 2021"), model="j").values == ()
    )
    assert parse_output(_identifier("revision", "1"), _one("Page 1 of 3"), model="j").values == ()
    [kept] = parse_output(
        _identifier("revision", "1"), _one("Sheet A-101 Rev. 1"), model="j"
    ).values
    assert kept.evidence[0].quote == "1"
    assert kept.evidence[0].start == len("Sheet A-101 Rev. ")


def test_a_keyword_must_be_a_whole_word_of_at_least_three_letters() -> None:
    def keyword(value: str, text: str) -> tuple[ClassifiedValue, ...]:
        answer = _only(keywords=[{"value": value, "evidence": ["P1"]}])
        return parse_output(answer, _one(text), model="judge").values

    assert keyword("ing", "shop drawing review") == ()
    assert keyword("ste", "structural steel") == ()
    assert keyword("ab", "Rev. ab") == ()  # under three characters, even after a cue
    assert keyword("123", "123 456 123") == ()  # no letter
    assert [v.value for v in keyword("steel", "Structural STEEL framing")] == ["steel"]


def test_a_literal_span_is_exact_where_case_folding_changes_length() -> None:
    text = "Straße Großbau: Acme Steel Supply"
    answer = _only(vendor={"value": "acme steel supply", "evidence": ["P1"], "confidence": "high"})
    [value] = parse_output(answer, _one(text), model="judge").values
    ref = value.evidence[0]
    assert ref.start is not None and ref.end is not None
    assert text[ref.start : ref.end] == ref.quote == "Acme Steel Supply"


@pytest.mark.parametrize("confidence", [["high"], {"x": 1}, 0.8, None])
def test_a_non_text_confidence_is_refused_whole(confidence: object) -> None:
    answer = _only(doc_type={"value": "RFI", "evidence": ["P1"], "confidence": confidence})
    with pytest.raises(ModelOutputError):
        parse_output(answer, _one("REQUEST FOR INFORMATION"), model="judge")
