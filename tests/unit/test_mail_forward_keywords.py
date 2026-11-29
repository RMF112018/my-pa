"""FAST: the forward-note keyword list `mail_forward_keywords_v1` (D0 section 2; ruling Q6)."""

from __future__ import annotations

import pytest

from my_pa.domain.communications.forward_keywords import (
    FOR_ACTION_PHRASES,
    FOR_REFERENCE_PHRASES,
    FORWARD_KEYWORDS_VERSION,
    ForwardClass,
    classify_forward_note,
)


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        ("FYI", ForwardClass.FOR_REFERENCE),
        ("fyi.", ForwardClass.FOR_REFERENCE),
        ("F.Y.I. below", ForwardClass.FOR_REFERENCE),
        ("fyit", ForwardClass.NONE),  # a word boundary, not a substring
        ("xfyi", ForwardClass.NONE),
        ("Please\n\t  HANDLE", ForwardClass.FOR_ACTION),  # case-folded, whitespace runs
        ("no action needed", ForwardClass.FOR_REFERENCE),  # consumes its "action needed"
        ("No   action\nrequired here", ForwardClass.FOR_REFERENCE),
        ("action needed", ForwardClass.FOR_ACTION),
        ("our action plan", ForwardClass.NONE),  # bare "action" is excluded
        ("legal action", ForwardClass.NONE),
        ("FYA", ForwardClass.NONE),  # excluded as ambiguous
        ("for your review", ForwardClass.FOR_ACTION),
        ("heads up -- for the record", ForwardClass.FOR_REFERENCE),
        ("", ForwardClass.NONE),
        ("Straße FYI", ForwardClass.FOR_REFERENCE),
    ],
)
def test_classes(note: str, expected: ForwardClass) -> None:
    assert classify_forward_note(note).forward_class is expected


def test_a_tie_goes_to_action_and_reports_both_classes() -> None:
    match = classify_forward_note("FYI, but please approve")
    assert match.forward_class is ForwardClass.FOR_ACTION
    assert match.matched_action and match.matched_reference and match.tie


def test_the_published_list_is_closed_and_disjoint() -> None:
    assert FORWARD_KEYWORDS_VERSION == "mail_forward_keywords_v1"
    assert len(FOR_REFERENCE_PHRASES) == 16
    assert len(FOR_ACTION_PHRASES) == 27
    assert not set(FOR_REFERENCE_PHRASES) & set(FOR_ACTION_PHRASES)
    assert "action" not in FOR_ACTION_PHRASES
    assert "fya" not in FOR_ACTION_PHRASES + FOR_REFERENCE_PHRASES
    for phrase in FOR_REFERENCE_PHRASES:
        assert classify_forward_note(phrase).forward_class is ForwardClass.FOR_REFERENCE
    for phrase in FOR_ACTION_PHRASES:
        assert classify_forward_note(phrase).forward_class is ForwardClass.FOR_ACTION
