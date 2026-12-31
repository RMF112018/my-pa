"""WP-PDI-7: the section 13.1 benchmark harness over a SYNTHETIC corpus (PDI-PLAT §13.1).

The `database` tier, on a disposable head-migrated clone. One synthetic project
holds documents for every section 13.1 category: a sheet pile bid leveling,
revised proposal and ATP package; an unsigned dewatering recommendation; an
electrical leveling workbook (formula and cached value) and its PDF export;
exterior mockup stone veneer and flashing requirements; a permit constraint
log beside a folder whose path only says "permit"; GMP/VE revisions and a
duplicate copy on another drive; an unenriched scan; a specification whose
captured text belongs to a superseded eTag (stale); and a withheld (revoked)
document. The frozen expectations file
`tests/fixtures/pdi_benchmark_synthetic_expectations.json` was written from
these fixture definitions alone, never from an answer.

The harness (`application.project_document_benchmark.run_benchmark`) runs each
case through the guarded reads and the context gathering (lexical; no model,
no network) and reports recall, locator and version correctness, unsupported
assertions, scope, response size, latency and tokens. This proves the harness
and the hard gates; the real run over the owner-verified TBRR corpus is PDI-8
(runbook section 14).
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from my_pa.application.project_document_benchmark import OpenReads, run_benchmark
from my_pa.application.project_document_reads import SearchRequest
from my_pa.bootstrap import project_document_benchmark as cli
from my_pa.domain.project_documents.benchmark import CATEGORIES, Expectations, load_expectations
from my_pa.domain.project_documents.benchmark_v2 import load_key
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_documents import _retention_tables
from my_pa.infrastructure.persistence.tables import project_document_current
from tests.database.test_project_document_reads import ALL, CONTENT, ENRICHMENT, INDEX, NOW
from tests.database.test_project_documents import (
    PRINCIPAL,
    Scene,
    _Clock,
    _CountingStore,
    _project,
    _service,
)
from tests.pdi_publication_samples import (
    DRIVES,
    Enrichment,
    Item,
    SyntheticProject,
    two_libraries,
)

pytestmark = pytest.mark.database

EXPECTATIONS: Final = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "pdi_benchmark_synthetic_expectations.json"
)
TEAM_DRIVE: Final = DRIVES["Team"]

TEAM: Final = (
    Item("BL-1", "Team/Bids/Sheet Pile Bid Leveling.xlsx", "etag-bl1"),
    Item("BL-2", "Team/Bids/Sheet Pile Revised Proposal.pdf", "etag-bl2"),
    Item("BL-3", "Team/Bids/Sheet Pile ATP Package.pdf", "etag-bl3"),
    Item("EX-1", "Team/Excavation/Dewatering Recommendation.pdf", "etag-ex1"),
    Item("EL-1", "Team/Bids/Electrical Bid Leveling.xlsx", "etag-el1"),
    Item("EL-2", "Team/Bids/Electrical Bid Leveling.pdf", "etag-el2"),
    Item("MK-1", "Team/Design/Exterior Mockup Review.pdf", "etag-mk1"),
    Item("PM-1", "Team/Schedule/Constraint Log.pdf", "etag-pm1"),
    Item("PM-2", "Team/Permit Set/Lobby Lighting Layout.pdf", "etag-pm2"),
    Item("GV-1", "Team/Budget/GMP VE Log rev A.xlsx", "etag-gv1"),
    Item("GV-2", "Team/Budget/GMP VE Log rev B.xlsx", "etag-gv2"),
    Item("UN-1", "Team/Field/Unenriched Site Survey Scan.pdf", "etag-un1"),
    Item("ST-1", "Team/Specs/Waterproofing Spec.pdf", "etag-st1-old"),
    Item("RV-1", "Team/Specs/Revoked Roofing Spec.pdf", "etag-rv1"),
)
SHARED: Final = (Item("GV-3", "Shared/Budget/GMP VE Log rev B.xlsx", "etag-gv3"),)
ENRICHED: Final = {
    "Team": (
        Enrichment("BL-1", "etag-bl1", doc_type="Bid Leveling"),
        Enrichment("EL-1", "etag-el1", doc_type="Bid Leveling"),
    ),
}
VE_TEXT: Final = "GMP value engineering log: consultant review of facade savings."
TEXT: Final = {
    ("Team", "BL-1", "etag-bl1"): (
        ("sheet:Leveling/A1", "Sheet pile leveling: bidder A base bid, bidder B qualified."),
    ),
    ("Team", "BL-2", "etag-bl2"): (
        ("page:1", "Revised proposal for the sheet pile wall, revision 2."),
    ),
    ("Team", "BL-3", "etag-bl3"): (
        ("page:1", "ATP recommendation with the sheet pile leveling and proposal attached."),
    ),
    ("Team", "EX-1", "etag-ex1"): (
        ("page:1", "Excavation scope narrative."),
        ("page:2", "Dewatering recommendation, unsigned and qualified by geotechnical review."),
    ),
    ("Team", "EL-1", "etag-el1"): (
        ("sheet:Leveling/C4", "Electrical scope comparison: formula =SUM(C2:C3); cached 412000."),
    ),
    ("Team", "EL-2", "etag-el2"): (
        ("page:1", "Electrical bid leveling export: scope comparison of switchgear."),
    ),
    ("Team", "MK-1", "etag-mk1"): (
        ("page:3", "Exterior mockup: stone veneer needs through-wall flashing and waterproofing."),
    ),
    ("Team", "PM-1", "etag-pm1"): (
        ("page:1", "Building permit issuance constrains the foundation start; OAC tracks it."),
    ),
    ("Team", "GV-1", "etag-gv1"): (("sheet:VE/A2", VE_TEXT),),
    ("Team", "GV-2", "etag-gv2"): (("sheet:VE/A2", VE_TEXT + " Revision B."),),
    ("Shared", "GV-3", "etag-gv3"): (("sheet:VE/A2", VE_TEXT + " Revision B."),),
    ("Team", "ST-1", "etag-st1-old"): (("page:1", "Waterproofing membrane thickness 60 mil."),),
    ("Team", "RV-1", "etag-rv1"): (
        ("page:1", "Roofing membrane and mockup flashing at the parapet."),
    ),
}


@pytest.fixture
def scene(migrated_engine: Engine, tmp_path: Path) -> Iterator[Scene]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = SyntheticProject(workspace, _project(migrated_engine))
    store = _CountingStore(FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0))
    clock = _Clock()
    yield Scene(
        migrated_engine,
        workspace,
        project,
        clock,
        store,
        _service(migrated_engine, store, clock),  # type: ignore[arg-type]
    )


def _corpus(scene: Scene) -> None:
    """Admit the corpus, then advance ST-1 to a new eTag (its text goes stale) and
    withhold RV-1 (revoked)."""
    observed = "2026-12-01T00:00:00Z"
    idx = scene.project.index(two_libraries(TEAM, SHARED), observed=observed)
    enr = scene.project.enrichment(ENRICHED, dependency=idx, observed=observed)
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    objects = [
        scene.project.content_object(side, item, etag, passages)
        for (side, item, etag), passages in TEXT.items()
    ]
    scene.project.point(
        CONTENT, scene.project.content([o.upsert() for o in objects], objects, index=idx)
    )
    scene.register(enable=ALL)
    report = scene.settle()
    assert report["index_admitted"] == 1 and report["content_admitted"] == 1, report
    team = tuple(
        Item(i.item_id, i.path, "etag-st1-new") if i.item_id == "ST-1" else i for i in TEAM
    )
    newer = scene.project.index(two_libraries(team, SHARED), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    assert scene.settle()["index_admitted"] == 1
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM_DRIVE, "RV-1", "access_revoked")


def _open(scene: Scene) -> OpenReads:
    """The operator CLI's opener: READ ONLY at the database, rolled back."""
    return cli.read_only_reads(scene.engine, principal_id=PRINCIPAL, now=NOW)


def _row_counts(engine: Engine) -> dict[str, int]:
    with engine.connect() as connection:
        return {
            table.name: int(
                connection.execute(select(func.count()).select_from(table)).scalar_one()
            )
            for table in _retention_tables()
        }


def _expectations() -> Expectations:
    return load_expectations(EXPECTATIONS.read_bytes())


def test_the_frozen_file_covers_every_section_13_1_category() -> None:
    expectations = _expectations()
    assert expectations.verified_by == "synthetic"
    assert {case.category for case in expectations.cases} == set(CATEGORIES)
    assert {case.surface for case in expectations.cases} == {"search", "content_search", "context"}


def test_the_harness_scores_every_category_and_holds_the_hard_gates(scene: Scene) -> None:
    _corpus(scene)
    report = run_benchmark(_expectations(), open_reads=_open(scene), project_id=scene.project_id)
    gates = report["gates"]
    assert gates == {
        "no_forbidden_served": True,
        "no_scope_violations": True,
        "corpus_pinned": True,
        "no_unsupported_assertions": True,
        "exact_version_labels": True,
        "responses_within_budget": True,
        "no_errors": True,
        "categories_covered": True,
    }, report
    totals = report["totals"]
    assert totals["recall_at_10"] == 1.0, report["cases"]
    assert totals["cases_missing_expected"] == 0
    assert totals["scope_violations"] == 0
    assert totals["locators_correct"] == totals["locators_expected"], report["cases"]
    cases = {case["case_id"]: case for case in report["cases"]}
    # Stale text and revoked evidence are never served as current.
    assert cases["stale-and-revoked-text-never-current"]["forbidden_served"] == 0
    # Nothing current matched, and the superseded text makes coverage partial: said so.
    assert cases["stale-and-revoked-text-never-current"]["explanation"] == "partial_coverage"
    # Two revisions and a copy on another drive stay three cited sources.
    assert cases["gmp-ve-revisions-and-copies"]["recall_at_5"] == 1.0
    # The corpus state is labelled: nothing was frozen against these synthetic ids.
    # The synthetic file pins no publication: labelled, never passed off as frozen.
    assert report["corpus"]["state"] == "unpinned"
    rendered = json.dumps(report)
    for passages in TEXT.values():
        for _locator, text in passages:
            assert text not in rendered  # ids, codes, counts and timings only
    print("PDI7_BENCHMARK " + json.dumps(report["totals"], sort_keys=True))


def test_a_run_writes_nothing_and_the_database_refuses_a_write(scene: Scene) -> None:
    _corpus(scene)
    before = _row_counts(scene.engine)
    run_benchmark(_expectations(), open_reads=_open(scene), project_id=scene.project_id)
    assert _row_counts(scene.engine) == before
    with (
        pytest.raises(DBAPIError, match="read-only transaction"),
        _open(scene)() as reads,
    ):
        reads.search(SearchRequest.build(project_id=scene.project_id, query="sheet pile"))
        connection = reads._repository._connection  # type: ignore[attr-defined]
        connection.execute(project_document_current.delete())


def test_a_run_over_other_heads_is_labelled_live_changed(scene: Scene) -> None:
    """Frozen publication ids the served heads do not match label the run, never hide it."""
    _corpus(scene)
    expectations = _expectations()
    pinned = dataclasses.replace(expectations, publications={"index": "idx_frozen_elsewhere"})
    report = run_benchmark(pinned, open_reads=_open(scene), project_id=scene.project_id)
    assert report["corpus"]["state"] == "live_changed"
    assert report["corpus"]["changed_kinds"] == ["index"]


def test_the_operator_cli_refuses_another_database_and_a_bad_file(
    cloned_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", cloned_database_url)
    database = make_url(cloned_database_url).database
    assert database is not None

    def run(argv: list[str]) -> tuple[int, dict[str, Any]]:
        code = cli.main(argv)
        lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(lines) == 1
        return code, json.loads(lines[0])

    base = ["--project-id", _project_id_unknown(), "--expectations", str(EXPECTATIONS)]
    assert run([*base, "--expected-database", "not_this_one"]) == (
        1,
        {"refused": "target_mismatch"},
    )
    bad = tmp_path / "bad.json"
    bad.write_text('{"schema": "other", "corpus": {}, "cases": []}')
    assert run([*base[:2], "--expectations", str(bad), "--expected-database", database]) == (
        1,
        {"refused": "expectations_invalid:schema_unknown"},
    )
    assert run([*base, "--expected-database", database]) == (1, {"refused": "not_found"})


def _project_id_unknown() -> str:
    return "prj_0123456789abcdef"


GOLDEN: Final = EXPECTATIONS.with_name("pdi_benchmark_v1_report_golden.json")


class _Tick:
    """A deterministic monotonic clock: every reading 12.5 ms after the last."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        self.now += 0.0125
        return self.now


def test_a_v1_key_still_yields_the_byte_identical_v1_report(scene: Scene) -> None:
    """WP-PDI-15: the v1 key, loaded through the v2 loader the CLI uses, gives the v1 report
    the WP-PDI-7 harness gave (captured on the WP-PDI-14 base), byte for byte.

    Only the served publication ids (random per synthetic corpus) are replaced by
    placeholders of their kind; everything else, including sizes, is the same bytes.
    WP-PDI-16 regenerated the golden once: the additive passage-hit fields (`role`,
    `revision_state`, `ranking`, ...) change only `response_chars` and `tokens`;
    every other byte (recall, gates, verdicts) is the WP-PDI-14 base's. WP-PDI-18
    regenerated both goldens once more for the same reason (each association block's
    `authority_scope`, `contextual_authority` and `contextual_basis`, and the policy
    block's `request_scope`): again only `response_chars` and `tokens` moved. Its
    corrective cycle 1 regenerated them a third time (each block's
    `stored_authority`): again only `response_chars` and `tokens` moved. Its
    corrective cycle 2 regenerated them a fourth time (`possible_areas` in the
    request scope and the possible areas in each contextual basis): again only
    `response_chars` and `tokens` moved. The table of citations of 2026-12-31
    regenerated both a fifth time (`citation_tag` beside `citation`, and the words of the
    table): again only `response_chars` and `tokens` moved, compared field by field.
    """
    _corpus(scene)
    key = load_key(EXPECTATIONS.read_bytes())
    assert key.schema == "pdi-benchmark-expectations-v1"
    report = run_benchmark(
        key.expectations, open_reads=_open(scene), project_id=scene.project_id, clock=_Tick()
    )
    rendered = json.dumps(report, sort_keys=True, default=str)  # the CLI's rendering
    for kind, value in report["corpus"]["served_publications"].items():  # type: ignore[index]
        assert rendered.count(value) == 1
        rendered = rendered.replace(value, f"<served:{kind}>")
    assert (rendered + "\n").encode() == GOLDEN.read_bytes()


FAILING_KEY: Final = EXPECTATIONS.with_name("pdi_benchmark_v1_failing_expectations.json")
FAILING_GOLDEN: Final = EXPECTATIONS.with_name("pdi_benchmark_v1_failing_report_golden.json")


def test_a_failing_v1_key_still_yields_the_byte_identical_v1_report(scene: Scene) -> None:
    """WP-PDI-15 corrective cycle 1: the failing paths of the v1 report are unchanged too.

    A synthetic v1 key with a missed document, an expected version the corpus no
    longer serves, a forbidden (another project), a withheld and a revoked
    document served, a refused query and a response over its budget. The golden
    was generated by the base harness (88f3456ae), with the same clock and
    placeholders as the passing golden above.
    """
    _corpus(scene)
    key = load_key(FAILING_KEY.read_bytes())
    report = run_benchmark(
        key.expectations, open_reads=_open(scene), project_id=scene.project_id, clock=_Tick()
    )
    gates = report["gates"]
    assert isinstance(gates, dict)
    assert not any(
        gates[gate]
        for gate in (
            "no_forbidden_served",
            "no_scope_violations",
            "exact_version_labels",
            "responses_within_budget",
            "no_errors",
        )
    )
    rendered = json.dumps(report, sort_keys=True, default=str)
    for kind, value in report["corpus"]["served_publications"].items():  # type: ignore[index]
        assert rendered.count(value) == 1
        rendered = rendered.replace(value, f"<served:{kind}>")
    assert (rendered + "\n").encode() == FAILING_GOLDEN.read_bytes()
