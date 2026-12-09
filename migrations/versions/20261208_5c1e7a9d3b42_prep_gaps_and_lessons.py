"""Prep gap searches, gap reports, lessons and lesson events (PREPLOOP WP5/WP6).

Revision ID: 5c1e7a9d3b42
Revises: a7e2c4b19d36
Create Date: 2026-12-08

The one additive revision of PREPLOOP PR-C (WP5 gap correction and the lesson
store, WP6 switch-gated application and trends), on the sole head
`a7e2c4b19d36` (WP-ELR-1). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `a7e2c4b19d36`; then takes `ACCESS
   EXCLUSIVE` on `audit_events`, the one existing table it alters;
2. creates `prep_gap_searches` (one my-pa embedding gap search of a settled run
   per (run, grades key, model): the subjects -- never their text -- and the
   indexed records found, dated before the Meeting started), `prep_gap_reports`
   (a client's SharePoint finds as reported, idempotent by content),
   `prep_lessons` (the lesson store's current state: AC5.1's evidence CHECK, a
   structured-payload CHECK, one live lesson per identity) and
   `prep_lesson_events` (every lesson change);
3. creates the guards: `prep_gap_searches`, `prep_gap_reports` and
   `prep_lesson_events` refuse UPDATE, DELETE and TRUNCATE; `prep_lessons`
   refuses DELETE and TRUNCATE (its status changes are UPDATEs, each with an
   event);
4. restates `audit_events.capability_is_known` with the frozen sorted set of
   359 names (the 353 `4b8e1d6c2f90` admitted plus `prep.gaps.due`,
   `prep.gaps.search`, `prep.gaps.report`, `prep.lessons.list`,
   `prep.lesson.veto` and `prep.trends.read`). No purpose is added: the six
   reuse `meeting_prep_review` and `meeting_prep_review_authoring`.

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
Every closed set is a frozen literal and this revision imports nothing from the
live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any gap search, report, lesson,
event or audit event naming a capability this revision admits exists.
Otherwise it drops exactly what `upgrade` created, in reverse order, and
restores the previous CHECK.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "5c1e7a9d3b42"
down_revision: str | None = "a7e2c4b19d36"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = "LOCK TABLE knowledge.audit_events IN ACCESS EXCLUSIVE MODE"
_ID: Final = "[A-Za-z0-9]{8,64}$"
_SHA: Final = "^[0-9a-f]{64}$"
_TERM: Final = "^[a-z0-9][a-z0-9._:#/-]{0,63}$"

# ---- the tables ---------------------------------------------------------------------

_PREP_GAP_SEARCHES_DDL: Final = f"""
    CREATE TABLE knowledge.prep_gap_searches (
      search_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      grades_key TEXT NOT NULL,
      model TEXT NOT NULL,
      subjects JSONB NOT NULL,
      finds JSONB NOT NULL,
      meeting_start_at TIMESTAMP WITH TIME ZONE NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_gap_searches_pkey PRIMARY KEY (search_id),
      CONSTRAINT search_id_is_an_opaque_identifier CHECK (search_id ~ '^pgsr_{_ID}'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~ '^prn_{_ID}'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_{_ID}'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~ '^mtg_{_ID}'),
      CONSTRAINT a_prep_gap_search_names_its_key CHECK (grades_key ~ '{_SHA}' AND
        length(model) BETWEEN 1 AND 200),
      CONSTRAINT a_prep_gap_search_is_bounded CHECK (jsonb_typeof(subjects) = 'array' AND
        jsonb_array_length(subjects) <= 20 AND jsonb_typeof(finds) = 'array' AND
        jsonb_array_length(finds) <= 100),
      CONSTRAINT one_prep_gap_search_per_key UNIQUE (principal_id, run_id, grades_key, model),
      CONSTRAINT a_prep_gap_search_searches_a_run_of_its_principal FOREIGN KEY(run_id,
        principal_id) REFERENCES knowledge.prep_runs (run_id, principal_id) ON DELETE RESTRICT,
      CONSTRAINT a_prep_gap_search_belongs_to_a_meeting_of_its_principal FOREIGN KEY(meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON DELETE
        RESTRICT
    )
    """

_PREP_GAP_REPORTS_DDL: Final = f"""
    CREATE TABLE knowledge.prep_gap_reports (
      report_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      writer_ref TEXT NOT NULL,
      platform TEXT NOT NULL,
      content_sha256 TEXT NOT NULL,
      finds JSONB NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_gap_reports_pkey PRIMARY KEY (report_id),
      CONSTRAINT report_id_is_an_opaque_identifier CHECK (report_id ~ '^pgrp_{_ID}'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~ '^prn_{_ID}'),
      CONSTRAINT run_id_is_an_opaque_identifier CHECK (run_id ~ '^prun_{_ID}'),
      CONSTRAINT a_prep_gap_report_names_its_writer CHECK (platform IN ('chatgpt', 'chatllm',
        'claude', 'grok', 'local', 'other') AND length(writer_ref) BETWEEN 1 AND 300),
      CONSTRAINT a_prep_gap_report_digest_is_sha256 CHECK (content_sha256 ~ '{_SHA}'),
      CONSTRAINT a_prep_gap_report_is_bounded CHECK (jsonb_typeof(finds) = 'array' AND
        jsonb_array_length(finds) <= 20),
      CONSTRAINT one_prep_gap_report_per_content UNIQUE (principal_id, run_id, content_sha256),
      CONSTRAINT a_prep_gap_report_reports_a_run_of_its_principal FOREIGN KEY(run_id,
        principal_id) REFERENCES knowledge.prep_runs (run_id, principal_id) ON DELETE RESTRICT
    )
    """

#: AC5.1: a lesson holds at least one grade id and one evidence ref (a span or a find).
_EVIDENCE_CHECK: Final = (
    "jsonb_typeof(grade_ids) = 'array' AND jsonb_array_length(grade_ids) BETWEEN 1 AND 50 "
    "AND jsonb_typeof(evidence) = 'array' AND jsonb_array_length(evidence) BETWEEN 1 AND 50 "
    "AND NOT jsonb_path_exists(evidence, "
    '\'$[*] ? (!(@.kind == "span" || @.kind == "find") '
    '|| !exists(@.ref ? (@.type() == "object")))\')'
)
#: D-1: frozen copy of `my_pa.domain.meeting.prep_lessons.SHAREPOINT_URL_RULE`
#: (a test proves them equal and runs one URL corpus through both): explicit
#: ASCII classes, case-sensitive `~`, never case folding.
_SHAREPOINT_URL_RULE: Final = (
    r"https://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*"
    r"\.[Ss][Hh][Aa][Rr][Ee][Pp][Oo][Ii][Nn][Tt]\.[Cc][Oo][Mm]"
    r"([/?#][!-~]*)?"
)
#: A payload is one of the structured shapes, never free text.
_PAYLOAD_CHECK: Final = (
    "jsonb_typeof(payload) = 'object' AND ("
    "(kind = 'require_topic' AND payload - 'terms' = '{}'::jsonb "
    "AND jsonb_typeof(payload -> 'terms') = 'array' "
    "AND jsonb_array_length(payload -> 'terms') BETWEEN 1 AND 4 "
    'AND NOT jsonb_path_exists(payload, \'$.terms[*] ? (@.type() != "string" || '
    f'!(@ like_regex "{_TERM}"))\')) '
    "OR (kind IN ('boost_term', 'demote_term') AND payload - 'term' = '{}'::jsonb "
    f"AND (payload ->> 'term') ~ '{_TERM}') "
    "OR (kind = 'drop_item_kind' AND payload - 'item_kind' = '{}'::jsonb "
    "AND (payload ->> 'item_kind') IN ('constraint', 'decision_pending', 'follow_up', "
    "'open_item', 'rfi', 'risk', 'submittal', 'topic')) "
    "OR (kind = 'prefer_source' AND payload - 'source' = '{}'::jsonb "
    "AND (payload -> 'source' ->> 'side') = 'sharepoint' "
    "AND jsonb_typeof(payload -> 'source') = 'object' "
    "AND jsonb_typeof(payload -> 'source' -> 'url') = 'string' "
    "AND (payload -> 'source') - 'side' - 'url' - 'drive_item_id' = '{}'::jsonb "
    f"AND (payload -> 'source' ->> 'url') ~ '^{_SHAREPOINT_URL_RULE}$' "
    "AND length(payload -> 'source' ->> 'url') <= 2048 "
    "AND (NOT (payload -> 'source') ? 'drive_item_id' "
    "OR (jsonb_typeof(payload -> 'source' -> 'drive_item_id') = 'string' "
    "AND (payload -> 'source' ->> 'drive_item_id') ~ '^[^[:space:]]+$' "
    "AND length(payload -> 'source' ->> 'drive_item_id') <= 256))))"
)

#: N-5/B-4: `held_grade_ids` is every grade id the lesson's evidence ever rested on
#: (never truncated; it holds `grade_ids`), `reverted_grade_ids` the held set when
#: it was last reverted (exactly when `reverted_at` is set).
_GRADES_CHECK: Final = (
    "jsonb_typeof(held_grade_ids) = 'array' AND held_grade_ids @> grade_ids "
    "AND jsonb_array_length(held_grade_ids) <= 2000 "
    "AND (reverted_at IS NULL) = (reverted_grade_ids IS NULL) "
    "AND (reverted_grade_ids IS NULL OR jsonb_typeof(reverted_grade_ids) = 'array')"
)

_PREP_LESSONS_DDL: Final = f"""
    CREATE TABLE knowledge.prep_lessons (
      lesson_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      identity_sha256 TEXT NOT NULL,
      scope TEXT NOT NULL,
      scope_key TEXT NOT NULL,
      kind TEXT NOT NULL,
      payload JSONB NOT NULL,
      status TEXT NOT NULL,
      grade_ids JSONB NOT NULL,
      evidence JSONB NOT NULL,
      held_grade_ids JSONB NOT NULL,
      confirmations INTEGER NOT NULL,
      revision INTEGER NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      last_confirmed_at TIMESTAMP WITH TIME ZONE NOT NULL,
      expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
      activated_at TIMESTAMP WITH TIME ZONE,
      reverted_at TIMESTAMP WITH TIME ZONE,
      reverted_grade_ids JSONB,
      ended_at TIMESTAMP WITH TIME ZONE,
      end_reason TEXT,
      CONSTRAINT prep_lessons_pkey PRIMARY KEY (lesson_id),
      CONSTRAINT lesson_id_is_an_opaque_identifier CHECK (lesson_id ~ '^plsn_{_ID}'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~ '^prn_{_ID}'),
      CONSTRAINT a_prep_lesson_identity_is_sha256 CHECK (identity_sha256 ~ '{_SHA}'),
      CONSTRAINT a_prep_lesson_scope_is_known CHECK (scope IN ('attendee_set', 'global',
        'project', 'series') AND ((scope = 'global') = (scope_key = 'global')) AND
        length(scope_key) BETWEEN 1 AND 128),
      CONSTRAINT a_prep_lesson_kind_is_known CHECK (kind IN ('boost_term', 'demote_term',
        'drop_item_kind', 'prefer_source', 'require_topic')),
      CONSTRAINT a_prep_lesson_status_is_known CHECK (status IN ('active', 'expired',
        'shadow', 'vetoed')),
      CONSTRAINT a_prep_lesson_has_its_evidence CHECK ({_EVIDENCE_CHECK}),
      CONSTRAINT a_prep_lesson_payload_is_structured CHECK ({_PAYLOAD_CHECK}),
      CONSTRAINT a_prep_lesson_holds_its_grade_ids CHECK ({_GRADES_CHECK}),
      CONSTRAINT a_prep_lesson_state_is_consistent CHECK (confirmations >= 1 AND revision >= 1
        AND last_confirmed_at >= created_at AND expires_at > last_confirmed_at AND (status IN
        ('shadow', 'active')) = (ended_at IS NULL) AND (status = 'active') = (activated_at IS
        NOT NULL) AND (ended_at IS NULL) = (end_reason IS NULL) AND (end_reason IS NULL OR
        length(end_reason) BETWEEN 1 AND 64)),
      CONSTRAINT a_prep_lesson_is_identified_within_its_principal UNIQUE (lesson_id,
        principal_id)
    )
    """

_PREP_LESSON_EVENTS_DDL: Final = f"""
    CREATE TABLE knowledge.prep_lesson_events (
      event_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      lesson_id TEXT NOT NULL,
      event TEXT NOT NULL,
      reason TEXT,
      detail JSONB NOT NULL,
      actor TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_lesson_events_pkey PRIMARY KEY (event_id),
      CONSTRAINT event_id_is_an_opaque_identifier CHECK (event_id ~ '^plev_{_ID}'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~ '^prn_{_ID}'),
      CONSTRAINT lesson_id_is_an_opaque_identifier CHECK (lesson_id ~ '^plsn_{_ID}'),
      CONSTRAINT a_prep_lesson_event_is_known CHECK (event IN ('confirmed', 'created',
        'dropped', 'expired', 'promoted', 'reverted', 'vetoed')),
      CONSTRAINT a_prep_lesson_event_is_bounded CHECK ((reason IS NULL OR length(reason)
        BETWEEN 1 AND 500) AND jsonb_typeof(detail) = 'object' AND length(actor) BETWEEN 1
        AND 300),
      CONSTRAINT a_prep_lesson_event_belongs_to_a_lesson_of_its_principal FOREIGN
        KEY(lesson_id, principal_id) REFERENCES knowledge.prep_lessons (lesson_id,
        principal_id) ON DELETE RESTRICT
    )
    """

_INDEXES: Final = (
    (
        "CREATE UNIQUE INDEX one_live_prep_lesson_per_identity ON knowledge.prep_lessons "
        "(principal_id, identity_sha256) WHERE status IN ('shadow', 'active')"
    ),
    "CREATE INDEX prep_lessons_by_scope ON knowledge.prep_lessons (principal_id, scope, scope_key)",
    (
        "CREATE INDEX prep_lesson_events_by_lesson ON knowledge.prep_lesson_events "
        "(principal_id, lesson_id, created_at)"
    ),
)

_GUARD_FUNCTION: Final = "prep_lesson_records_are_append_only"
#: Insert-only tables: no UPDATE, no DELETE, no TRUNCATE.
_APPEND_ONLY: Final = ("prep_gap_searches", "prep_gap_reports", "prep_lesson_events")
#: `prep_lessons` changes status by UPDATE (each with an event) but is never deleted.
_UNDELETED: Final = ("prep_lessons",)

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
        CREATE TRIGGER {table}_are_never_deleted
          BEFORE DELETE ON {SCHEMA}.{table}
          FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
        """
        for table in _UNDELETED
    ),
    *(
        f"""
        CREATE TRIGGER {table}_refuse_truncate
          BEFORE TRUNCATE ON {SCHEMA}.{table}
          FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
        """
        for table in (*_APPEND_ONLY, *_UNDELETED)
    ),
)

_DROP_GUARDS: Final = (
    *(
        f"DROP TRIGGER {table}_refuse_truncate ON {SCHEMA}.{table}"
        for table in (*_APPEND_ONLY, *_UNDELETED)
    ),
    *(f"DROP TRIGGER {table}_are_never_deleted ON {SCHEMA}.{table}" for table in _UNDELETED),
    *(f"DROP TRIGGER {table}_are_append_only ON {SCHEMA}.{table}" for table in _APPEND_ONLY),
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

#: The names this revision admits.
_NEW_CAPABILITIES: Final = (
    "prep.gaps.due",
    "prep.gaps.report",
    "prep.gaps.search",
    "prep.lesson.veto",
    "prep.lessons.list",
    "prep.trends.read",
)

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while anything holds what `a7e2c4b19d36` cannot, rather
#: than deleting gap finds, lessons or audit history to make it pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.prep_gap_searches)
         OR EXISTS (SELECT 1 FROM knowledge.prep_gap_reports)
         OR EXISTS (SELECT 1 FROM knowledge.prep_lessons)
         OR EXISTS (SELECT 1 FROM knowledge.prep_lesson_events)
         OR EXISTS (
           SELECT 1 FROM knowledge.audit_events
            WHERE capability IN ('prep.gaps.due', 'prep.gaps.report', 'prep.gaps.search',
                                 'prep.lesson.veto', 'prep.lessons.list',
                                 'prep.trends.read')) THEN
        RAISE EXCEPTION 'prep lesson state exists; refusing to downgrade 5c1e7a9d3b42'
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
    op.execute(_PREP_GAP_SEARCHES_DDL)
    op.execute(_PREP_GAP_REPORTS_DDL)
    op.execute(_PREP_LESSONS_DDL)
    op.execute(_PREP_LESSON_EVENTS_DDL)
    for statement in _INDEXES:
        op.execute(statement)
    for statement in _GUARDS:
        op.execute(statement)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(
        "LOCK TABLE knowledge.prep_gap_searches, knowledge.prep_gap_reports, "
        "knowledge.prep_lessons, knowledge.prep_lesson_events IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_REFUSE_DOWNGRADE)
    _restate("audit_events", "capability_is_known", _CAPABILITIES_BEFORE_THIS_REVISION)
    for statement in _DROP_GUARDS:
        op.execute(statement)
    op.execute(f"DROP TABLE {SCHEMA}.prep_lesson_events RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_lessons RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_gap_reports RESTRICT")
    op.execute(f"DROP TABLE {SCHEMA}.prep_gap_searches RESTRICT")
