"""`8e4b2d7c1f35` adds the WP-PDI-11 classification tables, additively (PDI-PLAT-22).

Drives the revision directly on an empty catalog: it adds exactly its three
tables and touches no legacy ENRICHMENT table; a downgrade refuses while a job
exists and otherwise removes exactly those tables; the frozen CHECKs refuse what
the store never writes (above all: content classification without content, a
value without evidence, a model value without its prompt and model). Synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "8e4b2d7c1f35"
PARENT: Final = "5d3a9c7e1b42"
PRINCIPAL: Final = "prn_pdiclassmig0001"
PROJECT: Final = "prj_pdiclassmig0001"
SHA: Final = "b" * 64
TABLES: Final = frozenset(
    {
        "project_document_classification_jobs",
        "project_document_classification_attempts",
        "project_document_classification_values",
    }
)
_KEY: Final = "(:p, :j, :s, 'pdf', 'pdi-pdf-v1', 'pdi-native', 'pdi-classify-v1'"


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
                "registered_at, updated_at) VALUES (:p, :j, 'T000001', 'TST', 'mcp', "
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
    "INSERT INTO knowledge.project_document_classification_jobs (principal_id, project_id, "
    "sha256, extractor_id, extractor_version, classifier_id, classifier_version, status, "
    "lease_until, attempts, failures, input_marker, content_basis, classification_status, "
    "scanned_passages, scanned_chars, model_state, model_attempts, model_failures, "
    "model_outages, model_input, model_dropped, created_at, updated_at, classified_at) "
    "VALUES {key}, {status}, {lease}, 0, 0, {marker}, {basis}, {state}, 0, 0, {model}, 0, "
    "0, 0, '[]', '{{}}', now(), now(), {classified})"
)


def _job(
    *,
    status: str = "'eligible'",
    basis: str = "NULL",
    state: str = "NULL",
    model: str = "NULL",
    classified: str = "NULL",
    lease: str = "NULL",
    marker: str = "'content:1'",
) -> str:
    return _JOB.format(
        key=_KEY,
        status=status,
        lease=lease,
        marker=marker,
        basis=basis,
        state=state,
        model=model,
        classified=classified,
    )


_CLASSIFIED: Final = _job(
    status="'classified'",
    basis="'content'",
    state="'content_classified'",
    model="'not_requested'",
    classified="now()",
)


_VALUE: Final = (
    "INSERT INTO knowledge.project_document_classification_values (principal_id, "
    "project_id, sha256, extractor_id, extractor_version, classifier_id, "
    "classifier_version, ordinal, field, value, method, rule_id, rule_version, "
    "prompt_version, model_name, confidence, label, uncertainty, evidence) VALUES "
    "{key}, 1, {field}, 'RFI', {method}, {rule}, {rule_version}, {prompt}, {model}, "
    "{confidence}, 'advisory', 'rule_match', {evidence})"
)


def _value(
    *,
    field: str = "'doc_type'",
    method: str = "'lexical_rule'",
    rule: str = "'doctype.rfi'",
    rule_version: str = "'v1'",
    prompt: str = "NULL",
    model: str = "NULL",
    evidence: str = """'[{"passage": 1, "locator": "page 1"}]'""",
    confidence: str = "0.9",
) -> str:
    return _VALUE.format(
        key=_KEY,
        field=field,
        method=method,
        rule=rule,
        rule_version=rule_version,
        prompt=prompt,
        model=model,
        confidence=confidence,
        evidence=evidence,
    )


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


def test_a_downgrade_refuses_while_a_job_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _execute(empty_engine, _job())
    with pytest.raises(DBAPIError, match="refusing to downgrade 8e4b2d7c1f35"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


def test_a_valid_job_and_value_are_accepted(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _execute(empty_engine, _CLASSIFIED)
    _execute(empty_engine, _value())
    with empty_engine.connect() as connection:
        count = connection.execute(
            text("SELECT count(*) FROM knowledge.project_document_classification_values")
        ).scalar()
    assert count == 1


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_job(status="'done'"), "a_pdi_classification_job_status_is_known"),
        (_job(status="'queued'"), "a_leased_pdi_classification_job_has_a_lease"),
        (_job(marker="'staged:1'"), "a_pdi_classification_input_is_marked"),
        (_job(status="'classified'"), "a_classified_pdi_document_has_a_state"),
        (
            _job(
                status="'classified'",
                basis="'no_content'",
                state="'content_classified'",
                model="'not_applicable'",
                classified="now()",
            ),
            "only_content_is_pdi_content_classified",
        ),
        (
            _job(
                status="'classified'",
                basis="'unsupported'",
                state="'path_fallback'",
                model="'not_applicable'",
                classified="now()",
            ),
            "an_unsupported_pdi_document_is_unsupported",
        ),
        (
            _job(
                status="'classified'",
                basis="'no_content'",
                state="'path_fallback'",
                model="'pending'",
                classified="now()",
            ),
            "the_pdi_model_reads_only_content",
        ),
        (_value(evidence="'[]'"), "a_pdi_classification_value_has_evidence"),
        (_value(method="'guess'"), "a_pdi_classification_method_is_known"),
        (_value(field="'approval'"), "a_pdi_classification_field_is_known"),
        (
            _value(method="'local_model'", rule="NULL", rule_version="NULL"),
            "a_pdi_classification_value_has_provenance",
        ),
        (_value(rule="NULL"), "a_pdi_classification_value_has_provenance"),
        (_value(field="'summary'"), "a_pdi_summary_is_the_model_s"),
        (_value(confidence="1.5"), "a_pdi_classification_value_is_bounded"),
    ],
    ids=[
        "unknown_status",
        "queued_without_lease",
        "bad_marker",
        "classified_without_state",
        "content_classified_without_content",
        "unsupported_not_unsupported",
        "model_on_no_content",
        "value_without_evidence",
        "unknown_method",
        "unknown_field",
        "model_value_without_prompt",
        "rule_value_without_rule",
        "summary_not_from_model",
        "confidence_over_one",
    ],
)
def test_the_frozen_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    if "classification_values" in statement:
        _execute(empty_engine, _CLASSIFIED)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement)


def test_a_classification_needs_its_extraction_job(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    with pytest.raises(DBAPIError, match="a_pdi_classification_job_classifies_an_extraction_job"):
        _execute(empty_engine, _job().replace(":s,", "'" + "c" * 64 + "',", 1))
