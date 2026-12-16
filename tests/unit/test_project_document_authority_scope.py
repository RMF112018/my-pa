"""WP-PDI-18: scoped (contextual) authority, the pure rules.

The vocabulary, request and passage scope resolution, the one contextual rule
(never widening), the record shapes, the decisions file v1/v2, the structured
evidence and the prep-run recording. Everything here is SYNTHETIC.
"""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.meeting_prep import document_role
from my_pa.application.project_document_context import VersionCheck
from my_pa.domain.project_documents.association import (
    DEFAULT,
    IMPORT_SCHEMA,
    IMPORT_SCHEMA_V2,
    AssociationClass,
    AssociationError,
    AssociationRecord,
    Authority,
    DecidedBy,
    Effective,
    Equivalence,
    EvidencePassage,
    OtherProject,
    Proposed,
    Scope,
    Target,
    excerpt_hash,
    load_import,
    page_of,
    rank,
    record_id_for,
    resolve,
    same_decision,
    slot_key,
    validate,
)
from my_pa.domain.project_documents.authority_scope import (
    AMBIGUOUS_TERMS,
    AREA_TERMS,
    CONTEXTUAL_FIELDS,
    ROLE_AREAS,
    SCOPE_AREAS,
    SCOPE_VOCABULARY_VERSION,
    ScopeResolution,
    contextual,
    normalized_scope,
    passage_scope,
    request_scope,
)
from my_pa.domain.project_documents.context_evidence import EvidenceBudget, merge_hits
from my_pa.domain.project_documents.document_roles import Role

PROJECT: Final = "prj_scopeunit0001"
DRIVE: Final = "b!synthetic-drive"
WHEN: Final = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
#: The owner's synthetic ruling: controlling for site environmental, soil and dewatering.
SITE: Final = ("site_environmental", "soil_geotechnical", "dewatering")


def _record(
    *,
    klass: AssociationClass | None = AssociationClass.PRIMARY,
    authority: Authority | None = Authority.CONTROLLING,
    scope: tuple[str, ...] = SITE,
    decided_by: DecidedBy = DecidedBy.OWNER,
    note: str | None = None,
    proposal_id: str | None = None,
    evidence: tuple[Any, ...] = (),
    proposed: Proposed | None = None,
    supersedes: str | None = None,
    target: Target | None = None,
) -> AssociationRecord:
    target = target or Target(Scope.ITEM, DRIVE, "RAP-1")
    slot = slot_key(PROJECT, decided_by, target)
    return AssociationRecord(
        record_id=record_id_for(slot, supersedes, WHEN),
        project_id=PROJECT,
        target=target,
        association_class=klass,
        authority=authority,
        decided_by=decided_by,
        actor_id="synthetic-owner",
        decided_at=WHEN,
        supersedes=supersedes,
        authority_scope=scope,
        scope_note=note,
        proposal_id=proposal_id,
        evidence=evidence,
        proposed=proposed,
    )


def _effective(
    scope: tuple[str, ...] = SITE, authority: Authority = Authority.CONTROLLING
) -> Effective:
    return resolve(
        PROJECT,
        [_record(scope=scope, authority=authority)],
        drive_id=DRIVE,
        item_id="RAP-1",
        source_etag="e1",
        path=None,
    )


# --- the vocabulary ------------------------------------------------------------------------


def test_the_vocabulary_is_closed_versioned_and_general() -> None:
    assert SCOPE_VOCABULARY_VERSION == "pdi-authority-scope-v2"
    assert len(SCOPE_AREAS) == len(set(SCOPE_AREAS)) == 12
    assert set(AREA_TERMS) == set(SCOPE_AREAS)
    assert {area for areas in ROLE_AREAS.values() for area in areas} <= set(SCOPE_AREAS)
    assert set(ROLE_AREAS) <= {role.value for role in Role}
    for cues in AREA_TERMS.values():
        for cue in cues:
            assert all(word.isascii() and word == word.lower() and word.isalpha() for word in cue)
    assert CONTEXTUAL_FIELDS == (
        "authority_scope",
        "contextual_authority",
        "contextual_basis",
        "stored_authority",
    )


def test_a_scope_is_canonical_and_closed() -> None:
    assert normalized_scope(["dewatering", "site_environmental", "dewatering"]) == (
        "site_environmental",
        "dewatering",
    )
    with pytest.raises(ValueError, match="permits"):
        normalized_scope(["permits"])


# --- resolution -------------------------------------------------------------------------------


def test_the_request_scope_is_the_query_s_terms_with_their_basis() -> None:
    found = request_scope("What are the dewatering requirements for the basement?")
    assert found.areas == {"dewatering"}
    assert found.document() == {
        "vocabulary": SCOPE_VOCABULARY_VERSION,
        "areas": ["dewatering"],
        "possible_areas": [],
        "basis": [{"source": "query", "cue": "dewatering", "area": "dewatering"}],
    }
    permit = request_scope("Has the building permit been issued?")
    assert permit.areas == {"permits_municipal"}


def test_the_context_is_a_fallback_never_added_to_a_query_that_names_an_area() -> None:
    meeting = "Dewatering and soil coordination"
    assert request_scope("building permit status", meeting).areas == {"permits_municipal"}
    fallback = request_scope("open items for this week", meeting)
    assert fallback.areas == {"soil_geotechnical", "dewatering"}
    assert {cue.source for cue in fallback.basis} == {"context"}
    assert request_scope("open items for this week", None).unknown
    assert request_scope("open items", "weekly coordination").listed() == ["unknown"]


def test_a_longer_cue_claims_its_words() -> None:
    # "schedule of values" is cost, not also the schedule area.
    assert request_scope("schedule of values").areas == {"cost_budget"}
    assert request_scope("baseline schedule").areas == {"schedule"}
    # One word may name two areas.
    assert request_scope("groundwater").areas == {"site_environmental", "dewatering"}


def test_the_passage_scope_is_its_own_terms_and_its_document_s_role() -> None:
    passage = passage_scope(
        "Appendix C: construction schedule milestones", name="Site Report.pdf", path="Env/"
    )
    assert passage.areas == {"schedule"}
    role = passage_scope("No subject words here.", name="Building Permit 12.pdf", path=None)
    assert role.areas == {"permits_municipal"}
    assert [cue.source for cue in role.basis] == ["document_role"]
    assert passage_scope("Nothing named.", name="notes.txt", path=None).unknown


# --- the contextual rule ------------------------------------------------------------------------


_REQUESTS: Final = {
    "in": request_scope("dewatering plan"),
    "out": request_scope("building permit"),
    "unknown": request_scope("status update"),
    "none": None,
}
_PASSAGES: Final = {
    "none": None,
    "empty": ScopeResolution(frozenset()),
    "in": ScopeResolution(frozenset({"dewatering"})),
    "out": ScopeResolution(frozenset({"schedule"})),
    "mixed": ScopeResolution(frozenset({"schedule", "soil_geotechnical"})),
}


@pytest.mark.parametrize(
    ("request_key", "passage_key", "rule", "expected"),
    [
        ("in", "none", "request_in_scope", "controlling"),
        ("in", "empty", "request_in_scope", "controlling"),
        ("in", "in", "request_in_scope", "controlling"),
        ("in", "mixed", "request_in_scope", "controlling"),
        ("in", "out", "passage_out_of_scope", "supporting"),
        ("out", "in", "request_out_of_scope", "supporting"),
        ("unknown", "in", "request_scope_unknown", "supporting"),
        ("none", "none", "request_scope_unknown", "supporting"),
    ],
)
def test_the_contextual_rule(request_key: str, passage_key: str, rule: str, expected: str) -> None:
    found, basis = contextual("controlling", SITE, _REQUESTS[request_key], _PASSAGES[passage_key])
    assert (found, basis["rule"]) == (expected, rule)
    assert basis["vocabulary"] == SCOPE_VOCABULARY_VERSION


def test_an_unscoped_record_keeps_its_authority_for_every_request() -> None:
    for request, passage in itertools.product(_REQUESTS.values(), _PASSAGES.values()):
        assert contextual("controlling", (), request, passage) == (
            "controlling",
            {"rule": "unscoped"},
        )


def test_a_scope_never_widens_any_authority() -> None:
    order = ["controlling", "supporting", "reference_only", "none"]
    scopes = [(), SITE, ("general",), SCOPE_AREAS]
    for authority, scope, request, passage in itertools.product(
        order, scopes, _REQUESTS.values(), _PASSAGES.values()
    ):
        found, _ = contextual(authority, scope, request, passage)
        assert order.index(found) >= order.index(authority) or (
            authority == "controlling" and found == "supporting"
        )
        if authority != "controlling":
            assert found == authority  # the cap never lowers below supporting


def test_the_effective_association_serves_its_contextual_authority() -> None:
    effective = _effective()
    assert effective.authority_scope == SITE
    unknown = effective.document()
    # Corrective cycle 1: `authority` is what is served, `stored_authority` the decision's.
    assert unknown["authority"] == unknown["contextual_authority"] == "supporting"
    assert unknown["stored_authority"] == "controlling"
    assert unknown["contextual_basis"]["rule"] == "request_scope_unknown"  # type: ignore[index]
    assert unknown["authority_scope"] == list(SITE)
    assert not effective.controlling
    served = effective.in_context(request_scope("dewatering wells"))
    assert served.controlling and served.contextual_authority is Authority.CONTROLLING
    assert rank(served) < rank(effective)  # the tie-break follows the contextual authority
    assert served.document()["authority"] == "controlling"
    outside = effective.in_context(request_scope("permit status"))
    assert outside.document()["contextual_authority"] == "supporting"
    assert outside.document()["authority"] == "supporting"
    assert rank(outside) == rank(DEFAULT)
    # An unscoped association is untouched by a context.
    unscoped = _effective(scope=())
    assert unscoped.in_context(request_scope("permit")) is unscoped
    assert unscoped.document()["contextual_basis"] == {"rule": "unscoped"}
    assert unscoped.document()["authority_scope"] is None


def test_an_inherited_record_is_bounded_by_its_scope_too() -> None:
    other = "prj_scopeunitother1"
    target = Target(Scope.ITEM, DRIVE, "R")
    record = AssociationRecord(
        record_id=record_id_for(slot_key(other, DecidedBy.OWNER, target), None, WHEN),
        project_id=other,
        target=target,
        association_class=AssociationClass.MULTI_PROJECT,
        authority=Authority.SUPPORTING,
        decided_by=DecidedBy.OWNER,
        actor_id="synthetic-owner",
        decided_at=WHEN,
        other_projects=(OtherProject(PROJECT, AssociationClass.PRIMARY, Authority.CONTROLLING),),
        authority_scope=SITE,
    )
    found = resolve(PROJECT, [record], drive_id=DRIVE, item_id="R", source_etag="e", path=None)
    assert found.via_project == other and found.authority is Authority.CONTROLLING
    assert found.contextual_authority is Authority.SUPPORTING


# --- record shapes ----------------------------------------------------------------------------


def test_scope_shapes_are_validated() -> None:
    assert validate(_record()).authority_scope == SITE
    assert validate(_record(note="as ruled by the owner")).scope_note
    for bad, code in (
        (_record(scope=("dewatering", "site_environmental")), "authority_scope"),
        (_record(scope=("dewatering", "dewatering")), "authority_scope"),
        (_record(scope=("permit",)), "authority_scope"),
        (
            _record(klass=AssociationClass.UNRELATED, authority=Authority.NONE),
            "authority_scope_for_class",
        ),
        (_record(scope=(), note="a note"), "scope_note_without_scope"),
        (_record(note="bad\x00note"), "scope_note"),
        (_record(note="x" * 513), "scope_note"),
    ):
        with pytest.raises(AssociationError) as error:
            validate(bad)
        assert error.value.code == code


def test_a_proposal_carries_no_scope_but_may_suggest_one() -> None:
    target = Target(Scope.VERSION, DRIVE, "RAP-1", "e1")
    proposal = _record(
        klass=AssociationClass.UNRESOLVED,
        authority=Authority.NONE,
        scope=(),
        decided_by=DecidedBy.PROPOSAL,
        target=target,
        proposed=Proposed(AssociationClass.PRIMARY, Authority.CONTROLLING, None, SITE),
    )
    assert validate(proposal).proposed is not None
    with pytest.raises(AssociationError, match="authority_scope_shape"):
        validate(
            _record(
                klass=AssociationClass.UNRESOLVED,
                authority=Authority.NONE,
                decided_by=DecidedBy.PROPOSAL,
                target=target,
            )
        )
    with pytest.raises(AssociationError, match="proposed_shape"):
        validate(_record(proposed=Proposed(AssociationClass.PRIMARY, Authority.SUPPORTING)))
    with pytest.raises(AssociationError, match="proposed_authority"):
        validate(
            _record(
                klass=AssociationClass.UNRESOLVED,
                authority=Authority.NONE,
                scope=(),
                decided_by=DecidedBy.PROPOSAL,
                target=target,
                proposed=Proposed(AssociationClass.EXTERNAL_REFERENCE, Authority.CONTROLLING),
            )
        )


def test_a_decision_may_link_a_proposal_only_as_an_owner_or_operator() -> None:
    link = "asc_" + "1" * 32
    assert validate(_record(proposal_id=link)).proposal_id == link
    with pytest.raises(AssociationError, match="proposal_id"):
        validate(_record(proposal_id="not-a-record"))


def _passage(**changes: object) -> EvidencePassage:
    values: dict[str, Any] = {
        "drive_id": DRIVE,
        "item_id": "RAP-1",
        "source_etag": "e1",
        "locator": "page:4",
        "excerpt_hash": excerpt_hash("Dewatering wells shall be installed."),
        "reviewer_id": "synthetic-reviewer",
        "page": 4,
        "lineage": "vk_synthetic",
    }
    return EvidencePassage(**{**values, **changes})


def test_evidence_is_locators_and_hashes_only() -> None:
    assert page_of("page:12") == 12 and page_of("sheet:A") is None
    assert excerpt_hash("a  b\n c") == excerpt_hash("a b c") and len(excerpt_hash("x")) == 16
    record = validate(_record(evidence=(_passage(),)))
    document = json.dumps(record.document())
    assert "Dewatering wells" not in document
    for bad, code in (
        (_passage(excerpt_hash="z" * 16), "evidence_hash"),
        (_passage(excerpt_hash="ab"), "evidence_hash"),
        (_passage(page=0), "evidence_page"),
        (_passage(reviewer_id="bad reviewer"), "evidence_reviewer"),
        (_passage(locator=""), "evidence_locator"),
    ):
        with pytest.raises(AssociationError) as error:
            validate(_record(evidence=(bad,)))
        assert error.value.code == code
    with pytest.raises(AssociationError, match="evidence"):
        validate(_record(evidence=(_passage(),) * 17))


def _equivalence(**changes: object) -> Equivalence:
    values: dict[str, Any] = {
        "source_record_id": "asc_" + "2" * 32,
        "source_drive_id": DRIVE,
        "source_item_id": "RAP-1",
        "source_etag": "e1",
        "source_passages": 10,
        "candidate_passages": 10,
        "shared_passages": 10,
        "coverage": 1.0,
        "threshold": 0.9,
        "method": "passage_sha256_coverage_v1",
    }
    return Equivalence(**{**values, **changes})


def test_an_equivalence_is_a_measurement_that_met_its_threshold() -> None:
    assert validate(_record(evidence=(_equivalence(),))).evidence
    for bad in (
        _equivalence(coverage=0.8),
        _equivalence(shared_passages=11),
        _equivalence(threshold=0.0),
        _equivalence(source_record_id="nope"),
    ):
        with pytest.raises(AssociationError):
            validate(_record(evidence=(bad,)))


@pytest.mark.parametrize(
    "changes",
    [
        {"source_passages": 4, "candidate_passages": 4, "shared_passages": 4},  # too few
        {"candidate_passages": 4, "shared_passages": 4, "coverage": 1.0, "threshold": 0.5},
        # One direction only: 10 of the source's 10, but 10 of the candidate's 20.
        {"candidate_passages": 20, "coverage": 1.0},
    ],
    ids=["both-small", "candidate-small", "one-direction-coverage"],
)
def test_an_equivalence_of_few_passages_or_one_direction_is_refused(
    changes: dict[str, object],
) -> None:
    """Corrective cycle 1 (B-10): at least 5 passages each side, and the recorded
    coverage is the smaller of the two directions."""
    with pytest.raises(AssociationError, match="evidence_measurement"):
        validate(_record(evidence=(_equivalence(**changes),)))
    both = _equivalence(candidate_passages=20, coverage=0.5, threshold=0.5)
    assert validate(_record(evidence=(both,))).evidence


def test_same_decision_sees_the_scope_and_the_evidence() -> None:
    assert same_decision(_record(), _record())
    assert not same_decision(_record(), _record(scope=("dewatering",)))
    assert not same_decision(_record(), _record(note="a note"))
    assert not same_decision(_record(), _record(evidence=(_passage(),)))
    assert not same_decision(_record(), _record(proposal_id="asc_" + "3" * 32))


# --- the decisions file -----------------------------------------------------------------------


def _file(schema: str, **decision: object) -> bytes:
    return json.dumps(
        {
            "schema": schema,
            "project_id": PROJECT,
            "decisions": [
                {
                    "scope": "item",
                    "drive_id": DRIVE,
                    "item_id": "RAP-1",
                    "association_class": "primary",
                    "authority": "controlling",
                    "decided_by": "owner",
                    "actor_id": "synthetic-owner",
                    **decision,
                }
            ],
        }
    ).encode()


def test_a_v1_file_still_loads_and_refuses_a_scope() -> None:
    _, (decision,) = load_import(_file(IMPORT_SCHEMA))
    assert decision.authority_scope == ()
    with pytest.raises(AssociationError, match="decision_keys"):
        load_import(_file(IMPORT_SCHEMA, authority_scope=["dewatering"]))


def test_a_v2_file_accepts_a_scope_in_any_order_and_a_note() -> None:
    _, (decision,) = load_import(
        _file(
            IMPORT_SCHEMA_V2,
            authority_scope=["dewatering", "site_environmental", "soil_geotechnical"],
            scope_note="controlling for site environmental, soil and dewatering conditions",
        )
    )
    assert decision.authority_scope == SITE
    assert decision.scope_note is not None
    for bad in ([], ["permits"], "dewatering", [1]):
        with pytest.raises(AssociationError, match="authority_scope"):
            load_import(_file(IMPORT_SCHEMA_V2, authority_scope=bad))
    with pytest.raises(AssociationError, match="revocation_shape"):
        load_import(
            _file(
                IMPORT_SCHEMA_V2,
                revoke=True,
                association_class=None,
                authority=None,
                authority_scope=["dewatering"],
            )
        )


# --- prep.run.submit records the contextual authority ------------------------------------------


def _check(**changes: object) -> VersionCheck:
    values: dict[str, Any] = {
        "current": True,
        "reason": None,
        "association_class": "primary",
        "authority": "controlling",
        "evidence_role": "subject",
        "authority_scope": SITE,
        "contextual_authority": "supporting",
        "passage_areas": None,
    }
    return VersionCheck(**{**values, **changes})


def test_a_prep_run_records_the_contextual_authority_for_the_citing_item() -> None:
    inside = document_role(_check(), query="Dewatering plan review", context=None)
    assert inside["controlling"] is True and inside["downgraded_by_scope"] is False
    outside = document_role(_check(), query="Building permit status", context=None)
    assert outside["controlling"] is False
    assert outside["contextual_authority"] == "supporting"
    assert outside["downgraded_by_scope"] is True
    assert outside["evidence_role"] == "subject"  # subject evidence, never controlling
    # The meeting's title is a fallback for an item that names no area.
    fallback = document_role(_check(), query="Open items", context="Soil and dewatering")
    assert fallback["controlling"] is True
    # The cited passage's own areas narrow it.
    appendix = document_role(
        _check(passage_areas=("schedule",)), query="Dewatering plan", context=None
    )
    assert appendix["controlling"] is False
    # Unscoped: as before WP-PDI-18.
    plain = document_role(_check(authority_scope=()), query="permit", context=None)
    assert plain["controlling"] is True and plain["contextual_basis"] == {"rule": "unscoped"}
    reference = document_role(
        _check(
            association_class="external_reference",
            authority="reference_only",
            evidence_role="reference",
            authority_scope=(),
        ),
        query="dewatering",
        context=None,
    )
    assert reference["controlling"] is False and reference["evidence_role"] == "reference"


def test_the_example_decision_files_load() -> None:
    """The v1 and v2 examples (also shown in the runbook) are valid files."""
    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    _, (v1,) = load_import((fixtures / "pdi_association_decisions_v1_example.json").read_bytes())
    _, (v2,) = load_import((fixtures / "pdi_association_decisions_v2_example.json").read_bytes())
    assert v1.authority_scope == ()
    assert v2.authority_scope == ("site_environmental", "soil_geotechnical", "dewatering")
    assert v2.scope_note is not None


# --- corrective cycle 1 ------------------------------------------------------------------------

#: The brief's RAP/SMP ruling.
RAP: Final = ("site_environmental", "soil_geotechnical", "dewatering")


@pytest.mark.parametrize(
    ("query", "context"),
    [
        ("Is the dewatering permit approved?", None),
        ("building permit status for soil export", None),
        ("status update", "Dewatering and permits"),
        (" ".join(" ".join(cue) for terms in AREA_TERMS.values() for cue in terms), None),
    ],
    ids=["dewatering-permit", "soil-export-permit", "meeting-title-two-areas", "every-area"],
)
def test_a_request_naming_an_area_outside_the_scope_is_never_controlling(
    query: str, context: str | None
) -> None:
    """B-2: in scope only when every requested area lies inside the scope."""
    request = request_scope(query, context)
    assert request.areas & set(RAP)  # it does name an area of the scope
    found, basis = contextual("controlling", RAP, request, None)
    assert (found, basis["rule"]) == ("supporting", "request_partly_out_of_scope")


def test_a_request_wholly_inside_the_scope_stays_controlling() -> None:
    for query in ("dewatering wells", "soil and groundwater conditions", "contaminated soil"):
        found, basis = contextual("controlling", RAP, request_scope(query), None)
        assert (found, basis["rule"]) == ("controlling", "request_in_scope"), query


@pytest.mark.parametrize(
    ("text", "area"),
    [
        ("Settlement agreement for the claim", "soil_geotechnical"),
        ("the surety bond", "contract_commercial"),
        ("masonry bond pattern", "contract_commercial"),
        ("inspection of the formwork", "permits_municipal"),
        ("column widths in the log", "structural"),
        ("the topsoil pile", "structural"),
        ("a delay of two days", "schedule"),
        ("panel schedule", "schedule"),
        ("cost variance", "permits_municipal"),
        ("RAP millings", "site_environmental"),
    ],
)
def test_an_ambiguous_term_alone_names_no_area(text: str, area: str) -> None:
    """B-6: an ambiguous term never resolves its area by itself."""
    assert area not in request_scope(text).areas


@pytest.mark.parametrize(
    ("text", "area"),
    [
        ("differential settlement of the soil", "soil_geotechnical"),
        ("performance bond under the contract", "contract_commercial"),
        ("building permit inspection", "permits_municipal"),
        ("steel column base plates", "structural"),
        ("baseline schedule delay", "schedule"),
        ("RAP for the contaminated soil", "site_environmental"),
    ],
)
def test_an_ambiguous_term_counts_with_an_unambiguous_co_term(text: str, area: str) -> None:
    assert area in request_scope(text).areas


def test_every_ambiguous_term_is_a_single_word_cue_of_the_vocabulary() -> None:
    cues = {cue for terms in AREA_TERMS.values() for cue in terms}
    assert cues >= AMBIGUOUS_TERMS
    assert all(len(cue) == 1 for cue in AMBIGUOUS_TERMS)


def _scoped_hit(query_id: str, authority: str) -> tuple[str, list[dict[str, Any]]]:
    hit = {
        "drive_id": DRIVE,
        "item_id": "RAP-1",
        "source_etag": "e1",
        "version_key": "vk_rap",
        "locator": "page:1",
        "ordinal": 1,
        "excerpt": "Dewatering wells and the building permit.",
        "evidence_kind": "source_passage_as_captured",
        "current_eligibility": "current_exact_version",
        "retrieval": "lexical",
        "association": {
            "association_class": "primary",
            "authority": "controlling",
            "evidence_role": "subject",
            "authority_scope": list(RAP),
            "contextual_authority": authority,
            "contextual_basis": {"rule": f"rule_of_{query_id}"},
        },
    }
    return query_id, [hit]


@pytest.mark.parametrize("order", ["in_first", "out_first"])
def test_a_merged_entry_is_as_weak_as_its_weakest_query_in_either_order(order: str) -> None:
    """B-1: one passage found by an in-scope and an out-of-scope query."""
    inside = _scoped_hit("q_in", "controlling")
    outside = _scoped_hit("q_out", "supporting")
    lists = [inside, outside] if order == "in_first" else [outside, inside]
    (entry,) = merge_hits("prj_scopeunit0001", lists, [], EvidenceBudget()).evidence
    assert entry["controlling"] is False
    assert entry["association"]["contextual_authority"] == "supporting"
    assert entry["association"]["contextual_basis"] == {"rule": "rule_of_q_out"}
    assert entry["contextual_by_query"] == {
        "q_in": {
            "contextual_authority": "controlling",
            "contextual_basis": {"rule": "rule_of_q_in"},
            "controlling": True,
        },
        "q_out": {
            "contextual_authority": "supporting",
            "contextual_basis": {"rule": "rule_of_q_out"},
            "controlling": False,
        },
    }
    alone = merge_hits("prj_scopeunit0001", [inside], [], EvidenceBudget()).evidence[0]
    assert alone["controlling"] is True


# --- corrective cycle 2 (RR-1): an ambiguous term never widens --------------------------------


@pytest.mark.parametrize(
    ("query", "context", "passage", "rule"),
    [
        ("schedule", "Dewatering meeting", None, "request_scope_unknown"),
        ("inspection", "Dewatering meeting", None, "request_scope_unknown"),
        ("dewatering", None, "Schedule of inspections and delays", "passage_out_of_scope"),
        ("dewatering", None, "Variance granted by the municipal board", "passage_out_of_scope"),
        ("Is the dewatering schedule on track?", None, None, "request_partly_out_of_scope"),
        ("dewatering inspection", None, None, "request_partly_out_of_scope"),
        ("municipal approval for dewatering discharge", None, None, "request_partly_out_of_scope"),
        ("dewatering delay claim", None, None, "request_partly_out_of_scope"),
        ("soil boring inspections schedule", None, None, "request_partly_out_of_scope"),
        ("groundwater variance", None, None, "request_partly_out_of_scope"),
        ("dewatering bond", None, None, "request_partly_out_of_scope"),
        ("contaminated soil disposal estimate", None, None, "request_partly_out_of_scope"),
        # A passage of ambiguous terms only cannot certify in scope, even when
        # its possible area lies inside the scope.
        ("soil conditions", None, "Settlement readings this week", "passage_out_of_scope"),
    ],
)
def test_an_ambiguous_term_is_a_possible_area_that_never_widens(
    query: str, context: str | None, passage: str | None, rule: str
) -> None:
    """Every case of the re-review: capped at `supporting`."""
    served = None if passage is None else passage_scope(passage, name=None, path=None)
    found, basis = contextual("controlling", RAP, request_scope(query, context), served)
    assert (found, basis["rule"]) == ("supporting", rule)


def test_a_query_of_ambiguous_terms_only_is_unknown_without_the_context() -> None:
    asked = request_scope("schedule", "Dewatering meeting")
    assert asked.unknown and asked.possible == {"schedule"}
    assert {cue.source for cue in asked.basis} == set()  # no context fallback
    assert asked.document()["possible_areas"] == ["schedule"]


def test_unambiguous_in_scope_text_stays_controlling() -> None:
    wells = passage_scope("Dewatering wells and pumps", name=None, path=None)
    for request, passage in (
        (request_scope("dewatering"), wells),
        (request_scope("dewatering wells"), None),
        (request_scope("open items", "Dewatering meeting"), wells),
    ):
        found, basis = contextual("controlling", RAP, request, passage)
        assert (found, basis["rule"]) == ("controlling", "request_in_scope")
    # A possible area inside the scope narrows nothing.
    found, _ = contextual("controlling", RAP, request_scope("dewatering settlement"), None)
    assert found == "controlling"


def test_prep_re_judges_a_cited_passage_with_its_possible_areas() -> None:
    """`check_current_version` carries the cited passage's possible areas, so
    `prep.run.submit` re-judges a passage of ambiguous terms only as capped."""
    from my_pa.application.project_document_context import VersionCheck

    check = VersionCheck(
        current=True,
        reason=None,
        authority="controlling",
        authority_scope=RAP,
        passage_areas=(),
        passage_possible_areas=("schedule", "permits_municipal"),
    )
    found, basis = check.contextual_for("dewatering", None)
    assert (found, basis["rule"]) == ("supporting", "passage_out_of_scope")
    plain = VersionCheck(
        current=True, reason=None, authority="controlling", authority_scope=RAP, passage_areas=()
    )
    assert plain.contextual_for("dewatering", None)[0] == "controlling"


def test_a_located_passage_carries_its_possible_areas_to_prep() -> None:
    from my_pa.application.project_document_context import located_passage_areas

    served = passage_scope("Schedule of inspections and delays", name=None, path=None)
    _, basis = contextual("controlling", RAP, request_scope("dewatering"), served)
    areas, possible = located_passage_areas({"association": {"contextual_basis": basis}})
    assert (areas, possible) == ((), ("permits_municipal", "schedule"))
    assert located_passage_areas({}) == ((), ())
