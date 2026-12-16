"""Project Document Intelligence: abandoned CONTENT writer generations (WP-PDI-19).

Revision ID: e3a91c6f2b47
Revises: b7d41e9c2a58
Create Date: 2026-12-16

The one revision of WP-PDI-19, on the head `b7d41e9c2a58` (WP-PDI-18). The
native CONTENT writer keeps its own chain linear with two partial unique
indexes on `knowledge.project_document_content_writer_generations` (revision
`9c2e7a4d1b58`): one successor per predecessor, one first generation per
project. When admission refuses a committed generation with a terminal
contract failure, the writer abandons it: the record stays as `refused` (with
its failure code, for audit; it is never admitted and never forgotten) and the
next generation is written over the same predecessor, the last admitted head.
Both would name one predecessor, so a `refused` record must not count toward
linearity. In order this revision:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `b7d41e9c2a58`;
2. drops the two indexes and recreates them, same names and columns, with
   `state <> 'refused'` added to each predicate.

The writer's own table holds one row per generation (tens in production); the
rebuild holds its `ACCESS EXCLUSIVE` lock for well under a second. No column, no
constraint, no `GRANT`, no `REVOKE`, no backfill; existing rows are unchanged.

`downgrade` refuses with `restrict_violation`, changing nothing, while any
`refused` record exists (the narrower indexes could not be rebuilt over them);
otherwise it restores the indexes of `9c2e7a4d1b58`.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "e3a91c6f2b47"
down_revision: str | None = "b7d41e9c2a58"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"
TABLE: Final = "project_document_content_writer_generations"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_SUCCESSOR: Final = "project_document_content_writer_generations_successor"
_FIRST: Final = "project_document_content_writer_generations_first"


def _indexes(extra: str) -> tuple[str, str]:
    return (
        f"""CREATE UNIQUE INDEX {_SUCCESSOR} ON {SCHEMA}.{TABLE} (principal_id, project_id,
          predecessor_publication_id) WHERE predecessor_publication_id IS NOT NULL{extra}""",
        f"""CREATE UNIQUE INDEX {_FIRST} ON {SCHEMA}.{TABLE} (principal_id, project_id)
          WHERE predecessor_publication_id IS NULL{extra}""",
    )


#: `downgrade` refuses while any abandoned generation is recorded.
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM {SCHEMA}.{TABLE} WHERE state = 'refused') THEN
        RAISE EXCEPTION
          'refused content writer generations exist; refusing to downgrade e3a91c6f2b47'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """  # noqa: S608 - module constants only


def _replace(extra: str) -> None:
    op.execute(f"LOCK TABLE {SCHEMA}.{TABLE} IN ACCESS EXCLUSIVE MODE")
    for name in (_SUCCESSOR, _FIRST):
        op.execute(f"DROP INDEX {SCHEMA}.{name}")
    for statement in _indexes(extra):
        op.execute(statement)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    _replace(" AND state <> 'refused'")


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {SCHEMA}.{TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    _replace("")
