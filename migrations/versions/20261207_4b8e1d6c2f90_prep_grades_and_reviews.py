"""Prep grades, reviewer leases, rulings and grading failures (PREPLOOP WP4).

Revision ID: 4b8e1d6c2f90
Revises: 9f3c7d2e5a18
Create Date: 2026-12-07

The one additive revision of PREPLOOP PR-B (WP4, independent grading), on the
sole head `9f3c7d2e5a18` (PR-A). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `9f3c7d2e5a18`; then takes `ACCESS
   EXCLUSIVE` on `audit_events`, the one existing table it alters;
2. creates `prep_grades` (one grade of a run: the local judge's with its model
   tuple, or a client's with its server-derived platform; a partial UNIQUE per
   ledger key (run, transcript version, model, prompt version) for local
   grades, and one client grade per run), `prep_review_leases` (a reviewer's
   lease; partial UNIQUEs: one active lease per run and one per writer),
   `prep_review_rulings` (the operator's ruling, one per run) and
   `prep_grading_failures` (the grading step's counted failures, one row per
   ledger key);
3. creates the guards: `prep_grades` and `prep_review_rulings` refuse UPDATE,
   DELETE and TRUNCATE (graded evidence; the `9f3c7d2e5a18` precedent);
4. restates `audit_events.capability_is_known` with the frozen sorted set of
   353 names (the 346 `9f3c7d2e5a18` admitted plus the seven `prep.review*`
   names) and `audit_events.purpose_is_known` with 82 (the 80 it admitted plus
   `meeting_prep_review` and `meeting_prep_review_authoring`).

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
Every closed set is a frozen literal and this revision imports nothing from the
live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any grade, lease, ruling, failure
or audit event naming a capability or purpose this revision admits exists.
Otherwise it drops exactly what `upgrade` created, in reverse order, and
restores the previous CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "4b8e1d6c2f90"
down_revision: str | None = "9f3c7d2e5a18"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"

# ---- the tables ---------------------------------------------------------------------

_PREP_GRADES_DDL: Final = """
    CREATE TABLE knowledge.prep_grades (
      grade_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      grader_kind TEXT NOT NULL,
      grader_platform TEXT,
      writer_ref TEXT NOT NULL,
      model TEXT,
      runtime_version TEXT,
      prompt_version TEXT NOT NULL,
      transcript_id TEXT NOT NULL,
      content_sha256 TEXT NOT NULL,
      verdicts JSONB NOT NULL,
      unanticipated JSONB NOT NULL,
      useful INTEGER NOT NULL,
      useful_reasons JSONB NOT NULL,
      counts JSONB NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_grades_pkey PRIMARY KEY (grade_id),
      CONSTRAINT grade_id_is_an_opaque_identifier CHECK (grade_id ~ '^pgrd_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT transcript_id_is_an_opaque_identifier CHECK (transcript_id ~
        '^mtr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_grade_grader_kind_is_known CHECK (grader_kind IN ('client',
        'local_judge')),
      CONSTRAINT a_prep_grade_grader_platform_is_known CHECK (grader_platform IN ('chatgpt',
        'chatllm', 'claude', 'grok', 'local')),
      CONSTRAINT a_prep_grade_names_its_platform_or_its_model CHECK ((grader_kind =
        'local_judge' AND grader_platform IS NULL AND model IS NOT NULL AND runtime_version IS
        NOT NULL) OR (grader_kind = 'client' AND grader_platform IS NOT NULL AND model IS NULL
        AND runtime_version IS NULL)),
      CONSTRAINT a_prep_grade_provenance_is_bounded CHECK (length(writer_ref) BETWEEN 1 AND
        300 AND length(prompt_version) BETWEEN 1 AND 64 AND (model IS NULL OR length(model)
        BETWEEN 1 AND 200) AND (runtime_version IS NULL OR length(runtime_version) <= 64)),
      CONSTRAINT a_prep_grade_digest_is_sha256 CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_prep_grade_document_is_bounded CHECK (jsonb_typeof(verdicts) = 'array' AND
        jsonb_array_length(verdicts) BETWEEN 1 AND 40 AND jsonb_typeof(unanticipated) = 'array'
        AND jsonb_array_length(unanticipated) <= 20 AND jsonb_typeof(useful_reasons) = 'array'
        AND jsonb_array_length(useful_reasons) BETWEEN 1 AND 5 AND jsonb_typeof(counts) =
        'object'),
      CONSTRAINT a_prep_grade_useful_is_one_to_five CHECK (useful BETWEEN 1 AND 5),
      CONSTRAINT a_prep_grade_is_identified_within_its_principal UNIQUE (grade_id,
        principal_id),
      CONSTRAINT a_prep_grade_grades_a_run_of_its_principal FOREIGN KEY(run_id, principal_id)
        REFERENCES knowledge.prep_runs (run_id, principal_id) ON DELETE RESTRICT,
      CONSTRAINT a_prep_grade_belongs_to_a_meeting_of_its_principal FOREIGN KEY(meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON DELETE
        RESTRICT
    )
    """

_PREP_REVIEW_LEASES_DDL: Final = """
    CREATE TABLE knowledge.prep_review_leases (
      lease_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      writer_ref TEXT NOT NULL,
      platform TEXT NOT NULL,
      state TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
      ended_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT prep_review_leases_pkey PRIMARY KEY (lease_id),
      CONSTRAINT lease_id_is_an_opaque_identifier CHECK (lease_id ~ '^plse_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_review_lease_platform_is_known CHECK (platform IN ('chatgpt',
        'chatllm', 'claude', 'grok', 'local')),
      CONSTRAINT a_prep_review_lease_state_is_known CHECK (state IN ('active', 'expired',
        'submitted')),
      CONSTRAINT a_prep_review_lease_writer_is_bounded CHECK (length(writer_ref) BETWEEN 1 AND
        300),
      CONSTRAINT a_prep_review_lease_times_are_consistent CHECK (expires_at > created_at AND
        (state = 'active') = (ended_at IS NULL) AND (ended_at IS NULL OR ended_at >=
        created_at)),
      CONSTRAINT a_prep_review_lease_leases_a_run_of_its_principal FOREIGN KEY(run_id,
        principal_id) REFERENCES knowledge.prep_runs (run_id, principal_id) ON DELETE RESTRICT
    )
    """

_PREP_REVIEW_RULINGS_DDL: Final = """
    CREATE TABLE knowledge.prep_review_rulings (
      ruling_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      verdicts JSONB NOT NULL,
      useful INTEGER,
      content_sha256 TEXT NOT NULL,
      ruled_by TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_review_rulings_pkey PRIMARY KEY (ruling_id),
      CONSTRAINT ruling_id_is_an_opaque_identifier CHECK (ruling_id ~
        '^prul_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_review_ruling_verdicts_are_bounded CHECK (jsonb_typeof(verdicts) =
        'array' AND jsonb_array_length(verdicts) BETWEEN 1 AND 40),
      CONSTRAINT a_prep_review_ruling_useful_is_bounded CHECK (useful IS NULL OR useful
        BETWEEN 1 AND 5),
      CONSTRAINT a_prep_review_ruling_digest_is_sha256 CHECK (content_sha256 ~
        '^[0-9a-f]{64}$'),
      CONSTRAINT a_prep_review_ruling_ruler_is_bounded CHECK (length(ruled_by) BETWEEN 1 AND
        300),
      CONSTRAINT one_prep_review_ruling_per_run UNIQUE (principal_id, run_id),
      CONSTRAINT a_prep_review_ruling_rules_a_run_of_its_principal FOREIGN KEY(run_id,
        principal_id) REFERENCES knowledge.prep_runs (run_id, principal_id) ON DELETE RESTRICT
    )
    """

_PREP_GRADING_FAILURES_DDL: Final = """
    CREATE TABLE knowledge.prep_grading_failures (
      failure_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      transcript_id TEXT NOT NULL,
      model TEXT NOT NULL,
      prompt_version TEXT NOT NULL,
      attempts INTEGER NOT NULL,
      gave_up BOOLEAN NOT NULL,
      failure_reason TEXT NOT NULL,
      calls_needed INTEGER,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_grading_failures_pkey PRIMARY KEY (failure_id),
      CONSTRAINT failure_id_is_an_opaque_identifier CHECK (failure_id ~
        '^pgfl_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT transcript_id_is_an_opaque_identifier CHECK (transcript_id ~
        '^mtr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_grading_failure_reason_is_known CHECK (failure_reason IN
        ('all_chunks_bad', 'deadline', 'model_call_failed', 'mostly_bad', 'over_budget')),
      CONSTRAINT a_prep_grading_failure_counts_the_calls_it_needed CHECK (calls_needed IS NULL
        OR calls_needed >= 1),
      CONSTRAINT a_prep_grading_failure_counts_its_attempts CHECK (attempts >= 1 AND
        updated_at >= created_at AND length(model) BETWEEN 1 AND 200 AND length(prompt_version)
        BETWEEN 1 AND 64),
      CONSTRAINT one_prep_grading_failure_per_ledger_key UNIQUE (principal_id, run_id,
        transcript_id, model, prompt_version),
      CONSTRAINT a_prep_grading_failure_counts_a_run_of_its_principal FOREIGN KEY(run_id,
        principal_id) REFERENCES knowledge.prep_runs (run_id, principal_id) ON DELETE RESTRICT
    )
    """

_INDEXES: Final = (
    (
        "CREATE UNIQUE INDEX one_client_prep_grade_per_run ON knowledge.prep_grades "
        "(principal_id, run_id) WHERE grader_kind = 'client'"
    ),
    (
        "CREATE UNIQUE INDEX one_local_prep_grade_per_ledger_key ON knowledge.prep_grades "
        "(principal_id, run_id, transcript_id, model, prompt_version) WHERE grader_kind = "
        "'local_judge'"
    ),
    (
        "CREATE UNIQUE INDEX one_active_prep_review_lease_per_run ON knowledge.prep_review_leases "
        "(principal_id, run_id) WHERE state = 'active'"
    ),
    (
        "CREATE UNIQUE INDEX one_active_prep_review_lease_per_writer ON "
        "knowledge.prep_review_leases (principal_id, writer_ref) WHERE state = 'active'"
    ),
)

_GUARD_FUNCTION: Final = "prep_review_records_are_append_only"
_GUARDED: Final = ("prep_grades", "prep_review_rulings")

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
    "'prep.plan.read', 'prep.plan.refine', 'prep.review.disputes', 'prep.review.lease', "
    "'prep.review.packet.read', 'prep.review.read', 'prep.review.rule', "
    "'prep.review.submit', 'prep.reviews.due', 'prep.run.read', 'prep.run.submit', "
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
    "'meeting_prep_planning', 'meeting_prep_review', 'meeting_prep_review_authoring', "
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


#: The names this revision admits.
_NEW_CAPABILITIES: Final = (
    "prep.review.disputes",
    "prep.review.lease",
    "prep.review.packet.read",
    "prep.review.read",
    "prep.review.rule",
    "prep.review.submit",
    "prep.reviews.due",
)
_NEW_PURPOSES: Final = ("meeting_prep_review", "meeting_prep_review_authoring")

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while anything holds what `9f3c7d2e5a18` cannot, rather
#: than deleting grades, leases, rulings or audit history to make it pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.prep_grades)
         OR EXISTS (SELECT 1 FROM knowledge.prep_review_leases)
         OR EXISTS (SELECT 1 FROM knowledge.prep_review_rulings)
         OR EXISTS (SELECT 1 FROM knowledge.prep_grading_failures)
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('prep.review.disputes', 'prep.review.lease',
                                 'prep.review.packet.read', 'prep.review.read',
                                 'prep.review.rule', 'prep.review.submit',
                                 'prep.reviews.due')
               OR purpose IN ('meeting_prep_review', 'meeting_prep_review_authoring')) THEN
        RAISE EXCEPTION 'prep review state exists; refusing to downgrade 4b8e1d6c2f90'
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
    op.execute(_PREP_GRADES_DDL)
    op.execute(_PREP_REVIEW_LEASES_DDL)
    op.execute(_PREP_REVIEW_RULINGS_DDL)
    op.execute(_PREP_GRADING_FAILURES_DDL)
    for statement in _INDEXES:
        op.execute(statement)
    for statement in _GUARDS:
        op.execute(statement)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)
    _restate("audit_events", "purpose_is_known", _PURPOSES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(
        "LOCK TABLE knowledge.prep_grades, knowledge.prep_review_leases, "
        "knowledge.prep_review_rulings, knowledge.prep_grading_failures "
        "IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "purpose_is_known", _PURPOSES_BEFORE_THIS_REVISION)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    for statement in _DROP_GUARDS:
        op.execute(statement)
    op.execute(f"DROP TABLE {SCHEMA}.prep_grading_failures RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_review_rulings RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_review_leases RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_grades RESTRICT")
