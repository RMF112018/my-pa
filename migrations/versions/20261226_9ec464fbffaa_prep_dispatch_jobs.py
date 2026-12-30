"""The prep job ledger of the deadline-driven dispatcher (MPI-DDEP D2).

Revision ID: 9ec464fbffaa
Revises: c7e2a94d1f36
Create Date: 2026-12-26

The parent is the daily notebook reads (SCI-EB), the order that the integrator set on
2026-12-28: first the reader, then the prep service.

One new table, `knowledge.prep_dispatch_jobs`, empty, and one partial index over its open
rows. Nothing that exists is altered, granted or filled; `lock_timeout` is 10 s for this
transaction, because the foreign key takes a brief lock on `knowledge.meetings`.

`provenance` keeps the forecasts of the report apart from a dispatcher's jobs. It is part
of the key, and a report's row can hold no state that means somebody is, or was, at work.

`downgrade` refuses with `restrict_violation` while the table holds a row, deleting
nothing: a row can be the only record that a prep write was sent. An operator who knows
that the rows are only a report's clears them first.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "9ec464fbffaa"
down_revision: str | None = "c7e2a94d1f36"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = """
    CREATE TABLE knowledge.prep_dispatch_jobs (
      principal_id TEXT NOT NULL,
      provenance TEXT NOT NULL,
      job_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      phase TEXT NOT NULL,
      schedule_revision INTEGER NOT NULL,
      native_deadline TIMESTAMP WITH TIME ZONE NOT NULL,
      is_open BOOLEAN NOT NULL,
      row_version INTEGER NOT NULL,
      body JSONB NOT NULL,
      CONSTRAINT prep_dispatch_jobs_pkey PRIMARY KEY (
          principal_id, provenance, job_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (
          meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_job_id_is_a_digest CHECK (job_id ~ '^pdj_[0-9a-f]{32}$'),
      CONSTRAINT a_prep_job_has_a_provenance CHECK (
          provenance IN ('report_only', 'dispatch')),
      CONSTRAINT a_reported_prep_job_is_never_worked_on CHECK (
          provenance = 'dispatch' OR coalesce(
              body ->> 'state' IN ('planned', 'held', 'missed', 'superseded', 'cancelled'), false)),
      CONSTRAINT a_prep_job_phase_is_known CHECK (phase IN ('initial', 'refresh')),
      CONSTRAINT a_prep_job_revision_is_positive CHECK (schedule_revision >= 1),
      CONSTRAINT a_prep_job_row_version_is_positive CHECK (row_version >= 1),
      CONSTRAINT a_prep_job_body_is_its_own CHECK (
          coalesce(body ->> 'job_id' = job_id, false)),
      CONSTRAINT one_prep_job_per_phase_of_a_schedule UNIQUE (
          principal_id, provenance, meeting_id, schedule_revision, phase),
      CONSTRAINT a_prep_job_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """
_INDEX: Final = (
    "CREATE INDEX prep_dispatch_jobs_open ON knowledge.prep_dispatch_jobs "
    "(principal_id, provenance, native_deadline, job_id) WHERE is_open"
)
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      LOCK TABLE knowledge.prep_dispatch_jobs IN ACCESS EXCLUSIVE MODE;
      IF EXISTS (SELECT 1 FROM knowledge.prep_dispatch_jobs) THEN
        RAISE EXCEPTION 'prep jobs exist; refusing to downgrade 9ec464fbffaa'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_TABLE)
    op.execute(_INDEX)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute("DROP TABLE knowledge.prep_dispatch_jobs")
