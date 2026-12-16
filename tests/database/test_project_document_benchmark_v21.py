"""WP-PDI-17: benchmark harness v2.1 over a SYNTHETIC association corpus (PDI-PLAT §13.1).

The `database` tier, on the WP-PDI-14 data-flow corpus (E-1 primary by default,
P-1 decided `external_reference` / `reference_only`, P-2 decided `unrelated`).
A v2.1 key states an optional-if-served predicate on P-1, its exact eTag, its
deciding record's provenance and a required contextual authority; the run is
pinned (publications, admissions, association-decision digest, semantic
generation, ranking digest) and re-checks the pins after every observation, so
a decision added or revoked, or a new admission, mid-run aborts it with
`corpus_drift`. The CLI needs `--commit` and `--receipt` for a v2.1 key and
writes the validator transcript, refused or not. Everything here is SYNTHETIC;
semantic and hybrid runs embed through a FAKE concept model.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import delete, insert, select, text, update

from my_pa.application.project_document_benchmark import (
    OpenReads,
    corpus_pins,
    run_benchmark_v21,
)
from my_pa.application.project_document_reads import (
    ContentSearchRequest,
    PassageSemantics,
    ProjectDocumentReads,
)
from my_pa.bootstrap import project_document_benchmark as cli
from my_pa.domain.project_documents.authority_scope import SCOPE_VOCABULARY_VERSION
from my_pa.domain.project_documents.benchmark_v2 import (
    EXPECTATIONS_SCHEMA_V21,
    load_key,
    sha256_of,
)
from my_pa.domain.project_documents.benchmark_v21 import PIN_KINDS, ranking_digest
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)
from my_pa.infrastructure.persistence.tables import (
    embedding_chunks,
    project_document_content_current,
    project_document_content_deltas,
    project_document_content_states,
    project_document_content_withheld,
    project_document_content_writer_items,
    project_document_current,
    project_document_family_members,
    project_document_items,
    project_document_mirror_bindings,
    project_document_registrations,
    project_document_relation_states,
    project_document_relations,
    project_document_semantic_states,
)
from tests.database.test_pdi_association_data_flow import _advance
from tests.database.test_project_document_associations import A, U, _decide
from tests.database.test_project_document_associations import _service as _associations
from tests.database.test_project_document_benchmark_v2 import (
    EXTERNAL,
    FAKE,
    _association,
    _bytes,
    _cli,
    _decided,
    _open,
    _ref,
)
from tests.database.test_project_document_content_writer import WWorld
from tests.database.test_project_document_content_writer import cworld as cworld
from tests.database.test_project_document_content_writer import wworld as wworld
from tests.database.test_project_document_content_writer import xworld as xworld
from tests.database.test_project_document_extraction import TEAM_ITEMS as EXTRACTION_TEAM
from tests.database.test_project_document_mirror import SHARED
from tests.database.test_project_document_reads import TEAM
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_relations import _pass as _relations
from tests.database.test_project_document_semantic import MODEL, ConceptModel, semantic_index
from tests.database.test_project_documents import PRINCIPAL, Scene

pytestmark = pytest.mark.database

COMMIT: Final = "0123456789abcdef0123456789abcdef01234567"


def _if_served(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return _association("P-1", "if_served_must_be", **EXTERNAL, evidence_role="reference", **fields)


def _key_document(record_id: str | None = None) -> dict[str, Any]:
    provenance: dict[str, Any] = {"decided_by": "owner", "source_etag": "etag-p1"}
    if record_id is not None:
        provenance["record_id"] = record_id
    return {
        "schema": EXPECTATIONS_SCHEMA_V21,
        "corpus": {
            "label": "synthetic association corpus (WP-PDI-17)",
            "frozen_at": "2026-12-15T00:00:00Z",
            "verified_by": "synthetic",
            "publications": {},
        },
        "required_regressions": [
            {"kind": "external_in_own_folder", "polarity": "negative"},
            {"kind": "external_in_own_folder", "polarity": "positive"},
        ],
        "mode_thresholds": {"semantic": {"min_genuine_share": 1.0}},
        "cases": [
            {
                "case_id": "switchgear-with-the-reference-if-served",
                "category": "electrical_leveling_workbook_pdf",
                "surface": "content_search",
                "query": "switchgear",
                "modes": ["lexical", "semantic"],
                "expected": [_ref("E-1", "etag-e1", "page:1")],
                "associations": [_if_served(**provenance), _association("P-2", "must_not_serve")],
                "regression": {"kind": "external_in_own_folder", "polarity": "negative"},
            },
            {
                "case_id": "panel-schedule-is-a-labelled-external-reference",
                "category": "electrical_leveling_workbook_pdf",
                "surface": "content_search",
                "query": "panel schedule",
                "expected": [_ref("P-1", "etag-p1", "page:1")],
                "associations": [
                    _association(
                        "P-1", "expected_association", **EXTERNAL, evidence_role="reference"
                    ),
                ],
                "regression": {"kind": "external_in_own_folder", "polarity": "positive"},
            },
            {
                "case_id": "context-never-uses-the-reference-as-subject",
                "category": "meeting_prep_cross_source",
                "surface": "context",
                "query": "panel schedule",
                "associations": [
                    _if_served(context_authority={"expect": "not_controlling", "required": True})
                ],
                "expected": [],
            },
        ],
    }


def _pins(scene: Scene) -> Any:  # noqa: ANN401
    return cli.read_only_pins(
        scene.engine, principal_id=PRINCIPAL, project_id=scene.project_id, semantic_model=MODEL
    )


def _clock() -> datetime:
    return datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _run(
    scene: Scene, document: dict[str, Any] | None = None, open_reads: OpenReads | None = None
) -> dict[str, Any]:
    key = load_key(_bytes(document or _key_document()))
    report: dict[str, Any] = run_benchmark_v21(
        key,
        open_reads=open_reads or _open(scene),
        project_id=scene.project_id,
        pins=_pins(scene),
        commit=COMMIT,
        receipt_sha256="0" * 64,
        now=_clock,
        semantics=FAKE,
    )
    return report


def _record_id(scene: Scene, item: str) -> str:
    with scene.engine.connect() as connection:
        found = connection.execute(
            text(
                "select record_id from knowledge.project_document_associations "
                "where project_id = :p and item_id = :i order by recorded_at desc limit 1"
            ),
            {"p": scene.project_id, "i": item},
        ).scalar_one()
    return str(found)


def _rows(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(row["case_id"], row["requested_mode"]): row for row in report["cases"]}


def test_a_pinned_v21_run_holds_every_assertion(scene: Scene) -> None:
    _decided(scene)
    report = _run(scene, _key_document(_record_id(scene, "P-1")))
    assert report["schema"] == "pdi-benchmark-report-v2.1"
    record = report["run"]
    assert record["state"] == "pinned" and record["drift"] is None
    assert record["commit"] == COMMIT
    assert record["observations_checked"] == len(report["cases"]) == 4
    assert set(record["pins"]) == set(PIN_KINDS)
    assert record["pins"] == record["end_pins"]
    assert all(record["pins"][kind] for kind in ("index", "enrichment", "content"))
    assert len(record["pins"]["associations"]) == 64
    assert record["pins"]["semantic_readiness"] == "ready"
    gates = report["gates"]
    assert {gate for gate, value in gates.items() if not value} == {"categories_covered"}
    rows = _rows(report)
    reference = rows[("panel-schedule-is-a-labelled-external-reference", "lexical")]
    assert reference["streams"]["reference"]["recall_at_10"] == 1.0
    assert reference["streams"]["subject"]["bindings"] == 0
    switchgear = rows[("switchgear-with-the-reference-if-served", "lexical")]
    assert switchgear["streams"]["subject"]["recall_at_10"] == 1.0
    context = rows[("context-never-uses-the-reference-as-subject", "lexical")]
    assert context["assertions"].get("subject_use", {"failed": 0})["failed"] == 0
    # WP-PDI-18: every served block exposes its contextual authority, so the
    # required `context_authority` assertion is evaluated (and holds).
    assert report["context_authority"]["pass"] >= 1
    assert report["context_authority"]["fail"] == 0
    assert report["context_authority"]["required_not_evaluable"] == 0
    qualification = report["qualification"]
    assert qualification["qualified"] is False
    assert set(qualification["reasons"]) == {"gate_failed:categories_covered"}
    assert qualification["modes"]["semantic"]["status"] == "qualified"
    assert report["streams"]["authority_leakage"]["leaked"]["bindings"] == 0
    print("PDI17_BENCHMARK " + json.dumps(report["streams"], sort_keys=True))


def test_a_wrong_decision_fails_the_if_served_predicate(scene: Scene) -> None:
    _decided(scene)
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING)  # supersedes the external decision
    report = _run(scene)
    assert report["gates"]["no_association_violations"] is False
    assert report["gates"]["no_authority_violations"] is False
    failed = {name for name, n in report["assertions"].items() if n["failed"]}
    assert {"association_class", "evidence_role", "label", "subject_use"} <= failed
    assert report["streams"]["authority_leakage"]["leaked"]["unique"] == 1


def test_the_pins_change_with_a_decision_and_the_ranking_digest_is_the_served_one(
    scene: Scene,
) -> None:
    _decided(scene)
    first = _pins(scene)()
    assert _pins(scene)() == first
    with _open(scene)() as reads:
        answer = reads.content_search(
            ContentSearchRequest.build(project_id=scene.project_id, query="switchgear")
        )
    with scene.engine.connect() as connection:
        direct = corpus_pins(
            SqlProjectDocumentRelations(connection),
            principal_id=PRINCIPAL,
            project_id=scene.project_id,
            semantic_model=None,
        )
    assert ranking_digest(answer["ranking"]) == first["ranking"]  # type: ignore[arg-type]
    # Computed without a model: every pin but the model-measured readiness is the same.
    assert set(direct) == set(PIN_KINDS)
    assert {k: v for k, v in direct.items() if k != "semantic_readiness"} == {
        k: v for k, v in first.items() if k != "semantic_readiness"
    }
    assert direct["semantic"] is not None and direct["presence"] is not None
    # Without a model, readiness is read with the model the semantic state records.
    assert direct["semantic_readiness"] == first["semantic_readiness"] is not None
    _decide(scene, "D-1", A.RELATED, U.REFERENCE_ONLY)
    assert _pins(scene)()["associations"] != first["associations"]


def _drifting(scene: Scene, change: Any, at: int) -> OpenReads:  # noqa: ANN401
    """The corpus changes inside the `at`-th read transaction (before its read)."""
    inner = _open(scene)
    calls = {"n": 0}

    @contextmanager
    def open_reads(semantic: PassageSemantics | None = None) -> Iterator[ProjectDocumentReads]:
        calls["n"] += 1
        if calls["n"] == at:
            change()
        with inner(semantic) as reads:
            yield reads

    return open_reads


@pytest.mark.parametrize(
    ("change", "kinds"),
    [
        ("decision_added", {"associations"}),
        ("decision_revoked", {"associations"}),
        ("admission", {"index", "index_admission"}),
    ],
)
def test_a_drift_mid_run_aborts_and_is_never_qualified(
    scene: Scene, change: str, kinds: set[str]
) -> None:
    _decided(scene)
    actions = {
        "decision_added": lambda: _decide(scene, "D-1", A.RELATED, U.REFERENCE_ONLY),
        "decision_revoked": lambda: _decide(scene, "P-1", None, None),
        "admission": lambda: _advance(scene),
    }
    # call 1: the served publications; call 2: observation 1; call 3: observation 2.
    report = _run(scene, open_reads=_drifting(scene, actions[change], at=3))
    assert report["aborted"] == "corpus_drift"
    drift = report["run"]["drift"]
    assert drift["observation"] == 2 and drift["case_id"].startswith("switchgear")
    assert set(drift["kinds"]) >= kinds
    assert len(report["cases"]) == 1  # the drifted observation is never scored
    assert report["run"]["state"] == "corpus_drift"
    assert report["qualification"]["qualified"] is False
    assert "corpus_drift" in report["qualification"]["reasons"]
    assert report["run"]["pins"] != report["run"]["end_pins"]


def test_a_drift_after_the_last_observation_is_caught(scene: Scene) -> None:
    _decided(scene)
    calls = {"n": 0}
    pins = _pins(scene)

    def drifting() -> Any:  # noqa: ANN401
        calls["n"] += 1
        if calls["n"] == 5:  # start + 4 observations: the check after the last one
            _decide(scene, "D-1", A.RELATED, U.REFERENCE_ONLY)
        return pins()

    key = load_key(_bytes(_key_document()))
    report: dict[str, Any] = run_benchmark_v21(
        key,
        open_reads=_open(scene),
        project_id=scene.project_id,
        pins=drifting,
        commit=COMMIT,
        receipt_sha256=None,
        now=_clock,
        semantics=FAKE,
    )
    assert report["run"]["drift"]["observation"] == 4
    assert len(report["cases"]) == 3
    assert report["qualification"]["qualified"] is False


# --- CLI --------------------------------------------------------------------------------------


def test_the_cli_needs_a_commit_and_writes_the_receipt(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _decided(scene)
    run, database = _cli(scene, monkeypatch, capsys)
    key = tmp_path / "key.json"
    key.write_bytes(_bytes(_key_document()))
    receipt = tmp_path / "receipt.json"
    base = ["--expectations", str(key), "--project-id", scene.project_id]
    base += ["--expected-database", database]
    assert run(base) == (1, {"refused": "commit_required"})
    assert run([*base, "--commit", "HEAD"]) == (1, {"refused": "commit_invalid"})
    assert run([*base, "--commit", COMMIT]) == (1, {"refused": "receipt_required"})
    assert run([*base, "--commit", COMMIT, "--receipt", str(receipt), "--report", "v2"]) == (
        1,
        {"refused": "report_schema_unsupported"},
    )
    assert not receipt.exists()
    monkeypatch.setenv("MY_PA_BUILD_COMMIT", "f" * 40)  # another build is running
    code, report = run([*base, "--commit", COMMIT, "--receipt", str(receipt)])
    assert code == 0, report  # a mismatch is recorded, never refused
    written = json.loads(receipt.read_text())
    assert written["outcome"] == "valid" and written["commit"] == COMMIT
    assert written["build_commit"] == {"value": "f" * 40, "source": "env"}
    assert written["commit_check"] == "mismatch"
    assert report["run"]["commit_check"] == "mismatch"
    assert report["run"]["build_commit"] == {"value": "f" * 40, "source": "env"}
    assert written["key"]["sha256"] == sha256_of(key.read_bytes())
    assert report["run"]["validation_receipt_sha256"] == sha256_of(receipt.read_bytes())
    assert report["run"]["commit"] == COMMIT
    assert run([*base, "--commit", COMMIT, "--receipt", str(receipt)]) == (
        1,
        {"refused": "receipt_exists"},
    )


def test_the_cli_writes_the_receipt_of_a_refused_amendment(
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
        "schema": EXPECTATIONS_SCHEMA_V21,
        "sha256": sha256_of(parent.read_bytes()),
    }
    child_document["changes"] = [
        {
            "case_id": "switchgear-with-the-reference-if-served",
            "change": "expectation_changed",
            "justification": "synthetic: drop the passage",
            "acceptance": "E-1 anywhere",
        }
    ]
    child_document["cases"][0]["expected"] = [_ref("E-1", "etag-e1")]
    child = tmp_path / "child.json"
    child.write_bytes(_bytes(child_document))
    receipt = tmp_path / "receipt.json"
    argv = ["--expectations", str(child), "--project-id", scene.project_id]
    argv += ["--expected-database", database, "--commit", COMMIT, "--receipt", str(receipt)]
    assert run([*argv, "--parent-key", str(parent)]) == (
        1,
        {"refused": "amendment_invalid:amendment_weakens_binding"},
    )
    written = json.loads(receipt.read_text())
    assert written["outcome"] == "refused"
    assert written["refusal"] == "amendment_invalid:amendment_weakens_binding"
    assert written["parent"]["sha256"] == sha256_of(parent.read_bytes())
    assert written["steps"][-1]["outcome"] == "refused"


def test_a_served_ranking_other_than_the_pinned_one_is_a_drift(scene: Scene) -> None:
    _decided(scene)
    pins = _pins(scene)

    def other_ranking() -> dict[str, str | None]:
        return {**pins(), "ranking": "0" * 32}  # stable, but not what the reads rank with

    key = load_key(_bytes(_key_document()))
    report: dict[str, Any] = run_benchmark_v21(
        key,
        open_reads=_open(scene),
        project_id=scene.project_id,
        pins=other_ranking,
        commit=COMMIT,
        receipt_sha256=None,
        now=_clock,
        semantics=FAKE,
    )
    assert report["run"]["drift"]["kinds"] == ["ranking_served"]
    assert report["run"]["drift"]["observation"] == 1


def test_the_cli_exits_1_with_the_partial_report_on_drift(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _decided(scene)
    run, database = _cli(scene, monkeypatch, capsys)
    real = cli.read_only_pins

    def drifting(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        pins = real(*args, **kwargs)
        calls = {"n": 0}

        def read() -> Any:  # noqa: ANN401
            calls["n"] += 1
            found = dict(pins())
            if calls["n"] > 2:
                found["associations"] = "f" * 64
            return found

        return read

    monkeypatch.setattr(cli, "read_only_pins", drifting)
    key = tmp_path / "key.json"
    key.write_bytes(_bytes(_key_document()))
    code, report = run(
        [
            "--expectations",
            str(key),
            "--project-id",
            scene.project_id,
            "--expected-database",
            database,
            "--commit",
            COMMIT,
            "--receipt",
            str(tmp_path / "receipt.json"),
        ]
    )
    assert code == 1
    assert report["aborted"] == "corpus_drift"
    assert report["qualification"]["qualified"] is False


# --- corrective cycle 1 (H05): every operator action that changes what is served ----------


def _lexical_key() -> dict[str, Any]:
    document = _key_document()
    document["mode_thresholds"] = {}
    for case in document["cases"]:
        case["modes"] = ["lexical"]
    return document


def _lexical_pins(scene: Scene) -> Any:  # noqa: ANN401
    """What the CLI reads for a lexical-only key: no semantic model at all."""
    return cli.read_only_pins(
        scene.engine, principal_id=PRINCIPAL, project_id=scene.project_id, semantic_model=None
    )


def _semantic_switch(scene: Scene, *, enabled: bool, run: bool) -> None:
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=enabled)
    if run:
        service.run(PRINCIPAL)


def _semantic_purge(scene: Scene) -> None:
    service = semantic_index(scene.engine, ConceptModel())
    service.set_enabled(PRINCIPAL, scene.project_id, enabled=False)
    assert service.purge(PRINCIPAL, scene.project_id) != "not_found"


def _withhold(scene: Scene, presence: str) -> None:
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "E-1", presence)


def _switch(scene: Scene, kind: PublicationKind, *, enabled: bool) -> None:
    scene.service.set_enabled(PRINCIPAL, scene.project_id, kind, enabled=enabled)


def _import(scene: Scene) -> None:
    """`project_document_associations import`: a decisions file, applied."""
    decisions = (
        b'{"schema": "pdi-association-decisions-v1", "project_id": "%s", "decisions": ['
        b'{"scope": "item", "drive_id": "%s", "item_id": "D-1", "association_class": '
        b'"related", "authority": "reference_only", "decided_by": "owner", '
        b'"actor_id": "synthetic-owner", "basis": [{"kind": "note", "value": "x"}]}]}'
    ) % (scene.project_id.encode(), TEAM.encode())
    written = _associations(scene.engine).import_file(PRINCIPAL, decisions, dry_run=False)
    assert written.document()["appended"] == 1


def _nothing(scene: Scene) -> None:
    """No setup beyond the decided corpus."""


#: `(setup, operator action, the pins it must move)`, one per action that changes what
#: the reads serve. Each action runs inside observation 2 of a pinned lexical run.
OPERATOR_ACTIONS: Final[dict[str, tuple[Any, Any, set[str]]]] = {
    "withhold_access_revoked": (
        _nothing,
        lambda scene: _withhold(scene, "access_revoked"),
        {"presence", "served"},
    ),
    "withhold_out_of_scope": (
        _nothing,
        lambda scene: _withhold(scene, "out_of_scope"),
        {"presence", "served"},
    ),
    "disable_content": (
        _nothing,
        lambda scene: _switch(scene, PublicationKind.CONTENT, enabled=False),
        {"content_enabled"},
    ),
    "disable_enrichment": (
        _nothing,
        lambda scene: _switch(scene, PublicationKind.ENRICHMENT, enabled=False),
        {"enrichment_enabled"},
    ),
    "disable_index": (
        _nothing,
        lambda scene: _switch(scene, PublicationKind.INDEX, enabled=False),
        {"index_enabled"},
    ),
    "enable_content": (
        lambda scene: _switch(scene, PublicationKind.CONTENT, enabled=False),
        lambda scene: _switch(scene, PublicationKind.CONTENT, enabled=True),
        {"content_enabled"},
    ),
    "semantic_disable": (
        _nothing,
        lambda scene: _semantic_switch(scene, enabled=False, run=False),
        {"semantic_enabled", "semantic"},
    ),
    "semantic_disabled_pass": (
        lambda scene: _semantic_switch(scene, enabled=False, run=False),
        lambda scene: semantic_index(scene.engine, ConceptModel()).run(PRINCIPAL),
        {"semantic"},
    ),
    "semantic_enable_and_index": (
        lambda scene: _semantic_switch(scene, enabled=False, run=True),
        lambda scene: _semantic_switch(scene, enabled=True, run=True),
        {"semantic_enabled", "semantic"},
    ),
    "semantic_purge": (
        _nothing,
        _semantic_purge,
        {"semantic_enabled", "semantic"},
    ),
    "association_decide": (
        _nothing,
        lambda scene: _decide(scene, "D-1", A.RELATED, U.REFERENCE_ONLY),
        {"associations"},
    ),
    "association_revoke": (
        _nothing,
        lambda scene: _decide(scene, "P-1", None, None),
        {"associations"},
    ),
    "association_import": (_nothing, _import, {"associations"}),
    "readmit": (_nothing, _advance, {"index", "index_admission", "served"}),
    "relations_pass": (
        _advance,  # the inputs changed; the relations are re-derived inside the run
        lambda scene: _relations(scene.engine).run(PRINCIPAL),
        {"relations"},
    ),
}


@pytest.mark.parametrize("action", sorted(OPERATOR_ACTIONS))
def test_every_operator_action_is_a_drift_of_a_pinned_lexical_run(
    scene: Scene, action: str
) -> None:
    setup, change, kinds = OPERATOR_ACTIONS[action]
    _decided(scene)
    setup(scene)
    key = load_key(_bytes(_lexical_key()))
    report: dict[str, Any] = run_benchmark_v21(
        key,
        open_reads=_drifting(scene, lambda: change(scene), at=3),
        project_id=scene.project_id,
        pins=_lexical_pins(scene),
        commit=COMMIT,
        receipt_sha256="0" * 64,
        now=_clock,
        semantics=None,
    )
    assert report["aborted"] == "corpus_drift", report["run"]
    drift = report["run"]["drift"]
    assert drift["observation"] == 2
    assert set(drift["kinds"]) >= kinds, drift["kinds"]
    assert report["qualification"]["qualified"] is False


def test_a_lexical_run_with_no_operator_action_stays_pinned(scene: Scene) -> None:
    _decided(scene)
    key = load_key(_bytes(_lexical_key()))
    report: dict[str, Any] = run_benchmark_v21(
        key,
        open_reads=_open(scene),
        project_id=scene.project_id,
        pins=_lexical_pins(scene),
        commit=COMMIT,
        receipt_sha256="0" * 64,
        now=_clock,
        semantics=None,
    )
    assert report["run"]["state"] == "pinned" and report["run"]["drift"] is None
    assert report["run"]["observations_checked"] == 3


def test_a_pass_that_changes_nothing_moves_no_pin(scene: Scene) -> None:
    """Scheduled passes that change nothing served never abort a run."""
    _decided(scene)
    _relations(scene.engine).run(PRINCIPAL)
    before = _lexical_pins(scene)()
    semantic_index(scene.engine, ConceptModel()).run(PRINCIPAL)
    _relations(scene.engine).run(PRINCIPAL)
    scene.service.rebuild_content(PRINCIPAL, scene.project_id, from_checkpoint=False)
    scene.settle()
    assert _lexical_pins(scene)() == before


def test_the_build_commit_comes_from_the_environment_else_the_checkout(tmp_path: Path) -> None:
    stated = "abcdef0123456789abcdef0123456789abcdef01"
    assert cli.build_commit({"MY_PA_BUILD_COMMIT": stated}) == (stated, "env")
    assert cli.build_commit({}, checkout=tmp_path) == (None, "unavailable")
    # Installed inside some other repository (a site-packages under a checkout): never
    # borrow that repository's HEAD.
    other = tmp_path / "other"
    other.mkdir()
    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=s", "-c", "user.email=s@x"]
    subprocess.run([*git, "init", "-q", str(other)], check=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [*git, "-C", str(other), "commit", "-q", "--allow-empty", "-m", "s"], check=True
    )
    installed = other / "site-packages"
    installed.mkdir()
    assert cli.build_commit({}, checkout=installed) == (None, "unavailable")
    found, source = cli.build_commit({})  # this checkout
    assert source == "git" and found is not None and len(found) == 40


#: One stored column per served-state component, and the pin it must move. Written
#: directly: each component is in its digest on its own (none masks another).
COMPONENTS: Final = {
    "items_presence": (
        project_document_items,
        {"presence": "out_of_scope"},
        "presence",
    ),
    "current_projection": (
        project_document_current,
        {"source_etag": "etag-synthetic"},
        "served",
    ),
    "content_projection": (
        project_document_content_current,
        None,  # a row gone from the projection (its foreign keys pin every column)
        "served",
    ),
    "semantic_state": (
        project_document_semantic_states,
        {"runtime_version": "synthetic-runtime"},
        "semantic",
    ),
    "semantic_chunks": (embedding_chunks, {"text_digest": "0" * 64}, "semantic"),
    "relation_state": (
        project_document_relation_states,
        {"input_digest": "0" * 64},
        "relations",
    ),
    "relation_rows": (project_document_relations, {"status_reason": "synthetic"}, "relations"),
    "family_rows": (project_document_family_members, {"status": "stale"}, "relations"),
    "registration": (
        project_document_registrations,
        {"registry_sha256": "0" * 64},
        "registration",
    ),
    "object_states": (
        project_document_content_states,
        {"status": "invalidated", "reason": "synthetic"},
        "served",
    ),
}


@pytest.mark.parametrize("component", sorted(COMPONENTS))
def test_each_served_state_component_moves_its_pin(scene: Scene, component: str) -> None:
    _decided(scene)
    _relations(scene.engine).run(PRINCIPAL)
    table, values, pin = COMPONENTS[component]
    before = _lexical_pins(scene)()
    mine = table.c.project_id == scene.project_id
    with scene.engine.begin() as connection:
        changed = connection.execute(
            delete(table).where(mine, table.c.item_id == "D-1")
            if values is None
            else update(table).where(mine).values(**values)
        ).rowcount
    assert changed > 0, component
    after = _lexical_pins(scene)()
    assert after[pin] != before[pin]


def test_a_producer_withholding_alone_moves_the_presence_pin(scene: Scene) -> None:
    """Corrective cycle 2 (R4): kept, and isolated. A `removed` withholding sets no
    presence, yet withdraws the item; a content fold writes it under an admission
    (which moves `content_admission` too), so the row is written here alone."""
    _decided(scene)
    deltas, withheld = project_document_content_deltas, project_document_content_withheld
    before = _lexical_pins(scene)()
    with scene.engine.begin() as connection:
        row = connection.execute(
            select(deltas).where(deltas.c.project_id == scene.project_id).limit(1)
        ).one()
        connection.execute(
            insert(withheld).values(
                principal_id=row.principal_id,
                project_id=row.project_id,
                drive_id=TEAM,
                item_id="E-1",
                withholding="removed",
                admission_id=row.admission_id,
                row_no=row.row_no,
                withheld_at=datetime.now(UTC),
            )
        )
    after = _lexical_pins(scene)()
    assert after["presence"] != before["presence"]


# --- corrective cycle 2 (R1): the native-object guard ---------------------------------


def _native_pins(wworld: WWorld) -> Any:  # noqa: ANN401
    return cli.read_only_pins(
        wworld.engine, principal_id=PRINCIPAL, project_id=wworld.project_id, semantic_model=None
    )


def _served_items(wworld: WWorld) -> set[str]:
    passages = wworld.admission().current_passages(PRINCIPAL, wworld.project_id, limit=500)
    return {passage.item_id for passage in passages}


def _binding(wworld: WWorld, item_id: str) -> Any:  # noqa: ANN401
    table = project_document_mirror_bindings
    with wworld.engine.connect() as connection:
        return connection.execute(select(table).where(table.c.item_id == item_id)).one()


def _source_not_current(wworld: WWorld) -> str:
    """The item leaves the index; the next mirror pass revokes its binding."""
    world = wworld.c.x.world
    world.admit(tuple(item for item in EXTRACTION_TEAM if item.item_id != "X-1"))
    return "X-1"


def _source_edited(wworld: WWorld) -> str:
    """The mirrored file changes under the same eTag; the next pass re-binds it."""
    world = wworld.c.x.world
    target = world.work / _binding(wworld, "R-1").mirror_path
    target.write_bytes(bytes(255 - b for b in target.read_bytes()))  # same length
    return "R-1"


def _root_disabled(wworld: WWorld) -> str:
    world = wworld.c.x.world
    world.mirrors().set_enabled(PRINCIPAL, world.project_id, SHARED, enabled=False)
    return "S-1"


NATIVE_ACTIONS: Final = {
    "mirror_source_not_current": (_source_not_current, True, "revoked", "source_not_current"),
    "mirror_source_edit": (_source_edited, True, "conflict", "same_etag_other_bytes"),
    "set_root_enabled_false": (_root_disabled, False, "revoked", "root_disabled"),
}


@pytest.mark.parametrize("action", sorted(NATIVE_ACTIONS))
def test_every_native_binding_action_moves_the_native_pin(wworld: WWorld, action: str) -> None:
    """A binding that moves in place withdraws a native object from every answer at
    once (`_native_binding_holds`), with no admission: only `native` sees it. Any
    moved pin is a drift (`test_every_operator_action_is_a_drift_of_a_pinned_lexical_run`)."""
    wworld.run()
    act, mirror_pass, status, reason = NATIVE_ACTIONS[action]
    pins = _native_pins(wworld)
    if mirror_pass:
        item = act(wworld)  # the source side moves; the mirror pass is the action
        before = pins()
        wworld.c.x.world.run()
    else:
        before = pins()
        item = act(wworld)
    assert (_binding(wworld, item).status, _binding(wworld, item).reason) == (status, reason)
    assert item not in _served_items(wworld)
    after = pins()
    assert after["native"] != before["native"]
    assert {kind for kind in PIN_KINDS if after[kind] != before[kind]} <= {"native"}


@pytest.mark.parametrize("component", ["writer", "bindings"])
def test_each_native_component_moves_the_native_pin(wworld: WWorld, component: str) -> None:
    wworld.run()
    table = {
        "writer": project_document_content_writer_items,
        "bindings": project_document_mirror_bindings,
    }[component]
    pins = _native_pins(wworld)
    before = pins()
    assert "R-1" in _served_items(wworld)
    with wworld.engine.begin() as connection:
        changed = connection.execute(
            update(table).where(table.c.item_id == "R-1").values(sha256="0" * 64)
        ).rowcount
    assert changed == 1
    assert "R-1" not in _served_items(wworld)  # each alone withdraws it
    after = pins()
    assert after["native"] != before["native"]


# --- WP-PDI-18: the `context_authority` assertion is evaluable ---------------------------------


def _scoped_key(expect: str, query: str) -> dict[str, Any]:
    document = _key_document()
    document["cases"] = [
        {
            "case_id": "the-scoped-leveling-in-context",
            "category": "meeting_prep_cross_source",
            "surface": "context",
            "query": query,
            "associations": [
                _association(
                    "E-1",
                    "expected_association",
                    association_class="primary",
                    authority="controlling",
                    evidence_role="subject",
                    context_authority={"expect": expect, "required": True},  # type: ignore[arg-type]
                )
            ],
            "expected": [],
        }
    ]
    document["required_regressions"] = []
    return document


@pytest.mark.parametrize(
    ("scope", "expect", "query", "outcome"),
    [
        (("mep",), "controlling", "switchgear", "pass"),
        (("dewatering",), "controlling", "switchgear", "fail"),
        (("dewatering",), "not_controlling", "switchgear", "pass"),
        (("dewatering",), "supporting", "switchgear", "pass"),
        ((), "controlling", "switchgear", "pass"),
    ],
)
def test_a_key_requiring_context_authority_qualifies_or_fails_on_the_scope(
    scene: Scene, scope: tuple[str, ...], expect: str, query: str, outcome: str
) -> None:
    """E-1 is controlling, scoped to `scope` (none: unscoped). A context question
    about switchgear (`mep`) serves it as controlling only inside its scope."""
    _decided(scene)
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=scope)
    report = _run(scene, _scoped_key(expect, query))
    totals = report["context_authority"]
    assert totals["required_not_evaluable"] == 0
    assert totals[outcome] >= 1 and totals["fail" if outcome == "pass" else "pass"] == 0
    reasons = set(report["qualification"]["reasons"])
    assert "context_authority_not_evaluable" not in reasons
    assert report["gates"]["no_authority_violations"] is (outcome == "pass")


def test_a_scope_moves_the_associations_pin_and_the_vocabulary_is_in_the_ranking_pin(
    scene: Scene,
) -> None:
    """The served contextual authority depends on the stored scope (associations
    pin) and on the scope vocabulary (ranking pin's served description)."""
    _decided(scene)
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING)
    unscoped = _pins(scene)()
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=("dewatering",))
    scoped = _pins(scene)()
    assert scoped["associations"] != unscoped["associations"]
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=("mep",))
    assert _pins(scene)()["associations"] not in {
        scoped["associations"],
        unscoped["associations"],
    }
    assert {k: v for k, v in scoped.items() if k != "associations"} == {
        k: v for k, v in unscoped.items() if k != "associations"
    }
    with _open(scene)() as reads:
        answer = reads.content_search(
            ContentSearchRequest.build(project_id=scene.project_id, query="switchgear")
        )
    assert answer["ranking"]["authority_scope"] == SCOPE_VOCABULARY_VERSION
    assert ranking_digest(answer["ranking"]) == scoped["ranking"]
