"""Store the lexical passage vector, GIN indexed; index the projection by version (WP-PDI-13).

Revision ID: 3f8a6d2c9e17
Revises: e2a7c4f9b1d6
Create Date: 2026-12-14

The one additive revision of WP-PDI-13, on the head `e2a7c4f9b1d6` (WP-PDI-6).
In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `e2a7c4f9b1d6`;
2. adds `project_document_content_passages.search_vector`, a stored generated
   `tsvector` of exactly the expression the WP-PDI-3 GIN expression index
   (`project_document_content_passages_search`) covers:
   `to_tsvector('simple', translate(text, './_-', '    '))`. PostgreSQL
   computes it from `text` on every insert and update, so no writer sets it
   and every existing row is filled by the table rewrite this statement does
   (`ACCESS EXCLUSIVE` while it runs);
3. creates `project_document_content_passages_search_vector`, a GIN index on
   that column;
4. creates `project_document_content_current_by_version`, a b-tree index on
   `project_document_content_current (principal_id, project_id, version_key)`.

Why (E4, lexical `content_search` tail latency): the search filtered and ranked
with the expression itself, so every candidate passage was parsed again per
query (once to filter when the planner drove the guard joins first instead of
using the expression index, and once more to rank every match). With the stored
vector the search finds its matches through the step 3 index first and ranks
the stored vectors (`infrastructure.persistence.project_document_reads`). The
guarded current-passage select then reaches the CONTENT projection by
`version_key`, which its primary key (`drive_id, item_id, version_key` after
the partition) cannot seek: each match scanned the project's whole key range,
so a broad query cost matches x projection rows. Step 4 makes that one seek.

The WP-PDI-3 expression index is left in place (this revision only adds); the
search no longer uses it and a later revision may drop it. No CHECK, no
`GRANT`, no `REVOKE`, no backfill beyond the generated column itself.

`downgrade` drops the two indexes and the column: all are derived, so nothing is
lost.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "3f8a6d2c9e17"
down_revision: str | None = "e2a7c4f9b1d6"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_ADD_COLUMN: Final = (
    "ALTER TABLE knowledge.project_document_content_passages "
    "ADD COLUMN search_vector tsvector GENERATED ALWAYS AS "
    "(to_tsvector('simple'::regconfig, translate(text, './_-', '    '))) STORED"
)
_PASSAGE_INDEX: Final = (
    "CREATE INDEX project_document_content_passages_search_vector ON "
    "knowledge.project_document_content_passages USING gin (search_vector)"
)
_CURRENT_INDEX: Final = (
    "CREATE INDEX project_document_content_current_by_version ON "
    "knowledge.project_document_content_current (principal_id, project_id, version_key)"
)
_DROP_CURRENT_INDEX: Final = "DROP INDEX knowledge.project_document_content_current_by_version"
_DROP_PASSAGE_INDEX: Final = "DROP INDEX knowledge.project_document_content_passages_search_vector"
_DROP_COLUMN: Final = (
    "ALTER TABLE knowledge.project_document_content_passages DROP COLUMN search_vector"
)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_ADD_COLUMN)
    op.execute(_PASSAGE_INDEX)
    op.execute(_CURRENT_INDEX)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_DROP_CURRENT_INDEX)
    op.execute(_DROP_PASSAGE_INDEX)
    op.execute(_DROP_COLUMN)
