"""Revision `9def3c2e63bb` against a real PostgreSQL server.

`tests/unit/test_entity_domain.py` proves the dataclasses refuse a bad value.
This proves the *server* refuses it, which is the claim that matters: the
database is the canonical store (`AGENTS.md` section 4), and a plane whose only
guard is the one the application remembers to call is a plane a migration, a
fixture, a backfill, or a future writer can put a bad row into.

Three groups:

* the revision is on a single unbranched chain, and runs empty-to-head and
  head-to-empty leaving no residue (`AGENTS.md` section 6);
* every constraint name the declaration in `tables.py` gives appears on the
  migrated server -- the cost of writing the DDL out by hand rather than
  importing `METADATA` (`D-48`, `D-69`), paid rather than described;
* each CHECK actually rejects the row it names.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from pathlib import Path
from types import MappingProxyType
from typing import Final, NamedTuple

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from tests.db.provisioning import (
    EMPTY_KIND,
    configured_application_url,
    create_empty_database,
    disposable_database_name,
    force_drop_database,
    protected_from,
    upgrade_head,
    url_for_database,
)

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import METADATA

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"

ENTITY_REVISION: Final = "9def3c2e63bb"
PREVIOUS_REVISION: Final = "f4c1a8e6b205"

#: WP-RI-03's alias table, on the revision after the four.
ALIAS_REVISION: Final = "b7f4d1a92c36"

ENTITY_TABLES: Final = frozenset(
    {
        "entities",
        "entity_external_identifiers",
        "entity_assignments",
        "entity_relationships",
    }
)

NEW_TABLES: Final = ENTITY_TABLES | {"entity_aliases"}

#: WP-RI-06's governance tables, on `d2b8f5c04e71`. Kept separate from
#: `NEW_TABLES` because the two arrive on different revisions and a downgrade to
#: `PREVIOUS_REVISION` passes through both, so this names what that downgrade
#: additionally removes.
#:
#: The parity and CHECK groups below *do* reach these three: they parameterize
#: on `PLANE_TABLES`, which is this set unioned with `NEW_TABLES`. An earlier
#: version of this comment said they did not and pointed at
#: `tests/schema/test_entity_governance_migration.py` for them, which has never
#: existed -- the governance revision has no suite of its own, which is precisely
#: why the groups here were widened to cover it.
GOVERNANCE_TABLES: Final = frozenset(
    {"entity_observations", "entity_proposals", "entity_merge_records"}
)

#: WP-RI-A-01's three lifecycle ledgers, on `2fe4e13fb449`. Kept separate from
#: the two sets above for the reason `GOVERNANCE_TABLES` is kept separate from
#: `NEW_TABLES`: they arrive on a different revision, and a downgrade to
#: `PREVIOUS_REVISION` passes through all three.
PHASE_A_TABLES: Final = frozenset(
    {
        "entity_mutation_events",
        "entity_fact_evidence_links",
        "entity_resolution_decisions",
    }
)

#: Phase B's seven, kept separate from the three sets above for the reason
#: `PHASE_A_TABLES` is kept separate from `GOVERNANCE_TABLES`: they arrive on
#: three further revisions, and a downgrade to `PREVIOUS_REVISION` passes through
#: all of them. `c7a1f04b9e63` creates the proposal evidence table,
#: `d38e6b2fa715` the three identity-correction tables and `e5b0c94d7182` the
#: Entity review-decision ledger. `3d07af4dc513` adds the two shared replay
#: receipt tables.
PHASE_B_TABLES: Final = frozenset(
    {
        "entity_proposal_evidence_links",
        "entity_proposal_review_decisions",
        "entity_identity_previews",
        "entity_identity_operations",
        "entity_identity_effects",
        "relationship_write_requests",
        "relationship_write_request_evidence",
    }
)

#: Everything the entity plane adds between `PREVIOUS_REVISION` and head.
PLANE_TABLES: Final = NEW_TABLES | GOVERNANCE_TABLES | PHASE_A_TABLES | PHASE_B_TABLES

#: A name distinct from every other database-tier fixture's disposable
#: database, so this suite can run alongside them without one dropping the
#: database another is mid-transaction against.
DISPOSABLE_DATABASE: Final = "my_pa_entity_schema_test"

PRINCIPAL_A: Final = "prn_aaaa0001aaaa0001aaaa0001"
PRINCIPAL_B: Final = "prn_bbbb0002bbbb0002bbbb0002"
ENTITY_A: Final = "ent_aaaa0001aaaa0001"
ENTITY_B: Final = "ent_bbbb0002bbbb0002"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def migrated_engine(disposable_database: str) -> Iterator[Engine]:
    """The disposable database, upgraded to head and disposed afterwards."""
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


def _columns(engine: Engine, table: str) -> set[str]:
    with engine.connect() as connection:
        return {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = :table"
                ),
                {"schema": SCHEMA, "table": table},
            )
        }


def _seed_entity(engine: Engine, entity_id: str, principal_id: str, status: str = "active") -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entities "  # noqa: S608
                "(entity_id, principal_id, entity_type, canonical_name, display_name, status) "
                "VALUES (:entity_id, :principal_id, 'person', :name, :name, :status)"
            ),
            {
                "entity_id": entity_id,
                "principal_id": principal_id,
                "name": "synthetic person",
                "status": status,
            },
        )


# --- chain position (no database) -------------------------------------------


def test_the_alias_revision_is_in_the_chain_on_the_entity_revision() -> None:
    """The alias table follows the four it references, on one unbranched chain."""
    script = ScriptDirectory.from_config(_config())
    assert ALIAS_REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(ALIAS_REVISION).down_revision == ENTITY_REVISION


def test_the_entity_revision_is_in_the_chain_on_the_goodnotes_revision() -> None:
    """One head, and this revision revises the one the campaign left at head.

    Deliberately not "is the head", for the reason
    `test_the_extraction_revision_is_in_the_chain_on_the_knowledge_revision`
    gives: that property is true only until the next revision is written, and
    asserting it makes every later work package edit this file.
    """
    script = ScriptDirectory.from_config(_config())
    assert ENTITY_REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(ENTITY_REVISION).down_revision == PREVIOUS_REVISION


def test_the_revision_declares_the_tables_it_creates() -> None:
    """The declaration and the migration name the same tables.

    **Corrected 2026-08-19: this was `..._the_four_tables_...` and compared five.**
    `NEW_TABLES` is `ENTITY_TABLES | {"entity_aliases"}` and has held five since
    `b7f4d1a92c36` added the alias table; the name and the docstring kept saying
    four, so the one place a reader could learn the count from was wrong while
    the assertion beside it was right. Neither number is written down now — the
    set is named and `len()` is nobody's business but `NEW_TABLES`'s, which is
    the shape that cannot go stale when the next revision widens it.
    """
    declared = {table.name for table in METADATA.tables.values() if table.name in NEW_TABLES}
    assert declared == NEW_TABLES


# --- migration round trip ----------------------------------------------------


@pytest.mark.database
def test_the_entity_revision_runs_empty_to_head_and_head_to_empty(
    disposable_database: str,
) -> None:
    """Reversible, and nothing of this revision survives `downgrade base`."""
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        assert _tables(engine) >= NEW_TABLES

        command.downgrade(_config(), "base")
        assert _tables(engine) == set()
    finally:
        engine.dispose()


#: Tables created by revisions *above* this plane. Downgrading to the revision
#: below this one unwinds them too — that is what a linear chain means — so a
#: downgrade started from `head` drops them as well. Named rather than absorbed
#: into a subset assertion, so a table outside both sets going missing is still
#: the finding this test exists for.
STACKED_ABOVE: Final[frozenset[str]] = frozenset(
    {
        "intelligence_cycle_runs",
        "intelligence_producer_runs",
        "intelligence_artifacts",
        "intelligence_commit_receipts",
        "intelligence_pipeline_dependencies",
        "intelligence_provenance_refs",
        "task_bulk_operations",
        "relationship_memories",
        "relationship_memory_versions",
        "relationship_memory_submissions",
        "relationship_memory_context_links",
        "relationship_memory_evidence_links",
        "relationship_memory_proposals",
        "relationship_memory_proposal_evidence",
        "relationship_memory_review_decisions",
        "entity_reenrichment_work",
        "entity_reenrichment_subjects",
        "entity_reenrichment_version_watermarks",
        # `b727e870d45e`'s identity-ambiguity pair, stacked above the plane by a
        # revision this suite does not own. Named here rather than added to
        # `PHASE_B_TABLES` because they arrive above head-at-Phase-B, and the
        # parity groups below parameterize on the plane rather than on the chain.
        "entity_identity_preview_ambiguities",
        "entity_identity_ambiguity_settlements",
        # `7e114f822af2`'s typed-name and organization-profile pair (RI-ENT-WP-02),
        # stacked above the plane by the same argument: they arrive above
        # `b727e870d45e`, and this suite's own revision (`ENTITY_REVISION`) does
        # not move when a later work package adds a table on top of it.
        "entity_names",
        "entity_organization_profiles",
        # `441b071bf37b`'s address and communication-method pair (RI-ENT-WP-03),
        # stacked above the plane for the same reason: they arrive above
        # `7e114f822af2`, one link further from `ENTITY_REVISION`.
        "entity_addresses",
        "entity_communication_methods",
        # `f5b06925857e`'s project-participation table and its two taxonomies
        # (RI-ENT-WP-04), stacked above the plane for the same reason: they
        # arrive above `441b071bf37b`, one link further still.
        "entity_project_participations",
        "entity_role_types",
        "entity_discipline_types",
        # `17149a48fa30`'s person-organization affiliation table
        # (RI-ENT-WP-05), stacked above the plane for the same reason: it
        # arrives above `f5b06925857e`, one link further still.
        "entity_person_organization_affiliations",
        # `8dc3619891bb`'s global relationship-type taxonomy table
        # (RI-ENT-WP-06a), stacked above the plane for the same reason: it
        # arrives above `17149a48fa30`, one link further still. The same
        # revision also swaps `entity_relationships.relationship_type`'s
        # CHECK for a foreign key into this table, which does not change
        # what tables this downgrade removes.
        "entity_relationship_types",
        # `1cda4d536268`'s assertion and assertion-evidence pair
        # (RI-ENT-WP-07), stacked above the plane for the same reason: they
        # arrive above `8dc3619891bb` (through the table-free `9a3f6c1e8d24`),
        # one link further still.
        "entity_assertions",
        "entity_assertion_evidence",
        # `6a2f9d1c4b80`'s Principal/client pull and semantic-review ledgers.
        "goodnotes_pull_sessions",
        "goodnotes_pull_claims",
        "goodnotes_pull_assignments",
        "goodnotes_pull_completions",
        "goodnotes_semantic_review_decisions",
        # `d4e8b1c7a902`'s Principal-partitioned canvas overlay (UI-IMP-WP17).
        "canvas_workspaces",
        # R8 receipt is also removed when downgrading from the current head.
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
        # WP-TUX-01. Head stacks `task_comments` above the entity plane.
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
        # The Intelligence report type registry's table, stacked above by
        # the same argument.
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
        "project_document_extraction_checkpoints",
    }
)


@pytest.mark.database
def test_downgrading_to_before_this_revision_drops_only_the_entity_plane(
    migrated_engine: Engine,
) -> None:
    """Additive: the WP-9 substrate is untouched by this revision's downgrade.

    The downgrade target is the revision *below* this one, so it passes through
    every entity-plane revision above it as well -- the aliases table and the
    three governance tables. The equality is stated over all of them rather than
    over this revision's four alone, because a set that named only the four
    would fail the moment the plane grew, which is bookkeeping rather than a
    finding. What it still catches is the thing worth catching: a table outside
    the plane removed by one of those downgrades, or a plane table left behind.

    Since `e9b2c4d7a150` the chain also stacks the Intelligence Artifact plane
    above this one, and since `f1c6b904a2d7` the Relationship Memory plane as
    well; a downgrade from `head` unwinds both. `STACKED_ABOVE` names them. The
    alternative — weakening this to a subset assertion — would stop catching the
    case the equality is here for, which is a table outside the plane removed by
    one of those downgrades or a plane table left behind.
    """
    before = _tables(migrated_engine)
    assert {"relationship_people", "relationship_organizations"} <= before

    command.downgrade(_config(), PREVIOUS_REVISION)
    after = _tables(migrated_engine)

    assert before - after == PLANE_TABLES | STACKED_ABOVE
    assert {"relationship_people", "relationship_organizations"} <= after


# --- declaration parity ------------------------------------------------------
#
# Parameterized over `PLANE_TABLES` rather than `NEW_TABLES`: these four claims
# are about hand-written DDL matching a declaration, and that cost is paid the
# same way by every table on the plane. The governance revision added three
# without a suite of its own, which meant three tables whose constraint names,
# columns and partition column nothing checked against a server.


class _TableFacts(NamedTuple):
    columns: frozenset[str]
    constraints: frozenset[str]


@pytest.fixture(scope="module")
def entity_catalog(
    postgres_admin_engine: Engine, provisioning_run_id: str, provisioning_worker_id: str
) -> Mapping[str, _TableFacts]:
    """Migrate once for catalog reads. Only immutable names survive the database."""
    configured = configured_application_url()
    protected = protected_from(configured)
    name = disposable_database_name(EMPTY_KIND, provisioning_run_id, provisioning_worker_id)
    url = url_for_database(configured, name)
    with ExitStack() as cleanup:
        create_empty_database(postgres_admin_engine, name, protected=protected)
        cleanup.callback(force_drop_database, postgres_admin_engine, name, protected=protected)
        upgrade_head(url)
        engine = create_database_engine(url)
        cleanup.callback(engine.dispose)
        engine.update_execution_options(postgresql_readonly=True)
        return MappingProxyType(
            {
                table: _TableFacts(
                    frozenset(_columns(engine, table)),
                    frozenset(_constraint_names(engine, table)),
                )
                for table in sorted(PLANE_TABLES)
            }
        )


@pytest.mark.database
@pytest.mark.parametrize("table_name", sorted(PLANE_TABLES))
def test_every_declared_constraint_name_exists_on_the_server(
    entity_catalog: Mapping[str, _TableFacts], table_name: str
) -> None:
    """The whole cost of hand-written DDL: the names have to actually match.

    An inline column `CHECK` is auto-named by PostgreSQL, so a migration that
    wrote one would create a constraint the declaration does not name -- and
    every later revision that wanted to drop or restate it by name would fail
    in the field while passing here.
    """
    table = METADATA.tables[f"{SCHEMA}.{table_name}"]
    declared = {
        constraint.name
        for constraint in table.constraints
        if constraint.name is not None and not str(constraint.name).startswith("_")
    }
    live = entity_catalog[table_name].constraints
    assert declared <= live, f"the declaration names {sorted(declared - live)}, the server does not"


@pytest.mark.database
@pytest.mark.parametrize("table_name", sorted(PLANE_TABLES))
def test_every_declared_column_exists_on_the_server(
    entity_catalog: Mapping[str, _TableFacts], table_name: str
) -> None:
    table = METADATA.tables[f"{SCHEMA}.{table_name}"]
    declared = {column.name for column in table.columns}
    assert declared == entity_catalog[table_name].columns


@pytest.mark.database
@pytest.mark.parametrize("table_name", sorted(PLANE_TABLES))
def test_every_entity_table_carries_a_principal_partition(
    entity_catalog: Mapping[str, _TableFacts], table_name: str
) -> None:
    """No row on this plane is unowned; the partition is a NOT NULL column."""
    assert "principal_id" in entity_catalog[table_name].columns


@pytest.mark.database
def test_no_entity_table_carries_a_confidence_or_score_column(
    migrated_engine: Engine,
) -> None:
    """The scoring prohibition, asserted against the server rather than the source.

    `tests/architecture/test_relationship_scoring_surface_is_denied` reads the
    declaration. This reads what was actually created, so a column added by a
    hand-written migration and never declared is caught too.
    """
    denied = {"confidence", "score", "rating", "rank", "trust", "sentiment"}
    for table_name in PLANE_TABLES:
        assert not _columns(migrated_engine, table_name) & denied


# --- the CHECKs actually refuse ----------------------------------------------


@pytest.mark.database
def test_a_merged_entity_with_no_successor_is_refused(migrated_engine: Engine) -> None:
    with pytest.raises(IntegrityError, match="an_entity_redirects_exactly_when_it_is_merged_away"):
        _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A, status="merged_redirect")


@pytest.mark.database
def test_a_live_entity_naming_a_successor_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A)
    with (
        pytest.raises(IntegrityError, match="an_entity_redirects_exactly_when_it_is_merged_away"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"UPDATE {SCHEMA}.entities SET superseded_by_entity_id = :target "  # noqa: S608
                "WHERE entity_id = :entity_id"
            ),
            {"target": ENTITY_B, "entity_id": ENTITY_A},
        )


@pytest.mark.database
def test_two_entities_may_be_merged_into_one_survivor(migrated_engine: Engine) -> None:
    """The defect the prior `UNIQUE` on `superseded_by_entity_id` would have caused.

    Merging A into C and B into C is the ordinary shape of a duplicate cleanup;
    a unique index on the successor column forbids it outright.
    """
    survivor = "ent_cccc0003cccc0003"
    _seed_entity(migrated_engine, survivor, PRINCIPAL_A)
    for merged in (ENTITY_A, ENTITY_B):
        _seed_entity(migrated_engine, merged, PRINCIPAL_A)
        with migrated_engine.begin() as connection:
            connection.execute(
                text(
                    f"UPDATE {SCHEMA}.entities "  # noqa: S608
                    "SET status = 'merged_redirect', superseded_by_entity_id = :survivor "
                    "WHERE entity_id = :entity_id"
                ),
                {"survivor": survivor, "entity_id": merged},
            )
    with migrated_engine.connect() as connection:
        redirected = connection.execute(
            text(
                f"SELECT count(*) FROM {SCHEMA}.entities "  # noqa: S608
                "WHERE superseded_by_entity_id = :survivor"
            ),
            {"survivor": survivor},
        ).scalar_one()
    assert redirected == 2


@pytest.mark.database
def test_an_entity_cannot_supersede_itself(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    with (
        pytest.raises(IntegrityError, match="an_entity_does_not_supersede_itself"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"UPDATE {SCHEMA}.entities "  # noqa: S608
                "SET status = 'merged_redirect', superseded_by_entity_id = entity_id "
                "WHERE entity_id = :entity_id"
            ),
            {"entity_id": ENTITY_A},
        )


@pytest.mark.database
@pytest.mark.parametrize(
    ("column", "value", "constraint"),
    [
        ("entity_type", "'consultant'", "an_entity_type_is_known"),
        ("status", "'pending'", "an_entity_status_is_known"),
        ("canonical_name", "'   '", "an_entity_canonical_name_is_not_blank"),
        ("display_name", "'   '", "an_entity_display_name_is_not_blank"),
    ],
)
def test_an_entity_column_refuses_a_value_outside_its_closed_set(
    migrated_engine: Engine, column: str, value: str, constraint: str
) -> None:
    columns = {
        "entity_id": f"'{ENTITY_A}'",
        "principal_id": f"'{PRINCIPAL_A}'",
        "entity_type": "'person'",
        "canonical_name": "'synthetic person'",
        "display_name": "'Synthetic Person'",
        "status": "'active'",
    }
    columns[column] = value
    with (
        pytest.raises(IntegrityError, match=constraint),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entities ({', '.join(columns)}) "  # noqa: S608
                f"VALUES ({', '.join(columns.values())})"
            )
        )


@pytest.mark.database
def test_an_entity_identifier_must_carry_its_own_prefix(migrated_engine: Engine) -> None:
    """A `per_` identifier belongs to the WP-9 plane; the server refuses it by shape."""
    with pytest.raises(IntegrityError, match="entity_id_is_an_opaque_identifier"):
        _seed_entity(migrated_engine, "per_aaaa0001aaaa0001", PRINCIPAL_A)


@pytest.mark.database
def test_the_same_external_identity_cannot_be_recorded_twice(migrated_engine: Engine) -> None:
    """The rule survives; the constraint carrying it moved.

    `9def3c2e63bb` created it as a total UNIQUE over
    `(entity_id, namespace, normalized_value)`. `2fe4e13fb449` dropped that and
    carries the same refusal on the partial unique over the *active* row, which
    is what lets a retired binding and its replacement both be held --
    `tests/schema/test_entity_lifecycle_migration.py` asserts that half.
    """
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    statement = text(
        f"INSERT INTO {SCHEMA}.entity_external_identifiers "  # noqa: S608
        "(identifier_id, entity_id, namespace, normalized_value, display_value, principal_id) "
        "VALUES (:identifier_id, :entity_id, 'email', :value, :value, :principal_id)"
    )
    with migrated_engine.begin() as connection:
        connection.execute(
            statement,
            {
                "identifier_id": "xid_aaaa0001aaaa0001",
                "entity_id": ENTITY_A,
                "value": "person@example.test",
                "principal_id": PRINCIPAL_A,
            },
        )
    with (
        pytest.raises(IntegrityError, match="an_active_external_identifier_binding_is_unique"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            statement,
            {
                "identifier_id": "xid_bbbb0002bbbb0002",
                "entity_id": ENTITY_A,
                "value": "person@example.test",
                "principal_id": PRINCIPAL_A,
            },
        )


@pytest.mark.database
def test_an_external_identifier_cannot_end_before_it_begins(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    with (
        pytest.raises(IntegrityError, match="an_external_identifier_ends_after_it_starts"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_external_identifiers "  # noqa: S608
                "(identifier_id, entity_id, namespace, normalized_value, display_value, "
                "effective_from, effective_to, principal_id) VALUES "
                "(:identifier_id, :entity_id, 'email', :value, :value, "
                "'2026-08-18T00:00:00Z', '2026-08-17T00:00:00Z', :principal_id)"
            ),
            {
                "identifier_id": "xid_aaaa0001aaaa0001",
                "entity_id": ENTITY_A,
                "value": "person@example.test",
                "principal_id": PRINCIPAL_A,
            },
        )


@pytest.mark.database
def test_a_relationship_cannot_connect_an_entity_to_itself(migrated_engine: Engine) -> None:
    """A self-edge is a false join the server refuses, not only the domain."""
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    with (
        pytest.raises(
            IntegrityError, match="an_entity_relationship_connects_two_distinct_entities"
        ),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_relationships "  # noqa: S608
                "(relationship_id, from_entity_id, to_entity_id, relationship_type, "
                "principal_id) VALUES "
                "(:relationship_id, :entity_id, :entity_id, 'works_for', :principal_id)"
            ),
            {
                "relationship_id": "erel_aaaa0001aaaa0001",
                "entity_id": ENTITY_A,
                "principal_id": PRINCIPAL_A,
            },
        )


@pytest.mark.database
def test_an_assignment_naming_no_entity_is_refused(migrated_engine: Engine) -> None:
    """The foreign key holds even though it cannot hold the partition."""
    with (
        pytest.raises((IntegrityError, ProgrammingError)),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_assignments "  # noqa: S608
                "(assignment_id, entity_id, assignment_type, principal_id) VALUES "
                "(:assignment_id, :entity_id, 'employment', :principal_id)"
            ),
            {
                "assignment_id": "asn_aaaa0001aaaa0001",
                "entity_id": "ent_dddd0004dddd0004",
                "principal_id": PRINCIPAL_A,
            },
        )


@pytest.mark.database
def test_the_composite_foreign_key_refuses_a_cross_principal_reference(
    migrated_engine: Engine,
) -> None:
    """The Principal partition, held by the server rather than by the repository.

    **This test asserted the opposite until `2fe4e13fb449`.** The single-column
    foreign key spans every Principal, so the server accepted an assignment whose
    subject belonged to someone else, and the whole guard was
    `SqlEntityRepository` checking each reference before writing it. That is a
    guard a migration, a fixture, a backfill or a future writer does not
    inherit. `an_assignment_names_an_entity_of_its_principal` is the composite
    `(entity_id, principal_id)` reference that refuses it in the store.

    The repository's own check is *not* redundant and stays. It answers with a
    typed `UnknownScopeError` that does not disclose whether the other side
    exists, where this answers with an integrity error; and the evidence columns
    on `entity_fact_evidence_links` still carry no composite key, because
    `capture_spans` has no Principal partition to compose with.
    """
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_B)
    with (
        pytest.raises(IntegrityError, match="an_assignment_names_an_entity_of_its_principal"),
        migrated_engine.begin() as connection,
    ):
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_assignments "  # noqa: S608
                "(assignment_id, entity_id, assignment_type, principal_id) VALUES "
                "(:assignment_id, :entity_id, 'employment', :principal_id)"
            ),
            {
                "assignment_id": "asn_aaaa0001aaaa0001",
                "entity_id": ENTITY_B,
                "principal_id": PRINCIPAL_A,
            },
        )


# --- the alias table -------------------------------------------------------


def _seed_alias(
    engine: Engine,
    alias_id: str,
    entity_id: str,
    value: str,
    principal_id: str = PRINCIPAL_A,
    alias_type: str = "nickname",
) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.entity_aliases "  # noqa: S608
                "(alias_id, entity_id, alias_type, normalized_value, display_value, principal_id) "
                "VALUES (:alias_id, :entity_id, :alias_type, :value, :value, :principal_id)"
            ),
            {
                "alias_id": alias_id,
                "entity_id": entity_id,
                "alias_type": alias_type,
                "value": value,
                "principal_id": principal_id,
            },
        )


@pytest.mark.database
def test_two_entities_may_carry_the_same_alias(migrated_engine: Engine) -> None:
    """The safety argument of this table, asserted against the server.

    Two real people share a name. A unique index on `normalized_value` would
    make that a constraint violation, and the only way to satisfy it would be to
    merge one into the other -- the false join the whole plane exists to avoid.
    """
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A)
    _seed_alias(migrated_engine, "eals_aaaa0001aaaa0001", ENTITY_A, "alice synthetic")
    _seed_alias(migrated_engine, "eals_bbbb0002bbbb0002", ENTITY_B, "alice synthetic")
    with migrated_engine.connect() as connection:
        held = connection.execute(
            text(
                f"SELECT count(*) FROM {SCHEMA}.entity_aliases "  # noqa: S608
                "WHERE normalized_value = 'alice synthetic'"
            )
        ).scalar_one()
    assert held == 2


@pytest.mark.database
def test_one_entity_cannot_record_the_same_alias_twice(migrated_engine: Engine) -> None:
    """The alias half of the move above, and the same reason for it."""
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    _seed_alias(migrated_engine, "eals_aaaa0001aaaa0001", ENTITY_A, "ali")
    with pytest.raises(IntegrityError, match="an_active_alias_is_unique_per_entity_and_type"):
        _seed_alias(migrated_engine, "eals_bbbb0002bbbb0002", ENTITY_A, "ali")


@pytest.mark.database
def test_the_same_alias_under_a_different_type_is_a_second_record(
    migrated_engine: Engine,
) -> None:
    """The key includes the type, so a full name and a nickname may coincide."""
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    _seed_alias(migrated_engine, "eals_aaaa0001aaaa0001", ENTITY_A, "ali", alias_type="nickname")
    _seed_alias(migrated_engine, "eals_bbbb0002bbbb0002", ENTITY_A, "ali", alias_type="full_name")
    with migrated_engine.connect() as connection:
        held = connection.execute(
            text(f"SELECT count(*) FROM {SCHEMA}.entity_aliases")  # noqa: S608
        ).scalar_one()
    assert held == 2


@pytest.mark.database
def test_an_alias_type_outside_the_closed_set_is_refused(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="an_alias_type_is_known"):
        _seed_alias(migrated_engine, "eals_aaaa0001aaaa0001", ENTITY_A, "ali", alias_type="handle")


@pytest.mark.database
def test_an_alias_identifier_must_carry_its_own_prefix(migrated_engine: Engine) -> None:
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    with pytest.raises(IntegrityError, match="alias_id_is_an_opaque_identifier"):
        _seed_alias(migrated_engine, "xid_aaaa0001aaaa0001", ENTITY_A, "ali")


@pytest.mark.database
def test_dropping_an_entity_drops_its_aliases(migrated_engine: Engine) -> None:
    """`ON DELETE CASCADE`: an alias of a deleted entity names nothing."""
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    _seed_alias(migrated_engine, "eals_aaaa0001aaaa0001", ENTITY_A, "ali")
    with migrated_engine.begin() as connection:
        connection.execute(
            text(f"DELETE FROM {SCHEMA}.entities WHERE entity_id = :entity_id"),  # noqa: S608
            {"entity_id": ENTITY_A},
        )
    with migrated_engine.connect() as connection:
        held = connection.execute(
            text(f"SELECT count(*) FROM {SCHEMA}.entity_aliases")  # noqa: S608
        ).scalar_one()
    assert held == 0


#
# `d2b8f5c04e71` added three tables and no suite of its own; these are the CHECKs
# whose absence would be invisible from the application, because the application
# happens never to write the row they refuse. Each is asserted against a server.

OBSERVATION: Final = "eobs_aaaa0001aaaa0001"
PROPOSAL: Final = "eprp_aaaa0001aaaa0001"
MERGE: Final = "emrg_aaaa0001aaaa0001"


def _seed_observation(engine: Engine, **overrides: object) -> None:
    values: dict[str, object] = {
        "observation_id": OBSERVATION,
        "principal_id": PRINCIPAL_A,
        "kind": "message_participant",
        "observed_value": "Alice Chen",
        "normalized_value": "alice chen",
        "source_id": "src_aaaa0001aaaa0001",
        "source_object_id": "obj_aaaa0001aaaa0001",
        "source_version_id": "ver_aaaa0001aaaa0001",
        "observed_at": "2026-08-18T12:00:00+00:00",
        "recorded_at": "2026-08-18T12:00:00+00:00",
    }
    values.update(overrides)
    columns = ", ".join(values)
    binds = ", ".join(f":{name}" for name in values)
    with engine.begin() as connection:
        connection.execute(
            text(f"INSERT INTO {SCHEMA}.entity_observations ({columns}) VALUES ({binds})"),  # noqa: S608
            values,
        )


def _seed_proposal(engine: Engine, **overrides: object) -> None:
    """One proposal row, seeded with every column the schema requires.

    `method`, `method_version` and `dedupe_sha256` are `NOT NULL` since
    `c7a1f04b9e63` and are supplied here rather than defaulted in the revision:
    a default would be a migration asserting on a writer's behalf what produced
    a proposal, which is exactly what that revision refuses to do. The digest is
    a fixed synthetic value because nothing here reads it -- the tests below are
    about the CHECKs on the *other* columns, and a real digest would make each
    of them depend on an encoding they are not about.
    """
    values: dict[str, object] = {
        "proposal_id": PROPOSAL,
        "principal_id": PRINCIPAL_A,
        "kind": "merge_entities",
        "state": "proposed",
        "payload": "{}",
        "observation_ids": "[]",
        "proposed_at": "2026-08-18T12:00:00+00:00",
        "proposed_by": "resolver",
        "method": "rule",
        "method_version": "seed.1",
        "dedupe_sha256": "0" * 64,
    }
    values.update(overrides)
    columns = ", ".join(values)
    binds = ", ".join(f":{name}" for name in values)
    with engine.begin() as connection:
        connection.execute(
            text(f"INSERT INTO {SCHEMA}.entity_proposals ({columns}) VALUES ({binds})"),  # noqa: S608
            values,
        )


def _seed_merge(engine: Engine, **overrides: object) -> None:
    values: dict[str, object] = {
        "merge_id": MERGE,
        "principal_id": PRINCIPAL_A,
        "retained_entity_id": ENTITY_A,
        "merged_entity_id": ENTITY_B,
        "proposal_id": PROPOSAL,
        "decided_by": "the operator",
        "reason": "the same person, recorded twice",
        "decided_at": "2026-08-18T12:00:00+00:00",
    }
    values.update(overrides)
    columns = ", ".join(values)
    binds = ", ".join(f":{name}" for name in values)
    with engine.begin() as connection:
        connection.execute(
            text(f"INSERT INTO {SCHEMA}.entity_merge_records ({columns}) VALUES ({binds})"),  # noqa: S608
            values,
        )


@pytest.mark.database
def test_an_observation_of_an_unknown_kind_is_refused(migrated_engine: Engine) -> None:
    """The closed set lives in the migration, so it is the server that must hold it."""
    with pytest.raises(IntegrityError, match="an_observation_kind_is_known"):
        _seed_observation(migrated_engine, kind="overheard_in_a_lift")


@pytest.mark.database
def test_an_observation_with_no_matchable_form_is_refused(migrated_engine: Engine) -> None:
    """An empty normalized value would match nothing, or everything, by query."""
    with pytest.raises(IntegrityError, match="an_observation_records_the_form_it_is_matched_by"):
        _seed_observation(migrated_engine, normalized_value="   ")


@pytest.mark.database
def test_a_proposal_in_an_unknown_state_is_refused(migrated_engine: Engine) -> None:
    with pytest.raises(IntegrityError, match="a_proposal_state_is_known"):
        _seed_proposal(migrated_engine, state="probably_fine")


@pytest.mark.database
def test_a_merge_with_no_stated_reason_is_refused(migrated_engine: Engine) -> None:
    """Section 10.11: the record exists to say *why*, not only that."""
    _seed_entity(migrated_engine, ENTITY_A, PRINCIPAL_A)
    _seed_entity(migrated_engine, ENTITY_B, PRINCIPAL_A)
    _seed_proposal(migrated_engine)
    with pytest.raises(IntegrityError, match="a_merge_records_why_it_was_accepted"):
        _seed_merge(migrated_engine, reason="  ")


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
