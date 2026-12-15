"""WP-PDI-18: scoped authority and the adjudication workflow on a live server.

The `database` tier, on a disposable head-migrated clone: scoped decisions,
the status counts by scope, a reviewer's proposal with structured evidence,
deciding a proposal by its id, the full history chain, and `propagate` (a
measured equivalence that only ever proposes), through the real service and
the CLI's own argument handling. Every name, id, eTag and passage is SYNTHETIC.
"""

from __future__ import annotations

import json
from typing import Any, Final

import pytest

from my_pa.bootstrap import project_document_associations as cli
from my_pa.domain.project_documents.association import (
    AssociationClass,
    AssociationError,
    Authority,
    DecidedBy,
    Proposed,
    excerpt_hash,
)
from tests.database.test_project_document_associations import (
    A,
    U,
    _content,
    _decide,
    _read,
    _search,
    _service,
)
from tests.database.test_project_document_associations import related_scene as related_scene
from tests.database.test_project_document_reads import TEAM, _ready
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_relations import P1_TEXT
from tests.database.test_project_documents import PRINCIPAL, Scene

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
    assert association["authority"] == "controlling"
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
    assert scopes["vocabulary"] == "pdi-authority-scope-v1"
    assert scopes["live_by_area"] == {"site_environmental": 1, "dewatering": 1}
    assert scopes["scoped_records"] == 1
    assert scopes["controlling"] == {"scoped": 1, "unscoped": 0}
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING)
    scopes = _service(scene.engine).status(PRINCIPAL, scene.project_id)["scopes"]
    assert scopes["controlling"] == {"scoped": 1, "unscoped": 1}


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
    # Superseding the decision (narrower scope, stated) extends the chain.
    _cli(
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
    assert sorted(chain[proposal["record_id"]]["accepted_by"]) == sorted(
        [decision["record_id"], newest["record_id"]]
    )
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


# --- propagate ----------------------------------------------------------------------------------


def test_propagate_proposes_for_equivalent_documents_only_and_decides_nothing(
    related_scene: Scene,
) -> None:
    """P-2 holds P-1's passages exactly; D-1 and the two copies do not. Nothing
    about the folder, the name or the path is consulted."""
    scene = related_scene
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING, authority_scope=("mep",))
    (source,) = [r for r in _history(scene, "P-1") if r["live_head"]]
    before = _content(scene, "panel schedule")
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
    assert outcomes["below_threshold"] >= 2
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
    assert measured["shared_passages"] == measured["source_passages"] == len(P1_TEXT)
    assert measured["source_record_id"] == source["record_id"]
    assert proposal["proposed"] == {
        "association_class": "primary",
        "authority": "controlling",
        "authority_qualifier": None,
        "authority_scope": ["mep"],
    }
    assert _history(scene, "D-1") == []
    # Serving is unchanged: the proposal decided nothing.
    after = _content(scene, "panel schedule")
    assert [h["association"] for h in after["hits"]] == [h["association"] for h in before["hits"]]
    # Again: the open proposal is unchanged, nothing new appended.
    again = _service(scene.engine).propagate(
        PRINCIPAL, scene.project_id, from_record=source["record_id"], dry_run=False
    )
    assert again.outcomes["proposal_unchanged"] == 1 and again.record_ids == []
    # A decided document is never proposed for.
    _decide(scene, "P-2", A.RELATED, U.REFERENCE_ONLY)
    decided = _service(scene.engine).propagate(
        PRINCIPAL, scene.project_id, from_record=source["record_id"], dry_run=True
    )
    assert decided.outcomes["already_decided"] == 1 and decided.outcomes["equivalent"] == 0


def test_propagate_refuses_a_threshold_out_of_range_and_a_source_that_is_no_decision(
    related_scene: Scene,
) -> None:
    scene = related_scene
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
    # A lower threshold is recorded as stated (a measurement, not a guess).
    report = service.propagate(
        PRINCIPAL, scene.project_id, from_record=source["record_id"], threshold=0.5, dry_run=True
    )
    assert report.outcomes["equivalent"] == 1
