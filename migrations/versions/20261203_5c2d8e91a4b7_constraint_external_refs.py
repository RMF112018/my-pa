"""Constraint external references: the log-row to Constraint pairing (WP-CEREF).

Revision ID: 5c2d8e91a4b7
Revises: 23f8c68fb349
Create Date: 2026-12-03

The one additive revision of WP-CEREF, on the sole head `23f8c68fb349`. In order
it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `23f8c68fb349`; then takes `ACCESS
   EXCLUSIVE` on `audit_events`;
2. creates `constraint_external_refs` -- one row per pairing of an external log
   row (a workbook's item ID, `external_row_key`, within an `external_scope`
   such as one workbook) with a Constraint of the same Principal. A pairing is
   retired (`retired_at`), never deleted; two partial UNIQUE indexes over live
   pairings give every external row at most one Constraint and every
   Constraint at most one row per scope, and a retired pairing blocks neither;
3. restates `audit_events.capability_is_known` (the `_restate` precedent: `DROP
   CONSTRAINT` then `ADD CONSTRAINT ... CHECK`) with the frozen sorted set of 334
   names: the 330 `e8c38d87a8c4` left plus exactly
   `constraint_external_refs.bind`, `.list`, `.resolve` and `.unbind`. No
   purpose is added: the two reads ride `constraint_read` and the two writes
   `constraint_authoring`.

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
`external_row_label` is the log row's title when it was paired, a human check
and never an identity or workbook content. Every closed set is a frozen literal
and this revision imports nothing from the live domain. No `GRANT`, no `REVOKE`,
no backfill.

`downgrade` locks the table `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any pairing exists or any audit
event names one of the four capabilities (the `e8c38d87a8c4` precedent: refuse
rather than delete evidence or audit history). Otherwise it drops exactly what
`upgrade` created, in reverse order, and restores the byte copy of the previous
CHECK.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "5c2d8e91a4b7"
down_revision: str | None = "23f8c68fb349"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_AUDIT: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"

_REFS_DDL: Final = """
    CREATE TABLE knowledge.constraint_external_refs (
      external_ref_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      constraint_id TEXT NOT NULL,
      external_kind TEXT NOT NULL,
      external_scope TEXT NOT NULL,
      external_row_key TEXT NOT NULL,
      external_row_label TEXT,
      origin TEXT NOT NULL,
      version INTEGER DEFAULT 1 NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      retired_at TIMESTAMP WITH TIME ZONE,
      PRIMARY KEY (external_ref_id),
      CONSTRAINT external_ref_id_is_an_opaque_identifier CHECK (external_ref_id ~
        '^cxr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT project_id_is_an_opaque_identifier CHECK (project_id ~
        '^prj_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT constraint_id_is_an_opaque_identifier CHECK (constraint_id ~
        '^cst_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_constraint_external_ref_kind_is_known CHECK (external_kind IN
        ('excel_workbook')),
      CONSTRAINT a_constraint_external_ref_scope_is_opaque CHECK
        (length(trim(external_scope)) BETWEEN 1 AND 1024 AND external_scope !~ '\\s'),
      CONSTRAINT a_constraint_external_ref_row_key_is_opaque CHECK
        (length(trim(external_row_key)) BETWEEN 1 AND 256 AND external_row_key !~ '\\s'),
      CONSTRAINT a_constraint_external_ref_label_is_bounded CHECK (external_row_label IS NULL
        OR length(trim(external_row_label)) BETWEEN 1 AND 256),
      CONSTRAINT a_constraint_external_ref_origin_is_known CHECK (origin IN ('client',
        'operator')),
      CONSTRAINT a_constraint_external_ref_version_is_positive CHECK (version >= 1),
      CONSTRAINT a_constraint_external_ref_retires_after_it_is_made CHECK (retired_at IS NULL
        OR retired_at >= created_at),
      CONSTRAINT constraint_external_refs_principal_ref_is_unique UNIQUE (principal_id,
        external_ref_id),
      CONSTRAINT a_constraint_external_ref_names_a_constraint_of_its_principal FOREIGN KEY
        (principal_id, constraint_id) REFERENCES knowledge.project_constraints (principal_id,
        constraint_id),
      FOREIGN KEY (project_id) REFERENCES knowledge.projects (project_id)
    )
    """

_REFS_INDEXES: Final = (
    (
        "one_live_constraint_external_ref_per_row",
        """
        CREATE UNIQUE INDEX one_live_constraint_external_ref_per_row ON
          knowledge.constraint_external_refs (principal_id, project_id, external_kind,
          external_scope, external_row_key) WHERE retired_at IS NULL
        """,
    ),
    (
        "one_live_constraint_external_ref_per_constraint",
        """
        CREATE UNIQUE INDEX one_live_constraint_external_ref_per_constraint ON
          knowledge.constraint_external_refs (principal_id, constraint_id, external_kind,
          external_scope) WHERE retired_at IS NULL
        """,
    ),
    (
        "constraint_external_refs_by_project_scope",
        """
        CREATE INDEX constraint_external_refs_by_project_scope ON
          knowledge.constraint_external_refs (principal_id, project_id, external_scope)
        """,
    ),
)

# ---- the audit vocabulary, frozen ---------------------------------------------------

#: Byte copy of `e8c38d87a8c4`'s AT set (330 names), the latest prior restatement
#: of `capability_is_known` (`dfbe616e7ccd` and `23f8c68fb349` restated nothing).
_CAPABILITIES_BEFORE_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', "
    "'capture.archive', 'capture.create', 'capture.list', 'capture.read', 'capture.restore', "
    "'capture.revise', 'capture.search', 'commitments.close', 'commitments.create', "
    "'commitments.history', 'commitments.list', 'commitments.read', 'commitments.search', "
    "'commitments.update', 'commitments.v2.list', 'commitments.v2.read', "
    "'commitments.v2.search', 'commitments.v2.waiting_on', 'commitments.waiting_on', "
    "'communications.coverage', 'communications.read', 'communications.search', "
    "'communications.status.clear_override', 'communications.status.set_override', "
    "'constraint_categories.create', 'constraint_categories.deactivate', "
    "'constraint_categories.list', 'constraint_categories.reorder', "
    "'constraint_categories.update', 'constraint_sync.acknowledge', 'constraint_sync.apply', "
    "'constraint_sync.conflicts', 'constraint_sync.delta', 'constraint_sync.preview', "
    "'constraint_sync.resolve', 'constraint_sync.state', 'constraints.close', "
    "'constraints.close_follow_up', 'constraints.create', 'constraints.create_published', "
    "'constraints.history', 'constraints.list', 'constraints.overview', "
    "'constraints.portfolio_list', 'constraints.portfolio_overview', "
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
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', 'entities.update', "
    "'files.copy', 'files.download.begin', 'files.history', 'files.list', 'files.mkdir', "
    "'files.move', 'files.preview', 'files.rename', 'files.restore', 'files.search', "
    "'files.stat', 'files.trash', 'files.upload.abort', 'files.upload.begin', "
    "'files.upload.finalize', 'files.workspaces.list', 'files.write_text', "
    "'goodnotes.complete', 'goodnotes.content', 'goodnotes.correct', "
    "'goodnotes.notebooks.list', 'goodnotes.pages.list', 'goodnotes.propose', 'goodnotes.pull', "
    "'goodnotes.read', 'goodnotes.runs.list', 'goodnotes.search', 'goodnotes.status', "
    "'goodnotes.work', 'gsqs.start', 'gsqs.status', 'issues.close', 'issues.closure_readiness', "
    "'issues.create', 'issues.handoffs.correct', 'issues.handoffs.list', "
    "'issues.handoffs.record', 'issues.history', 'issues.list', 'issues.memberships.add', "
    "'issues.memberships.confirm', 'issues.memberships.correct', 'issues.memberships.end', "
    "'issues.project_links.add', 'issues.project_links.confirm', 'issues.project_links.end', "
    "'issues.read', 'issues.reopen', 'issues.timeline', 'issues.update', "
    "'issues.work.create_commitment', 'issues.work.create_task', 'knowledge.assertions.create', "
    "'knowledge.assertions.history', 'knowledge.assertions.list', 'knowledge.assertions.read', "
    "'knowledge.assertions.reveal', 'knowledge.assertions.search', "
    "'knowledge.assertions.submit', 'knowledge.coverage', 'knowledge.discovery.checkpoint', "
    "'knowledge.read', 'knowledge.reveal', 'knowledge.search', 'meetings.context.read', "
    "'meetings.create', 'meetings.list', 'meetings.notes.read_version', "
    "'meetings.notes.versions', 'meetings.provider.bind', 'meetings.provider.reconcile', "
    "'meetings.provider.review', 'meetings.read', 'meetings.search', 'meetings.series.update', "
    "'meetings.update', 'native_sources.backfill', 'native_sources.configure', "
    "'native_sources.disable', 'native_sources.discover', 'native_sources.pause', "
    "'native_sources.preflight', 'native_sources.reconcile', 'native_sources.resume', "
    "'native_sources.retry', 'native_sources.status', 'native_sources.sync', "
    "'programs.members.resolve', 'programs.overview', 'project_controls.configure', "
    "'project_controls.status', 'project_reports.catalog', 'project_reports.compare', "
    "'project_reports.coverage', 'project_reports.query', 'project_reports.record_history', "
    "'record_events.list', 'record_events.provenance', 'records.associations.assert', "
    "'records.associations.confirm', 'records.associations.contest', "
    "'records.associations.correct', 'records.associations.end', "
    "'records.associations.history', 'records.associations.reinstate', 'records.backfill.plan', "
    "'records.backfill.report', 'records.lineage', 'records.lineage.related', "
    "'relationship_memory.archive', 'relationship_memory.create', 'relationship_memory.get', "
    "'relationship_memory.history', 'relationship_memory.list', 'relationship_memory.propose', "
    "'relationship_memory.restore', 'relationship_memory.revise', 'relationship_memory.search', "
    "'reports.archive', 'reports.begin_cycle', 'reports.commit', 'reports.delete', "
    "'reports.history', 'reports.hold.place', 'reports.hold.release', 'reports.latest', "
    "'reports.list', 'reports.manifest', 'reports.publish', 'reports.read', "
    "'reports.record_run_state', 'reports.resolve_set', 'reports.restore', "
    "'reports.retention.get', 'reports.retention.set', 'reports.search', "
    "'reports.transfer.abort', 'reports.transfer.append', 'reports.transfer.begin', "
    "'reports.transfer.finalize', 'reports.transfer.read_chunk', 'reports.types.create', "
    "'reports.types.list', 'reports.update', 'review.decide', 'review.list', "
    "'schedule_activities.history', 'schedule_activities.list', 'schedule_baselines.approve', "
    "'schedule_baselines.compare', 'schedule_baselines.governing', 'schedule_baselines.list', "
    "'schedule_baselines.propose', 'schedule_baselines.read', 'schedule_baselines.reject', "
    "'schedule_baselines.revoke', 'schedule_baselines.set_governing', "
    "'schedule_baselines.withdraw', 'schedule_changes.list', 'schedule_cpm_runs.activities', "
    "'schedule_cpm_runs.create', 'schedule_cpm_runs.read', 'schedule_p6_activities.list', "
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

#: The 330 above plus exactly the four `constraint_external_refs.*` names (334).
_CAPABILITIES_AT_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', "
    "'capture.archive', 'capture.create', 'capture.list', 'capture.read', 'capture.restore', "
    "'capture.revise', 'capture.search', 'commitments.close', 'commitments.create', "
    "'commitments.history', 'commitments.list', 'commitments.read', 'commitments.search', "
    "'commitments.update', 'commitments.v2.list', 'commitments.v2.read', "
    "'commitments.v2.search', 'commitments.v2.waiting_on', 'commitments.waiting_on', "
    "'communications.coverage', 'communications.read', 'communications.search', "
    "'communications.status.clear_override', 'communications.status.set_override', "
    "'constraint_categories.create', 'constraint_categories.deactivate', "
    "'constraint_categories.list', 'constraint_categories.reorder', "
    "'constraint_categories.update', 'constraint_external_refs.bind', "
    "'constraint_external_refs.list', 'constraint_external_refs.resolve', "
    "'constraint_external_refs.unbind', 'constraint_sync.acknowledge', 'constraint_sync.apply', "
    "'constraint_sync.conflicts', 'constraint_sync.delta', 'constraint_sync.preview', "
    "'constraint_sync.resolve', 'constraint_sync.state', 'constraints.close', "
    "'constraints.close_follow_up', 'constraints.create', 'constraints.create_published', "
    "'constraints.history', 'constraints.list', 'constraints.overview', "
    "'constraints.portfolio_list', 'constraints.portfolio_overview', "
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
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', 'entities.update', "
    "'files.copy', 'files.download.begin', 'files.history', 'files.list', 'files.mkdir', "
    "'files.move', 'files.preview', 'files.rename', 'files.restore', 'files.search', "
    "'files.stat', 'files.trash', 'files.upload.abort', 'files.upload.begin', "
    "'files.upload.finalize', 'files.workspaces.list', 'files.write_text', "
    "'goodnotes.complete', 'goodnotes.content', 'goodnotes.correct', "
    "'goodnotes.notebooks.list', 'goodnotes.pages.list', 'goodnotes.propose', 'goodnotes.pull', "
    "'goodnotes.read', 'goodnotes.runs.list', 'goodnotes.search', 'goodnotes.status', "
    "'goodnotes.work', 'gsqs.start', 'gsqs.status', 'issues.close', 'issues.closure_readiness', "
    "'issues.create', 'issues.handoffs.correct', 'issues.handoffs.list', "
    "'issues.handoffs.record', 'issues.history', 'issues.list', 'issues.memberships.add', "
    "'issues.memberships.confirm', 'issues.memberships.correct', 'issues.memberships.end', "
    "'issues.project_links.add', 'issues.project_links.confirm', 'issues.project_links.end', "
    "'issues.read', 'issues.reopen', 'issues.timeline', 'issues.update', "
    "'issues.work.create_commitment', 'issues.work.create_task', 'knowledge.assertions.create', "
    "'knowledge.assertions.history', 'knowledge.assertions.list', 'knowledge.assertions.read', "
    "'knowledge.assertions.reveal', 'knowledge.assertions.search', "
    "'knowledge.assertions.submit', 'knowledge.coverage', 'knowledge.discovery.checkpoint', "
    "'knowledge.read', 'knowledge.reveal', 'knowledge.search', 'meetings.context.read', "
    "'meetings.create', 'meetings.list', 'meetings.notes.read_version', "
    "'meetings.notes.versions', 'meetings.provider.bind', 'meetings.provider.reconcile', "
    "'meetings.provider.review', 'meetings.read', 'meetings.search', 'meetings.series.update', "
    "'meetings.update', 'native_sources.backfill', 'native_sources.configure', "
    "'native_sources.disable', 'native_sources.discover', 'native_sources.pause', "
    "'native_sources.preflight', 'native_sources.reconcile', 'native_sources.resume', "
    "'native_sources.retry', 'native_sources.status', 'native_sources.sync', "
    "'programs.members.resolve', 'programs.overview', 'project_controls.configure', "
    "'project_controls.status', 'project_reports.catalog', 'project_reports.compare', "
    "'project_reports.coverage', 'project_reports.query', 'project_reports.record_history', "
    "'record_events.list', 'record_events.provenance', 'records.associations.assert', "
    "'records.associations.confirm', 'records.associations.contest', "
    "'records.associations.correct', 'records.associations.end', "
    "'records.associations.history', 'records.associations.reinstate', 'records.backfill.plan', "
    "'records.backfill.report', 'records.lineage', 'records.lineage.related', "
    "'relationship_memory.archive', 'relationship_memory.create', 'relationship_memory.get', "
    "'relationship_memory.history', 'relationship_memory.list', 'relationship_memory.propose', "
    "'relationship_memory.restore', 'relationship_memory.revise', 'relationship_memory.search', "
    "'reports.archive', 'reports.begin_cycle', 'reports.commit', 'reports.delete', "
    "'reports.history', 'reports.hold.place', 'reports.hold.release', 'reports.latest', "
    "'reports.list', 'reports.manifest', 'reports.publish', 'reports.read', "
    "'reports.record_run_state', 'reports.resolve_set', 'reports.restore', "
    "'reports.retention.get', 'reports.retention.set', 'reports.search', "
    "'reports.transfer.abort', 'reports.transfer.append', 'reports.transfer.begin', "
    "'reports.transfer.finalize', 'reports.transfer.read_chunk', 'reports.types.create', "
    "'reports.types.list', 'reports.update', 'review.decide', 'review.list', "
    "'schedule_activities.history', 'schedule_activities.list', 'schedule_baselines.approve', "
    "'schedule_baselines.compare', 'schedule_baselines.governing', 'schedule_baselines.list', "
    "'schedule_baselines.propose', 'schedule_baselines.read', 'schedule_baselines.reject', "
    "'schedule_baselines.revoke', 'schedule_baselines.set_governing', "
    "'schedule_baselines.withdraw', 'schedule_changes.list', 'schedule_cpm_runs.activities', "
    "'schedule_cpm_runs.create', 'schedule_cpm_runs.read', 'schedule_p6_activities.list', "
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

_NEW_CAPABILITIES: Final = (
    "constraint_external_refs.bind",
    "constraint_external_refs.list",
    "constraint_external_refs.resolve",
    "constraint_external_refs.unbind",
)

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while anything holds what `23f8c68fb349` cannot, rather
#: than deleting pairings or audit history to make the downgrade pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.constraint_external_refs)
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('constraint_external_refs.bind',
                                 'constraint_external_refs.list',
                                 'constraint_external_refs.resolve',
                                 'constraint_external_refs.unbind')) THEN
        RAISE EXCEPTION 'constraint external refs exist; refusing to downgrade 5c2d8e91a4b7'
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
    op.execute(_REFS_DDL)
    for _name, ddl in _REFS_INDEXES:
        op.execute(ddl)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_AUDIT)
    op.execute("LOCK TABLE knowledge.constraint_external_refs IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    for name, _ddl in reversed(_REFS_INDEXES):
        op.execute(f"DROP INDEX {SCHEMA}.{name}")
    op.execute(f"DROP TABLE {SCHEMA}.constraint_external_refs RESTRICT")
