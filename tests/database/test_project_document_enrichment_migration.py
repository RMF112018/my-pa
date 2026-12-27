"""`c7e4a1d9b263` adds the EIX-1 enrichment tables, additively (PDI 7b).

Drives the revision directly on an empty catalog: it adds exactly its three
tables and touches no other; a downgrade refuses while a job exists and
otherwise removes exactly those tables; the frozen CHECKs refuse what the store
never writes (above all: coverage beyond the document, `complete` without
everything read, an enriched job without its scope line, a fact without
evidence, a summary without its model). Synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "c7e4a1d9b263"
PREVIOUS: Final = "3013c0589d52"
PRINCIPAL: Final = "prn_pdienrichmig0001"
PROJECT: Final = "prj_pdienrichmig0001"
SHA: Final = "e" * 64
TABLES: Final = frozenset({"pdi_enrichment_jobs", "pdi_enrichment_chunks", "pdi_enrichment_facts"})
_KEY: Final = "(:p, :j, :s, 'pdf', 'pdi-pdf-v1', 'pdi-enrich', 'pdi-enrich-v1'"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names(schema=SCHEMA))


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), {"p": PRINCIPAL, "j": PROJECT, "s": SHA})


def _seed(engine: Engine) -> None:
    """A project, a registration and one staged extraction job."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.projects (project_id, principal_id, name, state, "
                "participants, opened_at, created_at, updated_at) VALUES (:j, :p, 'Synthetic', "
                "'active', '[]', now(), now(), now())"
            ),
            {"j": PROJECT, "p": PRINCIPAL},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_registrations (principal_id, "
                "project_id, project_number, folder_code, workspace_id, project_root, "
                "registry_path, registry_revision, registry_sha256, registry_version, "
                "registered_at, updated_at) VALUES (:p, :j, 'T000002', 'TSE', 'mcp', "
                "'Synthetic/Root', 'Synthetic/Root/registry.json', '1.0.0', :sha, :version, "
                "now(), now())"
            ),
            {"p": PRINCIPAL, "j": PROJECT, "sha": "0" * 64, "version": "fv1_" + "0" * 64},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_extraction_jobs (principal_id, "
                "project_id, sha256, extractor_id, extractor_version, size, status, attempts, "
                "failures, coverage, pages, ocr_pages, passages, chars, truncated, gaps, "
                "created_at, updated_at, staged_at, staged_attempt) VALUES (:p, :j, :s, 'pdf', "
                "'pdi-pdf-v1', 10, 'staged', 1, 0, 'complete_for_profile', 1, 0, 1, 10, false, "
                "'[]', now(), now(), now(), 1)"
            ),
            {"p": PRINCIPAL, "j": PROJECT, "s": SHA},
        )


_JOB: Final = (
    "INSERT INTO knowledge.pdi_enrichment_jobs (principal_id, project_id, sha256, "
    "extractor_id, extractor_version, enricher_id, enricher_version, status, lease_until, "
    "attempts, failures, input_marker, model_state, model_calls, model_failures, "
    "model_outages, model_ms, tier, chars_total, chars_read, passages_total, passages_read, "
    "chunks_total, chunks_done, chunks_failed, sections_total, sections_read, complete, "
    "next_chunk, summary_text, summary_scope, summary_evidence, topics, dropped, "
    "prompt_version, model_name, created_at, updated_at, content_at, enriched_at) VALUES "
    "{key}, {status}, {lease}, 0, 0, {marker}, {model}, 0, 0, 0, 0, {tier}, 100, "
    "{chars_read}, 4, 4, 2, {chunks_done}, {chunks_failed}, 1, 1, {complete}, 0, {summary}, "
    "{scope}, '[]', {topics}, '{{}}', {prompt}, {name}, now(), now(), now(), {enriched})"
)


def _job(
    *,
    status: str = "'queued'",
    lease: str = "NULL",
    marker: str = "'content:1'",
    model: str = "'pending'",
    tier: str = "NULL",
    chars_read: str = "0",
    chunks_done: str = "0",
    chunks_failed: str = "0",
    complete: str = "false",
    summary: str = "NULL",
    scope: str = "NULL",
    topics: str = "'[]'",
    prompt: str = "NULL",
    name: str = "NULL",
    enriched: str = "NULL",
) -> str:
    return _JOB.format(
        key=_KEY,
        status=status,
        lease=lease,
        marker=marker,
        model=model,
        tier=tier,
        chars_read=chars_read,
        chunks_done=chunks_done,
        chunks_failed=chunks_failed,
        complete=complete,
        summary=summary,
        scope=scope,
        topics=topics,
        prompt=prompt,
        name=name,
        enriched=enriched,
    )


_ENRICHED: Final = _job(
    status="'enriched'",
    model="'done'",
    tier="'hierarchical'",
    chars_read="100",
    chunks_done="2",
    complete="true",
    summary="'A synthetic summary.'",
    scope="'Based on 100% of 4 passages'",
    prompt="'pdi-enrich-prompt-v1'",
    name="'synthetic-judge:1b'",
    enriched="now()",
)
_FACT: Final = (
    "INSERT INTO knowledge.pdi_enrichment_facts (principal_id, project_id, sha256, "
    "extractor_id, extractor_version, enricher_id, enricher_version, fact_id, ordinal, kind, "
    "subject, value, modality, polarity, evidence, method, model_name, prompt_version) "
    "VALUES {key}, {fact_id}, 1, {kind}, 'Contract sum', '$1', 'stated', 'affirmed', "
    "{evidence}, {method}, 'synthetic-judge:1b', 'pdi-enrich-prompt-v1')"
)


def _fact(
    *,
    fact_id: str = "'" + "f" * 32 + "'",
    kind: str = "'amount'",
    evidence: str = """'[{"passage": 1, "locator": "page 1", "quote": "$1"}]'""",
    method: str = "'local_model'",
) -> str:
    return _FACT.format(key=_KEY, fact_id=fact_id, kind=kind, evidence=evidence, method=method)


_CHUNK: Final = (
    "INSERT INTO knowledge.pdi_enrichment_chunks (principal_id, project_id, sha256, "
    "extractor_id, extractor_version, enricher_id, enricher_version, level, chunk_index, "
    "first_ordinal, last_ordinal, chars, covers, notes_text, notes_evidence, facts, "
    "prompt_version, model_name, done_at, read, failures) VALUES {key}, {level}, 0, 1, 2, "
    "10, '[]', {notes}, '[]', {facts}, 'pdi-enrich-prompt-v1', 'synthetic-judge:1b', now(), "
    "{read}, {failures})"
)


def _chunk(
    *,
    level: int = 1,
    facts: str = "'[]'",
    notes: str = "'Notes.'",
    read: str = "true",
    failures: str = "0",
) -> str:
    return _CHUNK.format(
        key=_KEY, level=level, facts=facts, notes=notes, read=read, failures=failures
    )


def test_the_revision_is_on_its_parent() -> None:
    script = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert script is not None and script.down_revision == PREVIOUS


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PREVIOUS)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    command.downgrade(_config(), PREVIOUS)
    assert _tables(empty_engine) == before
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES


def test_a_downgrade_refuses_while_a_job_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _execute(empty_engine, _job())
    with pytest.raises(DBAPIError, match="refusing to downgrade c7e4a1d9b263"):
        command.downgrade(_config(), PREVIOUS)
    assert _tables(empty_engine) >= TABLES


def test_a_valid_job_chunk_and_fact_are_accepted(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _execute(empty_engine, _ENRICHED)
    _execute(empty_engine, _chunk())
    _execute(empty_engine, _fact())
    # A part whose notes call failed keeps nothing but its count.
    failed = _chunk(notes="NULL", read="false", failures="3").replace(", 0, 1, 2,", ", 1, 3, 4,")
    _execute(empty_engine, failed)
    with empty_engine.connect() as connection:
        counts = [
            connection.execute(text(f"SELECT count(*) FROM knowledge.{table}")).scalar()  # noqa: S608
            for table in sorted(TABLES)
        ]
    assert counts == [2, 1, 1]
    # A complete document may be leased again (a re-run keeps its coverage until it ends).
    _execute(
        empty_engine,
        "UPDATE knowledge.pdi_enrichment_jobs SET status = 'claimed', claimed_from = "
        "'enriched', lease_until = now() + interval '1 hour'",
    )


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_job(status="'done'"), "a_pdi_enrichment_status_is_known"),
        (_job(status="'claimed'"), "a_leased_pdi_enrichment_job_has_a_lease"),
        (_job(marker="'staged:1'"), "a_pdi_enrichment_input_is_marked"),
        (_job(model="'sleeping'"), "a_pdi_enrichment_model_state_is_known"),
        (_job(model="NULL"), "only_an_empty_pdi_enrichment_has_no_model_state"),
        (_job(status="'empty'"), "only_an_empty_pdi_enrichment_has_no_model_state"),
        (_job(chars_read="101"), "a_pdi_enrichment_reads_within_the_document"),
        (_job(chunks_done="3"), "a_pdi_enrichment_reads_within_the_document"),
        (
            _job(chunks_done="2", chunks_failed="1"),
            "a_pdi_enrichment_reads_within_the_document",
        ),
        (_job(chunks_failed="-1"), "a_pdi_enrichment_reads_within_the_document"),
        (_job(complete="true"), "a_complete_pdi_enrichment_read_everything"),
        (_job(status="'enriched'", model="'done'"), "an_enriched_pdi_document_states_its_scope"),
        (_job(topics="'{}'"), "a_pdi_enrichment_summary_is_bounded"),
        (_job(summary="'A summary.'"), "a_pdi_enrichment_summary_names_its_model"),
        (_fact(evidence="'[]'"), "a_pdi_enrichment_fact_has_evidence"),
        (_fact(kind="'price'"), "a_pdi_enrichment_fact_kind_is_known"),
        (_fact(method="'lexical_rule'"), "a_pdi_enrichment_fact_is_the_model_s"),
        (_fact(fact_id="'short'"), "a_pdi_enrichment_fact_is_identified"),
        (
            _chunk(level=2, facts="""'[{"kind": "amount"}]'"""),
            "only_a_pdi_chunk_note_keeps_facts",
        ),
        (_chunk(read="false", failures="1"), "a_failed_pdi_part_kept_nothing"),
        (_chunk(notes="NULL", read="false"), "a_failed_pdi_part_kept_nothing"),
        (
            _chunk(notes="NULL", read="false", failures="1", facts="""'[{"kind": "x"}]'"""),
            "a_failed_pdi_part_kept_nothing",
        ),
        (_chunk(level=2, notes="NULL", read="false", failures="1"), "a_failed_pdi_part"),
        (_chunk(failures="-1"), "a_failed_pdi_part_kept_nothing"),
    ],
    ids=[
        "unknown_status",
        "claimed_without_lease",
        "bad_marker",
        "unknown_model_state",
        "queued_without_model_state",
        "empty_with_model_state",
        "chars_beyond_document",
        "chunks_beyond_document",
        "failed_and_read_beyond_document",
        "negative_failed_parts",
        "complete_without_reading",
        "enriched_without_scope",
        "topics_not_a_list",
        "summary_without_model",
        "fact_without_evidence",
        "unknown_fact_kind",
        "fact_not_the_model_s",
        "fact_id_not_a_digest",
        "digest_with_facts",
        "failed_part_with_notes",
        "failed_part_without_a_failure",
        "failed_part_with_facts",
        "failed_digest",
        "negative_part_failures",
    ],
)
def test_the_frozen_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    if "pdi_enrichment_jobs" not in statement.split("(")[0]:
        _execute(empty_engine, _ENRICHED)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement)


def test_an_enrichment_needs_its_extraction_job(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    with pytest.raises(DBAPIError, match="a_pdi_enrichment_job_enriches_an_extraction_job"):
        _execute(empty_engine, _job().replace(":s,", "'" + "c" * 64 + "',", 1))
