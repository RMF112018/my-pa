"""Prep runs, prep items, prep plans and the extraction ledger (PREPLOOP WP2/WP3).

Revision ID: 9f3c7d2e5a18
Revises: cbec1fa7014e
Create Date: 2026-12-06

The one additive revision of PREPLOOP PR-A (WP2 prep runs, WP3 planner), on the
sole head `cbec1fa7014e` (WP-SUS-2). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `cbec1fa7014e`; then takes `ACCESS
   EXCLUSIVE` on `audit_events`, the one existing table it alters;
2. creates `prep_plans` (one row per version of a Meeting's research plan,
   every version under one `plan_id`), `prep_runs` (one submitted run: its
   server-derived platform and writer, the plan version it cites, its rules,
   its content digest -- UNIQUE per Meeting, so a submit is idempotent by
   content -- and the prep version its rendering became), `prep_items` (the
   items of a run, in order, with their evidence refs) and `prep_extractions`
   (the local-judge extraction ledger, UNIQUE over (record version, model,
   prompt version, extractor version), one row per key in state `complete`,
   `failed` or `gave_up` with its attempt count);
3. creates the guards: `prep_plans`, `prep_runs` and `prep_items` refuse UPDATE,
   DELETE and TRUNCATE (the `52a829ef718a` precedent: a run is graded evidence
   and a plan version is cited by runs);
4. restates `audit_events.capability_is_known` with the frozen sorted set of
   346 names (the 342 `cbec1fa7014e` admitted plus `prep.plan.read`,
   `prep.plan.refine`, `prep.run.read` and `prep.run.submit`) and
   `audit_events.purpose_is_known` with 80 (the 79 it admitted plus
   `meeting_prep_planning`).

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
Every closed set is a frozen literal and this revision imports nothing from the
live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any plan, run, item, extraction or
audit event naming a capability or the purpose this revision admits exists (the
`61fafdfd2986` precedent). Otherwise it drops exactly what `upgrade` created, in
reverse order, and restores the previous CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "9f3c7d2e5a18"
down_revision: str | None = "cbec1fa7014e"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"

# ---- the tables ---------------------------------------------------------------------

_PREP_PLANS_DDL: Final = """
    CREATE TABLE knowledge.prep_plans (
      principal_id TEXT NOT NULL,
      plan_id TEXT NOT NULL,
      version_number INTEGER NOT NULL,
      meeting_id TEXT NOT NULL,
      plan_rule TEXT NOT NULL,
      content_sha256 TEXT NOT NULL,
      plan_document JSONB NOT NULL,
      refine_terms JSONB NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_plans_pkey PRIMARY KEY (principal_id, plan_id, version_number),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT plan_id_is_an_opaque_identifier CHECK (plan_id ~ '^pplan_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_plan_version_is_positive CHECK (version_number >= 1),
      CONSTRAINT a_prep_plan_rule_is_a_token CHECK (plan_rule ~ '^[a-z][a-z0-9_]{0,63}$'),
      CONSTRAINT a_prep_plan_digest_is_sha256 CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_prep_plan_document_is_an_object CHECK (jsonb_typeof(plan_document) = 'object'
        AND jsonb_typeof(refine_terms) = 'array'),
      CONSTRAINT one_prep_plan_version_number_per_meeting UNIQUE (principal_id, meeting_id,
        version_number),
      CONSTRAINT a_prep_plan_version_is_identified_within_its_meeting UNIQUE (principal_id,
        plan_id, version_number, meeting_id),
      CONSTRAINT a_prep_plan_belongs_to_a_meeting_of_its_principal FOREIGN KEY(meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON DELETE RESTRICT
    )
    """

_PREP_RUNS_DDL: Final = """
    CREATE TABLE knowledge.prep_runs (
      run_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      prep_platform TEXT NOT NULL,
      writer_ref TEXT NOT NULL,
      plan_id TEXT,
      plan_version INTEGER,
      item_rule TEXT NOT NULL,
      render_rule TEXT NOT NULL,
      content_sha256 TEXT NOT NULL,
      prep_version_id TEXT NOT NULL,
      item_count INTEGER NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      brief_sha256 TEXT,
      CONSTRAINT prep_runs_pkey PRIMARY KEY (run_id),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT prep_version_id_is_an_opaque_identifier CHECK (prep_version_id ~
        '^mprep_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_run_platform_is_known CHECK (prep_platform IN ('chatgpt', 'chatllm',
        'claude', 'grok', 'local', 'other')),
      CONSTRAINT a_prep_run_writer_is_bounded CHECK (length(writer_ref) BETWEEN 1 AND 300),
      CONSTRAINT a_prep_run_cites_a_plan_and_its_version_together CHECK ((plan_id IS NULL) =
        (plan_version IS NULL)),
      CONSTRAINT plan_id_is_an_opaque_identifier CHECK (plan_id IS NULL OR plan_id ~
        '^pplan_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_run_rules_are_tokens CHECK (item_rule ~ '^[a-z][a-z0-9_]{0,63}$' AND
        render_rule ~ '^[a-z][a-z0-9_]{0,63}$'),
      CONSTRAINT a_prep_run_digest_is_sha256 CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_prep_run_brief_digest_is_sha256 CHECK (brief_sha256 IS NULL OR brief_sha256
        ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_prep_run_item_count_is_bounded CHECK (item_count BETWEEN 1 AND 40),
      CONSTRAINT a_prep_run_is_identified_within_its_principal UNIQUE (run_id, principal_id),
      CONSTRAINT one_prep_run_per_content UNIQUE (principal_id, meeting_id, content_sha256),
      CONSTRAINT a_prep_run_belongs_to_a_meeting_of_its_principal FOREIGN KEY(meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON DELETE RESTRICT,
      CONSTRAINT a_prep_run_cites_a_plan_of_its_meeting FOREIGN KEY(principal_id, plan_id,
        plan_version, meeting_id) REFERENCES knowledge.prep_plans (principal_id, plan_id,
        version_number, meeting_id) ON DELETE RESTRICT,
      CONSTRAINT a_prep_run_names_a_prep_of_its_meeting FOREIGN KEY(prep_version_id, meeting_id,
        principal_id) REFERENCES knowledge.meeting_prep_versions (prep_version_id, meeting_id,
        principal_id) ON DELETE RESTRICT
    )
    """

_PREP_ITEMS_DDL: Final = """
    CREATE TABLE knowledge.prep_items (
      item_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      ordinal INTEGER NOT NULL,
      kind TEXT NOT NULL,
      title TEXT NOT NULL,
      rationale TEXT NOT NULL,
      expected_discussion BOOLEAN NOT NULL,
      evidence JSONB NOT NULL,
      CONSTRAINT prep_items_pkey PRIMARY KEY (item_id),
      CONSTRAINT item_id_is_an_opaque_identifier CHECK (item_id ~ '^pitm_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_item_ordinal_is_bounded CHECK (ordinal BETWEEN 1 AND 40),
      CONSTRAINT a_prep_item_kind_is_known CHECK (kind IN ('constraint', 'decision_pending',
        'follow_up', 'open_item', 'rfi', 'risk', 'submittal', 'topic')),
      CONSTRAINT a_prep_item_title_is_bounded CHECK (length(title) BETWEEN 1 AND 300),
      CONSTRAINT a_prep_item_rationale_is_bounded CHECK (length(rationale) <= 2000),
      CONSTRAINT a_prep_item_evidence_is_a_bounded_array CHECK (jsonb_typeof(evidence) = 'array'
        AND jsonb_array_length(evidence) <= 10),
      CONSTRAINT one_prep_item_per_ordinal UNIQUE (principal_id, run_id, ordinal),
      CONSTRAINT a_prep_item_belongs_to_a_run_of_its_principal FOREIGN KEY(run_id, principal_id)
        REFERENCES knowledge.prep_runs (run_id, principal_id) ON DELETE RESTRICT
    )
    """

_PREP_EXTRACTIONS_DDL: Final = """
    CREATE TABLE knowledge.prep_extractions (
      extraction_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      source TEXT NOT NULL,
      source_version_id TEXT NOT NULL,
      source_sha256 TEXT NOT NULL,
      model TEXT NOT NULL,
      prompt_version TEXT NOT NULL,
      runtime_version TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      items JSONB NOT NULL,
      chunk_count INTEGER NOT NULL,
      bad_output_chunks INTEGER NOT NULL,
      unlocated_items INTEGER NOT NULL,
      truncated BOOLEAN NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      state TEXT NOT NULL,
      attempts INTEGER NOT NULL,
      failure_reason TEXT,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_extractions_pkey PRIMARY KEY (extraction_id),
      CONSTRAINT extraction_id_is_an_opaque_identifier CHECK (extraction_id ~
        '^pxtr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_extraction_source_is_known CHECK (source IN ('notes', 'transcript')),
      CONSTRAINT a_prep_extraction_names_a_record_version CHECK (source_version_id ~
        '^(mnote|mtr)_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_extraction_digest_is_sha256 CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_prep_extraction_provenance_is_bounded CHECK (length(model) BETWEEN 1 AND 200
        AND length(prompt_version) BETWEEN 1 AND 64 AND length(runtime_version) <= 64 AND
        length(extractor_version) BETWEEN 1 AND 64),
      CONSTRAINT a_prep_extraction_items_are_a_bounded_array CHECK (jsonb_typeof(items) = 'array'
        AND jsonb_array_length(items) <= 25),
      CONSTRAINT a_prep_extraction_counts_are_consistent CHECK (chunk_count >= 0 AND
        bad_output_chunks BETWEEN 0 AND chunk_count AND unlocated_items >= 0),
      CONSTRAINT a_prep_extraction_state_is_known CHECK (state IN ('complete', 'failed',
        'gave_up')),
      CONSTRAINT a_prep_extraction_failure_reason_is_known CHECK (failure_reason IN
        ('all_chunks_bad', 'deadline', 'model_call_failed')),
      CONSTRAINT only_an_incomplete_prep_extraction_has_a_failure_reason CHECK ((state =
        'complete') = (failure_reason IS NULL)),
      CONSTRAINT an_incomplete_prep_extraction_holds_no_items CHECK (state = 'complete' OR
        jsonb_array_length(items) = 0),
      CONSTRAINT a_prep_extraction_counts_its_attempts CHECK (attempts >= 1 AND updated_at >=
        created_at),
      CONSTRAINT one_prep_extraction_per_record_version_and_extractor_key UNIQUE
        (principal_id, source, source_version_id, model, prompt_version, extractor_version),
      CONSTRAINT a_prep_extraction_belongs_to_a_meeting_of_its_principal FOREIGN KEY(meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON DELETE RESTRICT
    )
    """

_GUARD_FUNCTION: Final = "prep_records_are_append_only"
_GUARDED: Final = ("prep_plans", "prep_runs", "prep_items")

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
        for table in _GUARDED
    ),
    *(
        f"""
        CREATE TRIGGER {table}_refuse_truncate
          BEFORE TRUNCATE ON {SCHEMA}.{table}
          FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
        """
        for table in _GUARDED
    ),
)

_DROP_GUARDS: Final = (
    *(f"DROP TRIGGER {table}_refuse_truncate ON {SCHEMA}.{table}" for table in _GUARDED),
    *(f"DROP TRIGGER {table}_are_append_only ON {SCHEMA}.{table}" for table in _GUARDED),
    f"DROP FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()",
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
    "'standup_signals.list', 'standup_signals.pack', 'standup_signals.review', "
    "'tasks.bulk_confirm', 'tasks.bulk_preview', 'tasks.comments.create', "
    "'tasks.comments.list', 'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', "
    "'tasks.search', 'tasks.transition', 'tasks.update')"
)

_CAPABILITIES_AT_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', "
    "'capabilities.get', 'capture.archive', 'capture.create', 'capture.list', "
    "'capture.read', 'capture.restore', 'capture.revise', 'capture.search', "
    "'commitments.close', 'commitments.create', 'commitments.history', "
    "'commitments.list', 'commitments.read', 'commitments.search', "
    "'commitments.update', 'commitments.v2.list', 'commitments.v2.read', "
    "'commitments.v2.search', 'commitments.v2.waiting_on', 'commitments.waiting_on', "
    "'communications.coverage', 'communications.read', 'communications.search', "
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
    "'continuity.situations', 'continuity.situations.create', "
    "'continuity.tasks.create', 'documents.archive', 'documents.create', "
    "'documents.list', 'documents.read', 'documents.restore', 'documents.revise', "
    "'entities.addresses.add', 'entities.addresses.list', 'entities.addresses.retire', "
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
    "'entities.names.retire', 'entities.names.supersede', "
    "'entities.observations.list', 'entities.observe', "
    "'entities.participations.create', 'entities.participations.end', "
    "'entities.participations.list', 'entities.participations.revise', "
    "'entities.profile', 'entities.proposals.create', 'entities.relationships', "
    "'entities.relationships.create', 'entities.relationships.end', "
    "'entities.relationships.revise', 'entities.resolve', 'entities.restore', "
    "'entities.search', 'entities.split', 'entities.split.preview', "
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', "
    "'entities.update', 'files.copy', 'files.download.begin', 'files.history', "
    "'files.list', 'files.mkdir', 'files.move', 'files.preview', 'files.rename', "
    "'files.restore', 'files.search', 'files.stat', 'files.trash', "
    "'files.upload.abort', 'files.upload.begin', 'files.upload.finalize', "
    "'files.workspaces.list', 'files.write_text', 'goodnotes.complete', "
    "'goodnotes.content', 'goodnotes.correct', 'goodnotes.notebooks.list', "
    "'goodnotes.pages.list', 'goodnotes.propose', 'goodnotes.pull', 'goodnotes.read', "
    "'goodnotes.runs.list', 'goodnotes.search', 'goodnotes.status', 'goodnotes.work', "
    "'gsqs.start', 'gsqs.status', 'issues.close', 'issues.closure_readiness', "
    "'issues.create', 'issues.handoffs.correct', 'issues.handoffs.list', "
    "'issues.handoffs.record', 'issues.history', 'issues.list', "
    "'issues.memberships.add', 'issues.memberships.confirm', "
    "'issues.memberships.correct', 'issues.memberships.end', "
    "'issues.project_links.add', 'issues.project_links.confirm', "
    "'issues.project_links.end', 'issues.read', 'issues.reopen', 'issues.timeline', "
    "'issues.update', 'issues.work.create_commitment', 'issues.work.create_task', "
    "'knowledge.assertions.create', 'knowledge.assertions.history', "
    "'knowledge.assertions.list', 'knowledge.assertions.read', "
    "'knowledge.assertions.reveal', 'knowledge.assertions.search', "
    "'knowledge.assertions.submit', 'knowledge.coverage', "
    "'knowledge.discovery.checkpoint', 'knowledge.read', 'knowledge.reveal', "
    "'knowledge.search', 'knowledge.semantic_search', 'meetings.context.read', "
    "'meetings.create', 'meetings.list', 'meetings.notes.read_version', "
    "'meetings.notes.versions', 'meetings.provider.bind', "
    "'meetings.provider.reconcile', 'meetings.provider.review', 'meetings.read', "
    "'meetings.record.read', 'meetings.search', 'meetings.series.update', "
    "'meetings.transcript.attach', 'meetings.update', 'native_sources.backfill', "
    "'native_sources.configure', 'native_sources.disable', 'native_sources.discover', "
    "'native_sources.pause', 'native_sources.preflight', 'native_sources.reconcile', "
    "'native_sources.resume', 'native_sources.retry', 'native_sources.status', "
    "'native_sources.sync', 'prep.plan.read', 'prep.plan.refine', 'prep.run.read', "
    "'prep.run.submit', 'programs.members.resolve', 'programs.overview', "
    "'project_controls.configure', 'project_controls.status', "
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
    "'reports.manifest', 'reports.publish', 'reports.read', "
    "'reports.record_run_state', 'reports.resolve_set', 'reports.restore', "
    "'reports.retention.get', 'reports.retention.set', 'reports.search', "
    "'reports.transfer.abort', 'reports.transfer.append', 'reports.transfer.begin', "
    "'reports.transfer.finalize', 'reports.transfer.read_chunk', "
    "'reports.types.create', 'reports.types.list', 'reports.update', 'review.decide', "
    "'review.list', 'schedule_activities.history', 'schedule_activities.list', "
    "'schedule_baselines.approve', 'schedule_baselines.compare', "
    "'schedule_baselines.governing', 'schedule_baselines.list', "
    "'schedule_baselines.propose', 'schedule_baselines.read', "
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
    "'schedule_scenarios.create', 'schedule_scenarios.list', "
    "'schedule_scenarios.read', 'schedule_series.current', 'schedule_series.list', "
    "'schedule_series.match_decisions', 'sources.enroll', 'sources.fetch', "
    "'sources.list', 'sources.metadata', 'sources.status', 'standup_signals.list', "
    "'standup_signals.pack', 'standup_signals.review', 'tasks.bulk_confirm', "
    "'tasks.bulk_preview', 'tasks.comments.create', 'tasks.comments.list', "
    "'tasks.create', 'tasks.history', 'tasks.list', 'tasks.read', 'tasks.search', "
    "'tasks.transition', 'tasks.update')"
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
    "'semantic_search_read', 'source_inspection', 'standup_signals_authoring', "
    "'standup_signals_read', 'status_observation', 'task_authoring', 'task_read')"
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
    "'meeting_prep_planning', 'meeting_read', 'meeting_record_read', "
    "'program_reporting_read', 'project_reports_read', 'record_event_provenance_read', "
    "'record_event_read', 'record_lineage_authoring', 'record_lineage_read', "
    "'relationship_memory_authoring', 'relationship_memory_proposal', "
    "'relationship_memory_read', 'report_authoring', 'report_hold', "
    "'report_lifecycle', 'report_read', 'report_retention', 'review_disposition', "
    "'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', "
    "'semantic_search_read', 'source_inspection', 'standup_signals_authoring', "
    "'standup_signals_read', 'status_observation', 'task_authoring', 'task_read')"
)

#: The names this revision admits.
_NEW_CAPABILITIES: Final = (
    "prep.plan.read",
    "prep.plan.refine",
    "prep.run.read",
    "prep.run.submit",
)
_NEW_PURPOSES: Final = ("meeting_prep_planning",)

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while anything holds what `cbec1fa7014e` cannot, rather
#: than deleting plans, runs, extractions or audit history to make it pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.prep_plans)
         OR EXISTS (SELECT 1 FROM knowledge.prep_runs)
         OR EXISTS (SELECT 1 FROM knowledge.prep_items)
         OR EXISTS (SELECT 1 FROM knowledge.prep_extractions)
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('prep.plan.read', 'prep.plan.refine', 'prep.run.read',
                                 'prep.run.submit')
               OR purpose IN ('meeting_prep_planning')) THEN
        RAISE EXCEPTION 'prep state exists; refusing to downgrade 9f3c7d2e5a18'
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
    op.execute(_PREP_PLANS_DDL)
    op.execute(_PREP_RUNS_DDL)
    op.execute(_PREP_ITEMS_DDL)
    op.execute(_PREP_EXTRACTIONS_DDL)
    for statement in _GUARDS:
        op.execute(statement)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)
    _restate("audit_events", "purpose_is_known", _PURPOSES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(
        "LOCK TABLE knowledge.prep_plans, knowledge.prep_runs, knowledge.prep_items, "
        "knowledge.prep_extractions IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "purpose_is_known", _PURPOSES_BEFORE_THIS_REVISION)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    for statement in _DROP_GUARDS:
        op.execute(statement)
    op.execute(f"DROP TABLE {SCHEMA}.prep_extractions RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_items RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_runs RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_plans RESTRICT")
