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
    ConstraintProfile,
    SignalHit,
    SignalReason,
    build_profiles,
    match_message,
    match_note,
    reads_like_a_constraint,
    score_item,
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
    assert RULE_VERSION == "constraint_signal_v3"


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


# --- candidates -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "body", "expected"),
    [
        ("RFI 22 - stair rail", "This is on hold pending approval", True),
        ("Conduit routing", "This is delayed and still outstanding", True),
        ("RFI 55", None, False),
        ("Conduit routing", "This is delayed", False),
        ("Lunch", "Pizza at noon", False),
        (None, None, False),
    ],
)
def test_an_item_reads_like_a_constraint_only_on_two_distinct_blocker_phrases(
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


def _by_project(*facts: ConstraintFacts) -> dict[str, tuple[ConstraintProfile, ...]]:
    return {"prj_matcher00000000000001": build_profiles(facts)}


def test_hyphenated_and_spaced_variants_of_a_title_match() -> None:
    profiles = _by_project(
        ConstraintFacts("cst_mock0000000000000001", "SITE.02", "Exterior Mockup")
    )
    for text in ("the exterior mock-up review", "the exterior mock up review", "exterior mockup"):
        found = match_message(profiles, subject=None, body=text)
        assert [hit.constraint_id for _, hit in found.hits] == ["cst_mock0000000000000001"], text


def test_title_words_must_be_close_together() -> None:
    profiles = _by_project(
        ConstraintFacts("cst_far00000000000000001", "SITE.01", "Roof Drainage Review"),
        ConstraintFacts("cst_other000000000000002", "SITE.02", "Elevator Shaft Waterproofing"),
    )
    near = "The roof drainage plan is back for review today."
    far = (
        "The roof was inspected. "
        + "Lunch is at noon. " * 12
        + "Drainage notes follow. Review them."
    )
    assert match_message(profiles, subject=None, body=near).hits
    assert match_message(profiles, subject=None, body=far).hits == ()


def test_a_two_word_title_needs_both_words_side_by_side() -> None:
    profiles = _by_project(
        ConstraintFacts("cst_pair0000000000000001", "SITE.05", "Elevator Pressurization"),
        ConstraintFacts("cst_other000000000000003", "SITE.06", "Stair Pit Waterproofing"),
    )
    assert match_message(profiles, subject=None, body="the elevator pressurization study").hits
    apart = "Elevator cabs arrive Monday. " + "Other topics. " * 8 + "Pressurization fans follow."
    assert match_message(profiles, subject=None, body=apart).hits == ()


@pytest.mark.parametrize(
    "subject",
    [
        "Accepted: TBRR Exterior Mockup Review",
        "Declined: Weekly OAC",
        "Meeting Forward Notification: Mockup review",
        "Canceled: Kitchen Mockup Layout",
        "Updated invitation: Kitchen Mockup Layout",
    ],
)
def test_calendar_protocol_mail_is_not_read_for_constraints(subject: str) -> None:
    profiles = _by_project(
        ConstraintFacts("cst_kitchen000000000001", "SITE.03", "Kitchen Mockup Layout"),
        ConstraintFacts("cst_ext000000000000001x", "SITE.02", "Exterior Mockup Review"),
    )
    found = match_message(
        profiles, subject=subject, body="Kitchen Mockup Layout. Exterior Mockup Review."
    )
    assert found.calendar and found.hits == ()
    # The same words in a real subject are read.
    assert match_message(profiles, subject="Kitchen Mockup Layout", body=None).hits


def test_a_message_naming_many_constraints_is_a_digest_and_is_flagged_for_none() -> None:
    facts = tuple(
        ConstraintFacts(f"cst_digest{n:016d}", f"DSGN.{n:02d}", title)
        for n, title in enumerate(
            (
                "Roof Drainage Review",
                "Elevator Pit Waterproofing",
                "Stair Pressurization Study",
                "Generator Pad Layout",
                "Chiller Plant Submittal",
                "Fire Pump Relocation",
            )
        )
    )
    profiles = _by_project(*facts)
    body = "; ".join(f.description for f in facts) + "; see DSGN.01 for details"
    found = match_message(profiles, subject="Weekly update", body=body)
    assert found.hits == ()
    assert found.digest_dropped >= DIGEST_CONSTRAINT_LIMIT
    # A meeting note is exempt: discussing many constraints is what an OAC note is for.
    noted = match_note(profiles, project_id="prj_matcher00000000000001", title="OAC", body=body)
    assert len(noted.hits) >= DIGEST_CONSTRAINT_LIMIT


def test_a_note_is_scoped_to_its_meetings_project() -> None:
    profiles = {
        "prj_a": build_profiles(
            (ConstraintFacts("cst_a0000000000000000001", "A.01", "Roof Drainage Review"),)
        ),
        "prj_b": build_profiles(
            (ConstraintFacts("cst_b0000000000000000001", "B.01", "Roof Drainage Review"),)
        ),
    }
    body = "the roof drainage review is done"
    assert [
        h.constraint_id
        for _, h in match_note(profiles, project_id="prj_a", title=None, body=body).hits
    ] == ["cst_a0000000000000000001"]
    assert len(match_note(profiles, project_id=None, title=None, body=body).hits) == 2
    assert match_note(profiles, project_id="prj_unknown", title=None, body=body).hits == ()
