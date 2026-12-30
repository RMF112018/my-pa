"""The ledger of immutable notebook editions (MPI-DDEP D3 R02B).

Revision ID: a3d07c5e91b4
Revises: 9ec464fbffaa
Create Date: 2026-12-27

Provisional: the parent and the identifier await the integrator's allocation. In the
isolated integration it stands above D2's `9ec464fbffaa`.

One new table, `knowledge.meeting_notebook_editions`, empty. Nothing that exists is
altered, granted or filled; `lock_timeout` is 10 s for this transaction, because the
foreign key takes a brief lock on `knowledge.meetings`.

`downgrade` refuses with `restrict_violation` while the table holds a row, deleting
nothing: a row can be the only record that a notebook was sent.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "a3d07c5e91b4"
down_revision: str | None = "9ec464fbffaa"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = """
    CREATE TABLE knowledge.meeting_notebook_editions (
      principal_id TEXT NOT NULL,
      edition_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      phase TEXT NOT NULL,
      state TEXT NOT NULL,
      remote_path TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      row_version INTEGER NOT NULL,
      body JSONB NOT NULL,
      CONSTRAINT meeting_notebook_editions_pkey PRIMARY KEY (principal_id, edition_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (
          meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_notebook_edition_id_is_a_digest CHECK (edition_id ~ '^ned_[0-9a-f]{32}$'),
      CONSTRAINT a_notebook_edition_phase_is_known CHECK (phase IN ('primary', 'update')),
      CONSTRAINT a_notebook_edition_state_is_known CHECK (state IN (
          'planned', 'held', 'obsolete', 'missed', 'sending', 'uncertain', 'confirmed')),
      CONSTRAINT a_notebook_edition_path_is_bounded CHECK (
          length(remote_path) BETWEEN 1 AND 500),
      CONSTRAINT a_notebook_edition_row_version_is_positive CHECK (row_version >= 1),
      CONSTRAINT a_notebook_edition_body_is_its_own CHECK (
          coalesce(body ->> 'edition_id' = edition_id AND body ->> 'state' = state, false)),
      CONSTRAINT one_notebook_edition_per_path UNIQUE (principal_id, remote_path),
      CONSTRAINT a_notebook_edition_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """
_INDEXES: Final = (
    "CREATE UNIQUE INDEX one_primary_notebook_edition_per_meeting "
    "ON knowledge.meeting_notebook_editions (principal_id, meeting_id) WHERE phase = 'primary'",
    "CREATE INDEX meeting_notebook_editions_by_meeting "
    "ON knowledge.meeting_notebook_editions (principal_id, meeting_id, created_at)",
)
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      LOCK TABLE knowledge.meeting_notebook_editions IN ACCESS EXCLUSIVE MODE;
      IF EXISTS (SELECT 1 FROM knowledge.meeting_notebook_editions) THEN
        RAISE EXCEPTION 'notebook editions exist; refusing to downgrade a3d07c5e91b4'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_TABLE)
    for index in _INDEXES:
        op.execute(index)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute("DROP TABLE knowledge.meeting_notebook_editions")
