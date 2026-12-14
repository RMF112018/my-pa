"""WP-PDI-4: the PDI passage semantic index rules that need no server (PDI-PLAT-09/13).

The hybrid ranking rule, readiness, the identifier constraint, the exact
excerpt at a chunk offset, the passage chunker, the pass outcome, the sweep's
own-step composition and budget, the cycle step, the switch (default off) and
the CLI's target guard. The pass and the reads run against a live server in
`tests/database/test_project_document_semantic.py`. Synthetic.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.embedding_sweep import IndexBudget, IndexSweep
from my_pa.application.project_document_semantic import (
    OUTCOMES,
    SemanticIndexSettings,
    SemanticPassReport,
    outcome_of,
)
from my_pa.bootstrap.project_document_content_writer import PDI_CONTENT_WRITER_LOCK_KEY
from my_pa.bootstrap.project_document_semantic import (
    PDI_SEMANTIC_LOCK_KEY,
    main,
    semantic_settings,
)
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.domain.project_documents.reads import excerpt_at, parse_query
from my_pa.domain.project_documents.semantic import (
    HYBRID_TIER,
    Retrieval,
    SemanticReadiness,
    hybrid_order,
    identifier_query,
    passage_source_id,
    semantic_order,
    semantic_readiness,
    semantic_score,
)
from my_pa.domain.search.semantic_sources import (
    INDEXED_KINDS,
    MAX_CHUNK_CHARS,
    OWN_STEP_KINDS,
    SemanticSourceKind,
    SourceDocument,
    document_chunks,
)
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_workerpdisemantic1"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"
KIND: Final = SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE
ORDER: Final = {key: (key,) for key in "abcdefgh"}


# --- the hybrid ranking rule --------------------------------------------------------------


def test_every_lexical_hit_outranks_every_semantic_only_hit() -> None:
    ranked = hybrid_order(["c", "d"], {"a": 0.99, "b": 0.98, "d": 0.10}, ORDER)
    assert [found.key for found in ranked] == ["d", "c", "a", "b"]
    assert [found.retrieval for found in ranked] == [
        Retrieval.HYBRID,
        Retrieval.LEXICAL,
        Retrieval.SEMANTIC,
        Retrieval.SEMANTIC,
    ]
    assert min(f.score for f in ranked[:2]) > HYBRID_TIER > max(f.score for f in ranked[2:])
    assert (ranked[0].lexical_rank, ranked[0].semantic_rank) == (2, 3)


def test_semantic_order_is_by_cosine_with_a_total_tiebreak() -> None:
    ranked = semantic_order({"b": 0.5, "a": 0.5, "c": 0.9}, ORDER)
    assert [found.key for found in ranked] == ["c", "a", "b"]
    assert [found.semantic_rank for found in ranked] == [1, 2, 3]
    assert semantic_score(1.0) < HYBRID_TIER and semantic_score(-2.0) == 0


def test_the_identifier_constraint_keeps_only_groups_naming_a_number() -> None:
    constrained = identifier_query(parse_query("panel E-101 lighting"))
    assert constrained is not None
    assert [group.tokens for group in constrained.required] == [("e", "101")]
    assert constrained.ranking_only == ()
    assert identifier_query(parse_query("panel lighting")) is None


def test_the_source_id_binds_project_version_and_ordinal() -> None:
    assert passage_source_id("prj_a1b2c3d4", "v_" + "0" * 64, 3) == (
        "prj_a1b2c3d4:v_" + "0" * 64 + ":3"
    )


# --- readiness ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "enabled", "eligible", "indexed", "outcome", "expected"),
    [
        (False, True, 5, 5, None, SemanticReadiness.DISABLED),
        (True, False, 5, 5, None, SemanticReadiness.NOT_ENABLED),
        (True, True, 0, 0, None, SemanticReadiness.EMPTY),
        (True, True, 5, 5, "model_unavailable", SemanticReadiness.READY),
        (True, True, 5, 2, "model_unavailable", SemanticReadiness.DEFERRED),
        (True, True, 5, 2, "budget_exhausted", SemanticReadiness.PARTIAL),
        (True, True, 5, 0, None, SemanticReadiness.NOT_READY),
    ],
)
def test_readiness(
    switch: bool,
    enabled: bool,
    eligible: int,
    indexed: int,
    outcome: str | None,
    expected: SemanticReadiness,
) -> None:
    assert (
        semantic_readiness(
            switch_on=switch,
            project_enabled=enabled,
            eligible=eligible,
            indexed=indexed,
            last_outcome=outcome,
        )
        is expected
    )


# --- the exact excerpt and the chunker -----------------------------------------------------


def test_an_excerpt_at_a_chunk_offset_is_an_exact_substring() -> None:
    stored = "alpha " * 50 + "beta " * 50
    found = excerpt_at(stored, 300, 40)
    assert stored[found.start : found.end] == found.text
    assert found.start == 300 and found.truncated
    tail = excerpt_at(stored, len(stored) - 5, 40)
    assert tail.end == len(stored) and len(tail.text) == 40
    assert excerpt_at("short", 3, 40).text == "short"


def test_the_passage_chunker_slices_the_stored_text_with_its_offsets() -> None:
    body = ("Synthetic sentence about conduit. " * 150).strip()
    document = SourceDocument(
        kind=KIND,
        source_id="prj_a1b2c3d4:v_x:0",
        source_version="pdi_passage_v1",
        title=None,
        body=body,
        derived=False,
        project_id="prj_a1b2c3d4",
        item_time=None,
        locator={"locator": "page:1", "ordinal": 0, "extraction_profile": "p"},
    )
    pieces = document_chunks(document)
    assert len(pieces) > 1
    for piece in pieces:
        assert piece.locator is not None
        start, end = piece.locator["start_char"], piece.locator["end_char"]
        assert body[start:end] == piece.text
        assert len(piece.text) <= MAX_CHUNK_CHARS
        assert piece.locator["locator"] == "page:1"


# --- the pass -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ({"skipped_unavailable": 1, "sources_indexed": 3}, ("model_unavailable", True)),
        ({"sources_failed": 1}, ("sources_failed", True)),
        ({"budget_exhausted": 1, "sources_indexed": 2}, ("budget_exhausted", False)),
        ({"sources_removed": 1}, ("indexed", False)),
        ({}, ("idle", False)),
    ],
)
def test_the_pass_outcome(counts: dict[str, int], expected: tuple[str, bool]) -> None:
    assert outcome_of(counts) == expected
    assert expected[0] in OUTCOMES


class _NoSession:
    @contextmanager
    def __call__(self) -> Iterator[Any]:
        raise AssertionError("no session")
        yield


def test_the_generic_sweep_never_indexes_an_own_step_kind() -> None:
    assert KIND in INDEXED_KINDS and KIND in OWN_STEP_KINDS
    generic = IndexSweep(
        session=_NoSession(),  # type: ignore[arg-type]
        model=None,  # type: ignore[arg-type]
        model_name="m:test",
        clock=lambda: datetime(2026, 12, 11, tzinfo=UTC),
    )
    assert KIND not in generic._kinds
    with pytest.raises(ValueError, match="indexed"):
        IndexSweep(
            session=_NoSession(),  # type: ignore[arg-type]
            model=None,  # type: ignore[arg-type]
            model_name="m:test",
            clock=lambda: datetime(2026, 12, 11, tzinfo=UTC),
            kinds=(SemanticSourceKind.FILE, "not_a_kind"),  # type: ignore[arg-type]
        )


def test_budgets_are_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        IndexBudget(max_chars=0)
    with pytest.raises(ValueError, match="positive"):
        SemanticIndexSettings(max_passages=0)
    budget = SemanticIndexSettings(max_passages=7, max_chars=9_000, max_seconds=30).budget()
    assert (budget.max_items, budget.max_chars, budget.max_seconds) == (7, 9_000, 30.0)


# --- the cycle step, the switch and the CLI ---------------------------------------------------


class _Index:
    def __init__(self, outcome: SemanticPassReport | Exception) -> None:
        self.outcome = outcome
        self.principals: list[str] = []

    def run(self, principal_id: str) -> SemanticPassReport:
        self.principals.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


_REPORT: Final = SemanticPassReport(
    outcome="model_unavailable",
    model="m:test",
    index_version="pdi_passage_v1",
    counts={"skipped_unavailable": 1},
    projects=2,
)


def test_the_step_has_its_own_lock_and_interval() -> None:
    step = worker.pdi_semantic_step(_Index(_REPORT), PRINCIPAL, 1200)  # type: ignore[arg-type]
    assert step.name == "pdi_semantic"
    assert step.lock_key == PDI_SEMANTIC_LOCK_KEY
    assert PDI_SEMANTIC_LOCK_KEY not in {
        PDI_ADMISSION_LOCK_KEY,
        PDI_CONTENT_WRITER_LOCK_KEY,
        VECTOR_INDEX_LOCK_KEY,
    }
    assert step.interval_seconds == 1200


def test_a_pass_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    service = _Index(_REPORT)
    step = worker.pdi_semantic_step(service, PRINCIPAL, 900)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert service.principals == [PRINCIPAL]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert lines == [
        {
            "event": "pdi_semantic.run",
            "outcome": "model_unavailable",
            "model": "m:test",
            "index_version": "pdi_passage_v1",
            "projects": 2,
            "counts": {"skipped_unavailable": 1},
        }
    ]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.pdi_semantic_step(
        _Index(RuntimeError("a private passage")),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {
            "event": "pdi_semantic.run",
            "counts": {"run_failed": 1},
            "stage": "step",
            "error": "RuntimeError",
            "cause": "internal",
            "recorded": False,
        }
    ]


def test_the_switch_defaults_off_and_needs_the_local_model() -> None:
    fields = Settings.model_fields
    assert fields["pdi_semantic_enabled"].default is False
    assert fields["pdi_semantic_seconds"].default == 900
    assert fields["pdi_semantic_max_passages"].default == 2000
    assert fields["pdi_semantic_max_chars"].default == 2_000_000
    assert fields["pdi_semantic_max_seconds"].default == 120
    assert semantic_settings(Settings(database_url=DATABASE)).enabled is False
    with pytest.raises((SettingsError, ValidationError), match="LOCAL_MODEL_ENABLED"):
        Settings(database_url=DATABASE, pdi_semantic_enabled=True)
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_semantic_seconds=59)
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_semantic_max_passages=0)


def test_a_write_refuses_a_mismatched_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", DATABASE)
    assert main(["run-once", "--expected-database", "not_my_pa"]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "target_mismatch"}
    assert main(["enable", "--project-id", "prj_x0000001", "--expected-database", "nope"]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "target_mismatch"}
