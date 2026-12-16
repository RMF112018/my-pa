"""WP-PDI-18: scoped authority and the adjudication workflow on a live server.

The `database` tier, on a disposable head-migrated clone: scoped decisions,
the status counts by scope, a reviewer's proposal with structured evidence,
deciding a proposal by its id, the full history chain, and `propagate` (a
measured equivalence that only ever proposes), through the real service and
the CLI's own argument handling. Every name, id, eTag and passage is SYNTHETIC.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.bootstrap import project_document_associations as cli
from my_pa.domain.project_documents.association import (
    AssociationClass,
    AssociationError,
    Authority,
    DecidedBy,
    ImportedDecision,
    OtherProject,
    Proposed,
    Scope,
    Target,
    excerpt_hash,
)
from tests.database.test_project_document_associations import (
    P2,
    A,
    U,
    _content,
    _decide,
    _read,
    _search,
    _service,
)
from tests.database.test_project_document_associations import related_scene as related_scene
from tests.database.test_project_document_reads import (
    CONTENT,
    ENRICHED,
    ENRICHMENT,
    INDEX,
    SHARED_ITEMS,
    TEAM,
    TEAM_ITEMS,
    _ready,
    _second_scene,
)
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_relations import SAME_BYTES, _pass
from tests.database.test_project_documents import PRINCIPAL, Scene, _project
from tests.pdi_publication_samples import two_libraries

pytestmark = pytest.mark.database

SITE: Final = ("site_environmental", "dewatering")


def _history(scene: Scene, item: str) -> list[dict[str, Any]]:
    return _service(scene.engine).history(PRINCIPAL, scene.project_id, TEAM, item)


def _cli(scene: Scene, *argv: str) -> dict[str, Any]:
    """The CLI's own parser, usage rules and command, on the scene's principal."""
    parser = cli._parser()
    args = parser.parse_args(list(argv))
    cli._usage(parser, args)
    return dict(cli._command(args, _service(scene.engine), PRINCIPAL))


# --- scoped decisions --------------------------------------------------------------------------


def test_a_scoped_decision_is_stored_served_and_counted(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=SITE)
    (record,) = [r for r in _history(scene, "E-1") if r["live_head"]]
    assert record["authority_scope"] == list(SITE)
    # Served everywhere, controlling only in scope.
    hit = _content(scene, "switchgear")["hits"][0]
    assert hit["item_id"] == "E-1"
    association = hit["association"]
    # Corrective cycle 1: `authority` is what is served; the decision's is stored.
    assert association["authority"] == "supporting"
    assert association["stored_authority"] == "controlling"
    assert association["authority_scope"] == list(SITE)
    assert association["contextual_authority"] == "supporting"
    assert association["contextual_basis"]["rule"] == "request_out_of_scope"
    # In scope by the question (here its context: the query names no area), but
    # the hit's passage (page 2, exclusions of a leveling: `cost_budget`) is not:
    # content_search applies the passage scope per hit.
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=("mep",))
    mixed = _content(scene, "trenching", scope_context="Electrical coordination")
    (hit,) = mixed["hits"]
    assert hit["association"]["contextual_basis"]["rule"] == "passage_out_of_scope"
    assert hit["association"]["contextual_basis"]["request_areas"] == ["mep"]
    assert hit["association"]["contextual_authority"] == "supporting"
    whole = _content(scene, "switchgear", scope_context="Electrical coordination")
    assert whole["hits"][0]["association"]["contextual_authority"] == "controlling"
    # A metadata hit (no passage) is bound to the request too: in scope, controlling.
    named = {hit["item_id"]: hit for hit in _search(scene, "electrical")["hits"]}
    assert named["E-1"]["association"]["contextual_authority"] == "controlling"
    assert named["E-1"]["association"]["contextual_basis"]["rule"] == "request_in_scope"
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=SITE)
    read = _read(scene, "E-1")
    assert read["item"]["association"]["contextual_authority"] == "supporting"
    status = _service(scene.engine).status(PRINCIPAL, scene.project_id)
    scopes = status["scopes"]
    assert scopes["vocabulary"] == "pdi-authority-scope-v2"
    assert scopes["live_by_area"] == {"site_environmental": 1, "dewatering": 1}
    assert scopes["scoped_records"] == 1
    assert scopes["controlling"] == {"scoped": 1, "unscoped": 0}
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING)
    scopes = _service(scene.engine).status(PRINCIPAL, scene.project_id)["scopes"]
    assert scopes["controlling"] == {"scoped": 1, "unscoped": 1}


def test_the_rollback_checklist_lists_and_clears_every_scoped_controlling_record(
    scene: Scene,
) -> None:
    """Corrective cycle 1 (B-5): `status` lists each scoped controlling record; the
    runbook's CLI supersedes each to `supporting`, which never widens."""
    _ready(scene)
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=SITE)
    _decide(scene, "P-1", A.PRIMARY, U.SUPPORTING, authority_scope=("mep",))  # not listed
    scopes = _service(scene.engine).status(PRINCIPAL, scene.project_id)["scopes"]
    assert scopes["warnings"] == ["scoped_controlling_records_widen_on_rollback"]
    (listed,) = scopes["scoped_controlling_records"]
    assert (listed["scope"], listed["drive_id"], listed["item_id"]) == ("item", TEAM, "E-1")
    assert (listed["decided_by"], listed["authority_scope"]) == ("owner", list(SITE))
    _cli(
        scene,
        "decide",
        "--project-id",
        scene.project_id,
        "--scope",
        listed["scope"],
        "--drive-id",
        listed["drive_id"],
        "--item-id",
        listed["item_id"],
        "--class",
        "primary",
        "--authority",
        "supporting",
        "--decided-by",
        listed["decided_by"],
        "--actor",
        "synthetic-operator",
        "--basis",
        "note:rollback-before-pre-wp18-release",
        "--expected-database",
        "unused",
    )
    scopes = _service(scene.engine).status(PRINCIPAL, scene.project_id)["scopes"]
    assert scopes["warnings"] == [] and scopes["scoped_controlling_records"] == []
    assert scopes["controlling"] == {"scoped": 0, "unscoped": 0}
    # Nothing is controlling for any question afterwards.
    for query, context in (("switchgear", None), ("dewatering", "Dewatering plan")):
        fields = {} if context is None else {"scope_context": context}
        for hit in _content(scene, query, **fields)["hits"]:
            assert hit["association"]["authority"] != "controlling"


# --- a reviewer's proposal and its decision ----------------------------------------------------


def test_a_reviewed_proposal_records_hashes_and_locators_never_text(scene: Scene) -> None:
    _ready(scene)
    proposed = _cli(
        scene,
        "propose",
        "--project-id",
        scene.project_id,
        "--drive-id",
        TEAM,
        "--item-id",
        "E-1",
        "--source-etag",
        "etag-e1",
        "--locator",
        "page:1",
        "--reviewer",
        "synthetic-reviewer",
        "--proposed-class",
        "primary",
        "--proposed-authority",
        "controlling",
        "--proposed-scope",
        "dewatering",
        "--proposed-scope",
        "site_environmental",
        "--expected-database",
        "unused",
    )
    assert proposed["outcomes"] == {"proposal_appended": 1}
    (proposal,) = _history(scene, "E-1")
    assert (proposal["decided_by"], proposal["association_class"]) == ("proposal", "unresolved")
    (evidence,) = proposal["evidence"]
    assert evidence == {
        "kind": "passage",
        "drive_id": TEAM,
        "item_id": "E-1",
        "source_etag": "etag-e1",
        "locator": "page:1",
        "page": 1,
        "excerpt_hash": excerpt_hash(
            "The electrical scope includes switchgear, conduit and lighting fixtures."
        ),
        "reviewer_id": "synthetic-reviewer",
        "lineage": evidence["lineage"],
    }
    assert evidence["lineage"]
    assert proposal["proposed"]["authority_scope"] == list(SITE)
    stored = json.dumps(_history(scene, "E-1"))
    assert "switchgear" not in stored and "conduit" not in stored
    # A proposal changes no serving.
    assert _content(scene, "switchgear")["hits"][0]["association"]["defaulted"] is True
    # A locator of no captured passage of that version, or another version, is refused.
    service = _service(scene.engine)
    for etag, locator in (("etag-e1", "page:9"), ("etag-old", "page:1")):
        with pytest.raises(AssociationError, match="evidence_locator_not_found"):
            service.propose_reviewed(
                PRINCIPAL,
                scene.project_id,
                drive_id=TEAM,
                item_id="E-1",
                source_etag=etag,
                locators=[locator],
                reviewer_id="synthetic-reviewer",
                proposed=None,
                note=None,
                dry_run=True,
            )
    with pytest.raises(AssociationError, match="evidence_required"):
        service.propose_reviewed(
            PRINCIPAL,
            scene.project_id,
            drive_id=TEAM,
            item_id="E-1",
            source_etag="etag-e1",
            locators=[],
            reviewer_id="synthetic-reviewer",
            proposed=None,
            note=None,
            dry_run=True,
        )


def test_deciding_a_proposal_by_id_links_it_and_history_shows_the_chain(scene: Scene) -> None:
    _ready(scene)
    service = _service(scene.engine)
    service.propose_reviewed(
        PRINCIPAL,
        scene.project_id,
        drive_id=TEAM,
        item_id="E-1",
        source_etag="etag-e1",
        locators=["page:1", "page:2"],
        reviewer_id="synthetic-reviewer",
        proposed=Proposed(AssociationClass.PRIMARY, Authority.CONTROLLING, None, SITE),
        note=None,
        dry_run=False,
    )
    (proposal,) = _history(scene, "E-1")
    assert [e["page"] for e in proposal["evidence"]] == [1, 2]
    decided = _cli(
        scene,
        "decide",
        "--project-id",
        scene.project_id,
        "--proposal",
        proposal["record_id"],
        "--decided-by",
        "owner",
        "--actor",
        "synthetic-owner",
        "--expected-database",
        "unused",
    )
    assert decided["outcomes"] == {"appended": 1}
    chain = {r["record_id"]: r for r in _history(scene, "E-1")}
    (decision,) = [r for r in chain.values() if r["decided_by"] == "owner"]
    assert decision["proposal_id"] == proposal["record_id"]
    assert (decision["association_class"], decision["authority"]) == ("primary", "controlling")
    assert decision["authority_scope"] == list(SITE)  # the proposal's suggestion
    assert decision["scope"] == "version" and decision["source_etag"] == "etag-e1"
    assert chain[proposal["record_id"]]["accepted_by"] == [decision["record_id"]]
    # Corrective cycle 1 (B-13): an accepted proposal is no longer open.
    with pytest.raises(AssociationError, match="proposal_not_open"):
        service.decide_proposal(
            PRINCIPAL,
            scene.project_id,
            proposal_id=proposal["record_id"],
            decided_by=DecidedBy.OWNER,
            actor_id="synthetic-owner",
            dry_run=True,
        )
    # Superseding the decision (narrower scope, stated) extends the chain.
    _cli(
        scene,
        "decide",
        "--project-id",
        scene.project_id,
        "--scope",
        "version",
        "--drive-id",
        TEAM,
        "--item-id",
        "E-1",
        "--source-etag",
        "etag-e1",
        "--decided-by",
        "owner",
        "--actor",
        "synthetic-owner",
        "--class",
        "primary",
        "--authority",
        "controlling",
        "--authority-scope",
        "dewatering",
        "--scope-note",
        "dewatering only",
        "--expected-database",
        "unused",
    )
    chain = {r["record_id"]: r for r in _history(scene, "E-1")}
    owner = [r for r in chain.values() if r["decided_by"] == "owner"]
    assert len(owner) == 2
    newest = next(r for r in owner if r["live_head"])
    assert newest["supersedes"] == decision["record_id"]
    assert chain[decision["record_id"]]["superseded_by"] == newest["record_id"]
    assert newest["authority_scope"] == ["dewatering"]
    assert newest["scope_note"] == "dewatering only"
    assert chain[proposal["record_id"]]["accepted_by"] == [decision["record_id"]]
    # Not a proposal, not this project's, and a decision with nothing to decide.
    for proposal_id, code in (
        (decision["record_id"], "proposal_not_found"),
        ("asc_" + "0" * 32, "proposal_not_found"),
    ):
        with pytest.raises(AssociationError, match=code):
            service.decide_proposal(
                PRINCIPAL,
                scene.project_id,
                proposal_id=proposal_id,
                decided_by=DecidedBy.OWNER,
                actor_id="synthetic-owner",
                dry_run=True,
            )


def test_a_proposal_without_a_suggestion_needs_a_stated_decision(scene: Scene) -> None:
    _ready(scene)
    service = _service(scene.engine)
    service.propose_reviewed(
        PRINCIPAL,
        scene.project_id,
        drive_id=TEAM,
        item_id="P-1",
        source_etag="etag-p1",
        locators=["page:1"],
        reviewer_id="synthetic-reviewer",
        proposed=None,
        note="synthetic",
        dry_run=False,
    )
    (proposal,) = _history(scene, "P-1")
    with pytest.raises(AssociationError, match="decision_required"):
        service.decide_proposal(
            PRINCIPAL,
            scene.project_id,
            proposal_id=proposal["record_id"],
            decided_by=DecidedBy.OWNER,
            actor_id="synthetic-owner",
            dry_run=True,
        )


@pytest.mark.parametrize(
    "argv",
    [
        ["decide", "--project-id", "p", "--decided-by", "owner", "--actor", "a", "--dry-run"],
        [
            "decide",
            "--project-id",
            "p",
            "--proposal",
            "asc_x",
            "--drive-id",
            "d",
            "--decided-by",
            "owner",
            "--actor",
            "a",
            "--dry-run",
        ],
        ["propose", "--project-id", "p", "--item-id", "i", "--dry-run"],
        [
            "propose",
            "--project-id",
            "p",
            "--drive-id",
            "d",
            "--item-id",
            "i",
            "--source-etag",
            "e",
            "--reviewer",
            "r",
            "--locator",
            "page:1",
            "--proposed-class",
            "primary",
            "--dry-run",
        ],
        ["propagate", "--project-id", "p", "--dry-run"],
    ],
    ids=[
        "decide_no_target",
        "proposal_and_target",
        "propose_no_evidence",
        "half_proposed",
        "no_from",
    ],
)
def test_the_cli_refuses_an_incomplete_workflow_command(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2


# --- proposal inheritance (corrective cycle 1, B-3 and B-13) ---------------------------------


def _open_proposal(scene: Scene, proposed: Proposed | None) -> str:
    _ready(scene)
    _service(scene.engine).propose_reviewed(
        PRINCIPAL,
        scene.project_id,
        drive_id=TEAM,
        item_id="E-1",
        source_etag="etag-e1",
        locators=["page:1"],
        reviewer_id="synthetic-reviewer",
        proposed=proposed,
        note=None,
        dry_run=False,
    )
    (proposal,) = _history(scene, "E-1")
    return str(proposal["record_id"])


def _decide_cli(scene: Scene, proposal_id: str, *extra: str) -> dict[str, Any]:
    return _cli(
        scene,
        "decide",
        "--project-id",
        scene.project_id,
        "--proposal",
        proposal_id,
        "--decided-by",
        "owner",
        "--actor",
        "synthetic-owner",
        *extra,
        "--expected-database",
        "unused",
    )


def _other(scene: Scene) -> OtherProject:
    """A second registered project the suggestion names."""
    return OtherProject(_project(scene.engine), A.PRIMARY, U.SUPPORTING)


def _suggested(other: OtherProject) -> Proposed:
    return Proposed(A.MULTI_PROJECT, U.CONTROLLING, "governing", SITE, other_projects=(other,))


def _filled(extra: list[str], other: OtherProject) -> list[str]:
    return [value.replace("OTHER", other.project_id) for value in extra]


@pytest.mark.parametrize(
    "extra",
    [
        ["--class", "primary"],
        ["--authority", "supporting"],
        ["--qualifier", "other_code"],
        ["--authority-scope", "structural"],  # widens: not inside the suggestion
        ["--authority-scope", "dewatering", "--authority-scope", "structural"],
        ["--no-scope"],  # would make a scoped controlling suggestion unscoped
        ["--other-project", "OTHER:primary:controlling"],
        ["--other-project", "OTHER:primary:supporting", "--other-project", "OTHER:related:none"],
    ],
    ids=lambda extra: "-".join(extra),
)
def test_a_flag_that_differs_from_the_proposal_is_refused(scene: Scene, extra: list[str]) -> None:
    other = _other(scene)
    proposal_id = _open_proposal(scene, _suggested(other))
    with pytest.raises(AssociationError, match="proposal_override_conflict"):
        _decide_cli(scene, proposal_id, *_filled(extra, other))
    assert [r["decided_by"] for r in _history(scene, "E-1")] == ["proposal"]


def test_the_decision_inherits_every_proposed_field(scene: Scene) -> None:
    other = _other(scene)
    proposal_id = _open_proposal(scene, _suggested(other))
    report = _decide_cli(scene, proposal_id)
    assert report["outcomes"] == {"appended": 1}
    (decision,) = [r for r in _history(scene, "E-1") if r["decided_by"] == "owner"]
    assert (decision["association_class"], decision["authority"]) == (
        "multi_project",
        "controlling",
    )
    assert decision["authority_qualifier"] == "governing"
    assert decision["authority_scope"] == list(SITE)  # never dropped silently
    assert decision["other_projects"] == [other.document()]


@pytest.mark.parametrize(
    ("extra", "scope"),
    [
        (["--authority-scope", "dewatering"], ["dewatering"]),
        (
            ["--class", "multi_project", "--authority", "controlling", "--qualifier", "governing"],
            list(SITE),
        ),
        (["--other-project", "OTHER:primary:supporting"], list(SITE)),
    ],
    ids=["narrower-scope", "restating-the-suggestion", "restating-the-other-project"],
)
def test_a_flag_that_narrows_or_restates_the_proposal_is_honoured(
    scene: Scene, extra: list[str], scope: list[str]
) -> None:
    other = _other(scene)
    proposal_id = _open_proposal(scene, _suggested(other))
    _decide_cli(scene, proposal_id, *_filled(extra, other))
    (decision,) = [r for r in _history(scene, "E-1") if r["decided_by"] == "owner"]
    assert decision["authority_scope"] == scope
    assert decision["other_projects"] == [other.document()]


def test_no_scope_is_honoured_only_where_it_widens_nothing(scene: Scene) -> None:
    proposal_id = _open_proposal(scene, Proposed(A.PRIMARY, U.SUPPORTING, None, SITE))
    _decide_cli(scene, proposal_id, "--no-scope")
    (decision,) = [r for r in _history(scene, "E-1") if r["decided_by"] == "owner"]
    assert (decision["authority"], decision["authority_scope"]) == ("supporting", None)


def test_a_superseded_proposal_is_not_open(scene: Scene) -> None:
    proposal_id = _open_proposal(scene, _suggested(_other(scene)))
    # A newer proposal for the same slot supersedes the first.
    _service(scene.engine).propose_reviewed(
        PRINCIPAL,
        scene.project_id,
        drive_id=TEAM,
        item_id="E-1",
        source_etag="etag-e1",
        locators=["page:2"],
        reviewer_id="synthetic-reviewer",
        proposed=Proposed(A.PRIMARY, U.SUPPORTING),
        note=None,
        dry_run=False,
    )
    assert len(_history(scene, "E-1")) == 2
    with pytest.raises(AssociationError, match="proposal_not_open"):
        _decide_cli(scene, proposal_id)


# --- propagate ----------------------------------------------------------------------------------

#: Six distinct passages: P-2 holds exactly these, D-1 these and four more.
SIX: Final = tuple((f"page:{n}", f"Synthetic panel feeder note number {n}.") for n in range(1, 7))
TEN: Final = (*SIX, *((f"page:{n}", f"Synthetic site grading note {n}.") for n in range(7, 11)))


@pytest.fixture
def equivalence_scene(scene: Scene) -> Scene:
    """P-1 and P-2 hold the same six passages; D-1 holds them and four more;
    the SAME copies hold one passage each."""
    project = scene.project
    observed = "2026-12-01T00:00:00Z"
    idx = project.index(two_libraries((*TEAM_ITEMS, P2), SHARED_ITEMS), observed=observed)
    project.point(INDEX, idx)
    project.point(ENRICHMENT, project.enrichment(ENRICHED, dependency=idx, observed=observed))
    objects = [
        project.content_object("Team", "P-1", "etag-p1", SIX),
        project.content_object("Team", "P-2", "etag-p2", SIX),
        project.content_object("Team", "D-1", "etag-d1", TEN),
        project.content_object(
            "Team", "SAME", "etag-same-team", (("page:1", "Copy."),), source_sha256=SAME_BYTES
        ),
        project.content_object(
            "Shared", "SAME", "etag-same-shared", (("page:1", "Copy."),), source_sha256=SAME_BYTES
        ),
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))
    scene.register(enable=(INDEX, ENRICHMENT, CONTENT))
    assert scene.settle()["index_admitted"] == 1
    _pass(scene.engine).run(PRINCIPAL)
    return scene


def test_propagate_proposes_for_equivalent_documents_only_and_decides_nothing(
    equivalence_scene: Scene,
) -> None:
    """P-2 holds P-1's passages exactly. D-1 holds them too but four more of its
    own, so it is equivalent one way only (corrective cycle 1, B-10: coverage is
    measured both ways); the one-passage copies are too small to measure. Nothing
    about the folder, the name or the path is consulted."""
    scene = equivalence_scene
    other = _other(scene)
    _decide(
        scene,
        "P-1",
        A.MULTI_PROJECT,
        U.CONTROLLING,
        authority_scope=("mep",),
        others=(other,),
    )
    (source,) = [r for r in _history(scene, "P-1") if r["live_head"]]
    before = _content(scene, "feeder")
    report = _cli(
        scene,
        "propagate",
        "--project-id",
        scene.project_id,
        "--from-record",
        source["record_id"],
        "--expected-database",
        "unused",
    )
    outcomes = report["outcomes"]
    assert outcomes["equivalent"] == 1 and outcomes["proposal_appended"] == 1
    assert outcomes["below_threshold"] == 1  # D-1: 6 shared of its 10
    assert outcomes["too_few_passages"] >= 2  # the copies (and the 1-passage E-1)
    (proposal,) = _history(scene, "P-2")
    assert (proposal["decided_by"], proposal["association_class"], proposal["authority"]) == (
        "proposal",
        "unresolved",
        "none",
    )
    (measured,) = proposal["evidence"]
    assert measured["kind"] == "equivalence"
    assert measured["method"] == "passage_sha256_coverage_v1"
    assert measured["coverage"] == 1.0 and measured["threshold"] == 0.9
    assert measured["shared_passages"] == measured["source_passages"] == len(SIX)
    assert measured["candidate_passages"] == len(SIX)
    assert measured["source_record_id"] == source["record_id"]
    assert proposal["proposed"] == {
        "association_class": "multi_project",
        "authority": "controlling",
        "authority_qualifier": None,
        "authority_scope": ["mep"],
        "other_projects": [other.document()],
    }
    assert _history(scene, "D-1") == []
    # Serving is unchanged: the proposal decided nothing.
    after = _content(scene, "feeder")
    assert [h["association"] for h in after["hits"]] == [h["association"] for h in before["hits"]]
    # Again: the open proposal is unchanged, nothing new appended.
    again = _service(scene.engine).propagate(
        PRINCIPAL, scene.project_id, from_record=source["record_id"], dry_run=False
    )
    assert again.outcomes["proposal_unchanged"] == 1 and again.record_ids == []
    # Accepting it inherits the other project too (B-3).
    decided = _decide_cli(scene, str(proposal["record_id"]))
    assert decided["outcomes"] == {"appended": 1}
    (decision,) = [r for r in _history(scene, "P-2") if r["decided_by"] == "owner"]
    assert decision["other_projects"] == [other.document()]
    assert decision["authority_scope"] == ["mep"]
    # A decided document is never proposed for.
    again = _service(scene.engine).propagate(
        PRINCIPAL, scene.project_id, from_record=source["record_id"], dry_run=True
    )
    assert again.outcomes["already_decided"] == 1 and again.outcomes["equivalent"] == 0


def test_propagate_refuses_a_threshold_out_of_range_and_a_source_that_is_no_decision(
    equivalence_scene: Scene,
) -> None:
    scene = equivalence_scene
    service = _service(scene.engine)
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING)
    (source,) = _history(scene, "P-1")
    for threshold in (0.49, 1.01):
        with pytest.raises(AssociationError, match="threshold"):
            service.propagate(
                PRINCIPAL,
                scene.project_id,
                from_record=source["record_id"],
                threshold=threshold,
                dry_run=True,
            )
    with pytest.raises(AssociationError, match="source_not_a_decision"):
        service.propagate(PRINCIPAL, scene.project_id, from_record="asc_" + "0" * 32, dry_run=True)
    # A lower threshold is recorded as stated (a measurement, not a guess): D-1's
    # 0.6 coverage now reaches it.
    report = service.propagate(
        PRINCIPAL, scene.project_id, from_record=source["record_id"], threshold=0.5, dry_run=True
    )
    assert report.outcomes["equivalent"] == 2


def test_propagate_refuses_a_source_of_fewer_than_five_passages(related_scene: Scene) -> None:
    """Corrective cycle 1 (B-10): P-1 of the relation scene holds one passage."""
    scene = related_scene
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING)
    (source,) = _history(scene, "P-1")
    with pytest.raises(AssociationError, match="source_too_small"):
        _service(scene.engine).propagate(
            PRINCIPAL, scene.project_id, from_record=source["record_id"], dry_run=True
        )


# --- proposal target (corrective cycle 1, B-7) ---------------------------------------------------


def _naming(proposal_id: str, **target: str | None) -> ImportedDecision:
    return ImportedDecision(
        target=Target(
            Scope(target.get("scope") or "version"),
            TEAM,
            target.get("item") or "E-1",
            target.get("etag", "etag-e1"),
        ),
        association_class=A.PRIMARY,
        authority=U.SUPPORTING,
        decided_by=DecidedBy.OWNER,
        actor_id="synthetic-owner",
        proposal_id=proposal_id,
    )


@pytest.mark.parametrize(
    "target",
    [
        {"item": "P-1", "etag": "etag-p1"},  # another item
        {"etag": "etag-old"},  # another version of the same item
        {"item": "P-1", "scope": "item", "etag": None},  # another item, item scope
    ],
    ids=["other-item", "other-version", "other-item-scope"],
)
def test_a_decision_naming_a_proposal_of_another_document_is_refused(
    scene: Scene, target: dict[str, str | None]
) -> None:
    proposal_id = _open_proposal(scene, None)
    service = _service(scene.engine)
    with pytest.raises(AssociationError, match="proposal_target_mismatch"):
        service.apply(PRINCIPAL, scene.project_id, [_naming(proposal_id, **target)], dry_run=True)
    # The same decision about the proposal's own document is accepted.
    accepted = service.apply(PRINCIPAL, scene.project_id, [_naming(proposal_id)], dry_run=True)
    assert accepted.outcomes == {"appended": 1}


@pytest.mark.parametrize(("item", "etag"), [("P-1", "etag-p1"), ("E-1", "etag-old")])
def test_a_v2_decisions_file_naming_a_proposal_of_another_document_is_refused(
    scene: Scene, item: str, etag: str
) -> None:
    proposal_id = _open_proposal(scene, None)
    service = _service(scene.engine)

    def file(item: str, etag: str) -> bytes:
        return json.dumps(
            {
                "schema": "pdi-association-decisions-v2",
                "project_id": scene.project_id,
                "decisions": [
                    {
                        "scope": "version",
                        "drive_id": TEAM,
                        "item_id": item,
                        "source_etag": etag,
                        "association_class": "primary",
                        "authority": "supporting",
                        "decided_by": "owner",
                        "actor_id": "synthetic-owner",
                        "proposal_id": proposal_id,
                    }
                ],
            }
        ).encode()

    with pytest.raises(AssociationError, match="proposal_target_mismatch"):
        service.import_file(PRINCIPAL, file(item, etag), dry_run=True)
    assert service.import_file(PRINCIPAL, file("E-1", "etag-e1"), dry_run=True).outcomes == {
        "appended": 1
    }


# --- corrective cycle 2: no folder-level exclusion (owner decision D1) -------------------------


def _path_rule_argv(scene: Scene, klass: str, authority: str) -> list[str]:
    return [
        "decide",
        "--project-id",
        scene.project_id,
        "--scope",
        "path_rule",
        "--drive-id",
        TEAM,
        "--path-prefix",
        "Team/Bids",
        "--class",
        klass,
        "--authority",
        authority,
        "--decided-by",
        "rule",
        "--actor",
        "synthetic-operator",
        "--expected-database",
        "unused",
    ]


@pytest.mark.parametrize(
    ("klass", "authority"),
    [
        ("unrelated", "none"),
        ("external_reference", "reference_only"),
        ("related", "supporting"),
        ("unresolved", "none"),
        ("primary", "reference_only"),
        ("multi_project", "none"),
    ],
)
def test_a_path_rule_that_hides_or_downgrades_is_refused(
    scene: Scene, klass: str, authority: str
) -> None:
    _ready(scene)
    with pytest.raises(AssociationError, match="path_rule_exclusion_refused"):
        _cli(scene, *_path_rule_argv(scene, klass, authority))
    data = json.dumps(
        {
            "schema": "pdi-association-decisions-v1",
            "project_id": scene.project_id,
            "decisions": [
                {
                    "scope": "path_rule",
                    "drive_id": TEAM,
                    "path_prefix": "Team/Bids",
                    "association_class": klass,
                    "authority": authority,
                    "decided_by": "rule",
                    "actor_id": "synthetic-operator",
                }
            ],
        }
    ).encode()
    with pytest.raises(AssociationError, match="path_rule_exclusion_refused"):
        _service(scene.engine).import_file(PRINCIPAL, data, dry_run=True)
    assert _service(scene.engine).listing(PRINCIPAL, scene.project_id) == []


@pytest.mark.parametrize("klass", ["primary", "multi_project"])
def test_a_path_rule_never_grants_controlling(scene: Scene, klass: str) -> None:
    """D1 clarification: controlling is per document only, never folder-wide."""
    _ready(scene)
    with pytest.raises(AssociationError, match="path_rule_controlling_refused"):
        _cli(scene, *_path_rule_argv(scene, klass, "controlling"))
    data = json.dumps(
        {
            "schema": "pdi-association-decisions-v1",
            "project_id": scene.project_id,
            "decisions": [
                {
                    "scope": "path_rule",
                    "drive_id": TEAM,
                    "path_prefix": "Team/Bids",
                    "association_class": klass,
                    "authority": "controlling",
                    "decided_by": "rule",
                    "actor_id": "synthetic-operator",
                }
            ],
        }
    ).encode()
    with pytest.raises(AssociationError, match="path_rule_controlling_refused"):
        _service(scene.engine).import_file(PRINCIPAL, data, dry_run=True)
    assert _service(scene.engine).listing(PRINCIPAL, scene.project_id) == []
    # The same grant per document is accepted.
    assert _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING)["outcomes"] == {"appended": 1}


def test_status_warns_of_a_stored_controlling_path_rule(scene: Scene) -> None:
    _ready(scene)
    _decide(  # stored as before the clarification (the helper writes it so)
        scene,
        None,
        A.PRIMARY,
        U.CONTROLLING,
        decided_by=DecidedBy.RULE,
        scope=Scope.PATH_RULE,
        prefix="Team/Bids",
    )
    rules = _service(scene.engine).status(PRINCIPAL, scene.project_id)["path_rules"]
    assert len(rules["live_controlling"]) == 1 and rules["live_exclusions"] == []
    assert rules["warnings"] == ["path_rule_controlling_live"]


def test_a_path_rule_that_neither_hides_nor_downgrades_is_still_accepted(scene: Scene) -> None:
    _ready(scene)
    report = _cli(scene, *_path_rule_argv(scene, "primary", "supporting"))
    assert report["outcomes"] == {"appended": 1}
    # Revoking a path rule is never refused.
    revoked = _service(scene.engine).revoke(
        PRINCIPAL,
        scene.project_id,
        decided_by=DecidedBy.RULE,
        target=Target(Scope.PATH_RULE, TEAM, None, None, "Team/Bids"),
        actor_id="synthetic-operator",
        note=None,
        dry_run=True,
    )
    assert revoked.outcomes == {"appended": 1}


def test_a_path_prefix_only_proposes_per_document(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "G-1", A.PRIMARY, U.SUPPORTING)  # decided: never proposed for
    before = _content(scene, "switchgear")
    report = _cli(
        scene,
        "propose",
        "--project-id",
        scene.project_id,
        "--drive-id",
        TEAM,
        "--path-prefix",
        "Team/Bids",
        "--reviewer",
        "synthetic-reviewer",
        "--proposed-class",
        "external_reference",
        "--proposed-authority",
        "reference_only",
        "--expected-database",
        "unused",
    )
    assert report["outcomes"]["under_prefix"] == 2
    assert report["outcomes"]["already_decided"] == 1
    assert report["outcomes"]["proposal_appended"] == 1
    listed = _service(scene.engine).listing(PRINCIPAL, scene.project_id)
    assert all(record["scope"] != "path_rule" for record in listed)
    (proposal,) = [r for r in listed if r["decided_by"] == "proposal"]
    assert (proposal["item_id"], proposal["scope"]) == ("E-1", "version")
    assert (proposal["association_class"], proposal["authority"]) == ("unresolved", "none")
    assert proposal["proposed"]["association_class"] == "external_reference"
    # Serving is unchanged: the prefix decided nothing.
    after = _content(scene, "switchgear")
    assert [h["association"] for h in after["hits"]] == [h["association"] for h in before["hits"]]


def test_status_warns_of_a_stored_path_rule_exclusion(scene: Scene) -> None:
    _ready(scene)
    status = _service(scene.engine).status(PRINCIPAL, scene.project_id)
    assert status["path_rules"] == {
        "live": 0,
        "live_exclusions": [],
        "live_controlling": [],
        "warnings": [],
    }
    # A rule stored before D1 (the helper writes it as such) is still served...
    _decide(
        scene,
        None,
        A.EXTERNAL_REFERENCE,
        U.REFERENCE_ONLY,
        decided_by=DecidedBy.RULE,
        scope=Scope.PATH_RULE,
        prefix="Team/Bids",
    )
    rules = _service(scene.engine).status(PRINCIPAL, scene.project_id)["path_rules"]
    assert rules["live"] == 1 and len(rules["live_exclusions"]) == 1
    assert rules["warnings"] == ["path_rule_exclusions_live"]
    # ...and reported until revoked.
    _service(scene.engine).revoke(
        PRINCIPAL,
        scene.project_id,
        decided_by=DecidedBy.RULE,
        target=Target(Scope.PATH_RULE, TEAM, None, None, "Team/Bids"),
        actor_id="synthetic-operator",
        note=None,
        dry_run=False,
    )
    rules = _service(scene.engine).status(PRINCIPAL, scene.project_id)["path_rules"]
    assert rules["warnings"] == [] and rules["live"] == 0


# --- corrective cycle 2: low residuals ---------------------------------------------------------


def test_the_rollback_checklist_lists_a_scoped_grant_of_controlling_to_another_project(
    scene: Scene, tmp_path: Path
) -> None:
    _ready(scene)
    second = _second_scene(scene, tmp_path)  # registered: it has a status of its own
    granted = OtherProject(second.project_id, A.PRIMARY, U.CONTROLLING)
    _decide(scene, "E-1", A.MULTI_PROJECT, U.SUPPORTING, authority_scope=SITE, others=(granted,))
    for project in (scene.project_id, granted.project_id):
        scopes = _service(scene.engine).status(PRINCIPAL, project)["scopes"]
        assert scopes["warnings"] == ["scoped_controlling_records_widen_on_rollback"], project
        (listed,) = scopes["scoped_controlling_records"]
        assert (listed["item_id"], listed["project_id"]) == ("E-1", scene.project_id)
    # Supporting everywhere: nothing to list.
    plain = OtherProject(granted.project_id, A.PRIMARY, U.SUPPORTING)
    _decide(scene, "E-1", A.MULTI_PROJECT, U.SUPPORTING, authority_scope=SITE, others=(plain,))
    scopes = _service(scene.engine).status(PRINCIPAL, scene.project_id)["scopes"]
    assert scopes["scoped_controlling_records"] == [] and scopes["warnings"] == []


def _file_naming(scene: Scene, proposal_id: str, **fields: object) -> bytes:
    decision: dict[str, object] = {
        "scope": "version",
        "drive_id": TEAM,
        "item_id": "E-1",
        "source_etag": "etag-e1",
        "decided_by": "owner",
        "actor_id": "synthetic-owner",
        "proposal_id": proposal_id,
        **fields,
    }
    return json.dumps(
        {
            "schema": "pdi-association-decisions-v2",
            "project_id": scene.project_id,
            "decisions": [decision],
        }
    ).encode()


def test_an_imported_decision_naming_a_proposal_follows_it_and_needs_it_open(
    scene: Scene,
) -> None:
    other = _other(scene)
    proposal_id = _open_proposal(scene, _suggested(other))
    service = _service(scene.engine)
    suggestion: dict[str, object] = {
        "association_class": "multi_project",
        "authority": "controlling",
        "authority_qualifier": "governing",
        "authority_scope": list(SITE),
        "other_projects": [other.document()],
    }
    for changed in (
        {"authority": "supporting"},
        {"authority_scope": ["structural"]},
        {"authority_scope": None},  # unscoped controlling: wider than the suggestion
        {"authority_qualifier": None},
        {
            "other_projects": [
                {
                    "project_id": other.project_id,
                    "association_class": "primary",
                    "authority": "controlling",
                }
            ]
        },
    ):
        fields = {k: v for k, v in {**suggestion, **changed}.items() if v is not None}
        with pytest.raises(AssociationError, match="proposal_override_conflict"):
            service.import_file(PRINCIPAL, _file_naming(scene, proposal_id, **fields), dry_run=True)
    accepted = _file_naming(scene, proposal_id, **suggestion)
    assert service.import_file(PRINCIPAL, accepted, dry_run=False).outcomes == {"appended": 1}
    # The same file again is an idempotent no-op...
    assert service.import_file(PRINCIPAL, accepted, dry_run=False).outcomes == {"unchanged": 1}
    # ...but a new decision naming the accepted proposal is refused.
    narrower = _file_naming(scene, proposal_id, **{**suggestion, "authority_scope": ["dewatering"]})
    with pytest.raises(AssociationError, match="proposal_not_open"):
        service.import_file(PRINCIPAL, narrower, dry_run=True)
