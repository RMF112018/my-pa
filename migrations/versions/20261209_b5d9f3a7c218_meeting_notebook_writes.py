"""What my-pa writes back into a reMarkable notebook (WP-RMNT-2).

Revision ID: b5d9f3a7c218
Revises: e9c043e18778
Create Date: 2026-12-09

The one additive revision of WP-RMNT-2, on `e9c043e18778` (WP-ELR-2a, which
follows WP-RMNT-1's notebook reads at `e3b7a1c95d20`). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision and leaves
   the database at `e9c043e18778`; then takes `ACCESS EXCLUSIVE` on
   `meeting_notebook_reads`, the one existing table it alters;
2. adds to `meeting_notebook_reads` the append step's record: the
   transcription it put into the notebook (`appended_transcription_id`), the
   notebook pages those typed pages occupy (`appended_first_page`,
   `appended_page_count`) and when (`appended_at`) -- all four or none, and an
   `appended` read always names its pages;
3. creates `meeting_notebook_writes` -- one row per notebook (Principal and
   cloud path): the page ids of the Plaud summary pages my-pa inserted in front
   (the pull leaves them out of its page numbering) and of an insert under way,
   the summary's digest, source and the document id it produced, a
   `blocked_reason` that stops every further write to that notebook until the
   operator clears it, and a `summary_blocked_reason` that stops only the
   summary insert (a refusal of the summary rebuild never stops the append).

No capability, purpose or profile changes: both writes are `cycles`-plane steps
and an operator CLI, never an MCP name. The foreign key is composite with
`principal_id` and `ON DELETE RESTRICT`. Every closed set is a frozen literal;
nothing is imported from the live domain. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks both tables and refuses with `restrict_violation`, deleting
nothing, while any notebook write row exists or any read records an append.
Otherwise it drops exactly what `upgrade` added, in reverse order.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "b5d9f3a7c218"
down_revision: str | None = "e9c043e18778"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_READS: Final = "LOCK TABLE knowledge.meeting_notebook_reads IN ACCESS EXCLUSIVE MODE"
_SHA: Final = "^[0-9a-f]{64}$"

_READ_COLUMNS: Final = (
    "ALTER TABLE knowledge.meeting_notebook_reads "
    "ADD COLUMN appended_transcription_id TEXT, "
    "ADD COLUMN appended_first_page INTEGER, "
    "ADD COLUMN appended_page_count INTEGER, "
    "ADD COLUMN appended_at TIMESTAMP WITH TIME ZONE, "
    "ADD CONSTRAINT a_notebook_read_append_is_an_identifier CHECK "
    "(appended_transcription_id IS NULL OR appended_transcription_id ~ "
    "'^nbtx_[A-Za-z0-9]{8,64}$'), "
    "ADD CONSTRAINT a_notebook_read_append_is_whole CHECK "
    "((appended_transcription_id IS NULL) = (appended_first_page IS NULL) "
    "AND (appended_first_page IS NULL) = (appended_page_count IS NULL) "
    "AND (appended_page_count IS NULL) = (appended_at IS NULL)), "
    "ADD CONSTRAINT a_notebook_read_append_range_is_bounded CHECK "
    "(appended_first_page IS NULL OR (appended_first_page BETWEEN 1 AND 1000 "
    "AND appended_page_count BETWEEN 1 AND 60)), "
    "ADD CONSTRAINT an_appended_notebook_read_names_its_pages CHECK "
    "(status <> 'appended' OR appended_first_page IS NOT NULL)"
)

_DROP_READ_COLUMNS: Final = (
    "ALTER TABLE knowledge.meeting_notebook_reads "
    "DROP CONSTRAINT an_appended_notebook_read_names_its_pages, "
    "DROP CONSTRAINT a_notebook_read_append_range_is_bounded, "
    "DROP CONSTRAINT a_notebook_read_append_is_whole, "
    "DROP CONSTRAINT a_notebook_read_append_is_an_identifier, "
    "DROP COLUMN appended_at, "
    "DROP COLUMN appended_page_count, "
    "DROP COLUMN appended_first_page, "
    "DROP COLUMN appended_transcription_id"
)

_WRITES_DDL: Final = f"""
    CREATE TABLE knowledge.meeting_notebook_writes (
      principal_id TEXT NOT NULL,
      remote_path TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      summary_page_ids TEXT[] NOT NULL,
      pending_page_ids TEXT[] NOT NULL,
      summary_sha256 TEXT,
      summary_source TEXT,
      summary_document_id TEXT,
      summary_inserted_at TIMESTAMP WITH TIME ZONE,
      blocked_reason TEXT,
      blocked_at TIMESTAMP WITH TIME ZONE,
      summary_blocked_reason TEXT,
      summary_blocked_at TIMESTAMP WITH TIME ZONE,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT meeting_notebook_writes_pkey PRIMARY KEY (principal_id, remote_path),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_notebook_write_remote_path_is_bounded CHECK (length(remote_path) BETWEEN 2
        AND 1024 AND remote_path LIKE '/%'),
      CONSTRAINT a_notebook_write_has_bounded_page_ids CHECK (cardinality(summary_page_ids) <=
        20 AND cardinality(pending_page_ids) <= 20 AND array_position(summary_page_ids, NULL)
        IS NULL AND array_position(pending_page_ids, NULL) IS NULL),
      CONSTRAINT a_notebook_write_summary_digest_is_sha256 CHECK (summary_sha256 IS NULL OR
        summary_sha256 ~ '{_SHA}'),
      CONSTRAINT a_notebook_write_summary_has_a_source CHECK ((summary_sha256 IS NULL) =
        (summary_source IS NULL)),
      CONSTRAINT a_notebook_write_summary_source_is_known CHECK (summary_source IN ('external',
        'note_version', 'transcript_folder')),
      CONSTRAINT a_notebook_write_document_id_is_bounded CHECK (summary_document_id IS NULL OR
        length(summary_document_id) BETWEEN 1 AND 128),
      CONSTRAINT a_notebook_write_block_is_a_token CHECK (blocked_reason IS NULL OR
        blocked_reason ~ '^[a-z][a-z0-9_]{{0,63}}$'),
      CONSTRAINT a_notebook_write_block_is_dated CHECK ((blocked_reason IS NULL) = (blocked_at
        IS NULL)),
      CONSTRAINT a_notebook_write_summary_block_is_a_token CHECK (summary_blocked_reason IS
        NULL OR summary_blocked_reason ~ '^[a-z][a-z0-9_]{{0,63}}$'),
      CONSTRAINT a_notebook_write_summary_block_is_dated CHECK ((summary_blocked_reason IS
        NULL) = (summary_blocked_at IS NULL)),
      CONSTRAINT a_notebook_write_updates_after_it_is_made CHECK (updated_at >= created_at),
      CONSTRAINT a_notebook_write_belongs_to_a_meeting_of_its_principal FOREIGN KEY
        (meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
        ON DELETE RESTRICT
    )
    """

#: `downgrade` refuses while anything holds what `e9c043e18778` cannot, rather
#: than deleting the record of what was written into a notebook.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.meeting_notebook_writes)
         OR EXISTS (
           SELECT 1 FROM knowledge.meeting_notebook_reads
            WHERE appended_transcription_id IS NOT NULL) THEN
        RAISE EXCEPTION 'notebook writes exist; refusing to downgrade b5d9f3a7c218'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_READS)
    op.execute(_READ_COLUMNS)
    op.execute(_WRITES_DDL)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(
        "LOCK TABLE knowledge.meeting_notebook_reads, knowledge.meeting_notebook_writes "
        "IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(f"DROP TABLE {SCHEMA}.meeting_notebook_writes RESTRICT")
    op.execute(_DROP_READ_COLUMNS)
