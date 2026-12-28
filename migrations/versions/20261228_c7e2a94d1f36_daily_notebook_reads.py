"""Notebook reads of the daily report's notebook (SCI-EB action feedback R01).

Revision ID: c7e2a94d1f36
Revises: 5f0c8d2b7a61
Create Date: 2026-12-28

Provisional: the parent and the identifier await the integrator's allocation.

`knowledge.meeting_notebook_reads` says what a read is of. `source_kind` is `meeting` for
every row that exists and for every later one that does not say otherwise; a
`daily_report` read has no Meeting, names the day's row of
`report_notebook_deliveries`, and keeps in `daily_pages` which printed page each ink page
is and where its ink lies. No other table is altered, no row is rewritten beyond the
constant default, nothing is granted. `lock_timeout` is 10 s for this transaction.

`downgrade` refuses with `restrict_violation` while a daily read exists, deleting nothing:
a read can be the only record of what was written by hand.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "c7e2a94d1f36"
down_revision: str | None = "5f0c8d2b7a61"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_UPGRADE: Final = """
    ALTER TABLE knowledge.meeting_notebook_reads
      ALTER COLUMN meeting_id DROP NOT NULL,
      ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'meeting',
      ADD COLUMN operating_date DATE,
      ADD COLUMN daily_pages JSONB,
      ADD CONSTRAINT a_notebook_read_source_is_known CHECK (
          source_kind IN ('daily_report', 'meeting')),
      ADD CONSTRAINT a_notebook_read_is_of_one_source CHECK (
          (source_kind = 'meeting') = (meeting_id IS NOT NULL)
          AND (source_kind = 'daily_report') = (operating_date IS NOT NULL)
          AND (source_kind = 'daily_report') = (daily_pages IS NOT NULL)),
      ADD CONSTRAINT a_daily_notebook_read_is_never_appended CHECK (
          source_kind = 'meeting' OR status <> 'appended'),
      ADD CONSTRAINT a_daily_notebook_read_belongs_to_a_delivered_day FOREIGN KEY (
          principal_id, operating_date) REFERENCES knowledge.report_notebook_deliveries (
          principal_id, operating_date) ON DELETE RESTRICT
    """
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      LOCK TABLE knowledge.meeting_notebook_reads IN ACCESS EXCLUSIVE MODE;
      IF EXISTS (SELECT 1 FROM knowledge.meeting_notebook_reads
                 WHERE source_kind <> 'meeting') THEN
        RAISE EXCEPTION 'daily notebook reads exist; refusing to downgrade c7e2a94d1f36'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """
_DOWNGRADE: Final = """
    ALTER TABLE knowledge.meeting_notebook_reads
      DROP CONSTRAINT a_daily_notebook_read_belongs_to_a_delivered_day,
      DROP CONSTRAINT a_daily_notebook_read_is_never_appended,
      DROP CONSTRAINT a_notebook_read_is_of_one_source,
      DROP CONSTRAINT a_notebook_read_source_is_known,
      DROP COLUMN daily_pages,
      DROP COLUMN operating_date,
      DROP COLUMN source_kind,
      ALTER COLUMN meeting_id SET NOT NULL
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_UPGRADE)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(_DOWNGRADE)
