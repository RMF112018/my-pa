"""WP-PDI-16: the construction lexicon and its expansion rule (synthetic queries only)."""

from __future__ import annotations

import pytest

from my_pa.domain.project_documents.lexicon import (
    LEXICON_VERSION,
    MAX_GROUP_FORMS,
    TERMS,
    expand,
)
from my_pa.domain.project_documents.reads import MatchMode, parse_query


def _forms(query: str) -> list[set[tuple[str, ...]]]:
    return [set(group.forms) for group in parse_query(query).groups]


def test_the_lexicon_is_versioned_and_every_entry_is_lower_case_tokens() -> None:
    assert LEXICON_VERSION == "pdi-lexicon-v1"
    for term in TERMS:
        for form in term.forms:
            assert all(token.isalnum() and token == token.lower() for token in form), form
        for short in term.abbreviations:
            assert short.isalnum() and short == short.lower()


@pytest.mark.parametrize("query", ["E-101", "E101", "E 101", "e-101"])
def test_sheet_numbers_are_one_group_in_every_spelling(query: str) -> None:
    (forms,) = _forms(query)
    assert {("e", "101"), ("e101",)} <= forms


@pytest.mark.parametrize("query", ["03 30 00", "03-30-00", "033000", "03.30.00"])
def test_csi_sections_are_one_group_in_every_spelling(query: str) -> None:
    (forms,) = _forms(query)
    assert {("03", "30", "00"), ("033000",)} <= forms


@pytest.mark.parametrize("query", ["Rev 3", "Rev. 3", "revision 3", "R3", "rev3"])
def test_revision_tokens_are_one_group_in_every_spelling(query: str) -> None:
    (forms,) = _forms(query)
    assert {("rev", "3"), ("revision", "3"), ("rev3",), ("r3",)} <= forms


def test_letter_revisions_have_no_bare_r_form() -> None:
    (forms,) = _forms("rev. C")
    assert ("rev", "c") in forms and ("rc",) not in forms


@pytest.mark.parametrize("query", ["RFI-012", "RFI 12", "rfi012"])
def test_numbered_documents_match_bare_and_padded_numbers(query: str) -> None:
    (forms,) = _forms(query)
    assert {("rfi", "012"), ("rfi", "12")} <= forms


def test_synonyms_and_abbreviations_expand_inside_one_group() -> None:
    (geotech,) = _forms("geotech")
    assert ("geotechnical",) in geotech
    (mep,) = _forms("MEP")
    assert ("mechanical", "electrical", "plumbing") in mep
    (rfi,) = _forms("RFI")
    assert ("request", "for", "information") in rfi
    (gmp,) = _forms("guaranteed maximum price")
    assert ("gmp",) in gmp


def test_an_ambiguous_abbreviation_is_expanded_from_never_to() -> None:
    (from_short,) = _forms("CO")
    assert ("change", "order") in from_short
    (from_long,) = _forms("change order")
    assert ("co",) not in from_long


def test_expansion_never_turns_and_into_or() -> None:
    parsed = parse_query("geotech E-101 dewatering")
    # Three conjuncts, each with its own alternatives; nothing moves across groups.
    assert [group.tokens for group in parsed.required] == [
        ("geotech",),
        ("e", "101"),
        ("dewatering",),
    ]
    for group in parsed.groups:
        assert len(group.forms) <= MAX_GROUP_FORMS


def test_a_merge_never_loosens_the_subject_groups() -> None:
    # "order" is a subject; merged with the role word "change" it stays required.
    parsed = parse_query("change order electrical")
    assert parsed.ranking_only == ()
    assert ("change", "order") in [group.tokens for group in parsed.required]
    # Role words that are no lexicon unit keep ranking only, as before.
    assert [group.tokens for group in parse_query("electrical bid").ranking_only] == [("bid",)]
    strict = parse_query("electrical bid", MatchMode.ALL)
    assert strict.ranking_only == ()


def test_expand_bounds_every_group() -> None:
    for expansion in expand([("rfi",), ("12",)]):
        assert expansion.forms[0] == expansion.tokens
        assert len(expansion.forms) <= MAX_GROUP_FORMS


def test_a_group_never_holds_more_than_the_form_bound() -> None:
    from my_pa.domain.project_documents.lexicon import _bounded

    forms = [(f"form{n}",) for n in range(20)]
    bounded = _bounded(("own",), forms)
    assert len(bounded) == MAX_GROUP_FORMS and bounded[0] == ("own",)
