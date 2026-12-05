"""Meeting record: transcripts, record-ready pairs and the record read (PREPLOOP WP1).

Revision ID: 7e4b1c9d2a60
Revises: b17c9e04a2f6
Create Date: 2026-12-04

The one additive revision of PREPLOOP WP1, on the sole head `b17c9e04a2f6` (WP-CSIG). In
order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `b17c9e04a2f6`; then takes `ACCESS
   EXCLUSIVE` on `audit_events` and `record_events`, the two tables it alters;
2. creates `meeting_transcripts` -- one row per attached transcript version of
   a Meeting, partitioned by `principal_id` like its Meeting siblings: the
   workspace alias and path the bytes were read from, their SHA-256 and size,
   the detected format, utterance count and last offset, the recording fields
   as the publishing client stated them, the server-derived writer
   (`attached_by`), and the verified text snapshot (`content_text`, at most
   2,000,000 code points). UNIQUE `(principal_id, meeting_id, sha256)` makes an
   attach idempotent by content, UNIQUE `(principal_id, meeting_id,
   version_number)` numbers the versions, and the partial UNIQUE
   `one_current_meeting_transcript_per_meeting` holds at most one current
   version per Meeting;
3. creates `meeting_record_ready_pairs` -- one row per (notes head, transcript
   version) pair a Meeting's record became ready on, with the Record Event it
   staged. UNIQUE over the pair is what makes the record-ready event
   exactly-once (AC1.5);
4. creates the guards: `meeting_transcripts` refuses DELETE and TRUNCATE and
   admits an UPDATE only when it turns `is_current` from true to false and
   changes nothing else; `meeting_record_ready_pairs` refuses UPDATE, DELETE and
   TRUNCATE (the `52a829ef718a` precedent);
5. restates `audit_events.capability_is_known` with the frozen sorted set of
   338 names (the 336 `b17c9e04a2f6` left plus `meetings.record.read` and
   `meetings.transcript.attach`), `audit_events.purpose_is_known` with 76 (the
   75 `e8c38d87a8c4` left plus `meeting_record_read`), and
   `record_events.a_record_event_family_is_known` with 24 (the 23
   `6734f039f7a6` left plus `meeting_record`).

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
Every closed set is a frozen literal and this revision imports nothing from the
live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any transcript, ready pair,
`meeting_record` Record Event, or audit event naming a capability or the purpose
this revision admits exists (the `61fafdfd2986` precedent: refuse rather than
delete evidence or audit history). Otherwise it drops exactly what `upgrade`
created, in reverse order, and restores the previous CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "7e4b1c9d2a60"
down_revision: str | None = "b17c9e04a2f6"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = (
    "LOCK TABLE knowledge.audit_events, knowledge.record_events IN ACCESS EXCLUSIVE MODE"
)

_TRANSCRIPTS_DDL: Final = """
    CREATE TABLE knowledge.meeting_transcripts (
      transcript_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      version_number INTEGER NOT NULL,
      is_current BOOLEAN NOT NULL,
      workspace_id TEXT NOT NULL,
      path TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      size_bytes BIGINT NOT NULL,
      format TEXT NOT NULL,
      utterance_count INTEGER NOT NULL,
      last_offset_seconds INTEGER NOT NULL,
      character_count INTEGER NOT NULL,
      content_text TEXT NOT NULL,
      recording_source TEXT,
      recording_source_recording_id TEXT,
      recording_source_version BIGINT,
      recording_started_at TIMESTAMP WITH TIME ZONE,
      recording_duration_ms BIGINT,
      recording_language TEXT,
      attached_by TEXT NOT NULL,
      attached_at TIMESTAMP WITH TIME ZONE NOT NULL,
      PRIMARY KEY (transcript_id),
      CONSTRAINT transcript_id_is_an_opaque_identifier CHECK (transcript_id ~
        '^mtr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_meeting_transcript_version_is_positive CHECK (version_number >= 1),
      CONSTRAINT a_meeting_transcript_workspace_is_an_alias CHECK (workspace_id ~
        '^[a-z][a-z0-9_]{0,63}$'),
      CONSTRAINT a_meeting_transcript_path_is_bounded CHECK (length(path) BETWEEN 1 AND 4096),
      CONSTRAINT a_meeting_transcript_digest_is_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_meeting_transcript_size_is_bounded CHECK (size_bytes BETWEEN 1 AND 8000000),
      CONSTRAINT a_meeting_transcript_format_is_known CHECK (format IN ('legacy_bare',
        'legacy_headed', 'timestamped_md_v1')),
      CONSTRAINT a_meeting_transcript_has_utterances CHECK (utterance_count >= 1 AND
        last_offset_seconds >= 0),
      CONSTRAINT a_meeting_transcript_text_is_bounded CHECK (character_count BETWEEN 1 AND
        2000000 AND character_count = length(content_text)),
      CONSTRAINT a_meeting_transcript_recording_names_its_source CHECK (recording_source IS NOT
        NULL OR (recording_source_recording_id IS NULL AND recording_source_version IS NULL AND
        recording_started_at IS NULL AND recording_duration_ms IS NULL AND recording_language
        IS NULL)),
      CONSTRAINT a_meeting_transcript_recording_source_is_a_token CHECK (recording_source IS NULL
        OR recording_source ~ '^[a-z][a-z0-9_]{0,31}$'),
      CONSTRAINT a_meeting_transcript_recording_id_is_bounded CHECK
        (recording_source_recording_id IS NULL OR length(recording_source_recording_id) BETWEEN
        1 AND 256),
      CONSTRAINT a_meeting_transcript_recording_counts_are_non_negative CHECK
        ((recording_source_version IS NULL OR recording_source_version >= 0) AND
        (recording_duration_ms IS NULL OR recording_duration_ms >= 0)),
      CONSTRAINT a_meeting_transcript_recording_language_is_bounded CHECK (recording_language IS
        NULL OR length(recording_language) BETWEEN 2 AND 35),
      CONSTRAINT a_meeting_transcript_writer_is_bounded CHECK (length(attached_by) BETWEEN 1 AND
        300),
      CONSTRAINT a_meeting_transcript_is_identified_within_its_principal UNIQUE (transcript_id,
        principal_id),
      CONSTRAINT a_meeting_transcript_is_identified_within_its_meeting UNIQUE (transcript_id,
        meeting_id, principal_id),
      CONSTRAINT one_meeting_transcript_per_content UNIQUE (principal_id, meeting_id, sha256),
      CONSTRAINT one_meeting_transcript_version_number_per_meeting UNIQUE (principal_id,
        meeting_id, version_number),
      CONSTRAINT a_meeting_transcript_belongs_to_a_meeting_of_its_principal FOREIGN KEY
        (meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON
        DELETE RESTRICT
    )
    """

_TRANSCRIPT_INDEXES: Final = (
    (
        "one_current_meeting_transcript_per_meeting",
        """
        CREATE UNIQUE INDEX one_current_meeting_transcript_per_meeting ON
          knowledge.meeting_transcripts (principal_id, meeting_id) WHERE is_current
        """,
    ),
)

_PAIRS_DDL: Final = """
    CREATE TABLE knowledge.meeting_record_ready_pairs (
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      ready_number INTEGER NOT NULL,
      note_version_id TEXT NOT NULL,
      transcript_id TEXT NOT NULL,
      event_id TEXT NOT NULL,
      recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
      PRIMARY KEY (principal_id, meeting_id, ready_number),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT note_version_id_is_an_opaque_identifier CHECK (note_version_id ~
        '^mnote_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT transcript_id_is_an_opaque_identifier CHECK (transcript_id ~
        '^mtr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT event_id_is_an_opaque_identifier CHECK (event_id ~ '^rcev_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_meeting_record_ready_number_is_positive CHECK (ready_number >= 1),
      CONSTRAINT one_meeting_record_ready_event_per_pair UNIQUE (principal_id, meeting_id,
        note_version_id, transcript_id),
      CONSTRAINT a_meeting_record_ready_event_is_recorded_once UNIQUE (event_id),
      CONSTRAINT a_meeting_record_ready_pair_names_a_note_of_its_meeting FOREIGN KEY
        (note_version_id, meeting_id, principal_id) REFERENCES knowledge.meeting_note_versions
        (note_version_id, meeting_id, principal_id) ON DELETE RESTRICT,
      CONSTRAINT a_meeting_record_ready_pair_names_a_transcript_of_its_meeting FOREIGN KEY
        (transcript_id, meeting_id, principal_id) REFERENCES knowledge.meeting_transcripts
        (transcript_id, meeting_id, principal_id) ON DELETE RESTRICT
    )
    """

_TRANSCRIPT_GUARD_FUNCTION: Final = "meeting_transcripts_only_retire_the_current_version"
_PAIRS_GUARD_FUNCTION: Final = "meeting_record_ready_pairs_are_append_only"

_GUARDS: Final = (
    f"""
    CREATE FUNCTION {SCHEMA}.{_TRANSCRIPT_GUARD_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'UPDATE'
         AND OLD.is_current AND NOT NEW.is_current
         AND (to_jsonb(NEW) - 'is_current') = (to_jsonb(OLD) - 'is_current') THEN
        RETURN NEW;
      END IF;
      RAISE EXCEPTION 'meeting_transcripts refuses %', TG_OP
        USING ERRCODE = 'restrict_violation';
    END; $$
    """,
    f"""
    CREATE TRIGGER {_TRANSCRIPT_GUARD_FUNCTION}
      BEFORE UPDATE OR DELETE ON {SCHEMA}.meeting_transcripts
      FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_TRANSCRIPT_GUARD_FUNCTION}()
    """,
    f"""
    CREATE TRIGGER meeting_transcripts_refuse_truncate
      BEFORE TRUNCATE ON {SCHEMA}.meeting_transcripts
      FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_TRANSCRIPT_GUARD_FUNCTION}()
    """,
    f"""
    CREATE FUNCTION {SCHEMA}.{_PAIRS_GUARD_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'meeting_record_ready_pairs refuses %', TG_OP
        USING ERRCODE = 'restrict_violation';
    END; $$
    """,
    f"""
    CREATE TRIGGER {_PAIRS_GUARD_FUNCTION}
      BEFORE UPDATE OR DELETE ON {SCHEMA}.meeting_record_ready_pairs
      FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_PAIRS_GUARD_FUNCTION}()
    """,
    f"""
    CREATE TRIGGER meeting_record_ready_pairs_refuse_truncate
      BEFORE TRUNCATE ON {SCHEMA}.meeting_record_ready_pairs
      FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_PAIRS_GUARD_FUNCTION}()
    """,
)

_DROP_GUARDS: Final = (
    f"DROP TRIGGER meeting_record_ready_pairs_refuse_truncate "
    f"ON {SCHEMA}.meeting_record_ready_pairs",
    f"DROP TRIGGER {_PAIRS_GUARD_FUNCTION} ON {SCHEMA}.meeting_record_ready_pairs",
    f"DROP FUNCTION {SCHEMA}.{_PAIRS_GUARD_FUNCTION}()",
    f"DROP TRIGGER meeting_transcripts_refuse_truncate ON {SCHEMA}.meeting_transcripts",
    f"DROP TRIGGER {_TRANSCRIPT_GUARD_FUNCTION} ON {SCHEMA}.meeting_transcripts",
    f"DROP FUNCTION {SCHEMA}.{_TRANSCRIPT_GUARD_FUNCTION}()",
)

# ---- the vocabularies, frozen -------------------------------------------------------

_CAPABILITIES_BEFORE_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', "
    "'capture.archive', 'capture.create', 'capture.list', 'capture.read', "
    "'capture.restore', 'capture.revise', 'capture.search', 'commitments.close', "
    "'commitments.create', 'commitments.history', 'commitments.list', 'commitments.read', "
    "'commitments.search', 'commitments.update', 'commitments.v2.list', "
    "'commitments.v2.read', 'commitments.v2.search', 'commitments.v2.waiting_on', "
    "'commitments.waiting_on', 'communications.coverage', 'communications.read', "
    "'communications.search', 'communications.status.clear_override', "
    "'communications.status.set_override', 'constraint_categories.create', "
    "'constraint_categories.deactivate', 'constraint_categories.list', "
    "'constraint_categories.reorder', 'constraint_categories.update', "
    "'constraint_external_refs.bind', 'constraint_external_refs.list', "
    "'constraint_external_refs.resolve', 'constraint_external_refs.unbind', "
    "'constraint_signals.list', 'constraint_signals.review', "
    "'constraint_sync.acknowledge', 'constraint_sync.apply', 'constraint_sync.conflicts', "
    "'constraint_sync.delta', 'constraint_sync.preview', 'constraint_sync.resolve', "
    "'constraint_sync.state', 'constraints.close', 'constraints.close_follow_up', "
    "'constraints.create', 'constraints.create_published', 'constraints.history', "
    "'constraints.list', 'constraints.overview', 'constraints.portfolio_list', "
    "'constraints.portfolio_overview', 'constraints.portfolio_search', "
    "'constraints.publish', 'constraints.read', 'constraints.reopen', "
    "'constraints.search', 'constraints.transition', 'constraints.update', "
    "'constraints.void', 'context.feedback', 'context.prepare', 'continuity.projects', "
    "'continuity.projects.close', 'continuity.projects.create', "
    "'continuity.projects.read', 'continuity.projects.update', 'continuity.pulse', "
    "'continuity.situations', 'continuity.situations.create', 'continuity.tasks.create', "
    "'documents.archive', 'documents.create', 'documents.list', 'documents.read', "
    "'documents.restore', 'documents.revise', 'entities.addresses.add', "
    "'entities.addresses.list', 'entities.addresses.retire', 'entities.addresses.revise', "
    "'entities.affiliations.create', 'entities.affiliations.end', "
    "'entities.affiliations.revise', 'entities.aliases.add', 'entities.aliases.list', "
    "'entities.aliases.retire', 'entities.aliases.supersede', 'entities.archive', "
    "'entities.assignments.create', 'entities.assignments.end', "
    "'entities.assignments.list', 'entities.assignments.revise', "
    "'entities.communication.add', 'entities.communication.list', "
    "'entities.communication.retire', 'entities.communication.revise', 'entities.context', "
    "'entities.create', 'entities.get', 'entities.graph', 'entities.identifiers.bind', "
    "'entities.identifiers.list', 'entities.identifiers.retire', "
    "'entities.identifiers.supersede', 'entities.identity_history', 'entities.merge', "
    "'entities.merge.preview', 'entities.names.add', 'entities.names.list', "
    "'entities.names.retire', 'entities.names.supersede', 'entities.observations.list', "
    "'entities.observe', 'entities.participations.create', 'entities.participations.end', "
    "'entities.participations.list', 'entities.participations.revise', 'entities.profile', "
    "'entities.proposals.create', 'entities.relationships', "
    "'entities.relationships.create', 'entities.relationships.end', "
    "'entities.relationships.revise', 'entities.resolve', 'entities.restore', "
    "'entities.search', 'entities.split', 'entities.split.preview', "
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
    "'issues.memberships.add', 'issues.memberships.confirm', 'issues.memberships.correct', "
    "'issues.memberships.end', 'issues.project_links.add', 'issues.project_links.confirm', "
    "'issues.project_links.end', 'issues.read', 'issues.reopen', 'issues.timeline', "
    "'issues.update', 'issues.work.create_commitment', 'issues.work.create_task', "
    "'knowledge.assertions.create', 'knowledge.assertions.history', "
    "'knowledge.assertions.list', 'knowledge.assertions.read', "
    "'knowledge.assertions.reveal', 'knowledge.assertions.search', "
    "'knowledge.assertions.submit', 'knowledge.coverage', "
    "'knowledge.discovery.checkpoint', 'knowledge.read', 'knowledge.reveal', "
    "'knowledge.search', 'meetings.context.read', 'meetings.create', 'meetings.list', "
    "'meetings.notes.read_version', 'meetings.notes.versions', 'meetings.provider.bind', "
    "'meetings.provider.reconcile', 'meetings.provider.review', 'meetings.read', "
    "'meetings.search', 'meetings.series.update', 'meetings.update', "
    "'native_sources.backfill', 'native_sources.configure', 'native_sources.disable', "
    "'native_sources.discover', 'native_sources.pause', 'native_sources.preflight', "
    "'native_sources.reconcile', 'native_sources.resume', 'native_sources.retry', "
    "'native_sources.status', 'native_sources.sync', 'programs.members.resolve', "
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
    "'schedule_changes.list', 'schedule_cpm_runs.activities', 'schedule_cpm_runs.create', "
    "'schedule_cpm_runs.read', 'schedule_p6_activities.list', "
    "'schedule_p6_calendars.list', 'schedule_p6_field_values.list', "
    "'schedule_p6_fields.available', 'schedule_p6_fields.set_captured', "
    "'schedule_p6_relationships.list', 'schedule_publications.import', "
    "'schedule_publications.import_p6', 'schedule_publications.list', "
    "'schedule_publications.read', 'schedule_scenario_outputs.list', "
    "'schedule_scenario_outputs.read', 'schedule_scenario_outputs.record', "
    "'schedule_scenario_versions.activities', 'schedule_scenario_versions.changes', "
    "'schedule_scenario_versions.create', 'schedule_scenario_versions.read', "
    "'schedule_scenario_versions.relationships', 'schedule_scenarios.create', "
    "'schedule_scenarios.list', 'schedule_scenarios.read', 'schedule_series.current', "
    "'schedule_series.list', 'schedule_series.match_decisions', 'sources.enroll', "
    "'sources.fetch', 'sources.list', 'sources.metadata', 'sources.status', "
    "'tasks.bulk_confirm', 'tasks.bulk_preview', 'tasks.comments.create', "
    "'tasks.comments.list', 'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', "
    "'tasks.search', 'tasks.transition', 'tasks.update')"
)

_CAPABILITIES_AT_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', "
    "'capture.archive', 'capture.create', 'capture.list', 'capture.read', "
    "'capture.restore', 'capture.revise', 'capture.search', 'commitments.close', "
    "'commitments.create', 'commitments.history', 'commitments.list', 'commitments.read', "
    "'commitments.search', 'commitments.update', 'commitments.v2.list', "
    "'commitments.v2.read', 'commitments.v2.search', 'commitments.v2.waiting_on', "
    "'commitments.waiting_on', 'communications.coverage', 'communications.read', "
    "'communications.search', 'communications.status.clear_override', "
    "'communications.status.set_override', 'constraint_categories.create', "
    "'constraint_categories.deactivate', 'constraint_categories.list', "
    "'constraint_categories.reorder', 'constraint_categories.update', "
    "'constraint_external_refs.bind', 'constraint_external_refs.list', "
    "'constraint_external_refs.resolve', 'constraint_external_refs.unbind', "
    "'constraint_signals.list', 'constraint_signals.review', "
    "'constraint_sync.acknowledge', 'constraint_sync.apply', 'constraint_sync.conflicts', "
    "'constraint_sync.delta', 'constraint_sync.preview', 'constraint_sync.resolve', "
    "'constraint_sync.state', 'constraints.close', 'constraints.close_follow_up', "
    "'constraints.create', 'constraints.create_published', 'constraints.history', "
    "'constraints.list', 'constraints.overview', 'constraints.portfolio_list', "
    "'constraints.portfolio_overview', 'constraints.portfolio_search', "
    "'constraints.publish', 'constraints.read', 'constraints.reopen', "
    "'constraints.search', 'constraints.transition', 'constraints.update', "
    "'constraints.void', 'context.feedback', 'context.prepare', 'continuity.projects', "
    "'continuity.projects.close', 'continuity.projects.create', "
    "'continuity.projects.read', 'continuity.projects.update', 'continuity.pulse', "
    "'continuity.situations', 'continuity.situations.create', 'continuity.tasks.create', "
    "'documents.archive', 'documents.create', 'documents.list', 'documents.read', "
    "'documents.restore', 'documents.revise', 'entities.addresses.add', "
    "'entities.addresses.list', 'entities.addresses.retire', 'entities.addresses.revise', "
    "'entities.affiliations.create', 'entities.affiliations.end', "
    "'entities.affiliations.revise', 'entities.aliases.add', 'entities.aliases.list', "
    "'entities.aliases.retire', 'entities.aliases.supersede', 'entities.archive', "
    "'entities.assignments.create', 'entities.assignments.end', "
    "'entities.assignments.list', 'entities.assignments.revise', "
    "'entities.communication.add', 'entities.communication.list', "
    "'entities.communication.retire', 'entities.communication.revise', 'entities.context', "
    "'entities.create', 'entities.get', 'entities.graph', 'entities.identifiers.bind', "
    "'entities.identifiers.list', 'entities.identifiers.retire', "
    "'entities.identifiers.supersede', 'entities.identity_history', 'entities.merge', "
    "'entities.merge.preview', 'entities.names.add', 'entities.names.list', "
    "'entities.names.retire', 'entities.names.supersede', 'entities.observations.list', "
    "'entities.observe', 'entities.participations.create', 'entities.participations.end', "
    "'entities.participations.list', 'entities.participations.revise', 'entities.profile', "
    "'entities.proposals.create', 'entities.relationships', "
    "'entities.relationships.create', 'entities.relationships.end', "
    "'entities.relationships.revise', 'entities.resolve', 'entities.restore', "
    "'entities.search', 'entities.split', 'entities.split.preview', "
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
    "'issues.memberships.add', 'issues.memberships.confirm', 'issues.memberships.correct', "
    "'issues.memberships.end', 'issues.project_links.add', 'issues.project_links.confirm', "
    "'issues.project_links.end', 'issues.read', 'issues.reopen', 'issues.timeline', "
    "'issues.update', 'issues.work.create_commitment', 'issues.work.create_task', "
    "'knowledge.assertions.create', 'knowledge.assertions.history', "
    "'knowledge.assertions.list', 'knowledge.assertions.read', "
    "'knowledge.assertions.reveal', 'knowledge.assertions.search', "
    "'knowledge.assertions.submit', 'knowledge.coverage', "
    "'knowledge.discovery.checkpoint', 'knowledge.read', 'knowledge.reveal', "
    "'knowledge.search', 'meetings.context.read', 'meetings.create', 'meetings.list', "
    "'meetings.notes.read_version', 'meetings.notes.versions', 'meetings.provider.bind', "
    "'meetings.provider.reconcile', 'meetings.provider.review', 'meetings.read', "
    "'meetings.record.read', 'meetings.search', 'meetings.series.update', "
    "'meetings.transcript.attach', 'meetings.update', 'native_sources.backfill', "
    "'native_sources.configure', 'native_sources.disable', 'native_sources.discover', "
    "'native_sources.pause', 'native_sources.preflight', 'native_sources.reconcile', "
    "'native_sources.resume', 'native_sources.retry', 'native_sources.status', "
    "'native_sources.sync', 'programs.members.resolve', 'programs.overview', "
    "'project_controls.configure', 'project_controls.status', 'project_reports.catalog', "
    "'project_reports.compare', 'project_reports.coverage', 'project_reports.query', "
    "'project_reports.record_history', 'record_events.list', 'record_events.provenance', "
    "'records.associations.assert', 'records.associations.confirm', "
    "'records.associations.contest', 'records.associations.correct', "
    "'records.associations.end', 'records.associations.history', "
    "'records.associations.reinstate', 'records.backfill.plan', 'records.backfill.report', "
    "'records.lineage', 'records.lineage.related', 'relationship_memory.archive', "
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
    "'schedule_changes.list', 'schedule_cpm_runs.activities', 'schedule_cpm_runs.create', "
    "'schedule_cpm_runs.read', 'schedule_p6_activities.list', "
    "'schedule_p6_calendars.list', 'schedule_p6_field_values.list', "
    "'schedule_p6_fields.available', 'schedule_p6_fields.set_captured', "
    "'schedule_p6_relationships.list', 'schedule_publications.import', "
    "'schedule_publications.import_p6', 'schedule_publications.list', "
    "'schedule_publications.read', 'schedule_scenario_outputs.list', "
    "'schedule_scenario_outputs.read', 'schedule_scenario_outputs.record', "
    "'schedule_scenario_versions.activities', 'schedule_scenario_versions.changes', "
    "'schedule_scenario_versions.create', 'schedule_scenario_versions.read', "
    "'schedule_scenario_versions.relationships', 'schedule_scenarios.create', "
    "'schedule_scenarios.list', 'schedule_scenarios.read', 'schedule_series.current', "
    "'schedule_series.list', 'schedule_series.match_decisions', 'sources.enroll', "
    "'sources.fetch', 'sources.list', 'sources.metadata', 'sources.status', "
    "'tasks.bulk_confirm', 'tasks.bulk_preview', 'tasks.comments.create', "
    "'tasks.comments.list', 'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', "
    "'tasks.search', 'tasks.transition', 'tasks.update')"
)

_PURPOSES_BEFORE_THIS_REVISION: Final = (
    "purpose IN ('bounded_enrollment', 'canvas_workspace_authoring', "
    "'canvas_workspace_read', 'capture_authoring', 'capture_review', "
    "'commitment_authoring', 'commitment_read', 'communications_read', "
    "'communications_status_authoring', 'constraint_authoring', 'constraint_read', "
    "'constraint_sync_authoring', 'constraint_sync_read', 'content_extraction', "
    "'context_preference', 'context_preparation', 'continuity_authoring', "
    "'document_authoring', 'document_read', 'entity_authoring', "
    "'entity_identity_correction', 'entity_observation_ingest', 'entity_proposal', "
    "'entity_read', 'file_workspace_authoring', 'file_workspace_read', "
    "'goodnotes_browse', 'goodnotes_content', 'goodnotes_correction', "
    "'goodnotes_proposal', 'goodnotes_pull', 'goodnotes_pull_observation', "
    "'goodnotes_read', 'goodnotes_work', 'gsqs_b0_execution', 'gsqs_b0_observation', "
    "'issue_authoring', 'issue_read', 'issue_work_authoring', "
    "'knowledge_assertion_authoring', 'knowledge_assertion_observation', "
    "'knowledge_assertion_read', 'knowledge_read', 'knowledge_search', "
    "'lineage_backfill', 'meeting_authoring', 'meeting_note_history_read', "
    "'meeting_read', 'program_reporting_read', 'project_reports_read', "
    "'record_event_provenance_read', 'record_event_read', 'record_lineage_authoring', "
    "'record_lineage_read', 'relationship_memory_authoring', "
    "'relationship_memory_proposal', 'relationship_memory_read', 'report_authoring', "
    "'report_hold', 'report_lifecycle', 'report_read', 'report_retention', "
    "'review_disposition', 'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', 'source_inspection', "
    "'status_observation', 'task_authoring', 'task_read')"
)

_PURPOSES_AT_THIS_REVISION: Final = (
    "purpose IN ('bounded_enrollment', 'canvas_workspace_authoring', "
    "'canvas_workspace_read', 'capture_authoring', 'capture_review', "
    "'commitment_authoring', 'commitment_read', 'communications_read', "
    "'communications_status_authoring', 'constraint_authoring', 'constraint_read', "
    "'constraint_sync_authoring', 'constraint_sync_read', 'content_extraction', "
    "'context_preference', 'context_preparation', 'continuity_authoring', "
    "'document_authoring', 'document_read', 'entity_authoring', "
    "'entity_identity_correction', 'entity_observation_ingest', 'entity_proposal', "
    "'entity_read', 'file_workspace_authoring', 'file_workspace_read', "
    "'goodnotes_browse', 'goodnotes_content', 'goodnotes_correction', "
    "'goodnotes_proposal', 'goodnotes_pull', 'goodnotes_pull_observation', "
    "'goodnotes_read', 'goodnotes_work', 'gsqs_b0_execution', 'gsqs_b0_observation', "
    "'issue_authoring', 'issue_read', 'issue_work_authoring', "
    "'knowledge_assertion_authoring', 'knowledge_assertion_observation', "
    "'knowledge_assertion_read', 'knowledge_read', 'knowledge_search', "
    "'lineage_backfill', 'meeting_authoring', 'meeting_note_history_read', "
    "'meeting_read', 'meeting_record_read', 'program_reporting_read', "
    "'project_reports_read', 'record_event_provenance_read', 'record_event_read', "
    "'record_lineage_authoring', 'record_lineage_read', "
    "'relationship_memory_authoring', 'relationship_memory_proposal', "
    "'relationship_memory_read', 'report_authoring', 'report_hold', 'report_lifecycle', "
    "'report_read', 'report_retention', 'review_disposition', "
    "'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', 'source_inspection', "
    "'status_observation', 'task_authoring', 'task_read')"
)

_RECORD_FAMILIES_BEFORE_THIS_REVISION: Final = (
    "record_family IN ('capture', 'commitment', 'constraint', 'constraint_category', "
    "'entity', 'entity_address', 'entity_alias', 'entity_assignment', "
    "'entity_communication_method', 'entity_identifier', 'entity_name', "
    "'entity_observation', 'entity_project_participation', 'entity_relationship', "
    "'knowledge_assertion', 'meeting', 'meeting_series', "
    "'person_organization_affiliation', 'project', 'project_controls_settings', "
    "'relationship_memory', 'task', 'task_comment')"
)

_RECORD_FAMILIES_AT_THIS_REVISION: Final = (
    "record_family IN ('capture', 'commitment', 'constraint', 'constraint_category', "
    "'entity', 'entity_address', 'entity_alias', 'entity_assignment', "
    "'entity_communication_method', 'entity_identifier', 'entity_name', "
    "'entity_observation', 'entity_project_participation', 'entity_relationship', "
    "'knowledge_assertion', 'meeting', 'meeting_record', 'meeting_series', "
    "'person_organization_affiliation', 'project', 'project_controls_settings', "
    "'relationship_memory', 'task', 'task_comment')"
)

#: The names this revision admits.
_NEW_CAPABILITIES: Final = ("meetings.record.read", "meetings.transcript.attach")
_NEW_PURPOSES: Final = ("meeting_record_read",)
_NEW_RECORD_FAMILIES: Final = ("meeting_record",)

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while anything holds what `b17c9e04a2f6` cannot, rather
#: than deleting transcripts, events or audit history to make the downgrade pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.meeting_transcripts)
         OR EXISTS (SELECT 1 FROM knowledge.meeting_record_ready_pairs)
         OR EXISTS (
           SELECT 1 FROM knowledge.record_events WHERE record_family = 'meeting_record')
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('meetings.record.read', 'meetings.transcript.attach')
               OR purpose IN ('meeting_record_read')) THEN
        RAISE EXCEPTION 'meeting record state exists; refusing to downgrade 7e4b1c9d2a60'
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
    op.execute(_TRANSCRIPTS_DDL)
    for _name, ddl in _TRANSCRIPT_INDEXES:
        op.execute(ddl)
    op.execute(_PAIRS_DDL)
    for statement in _GUARDS:
        op.execute(statement)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)
    _restate("audit_events", "purpose_is_known", _PURPOSES_AT_THIS_REVISION)
    _restate("record_events", "a_record_event_family_is_known", _RECORD_FAMILIES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(
        "LOCK TABLE knowledge.meeting_transcripts, knowledge.meeting_record_ready_pairs "
        "IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_REFUSE_DOWNGRADE)
    _restate(
        "record_events", "a_record_event_family_is_known", _RECORD_FAMILIES_BEFORE_THIS_REVISION
    )
    _restate("audit_events", "purpose_is_known", _PURPOSES_BEFORE_THIS_REVISION)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    for statement in _DROP_GUARDS:
        op.execute(statement)
    op.execute(f"DROP TABLE {SCHEMA}.meeting_record_ready_pairs RESTRICT")
    for name, _ddl in reversed(_TRANSCRIPT_INDEXES):
        op.execute(f"DROP INDEX {SCHEMA}.{name}")
    op.execute(f"DROP TABLE {SCHEMA}.meeting_transcripts RESTRICT")
