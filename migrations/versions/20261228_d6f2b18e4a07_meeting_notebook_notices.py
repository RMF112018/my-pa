"""Held notebook refreshes of the older ledger, and the outbox of their notices (MPI-DDEP 07).

Revision ID: d6f2b18e4a07
Revises: a3d07c5e91b4
Create Date: 2026-12-28

Provisional: the parent and the identifier await the integrator's allocation.

Why the schema has to change. A notice has to survive a crash between storing a hold and
telling it, so the intent to tell needs a row of its own with a state, written in the hold's
transaction. The edition ledger keeps its holds in its own rows. The older ledger,
`meeting_notebook_deliveries`, is shipped and has fixed columns, one row for each prep version,
and its writer replaces the whole row: a hold cannot be kept there without changing that writer.

* `knowledge.meeting_notebook_holds`: one row for each Meeting whose notebook the older step
  delivered and whose newer prep is held.
* `knowledge.meeting_notebook_notices`: the outbox, for both ledgers.

Both are new and empty. Nothing that exists is altered, granted or filled; `lock_timeout` is
10 s for this transaction, because the foreign keys take a brief lock on `knowledge.meetings`.

`downgrade` refuses with `restrict_violation` while either table holds a row, deleting nothing:
a row can be the only record that somebody was told, or still has to be.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "d6f2b18e4a07"
down_revision: str | None = "a3d07c5e91b4"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_HOLDS: Final = """
    CREATE TABLE knowledge.meeting_notebook_holds (
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      row_version INTEGER NOT NULL,
      body JSONB NOT NULL,
      CONSTRAINT meeting_notebook_holds_pkey PRIMARY KEY (principal_id, meeting_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (
          meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_notebook_hold_row_version_is_positive CHECK (row_version >= 1),
      CONSTRAINT a_notebook_hold_body_is_its_own CHECK (coalesce(
          body ->> 'meeting_id' = meeting_id
          AND jsonb_typeof(body -> 'held_refreshes') = 'array', false)),
      CONSTRAINT a_notebook_hold_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """
_NOTICES: Final = """
    CREATE TABLE knowledge.meeting_notebook_notices (
      principal_id TEXT NOT NULL,
      notice_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      ledger TEXT NOT NULL,
      state TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      row_version INTEGER NOT NULL,
      body JSONB NOT NULL,
      CONSTRAINT meeting_notebook_notices_pkey PRIMARY KEY (principal_id, notice_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (
          meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_notebook_notice_id_is_a_digest CHECK (notice_id ~ '^ntc_[0-9a-f]{32}$'),
      CONSTRAINT a_notebook_notice_ledger_is_known CHECK (ledger IN ('editions', 'older')),
      CONSTRAINT a_notebook_notice_state_is_known CHECK (state IN (
          'pending', 'sending', 'uncertain', 'sent', 'withdrawn')),
      CONSTRAINT a_notebook_notice_that_is_being_told_has_a_lease CHECK (
          state <> 'sending' OR next_attempt_at IS NOT NULL),
      CONSTRAINT a_notebook_notice_row_version_is_positive CHECK (row_version >= 1),
      CONSTRAINT a_notebook_notice_body_is_its_own CHECK (coalesce(
          body ->> 'notice_id' = notice_id AND body ->> 'state' = state
          AND (state = 'sent') = (body ->> 'sent_at' IS NOT NULL), false)),
      CONSTRAINT a_notebook_notice_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """
_INDEXES: Final = (
    "CREATE INDEX meeting_notebook_notices_by_meeting "
    "ON knowledge.meeting_notebook_notices (principal_id, meeting_id, created_at)",
    "CREATE INDEX meeting_notebook_notices_to_tell "
    "ON knowledge.meeting_notebook_notices (principal_id, created_at) "
    "WHERE state IN ('pending', 'sending', 'uncertain')",
)
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      LOCK TABLE knowledge.meeting_notebook_notices, knowledge.meeting_notebook_holds
        IN ACCESS EXCLUSIVE MODE;
      IF EXISTS (SELECT 1 FROM knowledge.meeting_notebook_notices)
         OR EXISTS (SELECT 1 FROM knowledge.meeting_notebook_holds) THEN
        RAISE EXCEPTION 'held notebooks or their notices exist; refusing to downgrade d6f2b18e4a07'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_HOLDS)
    op.execute(_NOTICES)
    for index in _INDEXES:
        op.execute(index)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute("DROP TABLE knowledge.meeting_notebook_notices")
    op.execute("DROP TABLE knowledge.meeting_notebook_holds")
