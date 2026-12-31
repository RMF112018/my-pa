"""WP-PDI-6: the pure rules of project document context (PLAT-15/16/17).

The merge (current-only, no duplicates, metadata never read content, bounded),
the since-prior labels, the opt-in semantic kind (default unchanged, refused
without a project, `not_served` while the switch is off), the context plane's
version ref and its admission, the prep plan section (idempotent reuse, open
decisions) and the prep evidence ref. Every value is SYNTHETIC.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, Final, cast

import pytest

from my_pa.application.authorization import Authorization
from my_pa.application.context.providers import (
    PDI_METADATA_TEXT,
    project_document_plane,
)
from my_pa.application.errors import InvalidRequestError, SafeDetail
from my_pa.application.meeting_prep import (
    MAX_PDI_SECTION_BYTES,
    MAX_PLAN_DOCUMENT_BYTES,
    documents_section,
    fit_plan_document,
)
from my_pa.application.semantic_search import (
    OPT_IN_KIND_READS,
    REQUESTABLE_KINDS,
    SEARCHABLE_KINDS,
    ExclusionReason,
    SemanticSearchRequest,
    admit_kinds,
)
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.settings import Settings
from my_pa.domain.common.classification import Classification
from my_pa.domain.context.prepared import (
    ContextPlane,
    CoverageState,
    EvidenceLifecycle,
    PreparedContextError,
    PreparedContextEvidence,
    ProjectDocumentEvidenceRef,
    SourceAuthorityClass,
)
from my_pa.domain.identity.operation import Capability, Purpose, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.meeting.prep import EvidenceKind as PrepEvidenceKind
from my_pa.domain.meeting.prep import EvidenceRef, PrepInvalidError
from my_pa.domain.meeting.prep_plan import Topic, TopicKind, topic_id
from my_pa.domain.project_documents.context_evidence import (
    EvidenceBudget,
    compare_with_prior,
    merge_hits,
)
from my_pa.domain.search.query import SearchQuery
from my_pa.domain.search.semantic_sources import SemanticSourceKind as K

PROJECT: Final = "prj_pdisixunit0001"
PRINCIPAL: Final = "prn_pdisixunit0001"
ALL_SERVED: Final = frozenset(Capability)


def _version(item: str) -> str:
    return ("v_" + item.encode().hex() * 64)[:66]


def _passage(
    item: str,
    ordinal: int = 1,
    text: str = "Synthetic passage.",
    **extra: Any,  # noqa: ANN401
) -> dict[str, Any]:
    hit: dict[str, Any] = {
        "drive_id": "b!drive",
        "item_id": item,
        "source_etag": f"etag-{item}",
        "version_key": _version(item),
        "locator": f"page:{ordinal}",
        "ordinal": ordinal,
        "excerpt": text,
        "evidence_kind": "source_passage_as_captured",
        "current_eligibility": "current_exact_version",
        "retrieval": "lexical",
    }
    hit.update(extra)
    return hit


def _metadata(item: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    hit: dict[str, Any] = {
        "drive_id": "b!drive",
        "item_id": item,
        "source_etag": f"etag-{item}",
        "name": f"{item}.pdf",
        "evidence_kind": "indexed_metadata",
        "current_eligibility": "current_exact_version",
    }
    hit.update(extra)
    return hit


# --- the merge ---------------------------------------------------------------------------


def test_a_passage_found_by_two_queries_is_listed_once_with_both_ids() -> None:
    merged = merge_hits(
        PROJECT, [("q1", [_passage("A")]), ("q2", [_passage("A")])], [], EvidenceBudget()
    )
    (entry,) = merged.evidence
    assert entry["query_ids"] == ["q1", "q2"]
    assert merged.duplicates_dropped == 1


def test_identical_text_in_one_version_is_listed_once_but_two_files_keep_both() -> None:
    same = merge_hits(
        PROJECT,
        [("q1", [_passage("A", 1, "Same."), _passage("A", 2, "same.")])],
        [],
        EvidenceBudget(),
    )
    assert len(same.evidence) == 1
    two = merge_hits(
        PROJECT,
        [("q1", [_passage("A", 1, "Same."), _passage("B", 1, "Same.")])],
        [],
        EvidenceBudget(),
    )
    assert len(two.evidence) == 2


def test_metadata_is_never_read_content_and_yields_to_a_passage() -> None:
    merged = merge_hits(
        PROJECT,
        [("q1", [_passage("A")])],
        [("q1", [_metadata("A"), _metadata("B")])],
        EvidenceBudget(),
    )
    by_item = {entry["ref"]["item_id"]: entry for entry in merged.evidence}  # type: ignore[index]
    assert set(by_item) == {"A", "B"}
    b = by_item["B"]
    assert b["content"] == "metadata_only" and b["evidence_kind"] == "indexed_metadata"
    assert b["excerpt"] is None
    assert b["ref"] == {
        "project_id": PROJECT,
        "drive_id": "b!drive",
        "item_id": "B",
        "source_etag": "etag-B",
        "version_key": None,
        "locator": None,
        "ordinal": None,
    }
    assert merged.metadata_covered_by_passage == 1


@pytest.mark.parametrize(
    "hit",
    [
        _passage("A", current_eligibility="historical_not_current"),
        _passage("A", evidence_kind="historical"),
        _passage("A", evidence_kind="indexed_metadata"),
    ],
    ids=["historical-eligibility", "historical-kind", "wrong-kind"],
)
def test_a_stale_or_unbound_passage_is_dropped_and_counted(hit: dict[str, Any]) -> None:
    merged = merge_hits(
        PROJECT,
        [("q1", [hit])],
        [("q1", [_metadata("Z", current_eligibility="stale")])],
        EvidenceBudget(),
    )
    assert merged.evidence == []
    assert merged.not_current_dropped == 2


def test_the_budget_bounds_passages_metadata_and_excerpt_characters() -> None:
    budget = EvidenceBudget(passages=2, metadata=1, excerpt_chars=100, total_excerpt_chars=150)
    passages = [_passage(f"P{n}", text="word " * 60) for n in range(5)]
    metadata = [_metadata(f"M{n}") for n in range(3)]
    merged = merge_hits(PROJECT, [("q1", passages)], [("q1", metadata)], budget)
    counts = merged.counts()
    assert counts["passages"] <= 2 and counts["metadata_only"] == 1
    assert counts["excerpt_chars"] <= 150 and counts["truncated"] is True
    with pytest.raises(ValueError, match="passages"):
        EvidenceBudget(passages=21)


def test_since_prior_labels_new_changed_and_unchanged() -> None:
    def entry(item: str, etag: str) -> Mapping[str, object]:
        return {"ref": {"drive_id": "d", "item_id": item, "source_etag": etag}}

    prior = [entry("A", "1"), entry("B", "1"), entry("C", "1")]
    current = [entry("A", "1"), entry("B", "2"), entry("D", "1")]
    comparison = compare_with_prior(current, prior)
    assert comparison.labels == ("unchanged", "changed_version", "new")
    assert comparison.no_longer_selected == (
        {"drive_id": "d", "item_id": "C", "prior_source_etag": "1"},
    )
    assert compare_with_prior(current, None).labels == ("new", "new", "new")


# --- unified retrieval: the opt-in kind ------------------------------------------------


def test_the_default_kind_set_is_unchanged_and_never_holds_the_opt_in_kind() -> None:
    assert K.PROJECT_DOCUMENT_PASSAGE not in SEARCHABLE_KINDS
    assert (*SEARCHABLE_KINDS, K.PROJECT_DOCUMENT_PASSAGE) == REQUESTABLE_KINDS
    off = admit_kinds(None, served=ALL_SERVED, grants=None, remote=False)
    on = admit_kinds(None, served=ALL_SERVED, grants=None, remote=False, opt_in_served=True)
    assert off == on
    assert K.PROJECT_DOCUMENT_PASSAGE not in on.searched


def test_the_opt_in_kind_is_not_served_while_the_switch_is_off() -> None:
    named = [K.PROJECT_DOCUMENT_PASSAGE]
    off = admit_kinds(named, served=ALL_SERVED, grants=None, remote=False)
    assert off.searched == ()
    assert off.excluded == ((K.PROJECT_DOCUMENT_PASSAGE, ExclusionReason.NOT_SERVED),)
    on = admit_kinds(named, served=ALL_SERVED, grants=None, remote=False, opt_in_served=True)
    assert on.searched == (K.PROJECT_DOCUMENT_PASSAGE,)
    assert OPT_IN_KIND_READS[K.PROJECT_DOCUMENT_PASSAGE] is (
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH
    )


_WINDOW: Final[dict[str, Any]] = {
    "project_id": None,
    "from_utc": None,
    "to_utc": None,
    "include_derived": False,
    "limit": 10,
}


def test_the_opt_in_kind_needs_its_own_content_read_before_any_scoring() -> None:
    """A remote caller holding only the search grant is excluded; the read decides."""
    named = [K.PROJECT_DOCUMENT_PASSAGE]
    search = (Capability.KNOWLEDGE_SEMANTIC_SEARCH, Purpose.SEMANTIC_SEARCH_READ)
    bare = admit_kinds(
        named, served=ALL_SERVED, grants=frozenset({search}), remote=True, opt_in_served=True
    )
    assert bare.excluded == ((K.PROJECT_DOCUMENT_PASSAGE, ExclusionReason.NOT_GRANTED),)
    read = (
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH,
        sorted(permitted_purposes(Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH))[0],
    )
    granted = admit_kinds(
        named, served=ALL_SERVED, grants=frozenset({search, read}), remote=True, opt_in_served=True
    )
    assert granted.searched == (K.PROJECT_DOCUMENT_PASSAGE,)


def test_the_opt_in_kind_needs_an_explicit_project() -> None:
    with pytest.raises(InvalidRequestError) as raised:
        SemanticSearchRequest.build(
            query="x", source_kinds=("project_document_passage",), **_WINDOW
        )
    assert raised.value.safe_details == (SafeDetail.PROJECT_ID,)
    built = SemanticSearchRequest.build(
        query="x", source_kinds=("project_document_passage",), **{**_WINDOW, "project_id": PROJECT}
    )
    assert built.source_kinds == (K.PROJECT_DOCUMENT_PASSAGE,)


# --- context.prepare: the version ref and the plane ------------------------------------


def _ref(**fields: Any) -> ProjectDocumentEvidenceRef:  # noqa: ANN401
    values: dict[str, Any] = {
        "project_id": PROJECT,
        "drive_id": "b!drive",
        "item_id": "A",
        "source_etag": "etag-A",
        "evidence_kind": "source_passage_as_captured",
        "version_key": _version("A"),
        "locator": "page:1",
        "ordinal": 1,
    }
    values.update(fields)
    return ProjectDocumentEvidenceRef(**values)


def test_a_passage_ref_names_its_exact_version_and_metadata_names_none() -> None:
    ref = _ref()
    assert ref.reference_id().startswith("pdiref_") and ref.reference_id() == _ref().reference_id()
    assert ref.reference_id() != _ref(source_etag="etag-A2").reference_id()
    with pytest.raises(PreparedContextError):
        _ref(locator=None)
    metadata = _ref(evidence_kind="indexed_metadata", version_key=None, locator=None, ordinal=None)
    assert metadata.to_canonical_dict()["content"] == "metadata_only"
    with pytest.raises(PreparedContextError):
        _ref(evidence_kind="indexed_metadata")


def _item(ref: ProjectDocumentEvidenceRef | None, **fields: Any) -> PreparedContextEvidence:  # noqa: ANN401
    values: dict[str, Any] = {
        "reference_id": ref.reference_id() if ref is not None else "pdiref_" + "0" * 40,
        "principal_id": PRINCIPAL,
        "plane": ContextPlane.PROJECT_DOCUMENT,
        "authority_class": SourceAuthorityClass.PROJECT_DOCUMENT_CAPTURE,
        "lifecycle": EvidenceLifecycle.SOURCE_EVIDENCE,
        "text": "Synthetic passage.",
        "classification": Classification.PRIVATE_LOCAL,
        "project_document": ref,
    }
    values.update(fields)
    return PreparedContextEvidence(**values)


def test_a_project_document_item_carries_its_ref_and_nothing_else() -> None:
    item = _item(_ref())
    assert item.to_canonical_dict()["project_document"]["locator"] == "page:1"  # type: ignore[index]
    with pytest.raises(PreparedContextError):
        _item(None)
    with pytest.raises(PreparedContextError):
        _item(_ref(), reference_id="pdiref_" + "1" * 40)


def _authorization() -> Authorization:
    """The plane reads only the session's Principal from its Authorization."""
    principal = Principal(PRINCIPAL, PrincipalKind.OPERATOR, authenticated=True)
    return cast("Authorization", SimpleNamespace(principal=principal))


def _answer() -> dict[str, Any]:
    passage = merge_hits(
        PROJECT, [("q1", [_passage("A")])], [("q1", [_metadata("B")])], EvidenceBudget()
    )
    return {
        "state": "searched",
        "project_id": PROJECT,
        "evidence": passage.evidence,
        "queries": [{"query_id": "q1", "passage_explanation": "matched"}],
        "counts": passage.counts(),
        "relations": {"conflicts": []},
    }


@pytest.mark.parametrize(
    ("gather", "hints"),
    [(None, (PROJECT,)), (_answer, ()), (_answer, (PROJECT, "prj_pdisixunit0002"))],
    ids=["switch-off", "no-project", "two-projects"],
)
def test_the_plane_is_not_admitted_without_switch_or_one_project(
    gather: object, hints: tuple[str, ...]
) -> None:
    fn = None if gather is None else (lambda _project, _query: _answer())
    gathered, summary = project_document_plane(
        fn, authorization=_authorization(), query=SearchQuery("switchgear"), subject_hints=hints
    )
    assert summary is None and gathered.evidence == []
    assert [c.state for c in gathered.coverage] == [CoverageState.NOT_ADMITTED]


def test_the_plane_labels_metadata_as_unread_and_is_never_cloud_eligible() -> None:
    gathered, summary = project_document_plane(
        lambda _project, _query: _answer(),
        authorization=_authorization(),
        query=SearchQuery("switchgear"),
        subject_hints=(PROJECT,),
    )
    texts = {item.project_document.item_id: item.text for item in gathered.evidence}  # type: ignore[union-attr]
    assert texts["B"].startswith(PDI_METADATA_TEXT)
    assert not texts["A"].startswith(PDI_METADATA_TEXT)
    assert summary is not None and summary["cloud_eligible"] is False
    assert all(item.classification is Classification.PRIVATE_LOCAL for item in gathered.evidence)


# --- meeting prep ------------------------------------------------------------------------


def _topics() -> tuple[Topic, ...]:
    return (
        Topic(
            topic_id(TopicKind.MEETING_TITLE, "Switchgear"),
            TopicKind.MEETING_TITLE,
            "Switchgear",
            None,
        ),
        Topic(
            topic_id(TopicKind.PENDING_DECISION, "Room choice"),
            TopicKind.PENDING_DECISION,
            "Room choice",
            None,
        ),
    )


class _Plan:
    def __init__(self, document: dict[str, object], version: int = 1) -> None:
        self.plan_document = document
        self.version_number = version


def test_the_plan_section_flags_open_decisions_and_reuses_an_unchanged_basis() -> None:
    topics = _topics()
    answer = _answer()
    for entry in answer["evidence"]:
        entry["query_ids"] = [topics[1].topic_id]
    first = documents_section(answer, topics=topics, project_id=PROJECT, latest=None)
    (decision,) = first["unresolved_decisions"]  # type: ignore[misc]
    assert decision["kind"] == "pending_decision" and len(decision["evidence_refs"]) == 2
    assert all(entry["open_decision_topic"] for entry in first["evidence"])  # type: ignore[union-attr]
    assert {entry["since_prior_plan"] for entry in first["evidence"]} == {"new"}  # type: ignore[union-attr]
    again = documents_section(
        answer,
        topics=topics,
        project_id=PROJECT,
        latest=_Plan({"project_documents": first}),  # type: ignore[arg-type]
    )
    assert again == first
    # One stored with the citations of before 2026-12-31 is made new once.
    before = json.loads(json.dumps(first))
    for entry in before["evidence"]:
        entry["citation"] = "[file: https://h.test/a.pdf | page:4]"
        entry.pop("citation_tag", None)
    made = documents_section(
        answer,
        topics=topics,
        project_id=PROJECT,
        latest=_Plan({"project_documents": before}),  # type: ignore[arg-type]
    )
    assert "https://h.test/a.pdf | page:4" not in json.dumps(made)


def test_reuse_off_labels_the_same_evidence_against_the_latest_plan() -> None:
    """F1: when another part of the plan forces a version, the labels are recomputed."""
    topics = _topics()
    first = documents_section(_answer(), topics=topics, project_id=PROJECT, latest=None)
    latest = _Plan({"project_documents": first}, version=3)
    again = documents_section(
        _answer(),
        topics=topics,
        project_id=PROJECT,
        latest=latest,  # type: ignore[arg-type]
        reuse=False,
    )
    assert {entry["since_prior_plan"] for entry in again["evidence"]} == {"unchanged"}  # type: ignore[union-attr]
    since = again["since_prior_plan"]
    assert since["labels_relative_to_version"] == 3 and since["unchanged"] == 2  # type: ignore[index]
    assert since["new"] == 0 and since["prior_had_documents"] is True  # type: ignore[index]


def test_a_no_longer_selected_document_is_named_only_while_readable() -> None:
    """F6: a prior document now unreadable (withheld, revoked, gone) is a count only."""
    topics = _topics()
    first = documents_section(_answer(), topics=topics, project_id=PROJECT, latest=None)
    latest = _Plan({"project_documents": first})
    narrowed = _answer()
    narrowed["evidence"] = [e for e in narrowed["evidence"] if e["ref"]["item_id"] == "A"]
    hidden = documents_section(
        narrowed,
        topics=topics,
        project_id=PROJECT,
        latest=latest,  # type: ignore[arg-type]
    )
    since = hidden["since_prior_plan"]
    assert since["no_longer_selected"] == [] and since["no_longer_selected_unreadable"] == 1  # type: ignore[index]
    assert since["no_longer_selected_total"] == 1  # type: ignore[index]
    narrowed["readable_prior"] = [("b!drive", "B")]
    shown = documents_section(
        narrowed,
        topics=topics,
        project_id=PROJECT,
        latest=latest,  # type: ignore[arg-type]
    )
    since = shown["since_prior_plan"]
    assert [gone["item_id"] for gone in since["no_longer_selected"]] == ["B"]  # type: ignore[index]
    assert since["no_longer_selected_unreadable"] == 0  # type: ignore[index]


def _bytes(value: object) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _worst_case() -> dict[str, Any]:
    """Every bounded list full and every string long: the section's worst case."""
    long = "x" * 5000
    hits = [
        _passage(f"I{index}", text=long, name=long, citation=long, web_url=long, path=long)
        for index in range(40)
    ]
    merged = merge_hits(PROJECT, [("q1", hits)], [], EvidenceBudget())
    row = {"subject": long, "other": long, "status": "candidate_only", "citation": long}
    return {
        "state": "searched",
        "project_id": PROJECT,
        "project_number": long,
        "evidence": [{**entry, "name": long, "citation": long} for entry in merged.evidence],
        "queries": [{"query_id": f"q{index}", "warnings": [long]} for index in range(50)],
        "counts": merged.counts(),
        "relations": {
            "alternates": [row] * 500,
            "record_links": [row] * 500,
            "conflicts": [row] * 500,
        },
        "changes": {"events": [{"name": long, "citation": long}] * 500},
        "citable": True,
    }


def test_the_section_is_bounded_and_degrades_in_the_worst_case() -> None:
    """F4: the section never exceeds its ceiling, and says what it dropped."""
    section = documents_section(_worst_case(), topics=_topics(), project_id=PROJECT, latest=None)
    size = _bytes(section)
    assert size <= MAX_PDI_SECTION_BYTES
    assert section["truncated"] in {"strings_cut", "details_dropped", "excerpts_dropped"}
    assert section["state"] == "searched" and section["citable"] is True


def test_the_plan_ceiling_holds_with_the_section_included() -> None:
    """F4: should the rest of the plan leave too little room, the section alone degrades."""
    section = documents_section(_worst_case(), topics=_topics(), project_id=PROJECT, latest=None)
    filler = "y" * (MAX_PLAN_DOCUMENT_BYTES - 8 * 1024)
    fitted = fit_plan_document({"topics": filler, "project_documents": section})
    assert _bytes(fitted) <= MAX_PLAN_DOCUMENT_BYTES
    assert fitted["topics"] == filler
    shrunk = fitted["project_documents"]
    assert shrunk["state"] == "truncated" and shrunk["truncated"] == "plan_ceiling"  # type: ignore[index]
    assert shrunk["evidence"] == []  # type: ignore[index]
    small = {"topics": "z", "project_documents": section}
    assert fit_plan_document(small) is small


@pytest.mark.parametrize(("state", "internal"), [("unavailable", False), ("internal_fault", True)])
def test_a_failed_gather_makes_only_this_plane_unavailable(state: str, internal: bool) -> None:
    """F7: the plane's fault is its coverage, never the whole `context.prepare`."""
    gathered, summary = project_document_plane(
        lambda _project, _query: {"state": state, "project_id": PROJECT, "evidence": []},
        authorization=_authorization(),
        query=SearchQuery("switchgear"),
        subject_hints=(PROJECT,),
    )
    assert summary is None and gathered.evidence == []
    assert gathered.unavailable and gathered.internal_fault is internal
    assert [c.state for c in gathered.coverage] == [CoverageState.UNAVAILABLE]


@pytest.mark.parametrize(
    ("gathered", "project", "state"),
    [
        (None, PROJECT, "not_composed"),
        ({"state": "not_granted"}, PROJECT, "not_granted"),
        ({"state": "not_registered"}, PROJECT, "not_registered"),
        ({"state": "unavailable"}, PROJECT, "unavailable"),
        ({"state": "internal_fault"}, PROJECT, "internal_fault"),
        (None, None, "no_project"),
    ],
)
def test_the_plan_section_withholds_with_a_safe_status(
    gathered: dict[str, object] | None, project: str | None, state: str
) -> None:
    section = documents_section(gathered, topics=_topics(), project_id=project, latest=None)
    assert section["state"] == state and section["evidence"] == []


def test_a_project_document_prep_ref_is_ids_only() -> None:
    raw = {
        "kind": "project_document",
        "project_id": PROJECT,
        "drive_id": "b!drive",
        "item_id": "A",
        "source_etag": "etag-A",
        "locator": "page:1",
    }
    ref = EvidenceRef.build(raw)
    assert ref.kind is PrepEvidenceKind.PROJECT_DOCUMENT
    assert ref.document() == raw
    assert ref.document_version() == (PROJECT, "b!drive", "A", "etag-A")
    with pytest.raises(PrepInvalidError):
        EvidenceRef.build({**raw, "excerpt": "copied text"})
    with pytest.raises(PrepInvalidError):
        EvidenceRef.build({**raw, "project_id": "not-a-project"})


def test_the_switch_defaults_off() -> None:
    assert Settings.model_fields["pdi_context_enabled"].default is False
    default = inspect.signature(ApplicationService).parameters["pdi_context_enabled"].default
    assert default is False
