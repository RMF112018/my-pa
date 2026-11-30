"""Communications: the mail status override events (WP-MS3).

Revision ID: e8c38d87a8c4
Revises: 4c1d7e0b9a52
Create Date: 2026-11-29

The one additive revision of WP-MS3 (D0 section 3, "Migration C"; Manager
rulings Q1, Q5, Q9, Q15), on the sole head `4c1d7e0b9a52`. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only
   (`SET LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `4c1d7e0b9a52`; then takes `ACCESS
   EXCLUSIVE` on `audit_events` and the two WP-MS2 status tables it alters;
2. creates `communication_status_override_events` -- one append-only row per
   owner-authored override `set` or `clear` of a message or a conversation:
   the target (exactly one of `message_id`, `conversation_id`, by
   `target_kind`; `target_key` is their stored coalesce), the action, the
   status (present exactly for a `set`; never `unknown`, ruling Q15), the
   owner's reason (1 to 500 code points), the idempotency key (unique per
   Principal), the normalized request digest, the event it supersedes and the
   invocation's correlation id. Compare-and-swap without mutation: UNIQUE
   `(principal_id, supersedes_event_id)` gives every event at most one
   successor, a partial UNIQUE on `(principal_id, target_kind, target_key)`
   where `supersedes_event_id IS NULL` gives every target one chain head, and
   the composite foreign key makes a successor name an event of its own
   target. A `clear` always supersedes an event;
3. adds to `communication_status_messages` and
   `communication_status_conversations` the override projection columns
   `active_override_event_id` (a foreign key onto the events),
   `active_override_recorded_at` and `newer_activity_since_override` (NOT NULL
   DEFAULT false, so no existing row is rewritten), with CHECKs that pair the
   event id with its time and with basis `override`. Their triggers already
   admit every non-key column, so the guards are unchanged;
4. creates the event guards: UPDATE and DELETE refused per row, TRUNCATE
   refused per statement (the `52a829ef718a` precedent);
5. creates two indexes on `communication_observation_signals` for the Q11 link
   read (`list_messages_linking_to`): GIN on `reference_ids` and btree on
   `(principal_id, in_reply_to)` (WP-MS2 R2 debt; EXPLAIN in the WP-MS3 report);
6. restates `audit_events.capability_is_known` (the `_restate` precedent: `DROP
   CONSTRAINT` then `ADD CONSTRAINT ... CHECK`) with the frozen sorted set of
   330 names: the 328 `859e93b47a21` left plus exactly
   `communications.status.clear_override` and
   `communications.status.set_override`; and `purpose_is_known` with 75: the 74
   `3b3373d8268e` left plus exactly `communications_status_authoring`.

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
`reason` is the one owner-authored free-text column (the ADR-022 amendment,
ruling Q1): a product annotation, never mail content; the evidence tables are
untouched. Every closed set is a frozen literal and this revision imports
nothing from the live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any override event exists, any
status row names an override, or any audit event names a capability or the
purpose this revision admits (the `61fafdfd2986` precedent: refuse rather than
delete evidence or audit history). Otherwise it drops exactly what `upgrade`
created, in reverse order, and restores the byte copies of the previous CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "e8c38d87a8c4"
down_revision: str | None = "4c1d7e0b9a52"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = (
    "LOCK TABLE knowledge.audit_events, knowledge.communication_status_messages, "
    "knowledge.communication_status_conversations IN ACCESS EXCLUSIVE MODE"
)

_EVENTS_DDL: Final = """
    CREATE TABLE knowledge.communication_status_override_events (
      event_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      target_kind TEXT NOT NULL,
      message_id TEXT,
      conversation_id TEXT,
      target_key TEXT GENERATED ALWAYS AS (COALESCE(message_id, conversation_id)) STORED NOT NULL,
      action TEXT NOT NULL,
      status TEXT,
      reason TEXT NOT NULL,
      idempotency_key TEXT NOT NULL,
      request_sha256 TEXT NOT NULL,
      supersedes_event_id TEXT,
      correlation_id TEXT NOT NULL,
      recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
      PRIMARY KEY (event_id),
      CONSTRAINT event_id_is_an_opaque_identifier CHECK (event_id ~ '^csov_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
          '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT message_id_is_an_opaque_identifier CHECK (message_id ~ '^cmsg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT supersedes_event_id_is_an_opaque_identifier CHECK (supersedes_event_id ~
          '^csov_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT correlation_id_is_an_opaque_identifier CHECK (correlation_id ~
          '^corr_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT an_override_target_kind_is_known CHECK (target_kind IN ('conversation',
          'message')),
      CONSTRAINT an_override_names_exactly_its_one_target CHECK ((target_kind = 'message' AND
          message_id IS NOT NULL AND conversation_id IS NULL) OR (target_kind = 'conversation' AND
          conversation_id IS NOT NULL AND message_id IS NULL)),
      CONSTRAINT an_override_conversation_id_is_bounded CHECK (conversation_id IS NULL OR
          length(conversation_id) BETWEEN 1 AND 2048),
      CONSTRAINT an_override_action_is_known CHECK (action IN ('clear', 'set')),
      CONSTRAINT an_override_status_is_settable CHECK (status IN ('forwarded',
          'forwarded_for_action', 'forwarded_for_reference', 'no_action_needed', 'replied',
          'waiting_on_me', 'waiting_on_others')),
      CONSTRAINT an_override_status_is_present_exactly_when_set CHECK ((action = 'set') = (status IS
          NOT NULL)),
      CONSTRAINT an_override_clear_supersedes_an_event CHECK (action = 'set' OR supersedes_event_id
          IS NOT NULL),
      CONSTRAINT an_override_reason_is_bounded CHECK (char_length(reason) BETWEEN 1 AND 500),
      CONSTRAINT an_override_idempotency_key_is_bounded CHECK (char_length(idempotency_key) BETWEEN
          1 AND 128),
      CONSTRAINT an_override_request_digest_is_sha256 CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT an_override_never_supersedes_itself CHECK (supersedes_event_id IS NULL OR
          supersedes_event_id <> event_id),
      CONSTRAINT an_override_event_is_identified_within_its_principal UNIQUE (event_id,
          principal_id),
      CONSTRAINT an_override_idempotency_key_is_scoped UNIQUE (principal_id, idempotency_key),
      CONSTRAINT an_override_event_has_one_successor UNIQUE (principal_id, supersedes_event_id),
      CONSTRAINT an_override_event_is_keyed_by_its_target UNIQUE (principal_id, target_kind,
          target_key, event_id),
      CONSTRAINT an_override_names_a_message_of_its_principal FOREIGN KEY(message_id, principal_id)
          REFERENCES knowledge.communication_messages (message_id, principal_id) ON DELETE RESTRICT,
      CONSTRAINT an_override_supersedes_an_event_of_its_target FOREIGN KEY(principal_id,
          target_kind, target_key, supersedes_event_id) REFERENCES
          knowledge.communication_status_override_events (principal_id, target_kind, target_key,
          event_id) ON DELETE RESTRICT
    )
    """

_EVENT_INDEXES: Final = (
    (
        "communication_status_override_events_one_head_per_target",
        """
        CREATE UNIQUE INDEX communication_status_override_events_one_head_per_target
          ON knowledge.communication_status_override_events
          (principal_id, target_kind, target_key) WHERE supersedes_event_id IS NULL
        """,
    ),
)

#: The Q11 link read's two indexes (WP-MS2 R2 debt).
_SIGNAL_INDEXES: Final = (
    (
        "communication_observation_signals_by_reference",
        """
        CREATE INDEX communication_observation_signals_by_reference
          ON knowledge.communication_observation_signals USING gin (reference_ids)
        """,
    ),
    (
        "communication_observation_signals_by_in_reply_to",
        """
        CREATE INDEX communication_observation_signals_by_in_reply_to
          ON knowledge.communication_observation_signals (principal_id, in_reply_to)
        """,
    ),
)

#: The status tables gaining the override projection columns, with the CHECK prefix.
_STATUS_TABLES: Final = (
    ("communication_status_messages", "message"),
    ("communication_status_conversations", "conversation"),
)


#: A message row's basis is `override` exactly when its own override decided it;
#: a conversation's may also be `override` through a member's override.
_BASIS_RULE: Final = {
    "message": "(active_override_event_id IS NOT NULL) = (basis = 'override')",
    "conversation": "active_override_event_id IS NULL OR basis = 'override'",
}


def _add_override_columns(table: str, prefix: str) -> str:
    return f"""
    ALTER TABLE knowledge.{table}
      ADD COLUMN active_override_event_id TEXT,
      ADD COLUMN active_override_recorded_at TIMESTAMP WITH TIME ZONE,
      ADD COLUMN newer_activity_since_override BOOLEAN DEFAULT false NOT NULL,
      ADD CONSTRAINT active_override_event_id_is_an_opaque_identifier CHECK
          (active_override_event_id ~ '^csov_[A-Za-z0-9]{{8,64}}$'),
      ADD CONSTRAINT a_{prefix}_status_override_time_has_its_event CHECK
          ((active_override_event_id IS NULL) = (active_override_recorded_at IS NULL)),
      ADD CONSTRAINT a_{prefix}_status_override_basis_has_its_event CHECK
          ({_BASIS_RULE[prefix]}),
      ADD CONSTRAINT a_{prefix}_status_newer_activity_has_its_override CHECK
          (active_override_event_id IS NOT NULL OR NOT newer_activity_since_override),
      ADD CONSTRAINT a_{prefix}_status_override_names_an_event_of_its_principal FOREIGN
          KEY(active_override_event_id, principal_id) REFERENCES
          knowledge.communication_status_override_events (event_id, principal_id) ON
          DELETE RESTRICT
    """


def _drop_override_columns(table: str, prefix: str) -> str:
    return f"""
    ALTER TABLE knowledge.{table}
      DROP CONSTRAINT a_{prefix}_status_override_names_an_event_of_its_principal,
      DROP CONSTRAINT a_{prefix}_status_newer_activity_has_its_override,
      DROP CONSTRAINT a_{prefix}_status_override_basis_has_its_event,
      DROP CONSTRAINT a_{prefix}_status_override_time_has_its_event,
      DROP CONSTRAINT active_override_event_id_is_an_opaque_identifier,
      DROP COLUMN newer_activity_since_override,
      DROP COLUMN active_override_recorded_at,
      DROP COLUMN active_override_event_id
    """


_GUARD_FUNCTION: Final = "communication_status_override_events_are_append_only"

_GUARD: Final = f"""
    CREATE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'communication_status_override_events refuses %', TG_OP
        USING ERRCODE = 'restrict_violation';
    END; $$;
    CREATE TRIGGER {_GUARD_FUNCTION}
      BEFORE UPDATE OR DELETE ON {SCHEMA}.communication_status_override_events
      FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}();
    CREATE TRIGGER communication_status_override_events_refuse_truncate
      BEFORE TRUNCATE ON {SCHEMA}.communication_status_override_events
      FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
    """

# ---- the audit vocabulary, frozen ---------------------------------------------------

#: Byte copy of `859e93b47a21`'s AT set (328 names), the latest prior restatement
#: of `capability_is_known`.
_CAPABILITIES_BEFORE_THIS_REVISION: Final = (
    "capability IN ('canvas.workspace.get', 'canvas.workspace.put', 'capabilities.get', "
    "'capture.archive', 'capture.create', 'capture.list', 'capture.read', 'capture.restore', "
    "'capture.revise', 'capture.search', 'commitments.close', 'commitments.create', "
    "'commitments.history', 'commitments.list', 'commitments.read', 'commitments.search', "
    "'commitments.update', 'commitments.v2.list', 'commitments.v2.read', "
    "'commitments.v2.search', 'commitments.v2.waiting_on', 'commitments.waiting_on', "
    "'communications.coverage', 'communications.read', 'communications.search', "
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
    "'entities.unresolved_mentions', 'entities.unresolved_mentions.resolve', "
    "'entities.update', 'files.copy', 'files.download.begin', 'files.history', 'files.list', "
    "'files.mkdir', 'files.move', 'files.preview', 'files.rename', 'files.restore', "
    "'files.search', 'files.stat', 'files.trash', 'files.upload.abort', "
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
    "'knowledge.assertions.submit', 'knowledge.coverage', 'knowledge.discovery.checkpoint', "
    "'knowledge.read', 'knowledge.reveal', 'knowledge.search', 'meetings.context.read', "
    "'meetings.create', 'meetings.list', 'meetings.notes.read_version', "
    "'meetings.notes.versions', 'meetings.provider.bind', 'meetings.provider.reconcile', "
    "'meetings.provider.review', 'meetings.read', 'meetings.search', "
    "'meetings.series.update', 'meetings.update', 'native_sources.backfill', "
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
    "'relationship_memory.create', 'relationship_memory.get', 'relationship_memory.history', "
    "'relationship_memory.list', 'relationship_memory.propose', "
    "'relationship_memory.restore', 'relationship_memory.revise', "
    "'relationship_memory.search', 'reports.archive', 'reports.begin_cycle', "
    "'reports.commit', 'reports.delete', 'reports.history', 'reports.hold.place', "
    "'reports.hold.release', 'reports.latest', 'reports.list', 'reports.manifest', "
    "'reports.publish', 'reports.read', 'reports.record_run_state', 'reports.resolve_set', "
    "'reports.restore', 'reports.retention.get', 'reports.retention.set', 'reports.search', "
    "'reports.transfer.abort', 'reports.transfer.append', 'reports.transfer.begin', "
    "'reports.transfer.finalize', 'reports.transfer.read_chunk', 'reports.types.create', "
    "'reports.types.list', 'reports.update', 'review.decide', 'review.list', "
    "'schedule_activities.history', 'schedule_activities.list', "
    "'schedule_baselines.approve', 'schedule_baselines.compare', "
    "'schedule_baselines.governing', 'schedule_baselines.list', "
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

#: The same set plus exactly the two override writes -- 330 names, sorted.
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

#: Byte copy of `3b3373d8268e`'s purpose AT set (74 purposes), the latest prior
#: restatement of `purpose_is_known`.
_PURPOSES_BEFORE_THIS_REVISION: Final = (
    "purpose IN ('bounded_enrollment', 'canvas_workspace_authoring', "
    "'canvas_workspace_read', 'capture_authoring', 'capture_review', 'commitment_authoring', "
    "'commitment_read', 'communications_read', 'constraint_authoring', 'constraint_read', "
    "'constraint_sync_authoring', 'constraint_sync_read', 'content_extraction', "
    "'context_preference', 'context_preparation', 'continuity_authoring', "
    "'document_authoring', 'document_read', 'entity_authoring', "
    "'entity_identity_correction', 'entity_observation_ingest', 'entity_proposal', "
    "'entity_read', 'file_workspace_authoring', 'file_workspace_read', 'goodnotes_browse', "
    "'goodnotes_content', 'goodnotes_correction', 'goodnotes_proposal', 'goodnotes_pull', "
    "'goodnotes_pull_observation', 'goodnotes_read', 'goodnotes_work', 'gsqs_b0_execution', "
    "'gsqs_b0_observation', 'issue_authoring', 'issue_read', 'issue_work_authoring', "
    "'knowledge_assertion_authoring', 'knowledge_assertion_observation', "
    "'knowledge_assertion_read', 'knowledge_read', 'knowledge_search', 'lineage_backfill', "
    "'meeting_authoring', 'meeting_note_history_read', 'meeting_read', "
    "'program_reporting_read', 'project_reports_read', 'record_event_provenance_read', "
    "'record_event_read', 'record_lineage_authoring', 'record_lineage_read', "
    "'relationship_memory_authoring', 'relationship_memory_proposal', "
    "'relationship_memory_read', 'report_authoring', 'report_hold', 'report_lifecycle', "
    "'report_read', 'report_retention', 'review_disposition', 'schedule_analysis_authoring', "
    "'schedule_analysis_read', 'schedule_baseline_approval', 'schedule_import', "
    "'schedule_p6_configuration', 'schedule_p6_import', 'schedule_read', "
    "'security_validation', 'source_inspection', 'status_observation', 'task_authoring', "
    "'task_read')"
)

#: The same set plus exactly `communications_status_authoring` -- 75 purposes, sorted.
_PURPOSES_AT_THIS_REVISION: Final = (
    "purpose IN ('bounded_enrollment', 'canvas_workspace_authoring', "
    "'canvas_workspace_read', 'capture_authoring', 'capture_review', "
    "'commitment_authoring', 'commitment_read', 'communications_read', "
    "'communications_status_authoring', 'constraint_authoring', 'constraint_read', "
    "'constraint_sync_authoring', 'constraint_sync_read', 'content_extraction', "
    "'context_preference', 'context_preparation', 'continuity_authoring', "
    "'document_authoring', 'document_read', 'entity_authoring', "
    "'entity_identity_correction', 'entity_observation_ingest', 'entity_proposal', "
    "'entity_read', 'file_workspace_authoring', 'file_workspace_read', 'goodnotes_browse', "
    "'goodnotes_content', 'goodnotes_correction', 'goodnotes_proposal', 'goodnotes_pull', "
    "'goodnotes_pull_observation', 'goodnotes_read', 'goodnotes_work', "
    "'gsqs_b0_execution', 'gsqs_b0_observation', 'issue_authoring', 'issue_read', "
    "'issue_work_authoring', 'knowledge_assertion_authoring', "
    "'knowledge_assertion_observation', 'knowledge_assertion_read', 'knowledge_read', "
    "'knowledge_search', 'lineage_backfill', 'meeting_authoring', "
    "'meeting_note_history_read', 'meeting_read', 'program_reporting_read', "
    "'project_reports_read', 'record_event_provenance_read', 'record_event_read', "
    "'record_lineage_authoring', 'record_lineage_read', 'relationship_memory_authoring', "
    "'relationship_memory_proposal', 'relationship_memory_read', 'report_authoring', "
    "'report_hold', 'report_lifecycle', 'report_read', 'report_retention', "
    "'review_disposition', 'schedule_analysis_authoring', 'schedule_analysis_read', "
    "'schedule_baseline_approval', 'schedule_import', 'schedule_p6_configuration', "
    "'schedule_p6_import', 'schedule_read', 'security_validation', 'source_inspection', "
    "'status_observation', 'task_authoring', 'task_read')"
)

#: The names this revision admits to the audit vocabulary.
_NEW_CAPABILITIES: Final = (
    "communications.status.clear_override",
    "communications.status.set_override",
)
_NEW_PURPOSES: Final = ("communications_status_authoring",)

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while anything holds what `4c1d7e0b9a52` cannot, rather
#: than deleting overrides or audit history to make the downgrade pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.communication_status_override_events)
         OR EXISTS (SELECT 1 FROM knowledge.communication_status_messages
                     WHERE active_override_event_id IS NOT NULL)
         OR EXISTS (SELECT 1 FROM knowledge.communication_status_conversations
                     WHERE active_override_event_id IS NOT NULL)
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('communications.status.clear_override',
                                 'communications.status.set_override')
               OR purpose IN ('communications_status_authoring')) THEN
        RAISE EXCEPTION 'mail status overrides exist; refusing to downgrade e8c38d87a8c4'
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
    op.execute(_EVENTS_DDL)
    for _name, ddl in _EVENT_INDEXES:
        op.execute(ddl)
    for table, prefix in _STATUS_TABLES:
        op.execute(_add_override_columns(table, prefix))
    op.execute(_GUARD)
    for _name, ddl in _SIGNAL_INDEXES:
        op.execute(ddl)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)
    _restate("audit_events", "purpose_is_known", _PURPOSES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute("LOCK TABLE knowledge.communication_status_override_events IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "purpose_is_known", _PURPOSES_BEFORE_THIS_REVISION)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    for name, _ddl in reversed(_SIGNAL_INDEXES):
        op.execute(f"DROP INDEX {SCHEMA}.{name}")
    op.execute(
        "DROP TRIGGER communication_status_override_events_refuse_truncate "
        f"ON {SCHEMA}.communication_status_override_events"
    )
    op.execute(f"DROP TRIGGER {_GUARD_FUNCTION} ON {SCHEMA}.communication_status_override_events")
    op.execute(f"DROP FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()")
    for table, prefix in reversed(_STATUS_TABLES):
        op.execute(_drop_override_columns(table, prefix))
    for name, _ddl in reversed(_EVENT_INDEXES):
        op.execute(f"DROP INDEX {SCHEMA}.{name}")
    op.execute(f"DROP TABLE {SCHEMA}.communication_status_override_events RESTRICT")
