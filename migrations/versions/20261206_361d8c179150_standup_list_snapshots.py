"""Standup list snapshots: ingested tracking-list exports and their item rows (WP-SUS-1).

Revision ID: 361d8c179150
Revises: 52622d5f6336
Create Date: 2026-12-06

The one additive revision of WP-SUS-1, on the sole head `52622d5f6336` (WP-LMR-3).
In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `52622d5f6336`; then takes `ACCESS
   EXCLUSIVE` on `embedding_chunks`, the one existing table it alters;
2. creates `standup_list_snapshots` -- one ingested export of a standup
   tracking list per Principal and SHA-256 of its bytes (UNIQUE), with the
   file's workspace locator, the optional Meeting it was found with (composite
   foreign key on `meetings`, `ON DELETE RESTRICT`), its as-of date, export and
   ingest instants, parser version and counts (rows, rejected rows, warnings and
   the distinct warning codes, a closed set);
3. creates `standup_items` -- one row per (snapshot, `item_key`), the list's
   columns with every text bounded and the status a closed set, composite
   foreign key on its snapshot (`ON DELETE RESTRICT`);
4. restates `embedding_chunks.a_chunk_source_kind_is_known` with one more
   source kind, `standup_item`.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any snapshot exists: an export may no longer be in its folder, so
a snapshot is the only copy of what the list said that day. Otherwise it deletes
the index's `standup_item` rows (derived; the sweep rebuilds them), restores the
previous source-kind CHECK and drops the two tables.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "361d8c179150"
down_revision: str | None = "52622d5f6336"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_CHUNKS: Final = "LOCK TABLE knowledge.embedding_chunks IN ACCESS EXCLUSIVE MODE"
_LOCK_SNAPSHOTS: Final = (
    "LOCK TABLE knowledge.standup_list_snapshots, knowledge.standup_items IN ACCESS EXCLUSIVE MODE"
)

_KINDS_NAME: Final = "a_chunk_source_kind_is_known"
_KINDS_BEFORE: Final = (
    "source_kind IN ('capture', 'communication_message', 'constraint', 'entity', 'file', "
    "'intelligence_artifact', 'knowledge_assertion', 'managed_document', 'meeting', "
    "'meeting_note', 'meeting_prep', 'meeting_transcript', 'schedule_activity', 'task')"
)
_KINDS_AT: Final = (
    "source_kind IN ('capture', 'communication_message', 'constraint', 'entity', 'file', "
    "'intelligence_artifact', 'knowledge_assertion', 'managed_document', 'meeting', "
    "'meeting_note', 'meeting_prep', 'meeting_transcript', 'schedule_activity', "
    "'standup_item', 'task')"
)

_SNAPSHOTS_DDL: Final = """
    CREATE TABLE knowledge.standup_list_snapshots (
      snapshot_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      list_name TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      size_bytes BIGINT NOT NULL,
      workspace_id TEXT NOT NULL,
      path TEXT NOT NULL,
      meeting_id TEXT,
      meeting_link TEXT,
      as_of_date DATE NOT NULL,
      exported_at TIMESTAMP WITH TIME ZONE NOT NULL,
      ingested_at TIMESTAMP WITH TIME ZONE NOT NULL,
      parser_version TEXT NOT NULL,
      row_count INTEGER NOT NULL,
      rows_rejected INTEGER NOT NULL,
      parse_warnings INTEGER NOT NULL,
      warning_codes TEXT[] NOT NULL,
      CONSTRAINT standup_list_snapshots_pkey PRIMARY KEY (snapshot_id),
      CONSTRAINT snapshot_id_is_an_opaque_identifier CHECK (snapshot_id ~
        '^stls_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_standup_snapshot_meeting_is_an_opaque_identifier CHECK (meeting_id IS NULL
        OR meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_standup_snapshot_list_is_a_name CHECK (list_name ~
        '^[a-z0-9][a-z0-9._-]{0,63}$'),
      CONSTRAINT a_standup_snapshot_digest_is_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_standup_snapshot_size_is_bounded CHECK (size_bytes BETWEEN 0 AND 4194304),
      CONSTRAINT a_standup_snapshot_workspace_is_an_alias CHECK (workspace_id ~
        '^[a-z][a-z0-9_]{0,63}$'),
      CONSTRAINT a_standup_snapshot_path_is_bounded CHECK (length(path) BETWEEN 1 AND 4096),
      CONSTRAINT a_standup_snapshot_link_is_known CHECK (meeting_link IN ('folder_match',
        'transcript_folder')),
      CONSTRAINT a_standup_snapshot_link_names_its_meeting CHECK ((meeting_id IS NULL) =
        (meeting_link IS NULL)),
      CONSTRAINT a_standup_snapshot_parser_is_a_name CHECK (parser_version ~
        '^[a-z0-9_]{1,64}$'),
      CONSTRAINT a_standup_snapshot_counts_are_bounded CHECK (row_count BETWEEN 0 AND 100000
        AND rows_rejected BETWEEN 0 AND 100000 AND parse_warnings BETWEEN 0 AND 1000000),
      CONSTRAINT a_standup_snapshot_warnings_are_closed_codes CHECK (warning_codes <@
        ARRAY['bad_date', 'bad_item_key', 'bad_timestamp', 'duplicate_column',
        'duplicate_item_key', 'empty_file', 'encoding_replaced', 'field_truncated',
        'malformed_csv', 'missing_column', 'missing_item_key', 'nul_removed', 'ragged_row',
        'too_many_rows', 'unknown_column', 'unknown_status']),
      CONSTRAINT standup_list_snapshots_principal_snapshot_is_unique UNIQUE (principal_id,
        snapshot_id),
      CONSTRAINT one_standup_snapshot_per_digest_and_principal UNIQUE (principal_id, sha256),
      CONSTRAINT a_standup_snapshot_names_a_meeting_of_its_principal FOREIGN KEY (meeting_id,
        principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
        ON DELETE RESTRICT
    )
    """

_SNAPSHOTS_INDEX: Final = """
    CREATE INDEX standup_list_snapshots_by_list ON knowledge.standup_list_snapshots
      (principal_id, list_name, as_of_date, exported_at, snapshot_id)
    """

_ITEMS_DDL: Final = """
    CREATE TABLE knowledge.standup_items (
      principal_id TEXT NOT NULL,
      snapshot_id TEXT NOT NULL,
      item_key TEXT NOT NULL,
      row_no INTEGER NOT NULL,
      status TEXT NOT NULL,
      status_label TEXT,
      title TEXT,
      team_member TEXT,
      project_label TEXT,
      due_date DATE,
      latest_update TEXT,
      blocker TEXT,
      raised_date DATE,
      closed_date DATE,
      completion_requested_by TEXT,
      completion_requested_on DATE,
      completion_approved_by TEXT,
      source TEXT,
      modified_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT standup_items_pkey PRIMARY KEY (principal_id, snapshot_id, item_key),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT snapshot_id_is_an_opaque_identifier CHECK (snapshot_id ~
        '^stls_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_standup_item_key_is_a_bounded_line CHECK (char_length(item_key) BETWEEN 1
        AND 64 AND item_key = btrim(item_key) AND item_key !~ '[[:cntrl:]]'),
      CONSTRAINT a_standup_item_row_is_bounded CHECK (row_no BETWEEN 1 AND 100000),
      CONSTRAINT a_standup_item_status_is_known CHECK (status IN ('blocked', 'closed', 'open',
        'other', 'pending_completion_review')),
      CONSTRAINT a_standup_item_text_is_bounded CHECK ((status_label IS NULL OR
        char_length(status_label) BETWEEN 1 AND 100) AND (title IS NULL OR char_length(title)
        BETWEEN 1 AND 500) AND (team_member IS NULL OR char_length(team_member) BETWEEN 1
        AND 200) AND (project_label IS NULL OR char_length(project_label) BETWEEN 1 AND 200)
        AND (latest_update IS NULL OR char_length(latest_update) BETWEEN 1 AND 8000) AND
        (blocker IS NULL OR char_length(blocker) BETWEEN 1 AND 4000) AND
        (completion_requested_by IS NULL OR char_length(completion_requested_by) BETWEEN 1
        AND 200) AND (completion_approved_by IS NULL OR char_length(completion_approved_by)
        BETWEEN 1 AND 200) AND (source IS NULL OR char_length(source) BETWEEN 1 AND 2000)),
      CONSTRAINT a_standup_item_belongs_to_a_snapshot_of_its_principal FOREIGN KEY
        (principal_id, snapshot_id) REFERENCES knowledge.standup_list_snapshots (principal_id,
        snapshot_id) ON DELETE RESTRICT
    )
    """

#: `downgrade` refuses while any snapshot exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.standup_list_snapshots) THEN
        RAISE EXCEPTION
          'standup list snapshots exist; refusing to downgrade 361d8c179150'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """

_DELETE_ITEM_CHUNKS: Final = (
    "DELETE FROM knowledge.embedding_chunks WHERE source_kind = 'standup_item'"
)


def _restate_kinds(expression: str) -> None:
    op.drop_constraint(_KINDS_NAME, "embedding_chunks", schema=SCHEMA, type_="check")
    op.create_check_constraint(_KINDS_NAME, "embedding_chunks", expression, schema=SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_CHUNKS)
    op.execute(_SNAPSHOTS_DDL)
    op.execute(_SNAPSHOTS_INDEX)
    op.execute(_ITEMS_DDL)
    _restate_kinds(_KINDS_AT)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_CHUNKS)
    op.execute(_LOCK_SNAPSHOTS)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(_DELETE_ITEM_CHUNKS)
    _restate_kinds(_KINDS_BEFORE)
    op.execute("DROP TABLE knowledge.standup_items RESTRICT")
    op.execute("DROP INDEX knowledge.standup_list_snapshots_by_list")
    op.execute("DROP TABLE knowledge.standup_list_snapshots RESTRICT")
