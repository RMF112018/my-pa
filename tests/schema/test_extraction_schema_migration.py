"""The extraction revision round-trips, and no revision creates more than it names.

Two claims live here, and the second is the reason the first can be trusted.

The **structural guard** is `test_each_revision_creates_exactly_the_tables_it_declares`.
Most `knowledge` table declarations use the shared `MetaData` in
`my_pa.infrastructure.persistence.tables`. The LMO tables have separate
narrow metadata. A
revision that called `create_all(bind)` without naming its tables would create
whatever that module happens to declare *now*, so declaring a new table would
silently change what an already-landed revision does and the revision would stop
being a record of what was applied. That is not hypothetical: it is what the
knowledge revision did before this work package pinned it. The guard compares the
DDL each revision actually emits against a list restated here, so removing a pin
turns the suite red instead of quietly widening history.

The **table and constraint names are restated**, not imported, following the same
discipline as `tests/schema/test_foundation_migration.py`: a test that imports the
list it is checking proves only that a loop ran.

Every database test runs against a disposable database created and dropped by its
fixture, never against the configured one. `downgrade base` deletes schemas, and
pointing that at the canonical `my_pa` database would destroy the migrated
corpus. Nothing here reads the legacy SQLite source, and every value inserted is
synthetic — the "documents" below are two sentences written for this file.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, NamedTuple

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, Connection, Engine, text
from sqlalchemy.exc import IntegrityError

from my_pa.bootstrap.settings import ENV_PREFIX
from my_pa.domain.common.classification import Classification
from my_pa.domain.common.coverage import CoverageState
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.extraction.coverage import LimitationReason, SnapshotState
from my_pa.domain.extraction.quarantine import QuarantineReason, QuarantineReviewState
from my_pa.domain.extraction.text import ExtractionOutcome, ExtractionStatus, extract_text
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.enrollment import EnrollmentRequest, EnrollmentScope
from my_pa.domain.source.provider import ObjectKind
from my_pa.domain.source.registry import SourceProviderKind, issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.constraint_local_model_owner import _GRANTS, _SEALS
from my_pa.infrastructure.persistence.enrollment import accept_enrollment, record_scope
from my_pa.infrastructure.persistence.extraction import (
    UnauthorizedObjectError,
    coverage_for,
    quarantine_object,
    record_limitation,
    record_outcome,
)
from my_pa.infrastructure.persistence.knowledge import pending_objects
from my_pa.infrastructure.persistence.local_model_admission import _REQUESTS
from my_pa.infrastructure.persistence.local_model_execution_receipts import _RECEIPTS
from my_pa.infrastructure.persistence.registry import observe_object, register_source
from my_pa.infrastructure.persistence.tables import METADATA, extractions

ROOT = Path(__file__).resolve().parents[2]

EXPECTED_SCHEMA = "knowledge"

#: Restated, not imported. The knowledge revision's five, this revision's three,
#: the audit revision's one, the enrollment-objects revision's one, the capture
#: revision's five, the proposal revision's seven, WP-12C's three, and WP-06's
#: seven, each against the revision that must create them and no other.
KNOWLEDGE_TABLES_BY_REVISION: Final[dict[str, frozenset[str]]] = {
    "7e5a1fb93d62": frozenset(
        {
            "sources",
            "source_objects",
            "source_object_versions",
            "enrollments",
            "jobs",
        }
    ),
    "8b3f5c17d904": frozenset(
        {
            "extractions",
            "quarantine_records",
            "coverage_limitations",
        }
    ),
    "9c6b4a18ed72": frozenset({"audit_events"}),
    "af3d35efb9c0": frozenset({"enrollment_objects"}),
    "1a4c9e77b2d5": frozenset(
        {
            "captures",
            "capture_versions",
            "capture_receipts",
            "capture_submissions",
            "capture_jobs",
        }
    ),
    "2b7e9f4c1a83": frozenset(
        {
            "capture_processing_text",
            "capture_stage_results",
            "capture_spans",
            "capture_proposals",
            "capture_proposal_spans",
            "capture_classifications",
            "capture_entity_mentions",
        }
    ),
    "3c8f1e2a5b74": frozenset(
        {
            "capture_review_cases",
            "capture_review_decisions",
            "capture_assertions",
            "capture_assertion_spans",
            "capture_promotion_receipts",
            "capture_context_links",
            "capture_conversations",
        }
    ),
    "7f2a9d6c4e18": frozenset(
        {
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
        }
    ),
    "8c4d1e7a2b90": frozenset(
        {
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
        }
    ),
    "9d5e2f7b4c61": frozenset(
        {
            "native_admission_authorities",
            "native_preflight_observations",
            "native_source_review_routes",
        }
    ),
    "d2e3f4a5b6c7": frozenset(
        {
            "situations",
            "frames",
            "traces",
            "projects",
            "project_situations",
            "relationship_events",
            "pulse_items",
        }
    ),
    # WP-10's registered remote capture client. One table, created in raw SQL by
    # a revision that imports no declaration — `d2e3f4a5b6c7`'s shape — and
    # declared here so the structural guard covers it exactly as it covers a
    # revision that copies the declaration.
    "7a1e5f3c9d24": frozenset({"capture_clients"}),
    # WP-11's continuity objects and the one append-only record that carries
    # their lifecycle and their associations. Raw SQL again, and declared here
    # for the same reason.
    "8f2b6c4d1a37": frozenset(
        {
            "commitments",
            "decisions",
            "tasks",
            "continuity_lifecycle_events",
        }
    ),
    # WP-27's managed-document plane: the product's own write plane, and the
    # first tables in this schema whose rows name bytes on a filesystem.
    "4c7b2e91d8a5": frozenset(
        {
            "managed_documents",
            "managed_document_versions",
            "managed_document_submissions",
            "managed_document_receipts",
            "managed_document_lifecycle_events",
        }
    ),
    "91d7b3e5a204": frozenset(
        {
            "goodnotes_pages",
            "goodnotes_page_versions",
            "goodnotes_region_proposals",
            "goodnotes_review_decisions",
            "goodnotes_reconciliation_receipts",
        }
    ),
    "b4e8d2c7a613": frozenset({"worker_heartbeats"}),
    "a9e4c7b2d610": frozenset({"native_apple_bridge_credentials", "native_apple_read_grants"}),
    "7c2e9b4a1d80": frozenset({"continuity_authoring_submissions"}),
    # WP-TM-01's task-management foundation: `tasks` itself is extended, not
    # created, so it stays out of this dict; these two satellite tables are what
    # `3d7a2a3e8277` creates.
    "3d7a2a3e8277": frozenset({"task_recurrences", "task_history"}),
    # WP-TM-05: append-only mutation receipts. The table landed on main with the
    # Commitment/Task/Follow-Up revision; the structural guard must name it.
    "a1c9e6f2b834": frozenset({"commitment_history"}),
    "9b2d5f8c3e01": frozenset({"context_runs", "context_run_items"}),
    "c6f1a8d3e204": frozenset({"context_preference_events", "context_preference_current"}),
    "f8c3a1e6b247": frozenset(
        {
            "goodnotes_notebooks",
            "goodnotes_notebook_paths",
            "goodnotes_source_snapshots",
            "goodnotes_logical_pages",
            "goodnotes_page_positions",
            "goodnotes_ingestion_runs",
        }
    ),
    "c9e2b6a4d813": frozenset(
        {
            "goodnotes_notes",
            "goodnotes_note_occurrences",
            "goodnotes_note_revisions",
            "goodnotes_note_links",
            "goodnotes_run_note_changes",
        }
    ),
    "d7e1a4c8b926": frozenset({"goodnotes_semantic_proposals"}),
    "e8c1b5a7d204": frozenset({"goodnotes_entity_associations", "goodnotes_delivery_receipts"}),
    "c3e9a7f1b204": frozenset(),
    "a4d9c2e7b815": frozenset({"goodnotes_ingestion_run_stages", "goodnotes_page_rasters"}),
    "b7f2c9e4a618": frozenset(),
    "d9c4e1a7b628": frozenset(),
    "f4c1a8e6b205": frozenset({"goodnotes_delivery_attempts"}),
    "e9b2c4d7a150": frozenset(
        {
            "intelligence_cycle_runs",
            "intelligence_producer_runs",
            "intelligence_artifacts",
            "intelligence_commit_receipts",
            "intelligence_pipeline_dependencies",
            "intelligence_provenance_refs",
        }
    ),
    "a4d9e7c2b615": frozenset({"task_bulk_operations"}),
    # WP-RI-01's relationship-intelligence entity plane: the entity itself, the
    # external identifiers it is known by, its assignments, and the relationships
    # between entities.
    "9def3c2e63bb": frozenset(
        {
            "entities",
            "entity_external_identifiers",
            "entity_assignments",
            "entity_relationships",
        }
    ),
    # WP-RI-03: the entity alias table, so exact resolution can match on the
    # name forms an entity is actually referred to by.
    "b7f4d1a92c36": frozenset({"entity_aliases"}),
    # WP-RI-06's entity governance records: what a source said, what something
    # wants to change, and the lineage an accepted merge leaves behind. The
    # revision between this one and `b7f4d1a92c36` — `c1a7e4b93d58` — creates no
    # table at all, so it is absent here rather than pinned to an empty set, and
    # `.get(revision, frozenset())` below reads absence as "creates nothing".
    "d2b8f5c04e71": frozenset(
        {
            "entity_observations",
            "entity_proposals",
            "entity_merge_records",
        }
    ),
    # WP-29's Relationship Memory plane: the mutable pointer row, its immutable
    # version ledger, the submission receipts idempotency is read from, the
    # context and evidence links a version carries, the proposal plane a review
    # promotes from, and the append-only decision ledger. Eight tables in one
    # revision because `relationship_memories` and `relationship_memory_versions`
    # are mutually dependent — the pointer names its current version and the
    # version names its memory — so neither can be created in a revision the
    # other is absent from.
    "f1c6b904a2d7": frozenset(
        {
            "relationship_memories",
            "relationship_memory_versions",
            "relationship_memory_submissions",
            "relationship_memory_context_links",
            "relationship_memory_evidence_links",
            "relationship_memory_proposals",
            "relationship_memory_proposal_evidence",
            "relationship_memory_review_decisions",
        }
    ),
    # WP-RI-A-01's entity lifecycle ledgers: the ordinary mutation ledger, the
    # fact-to-evidence bindings, and the append-only resolution decisions. The
    # same revision widens six existing entity tables, which this map does not
    # read -- it names tables a revision *creates*.
    "2fe4e13fb449": frozenset(
        {
            "entity_mutation_events",
            "entity_fact_evidence_links",
            "entity_resolution_decisions",
        }
    ),
    # `WP-RI-B-05`'s proposal evidence table. The same revision widens
    # `entity_proposals` from six kinds to seventeen and adds thirteen columns to
    # it, which this map does not read -- it names tables a revision *creates*.
    "c7a1f04b9e63": frozenset({"entity_proposal_evidence_links"}),
    # `WP-RI-B-06`'s identity-correction ledger: the expiring preview binding, the
    # operation row that goes `in_progress` to `completed`, and the append-only
    # effect ledger `WP-07` will have to read to invert a governed merge.
    "d38e6b2fa715": frozenset(
        {
            "entity_identity_previews",
            "entity_identity_operations",
            "entity_identity_effects",
        }
    ),
    # `WP-RI-B-05`'s Entity review decision ledger, the sibling of
    # `capture_review_decisions` and `relationship_memory_review_decisions` on the
    # one canonical Review plane.
    "e5b0c94d7182": frozenset({"entity_proposal_review_decisions"}),
    "3d07af4dc513": frozenset(
        {"relationship_write_requests", "relationship_write_request_evidence"}
    ),
    "8e1c4a7b2d90": frozenset(
        {
            "entity_reenrichment_work",
            "entity_reenrichment_subjects",
            "entity_reenrichment_version_watermarks",
        }
    ),
    # `WP-RI-06`'s identity-ambiguity pair: what a merge preview could not decide,
    # and what the operator chose about each on the operation that carried the
    # choice out. The same revision adds `entity_reenrichment_work.limitations`
    # and widens three frozen CHECKs, which this map does not read -- it names
    # tables a revision *creates*.
    "b727e870d45e": frozenset(
        {
            "entity_identity_preview_ambiguities",
            "entity_identity_ambiguity_settlements",
        }
    ),
    # `a1f7d3c85e40` and `b64e29a0f7c1` create no table: the first widens two
    # frozen disposition CHECKs and the second widens the two `audit_events`
    # vocabularies. They are absent from this map rather than mapped to an empty
    # set, because this map's keys are the revisions that create something.
    # `7e114f822af2` (RI-ENT-WP-02): the typed-name and organization-profile
    # pair, additive on `b727e870d45e` and creating nothing else.
    "7e114f822af2": frozenset(
        {
            "entity_names",
            "entity_organization_profiles",
        }
    ),
    # `441b071bf37b` (RI-ENT-WP-03): the address and communication-method
    # pair, additive on `7e114f822af2` and creating nothing else.
    "441b071bf37b": frozenset(
        {
            "entity_addresses",
            "entity_communication_methods",
        }
    ),
    # `f5b06925857e` (RI-ENT-WP-04): the project-participation table and its
    # two global role/discipline taxonomies, additive on `441b071bf37b` and
    # creating nothing else.
    "f5b06925857e": frozenset(
        {
            "entity_project_participations",
            "entity_role_types",
            "entity_discipline_types",
        }
    ),
    # `17149a48fa30` (RI-ENT-WP-05): the person-organization affiliation
    # table, additive on `f5b06925857e` and creating nothing else.
    "17149a48fa30": frozenset(
        {
            "entity_person_organization_affiliations",
        }
    ),
    # `8dc3619891bb` (RI-ENT-WP-06a): the global relationship-type taxonomy,
    # additive on `17149a48fa30` and creating nothing else. Closes
    # `ENTITY-REL-001`; the same revision also swaps
    # `entity_relationships.relationship_type`'s CHECK for a foreign key into
    # this table, which alters an existing column's constraint but creates no
    # additional `knowledge` table.
    "8dc3619891bb": frozenset(
        {
            "entity_relationship_types",
        }
    ),
    # `1cda4d536268` (RI-ENT-WP-07): the assertion and assertion-evidence
    # tables, additive on `9a3f6c1e8d24` (which itself creates no `knowledge`
    # table -- it only widens three CHECK constraints, and so carries no
    # entry here) and creating nothing else. Closes `ENTITY-PROVENANCE-001`
    # for the six WP-02-WP-06 record families.
    "1cda4d536268": frozenset(
        {
            "entity_assertions",
            "entity_assertion_evidence",
        }
    ),
    # GoodNotes completion's Principal/client pull plane and durable semantic
    # Review ledger, additive on the post-RI head and creating nothing else.
    "6a2f9d1c4b80": frozenset(
        {
            "goodnotes_pull_sessions",
            "goodnotes_pull_claims",
            "goodnotes_pull_assignments",
            "goodnotes_pull_completions",
            "goodnotes_semantic_review_decisions",
        }
    ),
    # UI-IMP-WP17: Principal-partitioned canvas overlay, additive on the
    # GoodNotes pull head and creating nothing else.
    "d4e8b1c7a902": frozenset(
        {
            "canvas_workspaces",
        }
    ),
    "a4d8e31b2c90": frozenset({"goodnotes_semantic_promotion_receipts"}),
    "e8f2a6c9d104": frozenset(),
    # PC-CM-IMP-WP02's Constraint-management plane: the record, its categories
    # and project settings, the revision and receipt ledgers, party rows on
    # both, relationship and evidence links, and the four workbook-sync tables.
    "2774329487be": frozenset(
        {
            "constraint_project_settings",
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
        }
    ),
    "a1c9e4b72f80": frozenset(),
    "b8e4d6f20a11": frozenset(
        {
            "constraint_sync_legacy_unbound_conflicts",
            "constraint_sync_run_items",
            "constraint_sync_resolution_history",
        }
    ),
    "c1a8e4d70b29": frozenset({"capture_labels"}),
    "de5ec1c65857": frozenset({"task_comments"}),
    "9f2c8a1d4e70": frozenset({"project_entity_links"}),
    "b3e9d7a41c25": frozenset(),
    "c4f1a8e52d90": frozenset({"project_history"}),
    "e6a4c2f91b73": frozenset({"constraint_project_settings_history"}),
    # WP-MTG-04's Meeting records plane: series, occurrences, attendee and
    # attachment relations, the two receipt ledgers, note versions and the
    # write-request arbitration ledger.
    "7d9a450dfd07": frozenset(
        {
            "meeting_series",
            "meetings",
            "meeting_attendees",
            "meeting_attachments",
            "meeting_history",
            "meeting_note_versions",
            "meeting_series_history",
            "meeting_write_requests",
        }
    ),
    # WP-RE-01's Record Event feed: the per-Principal allocator row and the
    # append-only feed.
    "1d9b248e7f83": frozenset({"record_event_sequences", "record_events"}),
    # CRL-WP-03's Capture root lifecycle: the append-only events and receipts.
    "0641c354ca85": frozenset({"capture_lifecycle_events", "capture_lifecycle_receipts"}),
    # KLP-WP-02's Knowledge Assertion layer: the fourteen `knowledge_*` tables.
    "6734f039f7a6": frozenset(
        {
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
        }
    ),
    # The Intelligence report type registry: one per-Principal table.
    "a591b81f10a2": frozenset({"intelligence_report_types"}),
    # Record lineage S1 (ADR-015): Issue revisions, Issue-Project membership
    # events, evidence anchors, link roots, revisions, revision evidence and
    # heads, and the write-request ledger.
    "264310e0416a": frozenset(
        {
            "lineage_evidence_anchors",
            "issue_revisions",
            "issue_project_membership_events",
            "record_links",
            "record_link_revisions",
            "record_link_revision_evidence",
            "record_link_heads",
            "lineage_write_requests",
        }
    ),
    # Record lineage S2 (ADR-015): Issue closure evidence, the responsibility
    # handoff ledger and a composite request's links.
    "d020b532ad7d": frozenset(
        {
            "issue_revision_evidence",
            "issue_responsibility_events",
            "lineage_write_request_links",
        }
    ),
    # Record lineage S3 (ADR-015): the knowledge clock, handoff corrections and
    # the backfill dry-run ledger.
    "6f1476b8da52": frozenset(
        {
            "lineage_commit_sequences",
            "lineage_commit_marks",
            "issue_responsibility_corrections",
            "lineage_backfill_runs",
            "lineage_backfill_items",
        }
    ),
    # Record lineage S4 (ADR-015): the immutable Intelligence report manifest.
    "c5260943d933": frozenset({"intelligence_artifact_manifests"}),
    # CPM Workbench S5b-1: the Schedule foundation (R2 WP-01).
    "6c2306330ceb": frozenset(
        {
            "schedule_series",
            "schedule_publications",
            "schedule_activities",
            "schedule_jobs",
            "schedule_parser_runs",
            "schedule_rows",
            "schedule_import_issues",
        }
    ),
    # Schedule Scenarios S6-2: the scenario and baseline plane (revision A).
    "2a90f91dd786": frozenset(
        {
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
        }
    ),
    # Reports Modernization WP01: the general report plane.
    "4c37731671fc": frozenset(
        {
            "report_content_objects",
            "report_roots",
            "report_versions",
            "report_version_manifests",
            "report_associations",
            "report_lifecycle_events",
            "report_receipts",
            "report_transfer_sessions",
            # WP06: the transfer chunk ledger.
            "report_transfer_chunks",
            # WP05b: the hold ledger and the retention policy history.
            "report_hold_events",
            "report_retention_policy_events",
        }
    ),
    # Files workspace WP4: the files plane (tickets, preimages, trash, receipts).
    "640aaacc78e8": frozenset(
        {
            "file_workspace_transfers",
            "file_workspace_versions",
            "file_workspace_trash",
            "file_workspace_receipts",
        }
    ),
    # ADR-020: the Meeting prep brief version chain.
    "4d1069a7d84f": frozenset({"meeting_prep_versions"}),
    # Communications intelligence WP2: the Meeting provider bindings.
    "6418b57081c3": frozenset({"meeting_series_provider_bindings", "meeting_provider_bindings"}),
    # Communications intelligence WP3a: the ingestion lifecycle and the communications tables.
    "52a829ef718a": frozenset(
        {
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
        }
    ),
    # Communications intelligence WP3b: meeting sync staging and reconciliation.
    "61fafdfd2986": frozenset(
        {
            "meeting_sync_publications",
            "meeting_sync_events",
            "meeting_provider_review_marks",
            "meeting_provider_reconciliation_passes",
            "meeting_provider_key_tombstones",
        }
    ),
    # Project reports WP3P: raw exports, derivations and bindings.
    "0d4e247d03cb": frozenset(
        {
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
        }
    ),
    # P6 XER import S7-2: the snapshot, capture chain and per-run P6 tables.
    "d8383150cf72": frozenset(
        {
            "schedule_p6_snapshots",
            "schedule_p6_capture_events",
            "schedule_p6_projects",
            "schedule_p6_wbs",
            "schedule_p6_activities",
            "schedule_p6_relationships",
            "schedule_p6_calendars",
            "schedule_p6_field_values",
            "schedule_p6_observed_fields",
        }
    ),
    "7f4d9ac28631": frozenset({"smoke_fixture_retirements"}),
    # Communications WP-MS1: the collector 2.1 signals and their passes.
    "dfbe616e7ccd": frozenset({"communication_observation_signals", "communication_signal_passes"}),
    # Communications WP-MS2: the mail status projection.
    "4c1d7e0b9a52": frozenset(
        {
            "communication_status_messages",
            "communication_status_conversations",
            "communication_status_state",
        }
    ),
    # Communications WP-MS3: the mail status override events.
    "e8c38d87a8c4": frozenset({"communication_status_override_events"}),
    # WP-CEREF: the constraint external reference pairings.
    "5c2d8e91a4b7": frozenset({"constraint_external_refs"}),
    # WP-CSIG: the constraint signals and their scans.
    "b17c9e04a2f6": frozenset({"constraint_signals", "constraint_signal_scans"}),
    # PREPLOOP WP1: the Meeting transcripts and record-ready pairs.
    "7e4b1c9d2a60": frozenset({"meeting_transcripts", "meeting_record_ready_pairs"}),
    "d6e0505b3e2e": frozenset({"embedding_chunks"}),
    "c4a8e2f7d913": frozenset({"meeting_notebook_deliveries"}),
    # WP-LMR-3: the semantic constraint signal scans.
    "52622d5f6336": frozenset({"constraint_semantic_scans"}),
    # WP-SUS-1: the standup list snapshots and their items.
    "361d8c179150": frozenset({"standup_list_snapshots", "standup_items"}),
    # WP-SUS-2: the standup signal runs and their signals.
    "cbec1fa7014e": frozenset({"standup_signal_runs", "standup_signals"}),
    # PREPLOOP WP2/WP3: prep plans, runs, items and the extraction ledger.
    "9f3c7d2e5a18": frozenset({"prep_plans", "prep_runs", "prep_items", "prep_extractions"}),
    # PREPLOOP WP4: prep grades, reviewer leases, rulings and grading failures.
    "4b8e1d6c2f90": frozenset(
        {"prep_grades", "prep_review_leases", "prep_review_rulings", "prep_grading_failures"}
    ),
    # WP-ELR-1: the source entity links and their per-source states.
    "a7e2c4b19d36": frozenset({"source_entity_links", "source_entity_link_states"}),
    # PREPLOOP WP5/WP6: gap searches and reports, lessons and lesson events.
    "5c1e7a9d3b42": frozenset(
        {"prep_gap_searches", "prep_gap_reports", "prep_lessons", "prep_lesson_events"}
    ),
    # WP-RMNT-1: the notebook reads, their pages and transcriptions.
    "e3b7a1c95d20": frozenset(
        {
            "meeting_notebook_reads",
            "meeting_notebook_read_pages",
            "meeting_notebook_transcriptions",
        }
    ),
    # WP-RMNT-2: what my-pa wrote into each notebook.
    "b5d9f3a7c218": frozenset({"meeting_notebook_writes"}),
    # SCI-EB: the daily report notebook ledger.
    "5f0c8d2b7a61": frozenset({"report_notebook_deliveries"}),
    # WP-PDI-1: the Project Document Intelligence admission catalog.
    "02b6d8252972": frozenset(
        {
            "project_document_registrations",
            "project_document_kind_states",
            "project_document_admissions",
            "project_document_heads",
            "project_document_observations",
            "project_document_items",
            "project_document_enrichment_rows",
            "project_document_current",
        }
    ),
    # WP-PDI-2: the CONTENT evidence catalog.
    "b6f5f28938dd": frozenset(
        {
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
        }
    ),  # WP-PDI-9: the NAS mirror registration, observations and bindings.
    "2f7152aa90da": frozenset(
        {
            "project_document_mirror_roots",
            "project_document_mirror_root_states",
            "project_document_mirror_receipt_rows",
            "project_document_mirror_observations",
            "project_document_mirror_bindings",
        }
    ),  # WP-PDI-10: the native extraction queue, attempts and staged passages.
    "6a1d0c3e9b47": frozenset(
        {
            "project_document_extraction_jobs",
            "project_document_extraction_attempts",
            "project_document_extraction_passages",
        }
    ),
    "bc08c11179a0": frozenset({"local_model_admission_requests", "local_model_execution_receipts"}),
    # WP-MPL: the mail project links and their sweep cursor.
    "5d3a9c7e1b42": frozenset(
        {"communication_project_links", "communication_project_link_cursors"}
    ),
    # WP-PDI-11: the native classification queue, attempts and values.
    "8e4b2d7c1f35": frozenset(
        {
            "project_document_classification_jobs",
            "project_document_classification_attempts",
            "project_document_classification_values",
        }
    ),
    "2b90b55ba8a4": frozenset(
        {"constraint_review_local_grants", "constraint_review_advisory_seals"}
    ),
    # WP-PDI-12: the native CONTENT writer's claim, build records and generations.
    "9c2e7a4d1b58": frozenset(
        {
            "project_document_content_writer_states",
            "project_document_content_writer_items",
            "project_document_content_writer_generations",
        }
    ),
    # WP-PDI-4: the passage semantic index's per-project state.
    "5d8b1f3a6c92": frozenset({"project_document_semantic_states"}),
    # SCI-WP03 slice 2: the derived situation ledger (ADR-025 decision 4).
    "7a4c2e9b5d13": frozenset(
        {"sci_situation_roots", "sci_situation_revisions", "sci_situation_dispositions"}
    ),
    # WP-PDI-5: document families, typed relations and their per-project state.
    "b7e3c1a9d4f2": frozenset(
        {
            "project_document_relations",
            "project_document_family_members",
            "project_document_relation_states",
        }
    ),
    # WP-PDI-14: the append-only project association and authority records.
    "9c4e2a7f1b3d": frozenset({"project_document_associations"}),
    # WP-PDI-20: resumable page-range extraction checkpoints.
    "a4c7e2b9d150": frozenset({"project_document_extraction_checkpoints"}),
    # BWFP WP2 (provisional revision): the file publication ledger.
    "b1d4d3c449c9": frozenset(
        {
            "file_publications",
            "file_publication_parents",
            "file_publication_items",
            "file_publication_issuances",
            "file_publication_attempts",
            "file_publication_outbox",
            "file_publication_reservations",
        }
    ),
    # BWFP WP6: what a status cursor still shows.
    "4e8d21b7c06f": frozenset({"file_publication_snapshots"}),
    # BWFP WP7: who may watch a publication.
    "3013c0589d52": frozenset({"file_publication_observers"}),
    # EIX-1: whole-document enrichment (jobs, per-chunk notes, grounded key facts).
    "c7e4a1d9b263": frozenset(
        {"pdi_enrichment_jobs", "pdi_enrichment_chunks", "pdi_enrichment_facts"}
    ),
    # MPI-DDEP D2: the prep job ledger.
    "9ec464fbffaa": frozenset({"prep_dispatch_jobs"}),
    # MPI-DDEP D3 R02B: the notebook edition ledger.
    "a3d07c5e91b4": frozenset({"meeting_notebook_editions"}),
    # MPI-DDEP 07: what is held of an older notebook, and the outbox of the notices.
    "d6f2b18e4a07": frozenset({"meeting_notebook_holds", "meeting_notebook_notices"}),
    # MPI-DDEP 07: what one attempt may write as a prep, what it wrote, and the commit lock.
    "e5a1c93d7f20": frozenset({"prep_write_orders", "prep_write_receipts", "prep_commit_locks"}),
    # MPI-DDEP 07: the prep worker's stages and the stores of the research roles.
    "f0b7d24c8e16": frozenset(
        {
            "prep_worker_runs",
            "prep_research_attempts",
            "prep_research_returns",
            "prep_research_earlier",
            "research_role_members",
            "research_records",
        }
    ),
    # MPI-DDEP 07: what watches the prep service.
    "1a6e9f3b5c48": frozenset(
        {
            "prep_service_heartbeats",
            "prep_service_alerts",
            "prep_notice_inbox",
            "prep_enrollment_checks",
            "notebook_upload_attempts",
        }
    ),
    # MPI-DDEP 08: the exchange with the researchers and the synthesizer outside.
    "4d9b7e2c6a15": frozenset({"research_exchanges", "research_exchange_wakes"}),
    # WP-NIX-5: the MasterFormat CSI reference catalog (global, operator-loaded).
    "ec898bdc44f6": frozenset({"masterformat_editions", "masterformat_codes"}),
}

#: The union of the two lists above. Stated as a name because two tests compare
#: the whole schema against it.
ALL_KNOWLEDGE_TABLES: Final[frozenset[str]] = frozenset(
    name for tables in KNOWLEDGE_TABLES_BY_REVISION.values() for name in tables
)

EXTRACTION_REVISION = "8b3f5c17d904"
KNOWLEDGE_REVISION = "7e5a1fb93d62"
FOUNDATION_HEAD = "6c4d3ea82f10"

#: The revision that creates the migrated corpus's tables, and how many. Used as
#: a positive control for the DDL parser: those statements are schema-qualified
#: and quoted, so a parser that only understood unquoted names would report every
#: revision as creating nothing and this module's equality checks would then be
#: comparing two empty sets.
TARGET_TABLES_REVISION = "1e6c0a94f3b7"
TARGET_TABLE_COUNT = 484

EXPECTED_EXTRACTION_CHECKS = frozenset(
    {
        "extraction_status_is_known",
        "derived_text_is_never_source_original",
        "text_exists_exactly_when_something_was_extracted",
        "only_a_supported_media_type_is_extracted",
        "extraction_follows_its_observation",
        "quarantine_reason_is_known",
        "quarantine_review_state_is_known",
        "limitation_reason_is_known",
        "a_limitation_affects_at_least_one_object",
    }
)
EXPECTED_EXTRACTION_UNIQUES = frozenset(
    {
        "one_extraction_per_version_per_enrollment",
        "one_limitation_per_reason_per_snapshot",
    }
)

#: Every column of `quarantine_records`, restated. This is the payload claim: a
#: quarantine stores identifiers, two enumerated codes, and a timestamp, and
#: there is nowhere in the row for the content that failed. A column added here
#: has to be acknowledged in this list, which is the point.
EXPECTED_QUARANTINE_COLUMNS = frozenset(
    {
        "quarantine_id",
        "enrollment_id",
        "source_object_id",
        "version_id",
        "reason",
        "review_state",
        "quarantined_at",
    }
)

#: Likewise for the aggregate limitation: a reason and a count, and nothing that
#: could say which objects were affected.
EXPECTED_LIMITATION_COLUMNS = frozenset(
    {
        "limitation_id",
        "enrollment_id",
        "observed_at",
        "reason",
        "affected_count",
        "recorded_at",
    }
)

#: Fixed name so a run interrupted before teardown is cleaned up by the next one.
#: Distinct from every other suite's disposable database, so they cannot collide.
DISPOSABLE_DATABASE = "my_pa_extraction_test"

#: Synthetic throughout. No such path exists and none is opened.
NATIVE_ROOT = "/synthetic/fixtures/corpus"
NATIVE_LOCATOR = "/synthetic/fixtures/corpus/note.md"

#: Written for this file. Not drawn from any real document.
SYNTHETIC_MARKDOWN = "# Synthetic note\n\nTwo lines of invented text.\n"

OBSERVED_AT = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)

#: A quoted or unquoted schema-qualified `CREATE TABLE`, as PostgreSQL DDL emits
#: it. Both spellings appear in this repository's revisions.
_CREATE_TABLE = re.compile(
    r'CREATE TABLE (?:IF NOT EXISTS )?"?([A-Za-z0-9_]+)"?\."?([A-Za-z0-9_]+)"?'
)


def _config(output_buffer: io.StringIO | None = None) -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=output_buffer)


def _tables_created_by(
    revision: str, down_revision: str | tuple[str, ...] | None
) -> set[tuple[str, str]]:
    """Every `(schema, table)` one revision emits a `CREATE TABLE` for.

    Offline, so it needs no server and stays in the fast tier, and it reads the
    SQL the revision actually produces rather than the list it was written from.
    """
    if isinstance(down_revision, tuple):
        # A merge revision joins already-applied parents. Alembic's offline
        # range syntax cannot express that state and would replay one parent
        # branch, falsely attributing all of its tables to the merge. This
        # repository's merge is deliberately DDL-free; its source is guarded by
        # the migration-specific merge tests.
        return set()
    buffer = io.StringIO()
    start = down_revision or "base"
    command.upgrade(_config(output_buffer=buffer), f"{start}:{revision}", sql=True)
    return set(_CREATE_TABLE.findall(buffer.getvalue()))


def _revisions() -> list[tuple[str, str | tuple[str, ...] | None]]:
    """Every revision in the chain, paired with the one it follows."""
    script = ScriptDirectory.from_config(_config())
    chain: list[tuple[str, str | tuple[str, ...] | None]] = []
    for revision in script.walk_revisions():
        down = revision.down_revision
        chain.append((revision.revision, down))
    return chain


def test_the_extraction_revision_is_in_the_chain_on_the_knowledge_revision() -> None:
    """Guards the rest of this module: an absent revision would collect nothing.

    Deliberately not "is the head". That property is true only until the next
    revision is written, and asserting it would make every later work package
    edit this file — which is exactly what the knowledge suite had to do when
    this revision landed. A single unbranched chain containing this revision is
    the property the tables below actually depend on.
    """
    script = ScriptDirectory.from_config(_config())
    assert EXTRACTION_REVISION in {entry.revision for entry in script.walk_revisions()}
    revision = script.get_revision(EXTRACTION_REVISION)
    assert revision.down_revision == KNOWLEDGE_REVISION
    assert len(_revisions()) >= 8


def test_the_ddl_parser_sees_a_revision_that_creates_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive control for the guard below.

    Without this, a `_CREATE_TABLE` pattern that matched nothing would make every
    revision look like it creates no table, and the guard would only be
    comparing empty sets against the two entries that are supposed to be empty.
    """
    monkeypatch.setenv(f"{ENV_PREFIX}DATABASE_URL", "postgresql+psycopg://nobody@nowhere/nothing")
    created = _tables_created_by(TARGET_TABLES_REVISION, "5d75f23847c9")
    assert len(created) == TARGET_TABLE_COUNT
    assert all(schema != EXPECTED_SCHEMA for schema, _ in created)


def test_each_revision_creates_exactly_the_tables_it_declares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No revision may create a `knowledge` table it does not name.

    The structural guard. `METADATA` is shared across revisions, so an
    unqualified `create_all` in any of them would create every table declared in
    `tables.py` — including tables added by later work — and a landed revision
    would silently change what it does. Pinning each revision to its own tables
    is the fix; this is what makes removing the pin fail.
    """
    monkeypatch.setenv(f"{ENV_PREFIX}DATABASE_URL", "postgresql+psycopg://nobody@nowhere/nothing")
    for revision, down_revision in _revisions():
        created = {
            table
            for schema, table in _tables_created_by(revision, down_revision)
            if schema == EXPECTED_SCHEMA
        }
        expected = KNOWLEDGE_TABLES_BY_REVISION.get(revision, frozenset())
        assert created == expected, (
            f"revision {revision} creates {sorted(created)} in {EXPECTED_SCHEMA}, "
            f"but declares {sorted(expected)}"
        )


def _admitted_statuses() -> frozenset[str]:
    """The values `extraction_status_is_known` admits, read off the declaration.

    Read out of the constraint's own SQL text rather than restated, because a
    restated copy is exactly the second statement of a vocabulary that the two
    tests below exist to prevent.
    """
    constraint = next(
        candidate
        for candidate in extractions.constraints
        if candidate.name == "extraction_status_is_known"
    )
    assert isinstance(constraint, CheckConstraint)
    return frozenset(re.findall(r"'([^']*)'", str(constraint.sqltext)))


def test_the_detector_reads_the_status_vocabulary_off_the_constraint() -> None:
    """The control that makes the equality below a measurement.

    `_admitted_statuses` finds a constraint by name and parses quoted literals
    out of its compiled text. Both halves can fail silently: a renamed
    constraint raises here rather than in the assertion that matters, and a
    parse that matched nothing would make the test below compare two empty sets
    and pass. So the non-emptiness and the shape of the text are asserted
    first, against the real declaration and not a synthetic one.
    """
    admitted = _admitted_statuses()

    assert admitted, "the status vocabulary parsed as empty; the check below would be vacuous"
    assert "status IN (" in str(
        next(
            candidate
            for candidate in extractions.constraints
            if candidate.name == "extraction_status_is_known"
        ).sqltext
    )


def test_the_stored_status_vocabulary_is_the_outcome_vocabulary_less_quarantined() -> None:
    """The storage vocabulary is a strict subset of the outcome vocabulary, by name.

    `ExtractionStatus` is the *outcome* vocabulary: three things can happen to an
    object and `record_outcome` dispatches on all three. `extractions.status` is
    the *storage* vocabulary and is two, because the quarantined branch returns a
    `quarantine_records` row before reaching the insert, so no production path
    can file the third here.

    Those two facts used to be one fact — the constraint was derived from the
    enum — and that derivation was what
    `tests/architecture/test_no_revision_derives_a_closed_set_from_an_enum.py`
    allowlisted for `8b3f5c17d904`. Cutting the derivation to make the state
    impossible would otherwise cut the only thing that noticed a fourth outcome
    member, and the new member would then be discovered when a server refused an
    insert at some later run. **This assertion is what replaces the
    derivation**, and it lands in the same change that removes it rather than
    after it. A fourth `ExtractionStatus` member reddens here, at the
    declaration, and the diff then has to say which vocabulary it belongs to: a
    fourth thing that can happen and is filed here goes in the literal, and a
    fourth thing routed elsewhere goes in the subtrahend beside `QUARANTINED`.

    Written as an equality against a *derived* right-hand side and not against a
    restated pair. `assert _admitted_statuses() == {"extracted", "unsupported"}`
    would pass unchanged the day a fourth member landed, which is the shape of
    check this module exists to refuse.
    """
    outcomes = {member.value for member in ExtractionStatus}

    assert _admitted_statuses() == outcomes - {ExtractionStatus.QUARANTINED.value}
    assert _admitted_statuses() < outcomes, "storage must stay a strict subset of outcome"


def test_every_declared_table_is_created_by_exactly_one_revision() -> None:
    """A declared table that no revision creates would never exist.

    The other half of the guard. Pinning revisions to explicit lists makes it
    possible to declare a table that nothing creates, and the writers would then
    fail against a database migrated to head. Summing the restated lists and
    comparing against the declaration catches both that and a table created
    twice.
    """
    declared = {table.name for table in METADATA.tables.values()} | {
        _REQUESTS.name,
        _RECEIPTS.name,
        _GRANTS.name,
        _SEALS.name,
    }
    pinned = [name for tables in KNOWLEDGE_TABLES_BY_REVISION.values() for name in tables]

    assert len(pinned) == len(set(pinned)), "a table is created by more than one revision"
    assert set(pinned) == declared


def test_offline_mode_emits_the_extraction_ddl_without_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--sql` has to work with no server: it is how the DDL gets reviewed."""
    monkeypatch.setenv(f"{ENV_PREFIX}DATABASE_URL", "postgresql+psycopg://nobody@nowhere/nothing")
    buffer = io.StringIO()

    command.upgrade(_config(output_buffer=buffer), "head", sql=True)

    emitted = buffer.getvalue()
    for table in KNOWLEDGE_TABLES_BY_REVISION[EXTRACTION_REVISION]:
        assert f"CREATE TABLE {EXPECTED_SCHEMA}.{table}" in emitted
    for constraint in EXPECTED_EXTRACTION_CHECKS | EXPECTED_EXTRACTION_UNIQUES:
        assert constraint in emitted


@pytest.fixture
def extraction_engine(disposable_database: str) -> Iterator[Engine]:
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
                {"schema": EXPECTED_SCHEMA},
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
                {"schema": EXPECTED_SCHEMA, "table": table},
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
                {"schema": EXPECTED_SCHEMA, "kind": kind},
            ).scalars()
        )


@pytest.mark.database
def test_upgrade_from_empty_and_downgrade_back_to_empty(disposable_database: str) -> None:
    engine = create_database_engine(disposable_database)
    all_tables = ALL_KNOWLEDGE_TABLES
    try:
        command.upgrade(_config(), "head")

        assert _tables(engine) == all_tables
        assert _constraints(engine, "c") >= EXPECTED_EXTRACTION_CHECKS
        assert _constraints(engine, "u") >= EXPECTED_EXTRACTION_UNIQUES

        command.downgrade(_config(), "base")

        with engine.connect() as connection:
            remaining = set(connection.execute(text("SELECT nspname FROM pg_namespace")).scalars())
        assert EXPECTED_SCHEMA not in remaining
    finally:
        engine.dispose()


@pytest.mark.database
def test_downgrading_one_revision_leaves_the_knowledge_tables_alone(
    disposable_database: str,
) -> None:
    """This revision added three tables to a schema it did not create.

    Its downgrade therefore removes three tables and not the schema. Dropping the
    schema here would take the enrollment and job records with it, which is how a
    downgrade destroys evidence it never owned.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        command.downgrade(_config(), KNOWLEDGE_REVISION)

        assert _tables(engine) == KNOWLEDGE_TABLES_BY_REVISION[KNOWLEDGE_REVISION]

        command.upgrade(_config(), "head")
        assert _tables(engine) == ALL_KNOWLEDGE_TABLES

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_a_quarantine_row_has_nowhere_to_put_a_payload(extraction_engine: Engine) -> None:
    """The structural half of section 12, asserted against the server.

    A quarantine stores identifiers, codes, and a time. If a column were added
    that could hold the bytes or text that failed, the record would become the
    payload channel the specification forbids, and this is where that shows up.
    """
    assert _columns(extraction_engine, "quarantine_records") == EXPECTED_QUARANTINE_COLUMNS
    assert _columns(extraction_engine, "coverage_limitations") == EXPECTED_LIMITATION_COLUMNS


class Enrolled(NamedTuple):
    """One configured source, one accepted enrollment, and the objects it names.

    `also_named` holds the `(source_object_id, version_id)` of any further
    objects the enrollment authorized beyond the first. It exists because an
    enrollment's named `object_ids` are an authorization boundary that
    `coverage_for` and `record_outcome` enforce: a test that observes a second
    object and records an outcome for it under this enrollment has to have that
    object named here, or the outcome is refused and would never have been
    counted anyway.
    """

    source_id: str
    enrollment_id: str
    source_object_id: str
    version_id: str
    also_named: tuple[tuple[str, str], ...] = ()


def _enrolled(connection: Connection, *, also_named: int = 0) -> Enrolled:
    """A source, an enrollment, and `1 + also_named` observed objects it authorizes."""
    source = register_source(
        connection,
        provider_kind=SourceProviderKind.FIXTURE,
        label="Fixture corpus",
        classification=Classification.SYNTHETIC_TEST,
        native_root=NATIVE_ROOT,
    )
    observed = observe_object(
        connection,
        source_id=source.source_id,
        native_locator=NATIVE_LOCATOR,
        kind=ObjectKind.FILE,
        fingerprint="fingerprint-one",
        modified_at=OBSERVED_AT,
        media_type="text/markdown",
        size_bytes=len(SYNTHETIC_MARKDOWN),
    )
    others = [
        observe_object(
            connection,
            source_id=source.source_id,
            native_locator=f"{NATIVE_ROOT}/other-{index}.md",
            kind=ObjectKind.FILE,
            fingerprint=f"fingerprint-other-{index}",
            modified_at=OBSERVED_AT,
            media_type="text/markdown",
            size_bytes=8,
        )
        for index in range(also_named)
    ]
    accepted = accept_enrollment(
        connection,
        EnrollmentRequest(
            source_id=source.source_id,
            principal_id=issue_identifier(IdKind.PRINCIPAL),
            purpose=Purpose.BOUNDED_ENROLLMENT,
            scope=EnrollmentScope(
                object_ids=(
                    observed.source_object_id,
                    *(other.source_object_id for other in others),
                )
            ),
            media_types=("text/markdown",),
            policy_version="mcv-1",
            idempotency_key="enroll-extraction-1",
            max_items=10,
            max_bytes=4096,
        ),
    )
    # The enumerated object set: what `authorized_object` tests membership of and
    # what `coverage_for` counts for its denominator. `sources.enroll` writes it
    # inside the accepting transaction, so an enrollment built without one here
    # would authorize nothing and every assertion below would be about that.
    record_scope(
        connection,
        accepted.enrollment.enrollment_id,
        [observed.source_object_id, *(other.source_object_id for other in others)],
    )
    return Enrolled(
        source_id=source.source_id,
        enrollment_id=accepted.enrollment.enrollment_id,
        source_object_id=observed.source_object_id,
        version_id=observed.version_id,
        also_named=tuple((other.source_object_id, other.version_id) for other in others),
    )


def _enrolled_under_a_root(connection: Connection) -> Enrolled:
    """An enrollment that names a *root*, with one object under it and one beside it.

    The shape the containment gap lived in. Both objects belong to the same
    source, so the source half of `authorized_object` cannot account for a
    refusal and only membership of the enumerated set can — the single-condition
    variation this test needs. `record_scope` records only the object under the
    root, which is what the walk would have found.
    """
    source = register_source(
        connection,
        provider_kind=SourceProviderKind.FIXTURE,
        label="Rooted corpus",
        classification=Classification.SYNTHETIC_TEST,
        native_root=f"{NATIVE_ROOT}/rooted",
    )
    root = observe_object(
        connection,
        source_id=source.source_id,
        native_locator=f"{NATIVE_ROOT}/rooted/tree",
        kind=ObjectKind.CONTAINER,
        fingerprint="fingerprint-rooted-tree",
        modified_at=OBSERVED_AT,
    )
    inside = observe_object(
        connection,
        source_id=source.source_id,
        native_locator=f"{NATIVE_ROOT}/rooted/tree/inside.md",
        kind=ObjectKind.FILE,
        fingerprint="fingerprint-rooted-inside",
        modified_at=OBSERVED_AT,
        media_type="text/markdown",
        size_bytes=len(SYNTHETIC_MARKDOWN),
    )
    beside = observe_object(
        connection,
        source_id=source.source_id,
        native_locator=f"{NATIVE_ROOT}/rooted/sibling.md",
        kind=ObjectKind.FILE,
        fingerprint="fingerprint-rooted-beside",
        modified_at=OBSERVED_AT,
        media_type="text/markdown",
        size_bytes=len(SYNTHETIC_MARKDOWN),
    )
    accepted = accept_enrollment(
        connection,
        EnrollmentRequest(
            source_id=source.source_id,
            principal_id=issue_identifier(IdKind.PRINCIPAL),
            purpose=Purpose.BOUNDED_ENROLLMENT,
            scope=EnrollmentScope(root_object_id=root.source_object_id, depth=0),
            media_types=("text/markdown",),
            policy_version="mcv-1",
            idempotency_key="enroll-extraction-rooted",
            max_items=10,
            max_bytes=4096,
        ),
    )
    record_scope(connection, accepted.enrollment.enrollment_id, [inside.source_object_id])
    return Enrolled(
        source_id=source.source_id,
        enrollment_id=accepted.enrollment.enrollment_id,
        source_object_id=inside.source_object_id,
        version_id=inside.version_id,
        also_named=((beside.source_object_id, beside.version_id),),
    )


def _outcome(
    enrolled: Enrolled,
    *,
    content: bytes = SYNTHETIC_MARKDOWN.encode("utf-8"),
    media_type: str | None = "text/markdown",
    source_object_id: str | None = None,
    version_id: str | None = None,
    content_version_id: str | None = None,
    is_truncated: bool = False,
) -> ExtractionOutcome:
    observed_version = enrolled.version_id if version_id is None else version_id
    observed_object = enrolled.source_object_id if source_object_id is None else source_object_id
    return extract_text(
        source_id=enrolled.source_id,
        source_object_id=observed_object,
        observed_version_id=observed_version,
        content_version_id=observed_version if content_version_id is None else content_version_id,
        media_type=media_type,
        content=content,
        observed_at=OBSERVED_AT,
        processed_at=OBSERVED_AT,
        is_truncated=is_truncated,
    )


@pytest.mark.database
@pytest.mark.parametrize("truncated", [False, True])
def test_the_stored_row_carries_the_provenance_the_extractor_recorded(
    extraction_engine: Engine, truncated: bool
) -> None:
    """Every provenance column `record_outcome` writes, read back independently.

    The expected values are written out here — `"my_pa.text"`, `"1"` and the
    `truncated` parameter — rather than read off `outcome.provenance`. An
    assertion whose expected value comes from the object under test passes
    whichever value that object holds, so it measures nothing; that is precisely
    what `extractor` had, end to end, before this package.

    `truncated` is a parameter and not a constant because `extractions.
    is_truncated` carries `server_default="false"`. A `False`-only assertion is
    satisfied by a writer that never sends the column at all, so the `False` row
    is the control and the `True` row is the measurement, in one parametrization.

    Database tier: this is the round trip through PostgreSQL and does not run in
    FAST. `tests/contract/test_application_capabilities.py` pins the same three
    fields on the read side, against a staged record, and does.
    """
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        extraction_id = record_outcome(
            connection,
            enrollment_id=enrolled.enrollment_id,
            outcome=_outcome(enrolled, is_truncated=truncated),
        )

        stored = connection.execute(
            text(
                "SELECT extractor, extractor_version, is_truncated, observed_at "
                "FROM knowledge.extractions WHERE extraction_id = :id"
            ),
            {"id": extraction_id},
        ).one()

    assert stored[0] == "my_pa.text"
    assert stored[1] == "1"
    assert stored[2] is truncated
    assert stored[3] == OBSERVED_AT


@pytest.mark.database
def test_an_extraction_is_stored_once_however_often_it_is_retried(
    extraction_engine: Engine,
) -> None:
    """A retry over unchanged bytes is not new evidence and must not accumulate."""
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        outcome = _outcome(enrolled)

        first = record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=outcome)
        second = record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=outcome)

        assert first == second
        stored = connection.execute(
            text(
                "SELECT status, text, trust_level FROM knowledge.extractions "
                "WHERE extraction_id = :id"
            ),
            {"id": first},
        ).one()
    assert stored[0] == "extracted"
    assert stored[1] == SYNTHETIC_MARKDOWN
    assert stored[2] == "source_bound_derived"


@pytest.mark.database
def test_an_unsupported_object_is_recorded_rather_than_skipped(
    extraction_engine: Engine,
) -> None:
    """A PDF leaves a row saying so. A skip would leave nothing at all."""
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        outcome = _outcome(enrolled, media_type="application/pdf", content=b"%PDF-1.7")

        extraction_id = record_outcome(
            connection, enrollment_id=enrolled.enrollment_id, outcome=outcome
        )
        stored = connection.execute(
            text(
                "SELECT status, text, media_type FROM knowledge.extractions "
                "WHERE extraction_id = :id"
            ),
            {"id": extraction_id},
        ).one()
    assert tuple(stored) == ("unsupported", None, "application/pdf")


@pytest.mark.database
def test_the_schema_refuses_extracted_text_filed_as_source_original(
    extraction_engine: Engine,
) -> None:
    """`INV-PKL-003` as a constraint, not only as a docstring."""
    with pytest.raises(IntegrityError), extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        connection.execute(
            text(
                "INSERT INTO knowledge.extractions (extraction_id, enrollment_id, "
                " source_object_id, version_id, status, media_type, extractor, "
                " extractor_version, trust_level, text, observed_at, processed_at) "
                "VALUES (:kn, :enr, :obj, :ver, 'extracted', 'text/plain', 'my_pa.text', "
                " '1', 'source_original', 'synthetic', :at, :at)"
            ),
            {
                "kn": issue_identifier(IdKind.KNOWLEDGE),
                "enr": enrolled.enrollment_id,
                "obj": enrolled.source_object_id,
                "ver": enrolled.version_id,
                "at": OBSERVED_AT,
            },
        )


@pytest.mark.database
def test_the_schema_refuses_an_extracted_row_without_text(extraction_engine: Engine) -> None:
    """ "Extracted" and "empty" must not be the same row.

    Section 12 forbids reporting unsupported or malformed media as empty text,
    and the way that would happen in storage is a row marked extracted with a
    null body.
    """
    with pytest.raises(IntegrityError), extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        connection.execute(
            text(
                "INSERT INTO knowledge.extractions (extraction_id, enrollment_id, "
                " source_object_id, version_id, status, media_type, extractor, "
                " extractor_version, observed_at, processed_at) "
                "VALUES (:kn, :enr, :obj, :ver, 'extracted', 'text/plain', 'my_pa.text', "
                " '1', :at, :at)"
            ),
            {
                "kn": issue_identifier(IdKind.KNOWLEDGE),
                "enr": enrolled.enrollment_id,
                "obj": enrolled.source_object_id,
                "ver": enrolled.version_id,
                "at": OBSERVED_AT,
            },
        )


@pytest.mark.database
def test_the_schema_refuses_a_decision_gated_media_type_stored_as_extracted(
    extraction_engine: Engine,
) -> None:
    """`P00-OD-003` is open, and the table is one of the places that holds."""
    with pytest.raises(IntegrityError), extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        connection.execute(
            text(
                "INSERT INTO knowledge.extractions (extraction_id, enrollment_id, "
                " source_object_id, version_id, status, media_type, extractor, "
                " extractor_version, text, observed_at, processed_at) "
                "VALUES (:kn, :enr, :obj, :ver, 'extracted', 'application/pdf', "
                " 'my_pa.text', '1', 'synthetic', :at, :at)"
            ),
            {
                "kn": issue_identifier(IdKind.KNOWLEDGE),
                "enr": enrolled.enrollment_id,
                "obj": enrolled.source_object_id,
                "ver": enrolled.version_id,
                "at": OBSERVED_AT,
            },
        )


@pytest.mark.database
def test_a_quarantine_is_recorded_with_identifiers_and_a_reason(
    extraction_engine: Engine,
) -> None:
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)

        record = quarantine_object(
            connection,
            enrollment_id=enrolled.enrollment_id,
            source_object_id=enrolled.source_object_id,
            version_id=enrolled.version_id,
            reason=QuarantineReason.MEDIA_TYPE_CONFLICTS_WITH_SIGNATURE,
        )
        # Containment can fail before any version was proven.
        unversioned = quarantine_object(
            connection,
            enrollment_id=enrolled.enrollment_id,
            source_object_id=enrolled.source_object_id,
            version_id=None,
            reason=QuarantineReason.CONTAINMENT_UNPROVEN,
        )

        rows = connection.execute(
            text(
                "SELECT reason, review_state, version_id FROM knowledge.quarantine_records "
                "WHERE enrollment_id = :enr ORDER BY reason"
            ),
            {"enr": enrolled.enrollment_id},
        ).all()

    assert record.review_state is QuarantineReviewState.PENDING_REVIEW
    assert unversioned.version_id is None
    assert [(row[0], row[1], row[2]) for row in rows] == [
        ("containment_unproven", "pending_review", None),
        ("media_type_conflicts_with_signature", "pending_review", enrolled.version_id),
    ]


@pytest.mark.database
def test_a_limitation_accumulates_across_the_pages_of_one_pass(
    extraction_engine: Engine,
) -> None:
    """The finding this work package carries, as stored state.

    A listing that refuses two entries on one page and one on the next has
    omitted three objects from that pass, and the enrollment's disclosure has to
    say three rather than one.
    """
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)

        first = record_limitation(
            connection,
            enrollment_id=enrolled.enrollment_id,
            observed_at=OBSERVED_AT,
            reason=LimitationReason.OBJECTS_OMITTED_CONTAINMENT_UNPROVEN,
            affected_count=2,
        )
        second = record_limitation(
            connection,
            enrollment_id=enrolled.enrollment_id,
            observed_at=OBSERVED_AT,
            reason=LimitationReason.OBJECTS_OMITTED_CONTAINMENT_UNPROVEN,
            affected_count=1,
        )
        # A later pass is its own snapshot and does not edit the first.
        later = record_limitation(
            connection,
            enrollment_id=enrolled.enrollment_id,
            observed_at=OBSERVED_AT + timedelta(hours=1),
            reason=LimitationReason.OBJECTS_OMITTED_CONTAINMENT_UNPROVEN,
            affected_count=5,
        )

        rows = connection.execute(
            text("SELECT count(*) FROM knowledge.coverage_limitations WHERE enrollment_id = :enr"),
            {"enr": enrolled.enrollment_id},
        ).scalar_one()

    assert first.affected_count == 2
    assert second.affected_count == 3
    assert later.affected_count == 5
    assert rows == 2


@pytest.mark.database
def test_the_schema_refuses_a_limitation_that_affects_nothing(
    extraction_engine: Engine,
) -> None:
    """A zero would disclose "nothing was omitted", which is a claim, not a count."""
    with pytest.raises(IntegrityError), extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        connection.execute(
            text(
                "INSERT INTO knowledge.coverage_limitations (limitation_id, enrollment_id, "
                " observed_at, reason, affected_count) "
                "VALUES (:kn, :enr, :at, 'objects_omitted_containment_unproven', 0)"
            ),
            {
                "kn": issue_identifier(IdKind.KNOWLEDGE),
                "enr": enrolled.enrollment_id,
                "at": OBSERVED_AT,
            },
        )


@pytest.mark.database
def test_coverage_reports_the_enrollment_the_snapshot_and_what_was_left_out(
    extraction_engine: Engine,
) -> None:
    """Coverage is partial when part of the scope did not become text.

    Two eligible objects, one extracted and one quarantined, with one further
    object omitted from the listing entirely: the state is
    `partially_processed`, and the omission is disclosed as a count with a reason
    and no identifier.
    """
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection, also_named=1)
        second_object_id, second_version_id = enrolled.also_named[0]

        record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=_outcome(enrolled))
        quarantine_object(
            connection,
            enrollment_id=enrolled.enrollment_id,
            source_object_id=second_object_id,
            version_id=second_version_id,
            reason=QuarantineReason.MALFORMED_INPUT,
        )
        record_limitation(
            connection,
            enrollment_id=enrolled.enrollment_id,
            observed_at=OBSERVED_AT,
            reason=LimitationReason.OBJECTS_OMITTED_CONTAINMENT_UNPROVEN,
            affected_count=1,
        )

        coverage = coverage_for(
            connection,
            enrolled.enrollment_id,
            observed_at=OBSERVED_AT,
            snapshot=SnapshotState.CURRENT,
        )

    assert coverage.enrollment_id == enrolled.enrollment_id
    assert coverage.observed_at == OBSERVED_AT
    assert (coverage.processed, coverage.quarantined, coverage.unsupported) == (1, 1, 0)
    assert coverage.state() is CoverageState.PARTIALLY_PROCESSED
    assert coverage.disclosed_limitations == ("objects_omitted_containment_unproven:1",)


@pytest.mark.database
def test_coverage_reports_only_the_limitations_of_the_snapshot_it_was_asked_for(
    extraction_engine: Engine,
) -> None:
    """A limitation belongs to the pass that observed it.

    Two passes over the same tree that each refused one entry omitted one object
    each, not two. Summing them would inflate the disclosure, and reporting the
    latest for every snapshot would misattribute it.
    """
    later = OBSERVED_AT + timedelta(hours=1)
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=_outcome(enrolled))
        for moment, affected in ((OBSERVED_AT, 1), (later, 4)):
            record_limitation(
                connection,
                enrollment_id=enrolled.enrollment_id,
                observed_at=moment,
                reason=LimitationReason.OBJECTS_OMITTED_CONTAINMENT_UNPROVEN,
                affected_count=affected,
            )

        first_pass = coverage_for(connection, enrolled.enrollment_id, observed_at=OBSERVED_AT)
        second_pass = coverage_for(connection, enrolled.enrollment_id, observed_at=later)

    assert first_pass.disclosed_limitations == ("objects_omitted_containment_unproven:1",)
    assert second_pass.disclosed_limitations == ("objects_omitted_containment_unproven:4",)
    # The outcome is the enrollment's, not the pass's, so both passes see it.
    assert first_pass.processed == second_pass.processed == 1
    assert first_pass.state() is CoverageState.PROCESSED


@pytest.mark.database
def test_the_denominator_is_the_enumerated_set_and_not_the_outcomes(
    extraction_engine: Engine,
) -> None:
    """`coverage_for` reads its own eligible total, and the number proves which.

    Until WP-4B3 the denominator was a caller's argument, and a caller with no
    enumeration passed `None` and got the outcomes back as their own total —
    which every whole-scope state then divided out of. Three objects are
    enumerated here and one reaches an outcome, so `eligible` is **3**: a number
    no arithmetic over the counts beside it produces, which is what makes this an
    assertion about `knowledge.enrollment_objects` rather than about the counts.

    Asserted twice over the same rows, before and after an outcome lands, because
    a denominator that moved with the numerator is exactly the defect: the total
    is the same 3 both times while `processed` goes from 0 to 1.
    """
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection, also_named=2)

        empty = coverage_for(connection, enrolled.enrollment_id, observed_at=OBSERVED_AT)
        record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=_outcome(enrolled))
        one = coverage_for(connection, enrolled.enrollment_id, observed_at=OBSERVED_AT)

    assert (empty.eligible, empty.processed) == (3, 0)
    assert empty.state() is CoverageState.ELIGIBLE
    assert (one.eligible, one.processed) == (3, 1)
    assert one.state() is CoverageState.PARTIALLY_PROCESSED


@pytest.mark.database
@pytest.mark.parametrize(
    ("queued", "unavailable"),
    [(4, 0), (0, 4), (2, 3)],
    ids=["queued", "unavailable", "both"],
)
def test_work_declared_beyond_the_enumerated_scope_is_refused(
    extraction_engine: Engine, queued: int, unavailable: int
) -> None:
    """The two terms a caller still contributes, and the failure they can cause.

    `queued` and `unavailable` are the caller's: work in flight and work it could
    not reach are facts about the job plane and the provider, not about the
    stored scope, so they stay parameters. What they can no longer do is enlarge
    the denominator to fit themselves. Declaring more outstanding work than the
    enumerated set holds is a claim that cannot be true, and `CoverageCounts`
    refuses it rather than reporting a coverage figure derived from it.

    Parametrized over each term separately as well as together, because one term
    present and the other missing is exactly the shape that passes a test written
    only for the sum.

    The control is in the same test: the same call with the declaration inside
    the scope returns counts, so the refusal is about the arithmetic and not
    about the fixture.
    """
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection, also_named=2)
        record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=_outcome(enrolled))

        honest = coverage_for(
            connection, enrolled.enrollment_id, observed_at=OBSERVED_AT, queued=1, unavailable=1
        )
        with pytest.raises(ValueError, match="cannot exceed the eligible count"):
            coverage_for(
                connection,
                enrolled.enrollment_id,
                observed_at=OBSERVED_AT,
                queued=queued,
                unavailable=unavailable,
            )

    assert honest.eligible == 3
    assert honest.accounted + honest.queued == 3


@pytest.mark.database
def test_pending_objects_excludes_both_kinds_of_outcome(extraction_engine: Engine) -> None:
    """The executor's work list, and the one idempotency that is a predicate.

    Three objects are enumerated. One is extracted, one is quarantined, and one
    has reached nothing — so exactly one is pending, and the two exclusions are
    separated by construction rather than asserted together. Dropping the
    `extractions` exclusion makes the answer two; dropping the
    `quarantine_records` exclusion makes it two as well, and that is the one that
    matters: `quarantine_records` is append-only by design, so a second pass over
    a quarantined object writes a **second** quarantine. There is no constraint
    to lean on and this predicate is the whole of the protection.

    Asserted as an exact tuple rather than by length, so a right count of the
    wrong objects fails, and the empty case sits beside it as the second
    assertion: once the last object reaches an outcome the list is empty, which
    is what makes the non-empty answer above mean "this one and no other" rather
    than "the query returned something".
    """
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection, also_named=2)
        quarantined_id, quarantined_version = enrolled.also_named[0]
        untouched_id, untouched_version = enrolled.also_named[1]

        record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=_outcome(enrolled))
        quarantine_object(
            connection,
            enrollment_id=enrolled.enrollment_id,
            source_object_id=quarantined_id,
            version_id=quarantined_version,
            reason=QuarantineReason.MALFORMED_INPUT,
        )
        pending = pending_objects(connection, enrolled.enrollment_id)

        record_outcome(
            connection,
            enrollment_id=enrolled.enrollment_id,
            outcome=_outcome(enrolled, source_object_id=untouched_id, version_id=untouched_version),
        )
        finished = pending_objects(connection, enrolled.enrollment_id)

    assert pending == (untouched_id,)
    assert finished == ()


@pytest.mark.database
def test_pending_objects_offers_only_what_the_enumeration_recorded(
    extraction_engine: Engine,
) -> None:
    """A work list, not a diff: an object nothing enumerated is not work.

    An object of the enrollment's own source that the enumeration did not record
    is not offered, because `authorized_object` would refuse the outcome the
    executor then tried to write — and a work list that handed out objects the
    writer refuses is the disagreement `docs/specs` section 12 calls a broken
    store, arriving one layer earlier.

    The control is in the same test: the enumerated object *is* offered, so the
    absence of the other one is about membership rather than about the read
    returning nothing.
    """
    with extraction_engine.begin() as connection:
        rooted = _enrolled_under_a_root(connection)
        outside_id, _outside_version = rooted.also_named[0]
        pending = pending_objects(connection, rooted.enrollment_id)

    assert pending == (rooted.source_object_id,)
    assert outside_id not in pending


@pytest.mark.database
def test_an_object_of_the_same_source_outside_the_enumerated_set_is_not_authorized(
    extraction_engine: Engine,
) -> None:
    """Containment, for a **root** selector, which is where it used to be absent.

    `authorized_object` restricted a root-selector enrollment to its `source_id`
    and no further, because nothing persisted the objects under a root: a sibling
    of the root was writable under the enrollment, counted by `coverage_for`, and
    returned by a search. `knowledge.enrollment_objects` is the fact that closes
    it, and the membership test is now identical for both selectors.

    Three assertions, because the boundary has three faces and a fix applied to
    one is this campaign's recurring defect: the write path refuses, the
    quarantine path refuses, and the count excludes. The control is the enrolled
    object in the same test, which passes all three — a refusal that refused
    everything would prove nothing.
    """
    with extraction_engine.begin() as connection:
        rooted = _enrolled_under_a_root(connection)

        # The control: an object the enumeration recorded is writable and counted.
        record_outcome(
            connection,
            enrollment_id=rooted.enrollment_id,
            outcome=_outcome(rooted),
        )
        counted = coverage_for(connection, rooted.enrollment_id, observed_at=OBSERVED_AT)
        assert counted.eligible == 1
        assert counted.processed == 1

        outside_id, outside_version = rooted.also_named[0]
        with pytest.raises(UnauthorizedObjectError):
            record_outcome(
                connection,
                enrollment_id=rooted.enrollment_id,
                outcome=_outcome(rooted, source_object_id=outside_id, version_id=outside_version),
            )
        with pytest.raises(UnauthorizedObjectError):
            quarantine_object(
                connection,
                enrollment_id=rooted.enrollment_id,
                source_object_id=outside_id,
                version_id=outside_version,
                reason=QuarantineReason.MALFORMED_INPUT,
            )

    # The denominator did not grow to admit the object the boundary refused.
    assert counted.eligible == 1


@pytest.mark.database
def test_an_outcome_that_cannot_be_attributed_to_its_version_is_quarantined_not_stored(
    extraction_engine: Engine,
) -> None:
    """The last trigger of section 12, end to end.

    The bytes came back bound to a different version than the one observed, so
    there is no version the text could honestly be filed under. `record_outcome`
    routes it to the quarantine ledger, and nothing lands in `extractions`.
    """
    with extraction_engine.begin() as connection:
        enrolled = _enrolled(connection)
        drifted = observe_object(
            connection,
            source_id=enrolled.source_id,
            native_locator=NATIVE_LOCATOR,
            kind=ObjectKind.FILE,
            fingerprint="fingerprint-changed",
            modified_at=OBSERVED_AT,
            media_type="text/markdown",
            size_bytes=9,
        )
        outcome = _outcome(enrolled, content_version_id=drifted.version_id)
        assert outcome.status is ExtractionStatus.QUARANTINED

        record_outcome(connection, enrollment_id=enrolled.enrollment_id, outcome=outcome)

        extracted = connection.execute(
            text("SELECT count(*) FROM knowledge.extractions WHERE enrollment_id = :enr"),
            {"enr": enrolled.enrollment_id},
        ).scalar_one()
        reasons = (
            connection.execute(
                text("SELECT reason FROM knowledge.quarantine_records WHERE enrollment_id = :enr"),
                {"enr": enrolled.enrollment_id},
            )
            .scalars()
            .all()
        )

    assert extracted == 0
    assert reasons == ["output_not_attributable_to_version"]


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
