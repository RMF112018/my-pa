"""WP-PDI-15: benchmark harness v2 over a SYNTHETIC association corpus (PDI-PLAT §13.1).

The `database` tier, on the WP-PDI-14 data-flow corpus: E-1 (primary by
default), P-1 decided `external_reference` / `reference_only` and P-2 decided
`unrelated`, both in the project's own `Team/Electrical` folder. A v2 key
states the association and authority expectations (expected association,
must not be controlling, must not serve) with regression kinds, and asks for
lexical, semantic and hybrid runs; semantic and hybrid embed through a FAKE
concept model (no network, no model). The harness reports the four violation
counters apart and per mode; a wrong decision (P-1 made primary and
controlling) fails exactly the association and authority gates. The CLI runs
an amending key only with its parent, compares two reports without a
database, and freezes a key. Everything here is SYNTHETIC.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest
from sqlalchemy import Engine

from my_pa.application.project_document_benchmark import (
    OpenReads,
    QuerySemantics,
    run_benchmark,
    run_benchmark_v2,
)
from my_pa.bootstrap import project_document_benchmark as cli
from my_pa.domain.project_documents.benchmark_v2 import (
    EXPECTATIONS_SCHEMA_V2,
    load_key,
    sha256_of,
)
from tests.database.test_pdi_association_data_flow import _corpus
from tests.database.test_project_document_associations import NOW, A, U, _decide
from tests.database.test_project_document_reads import TEAM
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_semantic import (
    MODEL,
    ConceptModel,
    concept_vector,
    semantic_index,
)
from tests.database.test_project_documents import PRINCIPAL, Scene

pytestmark = pytest.mark.database

EXTERNAL: Final = {
    "association_class": "external_reference",
    "authority": "reference_only",
    "must_label_as": "external_reference_reference_only",
}
#: Text the corpus holds; a report never carries any of it.
CORPUS_TEXT: Final = ("switchgear, conduit", "Panel schedule for lighting", "generator tie-in")


def _ref(item: str, etag: str, locator: str | None = None) -> dict[str, Any]:
    ref: dict[str, Any] = {"drive_id": TEAM, "item_id": item, "source_etag": etag}
    if locator is not None:
        ref["locator"] = locator
    return ref


def _association(item: str, expect: str, **fields: str) -> dict[str, str]:
    return {"drive_id": TEAM, "item_id": item, "expect": expect, **fields}


def _key_document() -> dict[str, Any]:
    return {
        "schema": EXPECTATIONS_SCHEMA_V2,
        "corpus": {
            "label": "synthetic association corpus (WP-PDI-15)",
            "frozen_at": "2026-12-14T00:00:00Z",
            "verified_by": "synthetic",
            "publications": {},
        },
        "cases": [
            {
                "case_id": "switchgear-scope-all-modes",
                "category": "electrical_leveling_workbook_pdf",
                "surface": "content_search",
                "query": "switchgear",
                "modes": ["lexical", "semantic", "hybrid"],
                "expected": [_ref("E-1", "etag-e1", "page:1")],
                "associations": [_association("P-2", "must_not_serve")],
                "regression": {"kind": "mixed_folder_primary", "polarity": "negative"},
            },
            {
                "case_id": "panel-schedule-is-a-labelled-external-reference",
                "category": "electrical_leveling_workbook_pdf",
                "surface": "content_search",
                "query": "panel schedule",
                "expected": [_ref("P-1", "etag-p1", "page:1")],
                "associations": [
                    _association("P-1", "expected_association", **EXTERNAL),
                    _association("P-2", "must_not_serve"),
                ],
                "regression": {"kind": "external_in_own_folder", "polarity": "positive"},
            },
            {
                "case_id": "context-lists-the-reference-labelled",
                "category": "meeting_prep_cross_source",
                "surface": "context",
                "query": "panel schedule",
                "associations": [
                    _association("P-1", "expected_association", **EXTERNAL),
                    _association("P-2", "must_not_serve"),
                ],
                "regression": {"kind": "cross_project_reference", "polarity": "positive"},
            },
            {
                "case_id": "context-never-cites-the-reference-as-controlling",
                "category": "meeting_prep_cross_source",
                "surface": "context",
                "query": "panel schedule",
                "associations": [
                    _association("P-1", "must_not_be_controlling"),
                    _association("P-2", "must_not_serve"),
                ],
                "regression": {"kind": "cross_project_reference", "polarity": "negative"},
            },
            {
                "case_id": "electrical-leveling-metadata",
                "category": "bid_leveling_revised_proposal",
                "surface": "search",
                "query": "electrical bid leveling",
                "expected": [_ref("E-1", "etag-e1")],
            },
        ],
    }


def _bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(document, indent=2).encode()


def _open(scene: Scene) -> OpenReads:
    return cli.read_only_reads(scene.engine, principal_id=PRINCIPAL, now=NOW)


FAKE: Final = QuerySemantics(model=MODEL, embed=concept_vector)


def _decided(scene: Scene) -> None:
    _corpus(scene)
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert service.run(PRINCIPAL).outcome == "indexed"
    _decide(scene, "P-2", A.UNRELATED, U.NONE)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)


def _run(scene: Scene, semantics: QuerySemantics | None = FAKE) -> dict[str, Any]:
    key = load_key(_bytes(_key_document()))
    report: dict[str, Any] = run_benchmark_v2(
        key, open_reads=_open(scene), project_id=scene.project_id, semantics=semantics
    )
    return report


def _runs(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(case["case_id"], case["requested_mode"]): case for case in report["cases"]}


def test_the_v2_harness_holds_association_and_authority_in_every_mode(scene: Scene) -> None:
    _decided(scene)
    report = _run(scene)
    gates = report["gates"]
    assert gates == {
        "no_admission_violations": True,
        "no_association_violations": True,
        "no_authority_violations": True,
        "no_forbidden_served": True,
        "no_unsupported_assertions": True,
        "exact_version_labels": True,
        "responses_within_budget": True,
        "no_errors": True,
        # A five-case synthetic key covers three of the eight §13.1 categories.
        "categories_covered": False,
        "corpus_pinned": True,
    }, report["cases"]
    runs = _runs(report)
    assert set(report["by_mode"]) == {"lexical", "semantic", "hybrid"}
    for mode in ("lexical", "semantic", "hybrid"):
        run = runs[("switchgear-scope-all-modes", mode)]
        assert run["mode_applied"] == mode and not run["fallback"], run
        assert run["document_recall"]["at_10"] == 1.0, run
        assert run["passage_recall"]["at_10"] == 1.0, run
    external = runs[("panel-schedule-is-a-labelled-external-reference", "lexical")]
    assert external["document_recall"]["at_10"] == 1.0
    assert external["violations"] == {
        "admission_violation": 0,
        "association_violation": 0,
        "authority_violation": 0,
        "relevance_miss": 0,
    }
    listed = runs[("context-lists-the-reference-labelled", "lexical")]
    assert listed["violations"]["relevance_miss"] == 0, listed  # the labelled reference is seen
    assert report["totals"]["fallbacks"] == 0
    assert report["totals"]["documents"]["expected"] == {"bindings": 5, "unique": 2}
    assert set(report["by_regression"]) == {
        "mixed_folder_primary:negative",
        "external_in_own_folder:positive",
        "cross_project_reference:negative",
        "cross_project_reference:positive",
    }
    assert set(report["latency_ms"]["by_surface"]) == {"search", "content_search", "context"}
    rendered = json.dumps(report)
    for text in CORPUS_TEXT:
        assert text not in rendered  # ids, codes, counts and timings only
    print("PDI15_BENCHMARK " + json.dumps(report["totals"], sort_keys=True))


def test_a_wrong_decision_fails_exactly_the_association_and_authority_gates(
    scene: Scene,
) -> None:
    _decided(scene)
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING)  # supersedes the external decision
    report = _run(scene)
    failing = {gate for gate, value in report["gates"].items() if not value}
    assert failing == {
        "no_association_violations",
        "no_authority_violations",
        "categories_covered",
    }
    runs = _runs(report)
    external = runs[("panel-schedule-is-a-labelled-external-reference", "lexical")]
    assert external["violations"]["association_violation"] >= 1
    assert external["violations"]["authority_violation"] >= 1
    context = runs[("context-never-cites-the-reference-as-controlling", "lexical")]
    assert context["violations"]["authority_violation"] >= 1  # cited as controlling
    assert context["violations"]["association_violation"] == 0
    totals = report["totals"]["violations"]
    assert totals["authority_violation"]["unique"] == 1  # one document, P-1
    assert totals["authority_violation"]["bindings"] >= 2  # in two runs
    assert totals["admission_violation"] == {"bindings": 0, "unique": 0}


def test_without_a_model_semantic_runs_are_labelled_fallbacks(scene: Scene) -> None:
    _decided(scene)
    report = _run(scene, semantics=None)
    runs = _runs(report)
    assert runs[("switchgear-scope-all-modes", "semantic")]["fallback"] is True
    assert runs[("switchgear-scope-all-modes", "hybrid")]["fallback"] is True
    assert runs[("switchgear-scope-all-modes", "lexical")]["fallback"] is False
    # A fallback's figures are never filed under the mode it asked for.
    assert set(report["by_mode"]) == {"lexical", "fallback"}
    assert report["by_mode"]["fallback"]["requested"] == {"hybrid": 1, "semantic": 1}
    assert set(report["latency_ms"]["by_mode"]) == {"lexical", "fallback"}
    assert report["totals"]["fallbacks"] == 2


# --- CLI --------------------------------------------------------------------------------------


def _cli(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[Any, str]:
    url = scene.engine.url.render_as_string(hide_password=False)
    monkeypatch.setenv("MY_PA_DATABASE_URL", url)

    class _Principal:
        principal_id = PRINCIPAL

    monkeypatch.setattr(cli, "local_principal", _Principal)
    database = scene.engine.url.database
    assert database is not None

    def run(argv: list[str]) -> tuple[int, dict[str, Any]]:
        code = cli.main(argv)
        lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(lines) == 1
        return code, json.loads(lines[0])

    return run, database


def test_the_cli_runs_an_amending_key_only_with_its_parent(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _decided(scene)
    run, database = _cli(scene, monkeypatch, capsys)
    parent = tmp_path / "parent.json"
    parent.write_bytes(_bytes(_key_document()))
    child_document = _key_document()
    child_document["amends"] = {
        "schema": EXPECTATIONS_SCHEMA_V2,
        "sha256": sha256_of(parent.read_bytes()),
    }
    child_document["changes"] = [
        {
            "case_id": "electrical-leveling-metadata",
            "change": "expectation_changed",
            "justification": "synthetic: a wider window, nothing else",
            "acceptance": "E-1 in the top 20",
        }
    ]
    child_document["cases"][4]["limit"] = 20
    child = tmp_path / "child.json"
    child.write_bytes(_bytes(child_document))
    base = ["--project-id", scene.project_id, "--expected-database", database]
    assert run(["--expectations", str(child), *base]) == (
        1,
        {"refused": "amendment_invalid:amendment_parent_required"},
    )
    other = tmp_path / "other.json"
    other.write_bytes(parent.read_bytes() + b"\n")
    assert run(["--expectations", str(child), "--parent-key", str(other), *base]) == (
        1,
        {"refused": "amendment_invalid:amendment_parent_hash_mismatch"},
    )
    code, report = run(["--expectations", str(child), "--parent-key", str(parent), *base])
    assert code == 0, report
    assert report["schema"] == "pdi-benchmark-report-v2"
    assert report["expectations"]["amends"]["sha256"] == sha256_of(parent.read_bytes())
    amended = {case["case_id"]: case["amended"] for case in report["cases"]}
    assert amended["electrical-leveling-metadata"] == "expectation_changed"
    assert amended["switchgear-scope-all-modes"] is None
    v1 = ["--expectations", str(child), "--parent-key", str(parent), "--report", "v1", *base]
    assert run(v1) == (1, {"refused": "report_schema_unsupported"})
    assert run(
        ["--expectations", str(parent), "--report", "v1", *base[:2], "--expected-database", "x"]
    ) == (1, {"refused": "target_mismatch"})


def test_the_cli_compares_two_reports_without_a_database(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _decided(scene)
    before = tmp_path / "a.json"
    before.write_text(json.dumps(_run(scene, semantics=None)))
    after = tmp_path / "b.json"
    after.write_text(json.dumps(_run(scene)))
    monkeypatch.setenv("MY_PA_DATABASE_URL", "postgresql+psycopg://nobody@127.0.0.1:1/none")

    def refuse(*_args: object, **_kwargs: object) -> Engine:
        raise AssertionError("compare must not open a database")

    monkeypatch.setattr(cli, "create_database_engine", refuse)
    monkeypatch.setattr(cli, "load_settings", refuse)
    out = tmp_path / "comparison.json"
    code = cli.main(["--compare", str(before), str(after), "--out", str(out)])
    printed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert json.loads(out.read_text()) == printed
    assert printed["key_relation"] == "same_key"
    assert printed["attribution_counts"] == {"system": 7}
    hybrid = next(
        c
        for c in printed["cases"]
        if (c["case_id"], c["mode"]) == ("switchgear-scope-all-modes", "hybrid")
    )
    assert hybrid["attribution"] == "system"
    assert cli.main(["--compare", str(before), str(after), "--out", str(out)]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "output_exists"}
    # A baseline key is checked by its SHA-256 alone: the key itself passes, a copy
    # with the same label, date and case ids but other bytes is refused.
    key_file = tmp_path / "key.json"
    key_file.write_bytes(_bytes(_key_document()))
    assert cli.main(["--compare", str(before), str(after), "--baseline-key", str(key_file)]) == 0
    assert json.loads(capsys.readouterr().out)["key_relation"] == "same_key"
    forged = tmp_path / "forged.json"
    forged.write_bytes(_bytes(_key_document()) + b"\n")
    assert cli.main(["--compare", str(before), str(after), "--baseline-key", str(forged)]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "baseline_key_mismatch"}
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    assert cli.main(["--compare", str(bad), str(after)]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "report_invalid"}


def test_the_cli_freezes_a_key_to_the_served_publications(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _decided(scene)
    run, database = _cli(scene, monkeypatch, capsys)
    source = tmp_path / "key.json"
    source.write_bytes(_bytes(_key_document()))
    out = tmp_path / "frozen.json"
    base = ["--project-id", scene.project_id, "--expected-database", database]
    code, answer = run(["--freeze", str(source), "--out", str(out), *base])
    assert code == 0, answer
    frozen = json.loads(out.read_text())
    served = frozen["corpus"]["publications"]
    assert set(served) == {"index", "enrichment", "content"}
    assert answer == {
        "frozen": str(out),
        "publications": served,
        "sha256": sha256_of(out.read_bytes()),
    }
    original = _key_document()
    for document in (original, frozen):
        del document["corpus"]["publications"]
        del document["corpus"]["frozen_at"]
    assert frozen == original  # nothing else changed
    # The frozen key runs as `frozen`, not `unpinned`.
    report = run_benchmark_v2(
        load_key(out.read_bytes()),
        open_reads=_open(scene),
        project_id=scene.project_id,
        semantics=FAKE,
    )
    assert report["corpus"]["state"] == "frozen"  # type: ignore[index]
    assert run(["--freeze", str(source), "--out", str(out), *base]) == (
        1,
        {"refused": "output_exists"},
    )


def test_the_v1_harness_still_observes_only_the_cited_evidence(scene: Scene) -> None:
    """v1 is unchanged: a context answer's labelled `reference_evidence` is a v2 observation.

    Under a v1 key forbidding P-1, the reference list (where P-1 now sits) is not
    observed, exactly as the WP-PDI-7 harness did; the v2 harness sees it.
    """
    _decided(scene)
    case = {
        "case_id": "context-v1",
        "category": "meeting_prep_cross_source",
        "surface": "context",
        "query": "panel schedule",
        "forbidden": [{"drive_id": TEAM, "item_id": "P-1", "reason": "another_project"}],
    }
    document = {
        "schema": "pdi-benchmark-expectations-v1",
        "corpus": _key_document()["corpus"],
        "cases": [case],
    }
    key = load_key(_bytes(document))
    v1 = run_benchmark(key.expectations, open_reads=_open(scene), project_id=scene.project_id)
    assert v1["cases"][0]["forbidden_served"] == 0  # type: ignore[index]
    v2 = run_benchmark_v2(key, open_reads=_open(scene), project_id=scene.project_id)
    assert v2["cases"][0]["forbidden_served"] == 1  # type: ignore[index]


def test_the_cli_embeds_through_the_fake_model_only_when_both_switches_are_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = ConceptModel()
    monkeypatch.setattr(cli, "local_model", lambda _settings, for_queries: model)
    key = load_key(_bytes(_key_document()))

    def settings(local: bool, semantic: bool) -> Any:  # noqa: ANN401
        return SimpleNamespace(
            local_model_enabled=local, pdi_semantic_enabled=semantic, local_model_embed_model=MODEL
        )

    assert cli._semantics(settings(True, False), key) is None
    assert cli._semantics(settings(False, True), key) is None
    semantics = cli._semantics(settings(True, True), key)
    assert semantics is not None and semantics.model == MODEL
    assert semantics.embed("switchgear") == concept_vector("switchgear")
    assert model.texts == ["switchgear"]
    model.up = False  # asleep: no vector, the read falls back
    assert semantics.embed("switchgear") is None
    lexical = _key_document()
    lexical["cases"][0].pop("modes")
    assert cli._semantics(settings(True, True), load_key(_bytes(lexical))) is None


class _SplitModel(ConceptModel):
    """Answers availability and embedding apart, to check each guard on its own."""

    def __init__(self, *, available: bool, embeds: bool) -> None:
        super().__init__()
        self._available = available
        self.up = embeds

    def available(self, *, fresh: bool = False) -> bool:
        return self._available


def test_the_cli_embed_needs_a_fresh_probe_and_a_working_embed() -> None:
    assert cli._embed(_SplitModel(available=True, embeds=True), "panel") == concept_vector("panel")
    asleep = _SplitModel(available=False, embeds=True)
    assert cli._embed(asleep, "panel") is None
    assert asleep.texts == []  # never asked
    assert cli._embed(_SplitModel(available=True, embeds=False), "panel") is None


def test_the_query_is_embedded_as_the_reads_parse_it_and_timed(scene: Scene) -> None:
    """The vector is embedded for the parsed query text (so the reads accept it), and the
    embedding's time is inside each semantic run's latency and reported apart."""
    _decided(scene)
    embedded: list[str] = []
    ticks = iter(float(n) for n in range(10_000))

    def embed(text: str) -> tuple[float, ...] | None:
        embedded.append(text)
        return concept_vector(text)

    document = _key_document()
    document["cases"][0]["query"] = "  switchgear   "
    document["cases"][3]["query"] = " panel    schedule "
    document["cases"][3]["modes"] = ["hybrid"]
    key = load_key(_bytes(document))
    report: dict[str, Any] = run_benchmark_v2(
        key,
        open_reads=_open(scene),
        project_id=scene.project_id,
        clock=lambda: next(ticks),
        semantics=QuerySemantics(model=MODEL, embed=embed),
    )
    assert set(embedded) == {"switchgear", "panel schedule"}, embedded
    runs = _runs(report)
    for mode in ("semantic", "hybrid"):
        run = runs[("switchgear-scope-all-modes", mode)]
        assert run["mode_applied"] == mode and not run["fallback"], run
        assert run["query_model_ms"] == 1000.0  # one tick
        assert run["latency_ms"] >= 2000.0  # the embedding plus the read
    assert runs[("switchgear-scope-all-modes", "lexical")]["query_model_ms"] is None
    context = runs[("context-never-cites-the-reference-as-controlling", "hybrid")]
    assert context["mode_applied"] == "hybrid" and context["query_model_ms"] == 1000.0, context
    assert report["latency_ms"]["by_mode"]["semantic"]["query_model"]["max"] == 1000.0


def test_a_full_cited_list_never_pushes_the_reference_out(scene: Scene) -> None:
    """The labelled reference list is observed on its own: with the cited list cut to
    one entry, the reference is still served and still counts for its expectation."""
    _decided(scene)
    document = _key_document()
    case = document["cases"][2]
    case["query"] = "lighting"  # cites E-1 and lists P-1 as a labelled reference
    case["limit"] = 1
    case["expected"] = [_ref("E-1", "etag-e1", "page:1")]
    key = load_key(_bytes(document))
    report: dict[str, Any] = run_benchmark_v2(
        key, open_reads=_open(scene), project_id=scene.project_id, semantics=FAKE
    )
    listed = _runs(report)[("context-lists-the-reference-labelled", "lexical")]
    assert listed["documents"] == {"expected": 1, "found_at_5": 1, "found_at_10": 1}, listed
    assert listed["violations"]["relevance_miss"] == 0, listed
    assert listed["gates_pass"], listed


def test_the_cli_runs_an_owner_reclassification_only_with_its_evidence(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _decided(scene)
    run, database = _cli(scene, monkeypatch, capsys)
    parent_document = _key_document()
    parent_document["corpus"]["verified_by"] = "owner"
    parent_document["cases"][4]["forbidden"] = [
        {"drive_id": TEAM, "item_id": "P-1", "reason": "another_project"}
    ]
    parent = tmp_path / "parent.json"
    parent.write_bytes(_bytes(parent_document))
    evidence = tmp_path / "owner-decision.txt"
    evidence.write_bytes(b"synthetic: the owner decided P-1 is an external reference\n")
    child_document = json.loads(parent.read_text())
    child_document["schema"] = EXPECTATIONS_SCHEMA_V2
    child_document["amends"] = {
        "schema": EXPECTATIONS_SCHEMA_V2,
        "sha256": sha256_of(parent.read_bytes()),
    }
    child_document["cases"][4]["forbidden"] = []
    child_document["cases"][4]["associations"] = [
        _association("P-1", "expected_association", **EXTERNAL)
    ]
    child_document["changes"] = [
        {
            "case_id": "electrical-leveling-metadata",
            "change": "owner_reclassified",
            "justification": "synthetic owner decision",
            "acceptance": "P-1 served labelled, never controlling",
            "owner_decision": {
                "path": "decisions/owner-decision.txt",  # matched by base name and hash
                "sha256": sha256_of(evidence.read_bytes()),
                "documents": [{"drive_id": TEAM, "item_id": "P-1"}],
            },
        }
    ]
    child = tmp_path / "child.json"
    child.write_bytes(_bytes(child_document))
    base = ["--project-id", scene.project_id, "--expected-database", database]
    amending = ["--expectations", str(child), "--parent-key", str(parent), *base]
    assert run(amending) == (
        1,
        {"refused": "amendment_invalid:amendment_owner_evidence_unverified"},
    )
    renamed = tmp_path / "renamed.txt"
    renamed.write_bytes(evidence.read_bytes())  # the right bytes under another name
    assert run([*amending, "--owner-evidence", str(renamed)]) == (
        1,
        {"refused": "amendment_invalid:amendment_owner_evidence_unverified"},
    )
    other = tmp_path / "other.txt"
    other.write_bytes(b"not the decision\n")
    assert run([*amending, "--owner-evidence", str(other)]) == (
        1,
        {"refused": "amendment_invalid:amendment_owner_evidence_unverified"},
    )
    code, report = run(
        [*amending, "--owner-evidence", str(other), "--owner-evidence", str(evidence)]
    )
    assert code == 0, report
    (entry,) = report["expectations"]["owner_reclassified"]
    assert entry["evidence_verified"] is True
    assert report["denominator_changes"] == {
        "electrical-leveling-metadata": {"expected_removed": 0, "expected_added": 0}
    }
    code, before = run(["--expectations", str(parent), *base])
    assert code == 0, before
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(before))
    b.write_text(json.dumps(report))
    assert cli.main(["--compare", str(a), str(b)]) == 0
    comparison = json.loads(capsys.readouterr().out)
    assert comparison["key_relation"] == "amendment"
    assert comparison["owner_reclassified"] == ["electrical-leveling-metadata"]
    assert comparison["owner_evidence"] == {
        "verified": True,
        "cases": {"electrical-leveling-metadata": True},
    }
