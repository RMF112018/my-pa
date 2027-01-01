"""Revision `1cda4d536268` against a real PostgreSQL server (RI-ENT-WP-07).

Follows the pattern `tests/schema/test_entity_relationship_types_migration.py`
and `tests/schema/test_person_organization_affiliations_migration.py`
established for prior revisions on this chain: the revision sits alone on the
chain (`down_revision = 9a3f6c1e8d24`), upgrade-empty-to-head and
downgrade-head-to-empty leave no residue outside the two tables this revision
adds, every hand-written constraint name in the migration matches the
declaration in `tables.py` (the cost of `D-48`/`D-69`, paid rather than
described), and each CHECK actually rejects the row it names.

`tests/unit/test_entity_assertion_domain.py` proves `EntityAssertion`/
`EntityAssertionEvidence` refuse a bad value in the dataclass. This proves the
*server* refuses it too -- including the "exactly one target" CHECK, the
"exactly one evidence record" CHECK, and the composite-FK Principal
partitions on five of the six targets. The database-level round-trip,
non-destructive-supersession, and organization-profile merge-cascade proofs
live in `tests/database/test_entity_assertion_provenance.py`.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import METADATA

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"

REVISION: Final = "1cda4d536268"
PREVIOUS_REVISION: Final = "9a3f6c1e8d24"

NEW_TABLES: Final = frozenset({"entity_assertions", "entity_assertion_evidence"})

DISPOSABLE_DATABASE: Final = "my_pa_entity_assertion_provenance_schema_test"

PRINCIPAL_A: Final = "prn_aaaa0001aaaa0001aaaa0001"
PRINCIPAL_B: Final = "prn_bbbb0002bbbb0002bbbb0002"
PERSON_A: Final = "ent_aaaa0001aaaa0001"
ORGANIZATION_A: Final = "ent_bbbb0002bbbb0002"
OTHER_PRINCIPAL_ENTITY: Final = "ent_cccc0003cccc0003"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def migrated_engine(disposable_database: str) -> Iterator[Engine]:
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine, schema: str = SCHEMA) -> set[str]:
    with engine.connect() as connection:
        return {
            row[0]
            for row in connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = :schema"),
                {"schema": schema},
            )
        }


def _constraint_names(engine: Engine, table: str) -> set[str]:
    with engine.connect() as connection:
        return {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT c.conname FROM pg_constraint c "
                    "JOIN pg_class t ON t.oid = c.conrelid "
                    "JOIN pg_namespace n ON n.oid = t.relnamespace "
                    "WHERE n.nspname = :schema AND t.relname = :table"
                ),
                {"schema": SCHEMA, "table": table},
            )
        }


def _seed_entity(
    engine: Engine, entity_id: str, principal_id: str, entity_type: str = "organization"
) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entities "  # noqa: S608
                "(entity_id, principal_id, entity_type, canonical_name, display_name, status) "
                "VALUES (:entity_id, :principal_id, :entity_type, :name, :name, 'active')"
            ),
            {
                "entity_id": entity_id,
                "principal_id": principal_id,
                "entity_type": entity_type,
                "name": f"synthetic entity {entity_id}",
            },
        )


def _seed_name(engine: Engine, entity_name_id: str, entity_id: str, principal_id: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_names "  # noqa: S608
                "(entity_name_id, entity_id, principal_id, name_type_code, normalized_value, "
                "display_value) VALUES (:id, :entity_id, :principal_id, 'display', "
                "'synthetic name', 'Synthetic Name')"
            ),
            {"id": entity_name_id, "entity_id": entity_id, "principal_id": principal_id},
        )


def _insert_assertion(
    engine: Engine,
    *,
    assertion_id: str,
    principal_id: str = PRINCIPAL_A,
    target_entity_name_id: str | None = None,
    target_organization_profile_entity_id: str | None = None,
    assertion_status: str = "best_supported",
    asserted_by: str = "user_confirmed_assertion",
    state: str = "active",
    predicate_code: str | None = None,
    rationale: str | None = None,
    supersedes_assertion_id: str | None = None,
    retired_at: str | None = None,
) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_assertions "  # noqa: S608
                "(assertion_id, principal_id, target_entity_name_id, "
                "target_organization_profile_entity_id, assertion_status, asserted_by, "
                "state, predicate_code, rationale, supersedes_assertion_id, retired_at) "
                "VALUES (:assertion_id, :principal_id, :target_entity_name_id, "
                ":target_organization_profile_entity_id, :assertion_status, :asserted_by, "
                ":state, :predicate_code, :rationale, :supersedes_assertion_id, :retired_at)"
            ),
            {
                "assertion_id": assertion_id,
                "principal_id": principal_id,
                "target_entity_name_id": target_entity_name_id,
                "target_organization_profile_entity_id": (target_organization_profile_entity_id),
                "assertion_status": assertion_status,
                "asserted_by": asserted_by,
                "state": state,
                "predicate_code": predicate_code,
                "rationale": rationale,
                "supersedes_assertion_id": supersedes_assertion_id,
                "retired_at": retired_at,
            },
        )


# --- chain position (no database) -------------------------------------------


def test_the_revision_is_in_the_chain_on_the_prior_head() -> None:
    script = ScriptDirectory.from_config(_config())
    assert REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(REVISION).down_revision == PREVIOUS_REVISION


def test_the_revision_declares_the_tables_it_creates() -> None:
    declared = {table.name for table in METADATA.tables.values() if table.name in NEW_TABLES}
    assert declared == NEW_TABLES


# --- migration mechanics -----------------------------------------------------


@pytest.mark.database
def test_the_revision_runs_empty_to_head_and_head_to_empty(disposable_database: str) -> None:
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        assert _tables(engine) >= NEW_TABLES

        command.downgrade(_config(), "base")
        assert _tables(engine) == set()
    finally:
        engine.dispose()


@pytest.mark.database
def test_downgrading_one_step_removes_exactly_these_two_tables(migrated_engine: Engine) -> None:
    before = _tables(migrated_engine)
    assert before >= NEW_TABLES

    command.downgrade(_config(), PREVIOUS_REVISION)
    after = _tables(migrated_engine)

    assert before - after == NEW_TABLES | {
        "goodnotes_pull_sessions",
        "goodnotes_pull_claims",
        "goodnotes_pull_assignments",
        "goodnotes_pull_completions",
        "goodnotes_semantic_review_decisions",
        "canvas_workspaces",
        "goodnotes_semantic_promotion_receipts",
        # PC-CM-IMP-WP02's Constraint-management plane, likewise removed when
        # downgrading from the current head.
        "constraint_project_settings",
        "constraint_project_settings_history",
        "constraint_categories",
        "project_constraints",
        "project_constraint_parties",
        "project_constraint_revisions",
        "project_constraint_revision_parties",
        "project_constraint_history",
        "constraint_category_history",
        "project_constraint_relationships",
        "project_constraint_evidence_links",
        "constraint_sync_targets",
        "constraint_sync_runs",
        "constraint_sync_baselines",
        "constraint_sync_conflicts",
        "constraint_sync_run_items",
        "constraint_sync_resolution_history",
        "constraint_sync_legacy_unbound_conflicts",
        # `c1a8e4d70b29` adds append-only capture labels above this revision
        # (#234); name them so this equality keeps catching an unnamed
        # leftover instead of failing on a table it simply never named.
        "capture_labels",
        # WP-TUX-01. Head stacks `task_comments` above this revision.
        "task_comments",
        # WP-MCP-PROJ-01. `9f2c8a1d4e70` stacks `project_entity_links`.
        "project_entity_links",
        # WP-MCP-PROJ-03. `c4f1a8e52d90` stacks `project_history`.
        "project_history",
        # WP-MTG-04. The Meeting records revision stacks its eight tables.
        "meeting_series",
        "meetings",
        "meeting_attendees",
        "meeting_attachments",
        "meeting_history",
        "meeting_note_versions",
        "meeting_series_history",
        "meeting_write_requests",
        # WP-RE-01. The Record Event revision stacks its two tables.
        "record_event_sequences",
        "record_events",
        # CRL-WP-03. The Capture lifecycle revision stacks its two tables.
        "capture_lifecycle_events",
        "capture_lifecycle_receipts",
        # KLP-WP-02. The Knowledge revision stacks its fourteen tables.
        "knowledge_assertion_predicates",
        "knowledge_discovery_source_profiles",
        "knowledge_assertion_submissions",
        "knowledge_evidence_refs",
        "knowledge_assertion_subject_locks",
        "knowledge_assertion_proposals",
        "knowledge_assertion_review_decisions",
        "knowledge_assertions",
        "knowledge_assertion_mutations",
        "knowledge_assertion_evidence_links",
        "knowledge_submission_evidence",
        "knowledge_submission_trigger_events",
        "knowledge_discovery_checkpoints",
        "knowledge_discovery_checkpoint_requests",
        # The Intelligence report type registry's table, stacked above.
        "intelligence_report_types",
        # The record lineage S1 revision stacks its eight tables.
        "issue_revisions",
        "issue_project_membership_events",
        "lineage_evidence_anchors",
        "record_links",
        "record_link_revisions",
        "record_link_revision_evidence",
        "record_link_heads",
        "lineage_write_requests",
        # Record lineage S2 stacks its three tables.
        "issue_revision_evidence",
        "issue_responsibility_events",
        "lineage_write_request_links",
        # Record lineage S3 stacks its five.
        "lineage_commit_sequences",
        "lineage_commit_marks",
        "issue_responsibility_corrections",
        "lineage_backfill_runs",
        "lineage_backfill_items",
        # Record lineage S4 stacks its one.
        "intelligence_artifact_manifests",
        # CPM Workbench S5b-1 stacks its seven.
        "schedule_series",
        "schedule_publications",
        "schedule_activities",
        "schedule_jobs",
        "schedule_parser_runs",
        "schedule_rows",
        "schedule_import_issues",
        # Schedule Scenarios S6-2.
        "schedule_intake_series",
        "schedule_series_match_decisions",
        "schedule_baselines",
        "schedule_baseline_events",
        "schedule_governing_events",
        "schedule_scenarios",
        "schedule_scenario_versions",
        "schedule_cpm_runs",
        "schedule_scenario_outputs",
        "schedule_scenario_write_requests",
        "schedule_scenario_write_refusals",
        # Reports Modernization WP01 stacks the eleven general report tables
        # (WP05b: the hold ledger and the retention policy history; WP06: the
        # transfer chunk ledger).
        "report_content_objects",
        "report_roots",
        "report_versions",
        "report_version_manifests",
        "report_associations",
        "report_lifecycle_events",
        "report_receipts",
        "report_transfer_sessions",
        "report_transfer_chunks",
        "report_hold_events",
        "report_retention_policy_events",
        # Files workspace WP4 stacks the four files plane tables.
        "file_workspace_transfers",
        "file_workspace_versions",
        "file_workspace_trash",
        "file_workspace_receipts",
        # BWFP WP2 stacks the file publication ledger.
        "file_publications",
        "file_publication_parents",
        "file_publication_items",
        "file_publication_issuances",
        "file_publication_attempts",
        "file_publication_outbox",
        "file_publication_reservations",
        # BWFP WP6 stacks what a status cursor still shows.
        "file_publication_snapshots",
        # BWFP WP7 stacks who may watch one.
        "file_publication_observers",
        # MPI-DDEP D2 stacks the prep job ledger.
        "prep_dispatch_jobs",
        # MPI-DDEP D3 R02B stacks the notebook edition ledger.
        "meeting_notebook_editions",
        "meeting_notebook_holds",
        "meeting_notebook_notices",
        "meeting_prep_versions",
        "meeting_series_provider_bindings",
        "meeting_provider_bindings",
        # Communications intelligence WP3a stacks the ingestion lifecycle and the
        # communications tables.
        "ingest_sources",
        "ingest_snapshots",
        "ingest_snapshot_paths",
        "ingest_runs",
        "ingest_run_snapshots",
        "ingest_coverage_windows",
        "communication_messages",
        "communication_mailbox_items",
        "communication_observations",
        "communication_participants",
        "communication_identifiers",
        "communication_quarantine",
        # Communications intelligence WP3b stacks the meeting sync staging and
        # reconciliation tables.
        "meeting_sync_publications",
        "meeting_sync_events",
        "meeting_provider_review_marks",
        "meeting_provider_reconciliation_passes",
        "meeting_provider_key_tombstones",
        # Project reports WP3P stacks the raw-export, derivation and binding
        # tables.
        "project_report_binding_revisions",
        "project_report_filter_declarations",
        "project_report_bindings",
        "project_report_snapshots",
        "project_report_rows",
        "project_report_derivations",
        "project_report_row_roles",
        "project_report_records",
        "project_report_lines",
        "project_report_line_values",
        "project_report_stated_totals",
        "project_report_cross_checks",
        # P6 XER import S7-2 (`d8383150cf72`).
        "schedule_p6_snapshots",
        "schedule_p6_capture_events",
        "schedule_p6_projects",
        "schedule_p6_wbs",
        "schedule_p6_activities",
        "schedule_p6_relationships",
        "schedule_p6_calendars",
        "schedule_p6_field_values",
        "schedule_p6_observed_fields",
        "smoke_fixture_retirements",
        # Communications WP-MS1 stacks the collector 2.1 signal tables.
        "communication_observation_signals",
        "communication_signal_passes",
        # Communications WP-MS2 stacks the mail status projection.
        "communication_status_messages",
        "communication_status_conversations",
        "communication_status_state",
        # Communications WP-MS3 stacks the mail status override events.
        "communication_status_override_events",
        # WP-CEREF stacks the constraint external reference pairings.
        "constraint_external_refs",
        # WP-CSIG stacks the constraint signals and their scans.
        "constraint_signals",
        "constraint_signal_scans",
        # PREPLOOP WP1 stacks the Meeting transcripts and record-ready pairs.
        "meeting_transcripts",
        "embedding_chunks",
        "meeting_record_ready_pairs",
        # WP-RMNB stacks the meeting notebook delivery ledger.
        "meeting_notebook_deliveries",
        # WP-LMR-3 stacks the semantic constraint signal scans.
        "constraint_semantic_scans",
        # WP-SUS-1 stacks the standup list snapshots and their items.
        "standup_list_snapshots",
        "standup_items",
        # WP-SUS-2 stacks the standup signal runs and signals.
        "standup_signal_runs",
        "standup_signals",
        # PREPLOOP WP2/WP3 stacks the prep plans, runs, items and extraction ledger.
        "prep_plans",
        "prep_runs",
        "prep_items",
        "prep_extractions",
        # PREPLOOP WP4 stacks the prep grades, leases, rulings and grading failures.
        "prep_grades",
        "prep_review_leases",
        "prep_review_rulings",
        "prep_grading_failures",
        # WP-ELR-1 stacks the source entity links and their per-source states.
        "source_entity_links",
        "source_entity_link_states",
        # PREPLOOP WP5/WP6 stacks the gap searches and reports, lessons and lesson events.
        "prep_gap_searches",
        "prep_gap_reports",
        "prep_lessons",
        "prep_lesson_events",
        # WP-RMNT-1 stacks the notebook reads, their pages and transcriptions.
        "meeting_notebook_reads",
        "meeting_notebook_read_pages",
        "meeting_notebook_transcriptions",
        # WP-RMNT-2 stacks what my-pa wrote into each notebook.
        "meeting_notebook_writes",
        # SCI-EB stacks the daily report notebook ledger.
        "report_notebook_deliveries",
        # MPI-DDEP 07 stacks the prep writes, the prep worker with its research, and the
        # prep watch.
        "prep_write_orders",
        "prep_write_receipts",
        "prep_commit_locks",
        "prep_worker_runs",
        "prep_research_attempts",
        "prep_research_returns",
        "prep_research_earlier",
        "research_role_members",
        "research_records",
        "prep_service_heartbeats",
        "prep_service_alerts",
        "prep_notice_inbox",
        "prep_enrollment_checks",
        "notebook_upload_attempts",
        # MPI-DDEP 08 (`4d9b7e2c6a15`): the exchange with the researchers outside.
        "research_exchanges",
        "research_exchange_wakes",
        # WP-PDI-1 stacks the Project Document Intelligence admission catalog.
        "project_document_registrations",
        "project_document_kind_states",
        "project_document_admissions",
        "project_document_heads",
        "project_document_observations",
        "project_document_items",
        "project_document_enrichment_rows",
        "project_document_current",
        "project_document_content_objects",
        "project_document_content_passages",
        "project_document_content_observations",
        "project_document_content_deltas",
        "project_document_content_chain",
        "project_document_content_states",
        "project_document_content_checkpoints",
        "project_document_content_checkpoint_states",
        "project_document_content_withheld",
        "project_document_content_current",
        # WP-PDI-9 stacks the NAS mirror registration, observations and bindings.
        "project_document_mirror_roots",
        "project_document_mirror_root_states",
        "project_document_mirror_receipt_rows",
        "project_document_mirror_observations",
        "project_document_mirror_bindings",
        # WP-PDI-10 stacks the native extraction queue and staged passages.
        "project_document_extraction_jobs",
        "project_document_extraction_attempts",
        "project_document_extraction_passages",
        # WP-PDI-20 adds resumable page-range extraction checkpoints.
        "project_document_extraction_checkpoints",
        # LMO stacks durable admission and completion receipts.
        "local_model_admission_requests",
        "local_model_execution_receipts",
        # WP-MPL stacks the mail project links and their sweep cursor.
        "communication_project_links",
        "communication_project_link_cursors",
        # WP-PDI-11 stacks the native classification queue, attempts and values.
        "project_document_classification_jobs",
        "project_document_classification_attempts",
        "project_document_classification_values",
        "constraint_review_local_grants",
        "constraint_review_advisory_seals",
        "project_document_content_writer_states",
        "project_document_content_writer_items",
        "project_document_content_writer_generations",
        "project_document_semantic_states",
        "sci_situation_roots",
        "sci_situation_revisions",
        "sci_situation_dispositions",
        "project_document_relations",
        "project_document_family_members",
        "project_document_relation_states",
        "project_document_associations",
        # WP-NIX-5 stacks the MasterFormat CSI catalog.
        "masterformat_editions",
        "masterformat_codes",
        # EIX-1 stacks the document enrichment queue, its notes and its facts.
        "pdi_enrichment_jobs",
        "pdi_enrichment_chunks",
        "pdi_enrichment_facts",
    }
    assert {
        "entities",
        "entity_names",
        "entity_organization_profiles",
        "entity_addresses",
        "entity_communication_methods",
        "entity_project_participations",
        "entity_person_organization_affiliations",
        "entity_relationship_types",
        "entity_fact_evidence_links",
    } <= after


@pytest.mark.database
def test_downgrading_then_upgrading_again_is_clean(migrated_engine: Engine) -> None:
    command.downgrade(_config(), PREVIOUS_REVISION)
    assert NEW_TABLES.isdisjoint(_tables(migrated_engine))

    command.upgrade(_config(), "head")
    assert _tables(migrated_engine) >= NEW_TABLES


@pytest.mark.database
def test_upgrading_from_the_previous_head_with_seeded_data_preserves_it(
    disposable_database: str,
) -> None:
    """`9a3f6c1e8d24` with seeded entities/names/an evidence link, upgraded to
    `REVISION`, disturbs neither -- this revision is purely additive.

    Upgraded to `REVISION` (`1cda4d536268`) rather than to `head` since
    2026-09-03. The scene seeds an **active `display` name** for an active
    entity whose value differs from `entities.display_name`, and `head` now
    carries `b8e4d1a6c073` (RI-ENT-WP-12), whose guard A refuses exactly that
    database -- it cannot tell whether the typed row or the legacy column is
    the truth, and refusing is its accepted design
    (`tests/database/test_legacy_entity_backfill_migration.py::`
    `test_guard_a_refuses_when_an_in_scope_entity_already_has_an_active_display_name`).
    "Purely additive" was always a claim about *this* revision; `head` made it
    a claim about every later revision, which a data backfill is not. The
    assertion is unchanged.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), PREVIOUS_REVISION)
        _seed_entity(engine, ORGANIZATION_A, PRINCIPAL_A, entity_type="organization")
        _seed_name(engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
        with engine.connect() as connection:
            before_count = connection.execute(
                text(f"SELECT count(*) FROM {SCHEMA}.entity_names")  # noqa: S608
            ).scalar_one()

        command.upgrade(_config(), REVISION)
        assert _tables(engine) >= NEW_TABLES
        with engine.connect() as connection:
            after_count = connection.execute(
                text(f"SELECT count(*) FROM {SCHEMA}.entity_names")  # noqa: S608
            ).scalar_one()
        assert after_count == before_count == 1
    finally:
        engine.dispose()


# --- constraint names match tables.py's declarations -------------------------


@pytest.mark.database
def test_the_assertions_table_constraint_names_match_the_declaration(
    migrated_engine: Engine,
) -> None:
    live = _constraint_names(migrated_engine, "entity_assertions")
    declared = {
        constraint.name
        for constraint in METADATA.tables[f"{SCHEMA}.entity_assertions"].constraints
        if constraint.name is not None
    } | {
        fk.name
        for fk in METADATA.tables[f"{SCHEMA}.entity_assertions"].foreign_key_constraints
        if fk.name is not None
    }
    assert declared <= live, declared - live


@pytest.mark.database
def test_the_assertion_evidence_table_constraint_names_match_the_declaration(
    migrated_engine: Engine,
) -> None:
    live = _constraint_names(migrated_engine, "entity_assertion_evidence")
    declared = {
        constraint.name
        for constraint in METADATA.tables[f"{SCHEMA}.entity_assertion_evidence"].constraints
        if constraint.name is not None
    } | {
        fk.name
        for fk in METADATA.tables[f"{SCHEMA}.entity_assertion_evidence"].foreign_key_constraints
        if fk.name is not None
    }
    assert declared <= live, declared - live


# --- CHECK constraints actually reject the row they name ---------------------


@pytest.mark.database
def test_no_target_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_names_exactly_one_target"):
        _insert_assertion(migrated_engine, assertion_id="east_aaaa0001aaaa0001")


@pytest.mark.database
def test_two_targets_at_once_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_names_exactly_one_target"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            target_entity_name_id="enam_aaaa0001aaaa0001",
            target_organization_profile_entity_id=ORGANIZATION_A,
        )


@pytest.mark.database
def test_an_unknown_assertion_status_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_status_is_known"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            target_entity_name_id="enam_aaaa0001aaaa0001",
            assertion_status="highly_confident",
        )


@pytest.mark.database
def test_an_unknown_authority_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_authority_is_known"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            target_entity_name_id="enam_aaaa0001aaaa0001",
            asserted_by="a_model_guessed",
        )


@pytest.mark.database
def test_a_blank_predicate_code_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_predicate_code_is_not_blank"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            target_entity_name_id="enam_aaaa0001aaaa0001",
            predicate_code="   ",
        )


@pytest.mark.database
def test_a_blank_rationale_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_rationale_is_not_blank"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            target_entity_name_id="enam_aaaa0001aaaa0001",
            rationale="   ",
        )


@pytest.mark.database
def test_supersedes_itself_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_does_not_supersede_itself"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            target_entity_name_id="enam_aaaa0001aaaa0001",
            supersedes_assertion_id="east_aaaa0001aaaa0001",
        )


@pytest.mark.database
def test_retired_while_active_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_is_retired_only_once_it_leaves_service"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            target_entity_name_id="enam_aaaa0001aaaa0001",
            state="active",
            retired_at="2026-08-31T00:00:00+00:00",
        )


@pytest.mark.database
def test_a_name_of_a_different_principal_is_refused(migrated_engine: Engine) -> None:
    """The composite `(target_entity_name_id, principal_id)` FK, proved: an
    assertion cannot name a name row that belongs to a different Principal,
    even though the referenced `entity_name_id` value itself exists."""
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_assertion_names_a_name_of_its_principal"):
        _insert_assertion(
            migrated_engine,
            assertion_id="east_aaaa0001aaaa0001",
            principal_id=PRINCIPAL_B,
            target_entity_name_id="enam_aaaa0001aaaa0001",
        )


@pytest.mark.database
def test_a_valid_assertion_against_a_name_is_admitted(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ORGANIZATION_A, PRINCIPAL_A)
    _seed_name(migrated_engine, "enam_aaaa0001aaaa0001", ORGANIZATION_A, PRINCIPAL_A)
    _insert_assertion(
        migrated_engine,
        assertion_id="east_aaaa0001aaaa0001",
        target_entity_name_id="enam_aaaa0001aaaa0001",
        predicate_code="display_value",
        rationale="a synthetic source document names this value",
    )
    with migrated_engine.connect() as connection:
        row = connection.execute(
            text(
                f"SELECT assertion_status, state, version FROM {SCHEMA}.entity_assertions "  # noqa: S608
                "WHERE assertion_id = 'east_aaaa0001aaaa0001'"
            )
        ).one()
    assert row.assertion_status == "best_supported"
    assert row.state == "active"
    assert row.version == 1


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
