"""Communications: the collector 2.1 mail-status signals and their passes (WP-MS1).

Revision ID: dfbe616e7ccd
Revises: 106f6d1e620b
Create Date: 2026-11-29

The one additive revision of WP-MS1 (D0 section 3, "Migration A"), on the sole
head `106f6d1e620b`. It creates two Principal-partitioned tables in
`knowledge` and touches nothing that existed before it. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only;
2. creates `communication_observation_signals` -- one row per observation
   whose record carried any collector 2.1 signal key: Outlook's last verb code
   (never its name), its time, the item's last modification, the follow-up
   flag and its three date-times, the conversation index as lower-case hex,
   `in_reply_to`, the last 100 `references` tokens, `supplementary` and the
   two `unique_body` declarations (new-only derivation, cut at a quote; the
   derivation string itself is never stored). Each
   value's nullness is paired with its state by a CHECK. The primary key is
   the observation; the foreign key `(observation_id, principal_id)` is onto
   `communication_observations`, so the observation itself is never changed;
3. creates `communication_signal_passes` -- one row per `(principal_id,
   snapshot_id, signals_version)`: the snapshot's signals were written (by the
   ingest, or by `rederive --signals` for a snapshot ingested before), with how
   many observations carried them;
4. creates the guards: one append-only refusal (UPDATE and DELETE) and one
   TRUNCATE refusal on both tables (the `52a829ef718a` precedent).

Both foreign keys are composite with `principal_id` and `ON DELETE RESTRICT`.
No column holds a body, a subject, a display name or an address. Every bound is
a frozen literal and this revision imports nothing from the live domain. No
`GRANT`, no `REVOKE`, no backfill, no capability or purpose change.

`downgrade` locks both tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while either holds a row; otherwise it
drops exactly what `upgrade` created, in reverse order.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "dfbe616e7ccd"
down_revision: str | None = "106f6d1e620b"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_SIGNALS_DDL: Final = """
    CREATE TABLE knowledge.communication_observation_signals (
      observation_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      signals_version TEXT NOT NULL,
      last_verb INTEGER,
      last_verb_state TEXT NOT NULL,
      last_verb_utc TIMESTAMP WITH TIME ZONE,
      last_verb_time_state TEXT NOT NULL,
      item_modified_utc TIMESTAMP WITH TIME ZONE,
      item_modified_state TEXT NOT NULL,
      flag_status TEXT,
      flag_state TEXT NOT NULL,
      flag_start_utc TIMESTAMP WITH TIME ZONE,
      flag_due_utc TIMESTAMP WITH TIME ZONE,
      flag_completed_utc TIMESTAMP WITH TIME ZONE,
      conversation_index_hex TEXT,
      in_reply_to TEXT,
      reference_ids TEXT[],
      supplementary BOOLEAN DEFAULT false NOT NULL,
      unique_body_new_only BOOLEAN,
      unique_body_truncated_at_quote BOOLEAN,
      recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
      PRIMARY KEY (observation_id),
      CONSTRAINT observation_id_is_an_opaque_identifier CHECK (observation_id ~
          '^cobs_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
          '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_communication_signal_version_is_known CHECK (signals_version IN
          ('comms_signals_v1')),
      CONSTRAINT a_communication_signal_verb_state_is_known CHECK (last_verb_state IN
          ('absent', 'invalid', 'present')),
      CONSTRAINT a_communication_signal_verb_time_state_is_known CHECK (last_verb_time_state
          IN ('absent', 'invalid', 'present')),
      CONSTRAINT a_communication_signal_modified_state_is_known CHECK (item_modified_state IN
          ('absent', 'invalid', 'present')),
      CONSTRAINT a_communication_signal_flag_status_is_known CHECK (flag_status IN
          ('complete', 'flagged', 'not_flagged')),
      CONSTRAINT a_communication_signal_flag_state_is_known CHECK (flag_state IN ('absent',
          'invalid', 'present', 'unrecognized')),
      CONSTRAINT a_communication_signal_verb_matches_its_state CHECK ((last_verb_state =
          'present') = (last_verb IS NOT NULL)),
      CONSTRAINT a_communication_signal_verb_time_matches_its_state CHECK
          ((last_verb_time_state = 'present') = (last_verb_utc IS NOT NULL)),
      CONSTRAINT a_communication_signal_modified_time_matches_its_state CHECK
          ((item_modified_state = 'present') = (item_modified_utc IS NOT NULL)),
      CONSTRAINT a_communication_signal_flag_matches_its_state CHECK ((flag_state =
          'present') = (flag_status IS NOT NULL)),
      CONSTRAINT a_communication_signal_conversation_index_is_hex_blocks CHECK
          (conversation_index_hex IS NULL OR (conversation_index_hex ~ '^[0-9a-f]+$' AND
          char_length(conversation_index_hex) BETWEEN 44 AND 4096 AND
          mod(char_length(conversation_index_hex) - 44, 10) = 0)),
      CONSTRAINT a_communication_signal_in_reply_to_is_bounded CHECK (in_reply_to IS NULL OR
          char_length(in_reply_to) BETWEEN 1 AND 998),
      CONSTRAINT a_communication_signal_references_are_bounded CHECK (reference_ids IS NULL OR
          cardinality(reference_ids) BETWEEN 1 AND 100),
      CONSTRAINT a_communication_signal_names_an_observation_of_its_principal FOREIGN KEY
          (observation_id, principal_id) REFERENCES knowledge.communication_observations
          (observation_id, principal_id) ON DELETE RESTRICT
    )
    """

_PASSES_DDL: Final = """
    CREATE TABLE knowledge.communication_signal_passes (
      principal_id TEXT NOT NULL,
      snapshot_id TEXT NOT NULL,
      signals_version TEXT NOT NULL,
      observations_with_signals INTEGER NOT NULL,
      recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT communication_signal_passes_pkey PRIMARY KEY (principal_id, snapshot_id,
          signals_version),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
          '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT snapshot_id_is_an_opaque_identifier CHECK (snapshot_id ~
          '^isnp_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_communication_signal_pass_version_is_known CHECK (signals_version IN
          ('comms_signals_v1')),
      CONSTRAINT a_communication_signal_pass_count_is_non_negative CHECK
          (observations_with_signals >= 0),
      CONSTRAINT a_communication_signal_pass_names_a_snapshot_of_its_principal FOREIGN KEY
          (snapshot_id, principal_id) REFERENCES knowledge.ingest_snapshots (snapshot_id,
          principal_id) ON DELETE RESTRICT
    )
    """

#: `(table, DDL)`, parent before child.
_TABLES: Final = (
    ("communication_observation_signals", _SIGNALS_DDL),
    ("communication_signal_passes", _PASSES_DDL),
)

_APPEND_ONLY_FUNCTION: Final = "communication_signals_rows_are_append_only"
_TRUNCATE_FUNCTION: Final = "communication_signals_refuse_truncate"

_APPEND_ONLY: Final = f"""
    CREATE FUNCTION {SCHEMA}.{_APPEND_ONLY_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
    END; $$
    """

_TRUNCATE: Final = f"""
    CREATE FUNCTION {SCHEMA}.{_TRUNCATE_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION '% refuses %', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
      RETURN NULL;
    END; $$
    """

#: `downgrade` locks both tables before it checks them, so no row can commit
#: between the refusal check and the drops.
_LOCK_TABLES: Final = (
    "LOCK TABLE knowledge.communication_observation_signals, "
    "knowledge.communication_signal_passes IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while either table holds a row rather than deleting
#: ingested evidence to make the downgrade pass (the `52a829ef718a` precedent).
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.communication_observation_signals)
         OR EXISTS (SELECT 1 FROM knowledge.communication_signal_passes) THEN
        RAISE EXCEPTION 'communication signal rows exist; refusing to downgrade dfbe616e7ccd'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for _table, ddl in _TABLES:
        op.execute(ddl)
    op.execute(_APPEND_ONLY)
    op.execute(_TRUNCATE)
    for table, _ddl in _TABLES:
        op.execute(
            f"""
            CREATE TRIGGER {table}_are_append_only
              BEFORE UPDATE OR DELETE ON {SCHEMA}.{table}
              FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_APPEND_ONLY_FUNCTION}()
            """
        )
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
        op.execute(f"DROP TRIGGER {table}_are_append_only ON {SCHEMA}.{table}")
    op.execute(f"DROP FUNCTION {SCHEMA}.{_TRUNCATE_FUNCTION}()")
    op.execute(f"DROP FUNCTION {SCHEMA}.{_APPEND_ONLY_FUNCTION}()")
    for table, _ddl in reversed(_TABLES):
        op.execute(f"DROP TABLE {SCHEMA}.{table} RESTRICT")
