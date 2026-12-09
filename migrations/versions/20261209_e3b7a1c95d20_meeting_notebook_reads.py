"""Notebook reads, their page images and client transcriptions (WP-RMNT-1).

Revision ID: e3b7a1c95d20
Revises: 5c1e7a9d3b42
Create Date: 2026-12-09

The one additive revision of WP-RMNT-1, on the sole head `5c1e7a9d3b42`
(PREPLOOP WP5/WP6). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `5c1e7a9d3b42`; then takes `ACCESS
   EXCLUSIVE` on `audit_events`, the one existing table it alters;
2. creates `meeting_notebook_reads` -- one row per (notebook remote path, ink
   set version) of a Principal: the Meeting (`ON DELETE RESTRICT`), the
   notebook, the ink set digest and pages, the cloud identity seen, the status
   (`pending`, `transcribed`, `appended`, `stale`, `failed`) and a partial
   UNIQUE index that allows one non-stale read per notebook;
3. creates `meeting_notebook_read_pages` -- the PNG of each ink page of a read
   (bounded at 1.5 MB, the `goodnotes_page_rasters` precedent of keeping a
   served raster in the database), with the page's typed context text;
4. creates `meeting_notebook_transcriptions` -- each client submission: the
   read, its version and ink set, the client id taken from the token, the
   schema, the canonical JSON and its digest (UNIQUE per read: a submit is
   idempotent by content);
5. guards the page and transcription tables: no UPDATE, DELETE or TRUNCATE;
6. restates `audit_events.capability_is_known` with the frozen sorted set of
   362 names (the 359 `5c1e7a9d3b42` admitted plus
   `notebooks.transcription.pages`, `notebooks.transcription.pending` and
   `notebooks.transcription.submit`). No purpose is added: the two reads reuse
   `meeting_record_read` and the submit `meeting_authoring`.

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
Every closed set is a frozen literal and this revision imports nothing from the
live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any read, page, transcription or
audit event naming a capability this revision admits exists. Otherwise it drops
exactly what `upgrade` created, in reverse order, and restores the previous
CHECK.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "e3b7a1c95d20"
down_revision: str | None = "5c1e7a9d3b42"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"
_SHA: Final = "^[0-9a-f]{64}$"

_READS_DDL: Final = f"""
    CREATE TABLE knowledge.meeting_notebook_reads (
      read_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      remote_path TEXT NOT NULL,
      notebook_name TEXT NOT NULL,
      version INTEGER NOT NULL,
      status TEXT NOT NULL,
      reason_code TEXT,
      ink_set_sha256 TEXT NOT NULL,
      ink_pages INTEGER[] NOT NULL,
      page_count INTEGER NOT NULL,
      document_id TEXT NOT NULL,
      remote_modified_client TEXT,
      annotations_sha256 TEXT NOT NULL,
      nas_folder TEXT,
      exported_transcription_id TEXT,
      nas_refusal TEXT,
      export_attempted_at TIMESTAMP WITH TIME ZONE,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT meeting_notebook_reads_pkey PRIMARY KEY (read_id),
      CONSTRAINT read_id_is_an_opaque_identifier CHECK (read_id ~ '^nbrd_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_notebook_read_remote_path_is_bounded CHECK (length(remote_path) BETWEEN 2 AND
        1024 AND remote_path LIKE '/%'),
      CONSTRAINT a_notebook_read_name_is_bounded CHECK (length(notebook_name) BETWEEN 1 AND 255),
      CONSTRAINT a_notebook_read_version_is_positive CHECK (version >= 1),
      CONSTRAINT a_notebook_read_status_is_known CHECK (status IN ('pending', 'transcribed',
        'appended', 'stale', 'failed')),
      CONSTRAINT a_notebook_read_reason_is_a_token CHECK (reason_code IS NULL OR reason_code ~
        '^[a-z][a-z0-9_]{{0,63}}$'),
      CONSTRAINT a_notebook_read_ink_digest_is_sha256 CHECK (ink_set_sha256 ~ '{_SHA}'),
      CONSTRAINT a_notebook_read_annotations_digest_is_sha256 CHECK (annotations_sha256 ~
        '{_SHA}'),
      CONSTRAINT a_notebook_read_has_bounded_ink_pages CHECK (cardinality(ink_pages) BETWEEN 1
        AND 200 AND array_position(ink_pages, NULL) IS NULL),
      CONSTRAINT a_notebook_read_page_count_is_bounded CHECK (page_count BETWEEN 1 AND 1000),
      CONSTRAINT a_notebook_read_document_id_is_bounded CHECK (length(document_id) BETWEEN 1 AND
        128),
      CONSTRAINT a_notebook_read_mtime_is_bounded CHECK (remote_modified_client IS NULL OR
        length(remote_modified_client) BETWEEN 1 AND 64),
      CONSTRAINT a_notebook_read_nas_folder_is_bounded CHECK (nas_folder IS NULL OR
        length(nas_folder) BETWEEN 1 AND 1024),
      CONSTRAINT a_notebook_read_export_is_an_identifier CHECK (exported_transcription_id IS
        NULL OR exported_transcription_id ~ '^nbtx_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_notebook_read_nas_refusal_is_a_token CHECK (nas_refusal IS NULL OR
        nas_refusal ~ '^nas_[a-z0-9_]{{1,60}}$'),
      CONSTRAINT a_notebook_read_updates_after_it_is_made CHECK (updated_at >= created_at),
      CONSTRAINT meeting_notebook_reads_principal_read_is_unique UNIQUE (principal_id, read_id),
      CONSTRAINT one_notebook_read_per_path_and_version UNIQUE (principal_id, remote_path,
        version),
      CONSTRAINT a_notebook_read_belongs_to_a_meeting_of_its_principal FOREIGN KEY (meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON DELETE RESTRICT
    )
    """

_PAGES_DDL: Final = f"""
    CREATE TABLE knowledge.meeting_notebook_read_pages (
      principal_id TEXT NOT NULL,
      read_id TEXT NOT NULL,
      page INTEGER NOT NULL,
      png_bytes BYTEA NOT NULL,
      png_sha256 TEXT NOT NULL,
      byte_length INTEGER NOT NULL,
      width INTEGER NOT NULL,
      height INTEGER NOT NULL,
      typed_text TEXT NOT NULL,
      heading TEXT,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT meeting_notebook_read_pages_pkey PRIMARY KEY (principal_id, read_id, page),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_notebook_read_page_is_positive CHECK (page BETWEEN 1 AND 1000),
      CONSTRAINT a_notebook_read_page_digest_is_sha256 CHECK (png_sha256 ~ '{_SHA}'),
      CONSTRAINT a_notebook_read_page_png_is_capped CHECK (byte_length BETWEEN 1 AND 1500000),
      CONSTRAINT a_notebook_read_page_bytes_match_length CHECK (octet_length(png_bytes) =
        byte_length),
      CONSTRAINT a_notebook_read_page_size_is_bounded CHECK (width BETWEEN 1 AND 4096 AND height
        BETWEEN 1 AND 4096),
      CONSTRAINT a_notebook_read_page_text_is_bounded CHECK (length(typed_text) <= 8000),
      CONSTRAINT a_notebook_read_page_heading_is_bounded CHECK (heading IS NULL OR
        length(heading) BETWEEN 1 AND 120),
      CONSTRAINT a_notebook_read_page_belongs_to_a_read_of_its_principal FOREIGN KEY
        (principal_id, read_id) REFERENCES knowledge.meeting_notebook_reads (principal_id,
        read_id) ON DELETE RESTRICT
    )
    """

_TRANSCRIPTIONS_DDL: Final = f"""
    CREATE TABLE knowledge.meeting_notebook_transcriptions (
      transcription_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      read_id TEXT NOT NULL,
      version INTEGER NOT NULL,
      ink_set_sha256 TEXT NOT NULL,
      client_id TEXT NOT NULL,
      schema_version TEXT NOT NULL,
      document JSONB NOT NULL,
      document_sha256 TEXT NOT NULL,
      entry_count INTEGER NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT meeting_notebook_transcriptions_pkey PRIMARY KEY (transcription_id),
      CONSTRAINT transcription_id_is_an_opaque_identifier CHECK (transcription_id ~
        '^nbtx_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_notebook_transcription_version_is_positive CHECK (version >= 1),
      CONSTRAINT a_notebook_transcription_ink_digest_is_sha256 CHECK (ink_set_sha256 ~ '{_SHA}'),
      CONSTRAINT a_notebook_transcription_client_is_bounded CHECK (length(client_id) BETWEEN 1
        AND 200),
      CONSTRAINT a_notebook_transcription_schema_is_known CHECK (schema_version =
        'notebook_transcription_v1'),
      CONSTRAINT a_notebook_transcription_is_a_bounded_object CHECK (jsonb_typeof(document) =
        'object' AND octet_length(document::text) <= 400000),
      CONSTRAINT a_notebook_transcription_digest_is_sha256 CHECK (document_sha256 ~ '{_SHA}'),
      CONSTRAINT a_notebook_transcription_entry_count_is_bounded CHECK (entry_count BETWEEN 0 AND
        2000),
      CONSTRAINT meeting_notebook_transcriptions_principal_id_is_unique UNIQUE (principal_id,
        transcription_id),
      CONSTRAINT one_notebook_transcription_per_read_and_content UNIQUE (principal_id, read_id,
        document_sha256),
      CONSTRAINT a_notebook_transcription_belongs_to_a_read_of_its_principal FOREIGN KEY
        (principal_id, read_id) REFERENCES knowledge.meeting_notebook_reads (principal_id,
        read_id) ON DELETE RESTRICT
    )
    """

_INDEXES: Final = (
    (
        "CREATE UNIQUE INDEX one_live_notebook_read_per_path ON "
        "knowledge.meeting_notebook_reads (principal_id, remote_path) WHERE status <> 'stale'"
    ),
    (
        "CREATE INDEX meeting_notebook_reads_by_status ON knowledge.meeting_notebook_reads "
        "(principal_id, status, created_at)"
    ),
)

_GUARD_FUNCTION: Final = "meeting_notebook_read_records_are_append_only"
#: Insert-only tables: no UPDATE, no DELETE, no TRUNCATE.
_APPEND_ONLY: Final = ("meeting_notebook_read_pages", "meeting_notebook_transcriptions")

_GUARDS: Final = (
    f"""
    CREATE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION '% refuses %', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
    END; $$
    """,
    *(
        f"""
        CREATE TRIGGER {table}_are_append_only
          BEFORE UPDATE OR DELETE ON {SCHEMA}.{table}
          FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
        """
        for table in _APPEND_ONLY
    ),
    *(
        f"""
        CREATE TRIGGER {table}_refuse_truncate
          BEFORE TRUNCATE ON {SCHEMA}.{table}
          FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
        """
        for table in _APPEND_ONLY
    ),
)

_DROP_GUARDS: Final = (
    *(f"DROP TRIGGER {table}_refuse_truncate ON {SCHEMA}.{table}" for table in _APPEND_ONLY),
    *(f"DROP TRIGGER {table}_are_append_only ON {SCHEMA}.{table}" for table in _APPEND_ONLY),
    f"DROP FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()",
)

# ---- the vocabularies, frozen -------------------------------------------------------

_CAPABILITIES_BEFORE_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', "
    "'capture.archive', 'capture.create', 'capture.list', 'capture.read', "
    "'capture.restore', 'capture.revise', 'capture.search', 'commitments.close', "
    "'commitments.create', 'commitments.history', 'commitments.list', "
    "'commitments.read', 'commitments.search', 'commitments.update', "
    "'commitments.v2.list', 'commitments.v2.read', 'commitments.v2.search', "
    "'commitments.v2.waiting_on', 'commitments.waiting_on', 'communications.coverage', "
    "'communications.read', 'communications.search', "
    "'communications.status.clear_override', 'communications.status.set_override', "
    "'constraint_categories.create', 'constraint_categories.deactivate', "
    "'constraint_categories.list', 'constraint_categories.reorder', "
    "'constraint_categories.update', 'constraint_external_refs.bind', "
    "'constraint_external_refs.list', 'constraint_external_refs.resolve', "
    "'constraint_external_refs.unbind', 'constraint_signals.list', "
    "'constraint_signals.review', 'constraint_sync.acknowledge', "
    "'constraint_sync.apply', 'constraint_sync.conflicts', 'constraint_sync.delta', "
    "'constraint_sync.preview', 'constraint_sync.resolve', 'constraint_sync.state', "
    "'constraints.close', 'constraints.close_follow_up', 'constraints.create', "
    "'constraints.create_published', 'constraints.history', 'constraints.list', "
    "'constraints.overview', 'constraints.portfolio_list', "
    "'constraints.portfolio_overview', 'constraints.portfolio_search', "
    "'constraints.publish', 'constraints.read', 'constraints.reopen', "
    "'constraints.search', 'constraints.transition', 'constraints.update', "
    "'constraints.void', 'context.feedback', 'context.prepare', 'continuity.projects', "
    "'continuity.projects.close', 'continuity.projects.create', "
    "'continuity.projects.read', 'continuity.projects.update', 'continuity.pulse', "
    "'continuity.situations', 'continuity.situations.create', 'continuity.tasks.create', "
    "'documents.archive', 'documents.create', 'documents.list', 'documents.read', "
    "'documents.restore', 'documents.revise', 'entities.addresses.add', "
    "'entities.addresses.list', 'entities.addresses.retire', "
    "'entities.addresses.revise', 'entities.affiliations.create', "
    "'entities.affiliations.end', 'entities.affiliations.revise', "
    "'entities.aliases.add', 'entities.aliases.list', 'entities.aliases.retire', "
    "'entities.aliases.supersede', 'entities.archive', 'entities.assignments.create', "
    "'entities.assignments.end', 'entities.assignments.list', "
    "'entities.assignments.revise', 'entities.communication.add', "
    "'entities.communication.list', 'entities.communication.retire', "
    "'entities.communication.revise', 'entities.context', 'entities.create', "
    "'entities.get', 'entities.graph', 'entities.identifiers.bind', "
    "'entities.identifiers.list', 'entities.identifiers.retire', "
    "'entities.identifiers.supersede', 'entities.identity_history', 'entities.merge', "
    "'entities.merge.preview', 'entities.names.add', 'entities.names.list', "
    "'entities.names.retire', 'entities.names.supersede', 'entities.observations.list', "
    "'entities.observe', 'entities.participations.create', "
    "'entities.participations.end', 'entities.participations.list', "
    "'entities.participations.revise', 'entities.profile', 'entities.proposals.create', "
    "'entities.relationships', 'entities.relationships.create', "
    "'entities.relationships.end', 'entities.relationships.revise', 'entities.resolve', "
    "'entities.restore', 'entities.search', 'entities.split', 'entities.split.preview', "
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', "
    "'entities.update', 'files.copy', 'files.download.begin', 'files.history', "
    "'files.list', 'files.mkdir', 'files.move', 'files.preview', 'files.rename', "
    "'files.restore', 'files.search', 'files.stat', 'files.trash', 'files.upload.abort', "
    "'files.upload.begin', 'files.upload.finalize', 'files.workspaces.list', "
    "'files.write_text', 'goodnotes.complete', 'goodnotes.content', 'goodnotes.correct', "
    "'goodnotes.notebooks.list', 'goodnotes.pages.list', 'goodnotes.propose', "
    "'goodnotes.pull', 'goodnotes.read', 'goodnotes.runs.list', 'goodnotes.search', "
    "'goodnotes.status', 'goodnotes.work', 'gsqs.start', 'gsqs.status', 'issues.close', "
    "'issues.closure_readiness', 'issues.create', 'issues.handoffs.correct', "
    "'issues.handoffs.list', 'issues.handoffs.record', 'issues.history', 'issues.list', "
    "'issues.memberships.add', 'issues.memberships.confirm', "
    "'issues.memberships.correct', 'issues.memberships.end', 'issues.project_links.add', "
    "'issues.project_links.confirm', 'issues.project_links.end', 'issues.read', "
    "'issues.reopen', 'issues.timeline', 'issues.update', "
    "'issues.work.create_commitment', 'issues.work.create_task', "
    "'knowledge.assertions.create', 'knowledge.assertions.history', "
    "'knowledge.assertions.list', 'knowledge.assertions.read', "
    "'knowledge.assertions.reveal', 'knowledge.assertions.search', "
    "'knowledge.assertions.submit', 'knowledge.coverage', "
    "'knowledge.discovery.checkpoint', 'knowledge.read', 'knowledge.reveal', "
    "'knowledge.search', 'knowledge.semantic_search', 'meetings.context.read', "
    "'meetings.create', 'meetings.list', 'meetings.notes.read_version', "
    "'meetings.notes.versions', 'meetings.provider.bind', 'meetings.provider.reconcile', "
    "'meetings.provider.review', 'meetings.read', 'meetings.record.read', "
    "'meetings.search', 'meetings.series.update', 'meetings.transcript.attach', "
    "'meetings.update', 'native_sources.backfill', 'native_sources.configure', "
    "'native_sources.disable', 'native_sources.discover', 'native_sources.pause', "
    "'native_sources.preflight', 'native_sources.reconcile', 'native_sources.resume', "
    "'native_sources.retry', 'native_sources.status', 'native_sources.sync', "
    "'prep.gaps.due', 'prep.gaps.report', 'prep.gaps.search', 'prep.lesson.veto', "
    "'prep.lessons.list', 'prep.plan.read', 'prep.plan.refine', 'prep.review.disputes', "
    "'prep.review.lease', 'prep.review.packet.read', 'prep.review.read', "
    "'prep.review.rule', 'prep.review.submit', 'prep.reviews.due', 'prep.run.read', "
    "'prep.run.submit', 'prep.trends.read', 'programs.members.resolve', "
    "'programs.overview', 'project_controls.configure', 'project_controls.status', "
    "'project_reports.catalog', 'project_reports.compare', 'project_reports.coverage', "
    "'project_reports.query', 'project_reports.record_history', 'record_events.list', "
    "'record_events.provenance', 'records.associations.assert', "
    "'records.associations.confirm', 'records.associations.contest', "
    "'records.associations.correct', 'records.associations.end', "
    "'records.associations.history', 'records.associations.reinstate', "
    "'records.backfill.plan', 'records.backfill.report', 'records.lineage', "
    "'records.lineage.related', 'relationship_memory.archive', "
    "'relationship_memory.create', 'relationship_memory.get', "
    "'relationship_memory.history', 'relationship_memory.list', "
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
    "'schedule_activities.list', 'schedule_baselines.approve', "
    "'schedule_baselines.compare', 'schedule_baselines.governing', "
    "'schedule_baselines.list', 'schedule_baselines.propose', 'schedule_baselines.read', "
    "'schedule_baselines.reject', 'schedule_baselines.revoke', "
    "'schedule_baselines.set_governing', 'schedule_baselines.withdraw', "
    "'schedule_changes.list', 'schedule_cpm_runs.activities', "
    "'schedule_cpm_runs.create', 'schedule_cpm_runs.read', "
    "'schedule_p6_activities.list', 'schedule_p6_calendars.list', "
    "'schedule_p6_field_values.list', 'schedule_p6_fields.available', "
    "'schedule_p6_fields.set_captured', 'schedule_p6_relationships.list', "
    "'schedule_publications.import', 'schedule_publications.import_p6', "
    "'schedule_publications.list', 'schedule_publications.read', "
    "'schedule_scenario_outputs.list', 'schedule_scenario_outputs.read', "
    "'schedule_scenario_outputs.record', 'schedule_scenario_versions.activities', "
    "'schedule_scenario_versions.changes', 'schedule_scenario_versions.create', "
    "'schedule_scenario_versions.read', 'schedule_scenario_versions.relationships', "
    "'schedule_scenarios.create', 'schedule_scenarios.list', 'schedule_scenarios.read', "
    "'schedule_series.current', 'schedule_series.list', "
    "'schedule_series.match_decisions', 'sources.enroll', 'sources.fetch', "
    "'sources.list', 'sources.metadata', 'sources.status', 'standup_signals.list', "
    "'standup_signals.pack', 'standup_signals.review', 'tasks.bulk_confirm', "
    "'tasks.bulk_preview', 'tasks.comments.create', 'tasks.comments.list', "
    "'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', 'tasks.search', "
    "'tasks.transition', 'tasks.update')"
)

_CAPABILITIES_AT_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', "
    "'capture.archive', 'capture.create', 'capture.list', 'capture.read', "
    "'capture.restore', 'capture.revise', 'capture.search', 'commitments.close', "
    "'commitments.create', 'commitments.history', 'commitments.list', "
    "'commitments.read', 'commitments.search', 'commitments.update', "
    "'commitments.v2.list', 'commitments.v2.read', 'commitments.v2.search', "
    "'commitments.v2.waiting_on', 'commitments.waiting_on', 'communications.coverage', "
    "'communications.read', 'communications.search', "
    "'communications.status.clear_override', 'communications.status.set_override', "
    "'constraint_categories.create', 'constraint_categories.deactivate', "
    "'constraint_categories.list', 'constraint_categories.reorder', "
    "'constraint_categories.update', 'constraint_external_refs.bind', "
    "'constraint_external_refs.list', 'constraint_external_refs.resolve', "
    "'constraint_external_refs.unbind', 'constraint_signals.list', "
    "'constraint_signals.review', 'constraint_sync.acknowledge', "
    "'constraint_sync.apply', 'constraint_sync.conflicts', 'constraint_sync.delta', "
    "'constraint_sync.preview', 'constraint_sync.resolve', 'constraint_sync.state', "
    "'constraints.close', 'constraints.close_follow_up', 'constraints.create', "
    "'constraints.create_published', 'constraints.history', 'constraints.list', "
    "'constraints.overview', 'constraints.portfolio_list', "
    "'constraints.portfolio_overview', 'constraints.portfolio_search', "
    "'constraints.publish', 'constraints.read', 'constraints.reopen', "
    "'constraints.search', 'constraints.transition', 'constraints.update', "
    "'constraints.void', 'context.feedback', 'context.prepare', 'continuity.projects', "
    "'continuity.projects.close', 'continuity.projects.create', "
    "'continuity.projects.read', 'continuity.projects.update', 'continuity.pulse', "
    "'continuity.situations', 'continuity.situations.create', 'continuity.tasks.create', "
    "'documents.archive', 'documents.create', 'documents.list', 'documents.read', "
    "'documents.restore', 'documents.revise', 'entities.addresses.add', "
    "'entities.addresses.list', 'entities.addresses.retire', "
    "'entities.addresses.revise', 'entities.affiliations.create', "
    "'entities.affiliations.end', 'entities.affiliations.revise', "
    "'entities.aliases.add', 'entities.aliases.list', 'entities.aliases.retire', "
    "'entities.aliases.supersede', 'entities.archive', 'entities.assignments.create', "
    "'entities.assignments.end', 'entities.assignments.list', "
    "'entities.assignments.revise', 'entities.communication.add', "
    "'entities.communication.list', 'entities.communication.retire', "
    "'entities.communication.revise', 'entities.context', 'entities.create', "
    "'entities.get', 'entities.graph', 'entities.identifiers.bind', "
    "'entities.identifiers.list', 'entities.identifiers.retire', "
    "'entities.identifiers.supersede', 'entities.identity_history', 'entities.merge', "
    "'entities.merge.preview', 'entities.names.add', 'entities.names.list', "
    "'entities.names.retire', 'entities.names.supersede', 'entities.observations.list', "
    "'entities.observe', 'entities.participations.create', "
    "'entities.participations.end', 'entities.participations.list', "
    "'entities.participations.revise', 'entities.profile', 'entities.proposals.create', "
    "'entities.relationships', 'entities.relationships.create', "
    "'entities.relationships.end', 'entities.relationships.revise', 'entities.resolve', "
    "'entities.restore', 'entities.search', 'entities.split', 'entities.split.preview', "
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', "
    "'entities.update', 'files.copy', 'files.download.begin', 'files.history', "
    "'files.list', 'files.mkdir', 'files.move', 'files.preview', 'files.rename', "
    "'files.restore', 'files.search', 'files.stat', 'files.trash', 'files.upload.abort', "
    "'files.upload.begin', 'files.upload.finalize', 'files.workspaces.list', "
    "'files.write_text', 'goodnotes.complete', 'goodnotes.content', 'goodnotes.correct', "
    "'goodnotes.notebooks.list', 'goodnotes.pages.list', 'goodnotes.propose', "
    "'goodnotes.pull', 'goodnotes.read', 'goodnotes.runs.list', 'goodnotes.search', "
    "'goodnotes.status', 'goodnotes.work', 'gsqs.start', 'gsqs.status', 'issues.close', "
    "'issues.closure_readiness', 'issues.create', 'issues.handoffs.correct', "
    "'issues.handoffs.list', 'issues.handoffs.record', 'issues.history', 'issues.list', "
    "'issues.memberships.add', 'issues.memberships.confirm', "
    "'issues.memberships.correct', 'issues.memberships.end', 'issues.project_links.add', "
    "'issues.project_links.confirm', 'issues.project_links.end', 'issues.read', "
    "'issues.reopen', 'issues.timeline', 'issues.update', "
    "'issues.work.create_commitment', 'issues.work.create_task', "
    "'knowledge.assertions.create', 'knowledge.assertions.history', "
    "'knowledge.assertions.list', 'knowledge.assertions.read', "
    "'knowledge.assertions.reveal', 'knowledge.assertions.search', "
    "'knowledge.assertions.submit', 'knowledge.coverage', "
    "'knowledge.discovery.checkpoint', 'knowledge.read', 'knowledge.reveal', "
    "'knowledge.search', 'knowledge.semantic_search', 'meetings.context.read', "
    "'meetings.create', 'meetings.list', 'meetings.notes.read_version', "
    "'meetings.notes.versions', 'meetings.provider.bind', 'meetings.provider.reconcile', "
    "'meetings.provider.review', 'meetings.read', 'meetings.record.read', "
    "'meetings.search', 'meetings.series.update', 'meetings.transcript.attach', "
    "'meetings.update', 'native_sources.backfill', 'native_sources.configure', "
    "'native_sources.disable', 'native_sources.discover', 'native_sources.pause', "
    "'native_sources.preflight', 'native_sources.reconcile', 'native_sources.resume', "
    "'native_sources.retry', 'native_sources.status', 'native_sources.sync', "
    "'notebooks.transcription.pages', 'notebooks.transcription.pending', "
    "'notebooks.transcription.submit', 'prep.gaps.due', 'prep.gaps.report', "
    "'prep.gaps.search', 'prep.lesson.veto', 'prep.lessons.list', 'prep.plan.read', "
    "'prep.plan.refine', 'prep.review.disputes', 'prep.review.lease', "
    "'prep.review.packet.read', 'prep.review.read', 'prep.review.rule', "
    "'prep.review.submit', 'prep.reviews.due', 'prep.run.read', 'prep.run.submit', "
    "'prep.trends.read', 'programs.members.resolve', 'programs.overview', "
    "'project_controls.configure', 'project_controls.status', 'project_reports.catalog', "
    "'project_reports.compare', 'project_reports.coverage', 'project_reports.query', "
    "'project_reports.record_history', 'record_events.list', 'record_events.provenance', "
    "'records.associations.assert', 'records.associations.confirm', "
    "'records.associations.contest', 'records.associations.correct', "
    "'records.associations.end', 'records.associations.history', "
    "'records.associations.reinstate', 'records.backfill.plan', "
    "'records.backfill.report', 'records.lineage', 'records.lineage.related', "
    "'relationship_memory.archive', 'relationship_memory.create', "
    "'relationship_memory.get', 'relationship_memory.history', "
    "'relationship_memory.list', 'relationship_memory.propose', "
    "'relationship_memory.restore', 'relationship_memory.revise', "
    "'relationship_memory.search', 'reports.archive', 'reports.begin_cycle', "
    "'reports.commit', 'reports.delete', 'reports.history', 'reports.hold.place', "
    "'reports.hold.release', 'reports.latest', 'reports.list', 'reports.manifest', "
    "'reports.publish', 'reports.read', 'reports.record_run_state', "
    "'reports.resolve_set', 'reports.restore', 'reports.retention.get', "
    "'reports.retention.set', 'reports.search', 'reports.transfer.abort', "
    "'reports.transfer.append', 'reports.transfer.begin', 'reports.transfer.finalize', "
    "'reports.transfer.read_chunk', 'reports.types.create', 'reports.types.list', "
    "'reports.update', 'review.decide', 'review.list', 'schedule_activities.history', "
    "'schedule_activities.list', 'schedule_baselines.approve', "
    "'schedule_baselines.compare', 'schedule_baselines.governing', "
    "'schedule_baselines.list', 'schedule_baselines.propose', 'schedule_baselines.read', "
    "'schedule_baselines.reject', 'schedule_baselines.revoke', "
    "'schedule_baselines.set_governing', 'schedule_baselines.withdraw', "
    "'schedule_changes.list', 'schedule_cpm_runs.activities', "
    "'schedule_cpm_runs.create', 'schedule_cpm_runs.read', "
    "'schedule_p6_activities.list', 'schedule_p6_calendars.list', "
    "'schedule_p6_field_values.list', 'schedule_p6_fields.available', "
    "'schedule_p6_fields.set_captured', 'schedule_p6_relationships.list', "
    "'schedule_publications.import', 'schedule_publications.import_p6', "
    "'schedule_publications.list', 'schedule_publications.read', "
    "'schedule_scenario_outputs.list', 'schedule_scenario_outputs.read', "
    "'schedule_scenario_outputs.record', 'schedule_scenario_versions.activities', "
    "'schedule_scenario_versions.changes', 'schedule_scenario_versions.create', "
    "'schedule_scenario_versions.read', 'schedule_scenario_versions.relationships', "
    "'schedule_scenarios.create', 'schedule_scenarios.list', 'schedule_scenarios.read', "
    "'schedule_series.current', 'schedule_series.list', "
    "'schedule_series.match_decisions', 'sources.enroll', 'sources.fetch', "
    "'sources.list', 'sources.metadata', 'sources.status', 'standup_signals.list', "
    "'standup_signals.pack', 'standup_signals.review', 'tasks.bulk_confirm', "
    "'tasks.bulk_preview', 'tasks.comments.create', 'tasks.comments.list', "
    "'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', 'tasks.search', "
    "'tasks.transition', 'tasks.update')"
)

#: The names this revision admits.
_NEW_CAPABILITIES: Final = (
    "notebooks.transcription.pages",
    "notebooks.transcription.pending",
    "notebooks.transcription.submit",
)

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while anything holds what `5c1e7a9d3b42` cannot, rather
#: than deleting reads, transcriptions or audit history to make it pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.meeting_notebook_reads)
         OR EXISTS (SELECT 1 FROM knowledge.meeting_notebook_read_pages)
         OR EXISTS (SELECT 1 FROM knowledge.meeting_notebook_transcriptions)
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('notebooks.transcription.pages',
                                 'notebooks.transcription.pending',
                                 'notebooks.transcription.submit')) THEN
        RAISE EXCEPTION 'notebook reads exist; refusing to downgrade e3b7a1c95d20'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(table: str, name: str, expression: str) -> None:
    op.drop_constraint(name, table, schema=SCHEMA, type_="check")
    op.create_check_constraint(name, table, expression, schema=SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(_READS_DDL)
    op.execute(_PAGES_DDL)
    op.execute(_TRANSCRIPTIONS_DDL)
    for statement in _INDEXES:
        op.execute(statement)
    for statement in _GUARDS:
        op.execute(statement)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(
        "LOCK TABLE knowledge.meeting_notebook_reads, knowledge.meeting_notebook_read_pages, "
        "knowledge.meeting_notebook_transcriptions IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    for statement in _DROP_GUARDS:
        op.execute(statement)
    op.execute(f"DROP TABLE {SCHEMA}.meeting_notebook_transcriptions RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.meeting_notebook_read_pages RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.meeting_notebook_reads RESTRICT")
