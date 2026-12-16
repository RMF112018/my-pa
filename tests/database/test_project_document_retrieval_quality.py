"""WP-PDI-16: retrieval quality on a SYNTHETIC corpus, measured by the v2 harness.

The corpus holds one or more cases per ranking v4 technique (the key is
`tests/fixtures/pdi_retrieval_quality_v2_key.json`):

* lexicon: a sheet number, a CSI section and a numbered RFI spelled differently
  in the query and the text, and a synonym (`geotech` / `geotechnical`);
* document roles: a study (role `report`) and a bid tab (role `leveling`)
  behind eleven lexically stronger notes of no role;
* revisions: `Rev 2` and `Rev 3` of one sheet, the older lexically stronger;
* best passage per document and locators: one document with twelve matching
  passages (the best on page 3) beside nine weaker documents;
* hybrid fusion: the same cases in hybrid mode through the FAKE concept model;
* authority: two identical passages, one decided `external_reference`.

Run with `PDI16_REPORT_OUT=<file>` to keep the v2 report (the handoff's
before/after numbers: the same test file run on the base commit writes the
before report). Everything here is SYNTHETIC; no model, no network.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.project_document_benchmark import QuerySemantics, run_benchmark_v2
from my_pa.application.project_document_reads import ContentSearchRequest
from my_pa.bootstrap import project_document_benchmark as cli
from my_pa.domain.project_documents.benchmark_v2 import load_key
from tests.database.test_project_document_associations import NOW, A, U, _call, _decide
from tests.database.test_project_document_reads import CONTENT, ENRICHMENT, INDEX
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_semantic import (
    MODEL,
    ConceptModel,
    concept_vector,
    semantic_index,
)
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Enrichment, Item, two_libraries

pytestmark = pytest.mark.database

KEY: Final = Path(__file__).parents[1] / "fixtures" / "pdi_retrieval_quality_v2_key.json"
FAKE: Final = QuerySemantics(model=MODEL, embed=concept_vector)

_PUMP_FILLER: Final = " Pump vendors and pump spares are listed; pump curves are attached." * 3
_NEUTRAL: Final = " The station sits on a slab with a fence, a gate and a gravel drive." * 4 + " "

DOCUMENTS: Final[tuple[tuple[Item, tuple[tuple[str, str], ...]], ...]] = (
    (
        Item("L-1", "Team/Electrical/Feeder study.pdf", "etag-l1"),
        (("page:1", "Feeder sizing for the main switchboard is shown on sheet E101."),),
    ),
    (
        Item("L-2", "Team/Specs/Concrete section.pdf", "etag-l2"),
        (("page:1", "Section 033000 cast-in-place concrete: curing and finishing."),),
    ),
    (
        Item("L-3", "Team/Reports/Soils memo.pdf", "etag-l3"),
        (("page:1", "Geotechnical findings: bearing capacity of the native sand is adequate."),),
    ),
    (
        Item("L-4", "Team/Questions/Footing question.pdf", "etag-l4"),
        (("page:1", "RFI-007: footing depth at grid C clarified by the engineer."),),
    ),
    (
        Item("RL-1", "Team/Groundwater/Groundwater study.pdf", "etag-rl1"),
        (("page:1", "The dewatering approach for the excavation is described below."),),
    ),
    *(
        (
            Item(f"LOG-{n:02d}", f"Team/Field/Daily note {n:02d}.pdf", f"etag-log{n:02d}"),
            (
                (
                    "page:1",
                    f"Day {n}: dewatering pumps ran; dewatering continued; dewatering "
                    f"discharge sampled; dewatering wells checked (entry {n}).",
                ),
            ),
        )
        for n in range(1, 12)
    ),
    (
        Item("BL-1", "Team/Bids/Roofing bid tab.xlsx", "etag-bl1"),
        (("sheet:Summary", "Roofing bidders compared: base bid and alternates."),),
    ),
    *(
        (
            Item(f"RF-{n:02d}", f"Team/Field/Roof walk {n:02d}.pdf", f"etag-rf{n:02d}"),
            (
                (
                    "page:1",
                    f"Walk {n}: roofing membrane, roofing flashing, roofing drains and "
                    f"roofing curbs inspected (walk {n}).",
                ),
            ),
        )
        for n in range(1, 12)
    ),
    (
        Item("RV-2", "Team/Drawings/Site plan Rev 2.pdf", "etag-rv2"),
        (("page:1", "Grading and drainage: drainage swales, drainage inlets, grading slopes."),),
    ),
    (
        Item("RV-3", "Team/Drawings/Site plan Rev 3.pdf", "etag-rv3"),
        (("page:1", "Grading and drainage revised per review comments."),),
    ),
    (
        Item("LC-1", "Team/Mechanical/Lift station manual.pdf", "etag-lc1"),
        tuple(
            (
                f"page:{page}",
                "Pump control sequence: the pump control panel starts the lead pump; "
                "pump control alarms are listed."
                if page == 3
                else f"Section {page}." + _PUMP_FILLER + _NEUTRAL + "Control wiring is by others.",
            )
            for page in range(1, 13)
        ),
    ),
    *(
        (
            Item(f"N-{n:02d}", f"Team/Mechanical/Field note {n:02d}.pdf", f"etag-n{n:02d}"),
            (("page:1", f"Note {n}: the pump has a local control switch."),),
        )
        for n in range(1, 10)
    ),
    (
        Item("A-1", "Team/Fire/Riser notes.pdf", "etag-a1"),
        (("page:1", "Fire alarm riser diagram notes for the north stair."),),
    ),
    (
        Item("A-2", "Team/Fire/Riser notes copy.pdf", "etag-a2"),
        (("page:1", "Fire alarm riser diagram notes for the north stair."),),
    ),
)


def _corpus(scene: Scene) -> None:
    project = scene.project
    observed = "2026-12-01T00:00:00Z"
    team = (
        Item("F-team", "Team/Field", "etag-folder", kind="folder"),
        *(item for item, _ in DOCUMENTS),
    )
    idx = project.index(two_libraries(team, ()), observed=observed)
    project.point(INDEX, idx)
    enriched = {"Team": (Enrichment("L-1", "etag-l1", doc_type="Study"),)}
    project.point(ENRICHMENT, project.enrichment(enriched, dependency=idx, observed=observed))
    objects = [
        project.content_object("Team", item.item_id, item.etag, passages)
        for item, passages in DOCUMENTS
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))
    scene.register(enable=(INDEX, ENRICHMENT, CONTENT))
    assert scene.settle()["index_admitted"] == 1
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert service.run(PRINCIPAL).outcome == "indexed"


def _report(scene: Scene) -> dict[str, Any]:
    key = load_key(KEY.read_bytes())
    report: dict[str, Any] = run_benchmark_v2(
        key,
        open_reads=cli.read_only_reads(scene.engine, principal_id=PRINCIPAL, now=NOW),
        project_id=scene.project_id,
        semantics=FAKE,
    )
    out = os.environ.get("PDI16_REPORT_OUT")
    if out:
        Path(out).write_text(json.dumps(report, indent=2, sort_keys=True, default=str) + "\n")
    return report


def _content(scene: Scene, query: str, **fields: object) -> dict[str, Any]:
    request = ContentSearchRequest.build(project_id=scene.project_id, query=query, **fields)
    found: dict[str, Any] = _call(scene, "content_search", request)
    return found


def test_ranking_v4_recalls_every_expected_document_and_locator(scene: Scene) -> None:
    _corpus(scene)
    report = _report(scene)
    totals = report["totals"]
    assert totals["errors"] == 0, report["cases"]
    assert totals["document_recall"]["at_10"] == 1.0, report["cases"]
    assert totals["document_recall"]["at_5"] == 1.0, report["cases"]
    assert totals["passage_recall"]["at_10"] == 1.0, report["cases"]
    assert totals["locator_precision"]["precision"] == 1.0, totals["locator_precision"]
    runs = {(case["case_id"], case["requested_mode"]): case for case in report["cases"]}
    for mode in ("lexical", "hybrid"):
        assert runs[("best-passage-per-document", mode)]["mode_applied"] == mode


def test_the_current_revision_ranks_first_and_both_are_labelled(scene: Scene) -> None:
    _corpus(scene)
    hits = _content(scene, "grading drainage")["hits"]
    assert [hit["item_id"] for hit in hits] == ["RV-3", "RV-2"]
    assert hits[0]["revision_state"] == "current"
    assert hits[0]["revision_basis"] == {
        "source": "revision_token",
        "label": "rev 3",
        "family_size": 2,
    }
    assert hits[1]["revision_state"] == "superseded"
    assert hits[1]["revision_basis"]["superseded_by"] == "rev 3"
    others = _content(scene, "feeder")["hits"]
    assert others[0]["revision_state"] == "unknown" and others[0]["revision_basis"] is None


def test_roles_are_served_with_their_basis_and_rank_a_requested_role_first(scene: Scene) -> None:
    _corpus(scene)
    hits = _content(scene, "dewatering report")["hits"]
    assert hits[0]["item_id"] == "RL-1"
    assert (hits[0]["role"], hits[0]["role_basis"]) == (
        "report",
        {"source": "name", "confidence": 0.9, "cue": "study"},
    )
    assert hits[0]["ranking"]["role_match"] == 0.9
    assert {hit["role"] for hit in hits[1:]} == {"other"}
    # Without the role word the notes' lexical strength decides again.
    assert _content(scene, "dewatering")["hits"][0]["item_id"] != "RL-1"
    feeder = _content(scene, "feeder")["hits"][0]
    assert (feeder["role"], feeder["role_basis"]["source"]) == ("report", "name")


def test_each_documents_best_passage_comes_first_with_its_locator(scene: Scene) -> None:
    _corpus(scene)
    hits = _content(scene, "pump control", limit=10)["hits"]
    documents = [hit["item_id"] for hit in hits]
    assert len(set(documents)) == 10, documents
    best = next(hit for hit in hits if hit["item_id"] == "LC-1")
    assert best["locator"] == "page:3" and best["ranking"]["round"] == 0
    walked: list[tuple[str, str]] = []
    cursor = None
    while True:
        page = _content(scene, "pump control", limit=4, cursor=cursor)
        walked += [(hit["item_id"], hit["locator"]) for hit in page["hits"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    full = _content(scene, "pump control", limit=30)["hits"]
    assert walked == [(hit["item_id"], hit["locator"]) for hit in full]
    assert len(walked) == len(set(walked)) == 12 + 9


def test_authority_and_class_break_a_relevance_tie_only(scene: Scene) -> None:
    _corpus(scene)
    _decide(scene, "A-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    hits = _content(scene, "riser diagram")["hits"]
    assert [hit["item_id"] for hit in hits] == ["A-2", "A-1"]
    assert hits[0]["ranking"]["relevance"] == hits[1]["ranking"]["relevance"]
    # Across pages too (the total order, not only the in-page hook).
    first = _content(scene, "riser diagram", limit=1)
    second = _content(scene, "riser diagram", limit=1, cursor=first["next_cursor"])
    assert [first["hits"][0]["item_id"], second["hits"][0]["item_id"]] == ["A-2", "A-1"]
    # Both stay served; authority only breaks the tie.
    both = _content(scene, "riser notes")["hits"]
    assert {hit["item_id"] for hit in both} == {"A-1", "A-2"}


def test_the_lexicon_matches_every_spelling_in_content_search(scene: Scene) -> None:
    _corpus(scene)
    for query, item in (
        ("E-101", "L-1"),
        ("E 101", "L-1"),
        ("E101", "L-1"),
        ("03 30 00", "L-2"),
        ("03-30-00", "L-2"),
        ("geotech", "L-3"),
        ("RFI 7", "L-4"),
        ("rfi-007", "L-4"),
    ):
        hits = _content(scene, query)["hits"]
        assert [hit["item_id"] for hit in hits] == [item], (query, hits)


def test_a_hidden_newer_revision_never_decides_or_discloses(scene: Scene) -> None:
    _corpus(scene)
    _decide(scene, "RV-3", A.UNRELATED, U.NONE)
    hits = _content(scene, "grading drainage")["hits"]
    assert [hit["item_id"] for hit in hits] == ["RV-2"]
    # Its only newer sibling is not served here: no basis, so no claim.
    assert hits[0]["revision_state"] == "unknown" and hits[0]["revision_basis"] is None
    assert "rev 3" not in json.dumps(hits).lower()


def test_historical_passages_are_labelled_superseded(scene: Scene) -> None:
    _corpus(scene)
    project = scene.project
    newer = tuple(
        Item(item.item_id, item.path, item.etag + "-b") if item.item_id == "L-1" else item
        for item, _ in DOCUMENTS
    )
    idx = project.index(
        two_libraries((Item("F-team", "Team/Field", "etag-folder", kind="folder"), *newer), ()),
        observed="2026-12-05T00:00:00Z",
    )
    project.point(INDEX, idx)
    assert scene.settle()["index_admitted"] == 1
    hits = _content(scene, "feeder", versions="historical")["hits"]
    assert [(hit["item_id"], hit["revision_state"]) for hit in hits] == [("L-1", "superseded")]
    assert hits[0]["revision_basis"] == {"source": "historical_version"}
