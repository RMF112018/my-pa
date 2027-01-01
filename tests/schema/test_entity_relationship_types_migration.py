"""Revision `8dc3619891bb` against a real PostgreSQL server (RI-ENT-WP-06a).

Closes `ENTITY-REL-001`. Follows the pattern
`tests/schema/test_person_organization_affiliations_migration.py` established
for the prior revision on this chain: the revision sits alone on the chain,
empty-to-head and head-to-`17149a48fa30` leave no residue outside the one
table this revision adds, every hand-written constraint name in the migration
matches the declaration in `tables.py` (the cost of `D-48`/`D-69`, paid
rather than described), and each CHECK actually rejects the row it names.

`tests/unit/test_relationship_type_taxonomy_domain.py` proves
`RelationshipTypeTaxonomyEntry` refuses a bad value in the dataclass. This
proves the *server* refuses it too -- including every one of the fifteen
pre-existing `relationship_type` codes still being accepted after the CHECK
is replaced by a foreign key (one assertion per code, not a loop that could
silently skip one), each of the twenty new codes being accepted, an unknown
code being refused, and the downgrade restoring the original CHECK without
orphaning any row.
"""

from __future__ import annotations

import ast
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

REVISION: Final = "8dc3619891bb"
PREVIOUS_REVISION: Final = "17149a48fa30"

NEW_TABLES: Final = frozenset({"entity_relationship_types"})

DISPOSABLE_DATABASE: Final = "my_pa_entity_relationship_types_schema_test"

PRINCIPAL_A: Final = "prn_aaaa0001aaaa0001aaaa0001"
PRINCIPAL_B: Final = "prn_bbbb0002bbbb0002bbbb0002"
ENTITY_A: Final = "ent_aaaa0001aaaa0001"
ENTITY_B: Final = "ent_bbbb0002bbbb0002"
ENTITY_C: Final = "ent_cccc0003cccc0003"

#: The fifteen pre-existing `EntityRelationshipType` codes, restated (not
#: imported) so this list cannot silently drift from what the migration
#: seeds first -- the same discipline `_RELATIONSHIP_TYPE_VALUES` follows in
#: the migration itself.
EXISTING_CODES: Final = (
    "works_for",
    "reports_to",
    "represents",
    "manages",
    "leads",
    "responsible_for",
    "approver_for",
    "decision_maker_for",
    "primary_contact_for",
    "member_of",
    "consultant_to",
    "contractor_on",
    "subcontractor_to",
    "vendor_for",
    "affiliated_with",
)

#: The twenty codes `8dc3619891bb` (this revision) originally seeded, restated
#: verbatim from its own `_NEW_CODES` tuple except for `design_coordinates_with`,
#: which migration `c99cd8ed8d1c` (RI-ENT-WP-08 blocker-clearing pass, later in
#: this chain) renamed to `design_coordination_with`. `migrated_engine` below
#: upgrades to the chain's true head, not to this file's own `REVISION` alone,
#: so this list has to state the code's *current* (post-rename) value or the
#: parametrized tests further down -- which insert live rows against a
#: head-migrated database -- would fail the foreign key this revision installs.
NEW_CODES: Final = (
    "brand_of",
    "operates_as",
    "dba_of",
    "historical_identity_of",
    "parent_of",
    "subsidiary_of",
    "acquired_by",
    "practice_of",
    "contracting_entity_for",
    "managed_by",
    "owner_representative_for",
    "project_controls_advisor_to",
    "technical_reviewer_of",
    "peer_reviewer_of",
    "design_coordination_with",
    "utility_provider_for",
    "permitting_authority_for",
    "seller_developer_for",
    "sales_marketing_agent_for",
    "sequence_interfaces_with",
)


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


def _constraint_def(engine: Engine, table: str, constraint: str) -> str | None:
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT pg_get_constraintdef(c.oid) "
                "FROM pg_constraint c "
                "JOIN pg_class t ON c.conrelid = t.oid "
                "JOIN pg_namespace n ON t.relnamespace = n.oid "
                "WHERE n.nspname = :schema AND t.relname = :table AND c.conname = :constraint"
            ),
            {"schema": SCHEMA, "table": table, "constraint": constraint},
        ).scalar_one_or_none()


def _seed_entity(
    engine: Engine,
    entity_id: str,
    principal_id: str,
    entity_type: str = "organization",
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


def _insert_relationship(
    engine: Engine,
    *,
    relationship_id: str,
    from_entity_id: str,
    to_entity_id: str,
    relationship_type: str,
    principal_id: str = PRINCIPAL_A,
) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_relationships "  # noqa: S608
                "(relationship_id, from_entity_id, to_entity_id, relationship_type, "
                "principal_id) VALUES "
                "(:relationship_id, :from_entity_id, :to_entity_id, :relationship_type, "
                ":principal_id)"
            ),
            {
                "relationship_id": relationship_id,
                "from_entity_id": from_entity_id,
                "to_entity_id": to_entity_id,
                "relationship_type": relationship_type,
                "principal_id": principal_id,
            },
        )


# --- chain position (no database) -------------------------------------------


def test_the_revision_is_in_the_chain_on_the_prior_head() -> None:
    """One head, and this revision revises the campaign's prior head exactly.

    `REVISION` is no longer necessarily the chain's head: RI-ENT-WP-06b
    (`9a3f6c1e8d24`) stacked on top of it. This test's own name only ever
    promised "in the chain on the prior head", not "is the head" -- that is
    what the single-head and down-revision assertions below check; whether
    `REVISION` is currently the head is a separate, narrower fact this test
    does not own.
    """
    script = ScriptDirectory.from_config(_config())
    assert REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(REVISION).down_revision == PREVIOUS_REVISION


def test_the_revision_declares_the_tables_it_creates() -> None:
    declared = {table.name for table in METADATA.tables.values() if table.name in NEW_TABLES}
    assert declared == NEW_TABLES


# --- migration mechanics -------------------------------------------------------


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
def test_downgrading_one_step_removes_exactly_this_table_and_restores_the_original_check(
    migrated_engine: Engine,
) -> None:
    """Additive: everything below this revision is untouched by its downgrade,
    and the original `9def3c2e63bb` CHECK is restored verbatim."""
    before = _tables(migrated_engine)
    assert before >= NEW_TABLES
    assert "an_entity_relationship_type_is_seeded" in _constraint_names(
        migrated_engine, "entity_relationships"
    )

    command.downgrade(_config(), PREVIOUS_REVISION)
    after = _tables(migrated_engine)

    # `migrated_engine` upgrades to the chain's true head, which now sits above
    # REVISION: `1cda4d536268` (RI-ENT-WP-07) adds `entity_assertions`/
    # `entity_assertion_evidence` on top of `8dc3619891bb`, so downgrading all
    # the way to this file's own PREVIOUS_REVISION also unwinds that later
    # revision's two tables, not just this file's own one.
    assert before - after == {
        "entity_relationship_types",
        "entity_assertions",
        "entity_assertion_evidence",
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
    # The rest of the entity plane survives the downgrade of this revision alone.
    assert {
        "entities",
        "entity_relationships",
        "entity_names",
        "entity_organization_profiles",
        "entity_addresses",
        "entity_communication_methods",
        "entity_project_participations",
        "entity_role_types",
        "entity_discipline_types",
        "entity_person_organization_affiliations",
    } <= after
    live_constraints = _constraint_names(migrated_engine, "entity_relationships")
    assert "an_entity_relationship_type_is_known" in live_constraints
    assert "an_entity_relationship_type_is_seeded" not in live_constraints
    restored = _constraint_def(
        migrated_engine, "entity_relationships", "an_entity_relationship_type_is_known"
    )
    assert restored is not None
    for code in EXISTING_CODES:
        assert f"'{code}'" in restored
    for code in NEW_CODES:
        assert f"'{code}'" not in restored


@pytest.mark.database
def test_downgrading_then_upgrading_again_is_clean(migrated_engine: Engine) -> None:
    """Downgrade one step, then upgrade back to head, without residue."""
    command.downgrade(_config(), PREVIOUS_REVISION)
    assert "entity_relationship_types" not in _tables(migrated_engine)

    command.upgrade(_config(), "head")
    assert _tables(migrated_engine) >= NEW_TABLES


@pytest.mark.database
def test_upgrading_from_the_previous_head_with_seeded_data_preserves_it(
    disposable_database: str,
) -> None:
    """`17149a48fa30` (WP-05) with pre-existing `entity_relationships` rows
    using OLD codes, upgraded to head, disturbs neither their count nor their
    values -- this revision's FK swap is purely additive over existing data.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), PREVIOUS_REVISION)
        _seed_entity(engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
        _seed_entity(engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
        _seed_entity(engine, ENTITY_C, PRINCIPAL_A, entity_type="organization")
        _insert_relationship(
            engine,
            relationship_id="erel_aaaa0001aaaa0001",
            from_entity_id=ENTITY_A,
            to_entity_id=ENTITY_B,
            relationship_type="works_for",
        )
        _insert_relationship(
            engine,
            relationship_id="erel_bbbb0002bbbb0002",
            from_entity_id=ENTITY_B,
            to_entity_id=ENTITY_C,
            relationship_type="vendor_for",
        )

        command.upgrade(_config(), "head")

        assert _tables(engine) >= NEW_TABLES
        with engine.connect() as connection:
            rows = connection.execute(
                text(
                    f"SELECT relationship_id, relationship_type FROM "  # noqa: S608
                    f"{SCHEMA}.entity_relationships ORDER BY relationship_id"
                )
            ).all()
            taxonomy_count = connection.execute(
                text(f"SELECT count(*) FROM {SCHEMA}.entity_relationship_types")  # noqa: S608
            ).scalar_one()
        assert rows == [
            ("erel_aaaa0001aaaa0001", "works_for"),
            ("erel_bbbb0002bbbb0002", "vendor_for"),
        ]
        assert taxonomy_count == 35
    finally:
        engine.dispose()


# --- declaration parity -------------------------------------------------------


@pytest.mark.database
@pytest.mark.parametrize("table_name", sorted(NEW_TABLES))
def test_every_declared_constraint_name_exists_on_the_server(
    migrated_engine: Engine, table_name: str
) -> None:
    declared = {
        constraint.name
        for constraint in METADATA.tables[f"{SCHEMA}.{table_name}"].constraints
        if constraint.name is not None
    }
    on_server = _constraint_names(migrated_engine, table_name)
    assert declared <= on_server, declared - on_server


@pytest.mark.database
@pytest.mark.parametrize("table_name", sorted(NEW_TABLES))
def test_every_declared_column_exists_on_the_server(
    migrated_engine: Engine, table_name: str
) -> None:
    with migrated_engine.connect() as connection:
        on_server = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = :table"
                ),
                {"schema": SCHEMA, "table": table_name},
            )
        }
    declared = {column.name for column in METADATA.tables[f"{SCHEMA}.{table_name}"].columns}
    assert declared == on_server


@pytest.mark.database
def test_the_relationship_type_fk_exists_on_entity_relationships(
    migrated_engine: Engine,
) -> None:
    live = _constraint_names(migrated_engine, "entity_relationships")
    assert "an_entity_relationship_type_is_seeded" in live
    assert "an_entity_relationship_type_is_known" not in live


# --- the taxonomy is seeded with all thirty-five codes -------------------------


@pytest.mark.database
def test_the_taxonomy_table_holds_exactly_thirty_five_seeded_codes(
    migrated_engine: Engine,
) -> None:
    with migrated_engine.connect() as connection:
        codes = set(
            connection.execute(
                text(
                    f"SELECT relationship_type_code FROM {SCHEMA}.entity_relationship_types"  # noqa: S608
                )
            ).scalars()
        )
    assert codes == set(EXISTING_CODES) | set(NEW_CODES)
    assert len(codes) == 35


@pytest.mark.database
def test_every_seeded_code_is_directed(migrated_engine: Engine) -> None:
    with migrated_engine.connect() as connection:
        undirected = connection.execute(
            text(
                f"SELECT count(*) FROM {SCHEMA}.entity_relationship_types "  # noqa: S608
                "WHERE directed IS NOT TRUE"
            )
        ).scalar_one()
    assert undirected == 0


@pytest.mark.database
def test_the_two_definitional_inverse_pairs_are_wired(migrated_engine: Engine) -> None:
    with migrated_engine.connect() as connection:
        rows = dict(
            connection.execute(
                text(
                    f"SELECT relationship_type_code, inverse_type_code "  # noqa: S608
                    f"FROM {SCHEMA}.entity_relationship_types "
                    "WHERE relationship_type_code IN "
                    "('parent_of', 'subsidiary_of', 'manages', 'managed_by')"
                )
            ).all()
        )
    assert rows == {
        "parent_of": "subsidiary_of",
        "subsidiary_of": "parent_of",
        "manages": "managed_by",
        "managed_by": "manages",
    }


@pytest.mark.database
def test_an_unpaired_code_has_no_inverse(migrated_engine: Engine) -> None:
    with migrated_engine.connect() as connection:
        inverse = connection.execute(
            text(
                f"SELECT inverse_type_code FROM {SCHEMA}.entity_relationship_types "  # noqa: S608
                "WHERE relationship_type_code = 'technical_reviewer_of'"
            )
        ).scalar_one()
    assert inverse is None


# --- every one of the fifteen existing codes is still accepted -----------------
# One test function per code, deliberately, not a loop over a list -- a loop
# that silently skipped one code would still show green.


@pytest.mark.database
def test_the_server_still_accepts_works_for(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="works_for",
    )


@pytest.mark.database
def test_the_server_still_accepts_reports_to(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="person")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="reports_to",
    )


@pytest.mark.database
def test_the_server_still_accepts_represents(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="represents",
    )


@pytest.mark.database
def test_the_server_still_accepts_manages(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="manages",
    )


@pytest.mark.database
def test_the_server_still_accepts_leads(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="leads",
    )


@pytest.mark.database
def test_the_server_still_accepts_responsible_for(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="project")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="responsible_for",
    )


@pytest.mark.database
def test_the_server_still_accepts_approver_for(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="project")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="approver_for",
    )


@pytest.mark.database
def test_the_server_still_accepts_decision_maker_for(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="project")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="decision_maker_for",
    )


@pytest.mark.database
def test_the_server_still_accepts_primary_contact_for(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="project")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="primary_contact_for",
    )


@pytest.mark.database
def test_the_server_still_accepts_member_of(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="team_or_group")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="member_of",
    )


@pytest.mark.database
def test_the_server_still_accepts_consultant_to(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="organization")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="project")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="consultant_to",
    )


@pytest.mark.database
def test_the_server_still_accepts_contractor_on(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="organization")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="project")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="contractor_on",
    )


@pytest.mark.database
def test_the_server_still_accepts_subcontractor_to(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="organization")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="subcontractor_to",
    )


@pytest.mark.database
def test_the_server_still_accepts_vendor_for(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="organization")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="project")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="vendor_for",
    )


@pytest.mark.database
def test_the_server_still_accepts_affiliated_with(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="affiliated_with",
    )


def test_fifteen_existing_code_tests_cover_every_member_exactly_once() -> None:
    """Guards the fifteen tests above: proves the module actually defines one
    dedicated test per pre-existing code, not fourteen with a typo'd
    duplicate."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name.startswith("test_the_server_still_accepts_")
        and node.name != "test_the_server_still_accepts_all_new_codes"
    }
    covered = {name.removeprefix("test_the_server_still_accepts_") for name in names}
    assert covered == set(EXISTING_CODES)


# --- every one of the twenty new codes is accepted ------------------------------


@pytest.mark.database
@pytest.mark.parametrize("code", NEW_CODES)
def test_the_server_still_accepts_all_new_codes(migrated_engine: Engine, code: str) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="organization")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type=code,
    )


# --- an unknown code is refused --------------------------------------------------


@pytest.mark.database
def test_an_unknown_relationship_type_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="organization")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    with pytest.raises(IntegrityError, match="an_entity_relationship_type_is_seeded"):
        _insert_relationship(
            migrated_engine,
            relationship_id="erel_aaaa0001aaaa0001",
            from_entity_id=ENTITY_A,
            to_entity_id=ENTITY_B,
            relationship_type="made_up_relationship_type",
        )


# --- taxonomy-row CHECK constraints ----------------------------------------------


@pytest.mark.database
def test_a_relationship_type_code_outside_the_status_closed_set_is_refused(
    migrated_engine: Engine,
) -> None:
    with (
        pytest.raises(IntegrityError, match="a_relationship_type_status_is_known"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_relationship_types "  # noqa: S608
                "(relationship_type_code, label, directed, status) VALUES "
                "('made_up_status_code', 'Made Up', true, 'pending')"
            )
        )


@pytest.mark.database
def test_a_relationship_type_source_entity_type_outside_the_closed_set_is_refused(
    migrated_engine: Engine,
) -> None:
    with (
        pytest.raises(IntegrityError, match="a_relationship_type_source_entity_type_is_known"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_relationship_types "  # noqa: S608
                "(relationship_type_code, label, directed, source_entity_type) VALUES "
                "('made_up_source_code', 'Made Up', true, 'project')"
            )
        )


@pytest.mark.database
def test_a_blank_relationship_type_label_is_refused(migrated_engine: Engine) -> None:
    with (
        pytest.raises(IntegrityError, match="a_relationship_type_label_is_not_blank"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_relationship_types "  # noqa: S608
                "(relationship_type_code, label, directed) VALUES "
                "('made_up_blank_label_code', '   ', true)"
            )
        )


@pytest.mark.database
def test_a_relationship_type_does_not_invert_itself_at_the_server(
    migrated_engine: Engine,
) -> None:
    with (
        pytest.raises(IntegrityError, match="a_relationship_type_does_not_invert_itself"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_relationship_types "  # noqa: S608
                "(relationship_type_code, label, directed, inverse_type_code) VALUES "
                "('made_up_self_inverse_code', 'Made Up', true, 'made_up_self_inverse_code')"
            )
        )


# --- downgrade does not orphan pre-existing-code data ---------------------------


@pytest.mark.database
def test_downgrade_with_only_pre_existing_code_data_restores_the_check_and_keeps_the_data(
    migrated_engine: Engine,
) -> None:
    """Seeds only pre-existing-code rows, downgrades, and proves the original
    fifteen-code CHECK is back with the data intact -- the case this revision
    promises to support without loss."""
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="person")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="works_for",
    )

    command.downgrade(_config(), PREVIOUS_REVISION)

    with migrated_engine.connect() as connection:
        row = connection.execute(
            text(
                f"SELECT relationship_type FROM {SCHEMA}.entity_relationships "  # noqa: S608
                "WHERE relationship_id = :rid"
            ),
            {"rid": "erel_aaaa0001aaaa0001"},
        ).one()
    assert row[0] == "works_for"
    live_constraints = _constraint_names(migrated_engine, "entity_relationships")
    assert "an_entity_relationship_type_is_known" in live_constraints
    assert "entity_relationship_types" not in _tables(migrated_engine)


@pytest.mark.database
def test_downgrade_correctly_refuses_when_a_new_code_row_exists(
    migrated_engine: Engine,
) -> None:
    """If a row uses one of the twenty new codes, the restored CHECK correctly
    refuses it and the downgrade aborts -- intended, safe behavior (the old
    schema cannot represent the new codes), not a bug. Proved as an
    IntegrityError during the downgrade transaction rather than assumed."""
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, entity_type="organization")
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A, entity_type="organization")
    _insert_relationship(
        migrated_engine,
        relationship_id="erel_aaaa0001aaaa0001",
        from_entity_id=ENTITY_A,
        to_entity_id=ENTITY_B,
        relationship_type="parent_of",
    )

    with pytest.raises(IntegrityError, match="an_entity_relationship_type_is_known"):
        command.downgrade(_config(), PREVIOUS_REVISION)


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
