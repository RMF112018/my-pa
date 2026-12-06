"""Standup update signals: runs, signals, three capabilities and two purposes (WP-SUS-2).

Revision ID: cbec1fa7014e
Revises: 361d8c179150
Create Date: 2026-12-06

The one additive revision of WP-SUS-2, on the sole head `361d8c179150` (WP-SUS-1).
In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `361d8c179150`; then takes `ACCESS
   EXCLUSIVE` on `audit_events`, the one existing table it alters;
2. creates `standup_signal_runs` -- one update-pack run per Principal and
   idempotency key (UNIQUE): the Meeting (`ON DELETE RESTRICT`), the list
   snapshot (`ON DELETE RESTRICT`), the transcript and notebook versions read,
   the rule, prompt and model versions, the per-unit progress and counts;
3. creates `standup_signals` -- one drafted change per run, subject and kind
   (UNIQUE), with closed kinds, statuses, confidences and states, bounded text,
   a bounded `draft_row` object and a bounded evidence list, and a partial
   UNIQUE index that makes an `applied` or `dismissed` decision permanent per
   Meeting, subject and kind;
4. restates `audit_events.capability_is_known` with the frozen sorted set of
   342 names (the 339 `21384d55cef8` left plus `standup_signals.list`,
   `standup_signals.pack` and `standup_signals.review`) and
   `audit_events.purpose_is_known` with 79 (the 77 plus
   `standup_signals_authoring` and `standup_signals_read`).

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any signal has been applied or
dismissed (a person's decision is not derived data) or any audit event names a
capability or purpose this revision admits (the `61fafdfd2986` precedent).
Otherwise it drops both tables (runs and undecided signals are derived; the
pass rebuilds them) and restores the previous CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "cbec1fa7014e"
down_revision: str | None = "361d8c179150"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_AUDIT: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"
_LOCK_SIGNALS: Final = (
    "LOCK TABLE knowledge.standup_signal_runs, knowledge.standup_signals IN ACCESS EXCLUSIVE MODE"
)

_DIGEST: Final = "^[0-9a-f]{64}$"

_RUNS_DDL: Final = f"""
    CREATE TABLE knowledge.standup_signal_runs (
      run_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      snapshot_id TEXT NOT NULL,
      idempotency_key TEXT NOT NULL,
      transcript_id TEXT,
      notebook_sha256 TEXT,
      rule_version TEXT NOT NULL,
      item_prompt_version TEXT NOT NULL,
      mail_prompt_version TEXT NOT NULL,
      new_items_prompt_version TEXT NOT NULL,
      judge_model TEXT NOT NULL,
      state TEXT NOT NULL,
      done_units TEXT[] DEFAULT '{{}}' NOT NULL,
      bad_outputs JSONB DEFAULT '{{}}'::jsonb NOT NULL,
      items_total INTEGER NOT NULL,
      items_done INTEGER DEFAULT 0 NOT NULL,
      signals_written INTEGER DEFAULT 0 NOT NULL,
      judge_calls INTEGER DEFAULT 0 NOT NULL,
      judge_bad_outputs INTEGER DEFAULT 0 NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      completed_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT standup_signal_runs_pkey PRIMARY KEY (run_id),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^stsr_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT snapshot_id_is_an_opaque_identifier CHECK (snapshot_id ~
        '^stls_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT transcript_id_is_an_opaque_identifier CHECK (transcript_id ~
        '^mtr_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_standup_signal_run_key_is_sha256 CHECK (idempotency_key ~ '{_DIGEST}'),
      CONSTRAINT a_standup_signal_run_notebook_digest_is_sha256 CHECK (notebook_sha256 IS NULL
        OR notebook_sha256 ~ '{_DIGEST}'),
      CONSTRAINT a_standup_signal_run_reads_a_transcript_or_a_notebook CHECK (transcript_id IS
        NOT NULL OR notebook_sha256 IS NOT NULL),
      CONSTRAINT a_standup_signal_run_names_its_versions CHECK (rule_version ~
        '^[a-z0-9_]{{1,64}}$' AND item_prompt_version ~ '^[a-z0-9._:-]{{1,64}}$' AND
        mail_prompt_version ~ '^[a-z0-9._:-]{{1,64}}$' AND new_items_prompt_version ~
        '^[a-z0-9._:-]{{1,64}}$' AND judge_model ~ '^[A-Za-z0-9._:/-]{{1,128}}$'),
      CONSTRAINT a_standup_signal_run_state_is_known CHECK (state IN ('running', 'complete')),
      CONSTRAINT a_complete_standup_signal_run_records_when CHECK ((state = 'complete') =
        (completed_at IS NOT NULL)),
      CONSTRAINT a_standup_signal_run_progress_is_bounded CHECK (cardinality(done_units) <= 6000
        AND jsonb_typeof(bad_outputs) = 'object'),
      CONSTRAINT a_standup_signal_run_counts_are_bounded CHECK (items_total BETWEEN 0 AND 100000
        AND items_done BETWEEN 0 AND 100000 AND signals_written BETWEEN 0 AND 1000000 AND
        judge_calls BETWEEN 0 AND 1000000 AND judge_bad_outputs BETWEEN 0 AND 1000000),
      CONSTRAINT a_standup_signal_run_updates_after_it_is_made CHECK (updated_at >= created_at),
      CONSTRAINT standup_signal_runs_principal_run_is_unique UNIQUE (principal_id, run_id),
      CONSTRAINT one_standup_signal_run_per_key_and_principal UNIQUE (principal_id,
        idempotency_key),
      CONSTRAINT a_standup_signal_run_names_a_meeting_of_its_principal FOREIGN KEY (meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
        ON DELETE RESTRICT,
      CONSTRAINT a_standup_signal_run_names_a_snapshot_of_its_principal FOREIGN KEY
        (principal_id, snapshot_id) REFERENCES knowledge.standup_list_snapshots (principal_id,
        snapshot_id) ON DELETE RESTRICT
    )
    """

_RUNS_INDEX: Final = """
    CREATE INDEX standup_signal_runs_by_meeting ON knowledge.standup_signal_runs
      (principal_id, meeting_id, created_at, run_id)
    """

_SIGNALS_DDL: Final = """
    CREATE TABLE knowledge.standup_signals (
      signal_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      snapshot_id TEXT NOT NULL,
      subject_key TEXT NOT NULL,
      item_key TEXT,
      signal_kind TEXT NOT NULL,
      suggested_status TEXT,
      draft_update TEXT,
      blocker TEXT,
      project_suggestion TEXT,
      draft_row JSONB,
      confidence TEXT NOT NULL,
      evidence JSONB NOT NULL,
      state TEXT DEFAULT 'new' NOT NULL,
      version INTEGER DEFAULT 1 NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      reviewed_at TIMESTAMP WITH TIME ZONE,
      reviewed_origin TEXT,
      CONSTRAINT standup_signals_pkey PRIMARY KEY (signal_id),
      CONSTRAINT signal_id_is_an_opaque_identifier CHECK (signal_id ~
        '^stsg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^stsr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT snapshot_id_is_an_opaque_identifier CHECK (snapshot_id ~
        '^stls_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_standup_signal_subject_is_bounded CHECK (char_length(subject_key) BETWEEN 1
        AND 68 AND subject_key !~ '[[:cntrl:]]'),
      CONSTRAINT a_standup_signal_item_is_its_subject CHECK (item_key IS NULL OR
        (char_length(item_key) BETWEEN 1 AND 64 AND item_key = subject_key)),
      CONSTRAINT a_standup_signal_kind_is_known CHECK (signal_kind IN ('item_update',
        'new_item', 'project_suggestion', 'unaddressed')),
      CONSTRAINT a_standup_signal_carries_what_its_kind_needs CHECK ((signal_kind = 'new_item')
        = (item_key IS NULL) AND (signal_kind = 'new_item') = (draft_row IS NOT NULL) AND
        (signal_kind = 'project_suggestion') = (project_suggestion IS NOT NULL)),
      CONSTRAINT a_standup_signal_status_is_known CHECK (suggested_status IS NULL OR
        suggested_status IN ('open', 'blocked', 'closed', 'pending_completion_review')),
      CONSTRAINT a_standup_signal_text_is_bounded CHECK ((draft_update IS NULL OR
        char_length(draft_update) BETWEEN 1 AND 300) AND (blocker IS NULL OR
        char_length(blocker) BETWEEN 1 AND 200) AND (project_suggestion IS NULL OR
        char_length(project_suggestion) BETWEEN 1 AND 200)),
      CONSTRAINT a_standup_signal_draft_row_is_a_bounded_object CHECK (draft_row IS NULL OR
        (jsonb_typeof(draft_row) = 'object' AND octet_length(draft_row::text) <= 4096)),
      CONSTRAINT a_standup_signal_confidence_is_known CHECK (confidence IN
        ('notebook_confirmed', 'judge_high', 'notebook_title_match', 'judge_medium',
        'judge_low')),
      CONSTRAINT a_standup_signal_evidence_is_a_bounded_list CHECK (jsonb_typeof(evidence) =
        'array' AND jsonb_array_length(evidence) <= 6 AND octet_length(evidence::text) <= 8192),
      CONSTRAINT a_standup_signal_state_is_known CHECK (state IN ('new', 'applied',
        'dismissed')),
      CONSTRAINT a_standup_signal_version_is_positive CHECK (version >= 1),
      CONSTRAINT a_standup_signal_updates_after_it_is_made CHECK (updated_at >= created_at),
      CONSTRAINT a_reviewed_standup_signal_records_when_and_by_whom CHECK ((state = 'new') =
        (reviewed_at IS NULL) AND (reviewed_at IS NULL) = (reviewed_origin IS NULL) AND
        (reviewed_origin IS NULL OR reviewed_origin IN ('client', 'operator'))),
      CONSTRAINT standup_signals_principal_signal_is_unique UNIQUE (principal_id, signal_id),
      CONSTRAINT a_standup_signal_belongs_to_a_run_of_its_principal FOREIGN KEY (principal_id,
        run_id) REFERENCES knowledge.standup_signal_runs (principal_id, run_id)
        ON DELETE RESTRICT
    )
    """

_SIGNALS_INDEXES: Final = (
    """
    CREATE UNIQUE INDEX one_standup_signal_per_run_subject_and_kind ON
      knowledge.standup_signals (principal_id, run_id, subject_key, signal_kind)
    """,
    """
    CREATE UNIQUE INDEX one_standup_decision_per_meeting_subject_and_kind ON
      knowledge.standup_signals (principal_id, meeting_id, subject_key, signal_kind)
      WHERE state <> 'new'
    """,
    """
    CREATE INDEX standup_signals_by_meeting_state ON knowledge.standup_signals
      (principal_id, meeting_id, state, signal_id)
    """,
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
    "'entities.communication.retire', 'entities.communication.revise', "
    "'entities.context', 'entities.create', 'entities.get', 'entities.graph', "
    "'entities.identifiers.bind', 'entities.identifiers.list', "
    "'entities.identifiers.retire', 'entities.identifiers.supersede', "
    "'entities.identity_history', 'entities.merge', 'entities.merge.preview', "
    "'entities.names.add', 'entities.names.list', 'entities.names.retire', "
    "'entities.names.supersede', 'entities.observations.list', 'entities.observe', "
    "'entities.participations.create', 'entities.participations.end', "
    "'entities.participations.list', 'entities.participations.revise', "
    "'entities.profile', 'entities.proposals.create', 'entities.relationships', "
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
    "'programs.members.resolve', 'programs.overview', 'project_controls.configure', "
    "'project_controls.status', 'project_reports.catalog', 'project_reports.compare', "
    "'project_reports.coverage', 'project_reports.query', "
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
    "'entities.communication.retire', 'entities.communication.revise', "
    "'entities.context', 'entities.create', 'entities.get', 'entities.graph', "
    "'entities.identifiers.bind', 'entities.identifiers.list', "
    "'entities.identifiers.retire', 'entities.identifiers.supersede', "
    "'entities.identity_history', 'entities.merge', 'entities.merge.preview', "
    "'entities.names.add', 'entities.names.list', 'entities.names.retire', "
    "'entities.names.supersede', 'entities.observations.list', 'entities.observe', "
    "'entities.participations.create', 'entities.participations.end', "
    "'entities.participations.list', 'entities.participations.revise', "
    "'entities.profile', 'entities.proposals.create', 'entities.relationships', "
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
    "'programs.members.resolve', 'programs.overview', 'project_controls.configure', "
    "'project_controls.status', 'project_reports.catalog', 'project_reports.compare', "
    "'project_reports.coverage', 'project_reports.query', "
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
    "'standup_signals.list', 'standup_signals.pack', 'standup_signals.review', "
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
    "'meeting_read', 'meeting_record_read', 'program_reporting_read', "
    "'project_reports_read', 'record_event_provenance_read', 'record_event_read', "
    "'record_lineage_authoring', 'record_lineage_read', 'relationship_memory_authoring', "
    "'relationship_memory_proposal', 'relationship_memory_read', 'report_authoring', "
    "'report_hold', 'report_lifecycle', 'report_read', 'report_retention', "
    "'review_disposition', 'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', "
    "'semantic_search_read', 'source_inspection', 'status_observation', 'task_authoring', "
    "'task_read')"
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
    "'record_lineage_authoring', 'record_lineage_read', 'relationship_memory_authoring', "
    "'relationship_memory_proposal', 'relationship_memory_read', 'report_authoring', "
    "'report_hold', 'report_lifecycle', 'report_read', 'report_retention', "
    "'review_disposition', 'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', "
    "'semantic_search_read', 'source_inspection', 'standup_signals_authoring', "
    "'standup_signals_read', 'status_observation', 'task_authoring', 'task_read')"
)


# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while a person's decision or audit history would be lost.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.standup_signals WHERE state <> 'new')
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('standup_signals.list', 'standup_signals.pack',
                                 'standup_signals.review')
               OR purpose IN ('standup_signals_authoring', 'standup_signals_read')) THEN
        RAISE EXCEPTION
          'standup signal decisions or audit history exist; refusing to downgrade cbec1fa7014e'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(table: str, name: str, expression: str) -> None:
    op.drop_constraint(name, table, schema=SCHEMA, type_="check")
    op.create_check_constraint(name, table, expression, schema=SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_AUDIT)
    op.execute(_RUNS_DDL)
    op.execute(_RUNS_INDEX)
    op.execute(_SIGNALS_DDL)
    for statement in _SIGNALS_INDEXES:
        op.execute(statement)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)
    _restate("audit_events", "purpose_is_known", _PURPOSES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_AUDIT)
    op.execute(_LOCK_SIGNALS)
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "purpose_is_known", _PURPOSES_BEFORE_THIS_REVISION)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    op.execute("DROP TABLE knowledge.standup_signals RESTRICT")
    op.execute("DROP TABLE knowledge.standup_signal_runs RESTRICT")
