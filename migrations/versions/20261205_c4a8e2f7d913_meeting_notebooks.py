"""Meeting notebooks: the delivery ledger and the NAS-copy version cause (WP-RMNB).

Revision ID: c4a8e2f7d913
Revises: d6e0505b3e2e
Create Date: 2026-12-05

The one additive revision of WP-RMNB, on the sole head `d6e0505b3e2e` (WP-LMR-1,
the shared vector index, itself on PREPLOOP WP1's `7e4b1c9d2a60`). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `d6e0505b3e2e`; then takes `ACCESS
   EXCLUSIVE` on `file_workspace_versions`, the one table it alters;
2. creates `meeting_notebook_deliveries` -- one row per (Meeting, prep version,
   notebook kind), partitioned by `principal_id` like its Meeting siblings:
   what was built (`pdf_sha256`, `page_count`), where it went (`remote_path`),
   the outcome (`status` `delivered`, `failed`, `skipped` or `uploading`, with a
   closed `reason_code`), the retry state (`attempts`, `next_attempt_at`), the
   digest of the build's inputs (`input_sha256`), the cloud document as `stat`
   saw it right after our upload (`remote_id`, `remote_version`,
   `remote_modified_client`) and the timestamps. The primary key is the key, so
   a notebook is recorded once per prep version and kind; a delivered row with
   the same inputs is what stops a second upload, and the recorded cloud
   version is what refuses to replace a notebook someone else has touched.
   Mutable by design: the cycle step rewrites a row as its attempts progress,
   so there is no append-only guard;
3. restates `file_workspace_versions.a_file_version_cause_is_known` with
   `meeting_notebooks.nas_copy` added to the two causes `640aaacc78e8` admitted:
   the step's NAS copy of a rebuilt notebook preserves the copy it replaces.

No capability, purpose or Record Event family is admitted: the step is a
cycles-plane job and the operator CLI is not a capability. Every closed set is a
frozen literal and this revision imports nothing from the live domain. No
`GRANT`, no `REVOKE`, no backfill.

`downgrade` locks both tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any ledger row or any preserved
version with the new cause exists (the `61fafdfd2986` precedent: refuse rather
than delete evidence). Otherwise it restores the previous CHECK and drops the
table.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "c4a8e2f7d913"
down_revision: str | None = "d6e0505b3e2e"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_VERSIONS: Final = "LOCK TABLE knowledge.file_workspace_versions IN ACCESS EXCLUSIVE MODE"

_DELIVERIES_DDL: Final = """
    CREATE TABLE knowledge.meeting_notebook_deliveries (
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      prep_version_number INTEGER NOT NULL,
      kind TEXT NOT NULL,
      status TEXT NOT NULL,
      reason_code TEXT,
      pdf_sha256 TEXT,
      page_count INTEGER,
      remote_path TEXT,
      attempts INTEGER NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      delivered_at TIMESTAMP WITH TIME ZONE,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      input_sha256 TEXT,
      remote_id TEXT,
      remote_version INTEGER,
      remote_modified_client TEXT,
      CONSTRAINT meeting_notebook_deliveries_pkey PRIMARY KEY (principal_id, meeting_id,
        prep_version_number, kind),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (meeting_id ~
        '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_meeting_notebook_prep_version_is_not_negative CHECK (prep_version_number >=
        0),
      CONSTRAINT a_meeting_notebook_kind_is_known CHECK (kind IN ('regular',
        'standup_combined', 'standup_prep_only')),
      CONSTRAINT a_meeting_notebook_status_is_known CHECK (status IN ('delivered', 'failed',
        'skipped', 'uploading')),
      CONSTRAINT a_meeting_notebook_reason_is_a_token CHECK (reason_code IS NULL OR
        reason_code ~ '^[a-z][a-z0-9_]{0,63}$'),
      CONSTRAINT a_meeting_notebook_digest_is_sha256 CHECK (pdf_sha256 IS NULL OR pdf_sha256 ~
        '^[0-9a-f]{64}$'),
      CONSTRAINT a_meeting_notebook_page_count_is_bounded CHECK (page_count IS NULL OR
        page_count BETWEEN 1 AND 500),
      CONSTRAINT a_meeting_notebook_remote_path_is_bounded CHECK (remote_path IS NULL OR
        length(remote_path) BETWEEN 1 AND 1024),
      CONSTRAINT a_meeting_notebook_attempts_are_not_negative CHECK (attempts >= 0),
      CONSTRAINT a_delivered_meeting_notebook_records_what_and_where CHECK (status <>
        'delivered' OR (pdf_sha256 IS NOT NULL AND page_count IS NOT NULL AND remote_path IS
        NOT NULL AND delivered_at IS NOT NULL)),
      CONSTRAINT an_undelivered_meeting_notebook_says_why CHECK (status = 'delivered' OR
        reason_code IS NOT NULL),
      CONSTRAINT a_meeting_notebook_updates_after_it_is_made CHECK (updated_at >= created_at),
      CONSTRAINT a_meeting_notebook_input_digest_is_sha256 CHECK (input_sha256 IS NULL OR
        input_sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_meeting_notebook_remote_id_is_bounded CHECK (remote_id IS NULL OR
        length(remote_id) BETWEEN 1 AND 128),
      CONSTRAINT a_meeting_notebook_remote_version_is_not_negative CHECK (remote_version IS
        NULL OR remote_version >= 0),
      CONSTRAINT a_meeting_notebook_remote_mtime_is_bounded CHECK (remote_modified_client IS
        NULL OR length(remote_modified_client) BETWEEN 1 AND 64),
      CONSTRAINT a_meeting_notebook_remote_identity_is_whole CHECK ((remote_id IS NULL) =
        (remote_version IS NULL)),
      CONSTRAINT a_meeting_notebook_belongs_to_a_meeting_of_its_principal FOREIGN KEY
        (meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id) ON
        DELETE RESTRICT
    )
    """

_CAUSES_BEFORE_THIS_REVISION: Final = "cause IN ('files.upload.finalize', 'files.write_text')"
_CAUSES_AT_THIS_REVISION: Final = (
    "cause IN ('files.upload.finalize', 'files.write_text', 'meeting_notebooks.nas_copy')"
)

_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.meeting_notebook_deliveries)
         OR EXISTS (
           SELECT 1 FROM knowledge.file_workspace_versions
            WHERE cause = 'meeting_notebooks.nas_copy') THEN
        RAISE EXCEPTION 'meeting notebooks exist; refusing to downgrade c4a8e2f7d913'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(table: str, name: str, expression: str) -> None:
    op.drop_constraint(name, table, schema=SCHEMA, type_="check")
    op.create_check_constraint(name, table, expression, schema=SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_VERSIONS)
    op.execute(_DELIVERIES_DDL)
    _restate("file_workspace_versions", "a_file_version_cause_is_known", _CAUSES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_VERSIONS)
    op.execute("LOCK TABLE knowledge.meeting_notebook_deliveries IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    _restate(
        "file_workspace_versions", "a_file_version_cause_is_known", _CAUSES_BEFORE_THIS_REVISION
    )
    op.execute(f"DROP TABLE {SCHEMA}.meeting_notebook_deliveries RESTRICT")
