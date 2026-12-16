"""WP-PDI-16 cc1 (F12): a held-out retrieval set, measured once and reported.

A realistic mixed SYNTHETIC project (drawings, specifications, RFIs, meeting
minutes, bids, submittals, change orders, daily reports, a schedule, permits
and correspondence) with natural questions an owner's PM would type. It was
written for this purpose as a project file share looks, not around any ranking
technique, and the ranking is not tuned to it: the handoff reports the first
measurement of the base and of the head, and the assertions below are only
that the set runs (no quality threshold, which would invite tuning).

Each question names the documents that answer it; the report gives, per mode,
MRR (first answer's reciprocal rank in the top 10) and answer recall at 1, 3,
5 and 10. Run with `PDI16_HELDOUT_OUT=<file>` to keep it; the same file run on
the base commit writes the before report. No model, no network: semantic and
hybrid use `BagModel`, a FAKE hashed bag-of-words embedder (every word counts,
so the boilerplate a document type repeats weighs as it does in a real
embedding; it knows no construction vocabulary).

The trade-scope set (coordinator addendum, from a live probe) is a separate
corpus: several trades' scope sheets and one scope workbook with worksheet-range
locators, and natural questions naming one trade's scope. Its requirement is
asserted: in semantic and hybrid mode the named trade's scope document and its
scope locator are in the top 10, ahead of every other trade's scope document.
"""

from __future__ import annotations

import json
import math
import os
import re
import zlib
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.project_document_reads import (
    ContentSearchRequest,
    PassageSemantics,
    ProjectDocumentReads,
)
from my_pa.contracts.local_model import EmbedRequest, EmbedResult, JudgeRequest, JudgeResult
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from tests.database.test_project_document_associations import NOW
from tests.database.test_project_document_reads import CONTENT, INDEX
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_semantic import semantic_index
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Item, two_libraries

pytestmark = pytest.mark.database

Doc = tuple[str, str, tuple[tuple[str, str], ...]]

DOCUMENTS: Final[tuple[Doc, ...]] = (
    # --- drawings -----------------------------------------------------------------
    (
        "D01",
        "Team/Drawings/Architectural/A-201 Building Elevations.pdf",
        (
            (
                "page:1",
                "North and south elevations. Brick veneer to second floor, fiber cement "
                "panels above. Storefront at the lobby entrance. Parapet height 3 feet 6 inches.",
            ),
        ),
    ),
    (
        "D02",
        "Team/Drawings/Architectural/A-501 Roof Details.pdf",
        (
            (
                "page:1",
                "Roof drain and overflow drain detail. Overflow scupper sized per "
                "plumbing code. Tapered insulation crickets at the parapet.",
            ),
            ("page:2", "Roof hatch with ladder and guardrail. Walk pads to rooftop units."),
        ),
    ),
    (
        "D03",
        "Team/Drawings/Structural/S-101 Foundation Plan.pdf",
        (
            (
                "page:1",
                "Spread footings at column lines A through F. Grade beams at the "
                "perimeter. Slab on grade 5 inches with vapor retarder.",
            ),
        ),
    ),
    (
        "D04",
        "Team/Drawings/Electrical/E-401 Lighting Plan Level 1.pdf",
        (
            (
                "page:1",
                "Lighting layout for level one. Type A troffers in offices, type D "
                "downlights in the lobby, emergency egress fixtures at exits.",
            ),
        ),
    ),
    (
        "D05",
        "Team/Drawings/Fire Protection/FP-101 Sprinkler Layout Garage.pdf",
        (
            (
                "page:1",
                "Dry pipe sprinkler system in the parking garage. Maximum head spacing "
                "12 feet, ordinary hazard group 1. Dry valve room at grid B2.",
            ),
        ),
    ),
    (
        "D06",
        "Team/Drawings/Civil/C-301 Grading and Drainage.pdf",
        (
            (
                "page:1",
                "Finished floor elevation 101.50. Storm inlets drain to the detention "
                "pond. Minimum slope 1 percent away from the building.",
            ),
        ),
    ),
    # --- specifications --------------------------------------------------------------
    (
        "S01",
        "Team/Specifications/Division 07/075423 TPO Roofing.pdf",
        (
            (
                "page:1",
                "Thermoplastic polyolefin membrane roofing, 60 mil, fully adhered. "
                "Manufacturer warranty 20 years no dollar limit.",
            ),
            ("page:2", "Submittals: product data, shop drawings of edge metal, warranty sample."),
        ),
    ),
    (
        "S02",
        "Team/Specifications/Division 08/084113 Aluminum Storefront.pdf",
        (
            (
                "page:1",
                "Thermally broken aluminum storefront framing with insulated glass. "
                "Anodized clear finish. Air infiltration testing in the field.",
            ),
        ),
    ),
    (
        "S03",
        "Team/Specifications/Division 09/096513 Resilient Base.pdf",
        (("page:1", "Rubber wall base 4 inches high, coved at resilient flooring."),),
    ),
    (
        "S04",
        "Team/Specifications/Division 26/265100 Interior Lighting.pdf",
        (
            (
                "page:1",
                "LED luminaires, 3500 K, minimum CRI 80. Dimming drivers 0-10 V. "
                "Substitutions require photometric data.",
            ),
        ),
    ),
    (
        "S05",
        "Team/Specifications/Division 01/013300 Submittal Procedures.pdf",
        (
            (
                "page:1",
                "Allow 14 days for architect review of each submittal. Resubmittals "
                "follow the same schedule. Electronic submittals through the project portal.",
            ),
        ),
    ),
    # --- RFIs ----------------------------------------------------------------------------
    (
        "R01",
        "Team/RFIs/RFI 014 Overflow Scupper Location.pdf",
        (
            (
                "page:1",
                "Question: the overflow scupper on A-501 conflicts with the brick "
                "control joint. Can it shift 2 feet east?",
            ),
            (
                "page:2",
                "Response: yes, relocate the scupper 2 feet east and keep the outlet "
                "2 inches above the primary drain. Architect, March 3.",
            ),
        ),
    ),
    (
        "R02",
        "Team/RFIs/RFI 022 Footing Depth at Grid F.pdf",
        (
            (
                "page:1",
                "Question: rock was found at 3 feet at grid F. Can the footing bear on "
                "rock at that depth? Response: yes, per the geotechnical engineer's site visit.",
            ),
        ),
    ),
    (
        "R03",
        "Team/RFIs/RFI 031 Lobby Downlight Substitution.pdf",
        (
            (
                "page:1",
                "Question: the specified lobby downlight has a 16 week lead time. Is "
                "the substitute fixture acceptable? Response: accepted if photometrics match.",
            ),
        ),
    ),
    # --- meeting minutes -------------------------------------------------------------
    (
        "M01",
        "Team/Meetings/OAC Meeting 12 Minutes.pdf",
        (
            ("page:1", "Owner, architect and contractor meeting 12. Attendees listed."),
            (
                "page:2",
                "The tower crane will be dismantled the week of May 18 after the roof "
                "steel is set. Owner asked for a revised logistics plan.",
            ),
            ("page:3", "Open item: storefront glass delivery slipped two weeks."),
        ),
    ),
    (
        "M02",
        "Team/Meetings/OAC Meeting 13 Minutes.pdf",
        (
            ("page:1", "Owner, architect and contractor meeting 13."),
            (
                "page:2",
                "Owner approved the upgraded lobby flooring allowance. The contractor "
                "will price the added card readers at the stair doors.",
            ),
        ),
    ),
    (
        "M03",
        "Team/Meetings/Preconstruction Safety Meeting.pdf",
        (
            (
                "page:1",
                "Site safety orientation, fall protection above 6 feet, daily "
                "toolbox talks. Crane lifts require a lift plan.",
            ),
        ),
    ),
    # --- bids --------------------------------------------------------------------------
    (
        "B01",
        "Team/Bids/Electrical/Bright Line Electric Proposal.pdf",
        (
            (
                "page:1",
                "Electrical base bid 1,284,000 dollars. Includes lighting, power, fire "
                "alarm. Excludes low voltage and utility company fees.",
            ),
        ),
    ),
    (
        "B02",
        "Team/Bids/Electrical/Coastal Power Proposal.pdf",
        (
            (
                "page:1",
                "Electrical base bid 1,312,500 dollars. Includes fire alarm and low "
                "voltage rough-in. Excludes permit fees.",
            ),
        ),
    ),
    (
        "B03",
        "Team/Bids/Roofing/Roofing Bid Tabulation.xlsx",
        (
            (
                "sheet:Summary",
                "Roofing bids compared: three bidders, TPO 60 mil, alternates for "
                "a 30 year warranty. Low bidder qualified the edge metal.",
            ),
        ),
    ),
    # --- submittals --------------------------------------------------------------------
    (
        "U01",
        "Team/Submittals/265100-01 Light Fixtures Product Data.pdf",
        (
            (
                "page:1",
                "Light fixture product data for types A, B and D. Review stamp: "
                "approved as noted, provide the 3500 K option.",
            ),
        ),
    ),
    (
        "U02",
        "Team/Submittals/075423-02 Roofing Shop Drawings.pdf",
        (
            (
                "page:1",
                "Roofing shop drawings: edge metal, crickets and the scupper. Review "
                "stamp: revise and resubmit, show the relocated scupper.",
            ),
        ),
    ),
    (
        "U03",
        "Team/Submittals/084113-01 Storefront Shop Drawings.pdf",
        (("page:1", "Storefront elevations and anchorage. Review stamp: approved."),),
    ),
    # --- change orders and contract ------------------------------------------------------
    (
        "C01",
        "Team/Contract/Change Orders/CO 003 Rock Excavation.pdf",
        (
            (
                "page:1",
                "Change order 3: rock excavation at grid F footings, 18,450 dollars and "
                "4 days added to the contract time.",
            ),
        ),
    ),
    (
        "C02",
        "Team/Contract/Change Orders/CO 005 Card Readers.pdf",
        (
            (
                "page:1",
                "Change order 5: add card readers at the two stair doors, 9,800 "
                "dollars, no time extension.",
            ),
        ),
    ),
    (
        "C03",
        "Team/Contract/Owner Contractor Agreement.pdf",
        (
            (
                "page:1",
                "Substantial completion within 420 calendar days of the notice to "
                "proceed. Liquidated damages 1,500 dollars per day.",
            ),
            ("page:2", "Retainage 10 percent until 50 percent complete, then 5 percent."),
        ),
    ),
    # --- schedule, daily reports, permits, letters ---------------------------------------
    (
        "P01",
        "Team/Schedule/Baseline Schedule Narrative.pdf",
        (
            (
                "page:1",
                "Critical path runs through steel erection, roofing and dry-in, then "
                "interior finishes. Dry-in planned for June 12.",
            ),
        ),
    ),
    (
        "P02",
        "Team/Daily Reports/Daily Report 2026-04-07.pdf",
        (
            (
                "page:1",
                "Weather: rain in the afternoon, work stopped at 1 pm. Concrete pour "
                "at grid C postponed. 22 workers on site.",
            ),
        ),
    ),
    (
        "P03",
        "Team/Daily Reports/Daily Report 2026-04-08.pdf",
        (
            (
                "page:1",
                "Clear. Concrete pour at grid C completed, 48 cubic yards. Rebar "
                "inspection passed in the morning.",
            ),
        ),
    ),
    (
        "P04",
        "Team/Permits/Building Permit.pdf",
        (
            (
                "page:1",
                "Building permit issued March 1. Expires if no inspection within 180 "
                "days. Conditions: fire department access road before vertical construction.",
            ),
        ),
    ),
    (
        "P05",
        "Team/Permits/Fire Sprinkler Permit.pdf",
        (
            (
                "page:1",
                "Fire sprinkler permit for the dry pipe garage system. Hydrostatic test "
                "required before cover.",
            ),
        ),
    ),
    (
        "P06",
        "Team/Correspondence/Letter to Owner Glass Delay.pdf",
        (
            (
                "page:1",
                "The storefront glass supplier notified a two week delay because of a "
                "float line outage. Mitigation: install temporary enclosures at the lobby.",
            ),
        ),
    ),
    (
        "P07",
        "Team/Correspondence/Notice of Delay Rain Days.pdf",
        (
            (
                "page:1",
                "Notice of delay: seven rain days in April beyond the normal weather "
                "allowance. Contractor requests a time extension.",
            ),
        ),
    ),
)

#: (question, the documents that answer it). Written as a PM would ask.
QUESTIONS: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("where does the roof overflow go", ("D02", "R01")),
    ("can we move the scupper", ("R01",)),
    ("when is the crane coming down", ("M01",)),
    ("electrical bids", ("B01", "B02")),
    ("who excluded permit fees", ("B02",)),
    ("roofing warranty", ("S01", "B03")),
    ("was the light fixture submittal approved", ("U01",)),
    ("lobby downlight lead time", ("R03",)),
    ("sprinkler head spacing in the garage", ("D05",)),
    ("how much was the rock change order", ("C01",)),
    ("card readers cost", ("C02", "M02")),
    ("liquidated damages", ("C03",)),
    ("retainage", ("C03",)),
    ("why was the concrete pour postponed", ("P02",)),
    ("rain delay time extension", ("P07",)),
    ("storefront glass delay", ("P06", "M01")),
    ("footing on rock at grid F", ("R02", "C01")),
    ("dry-in date", ("P01",)),
    ("how long does the architect take to review submittals", ("S05",)),
    ("building permit conditions", ("P04",)),
    ("roofing shop drawings status", ("U02",)),
    ("light color temperature", ("S04", "U01")),
    ("fall protection requirements", ("M03",)),
    ("finished floor elevation", ("D06",)),
)
_LIMIT: Final = 10


BAG_MODEL: Final = "bag-of-words:test"
_DIMS: Final = 256


def bag_vector(value: str) -> tuple[float, ...]:
    """Each word hashed into one of `_DIMS` buckets, counted, L2-normalised."""
    raw = [0.0] * _DIMS
    for word in re.findall(r"[a-z0-9]+", value.lower()):
        raw[zlib.crc32(word.encode()) % _DIMS] += 1.0
    norm = math.sqrt(sum(part * part for part in raw)) or 1.0
    return tuple(part / norm for part in raw)


class BagModel:
    """A `LocalModelPort` answering from `bag_vector`."""

    def available(self, *, fresh: bool = False) -> bool:
        return True

    def embed(self, request: EmbedRequest) -> EmbedResult:
        return EmbedResult(
            vectors=tuple(bag_vector(value) for value in request.texts),
            model=BAG_MODEL,
            dims=_DIMS,
            truncated=tuple(False for _ in request.texts),
            runtime_version="synthetic-runtime-1",
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:  # pragma: no cover - unused
        raise AssertionError


def _publish(scene: Scene, documents: tuple[Doc, ...]) -> None:
    project = scene.project
    observed = "2026-12-01T00:00:00Z"
    items = [Item(item_id, path, f"etag-{item_id.lower()}") for item_id, path, _ in documents]
    folder = Item("F-team", "Team/Field", "etag-folder", kind="folder")
    idx = project.index(two_libraries((folder, *items), ()), observed=observed)
    project.point(INDEX, idx)
    objects = [
        project.content_object("Team", item_id, f"etag-{item_id.lower()}", passages)
        for item_id, _, passages in documents
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))
    scene.register(enable=(INDEX, CONTENT))
    assert scene.settle()["index_admitted"] == 1
    service = semantic_index(
        scene.engine,
        BagModel(),  # type: ignore[arg-type]
        model_name=BAG_MODEL,
    )
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert service.run(PRINCIPAL).outcome == "indexed"


def _corpus(scene: Scene) -> None:
    _publish(scene, DOCUMENTS)


def _search(scene: Scene, question: str, mode: str) -> dict[str, Any]:
    request = ContentSearchRequest.build(
        project_id=scene.project_id, query=question, mode=mode, limit=_LIMIT
    )
    semantic = PassageSemantics(
        model=BAG_MODEL, for_query=question, query_vector=bag_vector(question)
    )
    with scene.engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentReads(connection),
            principal_id=PRINCIPAL,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            semantic=None if mode == "lexical" else semantic,
        )
        found: dict[str, Any] = reads.content_search(request)
    return found


def _ranked(scene: Scene, question: str, mode: str) -> list[str]:
    found = _search(scene, question, mode)
    assert found["mode_applied"] == mode, (question, mode, found["warnings"])
    order: list[str] = []
    for hit in found["hits"]:
        if hit["item_id"] not in order:
            order.append(hit["item_id"])
    return order


def _measure(scene: Scene, mode: str) -> dict[str, Any]:
    cases = []
    for question, answers in QUESTIONS:
        order = _ranked(scene, question, mode)
        first = next((n for n, item in enumerate(order, 1) if item in answers), None)
        cases.append(
            {
                "question": question,
                "answers": list(answers),
                "served": order,
                "first_answer_rank": first,
                **{
                    f"recall_at_{k}": len(set(order[:k]) & set(answers)) / len(answers)
                    for k in (1, 3, 5, 10)
                },
            }
        )
    count = len(cases)
    return {
        "questions": count,
        "mrr_at_10": round(
            sum(1 / case["first_answer_rank"] for case in cases if case["first_answer_rank"])
            / count,
            4,
        ),
        "answered_at_10": sum(1 for case in cases if case["first_answer_rank"]),
        **{
            f"recall_at_{k}": round(sum(case[f"recall_at_{k}"] for case in cases) / count, 4)
            for k in (1, 3, 5, 10)
        },
        "cases": cases,
    }


def test_the_held_out_set_runs_and_is_reported(scene: Scene) -> None:
    _corpus(scene)
    report = {mode: _measure(scene, mode) for mode in ("lexical", "hybrid", "semantic")}
    out = os.environ.get("PDI16_HELDOUT_OUT")
    if out:
        Path(out).write_text(json.dumps(report, indent=2) + "\n")
    assert all(report[mode]["questions"] == len(QUESTIONS) for mode in report)


# --- the trade-scope set (coordinator addendum) ---------------------------------------

_BOILERPLATE: Final = (
    "Scope of work. The subcontractor shall furnish all labor, material, equipment and "
    "supervision to complete the work of this scope per the contract documents. Include "
    "cleanup, hoisting, layout, submittals, warranty and closeout documents for the work. "
)
TRADES: Final[tuple[Doc, ...]] = (
    (
        "T-EL",
        "Team/Bids/Scopes/Electrical Scope of Work.pdf",
        (
            (
                "page:1",
                _BOILERPLATE + "Electrical: furnish and install the service, "
                "switchboard, panelboards, feeders and branch circuits, lighting fixtures and "
                "controls, fire alarm, and temporary power for all trades.",
            ),
            (
                "page:2",
                "Electrical exclusions: utility company fees, low voltage cabling, "
                "and the generator fuel. Clarification: conduit sleeves at rated walls are "
                "included.",
            ),
        ),
    ),
    (
        "T-WF",
        "Team/Bids/Scopes/Wood Flooring Scope of Work.pdf",
        (
            (
                "page:1",
                _BOILERPLATE + "Wood flooring: furnish and install engineered oak "
                "flooring, underlayment, transitions and base shoe. Moisture testing of the "
                "slab before installation.",
            ),
        ),
    ),
    (
        "T-TA",
        "Team/Bids/Scopes/Toilet Accessories Scope of Work.pdf",
        (
            (
                "page:1",
                _BOILERPLATE + "Toilet accessories: furnish and install grab bars, "
                "paper towel dispensers, mirrors and partitions. Blocking by others.",
            ),
        ),
    ),
    (
        "T-AL",
        "Team/Bids/Scopes/Aluminum Takeoff.pdf",
        (
            (
                "page:1",
                _BOILERPLATE + "Aluminum storefront and curtain wall takeoff: "
                "framing lineal feet, glass area, entrances and hardware counts.",
            ),
        ),
    ),
    (
        "T-PL",
        "Team/Bids/Scopes/Plumbing Scope of Work.pdf",
        (
            (
                "page:1",
                _BOILERPLATE + "Plumbing: furnish and install domestic water, "
                "sanitary waste and vent, storm drainage, fixtures and the water heater.",
            ),
        ),
    ),
    (
        "T-WB",
        "Team/Bids/Scopes/Scope Sheets.xlsx",
        (
            (
                "'ELEC'!C3:AN32",
                "ELEC scope sheet. Item, description, included, excluded. "
                "Service and switchboard included. Panelboards and feeders included. Branch "
                "circuits and lighting included. Fire alarm included. Low voltage excluded.",
            ),
            (
                "'FLOOR'!C3:AN20",
                "FLOOR scope sheet. Item, description, included, excluded. "
                "Engineered wood flooring included. Underlayment included. Moisture testing "
                "included.",
            ),
            (
                "'TOIL'!C3:AN18",
                "TOIL scope sheet. Item, description, included, excluded. "
                "Grab bars included. Partitions included. Blocking excluded.",
            ),
        ),
    ),
)
#: (question, the trade's documents, each with its scope locator).
TRADE_QUESTIONS: Final = (
    (
        "electrical scope",
        {"T-EL": ("page:1", "page:2"), "T-WB": ("'ELEC'!C3:AN32",)},
    ),
    (
        "what is in the electrician's scope of work",
        {"T-EL": ("page:1", "page:2"), "T-WB": ("'ELEC'!C3:AN32",)},
    ),
    ("electrical scope exclusions", {"T-EL": ("page:2",)}),
    ("wood flooring scope", {"T-WF": ("page:1",), "T-WB": ("'FLOOR'!C3:AN20",)}),
    ("plumbing scope of work", {"T-PL": ("page:1",)}),
)
_OTHER_SCOPES: Final = frozenset({"T-EL", "T-WF", "T-TA", "T-AL", "T-PL"})


def _trade_report(scene: Scene) -> list[dict[str, Any]]:
    rows = []
    for question, wanted in TRADE_QUESTIONS:
        for mode in ("lexical", "hybrid", "semantic"):
            found = _search(scene, question, mode)
            served = [(hit["item_id"], hit["locator"]) for hit in found["hits"]]
            documents = list(dict.fromkeys(item for item, _ in served))
            others = [item for item in documents if item in _OTHER_SCOPES - set(wanted)]
            first_other = documents.index(others[0]) if others else len(documents)
            rows.append(
                {
                    "question": question,
                    "mode": mode,
                    "mode_applied": found["mode_applied"],
                    "served": served,
                    # The trade's document (each named) in the top 10, before any
                    # other trade's scope document, with one of its scope locators.
                    "ok": all(
                        item in documents[:first_other]
                        and any((item, locator) in served for locator in locators)
                        for item, locators in wanted.items()
                    ),
                }
            )
    return rows


def test_a_named_trade_scope_ranks_above_other_trades_scopes(scene: Scene) -> None:
    _publish(scene, TRADES)
    rows = _trade_report(scene)
    out = os.environ.get("PDI16_TRADES_OUT")
    if out:
        Path(out).write_text(json.dumps(rows, indent=2) + "\n")
    failed = [
        (row["question"], row["mode"], row["served"][:6])
        for row in rows
        if row["mode"] != "lexical" and not row["ok"]
    ]
    assert failed == []
