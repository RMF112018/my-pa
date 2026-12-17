"""Project Document Intelligence: consecutive lease expiries of an extraction job (WP-PDI-20d).

Revision ID: 20899a0c4773
Revises: a4c7e2b9d150
Create Date: 2026-12-17

The one additive revision of WP-PDI-20d (corrective 3), on the head
`a4c7e2b9d150` (WP-PDI-20). A lease that runs out (a restart, a deploy, the
pass process killed) is never a counted failure, so a document that itself
kills the pass process needs its own count: this revision adds
`knowledge.project_document_extraction_jobs.lease_expiries`, the job's lease
expiries in a row. The store sets it when it recovers an expired lease, bases
that deferral's backoff on it (capped at 24 h) and resets it to 0 only when
an attempt finishes (a checkpoint saved mid-attempt does not: a document that
reads a page and then kills the pass is still counted); from 2 the job is scheduled after every
other due job of its pass. It is never a failure: the job stays `deferred`
and keeps its checkpoints. In order this revision:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `a4c7e2b9d150`;
2. adds the column `INTEGER NOT NULL DEFAULT 0` (a constant default: no table
   rewrite on PostgreSQL 11+; every existing job starts at 0) and its CHECK
   `a_pdi_extraction_job_lease_expiries_are_counted` (`BETWEEN 0 AND 1000000`).

No other column, no index, no `GRANT`, no `REVOKE`, no backfill. It imports
nothing from the live domain.

`downgrade` locks the table and refuses with `restrict_violation`, changing
nothing, while any job holds a non-zero count; otherwise it drops the CHECK
and the column.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "20899a0c4773"
down_revision: str | None = "a4c7e2b9d150"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = "knowledge.project_document_extraction_jobs"
_COLUMN: Final = "lease_expiries"
_CHECK: Final = "a_pdi_extraction_job_lease_expiries_are_counted"

#: `downgrade` refuses while any job counts a lease expiry.
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM {_TABLE} WHERE {_COLUMN} <> 0) THEN
        RAISE EXCEPTION
          'extraction jobs count lease expiries; refusing to downgrade 20899a0c4773'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """  # noqa: S608 - module constants only


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} INTEGER NOT NULL DEFAULT 0")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CHECK} CHECK ({_COLUMN} BETWEEN 0 AND 1000000)"
    )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CHECK}")
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN {_COLUMN}")
