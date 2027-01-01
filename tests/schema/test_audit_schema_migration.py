"""The audit revision round-trips, and the table has nowhere to put a payload.

Three claims, and they are separated because they fail for different reasons.

**The revision is reversible.** Empty to head and head to empty against a
disposable database, which is what `AGENTS.md` section 6 requires of a schema
change, plus one step back to the revision below so that a downgrade of *this*
revision is shown to leave the eight tables it did not create alone.

**The columns are closed.** Every column of `audit_events` is restated here, so
adding one has to be acknowledged in this list. That is the payload claim in the
same form `tests/schema/test_extraction_schema_migration.py` states it for
`quarantine_records`: an audit event records that something was decided and how,
and there must be nowhere in the row for what it was about.

**The constraints are the redaction.** `AuditEvent` already has no field a
payload fits in, but a table is written to by more than one thing over its life —
a later revision, a hand-run statement, a repair script. So the shapes are
asserted against the *server*: a path, a host, a database URL, a credential, and
a query string are each offered to every column that is not a closed enumeration,
and each is refused. That is the difference between redaction as a property of
the schema and redaction as a property of the current writer.

The database is disposable, created and dropped by its fixture, and never the
configured one: `downgrade base` deletes schemas, and pointing that at the
canonical `my_pa` database would destroy the migrated corpus. Every value here is
synthetic; no path exists and none is opened.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from my_pa.bootstrap.settings import ENV_PREFIX
from my_pa.domain.common import identifiers as identifier_module
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import _IDENTIFIER_SUFFIX

ROOT = Path(__file__).resolve().parents[2]

SCHEMA = "knowledge"

AUDIT_REVISION = "9c6b4a18ed72"
EXTRACTION_REVISION = "8b3f5c17d904"

#: Fixed name so a run interrupted before teardown is cleaned up by the next one.
#: Distinct from every other suite's disposable database, so they cannot collide.
DISPOSABLE_DATABASE = "my_pa_audit_test"

#: Every column of `audit_events`, restated. This is the payload claim: a column
#: added here has to be acknowledged in this list, which is the point.
EXPECTED_AUDIT_COLUMNS: Final[frozenset[str]] = frozenset(
    {
        "audit_id",
        "correlation_id",
        "principal_id",
        "capability",
        "purpose",
        "outcome",
        "policy_version",
        "denial_reason",
        "scope_source_id_count",
        "recorded_at",
    }
)

EXPECTED_AUDIT_CHECKS: Final[frozenset[str]] = frozenset(
    {
        "audit_id_is_an_opaque_identifier",
        "correlation_id_is_an_opaque_identifier",
        "principal_id_is_an_opaque_identifier",
        "capability_is_known",
        "purpose_is_known",
        "audit_outcome_is_known",
        "denial_reason_is_known",
        "audit_policy_version_is_a_known_shape",
        "a_denial_records_its_reason_and_nothing_else_does",
        "audit_counts_are_not_negative",
    }
)

#: The tables the revisions *above* this one create, which a downgrade to this
#: revision therefore also removes. Stated explicitly rather than derived, in the
#: style this suite already uses for the same claim: an extra table left behind
#: by any of those downgrades is exactly what these equalities exist to see, and
#: a set computed from the chain would absorb one.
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
        # WP-TUX-01. `de5ec1c65857` adds append-only comments above the
        # extraction plane; name them so a downgrade to EXTRACTION_REVISION
        # does not leave an unnamed table in the equality.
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
        # Phase B's seven, stacked above them: `c7a1f04b9e63` creates the proposal
        # evidence table, `d38e6b2fa715` the three identity-correction tables,
        # and `e5b0c94d7182` the Entity review-decision ledger. A downgrade to
        # the extraction revision unwinds all five, which is what a linear chain
        # means; naming them here keeps the equality below a finding rather than
        # bookkeeping.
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
        # WP-RE-01's Record Event feed.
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
        # Schedule Scenarios S6-2 stacks its eleven.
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
        # ADR-020 stacks the Meeting prep brief version chain.
        "meeting_prep_versions",
        # Communications intelligence WP2 stacks the Meeting provider bindings.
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

WHEN = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)

#: One well-formed row, as keyword parameters. Each refusal below is this row
#: with exactly one field replaced, so a test that fails proves the replacement
#: was refused rather than that the row was malformed to begin with.
GOOD_ROW: Final[dict[str, object]] = {
    "audit_id": "audit_0123456789abcdef",
    "correlation_id": "corr_0123456789abcdef",
    "principal_id": "prn_0123456789abcdef",
    "capability": "sources.list",
    "purpose": "source_inspection",
    "outcome": "allowed",
    "policy_version": "policy-v1",
    "denial_reason": None,
    "scope_source_id_count": 0,
    "recorded_at": WHEN,
}

_INSERT = text(
    "INSERT INTO knowledge.audit_events (audit_id, correlation_id, principal_id, "
    " capability, purpose, outcome, policy_version, denial_reason, "
    " scope_source_id_count, recorded_at) "
    "VALUES (:audit_id, :correlation_id, :principal_id, :capability, :purpose, "
    " :outcome, :policy_version, :denial_reason, :scope_source_id_count, :recorded_at)"
)

#: The five things `AGENTS.md` section 5 and `module-boundaries.md` section 5.6
#: name, as values somebody might try to store. Synthetic: no such path, host,
#: or account exists.
FORBIDDEN_VALUES: Final[tuple[tuple[str, str], ...]] = (
    ("path", "/synthetic/corpus/quarterly-notes.md"),
    ("host", "nas.invalid"),
    ("database_url", "postgresql+psycopg://someone@db.invalid:5432/my_pa"),
    ("credential", "hunter2-not-a-real-secret"),
    ("query", "quarterly revenue review"),
)

#: The columns that are not constrained to a closed enumerated set. These are the
#: ones a free value could otherwise be stored in, so these are the ones the
#: shape constraints have to hold.
UNENUMERATED_COLUMNS: Final[tuple[str, ...]] = (
    "audit_id",
    "correlation_id",
    "principal_id",
    "policy_version",
)


def _config(output_buffer: io.StringIO | None = None) -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=output_buffer)


def test_the_audit_revision_is_in_the_chain_on_the_extraction_revision() -> None:
    """Guards the rest of this module: an absent revision would create nothing.

    Deliberately not "is the head", for the reason
    `test_extraction_schema_migration.py` gives: that property is true only until
    the next revision is written, and asserting it makes every later work package
    edit this file.
    """
    script = ScriptDirectory.from_config(_config())
    assert AUDIT_REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(AUDIT_REVISION).down_revision == EXTRACTION_REVISION


def test_the_restated_identifier_suffix_equals_the_domain_rule() -> None:
    """`tables.py` restates a private domain pattern; this is what pins it.

    The table constrains an identifier column with a POSIX regular expression
    written out in `tables.py`, because the domain's own pattern is private to
    `domain.common.identifiers`. A restatement that drifted would leave the
    server enforcing a different rule from the value object, and the direction
    that matters is the loose one: a server rule wider than the domain's would
    admit exactly the values the constraint exists to refuse.
    """
    domain_pattern = identifier_module._SUFFIX_PATTERN.pattern
    assert domain_pattern == rf"\A{_IDENTIFIER_SUFFIX}\Z", (
        "the suffix rule in tables.py no longer matches the one domain.common.identifiers enforces"
    )


def test_the_offline_ddl_emits_the_audit_table_and_its_constraints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--sql` has to work with no server: it is how the DDL gets reviewed."""
    monkeypatch.setenv(f"{ENV_PREFIX}DATABASE_URL", "postgresql+psycopg://nobody@nowhere/nothing")
    buffer = io.StringIO()
    command.upgrade(
        _config(output_buffer=buffer), f"{EXTRACTION_REVISION}:{AUDIT_REVISION}", sql=True
    )
    emitted = buffer.getvalue()

    assert f"CREATE TABLE {SCHEMA}.audit_events" in emitted
    for constraint in EXPECTED_AUDIT_CHECKS:
        assert constraint in emitted, f"{constraint} is not in the emitted DDL"
    assert "FOREIGN KEY" not in emitted, (
        "audit_events declared a foreign key. It commits before the work it "
        "describes, so a reference to that work would make its durability "
        "depend on the durability of the thing it exists to outlive."
    )


@pytest.fixture
def audit_engine(disposable_database: str) -> Iterator[Engine]:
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


def _checks(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                text(
                    "SELECT con.conname FROM pg_constraint con "
                    "JOIN pg_namespace n ON n.oid = con.connamespace "
                    "WHERE n.nspname = :schema AND con.contype = 'c'"
                ),
                {"schema": SCHEMA},
            ).scalars()
        )


@pytest.mark.database
def test_the_audit_revision_runs_empty_to_head_and_head_to_empty(
    disposable_database: str,
) -> None:
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")

        assert "audit_events" in _tables(engine)
        assert _checks(engine) >= EXPECTED_AUDIT_CHECKS

        command.downgrade(_config(), "base")

        with engine.connect() as connection:
            remaining = set(connection.execute(text("SELECT nspname FROM pg_namespace")).scalars())
        assert SCHEMA not in remaining
    finally:
        engine.dispose()


@pytest.mark.database
def test_downgrading_this_revision_leaves_the_other_knowledge_tables_alone(
    disposable_database: str,
) -> None:
    """This revision added one table to a schema it did not create.

    Its downgrade therefore removes tables and not the schema, and not the eight
    rows of evidence the revisions below the extraction revision own.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        before = _tables(engine)

        command.downgrade(_config(), EXTRACTION_REVISION)

        # Downgrading to the extraction revision unwinds every revision above it
        # and drops every table they added. Stated as an equality against an
        # explicit set rather than a subset: an extra table left behind by any of
        # those downgrades is exactly what this test exists to see.
        assert _tables(engine) == before - {
            "audit_events",
            "enrollment_objects",
            *TABLES_ABOVE,
        }
        assert len(_tables(engine)) == 8

        command.upgrade(_config(), "head")
        assert _tables(engine) == before

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_an_audit_row_has_nowhere_to_put_a_payload(audit_engine: Engine) -> None:
    """The structural half of section 11, asserted against the server."""
    assert _columns(audit_engine, "audit_events") == EXPECTED_AUDIT_COLUMNS


@pytest.mark.database
def test_the_reference_row_is_accepted(audit_engine: Engine) -> None:
    """Positive control. Without it every refusal below could be the row itself."""
    with audit_engine.begin() as connection:
        connection.execute(_INSERT, GOOD_ROW)
        stored = connection.execute(
            text("SELECT count(*) FROM knowledge.audit_events")
        ).scalar_one()
    assert stored == 1


@pytest.mark.database
@pytest.mark.parametrize("column", UNENUMERATED_COLUMNS)
@pytest.mark.parametrize(("kind", "value"), FORBIDDEN_VALUES, ids=lambda v: str(v)[:24])
def test_no_unenumerated_column_accepts_a_path_host_url_credential_or_query(
    audit_engine: Engine, column: str, kind: str, value: str
) -> None:
    """`AGENTS.md` section 5, as a constraint rather than as a convention.

    Every column that is not a closed enumeration is offered each of the five
    forbidden value classes, and each is refused by the server. This is what makes
    the redaction a property of the schema: `AuditEvent` cannot carry one of these
    today, and this is what stops a later writer from storing one anyway.
    """
    row = {**GOOD_ROW, column: value}
    with pytest.raises(IntegrityError), audit_engine.begin() as connection:
        connection.execute(_INSERT, row)


@pytest.mark.database
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("capability", "sources.delete"),
        ("purpose", "whatever_the_caller_said"),
        ("outcome", "probably_fine"),
        ("denial_reason", "because_i_said_so"),
    ],
)
def test_an_enumerated_column_refuses_a_value_outside_its_closed_set(
    audit_engine: Engine, column: str, value: str
) -> None:
    row = {**GOOD_ROW, column: value}
    if column == "denial_reason":
        row["outcome"] = "denied"
    with pytest.raises(IntegrityError), audit_engine.begin() as connection:
        connection.execute(_INSERT, row)


@pytest.mark.database
@pytest.mark.parametrize(
    ("outcome", "reason"),
    [("denied", None), ("allowed", "scope_not_authorized"), ("failed", "scope_not_authorized")],
    ids=["denial_without_a_reason", "allowed_with_a_reason", "failed_with_a_reason"],
)
def test_only_a_denial_records_a_denial_reason(
    audit_engine: Engine, outcome: str, reason: str | None
) -> None:
    """The rule `AuditEvent.__post_init__` enforces, restated where a hand-run
    statement also meets it.

    A denial with no reason records that authority was insufficient without
    recording why; a non-denial with one attributes a refusal to a request that
    was not refused.
    """
    row = {**GOOD_ROW, "outcome": outcome, "denial_reason": reason}
    with pytest.raises(IntegrityError), audit_engine.begin() as connection:
        connection.execute(_INSERT, row)


@pytest.mark.database
def test_a_negative_count_is_refused(audit_engine: Engine) -> None:
    """`scope_source_id_count` is the only count stored, because it is the only
    one anything writes. `AuditEvent` also carries `item_count` and
    `duration_ms`; nothing sets either, so a column for them would be a
    permanently zero value indistinguishable from a measured one.
    """
    with pytest.raises(IntegrityError), audit_engine.begin() as connection:
        connection.execute(_INSERT, {**GOOD_ROW, "scope_source_id_count": -1})


@pytest.mark.database
def test_an_audit_id_is_recorded_once(audit_engine: Engine) -> None:
    """Append-only, and the primary key is what makes a re-record a refusal.

    An audit event is issued one identifier by the layer that builds it, so a
    second row under the same identifier would be one decision recorded twice.
    """
    with pytest.raises(IntegrityError), audit_engine.begin() as connection:
        connection.execute(_INSERT, GOOD_ROW)
        connection.execute(_INSERT, GOOD_ROW)


def test_the_forbidden_values_are_actually_forbidden_shapes() -> None:
    """Guard the fixtures: a "path" that happened to be a valid identifier
    suffix would make every refusal above pass for the wrong reason.

    Each planted value has to violate the shape, so the refusal is evidence about
    the constraint rather than about the fixture.
    """
    shape = re.compile(rf"\A(?:audit|corr|prn)_{_IDENTIFIER_SUFFIX}\Z")
    for kind, value in FORBIDDEN_VALUES:
        assert not shape.fullmatch(value), f"the planted {kind} is a well-formed identifier"
        assert not re.fullmatch(r"policy-v[0-9]{1,4}", value), (
            f"the planted {kind} is a well-formed policy version"
        )


def test_every_forbidden_class_named_by_policy_is_planted() -> None:
    """The five classes `AGENTS.md` section 5 names, each present as a fixture.

    Without this the parametrisation could quietly shrink to one value and the
    suite would still be green.
    """
    assert {kind for kind, _ in FORBIDDEN_VALUES} == {
        "path",
        "host",
        "database_url",
        "credential",
        "query",
    }
    assert len(UNENUMERATED_COLUMNS) == 4


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
