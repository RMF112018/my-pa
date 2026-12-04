"""Constraint signals: flagged mail and meeting notes for Constraints (WP-CSIG).

Revision ID: b17c9e04a2f6
Revises: 5c2d8e91a4b7
Create Date: 2026-12-04

The one additive revision of WP-CSIG, on the sole head `5c2d8e91a4b7`. In order
it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `5c2d8e91a4b7`; then takes `ACCESS
   EXCLUSIVE` on `audit_events` and on `project_constraint_evidence_links`;
2. creates `constraint_signals` -- one row per flagged item and Constraint (a
   `match`), or per flagged item and Project when it names no Constraint (a
   `candidate`) -- holding identifiers, a score and closed reason codes, never
   message or note text; two partial UNIQUE indexes make a pair unique, so a
   `dismissed` pair can never be written again;
3. creates `constraint_signal_scans` -- what the sweep has read (a content digest
   and a rule version per item), so it touches only new, changed or
   re-versioned items;
4. restates the two CHECKs of `project_constraint_evidence_links` that name the
   evidence kinds, adding `communication_message` (`cmsg_...`) and
   `meeting_note_version` (`mnote_...`), so a confirmed signal can link the item
   it flagged; role stays `reference`;
5. restates `audit_events.capability_is_known` with the frozen sorted set of 336
   names: the 334 `5c2d8e91a4b7` left plus exactly `constraint_signals.list` and
   `constraint_signals.review`. No purpose is added: the read rides
   `constraint_read` and the write `constraint_authoring`.

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
Every closed set is a frozen literal and this revision imports nothing from the
live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any signal, scan or evidence link of a new kind exists, or any
audit event names one of the two capabilities (the `5c2d8e91a4b7` precedent:
refuse rather than delete evidence or audit history). Otherwise it drops exactly
what `upgrade` created, in reverse order, and restores the byte copies of the
previous CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "b17c9e04a2f6"
down_revision: str | None = "5c2d8e91a4b7"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_AUDIT: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"
_LOCK_EVIDENCE: Final = (
    "LOCK TABLE knowledge.project_constraint_evidence_links IN ACCESS EXCLUSIVE MODE"
)

_SIGNALS_DDL: Final = """
    CREATE TABLE knowledge.constraint_signals (
      signal_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      constraint_id TEXT,
      signal_kind TEXT NOT NULL,
      item_kind TEXT NOT NULL,
      item_ref TEXT NOT NULL,
      item_time TIMESTAMP WITH TIME ZONE NOT NULL,
      state TEXT DEFAULT 'new' NOT NULL,
      score SMALLINT NOT NULL,
      reasons TEXT[] NOT NULL,
      rule_version TEXT NOT NULL,
      version INTEGER DEFAULT 1 NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      reviewed_at TIMESTAMP WITH TIME ZONE,
      reviewed_origin TEXT,
      evidence_link_id TEXT,
      PRIMARY KEY (signal_id),
      CONSTRAINT signal_id_is_an_opaque_identifier CHECK (signal_id ~
        '^csg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT project_id_is_an_opaque_identifier CHECK (project_id ~
        '^prj_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_constraint_signal_constraint_is_an_opaque_identifier CHECK
        (constraint_id IS NULL OR constraint_id ~ '^cst_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_constraint_signal_evidence_link_is_an_opaque_identifier CHECK
        (evidence_link_id IS NULL OR evidence_link_id ~ '^cevd_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_constraint_signal_kind_is_known CHECK (signal_kind IN ('match',
        'candidate')),
      CONSTRAINT a_match_names_a_constraint_and_a_candidate_names_none CHECK
        ((signal_kind = 'match') = (constraint_id IS NOT NULL)),
      CONSTRAINT a_constraint_signal_item_matches_its_kind CHECK ((item_kind =
        'communication_message' AND item_ref ~ '^cmsg_[A-Za-z0-9]{8,64}$') OR (item_kind =
        'meeting_note_version' AND item_ref ~ '^mnote_[A-Za-z0-9]{8,64}$')),
      CONSTRAINT a_constraint_signal_state_is_known CHECK (state IN ('new', 'confirmed',
        'dismissed')),
      CONSTRAINT a_constraint_signal_score_is_a_percentage CHECK (score BETWEEN 0 AND 100),
      CONSTRAINT a_constraint_signal_reasons_are_closed_codes CHECK (cardinality(reasons)
        BETWEEN 1 AND 8 AND reasons <@ ARRAY['code_cited', 'reference', 'title_phrase',
        'title_words', 'thread_carry', 'in_subject', 'candidate_language']::text[]),
      CONSTRAINT a_constraint_signal_rule_version_is_a_name CHECK (rule_version ~
        '^[a-z0-9_]{1,64}$'),
      CONSTRAINT a_constraint_signal_version_is_positive CHECK (version >= 1),
      CONSTRAINT a_constraint_signal_updates_after_it_is_made CHECK (updated_at >=
        created_at),
      CONSTRAINT a_reviewed_constraint_signal_records_when_and_by_whom CHECK ((state =
        'new') = (reviewed_at IS NULL) AND (reviewed_at IS NULL) = (reviewed_origin IS
        NULL)),
      CONSTRAINT a_constraint_signal_review_origin_is_known CHECK (reviewed_origin IS NULL
        OR reviewed_origin IN ('client', 'operator')),
      CONSTRAINT only_a_confirmed_match_carries_an_evidence_link CHECK (evidence_link_id IS
        NULL OR (state = 'confirmed' AND signal_kind = 'match')),
      CONSTRAINT constraint_signals_principal_signal_is_unique UNIQUE (principal_id,
        signal_id),
      CONSTRAINT a_constraint_signal_names_a_constraint_of_its_principal FOREIGN KEY
        (principal_id, constraint_id) REFERENCES knowledge.project_constraints (principal_id,
        constraint_id),
      FOREIGN KEY (project_id) REFERENCES knowledge.projects (project_id)
    )
    """

_SCANS_DDL: Final = """
    CREATE TABLE knowledge.constraint_signal_scans (
      principal_id TEXT NOT NULL,
      item_kind TEXT NOT NULL,
      item_ref TEXT NOT NULL,
      content_digest TEXT NOT NULL,
      rule_version TEXT NOT NULL,
      scanned_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT constraint_signal_scans_pkey PRIMARY KEY (principal_id, item_kind,
        item_ref),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_constraint_signal_scan_item_matches_its_kind CHECK ((item_kind =
        'communication_message' AND item_ref ~ '^cmsg_[A-Za-z0-9]{8,64}$') OR (item_kind =
        'meeting_note_version' AND item_ref ~ '^mnote_[A-Za-z0-9]{8,64}$')),
      CONSTRAINT a_constraint_signal_scan_digest_is_sha256 CHECK (content_digest ~
        '^[0-9a-f]{64}$'),
      CONSTRAINT a_constraint_signal_scan_rule_is_a_name CHECK (rule_version ~
        '^[a-z0-9_]{1,64}$')
    )
    """

_SIGNAL_INDEXES: Final = (
    (
        "one_constraint_signal_per_item_and_constraint",
        """
        CREATE UNIQUE INDEX one_constraint_signal_per_item_and_constraint ON
          knowledge.constraint_signals (principal_id, item_kind, item_ref, constraint_id)
          WHERE constraint_id IS NOT NULL
        """,
    ),
    (
        "one_constraint_candidate_per_item_and_project",
        """
        CREATE UNIQUE INDEX one_constraint_candidate_per_item_and_project ON
          knowledge.constraint_signals (principal_id, item_kind, item_ref, project_id)
          WHERE signal_kind = 'candidate'
        """,
    ),
    (
        "constraint_signals_by_project_state",
        """
        CREATE INDEX constraint_signals_by_project_state ON knowledge.constraint_signals
          (principal_id, project_id, state, item_time, signal_id)
        """,
    ),
)

# ---- the evidence link CHECKs, frozen ----------------------------------------------

_EVIDENCE_KIND_BEFORE: Final = (
    "evidence_kind IN ('capture', 'capture_assertion', 'managed_document', "
    "'managed_document_version')"
)
_EVIDENCE_KIND_AT: Final = (
    "evidence_kind IN ('capture', 'capture_assertion', 'managed_document', "
    "'managed_document_version', 'communication_message', 'meeting_note_version')"
)
_EVIDENCE_REF_BEFORE: Final = (
    "(evidence_kind = 'capture' AND evidence_ref ~ '^cap_[A-Za-z0-9]{8,64}$') "
    "OR (evidence_kind = 'capture_assertion' AND evidence_ref ~ '^asrt_[A-Za-z0-9]{8,64}$') "
    "OR (evidence_kind = 'managed_document' AND evidence_ref ~ '^mdoc_[A-Za-z0-9]{8,64}$') "
    "OR (evidence_kind = 'managed_document_version' "
    "AND evidence_ref ~ '^mdver_[A-Za-z0-9]{8,64}$')"
)
_EVIDENCE_REF_AT: Final = (
    _EVIDENCE_REF_BEFORE + " OR (evidence_kind = 'communication_message' "
    "AND evidence_ref ~ '^cmsg_[A-Za-z0-9]{8,64}$') "
    "OR (evidence_kind = 'meeting_note_version' "
    "AND evidence_ref ~ '^mnote_[A-Za-z0-9]{8,64}$')"
)

# ---- the audit vocabulary, frozen ---------------------------------------------------

#: Byte copy of `5c2d8e91a4b7`'s AT set (334 names), the latest prior restatement
#: of `capability_is_known`.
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

#: The set `upgrade` installs: the 334 plus the two WP-CSIG names.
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

_NEW_CAPABILITIES: Final = (
    "constraint_signals.list",
    "constraint_signals.review",
)

_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.constraint_signals)
         OR EXISTS (SELECT 1 FROM knowledge.constraint_signal_scans)
         OR EXISTS (
           SELECT 1 FROM knowledge.project_constraint_evidence_links
            WHERE evidence_kind IN ('communication_message', 'meeting_note_version'))
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('constraint_signals.list', 'constraint_signals.review')) THEN
        RAISE EXCEPTION 'constraint signals exist; refusing to downgrade b17c9e04a2f6'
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
    op.execute(_LOCK_EVIDENCE)
    op.execute(_SIGNALS_DDL)
    for _name, ddl in _SIGNAL_INDEXES:
        op.execute(ddl)
    op.execute(_SCANS_DDL)
    _restate(
        "project_constraint_evidence_links",
        "a_constraint_evidence_kind_is_known",
        _EVIDENCE_KIND_AT,
    )
    _restate(
        "project_constraint_evidence_links",
        "a_constraint_evidence_ref_matches_its_kind",
        _EVIDENCE_REF_AT,
    )
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_AUDIT)
    op.execute(_LOCK_EVIDENCE)
    op.execute("LOCK TABLE knowledge.constraint_signals IN ACCESS EXCLUSIVE MODE")
    op.execute("LOCK TABLE knowledge.constraint_signal_scans IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    _restate(
        "project_constraint_evidence_links",
        "a_constraint_evidence_ref_matches_its_kind",
        _EVIDENCE_REF_BEFORE,
    )
    _restate(
        "project_constraint_evidence_links",
        "a_constraint_evidence_kind_is_known",
        _EVIDENCE_KIND_BEFORE,
    )
    op.execute(f"DROP TABLE {SCHEMA}.constraint_signal_scans RESTRICT")
    for name, _ddl in reversed(_SIGNAL_INDEXES):
        op.execute(f"DROP INDEX {SCHEMA}.{name}")
    op.execute(f"DROP TABLE {SCHEMA}.constraint_signals RESTRICT")
