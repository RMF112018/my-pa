"""The enrollment-objects revision round-trips, and the scope it records is real.

Three claims, separated because they fail for different reasons.

**The revision is in the chain.** Deliberately not "is the head", for the reason
`test_the_audit_revision_is_in_the_chain_on_the_extraction_revision` in
`test_audit_schema_migration.py` records: that property is true only until the
next revision is written, and asserting it makes every later work package edit
this file. A single unbranched chain containing this revision on
`9c6b4a18ed72` is the property everything below actually depends on.

**The DDL is reviewable offline.** `--sql` from the revision below to this one
has to emit the whole change — the new table, its composite primary key, and its
two foreign keys — with no server. That is how the DDL gets reviewed, and it is
what keeps the guard in the fast tier.

**There is no foreign key on `enrollments.root_object_id`, on purpose.**
`enrollments` is created by `7e5a1fb93d62` from the shared `MetaData`, so
declaring that reference would retroactively change the DDL an already-merged
revision emits. The guarantee it would have bought — a root that names no
observed object — is held by `record_scope`, which refuses an unobserved object
and refuses an empty set, and the tests below assert it there.

**The scope is measured, not asserted.** The failure mode in this package is
silent: a mismatched identifier produces empty coverage with no exception
anywhere. So every test here asserts on a *non-empty* count, and the two tests
whose subject is a zero — a refused empty set and a refused foreign object —
carry a control in the same test that produces a non-zero, or the zero would
mean nothing.

The database is disposable, created and dropped by its fixture, and never the
configured one: `downgrade base` deletes schemas, and pointing that at the
canonical `my_pa` database would destroy the migrated corpus. Every value here is
synthetic; no path exists and none is opened.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, NamedTuple

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, text

from my_pa.bootstrap.settings import ENV_PREFIX
from my_pa.contracts.ports import UnknownScopeError
from my_pa.domain.common.classification import Classification
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.enrollment import EnrollmentRequest, EnrollmentScope
from my_pa.domain.source.provider import ObjectKind
from my_pa.domain.source.registry import SourceProviderKind, issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.enrollment import (
    accept_enrollment,
    enrolled_object_count,
    record_scope,
)
from my_pa.infrastructure.persistence.registry import observe_object, register_source

ROOT = Path(__file__).resolve().parents[2]

SCHEMA = "knowledge"

ENROLLMENT_OBJECTS_REVISION = "af3d35efb9c0"
AUDIT_REVISION = "9c6b4a18ed72"

#: The constraints this revision exists to add, by name. Restated rather than
#: imported: a test that reads the name out of the code it is checking proves
#: only that a string was defined once. The primary key is named in the
#: declaration; the two foreign keys are not, so PostgreSQL names them, and these
#: are the names it gives.
#: The tables the revisions *above* this one create, which a downgrade reached
#: from head therefore also removes. Stated explicitly rather than derived, in
#: the style this suite already uses for the same claim: an extra table left
#: behind by any of those downgrades is exactly what these equalities exist to
#: see, and a set computed from the chain would absorb one.
TABLES_ABOVE: Final[frozenset[str]] = frozenset(
    {
        "captures",
        "capture_versions",
        "capture_receipts",
        "capture_submissions",
        "capture_jobs",
        "capture_processing_text",
        "capture_stage_results",
        "capture_spans",
        "capture_proposals",
        "capture_proposal_spans",
        "capture_classifications",
        "capture_entity_mentions",
        "capture_review_cases",
        "capture_review_decisions",
        "capture_assertions",
        "capture_assertion_spans",
        "capture_promotion_receipts",
        "capture_context_links",
        "capture_conversations",
        "capture_clients",
        "commitments",
        "decisions",
        "tasks",
        "continuity_lifecycle_events",
        "task_recurrences",
        "task_history",
        "task_bulk_operations",
        # `c1a8e4d70b29` adds append-only capture labels above this revision
        # (#234); name them so this equality keeps catching an unnamed
        # leftover instead of failing on a table it simply never named.
        "capture_labels",
        # WP-TUX-01. `de5ec1c65857` adds append-only comments above this
        # revision; name them so a head→this-revision downgrade equality
        # still catches unnamed leftovers.
        "task_comments",
        # WP-MCP-PROJ-01. `9f2c8a1d4e70` adds the Continuity Project↔Entity
        # bridge above this revision.
        "project_entity_links",
        # WP-MCP-PROJ-03. `c4f1a8e52d90` adds append-only Project history
        # above this revision.
        "project_history",
        "commitment_history",
        "situations",
        "frames",
        "traces",
        "projects",
        "project_situations",
        "relationship_events",
        "pulse_items",
        "goodnotes_pages",
        "goodnotes_page_versions",
        "goodnotes_region_proposals",
        "goodnotes_review_decisions",
        "goodnotes_reconciliation_receipts",
        "constraint_sync_run_items",
        "constraint_sync_resolution_history",
        "constraint_sync_legacy_unbound_conflicts",
        "worker_heartbeats",
        # WP-27's managed-document plane.
        "managed_documents",
        "managed_document_versions",
        "managed_document_submissions",
        "managed_document_receipts",
        "managed_document_lifecycle_events",
        "relationship_people",
        "relationship_organizations",
        "relationship_identity_observations",
        "relationship_unresolved_mentions",
        "relationship_duplicate_sets",
        "relationship_duplicate_members",
        "relationship_identity_review_cases",
        "relationship_identity_review_decisions",
        "relationship_identity_resolutions",
        "relationship_resolution_observations",
        "relationship_observation_links",
        "relationship_aliases",
        "relationship_affiliations",
        "relationship_evidence",
        "relationship_evidence_observations",
        "relationship_conversation_participants",
        "relationship_conversation_observations",
        "source_version_evidence",
        "native_bridges",
        "native_bridge_observations",
        "native_source_accounts",
        "native_source_buckets",
        "native_discovery_snapshots",
        "native_configuration_revisions",
        "native_configuration_buckets",
        "native_sync_runs",
        "native_bucket_runs",
        "native_sync_jobs",
        "native_checkpoints",
        "source_observations",
        "source_memberships",
        "native_watcher_simulations",
        "native_simulation_receipts",
        "native_live_activation_gates",
        "native_admission_authorities",
        "native_preflight_observations",
        "native_source_review_routes",
        "native_apple_bridge_credentials",
        "native_apple_read_grants",
        "continuity_authoring_submissions",
        # Context-prepare run tables (`9b2d5f8c3e01`) and preference tables
        # (`c6f1a8d3e204`).
        "context_runs",
        "context_run_items",
        "context_preference_events",
        "context_preference_current",
        "goodnotes_notebooks",
        "goodnotes_notebook_paths",
        "goodnotes_source_snapshots",
        "goodnotes_logical_pages",
        "goodnotes_page_positions",
        "goodnotes_ingestion_runs",
        "goodnotes_notes",
        "goodnotes_note_occurrences",
        "goodnotes_note_revisions",
        "goodnotes_note_links",
        "goodnotes_run_note_changes",
        "goodnotes_semantic_proposals",
        "goodnotes_entity_associations",
        "goodnotes_delivery_receipts",
        "goodnotes_delivery_attempts",
        "goodnotes_ingestion_run_stages",
        "goodnotes_page_rasters",
        # The Relationship Intelligence entity plane: `9def3c2e63bb` (four),
        # `b7f4d1a92c36` (aliases), `d2b8f5c04e71` (governance).
        "entities",
        "entity_external_identifiers",
        "entity_assignments",
        "entity_relationships",
        "entity_aliases",
        "entity_observations",
        "entity_proposals",
        "entity_merge_records",
        # WP-RI-A-01's entity lifecycle ledgers: `2fe4e13fb449`.
        "entity_mutation_events",
        "entity_fact_evidence_links",
        "entity_resolution_decisions",
        # Phase B's five, stacked above them: `c7a1f04b9e63` creates the proposal
        # evidence table, `d38e6b2fa715` the three identity-correction tables and
        # `e5b0c94d7182` the Entity review-decision ledger. A downgrade to the
        # extraction revision unwinds all five.
        "entity_proposal_evidence_links",
        "entity_proposal_review_decisions",
        "entity_identity_previews",
        "entity_identity_operations",
        "entity_identity_effects",
        "relationship_write_requests",
        "relationship_write_request_evidence",
        # The Intelligence Artifact report plane, stacked above the entity plane
        # by `e9b2c4d7a150`. A downgrade to the extraction revision unwinds it
        # too, which is what a linear chain means; naming the tables here keeps
        # the equality below a finding rather than bookkeeping.
        "intelligence_cycle_runs",
        "intelligence_producer_runs",
        "intelligence_artifacts",
        "intelligence_commit_receipts",
        "intelligence_pipeline_dependencies",
        "intelligence_provenance_refs",
        # The Relationship Memory plane, stacked above the report plane by
        # `f1c6b904a2d7`. Named here for the same reason: a downgrade to the
        # extraction revision unwinds it too, and an unnamed table would turn
        # the equality below into a subset check.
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
        # `b727e870d45e`'s identity-ambiguity pair: what a merge preview could
        # not decide, and what the operator chose about each. Stacked above this
        # revision like the rest of this set, and named for the same reason.
        "entity_identity_preview_ambiguities",
        "entity_identity_ambiguity_settlements",
        # `7e114f822af2`'s typed-name and organization-profile pair
        # (RI-ENT-WP-02), stacked above this revision like the rest of this set.
        "entity_names",
        "entity_organization_profiles",
        # `441b071bf37b`'s address and communication-method pair
        # (RI-ENT-WP-03), stacked above this revision like the rest of this set.
        "entity_addresses",
        "entity_communication_methods",
        # `f5b06925857e`'s project-participation table and its two taxonomies
        # (RI-ENT-WP-04), stacked above this revision like the rest of this set.
        "entity_project_participations",
        "entity_role_types",
        "entity_discipline_types",
        # `17149a48fa30`'s person-organization affiliation table
        # (RI-ENT-WP-05), stacked above this revision like the rest of this set.
        "entity_person_organization_affiliations",
        # `8dc3619891bb`'s global relationship-type taxonomy table
        # (RI-ENT-WP-06a), stacked above this revision like the rest of this set.
        "entity_relationship_types",
        # `1cda4d536268`'s assertion and assertion-evidence pair
        # (RI-ENT-WP-07), stacked above this revision like the rest of this set.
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
)

SCOPE_PRIMARY_KEY = "an_enrollment_holds_an_object_once"
SCOPE_FOREIGN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "enrollment_objects_enrollment_id_fkey",
        "enrollment_objects_source_object_id_fkey",
    }
)

#: Every column of `enrollment_objects`, restated. The table records which
#: objects, and nothing about where any of them got to — that is `extractions`
#: and `quarantine_records`, and a status column here would give one fact two
#: writers. A column added has to be acknowledged in this list, which is the
#: point.
EXPECTED_SCOPE_COLUMNS: Final[frozenset[str]] = frozenset(
    {"enrollment_id", "source_object_id", "enumerated_at"}
)

#: Fixed name so a run interrupted before teardown is cleaned up by the next one.
#: Distinct from every other suite's disposable database, so they cannot collide.
DISPOSABLE_DATABASE = "my_pa_enrollment_objects_test"

#: Synthetic throughout. No such path exists and none is opened.
NATIVE_ROOT = "/synthetic/fixtures/scope"

OBSERVED_AT = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)

#: Well formed and bound to no row: the shape passes `validate_identifier` and
#: `record_scope`'s pre-check is what refuses it.
ABSENT_OBJECT = "obj_0123456789abcdef"


def _config(output_buffer: io.StringIO | None = None) -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=output_buffer)


def test_the_enrollment_objects_revision_is_in_the_chain() -> None:
    """Guards the rest of this module: an absent revision would create nothing.

    Deliberately not "is the head", for the reason
    `test_the_audit_revision_is_in_the_chain_on_the_extraction_revision` in
    `test_audit_schema_migration.py` gives: that property is true only until the
    next revision is written, and asserting it would make every later work
    package edit this file.
    """
    script = ScriptDirectory.from_config(_config())
    assert ENROLLMENT_OBJECTS_REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(ENROLLMENT_OBJECTS_REVISION).down_revision == AUDIT_REVISION


def test_the_new_revision_emits_its_ddl_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--sql` has to work with no server: it is how the DDL gets reviewed.

    Every part of the change is asserted by name, because each one is separately
    droppable: a table with neither reference would accept an identifier bound to
    no row — the exact defect this revision exists to close — and a table without
    the composite primary key would take a duplicate on re-enumeration. The
    foreign keys are unnamed in the declaration, so the emitted DDL states them
    as `REFERENCES` clauses and PostgreSQL names them at creation; the names are
    asserted against the server in the database tier below.
    """
    monkeypatch.setenv(f"{ENV_PREFIX}DATABASE_URL", "postgresql+psycopg://nobody@nowhere/nothing")
    buffer = io.StringIO()

    command.upgrade(
        _config(output_buffer=buffer),
        f"{AUDIT_REVISION}:{ENROLLMENT_OBJECTS_REVISION}",
        sql=True,
    )
    emitted = buffer.getvalue()

    assert f"CREATE TABLE {SCHEMA}.enrollment_objects" in emitted
    assert SCOPE_PRIMARY_KEY in emitted, "the composite primary key is the idempotency mechanism"
    assert (
        f"FOREIGN KEY(enrollment_id) REFERENCES {SCHEMA}.enrollments (enrollment_id) "
        "ON DELETE CASCADE" in emitted
    ), "the enrollment reference is not emitted; a scope row could outlive its enrollment"
    assert (
        f"FOREIGN KEY(source_object_id) REFERENCES {SCHEMA}.source_objects (source_object_id) "
        "ON DELETE CASCADE" in emitted
    ), "the object reference is not emitted; an identifier bound to no row would be storable"


@pytest.fixture
def scope_engine(disposable_database: str) -> Iterator[Engine]:
    """A disposable database upgraded to head, disposed afterwards."""
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = :schema AND table_type = 'BASE TABLE'"
                ),
                {"schema": SCHEMA},
            ).scalars()
        )


def _columns(engine: Engine, table: str) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = :table"
                ),
                {"schema": SCHEMA, "table": table},
            ).scalars()
        )


def _constraints(engine: Engine, kind: str) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                text(
                    "SELECT con.conname FROM pg_constraint con "
                    "JOIN pg_namespace n ON n.oid = con.connamespace "
                    "WHERE n.nspname = :schema AND con.contype = :kind"
                ),
                {"schema": SCHEMA, "kind": kind},
            ).scalars()
        )


class Enrolled(NamedTuple):
    """One configured source, one accepted enrollment, and its observed objects."""

    source_id: str
    enrollment_id: str
    object_ids: tuple[str, ...]


def _request(source_id: str, *, scope: EnrollmentScope, key: str) -> EnrollmentRequest:
    return EnrollmentRequest(
        source_id=source_id,
        principal_id=issue_identifier(IdKind.PRINCIPAL),
        purpose=Purpose.BOUNDED_ENROLLMENT,
        scope=scope,
        media_types=("text/markdown",),
        policy_version="mcv-1",
        idempotency_key=key,
        max_items=10,
        max_bytes=4096,
    )


def _enrolled(connection: Connection, *, objects: int = 2, label: str = "one") -> Enrolled:
    """A source, `objects` observed files, and an enrollment naming all of them.

    `label` keeps two calls in one transaction from colliding on the source's
    unique native root or on the enrollment's idempotency key.
    """
    source = register_source(
        connection,
        provider_kind=SourceProviderKind.FIXTURE,
        label=f"Fixture corpus {label}",
        classification=Classification.SYNTHETIC_TEST,
        native_root=f"{NATIVE_ROOT}/{label}",
    )
    observed = [
        observe_object(
            connection,
            source_id=source.source_id,
            native_locator=f"{NATIVE_ROOT}/{label}/note-{index}.md",
            kind=ObjectKind.FILE,
            fingerprint=f"fingerprint-{label}-{index}",
            modified_at=OBSERVED_AT,
            media_type="text/markdown",
            size_bytes=8,
        )
        for index in range(objects)
    ]
    object_ids = tuple(entry.source_object_id for entry in observed)
    accepted = accept_enrollment(
        connection,
        _request(
            source.source_id,
            scope=EnrollmentScope(object_ids=object_ids),
            key=f"enroll-scope-{label}",
        ),
    )
    return Enrolled(
        source_id=source.source_id,
        enrollment_id=accepted.enrollment.enrollment_id,
        object_ids=object_ids,
    )


@pytest.mark.database
def test_the_revision_creates_the_scope_table_and_its_constraints(scope_engine: Engine) -> None:
    """The table exists at head with exactly the columns it declares."""
    assert "enrollment_objects" in _tables(scope_engine)
    assert _columns(scope_engine, "enrollment_objects") == EXPECTED_SCOPE_COLUMNS
    assert SCOPE_PRIMARY_KEY in _constraints(scope_engine, "p")
    assert _constraints(scope_engine, "f") >= SCOPE_FOREIGN_KEYS


@pytest.mark.database
def test_downgrading_this_revision_leaves_the_other_knowledge_tables_alone(
    disposable_database: str,
) -> None:
    """This revision added one table to a schema it did not create.

    Its downgrade therefore removes its own table and not the schema, and not the
    nine tables of evidence the revisions below it own. Reaching it from head
    also unwinds the revisions above it, so their tables go too — which is what
    `TABLES_ABOVE` names.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        before = _tables(engine)
        assert "enrollment_objects" in before

        command.downgrade(_config(), AUDIT_REVISION)

        assert _tables(engine) == before - {"enrollment_objects", *TABLES_ABOVE}
        assert len(_tables(engine)) == 9
        assert not (SCOPE_FOREIGN_KEYS & _constraints(engine, "f"))
        assert SCOPE_PRIMARY_KEY not in _constraints(engine, "p")

        command.upgrade(_config(), "head")
        assert _tables(engine) == before

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_record_scope_stores_one_row_per_named_object(scope_engine: Engine) -> None:
    """The count is the whole point: a silent mismatch would report zero."""
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=3)

        held = record_scope(connection, enrolled.enrollment_id, enrolled.object_ids)

        assert held == 3
        assert enrolled_object_count(connection, enrolled.enrollment_id) == 3
        stored = set(
            connection.execute(
                text(
                    "SELECT source_object_id FROM knowledge.enrollment_objects "
                    "WHERE enrollment_id = :enrollment"
                ),
                {"enrollment": enrolled.enrollment_id},
            ).scalars()
        )
        assert stored == set(enrolled.object_ids)


@pytest.mark.database
def test_recording_the_same_scope_twice_adds_no_row(scope_engine: Engine) -> None:
    """Idempotent by `an_enrollment_holds_an_object_once`, not by convention."""
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=2)

        first = record_scope(connection, enrolled.enrollment_id, enrolled.object_ids)
        second = record_scope(connection, enrolled.enrollment_id, enrolled.object_ids)

        assert first == 2
        assert second == first


@pytest.mark.database
def test_a_partly_overlapping_re_enumeration_adds_only_what_is_new(
    scope_engine: Engine,
) -> None:
    """The conflict clause must skip the held rows without skipping the new one."""
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=3)

        first = record_scope(connection, enrolled.enrollment_id, enrolled.object_ids[:2])
        second = record_scope(connection, enrolled.enrollment_id, enrolled.object_ids)

        assert first == 2
        assert second == 3


@pytest.mark.database
def test_record_scope_refuses_an_empty_set_and_records_a_real_one(
    scope_engine: Engine,
) -> None:
    """An unmeasurable enrollment never exists.

    The refusal is the subject and the control is what makes it mean something:
    the same enrollment, in the same transaction, records a non-empty set and
    counts it. Without the control this test would pass against a `record_scope`
    that refused everything.
    """
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=2)

        with pytest.raises(ValueError):
            record_scope(connection, enrolled.enrollment_id, ())

        assert record_scope(connection, enrolled.enrollment_id, enrolled.object_ids) == 2


@pytest.mark.database
def test_record_scope_refuses_an_object_of_another_source(scope_engine: Engine) -> None:
    """The foreign key proves the object exists, not that it belongs here.

    `other.object_ids[0]` is a real row in `source_objects`, so the foreign key
    admits it. Only the pre-check refuses it, and the control in the same
    transaction shows the enrollment's own objects still record.
    """
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=2, label="one")
        other = _enrolled(connection, objects=1, label="two")

        with pytest.raises(UnknownScopeError):
            record_scope(connection, enrolled.enrollment_id, other.object_ids)

        assert record_scope(connection, enrolled.enrollment_id, enrolled.object_ids) == 2


@pytest.mark.database
def test_record_scope_refuses_an_object_that_was_never_observed(
    scope_engine: Engine,
) -> None:
    """A well-formed identifier bound to no row is refused before the insert."""
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=2)

        with pytest.raises(UnknownScopeError):
            record_scope(connection, enrolled.enrollment_id, (ABSENT_OBJECT,))

        assert record_scope(connection, enrolled.enrollment_id, enrolled.object_ids) == 2


@pytest.mark.database
def test_record_scope_refuses_an_enrollment_that_does_not_exist(
    scope_engine: Engine,
) -> None:
    """No enrollment means no source, so nothing can belong to it."""
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=2)
        absent = issue_identifier(IdKind.ENROLLMENT)

        with pytest.raises(UnknownScopeError):
            record_scope(connection, absent, enrolled.object_ids)

        assert record_scope(connection, enrolled.enrollment_id, enrolled.object_ids) == 2


@pytest.mark.database
def test_the_count_is_scoped_to_one_enrollment(scope_engine: Engine) -> None:
    """Two enrollments, two different non-zero counts.

    The failure this catches is silent: a predicate that dropped the
    `enrollment_id` filter would return the same total for both and nothing
    would raise.
    """
    with scope_engine.begin() as connection:
        first = _enrolled(connection, objects=3, label="one")
        second = _enrolled(connection, objects=1, label="two")

        record_scope(connection, first.enrollment_id, first.object_ids)
        record_scope(connection, second.enrollment_id, second.object_ids)

        assert enrolled_object_count(connection, first.enrollment_id) == 3
        assert enrolled_object_count(connection, second.enrollment_id) == 1


@pytest.mark.database
def test_deleting_an_enrollment_takes_its_scope_rows_with_it(scope_engine: Engine) -> None:
    """`ondelete=CASCADE` on both columns, asserted against the server."""
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=2)
        assert record_scope(connection, enrolled.enrollment_id, enrolled.object_ids) == 2

        connection.execute(
            text("DELETE FROM knowledge.enrollments WHERE enrollment_id = :enrollment"),
            {"enrollment": enrolled.enrollment_id},
        )

        assert enrolled_object_count(connection, enrolled.enrollment_id) == 0


@pytest.mark.database
def test_a_root_that_names_no_observed_object_records_no_scope(scope_engine: Engine) -> None:
    """The root guarantee, at the mechanism that actually holds it.

    There is no foreign key on `enrollments.root_object_id` — declaring one would
    retroactively change what `7e5a1fb93d62` emits — so `accept_enrollment` will
    insert a row naming an unobserved root, and that is asserted here rather than
    left implied. What refuses the enrollment is enumeration: an unobserved root
    resolves to nothing, and both shapes enumeration can hand `record_scope` for
    it are refused, so the accepting transaction rolls back and the enrollment
    does not exist.

    The control is the same request with a root that *was* observed, which
    records a non-empty set through the same call. Without it this test would
    pass against a `record_scope` that refused everything.
    """
    with scope_engine.begin() as connection:
        enrolled = _enrolled(connection, objects=1, label="one")

        observed_root = accept_enrollment(
            connection,
            _request(
                enrolled.source_id,
                scope=EnrollmentScope(root_object_id=enrolled.object_ids[0], depth=1),
                key="enroll-root-observed",
            ),
        )
        assert observed_root.created
        assert observed_root.enrollment.scope.root_object_id == enrolled.object_ids[0]

        absent_root = accept_enrollment(
            connection,
            _request(
                enrolled.source_id,
                scope=EnrollmentScope(root_object_id=ABSENT_OBJECT, depth=1),
                key="enroll-root-absent",
            ),
        )
        assert absent_root.created, "no constraint refuses the row; enumeration is what refuses it"

        # What enumerating an unobserved root can produce, both refused.
        with pytest.raises(UnknownScopeError):
            record_scope(connection, absent_root.enrollment.enrollment_id, (ABSENT_OBJECT,))
        with pytest.raises(ValueError):
            record_scope(connection, absent_root.enrollment.enrollment_id, ())
        assert enrolled_object_count(connection, absent_root.enrollment.enrollment_id) == 0

        # The control: an observed root enumerates and counts.
        held = record_scope(
            connection, observed_root.enrollment.enrollment_id, (enrolled.object_ids[0],)
        )
        assert held == 1


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
