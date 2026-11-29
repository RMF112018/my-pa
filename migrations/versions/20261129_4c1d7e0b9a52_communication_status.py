"""Communications: the mail status projection `mail_status_v1` (WP-MS2).

Revision ID: 4c1d7e0b9a52
Revises: dfbe616e7ccd
Create Date: 2026-11-29

The one additive revision of WP-MS2 (D0 section 3, "Migration B"), on the sole
head `dfbe616e7ccd`. It creates three Principal-partitioned tables in
`knowledge` and touches nothing that existed before it. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only;
2. creates `communication_status_messages` -- one row per message: its stored
   (stage A) status, basis, closed reason codes (at most 12), evidence message
   ids (at most 10), whether stage B may turn it to no action
   (`automation_sensitive`), the message's current Outlook verb code and flag
   times, the self fingerprint and the inputs digest it was computed under.
   The foreign key `(message_id, principal_id)` is onto
   `communication_messages`, which is never changed;
3. creates `communication_status_conversations` -- one row per
   `(principal_id, conversation_id)`: the conversation's stored status and the
   latest message it follows (a foreign key onto the messages), indexed by
   status;
4. creates `communication_status_state` -- one row per Principal: the rule
   version, the current self fingerprint and state, and the rule version of
   the last full pass (NULL before one);
5. creates the guards: one named-mutable-column trigger per table (its keys
   never change; DELETE is refused) and one TRUNCATE refusal on all three (the
   `52a829ef718a` precedent).

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
No column holds a body, a subject, a note, a display name or an address. Every
closed set is a frozen literal and this revision imports nothing from the live
domain. No `GRANT`, no `REVOKE`, no backfill (the projection is filled by
`restatus` and the sweep), no capability or purpose change; the WP-MS3
override columns are not here.

`downgrade` locks the three tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any holds a row; otherwise it
drops exactly what `upgrade` created, in reverse order.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "4c1d7e0b9a52"
down_revision: str | None = "dfbe616e7ccd"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_COMMUNICATION_STATUS_MESSAGES_DDL: Final = """
    CREATE TABLE knowledge.communication_status_messages (
      message_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      conversation_id TEXT,
      rule_version TEXT NOT NULL,
      status TEXT NOT NULL,
      basis TEXT NOT NULL,
      reasons TEXT[] NOT NULL,
      evidence_message_ids TEXT[] NOT NULL,
      automation_sensitive BOOLEAN NOT NULL,
      outlook_last_verb INTEGER,
      outlook_last_verb_utc TIMESTAMP WITH TIME ZONE,
      outlook_flag_status TEXT,
      outlook_flag_start_utc TIMESTAMP WITH TIME ZONE,
      outlook_flag_due_utc TIMESTAMP WITH TIME ZONE,
      outlook_flag_completed_utc TIMESTAMP WITH TIME ZONE,
      self_fingerprint TEXT NOT NULL,
      inputs_sha256 TEXT NOT NULL,
      computed_at TIMESTAMP WITH TIME ZONE NOT NULL,
      PRIMARY KEY (message_id),
      CONSTRAINT message_id_is_an_opaque_identifier CHECK (message_id ~
          '^cmsg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
          '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_message_status_conversation_id_is_bounded CHECK (conversation_id IS NULL OR
          length(conversation_id) BETWEEN 1 AND 2048),
      CONSTRAINT a_message_status_rule_is_known CHECK (rule_version IN ('mail_status_v1')),
      CONSTRAINT a_message_status_is_known CHECK (status IN ('forwarded', 'forwarded_for_action',
          'forwarded_for_reference', 'no_action_needed', 'replied', 'unknown', 'waiting_on_me',
          'waiting_on_others')),
      CONSTRAINT a_message_status_basis_is_known CHECK (basis IN ('inferred', 'outlook',
          'override', 'threaded')),
      CONSTRAINT a_message_status_reason_is_known CHECK (reasons <@ ARRAY['automated_sender',
          'coverage_incomplete_since', 'flag_complete', 'flag_flagged',
          'forward_message_not_captured', 'forward_note_unavailable', 'inferred_default_reply',
          'inferred_forward_prefix', 'inferred_reply_prefix', 'keyword_for_action',
          'keyword_for_reference', 'keyword_none', 'keyword_tie_action_wins', 'no_reply_since',
          'no_response', 'outside_coverage', 'owner_authored', 'owner_bcc_only', 'owner_cc_only',
          'owner_forward_prefix', 'owner_forward_verb', 'owner_not_addressed', 'owner_on_to',
          'self_unknown', 'self_unverified', 'sender_absent', 'superseded_by_later_message',
          'threaded_conversation_index', 'threaded_in_reply_to', 'threaded_references',
          'verb_forward', 'verb_reply', 'verb_reply_all', 'verb_reply_to_folder_ignored',
          'verb_time_absent', 'verb_unrecognized']),
      CONSTRAINT a_message_status_has_at_most_twelve_reasons CHECK (cardinality(reasons) <= 12),
      CONSTRAINT a_message_status_has_bounded_evidence CHECK (cardinality(evidence_message_ids)
          BETWEEN 1 AND 10),
      CONSTRAINT only_a_waiting_message_status_is_automation_sensitive CHECK (NOT
          automation_sensitive OR status = 'waiting_on_me'),
      CONSTRAINT a_message_status_verb_time_has_its_verb CHECK (outlook_last_verb_utc IS NULL OR
          outlook_last_verb IS NOT NULL),
      CONSTRAINT a_message_status_flag_is_known CHECK (outlook_flag_status IN ('complete',
          'flagged', 'not_flagged')),
      CONSTRAINT a_message_status_flag_time_has_its_flag CHECK (outlook_flag_status IS NOT NULL OR
          (outlook_flag_start_utc IS NULL AND outlook_flag_due_utc IS NULL AND
          outlook_flag_completed_utc IS NULL)),
      CONSTRAINT a_message_status_self_fingerprint_is_sha256 CHECK (self_fingerprint ~
          '^[0-9a-f]{64}$'),
      CONSTRAINT a_message_status_inputs_digest_is_sha256 CHECK (inputs_sha256 ~
          '^[0-9a-f]{64}$'),
      CONSTRAINT a_message_status_names_a_message_of_its_principal FOREIGN KEY(message_id,
          principal_id) REFERENCES knowledge.communication_messages (message_id, principal_id) ON
          DELETE RESTRICT
    )
    """

_COMMUNICATION_STATUS_CONVERSATIONS_DDL: Final = """
    CREATE TABLE knowledge.communication_status_conversations (
      principal_id TEXT NOT NULL,
      conversation_id TEXT NOT NULL,
      rule_version TEXT NOT NULL,
      status TEXT NOT NULL,
      basis TEXT NOT NULL,
      reasons TEXT[] NOT NULL,
      evidence_message_ids TEXT[] NOT NULL,
      latest_message_id TEXT NOT NULL,
      latest_message_time TIMESTAMP WITH TIME ZONE NOT NULL,
      self_fingerprint TEXT NOT NULL,
      inputs_sha256 TEXT NOT NULL,
      computed_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT communication_status_conversations_pkey PRIMARY KEY (principal_id,
          conversation_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
          '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT latest_message_id_is_an_opaque_identifier CHECK (latest_message_id ~
          '^cmsg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_conversation_status_conversation_id_is_bounded CHECK (length(conversation_id)
          BETWEEN 1 AND 2048),
      CONSTRAINT a_conversation_status_rule_is_known CHECK (rule_version IN ('mail_status_v1')),
      CONSTRAINT a_conversation_status_is_known CHECK (status IN ('forwarded',
          'forwarded_for_action', 'forwarded_for_reference', 'no_action_needed', 'replied',
          'unknown', 'waiting_on_me', 'waiting_on_others')),
      CONSTRAINT a_conversation_status_basis_is_known CHECK (basis IN ('inferred', 'outlook',
          'override', 'threaded')),
      CONSTRAINT a_conversation_status_reason_is_known CHECK (reasons <@ ARRAY['automated_sender',
          'coverage_incomplete_since', 'flag_complete', 'flag_flagged',
          'forward_message_not_captured', 'forward_note_unavailable', 'inferred_default_reply',
          'inferred_forward_prefix', 'inferred_reply_prefix', 'keyword_for_action',
          'keyword_for_reference', 'keyword_none', 'keyword_tie_action_wins', 'no_reply_since',
          'no_response', 'outside_coverage', 'owner_authored', 'owner_bcc_only', 'owner_cc_only',
          'owner_forward_prefix', 'owner_forward_verb', 'owner_not_addressed', 'owner_on_to',
          'self_unknown', 'self_unverified', 'sender_absent', 'superseded_by_later_message',
          'threaded_conversation_index', 'threaded_in_reply_to', 'threaded_references',
          'verb_forward', 'verb_reply', 'verb_reply_all', 'verb_reply_to_folder_ignored',
          'verb_time_absent', 'verb_unrecognized']),
      CONSTRAINT a_conversation_status_has_at_most_twelve_reasons CHECK (cardinality(reasons) <=
          12),
      CONSTRAINT a_conversation_status_has_bounded_evidence CHECK
          (cardinality(evidence_message_ids) BETWEEN 1 AND 10),
      CONSTRAINT a_conversation_status_self_fingerprint_is_sha256 CHECK (self_fingerprint ~
          '^[0-9a-f]{64}$'),
      CONSTRAINT a_conversation_status_inputs_digest_is_sha256 CHECK (inputs_sha256 ~
          '^[0-9a-f]{64}$'),
      CONSTRAINT a_conversation_status_names_a_latest_message_of_its_principal FOREIGN
          KEY(latest_message_id, principal_id) REFERENCES knowledge.communication_messages
          (message_id, principal_id) ON DELETE RESTRICT
    )
    """

_COMMUNICATION_STATUS_STATE_DDL: Final = """
    CREATE TABLE knowledge.communication_status_state (
      principal_id TEXT NOT NULL,
      rule_version TEXT NOT NULL,
      self_fingerprint TEXT NOT NULL,
      self_state TEXT NOT NULL,
      full_pass_rule_version TEXT,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      PRIMARY KEY (principal_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
          '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_status_state_rule_is_known CHECK (rule_version IN ('mail_status_v1')),
      CONSTRAINT a_status_state_full_pass_rule_is_known CHECK (full_pass_rule_version IN
          ('mail_status_v1')),
      CONSTRAINT a_status_state_self_state_is_known CHECK (self_state IN ('derived',
          'derived_unverified', 'unknown')),
      CONSTRAINT a_status_state_self_fingerprint_is_sha256 CHECK (self_fingerprint ~
          '^[0-9a-f]{64}$')
    )
    """

#: `(table, DDL)`, in creation order.
_TABLES: Final = (
    ("communication_status_messages", _COMMUNICATION_STATUS_MESSAGES_DDL),
    ("communication_status_conversations", _COMMUNICATION_STATUS_CONVERSATIONS_DDL),
    ("communication_status_state", _COMMUNICATION_STATUS_STATE_DDL),
)

#: `(name, DDL)`.
_INDEXES: Final = (
    (
        "communication_status_messages_by_conversation",
        """
        CREATE INDEX communication_status_messages_by_conversation
          ON knowledge.communication_status_messages (principal_id, conversation_id, status)
        """,
    ),
    (
        "communication_status_conversations_by_status",
        """
        CREATE INDEX communication_status_conversations_by_status
          ON knowledge.communication_status_conversations (principal_id, status)
        """,
    ),
)

#: The key columns of each table: an UPDATE that changes any of them is refused.
#: Every other column is the projection and may move.
_KEYS: Final = (
    ("communication_status_messages", ("message_id", "principal_id", "conversation_id")),
    ("communication_status_conversations", ("principal_id", "conversation_id")),
    ("communication_status_state", ("principal_id",)),
)


def _guard_function(table: str) -> str:
    return f"{table}_change_only_their_projection"


def _named_mutable(table: str, keys: tuple[str, ...]) -> str:
    """One BEFORE UPDATE OR DELETE guard: DELETE is refused, a key change is refused."""
    function = _guard_function(table)
    changed = " OR ".join(f"NEW.{key} IS DISTINCT FROM OLD.{key}" for key in keys)
    return f"""
    CREATE FUNCTION {SCHEMA}.{function}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '{table} rows are never deleted'
          USING ERRCODE = 'restrict_violation';
      END IF;
      IF {changed} THEN
        RAISE EXCEPTION '{table} changes only its named mutable columns'
          USING ERRCODE = 'restrict_violation';
      END IF;
      RETURN NEW;
    END; $$;
    CREATE TRIGGER {function}
      BEFORE UPDATE OR DELETE ON {SCHEMA}.{table}
      FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{function}()
    """


_TRUNCATE_FUNCTION: Final = "communication_status_refuses_truncate"

_TRUNCATE: Final = f"""
    CREATE FUNCTION {SCHEMA}.{_TRUNCATE_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION '% refuses %', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
      RETURN NULL;
    END; $$
    """

#: `downgrade` locks the tables before it checks them, so no row can commit
#: between the refusal check and the drops.
_LOCK_TABLES: Final = (
    "LOCK TABLE knowledge.communication_status_messages, "
    "knowledge.communication_status_conversations, "
    "knowledge.communication_status_state IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while any table holds a row rather than deleting the
#: projection to make the downgrade pass (the `52a829ef718a` precedent).
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.communication_status_messages)
         OR EXISTS (SELECT 1 FROM knowledge.communication_status_conversations)
         OR EXISTS (SELECT 1 FROM knowledge.communication_status_state) THEN
        RAISE EXCEPTION 'communication status rows exist; refusing to downgrade 4c1d7e0b9a52'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for _table, ddl in _TABLES:
        op.execute(ddl)
    for _name, ddl in _INDEXES:
        op.execute(ddl)
    for table, keys in _KEYS:
        op.execute(_named_mutable(table, keys))
    op.execute(_TRUNCATE)
    for table, _ddl in _TABLES:
        op.execute(
            f"""
            CREATE TRIGGER {table}_refuse_truncate
              BEFORE TRUNCATE ON {SCHEMA}.{table}
              FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_TRUNCATE_FUNCTION}()
            """
        )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(_REFUSE_DOWNGRADE)
    for table, _ddl in reversed(_TABLES):
        op.execute(f"DROP TRIGGER {table}_refuse_truncate ON {SCHEMA}.{table}")
    op.execute(f"DROP FUNCTION {SCHEMA}.{_TRUNCATE_FUNCTION}()")
    for table, _keys in reversed(_KEYS):
        function = _guard_function(table)
        op.execute(f"DROP TRIGGER {function} ON {SCHEMA}.{table}")
        op.execute(f"DROP FUNCTION {SCHEMA}.{function}()")
    for name, _ddl in reversed(_INDEXES):
        op.execute(f"DROP INDEX {SCHEMA}.{name}")
    for table, _ddl in reversed(_TABLES):
        op.execute(f"DROP TABLE {SCHEMA}.{table} RESTRICT")
