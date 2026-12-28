"""The daily report notebook ledger (delivery contract R06).

Revision ID: 5f0c8d2b7a61
Revises: 8b3d5f1e9c27
Create Date: 2026-12-28

One additive table, `report_notebook_deliveries`: a row for a Principal's operating day, so a
day can never have two notebooks. The Meetings' ledger cannot hold it: its key is a Meeting.
A row names one exact standalone report version by id and digest, and has no foreign key to
it: a report's own retention must not depend on a delivery ledger.

No existing table is altered or locked. No capability, purpose or file cause is admitted, no
`GRANT`, no backfill. `downgrade` refuses with `restrict_violation`, deleting nothing, while
the table holds a row.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "5f0c8d2b7a61"
down_revision: str | None = "8b3d5f1e9c27"
branch_labels: str | None = None
depends_on: str | None = None

_TABLE_DDL: Final = """
    CREATE TABLE knowledge.report_notebook_deliveries (
      principal_id TEXT NOT NULL,
      operating_date DATE NOT NULL,
      status TEXT NOT NULL,
      reason_code TEXT,
      report_id TEXT,
      version_id TEXT,
      version_number INTEGER,
      content_sha256 TEXT,
      body_sha256 TEXT,
      ready_sha256 TEXT,
      manifest_sha256 TEXT,
      profile TEXT,
      layout_sha256 TEXT,
      pdf_sha256 TEXT,
      page_count INTEGER,
      folder_id TEXT,
      remote_path TEXT,
      fence INTEGER NOT NULL,
      attempts INTEGER NOT NULL,
      check_after TIMESTAMP WITH TIME ZONE NOT NULL,
      remote_id TEXT,
      remote_modified_client TEXT,
      delivered_at TIMESTAMP WITH TIME ZONE,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT report_notebook_deliveries_pkey PRIMARY KEY (principal_id, operating_date),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_report_notebook_status_is_known CHECK (status IN ('claimed',
        'delivered', 'held', 'uploading')),
      CONSTRAINT a_report_notebook_reason_is_a_token CHECK (reason_code IS NULL OR
        reason_code ~ '^[a-z][a-z0-9_]{0,63}$'),
      CONSTRAINT an_undelivered_report_notebook_says_why CHECK ((status = 'delivered')
        = (reason_code IS NULL)),
      CONSTRAINT a_report_notebook_binding_is_whole CHECK (num_nulls(report_id,
        version_id, version_number, content_sha256, body_sha256, ready_sha256,
        manifest_sha256, profile, layout_sha256, pdf_sha256, page_count, folder_id,
        remote_path) IN (0, 13)),
      CONSTRAINT a_report_notebook_in_hand_is_bound CHECK (status = 'held' OR
        report_id IS NOT NULL),
      CONSTRAINT a_report_notebook_names_a_report_version CHECK (report_id IS NULL OR
        (report_id ~ '^grpt_[A-Za-z0-9]{8,64}$' AND version_id ~ '^grver_[A-Za-z0-9]{8,64}$'
        AND version_number >= 1)),
      CONSTRAINT a_report_notebook_digest_is_sha256 CHECK ((content_sha256 IS NULL OR
        content_sha256 ~ '^[0-9a-f]{64}$') AND (body_sha256 IS NULL OR body_sha256 ~
        '^[0-9a-f]{64}$') AND (ready_sha256 IS NULL OR ready_sha256 ~ '^[0-9a-f]{64}$') AND
        (manifest_sha256 IS NULL OR manifest_sha256 ~ '^[0-9a-f]{64}$') AND (layout_sha256
        IS NULL OR layout_sha256 ~ '^[0-9a-f]{64}$') AND (pdf_sha256 IS NULL OR pdf_sha256 ~
        '^[0-9a-f]{64}$')),
      CONSTRAINT a_report_notebook_page_count_is_bounded CHECK (page_count IS NULL OR
        page_count BETWEEN 1 AND 500),
      CONSTRAINT a_report_notebook_target_is_bounded CHECK (folder_id IS NULL OR
        (length(folder_id) BETWEEN 1 AND 128 AND length(remote_path) BETWEEN 1 AND 1024 AND
        length(profile) BETWEEN 1 AND 128)),
      CONSTRAINT a_report_notebook_counts_are_not_negative CHECK (fence >= 0 AND attempts >= 0),
      CONSTRAINT a_delivered_report_notebook_was_read_back CHECK ((status =
        'delivered') = (delivered_at IS NOT NULL AND remote_id IS NOT NULL)),
      CONSTRAINT a_report_notebook_remote_identity_is_bounded CHECK ((remote_id IS
        NULL OR length(remote_id) BETWEEN 1 AND 128) AND (remote_modified_client IS NULL OR
        length(remote_modified_client) BETWEEN 1 AND 64)),
      CONSTRAINT a_report_notebook_updates_after_it_is_made CHECK (updated_at >= created_at)
    )
    """

_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.report_notebook_deliveries) THEN
        RAISE EXCEPTION 'report notebooks exist; refusing to downgrade 5f0c8d2b7a61'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_TABLE_DDL)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("LOCK TABLE knowledge.report_notebook_deliveries IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    op.execute("DROP TABLE knowledge.report_notebook_deliveries")
