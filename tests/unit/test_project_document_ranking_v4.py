"""WP-PDI-16: document roles, revision states and ranking v4 (pure rules, synthetic names)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from my_pa.domain.project_documents.document_roles import (
    Role,
    infer_role,
    requested_roles,
)
from my_pa.domain.project_documents.ranking import (
    Candidate,
    RankingConfig,
    Signals,
    competition_ranks,
    name_coverage,
    page_preference,
    passage_signals,
    place,
    relevance,
)
from my_pa.domain.project_documents.reads import RANKING_VERSION, parse_query
from my_pa.domain.project_documents.revisions import (
    RevisionState,
    Sibling,
    family_key,
    revision_of,
    revision_states,
)

# --- roles ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("Electrical bid leveling.pdf", Role.LEVELING),
        ("Bid Tab - Roofing.xlsx", Role.LEVELING),
        ("RFI-012 Response.pdf", Role.RFI),
        ("Change Order 3.pdf", Role.CHANGE_ORDER),
        ("OAC Meeting Minutes 2026-01-05.docx", Role.MEETING_MINUTES),
        ("Geotechnical Report.pdf", Role.REPORT),
        ("Subcontract Agreement.pdf", Role.CONTRACT),
        ("Building Permit.pdf", Role.PERMIT),
        ("Section 03 30 00 Specification.pdf", Role.SPEC),
        ("Baseline Schedule.xer", Role.SCHEDULE),
        ("Plumbing proposal.pdf", Role.PROPOSAL),
    ],
)
def test_roles_are_read_from_the_name_first(name: str, role: Role) -> None:
    found = infer_role(name=name, path=f"Team/Any/{name}", doc_type=None, text=None)
    assert (found.role, found.source, found.confidence) == (role, "name", 0.9)


def test_role_sources_in_order_of_strength_with_a_basis() -> None:
    doc_type = infer_role(
        name="Untitled.pdf", path="Team/x/Untitled.pdf", doc_type="Bid Leveling", text=None
    )
    assert (doc_type.role, doc_type.source) == (Role.LEVELING, "doc_type")
    path = infer_role(
        name="Untitled.pdf", path="Team/Submittals/Untitled.pdf", doc_type=None, text=None
    )
    assert (path.role, path.source, path.cue) == (Role.SUBMITTAL, "path", "submittals")
    content = infer_role(
        name="Untitled.pdf",
        path="Team/x/Untitled.pdf",
        doc_type=None,
        text="REQUEST FOR INFORMATION. Question about footing depth.",
    )
    assert (content.role, content.source) == (Role.RFI, "content")
    none = infer_role(name="Untitled.pdf", path="Team/x/Untitled.pdf", doc_type=None, text="hello")
    assert (none.role, none.source, none.confidence) == (Role.OTHER, "none", 0.0)
    assert none.basis() == {"source": "none", "confidence": 0.0, "cue": None}


def test_query_roles_come_from_role_words_and_lexicon_units() -> None:
    def roles(query: str) -> frozenset[Role]:
        return requested_roles(group.forms for group in parse_query(query).groups)

    assert roles("geotechnical report") == {Role.REPORT}
    assert roles("CO 3") == frozenset()  # a numbered document, not the bare role word
    assert roles("CO") == {Role.CHANGE_ORDER}
    assert roles("electrical bid leveling") == {Role.BID, Role.LEVELING}
    assert roles("switchgear") == frozenset()


# --- revisions ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("Plan Rev 3.pdf", "rev 3"),
        ("Plan Rev. 3.pdf", "rev 3"),
        ("Plan_REV3.pdf", "rev 3"),
        ("Plan revision C.pdf", "rev C"),
        ("Plan RevC.pdf", "rev C"),
        ("Plan Revised 2.pdf", "rev 2"),
        ("Plan Rev-3.pdf", "rev 3"),
        ("Plan v4.pdf", "rev 4"),
        ("Plan_v12.pdf", "rev 12"),
        # `_R` only after a sheet or document number, at the very end (cc1 F4).
        ("M-101_R3.pdf", "rev 3"),
        ("Bid 0456_R12.xlsx", "rev 12"),
    ],
)
def test_revision_tokens_are_read_from_names(name: str, label: str) -> None:
    found = revision_of(name)
    assert found is not None and found.label == label


def test_a_name_without_a_token_has_none() -> None:
    assert revision_of("Plan final.pdf") is None
    assert revision_of("Sheet A101.pdf") is None


@pytest.mark.parametrize(
    "name",
    [
        # cc1 F4: R-prefixed words are names, not revisions, outside a revision context.
        "R1.pdf",
        "Plan R2.pdf",
        "Unit R1 Floor Plan.pdf",
        "Sheet R101.pdf",
        "M-101 R3.pdf",
        "Plan_R3.pdf",
        "M-101_R3 notes.pdf",
        # A joined lower-case letter is a word (`Revs`), an upper-case V a name.
        "Revs Summary.pdf",
        "Unit V2 Floor Plan.pdf",
        "Revised Drawing.pdf",
    ],
)
def test_r_and_v_tokens_need_an_explicit_revision_context(name: str) -> None:
    assert revision_of(name) is None


def test_an_r_named_sheet_pair_is_no_revision_family() -> None:
    states = revision_states(
        [_sibling("a", "Unit R1 Floor Plan.pdf")], [_sibling("b", "Unit R2 Floor Plan.pdf")]
    )
    assert states[("drive", "a")].state is RevisionState.UNKNOWN
    pair = revision_states([_sibling("a", "R1.pdf")], [_sibling("b", "R2.pdf")])
    assert pair[("drive", "a")].state is RevisionState.UNKNOWN


def test_a_family_mixing_letters_and_numbers_claims_nothing() -> None:
    # Rev 0 commonly follows Rev C, but that is practice, not a basis (cc1 F4).
    members = [
        _sibling("b", "Plan Rev B.pdf"),
        _sibling("c", "Plan Rev C.pdf"),
        _sibling("z", "Plan Rev 0.pdf"),
    ]
    states = revision_states(members, [])
    assert {state.state for state in states.values()} == {RevisionState.UNKNOWN}
    assert all(state.basis() is None for state in states.values())


def test_a_truncated_folder_decides_no_revision() -> None:
    rev2 = _sibling("a", "Plan Rev 2.pdf")
    seen = [_sibling("b", "Plan Rev 1.pdf")]  # Rev 3 lies past the read bound
    states = revision_states([rev2], seen, {("drive", "Team/Drawings")})
    assert states[("drive", "a")].state is RevisionState.UNKNOWN
    assert revision_states([rev2], seen)[("drive", "a")].state is RevisionState.CURRENT


def _sibling(item: str, name: str, folder: str = "Team/Drawings") -> Sibling:
    return Sibling("drive", item, name, f"{folder}/{name}")


def test_the_highest_revision_of_a_family_is_current_the_rest_superseded() -> None:
    rev2, rev3 = _sibling("a", "Site plan Rev 2.pdf"), _sibling("b", "Site plan Rev 3.pdf")
    states = revision_states([rev2, rev3], [])
    assert states[("drive", "b")].state is RevisionState.CURRENT
    old = states[("drive", "a")]
    assert old.state is RevisionState.SUPERSEDED
    assert old.basis() == {
        "source": "revision_token",
        "label": "rev 2",
        "family_size": 2,
        "superseded_by": "rev 3",
    }


def test_a_newer_sibling_the_query_did_not_find_still_supersedes() -> None:
    found = _sibling("a", "Site plan Rev 2.pdf")
    states = revision_states([found], [_sibling("b", "Site plan Rev 3.pdf")])
    assert states[("drive", "a")].state is RevisionState.SUPERSEDED


def test_no_basis_no_claim() -> None:
    alone = revision_states([_sibling("a", "Site plan Rev 2.pdf")], [])
    assert alone[("drive", "a")].state is RevisionState.UNKNOWN
    assert alone[("drive", "a")].basis() is None
    other_folder = revision_states(
        [_sibling("a", "Site plan Rev 2.pdf")], [_sibling("b", "Site plan Rev 3.pdf", "Team/Other")]
    )
    assert other_folder[("drive", "a")].state is RevisionState.UNKNOWN
    mixed_scales = revision_states(
        [_sibling("a", "Site plan Rev 2.pdf")], [_sibling("b", "Site plan Rev C.pdf")]
    )
    assert mixed_scales[("drive", "a")].state is RevisionState.UNKNOWN
    untokened = revision_states(
        [_sibling("a", "Site plan.pdf")], [_sibling("b", "Site plan Rev 3.pdf")]
    )
    assert untokened[("drive", "a")].state is RevisionState.UNKNOWN


def test_a_superseded_folder_is_a_basis() -> None:
    found = revision_states([_sibling("a", "Site plan.pdf", "Team/Drawings/Superseded")], [])
    assert found[("drive", "a")].state is RevisionState.SUPERSEDED
    assert found[("drive", "a")].basis() == {"source": "path_segment"}


def test_family_key_ignores_the_token_and_keeps_the_extension() -> None:
    assert family_key("d", "T/x/Plan Rev 2.pdf", "Plan Rev 2.pdf") == family_key(
        "d", "T/x/Plan Rev 3.pdf", "Plan Rev 3.pdf"
    )
    assert family_key("d", "T/x/Plan Rev 2.pdf", "Plan Rev 2.pdf") != family_key(
        "d", "T/x/Plan Rev 2.dwg", "Plan Rev 2.dwg"
    )


# --- ranking ---------------------------------------------------------------------------


def _groups(query: str) -> list[tuple[tuple[str, ...], ...]]:
    return [group.forms for group in parse_query(query).groups]


def test_ranking_version_is_bumped() -> None:
    assert RANKING_VERSION == 4


def test_passage_signals_measure_coverage_proximity_and_section() -> None:
    groups = _groups("dewatering recommendation")
    near = passage_signals("The dewatering recommendation is wells.", groups, frozenset())
    far = passage_signals("dewatering " + "filler " * 40 + "recommendation", groups, frozenset())
    assert near.coverage == far.coverage == 1.0
    assert near.proximity > far.proximity > 0
    half = passage_signals("dewatering only", groups, frozenset())
    assert (half.coverage, half.proximity) == (0.5, 0.0)
    section = passage_signals(
        "RFI 7 response: see below", _groups("rfi footing"), frozenset({Role.RFI})
    )
    assert section.section == 1.0


def test_lexicon_forms_count_as_coverage() -> None:
    signals = passage_signals(
        "See sheet E101 for the feeder.", _groups("E-101 feeder"), frozenset()
    )
    assert signals.coverage == 1.0


def test_name_coverage_counts_the_name_before_the_folders() -> None:
    groups = _groups("geotechnical report")
    assert (
        name_coverage("Geotechnical Report.pdf", "T/Reports/Geotechnical Report.pdf", groups) == 1.0
    )
    assert name_coverage("Untitled.pdf", "T/Geotechnical/Untitled.pdf", groups) == 0.25


def test_page_preference_and_competition_ranks() -> None:
    assert page_preference("page:1") == 1.0 and page_preference("page:4") == 0.25
    assert page_preference("sheet:Bid") == 0.0
    assert competition_ranks([("a", 9), ("b", 9), ("c", 5)]) == {"a": 1, "b": 1, "c": 3}


def _candidate(key: str, document: str, rank: int, **fields: object) -> Candidate[str]:
    base: Candidate[str] = Candidate(
        key=key,
        document=document,
        lexical_rank=rank,
        semantic_rank=None,
        signals=Signals(0.0, 0.0, 0.0),
        name_coverage=0.0,
        role=infer_role(name=None, path=None, doc_type=None, text=None),
        role_match=0.0,
        page=0.0,
        superseded=False,
        authority_rank=1,
        order=(key,),
    )
    return replace(base, **fields)  # type: ignore[arg-type]


def _order(candidates: list[Candidate[str]], config: RankingConfig | None = None) -> list[str]:
    return [
        found.key for found in place(candidates, config or RankingConfig(), base=0, span=10**11)
    ]


def test_features_lift_a_better_passage_over_a_higher_lexical_rank() -> None:
    plain = _candidate("plain", "d1", 1)
    named = _candidate("named", "d2", 5, name_coverage=1.0, role_match=0.9)
    assert _order([plain, named]) == ["named", "plain"]


def test_a_superseded_revision_ranks_after_the_current_one_but_is_kept() -> None:
    old = _candidate("old", "d1", 1, superseded=True)
    new = _candidate("new", "d2", 2)
    assert _order([old, new]) == ["new", "old"]


def test_authority_only_breaks_ties_never_lifts_a_less_relevant_passage() -> None:
    relevant = _candidate("relevant", "d1", 1, authority_rank=6)
    controlling = _candidate("controlling", "d2", 2, authority_rank=0)
    assert _order([controlling, relevant]) == ["relevant", "controlling"]
    tie_a = _candidate("a", "d1", 3, authority_rank=6)
    tie_b = _candidate("b", "d2", 3, authority_rank=0)
    assert _order([tie_a, tie_b]) == ["b", "a"]


def test_each_documents_best_passage_comes_before_any_second_passage() -> None:
    found = [
        _candidate("d1-p1", "d1", 1),
        _candidate("d1-p2", "d1", 2),
        _candidate("d1-p3", "d1", 3),
        _candidate("d2-p1", "d2", 4),
    ]
    assert _order(found) == ["d1-p1", "d2-p1", "d1-p2", "d1-p3"]
    assert _order(found, RankingConfig(diversify=False)) == ["d1-p1", "d1-p2", "d1-p3", "d2-p1"]


def test_hybrid_fusion_is_weighted_rrf_with_a_documented_k() -> None:
    config = RankingConfig(rrf_k=60, lexical_weight=1.0, semantic_weight=2.0)
    both = _candidate("x", "d", 1, semantic_rank=1)
    assert relevance(both, config) == pytest.approx(1 / 61 + 2 / 61)


def test_scores_are_one_total_order_across_rounds() -> None:
    placed = place(
        [_candidate("a", "d1", 1), _candidate("b", "d1", 2), _candidate("c", "d2", 3)],
        RankingConfig(),
        base=1000,
        span=10**9,
    )
    scores = [found.score for found in placed]
    assert scores == sorted(scores, reverse=True) and len(set(scores)) == 3


def test_a_document_ranks_by_its_strongest_passage_while_showing_its_best_evidence() -> None:
    strong = _candidate("d1-strong", "d1", 1, signals=Signals(0.5, 0.0, 0.0))
    evidence = _candidate("d1-evidence", "d1", 20, signals=Signals(1.0, 0.0, 0.0))
    other = _candidate("d2", "d2", 5, signals=Signals(0.5, 0.0, 0.0))
    assert _order([strong, evidence, other]) == ["d1-evidence", "d2", "d1-strong"]
