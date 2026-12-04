"""WP-CSIG: the constraint signal matcher, pure and database-free.

The cases are synthetic but shaped like the real log: permits, design issuances,
a GMP agreement, a site wall. What is pinned is what each kind of evidence is
worth, that a common word never decides a match, that nothing is recorded below
the threshold, and that the output holds closed reason codes and never text.
"""

from __future__ import annotations

import pytest

from my_pa.domain.project_controls.signals import (
    CANDIDATE_SCORE,
    DIGEST_CONSTRAINT_LIMIT,
    MATCH_THRESHOLD,
    RULE_VERSION,
    ConstraintFacts,
    SignalHit,
    SignalReason,
    apply_thread_carry,
    build_profiles,
    reads_like_a_constraint,
    score_item,
    without_digest_noise,
)

TRAILER = ConstraintFacts(
    "cst_trailer0000000000000001",
    "PRMT.03",
    "Construction Trailer Permit",
    reference="BPC-2026-01107 REV 1",
    item_numbers=("1.03",),
)
FENCE = ConstraintFacts("cst_fence00000000000000001", "PRMT.05", "Temp Fence Permit")
GMP = ConstraintFacts("cst_gmp000000000000000000001", "SITE.13", "GMP Agreement")
WALL = ConstraintFacts(
    "cst_wall0000000000000000001", "DSGN.04", "North Road Retaining Wall Fall Protection"
)
CD100 = ConstraintFacts("cst_cd10000000000000000001", "DSGN.16", "100% CD Issuance")
CD90 = ConstraintFacts("cst_cd90000000000000000001", "DSGN.02", "90% CD Issuance")
ALL = (TRAILER, FENCE, GMP, WALL, CD100, CD90)
PROFILES = build_profiles(ALL)


def _hits(subject: str | None, body: str | None = None) -> dict[str, SignalHit]:
    return {hit.constraint_id: hit for hit in score_item(PROFILES, subject=subject, body=body)}


def test_the_rule_version_names_these_rules() -> None:
    assert RULE_VERSION == "constraint_signal_v2"


# --- each kind of evidence ----------------------------------------------------


def test_a_cited_code_is_the_strongest_evidence() -> None:
    hit = _hits("Question on PRMT.03 status")[TRAILER.constraint_id]
    assert SignalReason.CODE_CITED in hit.reasons
    assert hit.score >= 90


def test_a_log_item_number_counts_only_when_written_as_an_item() -> None:
    assert TRAILER.constraint_id in _hits(None, "Please update item 1.03 before Friday")
    assert TRAILER.constraint_id in _hits(None, "see #1.03 in the log")
    # A bare number in a figure or a price is not an item reference.
    assert TRAILER.constraint_id not in _hits(None, "The total came to 1.03 million")


def test_a_permit_number_in_the_reference_matches_across_spacing() -> None:
    for text in ("BPC-2026-01107 is approved", "bpc 2026 01107 approved", "BPC_2026_01107."):
        hit = _hits(None, text)[TRAILER.constraint_id]
        assert SignalReason.REFERENCE in hit.reasons, text
        assert hit.score >= 85


def test_a_permit_number_does_not_match_inside_a_longer_number() -> None:
    assert TRAILER.constraint_id not in _hits(None, "ref BPC-2026-011077 was issued")


def test_the_whole_title_is_a_phrase_match_and_a_subject_hit_strengthens_it() -> None:
    body = _hits(None, "Following up on the Construction Trailer Permit this week")
    assert SignalReason.TITLE_PHRASE in body[TRAILER.constraint_id].reasons
    assert SignalReason.IN_SUBJECT not in body[TRAILER.constraint_id].reasons
    subject = _hits("Construction Trailer Permit", "any update?")
    assert SignalReason.IN_SUBJECT in subject[TRAILER.constraint_id].reasons
    assert subject[TRAILER.constraint_id].score > body[TRAILER.constraint_id].score


def test_most_of_the_distinctive_words_match_without_the_phrase() -> None:
    hit = _hits(None, "The retaining wall on North Road still needs fall protection")[
        WALL.constraint_id
    ]
    assert SignalReason.TITLE_WORDS in hit.reasons
    assert MATCH_THRESHOLD <= hit.score <= 100


# --- what must not match --------------------------------------------------------


def test_a_common_word_never_decides_a_match() -> None:
    """`permit` is in two titles and `issuance` in two: neither is distinctive alone."""
    assert not _hits("Permit", "We need a permit and a permit fee")
    assert not _hits("Issuance schedule", "issuance issuance")


def test_one_distinctive_word_is_not_enough() -> None:
    assert not _hits(None, "Is the wall painted yet")


def test_similar_titles_stay_apart() -> None:
    """`90% CD Issuance` and `100% CD Issuance` differ only by the number."""
    assert CD90.constraint_id in _hits("90% CD Issuance update")
    assert CD100.constraint_id not in _hits("90% CD Issuance update")
    assert CD100.constraint_id in _hits("100% CD Issuance update")


def test_unrelated_text_matches_nothing() -> None:
    assert _hits("Lunch on Thursday?", "Pizza at noon, bring your own drinks") == {}
    assert _hits(None, None) == {}


def test_a_short_title_is_not_matched_as_a_loose_phrase() -> None:
    """A short title can only match through its words or a code, never a substring."""
    assert GMP.constraint_id not in _hits(None, "the gmpa agreement was circulated")


# --- shape of the answer --------------------------------------------------------


def test_hits_are_ordered_strongest_first_and_hold_codes_not_text() -> None:
    hits = score_item(
        PROFILES, subject="PRMT.03 and Temp Fence Permit", body="Temp Fence Permit status"
    )
    assert [hit.score for hit in hits] == sorted((hit.score for hit in hits), reverse=True)
    for hit in hits:
        assert all(isinstance(reason, SignalReason) for reason in hit.reasons)
        assert hit.score >= MATCH_THRESHOLD
        assert "permit" not in repr(hit.reasons).lower().replace("title_phrase", "")


def test_the_matcher_is_deterministic() -> None:
    first = score_item(PROFILES, subject="PRMT.03", body="Temp Fence Permit and 90% CD Issuance")
    second = score_item(PROFILES, subject="PRMT.03", body="Temp Fence Permit and 90% CD Issuance")
    assert first == second


def test_only_the_scanned_prefix_of_a_huge_body_is_read() -> None:
    padding = "x " * 150_000
    assert TRAILER.constraint_id not in _hits(None, padding + "PRMT.03")


# --- thread carry -----------------------------------------------------------------


def test_a_strong_match_carries_to_a_silent_reply() -> None:
    carried = apply_thread_carry((), {TRAILER.constraint_id: 90, FENCE.constraint_id: 60})
    assert [hit.constraint_id for hit in carried] == [TRAILER.constraint_id]
    assert carried[0].reasons == (SignalReason.THREAD_CARRY,)
    assert MATCH_THRESHOLD <= carried[0].score < 75


def test_carry_never_replaces_what_the_item_earned_itself() -> None:
    own = (SignalHit(TRAILER.constraint_id, 90, (SignalReason.CODE_CITED,)),)
    assert apply_thread_carry(own, {TRAILER.constraint_id: 90}) == own


# --- candidates -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "body", "expected"),
    [
        ("RFI 22 - stair rail", None, True),
        ("Conduit routing", "This is delayed and still outstanding", True),
        ("Conduit routing", "This is delayed", False),
        ("Lunch", "Pizza at noon", False),
        (None, None, False),
    ],
)
def test_an_item_reads_like_a_constraint_on_two_blocker_phrases_or_one_in_the_subject(
    subject: str | None, body: str | None, expected: bool
) -> None:
    assert reads_like_a_constraint(subject, body) is expected


def test_a_candidate_scores_below_every_match() -> None:
    assert CANDIDATE_SCORE < MATCH_THRESHOLD


# --- v2: precision ---------------------------------------------------------------------


def test_two_distinctive_words_in_the_body_are_not_enough() -> None:
    """Three words, or two both in the subject: a loose pair of common words is noise."""
    facts = (
        ConstraintFacts("cst_owner000000000000001", "SITE.01", "Owner Schedule Comments"),
        ConstraintFacts("cst_other000000000000001", "SITE.02", "Fence Layout Drawing"),
    )
    profiles = build_profiles(facts)
    body_only = score_item(profiles, subject="Weekly note", body="Owner sent schedule updates.")
    assert body_only == ()
    three = score_item(
        profiles, subject="Weekly note", body="Owner schedule comments are attached."
    )
    assert [hit.constraint_id for hit in three] == ["cst_owner000000000000001"]
    in_subject = score_item(profiles, subject="Owner schedule", body="see attached")
    assert [hit.constraint_id for hit in in_subject] == ["cst_owner000000000000001"]


def test_only_the_first_line_of_a_description_is_the_title() -> None:
    """A second line (a permit number, a revision note) is not part of the title."""
    facts = (
        ConstraintFacts(
            "cst_fence00000000000000001",
            "PRMT.05",
            "Temp Fence Permit\nBPC-2026-02032 REV 2 resubmitted",
        ),
    )
    profile = build_profiles(facts)
    assert score_item(profile, subject=None, body="the resubmitted rev 2 arrived") == ()
    assert score_item(profile, subject=None, body="the Temp Fence Permit arrived")


def _title_hit(constraint_id: str, score: int = 75) -> SignalHit:
    return SignalHit(constraint_id, score, (SignalReason.TITLE_PHRASE,))


def test_a_message_naming_many_constraints_on_title_alone_is_a_digest() -> None:
    hits = tuple(_title_hit(f"cst_digest{n:018d}") for n in range(DIGEST_CONSTRAINT_LIMIT))
    kept, dropped = without_digest_noise(hits)
    assert kept == ()
    assert dropped == DIGEST_CONSTRAINT_LIMIT


def test_fewer_than_the_limit_is_not_a_digest() -> None:
    hits = tuple(_title_hit(f"cst_digest{n:018d}") for n in range(DIGEST_CONSTRAINT_LIMIT - 1))
    assert without_digest_noise(hits) == (hits, 0)


def test_a_cited_code_or_reference_survives_a_digest() -> None:
    cited = SignalHit("cst_cited0000000000000001", 90, (SignalReason.CODE_CITED,))
    referenced = SignalHit(
        "cst_ref00000000000000000001", 85, (SignalReason.REFERENCE, SignalReason.TITLE_PHRASE)
    )
    titles = tuple(_title_hit(f"cst_digest{n:018d}") for n in range(DIGEST_CONSTRAINT_LIMIT))
    kept, dropped = without_digest_noise((cited, referenced, *titles))
    assert set(kept) == {cited, referenced}
    assert dropped == DIGEST_CONSTRAINT_LIMIT
