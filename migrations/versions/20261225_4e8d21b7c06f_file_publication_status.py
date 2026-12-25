"""Bulk workspace file publication: its five names and its status pages (BWFP WP6).

Revision ID: 4e8d21b7c06f
Revises: f2d04ef568b7
Create Date: 2026-12-25

The integrator reserved this place after `f2d04ef568b7` on 2026-12-25.

One table, `knowledge.file_publication_snapshots`: what the first page of a status
answer saw, so that the pages after it show the same moment. A row holds states,
counters and version tokens, no path, and is dropped once its cursor is over. No
other table or row changes and nothing is granted; `lock_timeout` is 10 s for this
transaction.

And `audit_events` admits what the audit of the five operations writes: its
`capability_is_known` is restated with the frozen sorted set of 379 names (the
374 of `9d4e1b6a2c70` and the five `files.publication.*`), its `purpose_is_known`
with 85 (the 83 of `f7c3a9d1e2b4` and the two `file_publication_*`).

`downgrade` refuses with `restrict_violation`, deleting nothing, while an audit event
names one of them. Otherwise it restores both sets and drops the table. That ends the
cursors in use, which a client restarts as it does an expired one.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "4e8d21b7c06f"
down_revision: str | None = "f2d04ef568b7"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = """
    CREATE TABLE knowledge.file_publication_snapshots (
      snapshot_id TEXT NOT NULL,
      publication_id TEXT NOT NULL,
      owner_principal_id TEXT NOT NULL,
      taken_at TIMESTAMP WITH TIME ZONE NOT NULL,
      seen JSONB NOT NULL,
      CONSTRAINT file_publication_snapshots_pkey PRIMARY KEY (snapshot_id),
      CONSTRAINT a_file_publication_snapshot_id_is_opaque CHECK (snapshot_id ~ '^[0-9a-f]{32}$'),
      CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
          '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_file_publication_snapshot_is_bounded CHECK (jsonb_typeof(seen) = 'object' AND
          pg_column_size(seen) <= 524288),
      CONSTRAINT a_file_publication_snapshot_belongs_to_it FOREIGN KEY(publication_id,
          owner_principal_id) REFERENCES knowledge.file_publications (publication_id,
          owner_principal_id) ON DELETE RESTRICT
    )
    """
_INDEX: Final = (
    "CREATE INDEX file_publication_snapshots_kept ON "
    "knowledge.file_publication_snapshots (publication_id, taken_at)"
)

_LOCK_AUDIT: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"
_CAPABILITIES_BEFORE_THIS_REVISION: Final = (
    "capability IN ("
    "'canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', 'capture.archive', "
    "'capture.create', 'capture.list', 'capture.read', 'capture.restore', 'capture.revise', "
    "'capture.search', 'commitments.close', 'commitments.create', 'commitments.history', "
    "'commitments.list', 'commitments.read', 'commitments.search', 'commitments.update', "
    "'commitments.v2.list', 'commitments.v2.read', 'commitments.v2.search', "
    "'commitments.v2.waiting_on', 'commitments.waiting_on', 'communications.coverage', "
    "'communications.read', 'communications.search', 'communications.status.clear_override', "
    "'communications.status.set_override', 'constraint_categories.create', "
    "'constraint_categories.deactivate', 'constraint_categories.list', "
    "'constraint_categories.reorder', 'constraint_categories.update', "
    "'constraint_external_refs.bind', 'constraint_external_refs.list', "
    "'constraint_external_refs.resolve', 'constraint_external_refs.unbind', "
    "'constraint_signals.list', 'constraint_signals.review', 'constraint_sync.acknowledge', "
    "'constraint_sync.apply', 'constraint_sync.conflicts', 'constraint_sync.delta', "
    "'constraint_sync.preview', 'constraint_sync.resolve', 'constraint_sync.state', "
    "'constraints.close', 'constraints.close_follow_up', 'constraints.create', "
    "'constraints.create_published', 'constraints.history', 'constraints.list', "
    "'constraints.overview', 'constraints.portfolio_list', 'constraints.portfolio_overview', "
    "'constraints.portfolio_search', 'constraints.publish', 'constraints.read', "
    "'constraints.reopen', 'constraints.search', 'constraints.transition', "
    "'constraints.update', 'constraints.void', 'context.feedback', 'context.prepare', "
    "'continuity.projects', 'continuity.projects.close', 'continuity.projects.create', "
    "'continuity.projects.read', 'continuity.projects.update', 'continuity.pulse', "
    "'continuity.situations', 'continuity.situations.create', 'continuity.tasks.create', "
    "'documents.archive', 'documents.create', 'documents.list', 'documents.read', "
    "'documents.restore', 'documents.revise', 'entities.addresses.add', "
    "'entities.addresses.list', 'entities.addresses.retire', 'entities.addresses.revise', "
    "'entities.affiliations.create', 'entities.affiliations.end', "
    "'entities.affiliations.revise', 'entities.aliases.add', 'entities.aliases.list', "
    "'entities.aliases.retire', 'entities.aliases.supersede', 'entities.archive', "
    "'entities.assignments.create', 'entities.assignments.end', 'entities.assignments.list', "
    "'entities.assignments.revise', 'entities.communication.add', "
    "'entities.communication.list', 'entities.communication.retire', "
    "'entities.communication.revise', 'entities.context', 'entities.create', 'entities.get', "
    "'entities.graph', 'entities.identifiers.bind', 'entities.identifiers.list', "
    "'entities.identifiers.retire', 'entities.identifiers.supersede', "
    "'entities.identity_history', 'entities.merge', 'entities.merge.preview', "
    "'entities.names.add', 'entities.names.list', 'entities.names.retire', "
    "'entities.names.supersede', 'entities.observations.list', 'entities.observe', "
    "'entities.participations.create', 'entities.participations.end', "
    "'entities.participations.list', 'entities.participations.revise', 'entities.profile', "
    "'entities.proposals.create', 'entities.relationships', 'entities.relationships.create', "
    "'entities.relationships.end', 'entities.relationships.revise', 'entities.resolve', "
    "'entities.restore', 'entities.search', 'entities.split', 'entities.split.preview', "
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', "
    "'entities.update', 'files.copy', 'files.download.begin', 'files.history', 'files.list', "
    "'files.mkdir', 'files.move', 'files.preview', 'files.rename', 'files.restore', "
    "'files.search', 'files.stat', 'files.trash', 'files.upload.abort', 'files.upload.begin', "
    "'files.upload.finalize', 'files.workspaces.list', 'files.write_text', "
    "'goodnotes.complete', 'goodnotes.content', 'goodnotes.correct', "
    "'goodnotes.notebooks.list', 'goodnotes.pages.list', 'goodnotes.propose', "
    "'goodnotes.pull', 'goodnotes.read', 'goodnotes.runs.list', 'goodnotes.search', "
    "'goodnotes.status', 'goodnotes.work', 'gsqs.start', 'gsqs.status', 'issues.close', "
    "'issues.closure_readiness', 'issues.create', 'issues.handoffs.correct', "
    "'issues.handoffs.list', 'issues.handoffs.record', 'issues.history', 'issues.list', "
    "'issues.memberships.add', 'issues.memberships.confirm', 'issues.memberships.correct', "
    "'issues.memberships.end', 'issues.project_links.add', 'issues.project_links.confirm', "
    "'issues.project_links.end', 'issues.read', 'issues.reopen', 'issues.timeline', "
    "'issues.update', 'issues.work.create_commitment', 'issues.work.create_task', "
    "'knowledge.assertions.create', 'knowledge.assertions.history', "
    "'knowledge.assertions.list', 'knowledge.assertions.read', 'knowledge.assertions.reveal', "
    "'knowledge.assertions.search', 'knowledge.assertions.submit', 'knowledge.coverage', "
    "'knowledge.discovery.checkpoint', 'knowledge.entity_links.read', 'knowledge.read', "
    "'knowledge.reveal', 'knowledge.search', 'knowledge.semantic_search', "
    "'meetings.context.read', 'meetings.create', 'meetings.list', "
    "'meetings.notes.read_version', 'meetings.notes.versions', 'meetings.provider.bind', "
    "'meetings.provider.reconcile', 'meetings.provider.review', 'meetings.read', "
    "'meetings.record.read', 'meetings.search', 'meetings.series.update', "
    "'meetings.transcript.attach', 'meetings.update', 'native_sources.backfill', "
    "'native_sources.configure', 'native_sources.disable', 'native_sources.discover', "
    "'native_sources.pause', 'native_sources.preflight', 'native_sources.reconcile', "
    "'native_sources.resume', 'native_sources.retry', 'native_sources.status', "
    "'native_sources.sync', 'notebooks.transcription.pages', "
    "'notebooks.transcription.pending', 'notebooks.transcription.submit', 'prep.gaps.due', "
    "'prep.gaps.report', 'prep.gaps.search', 'prep.lesson.veto', 'prep.lessons.list', "
    "'prep.plan.read', 'prep.plan.refine', 'prep.review.disputes', 'prep.review.lease', "
    "'prep.review.packet.read', 'prep.review.read', 'prep.review.rule', 'prep.review.submit', "
    "'prep.reviews.due', 'prep.run.read', 'prep.run.submit', 'prep.trends.read', "
    "'programs.members.resolve', 'programs.overview', 'project_controls.configure', "
    "'project_controls.status', 'project_documents.changes', "
    "'project_documents.content_search', 'project_documents.corpus_search', "
    "'project_documents.coverage', 'project_documents.family', 'project_documents.read', "
    "'project_documents.register', 'project_documents.related', 'project_documents.search', "
    "'project_documents.status', 'project_reports.catalog', 'project_reports.compare', "
    "'project_reports.coverage', 'project_reports.query', 'project_reports.record_history', "
    "'record_events.list', 'record_events.provenance', 'records.associations.assert', "
    "'records.associations.confirm', 'records.associations.contest', "
    "'records.associations.correct', 'records.associations.end', "
    "'records.associations.history', 'records.associations.reinstate', "
    "'records.backfill.plan', 'records.backfill.report', 'records.cite', 'records.lineage', "
    "'records.lineage.related', 'relationship_memory.archive', 'relationship_memory.create', "
    "'relationship_memory.get', 'relationship_memory.history', 'relationship_memory.list', "
    "'relationship_memory.propose', 'relationship_memory.restore', "
    "'relationship_memory.revise', 'relationship_memory.search', 'reports.archive', "
    "'reports.begin_cycle', 'reports.commit', 'reports.delete', 'reports.history', "
    "'reports.hold.place', 'reports.hold.release', 'reports.latest', 'reports.list', "
    "'reports.manifest', 'reports.publish', 'reports.read', 'reports.record_run_state', "
    "'reports.resolve_set', 'reports.restore', 'reports.retention.get', "
    "'reports.retention.set', 'reports.search', 'reports.transfer.abort', "
    "'reports.transfer.append', 'reports.transfer.begin', 'reports.transfer.finalize', "
    "'reports.transfer.read_chunk', 'reports.types.create', 'reports.types.list', "
    "'reports.update', 'review.decide', 'review.list', 'schedule_activities.history', "
    "'schedule_activities.list', 'schedule_baselines.approve', 'schedule_baselines.compare', "
    "'schedule_baselines.governing', 'schedule_baselines.list', 'schedule_baselines.propose', "
    "'schedule_baselines.read', 'schedule_baselines.reject', 'schedule_baselines.revoke', "
    "'schedule_baselines.set_governing', 'schedule_baselines.withdraw', "
    "'schedule_changes.list', 'schedule_cpm_runs.activities', 'schedule_cpm_runs.create', "
    "'schedule_cpm_runs.read', 'schedule_p6_activities.list', 'schedule_p6_calendars.list', "
    "'schedule_p6_field_values.list', 'schedule_p6_fields.available', "
    "'schedule_p6_fields.set_captured', 'schedule_p6_relationships.list', "
    "'schedule_publications.import', 'schedule_publications.import_p6', "
    "'schedule_publications.list', 'schedule_publications.read', "
    "'schedule_scenario_outputs.list', 'schedule_scenario_outputs.read', "
    "'schedule_scenario_outputs.record', 'schedule_scenario_versions.activities', "
    "'schedule_scenario_versions.changes', 'schedule_scenario_versions.create', "
    "'schedule_scenario_versions.read', 'schedule_scenario_versions.relationships', "
    "'schedule_scenarios.create', 'schedule_scenarios.list', 'schedule_scenarios.read', "
    "'schedule_series.current', 'schedule_series.list', 'schedule_series.match_decisions', "
    "'sources.enroll', 'sources.fetch', 'sources.list', 'sources.metadata', 'sources.status', "
    "'standup_signals.list', 'standup_signals.pack', 'standup_signals.review', "
    "'tasks.bulk_confirm', 'tasks.bulk_preview', 'tasks.comments.create', "
    "'tasks.comments.list', 'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', "
    "'tasks.search', 'tasks.transition', 'tasks.update')"
)
_CAPABILITIES_AT_THIS_REVISION: Final = (
    "capability IN ("
    "'canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', 'capture.archive', "
    "'capture.create', 'capture.list', 'capture.read', 'capture.restore', 'capture.revise', "
    "'capture.search', 'commitments.close', 'commitments.create', 'commitments.history', "
    "'commitments.list', 'commitments.read', 'commitments.search', 'commitments.update', "
    "'commitments.v2.list', 'commitments.v2.read', 'commitments.v2.search', "
    "'commitments.v2.waiting_on', 'commitments.waiting_on', 'communications.coverage', "
    "'communications.read', 'communications.search', 'communications.status.clear_override', "
    "'communications.status.set_override', 'constraint_categories.create', "
    "'constraint_categories.deactivate', 'constraint_categories.list', "
    "'constraint_categories.reorder', 'constraint_categories.update', "
    "'constraint_external_refs.bind', 'constraint_external_refs.list', "
    "'constraint_external_refs.resolve', 'constraint_external_refs.unbind', "
    "'constraint_signals.list', 'constraint_signals.review', 'constraint_sync.acknowledge', "
    "'constraint_sync.apply', 'constraint_sync.conflicts', 'constraint_sync.delta', "
    "'constraint_sync.preview', 'constraint_sync.resolve', 'constraint_sync.state', "
    "'constraints.close', 'constraints.close_follow_up', 'constraints.create', "
    "'constraints.create_published', 'constraints.history', 'constraints.list', "
    "'constraints.overview', 'constraints.portfolio_list', 'constraints.portfolio_overview', "
    "'constraints.portfolio_search', 'constraints.publish', 'constraints.read', "
    "'constraints.reopen', 'constraints.search', 'constraints.transition', "
    "'constraints.update', 'constraints.void', 'context.feedback', 'context.prepare', "
    "'continuity.projects', 'continuity.projects.close', 'continuity.projects.create', "
    "'continuity.projects.read', 'continuity.projects.update', 'continuity.pulse', "
    "'continuity.situations', 'continuity.situations.create', 'continuity.tasks.create', "
    "'documents.archive', 'documents.create', 'documents.list', 'documents.read', "
    "'documents.restore', 'documents.revise', 'entities.addresses.add', "
    "'entities.addresses.list', 'entities.addresses.retire', 'entities.addresses.revise', "
    "'entities.affiliations.create', 'entities.affiliations.end', "
    "'entities.affiliations.revise', 'entities.aliases.add', 'entities.aliases.list', "
    "'entities.aliases.retire', 'entities.aliases.supersede', 'entities.archive', "
    "'entities.assignments.create', 'entities.assignments.end', 'entities.assignments.list', "
    "'entities.assignments.revise', 'entities.communication.add', "
    "'entities.communication.list', 'entities.communication.retire', "
    "'entities.communication.revise', 'entities.context', 'entities.create', 'entities.get', "
    "'entities.graph', 'entities.identifiers.bind', 'entities.identifiers.list', "
    "'entities.identifiers.retire', 'entities.identifiers.supersede', "
    "'entities.identity_history', 'entities.merge', 'entities.merge.preview', "
    "'entities.names.add', 'entities.names.list', 'entities.names.retire', "
    "'entities.names.supersede', 'entities.observations.list', 'entities.observe', "
    "'entities.participations.create', 'entities.participations.end', "
    "'entities.participations.list', 'entities.participations.revise', 'entities.profile', "
    "'entities.proposals.create', 'entities.relationships', 'entities.relationships.create', "
    "'entities.relationships.end', 'entities.relationships.revise', 'entities.resolve', "
    "'entities.restore', 'entities.search', 'entities.split', 'entities.split.preview', "
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', "
    "'entities.update', 'files.copy', 'files.download.begin', 'files.history', 'files.list', "
    "'files.mkdir', 'files.move', 'files.preview', 'files.publication.begin', "
    "'files.publication.cancel', 'files.publication.finalize', 'files.publication.stage', "
    "'files.publication.status', 'files.rename', 'files.restore', 'files.search', "
    "'files.stat', 'files.trash', 'files.upload.abort', 'files.upload.begin', "
    "'files.upload.finalize', 'files.workspaces.list', 'files.write_text', "
    "'goodnotes.complete', 'goodnotes.content', 'goodnotes.correct', "
    "'goodnotes.notebooks.list', 'goodnotes.pages.list', 'goodnotes.propose', "
    "'goodnotes.pull', 'goodnotes.read', 'goodnotes.runs.list', 'goodnotes.search', "
    "'goodnotes.status', 'goodnotes.work', 'gsqs.start', 'gsqs.status', 'issues.close', "
    "'issues.closure_readiness', 'issues.create', 'issues.handoffs.correct', "
    "'issues.handoffs.list', 'issues.handoffs.record', 'issues.history', 'issues.list', "
    "'issues.memberships.add', 'issues.memberships.confirm', 'issues.memberships.correct', "
    "'issues.memberships.end', 'issues.project_links.add', 'issues.project_links.confirm', "
    "'issues.project_links.end', 'issues.read', 'issues.reopen', 'issues.timeline', "
    "'issues.update', 'issues.work.create_commitment', 'issues.work.create_task', "
    "'knowledge.assertions.create', 'knowledge.assertions.history', "
    "'knowledge.assertions.list', 'knowledge.assertions.read', 'knowledge.assertions.reveal', "
    "'knowledge.assertions.search', 'knowledge.assertions.submit', 'knowledge.coverage', "
    "'knowledge.discovery.checkpoint', 'knowledge.entity_links.read', 'knowledge.read', "
    "'knowledge.reveal', 'knowledge.search', 'knowledge.semantic_search', "
    "'meetings.context.read', 'meetings.create', 'meetings.list', "
    "'meetings.notes.read_version', 'meetings.notes.versions', 'meetings.provider.bind', "
    "'meetings.provider.reconcile', 'meetings.provider.review', 'meetings.read', "
    "'meetings.record.read', 'meetings.search', 'meetings.series.update', "
    "'meetings.transcript.attach', 'meetings.update', 'native_sources.backfill', "
    "'native_sources.configure', 'native_sources.disable', 'native_sources.discover', "
    "'native_sources.pause', 'native_sources.preflight', 'native_sources.reconcile', "
    "'native_sources.resume', 'native_sources.retry', 'native_sources.status', "
    "'native_sources.sync', 'notebooks.transcription.pages', "
    "'notebooks.transcription.pending', 'notebooks.transcription.submit', 'prep.gaps.due', "
    "'prep.gaps.report', 'prep.gaps.search', 'prep.lesson.veto', 'prep.lessons.list', "
    "'prep.plan.read', 'prep.plan.refine', 'prep.review.disputes', 'prep.review.lease', "
    "'prep.review.packet.read', 'prep.review.read', 'prep.review.rule', 'prep.review.submit', "
    "'prep.reviews.due', 'prep.run.read', 'prep.run.submit', 'prep.trends.read', "
    "'programs.members.resolve', 'programs.overview', 'project_controls.configure', "
    "'project_controls.status', 'project_documents.changes', "
    "'project_documents.content_search', 'project_documents.corpus_search', "
    "'project_documents.coverage', 'project_documents.family', 'project_documents.read', "
    "'project_documents.register', 'project_documents.related', 'project_documents.search', "
    "'project_documents.status', 'project_reports.catalog', 'project_reports.compare', "
    "'project_reports.coverage', 'project_reports.query', 'project_reports.record_history', "
    "'record_events.list', 'record_events.provenance', 'records.associations.assert', "
    "'records.associations.confirm', 'records.associations.contest', "
    "'records.associations.correct', 'records.associations.end', "
    "'records.associations.history', 'records.associations.reinstate', "
    "'records.backfill.plan', 'records.backfill.report', 'records.cite', 'records.lineage', "
    "'records.lineage.related', 'relationship_memory.archive', 'relationship_memory.create', "
    "'relationship_memory.get', 'relationship_memory.history', 'relationship_memory.list', "
    "'relationship_memory.propose', 'relationship_memory.restore', "
    "'relationship_memory.revise', 'relationship_memory.search', 'reports.archive', "
    "'reports.begin_cycle', 'reports.commit', 'reports.delete', 'reports.history', "
    "'reports.hold.place', 'reports.hold.release', 'reports.latest', 'reports.list', "
    "'reports.manifest', 'reports.publish', 'reports.read', 'reports.record_run_state', "
    "'reports.resolve_set', 'reports.restore', 'reports.retention.get', "
    "'reports.retention.set', 'reports.search', 'reports.transfer.abort', "
    "'reports.transfer.append', 'reports.transfer.begin', 'reports.transfer.finalize', "
    "'reports.transfer.read_chunk', 'reports.types.create', 'reports.types.list', "
    "'reports.update', 'review.decide', 'review.list', 'schedule_activities.history', "
    "'schedule_activities.list', 'schedule_baselines.approve', 'schedule_baselines.compare', "
    "'schedule_baselines.governing', 'schedule_baselines.list', 'schedule_baselines.propose', "
    "'schedule_baselines.read', 'schedule_baselines.reject', 'schedule_baselines.revoke', "
    "'schedule_baselines.set_governing', 'schedule_baselines.withdraw', "
    "'schedule_changes.list', 'schedule_cpm_runs.activities', 'schedule_cpm_runs.create', "
    "'schedule_cpm_runs.read', 'schedule_p6_activities.list', 'schedule_p6_calendars.list', "
    "'schedule_p6_field_values.list', 'schedule_p6_fields.available', "
    "'schedule_p6_fields.set_captured', 'schedule_p6_relationships.list', "
    "'schedule_publications.import', 'schedule_publications.import_p6', "
    "'schedule_publications.list', 'schedule_publications.read', "
    "'schedule_scenario_outputs.list', 'schedule_scenario_outputs.read', "
    "'schedule_scenario_outputs.record', 'schedule_scenario_versions.activities', "
    "'schedule_scenario_versions.changes', 'schedule_scenario_versions.create', "
    "'schedule_scenario_versions.read', 'schedule_scenario_versions.relationships', "
    "'schedule_scenarios.create', 'schedule_scenarios.list', 'schedule_scenarios.read', "
    "'schedule_series.current', 'schedule_series.list', 'schedule_series.match_decisions', "
    "'sources.enroll', 'sources.fetch', 'sources.list', 'sources.metadata', 'sources.status', "
    "'standup_signals.list', 'standup_signals.pack', 'standup_signals.review', "
    "'tasks.bulk_confirm', 'tasks.bulk_preview', 'tasks.comments.create', "
    "'tasks.comments.list', 'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', "
    "'tasks.search', 'tasks.transition', 'tasks.update')"
)
_PURPOSES_BEFORE_THIS_REVISION: Final = (
    "purpose IN ("
    "'bounded_enrollment', 'canvas_workspace_authoring', 'canvas_workspace_read', "
    "'capture_authoring', 'capture_review', 'commitment_authoring', 'commitment_read', "
    "'communications_read', 'communications_status_authoring', 'constraint_authoring', "
    "'constraint_read', 'constraint_sync_authoring', 'constraint_sync_read', "
    "'content_extraction', 'context_preference', 'context_preparation', "
    "'continuity_authoring', 'document_authoring', 'document_read', 'entity_authoring', "
    "'entity_identity_correction', 'entity_observation_ingest', 'entity_proposal', "
    "'entity_read', 'file_workspace_authoring', 'file_workspace_read', 'goodnotes_browse', "
    "'goodnotes_content', 'goodnotes_correction', 'goodnotes_proposal', 'goodnotes_pull', "
    "'goodnotes_pull_observation', 'goodnotes_read', 'goodnotes_work', 'gsqs_b0_execution', "
    "'gsqs_b0_observation', 'issue_authoring', 'issue_read', 'issue_work_authoring', "
    "'knowledge_assertion_authoring', 'knowledge_assertion_observation', "
    "'knowledge_assertion_read', 'knowledge_read', 'knowledge_search', 'lineage_backfill', "
    "'meeting_authoring', 'meeting_note_history_read', 'meeting_prep_planning', "
    "'meeting_prep_review', 'meeting_prep_review_authoring', 'meeting_read', "
    "'meeting_record_read', 'program_reporting_read', 'project_documents_read', "
    "'project_reports_read', 'record_event_provenance_read', 'record_event_read', "
    "'record_lineage_authoring', 'record_lineage_read', 'relationship_memory_authoring', "
    "'relationship_memory_proposal', 'relationship_memory_read', 'report_authoring', "
    "'report_hold', 'report_lifecycle', 'report_read', 'report_retention', "
    "'review_disposition', 'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', 'semantic_search_read', "
    "'source_inspection', 'standup_signals_authoring', 'standup_signals_read', "
    "'status_observation', 'task_authoring', 'task_read')"
)
_PURPOSES_AT_THIS_REVISION: Final = (
    "purpose IN ("
    "'bounded_enrollment', 'canvas_workspace_authoring', 'canvas_workspace_read', "
    "'capture_authoring', 'capture_review', 'commitment_authoring', 'commitment_read', "
    "'communications_read', 'communications_status_authoring', 'constraint_authoring', "
    "'constraint_read', 'constraint_sync_authoring', 'constraint_sync_read', "
    "'content_extraction', 'context_preference', 'context_preparation', "
    "'continuity_authoring', 'document_authoring', 'document_read', 'entity_authoring', "
    "'entity_identity_correction', 'entity_observation_ingest', 'entity_proposal', "
    "'entity_read', 'file_publication_authoring', 'file_publication_read', "
    "'file_workspace_authoring', 'file_workspace_read', 'goodnotes_browse', "
    "'goodnotes_content', 'goodnotes_correction', 'goodnotes_proposal', 'goodnotes_pull', "
    "'goodnotes_pull_observation', 'goodnotes_read', 'goodnotes_work', 'gsqs_b0_execution', "
    "'gsqs_b0_observation', 'issue_authoring', 'issue_read', 'issue_work_authoring', "
    "'knowledge_assertion_authoring', 'knowledge_assertion_observation', "
    "'knowledge_assertion_read', 'knowledge_read', 'knowledge_search', 'lineage_backfill', "
    "'meeting_authoring', 'meeting_note_history_read', 'meeting_prep_planning', "
    "'meeting_prep_review', 'meeting_prep_review_authoring', 'meeting_read', "
    "'meeting_record_read', 'program_reporting_read', 'project_documents_read', "
    "'project_reports_read', 'record_event_provenance_read', 'record_event_read', "
    "'record_lineage_authoring', 'record_lineage_read', 'relationship_memory_authoring', "
    "'relationship_memory_proposal', 'relationship_memory_read', 'report_authoring', "
    "'report_hold', 'report_lifecycle', 'report_read', 'report_retention', "
    "'review_disposition', 'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', 'semantic_search_read', "
    "'source_inspection', 'standup_signals_authoring', 'standup_signals_read', "
    "'status_observation', 'task_authoring', 'task_read')"
)
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN (
                    'files.publication.begin',
                    'files.publication.cancel',
                    'files.publication.finalize',
                    'files.publication.stage',
                    'files.publication.status')
               OR purpose IN ('file_publication_authoring', 'file_publication_read')) THEN
        RAISE EXCEPTION 'files.publication audit history exists; refusing to downgrade 4e8d21b7c06f'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(name: str, expression: str) -> None:
    op.drop_constraint(name, "audit_events", schema="knowledge", type_="check")
    op.create_check_constraint(name, "audit_events", expression, schema="knowledge")


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_AUDIT)
    _restate("capability_is_known", _CAPABILITIES_AT_THIS_REVISION)
    _restate("purpose_is_known", _PURPOSES_AT_THIS_REVISION)
    op.execute(_TABLE)
    op.execute(_INDEX)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_AUDIT)
    op.execute(_REFUSE_DOWNGRADE)
    _restate("purpose_is_known", _PURPOSES_BEFORE_THIS_REVISION)
    _restate("capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    op.execute("DROP TABLE knowledge.file_publication_snapshots")
