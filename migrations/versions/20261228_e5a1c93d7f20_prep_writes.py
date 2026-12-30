"""The transactional prep write of the dispatcher: its orders, receipts and lock (MPI-DDEP 07).

Revision ID: e5a1c93d7f20
Revises: d6f2b18e4a07
Create Date: 2026-12-28

Provisional: the parent and the identifier await the integrator's allocation.

* `knowledge.prep_write_orders`: what one attempt of one job may write, laid before the write.
  A row is never changed.
* `knowledge.prep_write_receipts`: stored in the transaction of the prep version itself. It
  names the head and the register version that were expected, and those that were committed.
* `knowledge.prep_commit_locks`: the one commit lock of a principal. It has no expiry.

All are new and empty. Nothing that exists is altered, granted or filled, and no trigger is
made; `lock_timeout` is 10 s, because the foreign keys take a brief lock on their parents.

`downgrade` refuses with `restrict_violation` while a table holds a row, deleting nothing.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "e5a1c93d7f20"
down_revision: str | None = "d6f2b18e4a07"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_ORDERS: Final = """
    CREATE TABLE knowledge.prep_write_orders (
      principal_id TEXT NOT NULL,
      job_id TEXT NOT NULL,
      attempt INTEGER NOT NULL,
      meeting_id TEXT NOT NULL,
      body_sha256 TEXT NOT NULL,
      register_id TEXT NOT NULL,
      register_version TEXT NOT NULL,
      laid_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      body JSONB NOT NULL,
      CONSTRAINT prep_write_orders_pkey PRIMARY KEY (principal_id, job_id, attempt),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (
          meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_order_job_id_is_a_digest CHECK (job_id ~ '^pdj_[0-9a-f]{32}$'),
      CONSTRAINT a_prep_order_attempt_is_positive CHECK (attempt >= 1),
      CONSTRAINT a_prep_order_body_digest_is_a_digest CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_prep_order_names_a_register_version CHECK (
          register_version ~ '^sha256:[0-9a-f]{64}$'),
      CONSTRAINT a_prep_order_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """
_RECEIPTS: Final = """
    CREATE TABLE knowledge.prep_write_receipts (
      principal_id TEXT NOT NULL,
      job_id TEXT NOT NULL,
      attempt INTEGER NOT NULL,
      meeting_id TEXT NOT NULL,
      expected_head INTEGER NOT NULL,
      committed_version INTEGER NOT NULL,
      prep_version_id TEXT NOT NULL,
      prep_run_id TEXT NOT NULL,
      body_sha256 TEXT NOT NULL,
      stored_sha256 TEXT NOT NULL,
      register_id TEXT NOT NULL,
      expected_register_version TEXT NOT NULL,
      committed_register_version TEXT NOT NULL,
      committed_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_write_receipts_pkey PRIMARY KEY (principal_id, job_id, attempt),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (
          meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_receipt_follows_its_head CHECK (
          expected_head >= 0 AND committed_version = expected_head + 1),
      CONSTRAINT a_prep_receipt_has_the_register_that_was_expected CHECK (
          committed_register_version = expected_register_version),
      CONSTRAINT one_prep_receipt_per_version UNIQUE (principal_id, meeting_id, committed_version),
      CONSTRAINT a_prep_receipt_has_its_order FOREIGN KEY (principal_id, job_id, attempt)
          REFERENCES knowledge.prep_write_orders (principal_id, job_id, attempt)
          ON DELETE RESTRICT,
      CONSTRAINT a_prep_receipt_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """
_LOCKS: Final = """
    CREATE TABLE knowledge.prep_commit_locks (
      principal_id TEXT NOT NULL,
      holder TEXT NOT NULL,
      taken_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      CONSTRAINT prep_commit_locks_pkey PRIMARY KEY (principal_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_prep_commit_lock_has_a_holder CHECK (length(holder) BETWEEN 1 AND 200)
    )
    """
_TABLES: Final = ("prep_write_receipts", "prep_write_orders", "prep_commit_locks")
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      LOCK TABLE knowledge.prep_write_receipts, knowledge.prep_write_orders,
        knowledge.prep_commit_locks IN ACCESS EXCLUSIVE MODE;
      IF EXISTS (SELECT 1 FROM knowledge.prep_write_receipts)
        OR EXISTS (SELECT 1 FROM knowledge.prep_write_orders)
        OR EXISTS (SELECT 1 FROM knowledge.prep_commit_locks) THEN
        RAISE EXCEPTION 'prep writes exist; refusing to downgrade e5a1c93d7f20'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for statement in (_ORDERS, _RECEIPTS, _LOCKS):
        op.execute(statement)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE knowledge.{table}")
