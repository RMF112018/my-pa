"""Index the current projection by folder and revision-family lead (WP-PDI-16).

Revision ID: 5e1b8c3a7d24
Revises: 9c4e2a7f1b3d
Create Date: 2026-12-15

The one additive revision of WP-PDI-16, on the head `9c4e2a7f1b3d`
(WP-PDI-14). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `9c4e2a7f1b3d`;
2. creates `knowledge.pdi_family_lead(text)`, an `IMMUTABLE` SQL function: the
   file name's lower-cased ASCII letter-or-digit runs, up to the first
   revision-like run (one starting `rev` or `version`, or `r`/`v` and digits),
   at most three, joined by one space; `''` for a name holding any non-ASCII
   character. `COST 500` states what a call measures (about 13 us, against
   the default 100 operator costs), so the planner seeks the index rather than
   compute the lead over a whole small projection;
3. creates `project_document_current_by_family`, a b-tree expression index on
   `project_document_current (principal_id, project_id, drive_id,
   regexp_replace(tree_path, '/[^/]*$', ''), knowledge.pdi_family_lead(item_name))`.

Why (corrective cycle 2, RR-1): a `content_search` whose pool holds a name with
a revision token reads the visible members of that document's revision family
(`domain.project_documents.revisions`). The read filtered the project's current
rows by the parent-path expression, which no index served, so it evaluated the
expression over every current row of the project and returned every file of
each folder: its cost grew with the project, not with the pool. With this index
the read seeks (drive, folder, lead) for the few leads a wanted family's
members can carry (`revisions.family_leads`) and reads those rows only
(`infrastructure.persistence.project_document_reads.folder_siblings`). The
lead is a superset key; the exact family is still decided in Python.

The function body and the expressions are frozen here as literals; the live
side names them (`tables.PROJECT_DOCUMENT_FOLDER`,
`tables.PROJECT_DOCUMENT_FAMILY_LEAD`) and
`tests/database/test_pdi_revision_family_index_migration.py` holds the two
equal and the SQL lead equal to `revisions.name_lead` on synthetic names.

Online safety: `CREATE INDEX` takes a `SHARE` lock, which blocks writes to the
projection (a head flip) but not reads, for as long as the build runs. The
projection holds one row per live file of the active INDEX (about 12.5k rows in
production); a build over 12k synthetic rows takes well under one second (the
handoff records the measurement). `CONCURRENTLY` is not used because it cannot
run inside the revision's transaction. No table, column or CHECK is changed; no
`GRANT`, no `REVOKE`, no backfill.

`downgrade` drops the index and the function: both are derived, so nothing is
lost.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "5e1b8c3a7d24"
down_revision: str | None = "9c4e2a7f1b3d"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_FUNCTION: Final = r"""
    CREATE FUNCTION knowledge.pdi_family_lead(name text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE COST 500 AS $lead$
      SELECT CASE WHEN name ~ '[^\x01-\x7f]' THEN '' ELSE coalesce((
        SELECT string_agg(run, ' ' ORDER BY position)
        FROM (
          SELECT run, position,
                 bool_or(run ~ '^(rev|version)' OR run ~ '^[rv][0-9]+$')
                   OVER (ORDER BY position) AS stopped,
                 row_number() OVER (ORDER BY position) AS counted
          FROM unnest(regexp_split_to_array(lower(name), '[^a-z0-9]+'))
               WITH ORDINALITY AS runs(run, position)
          WHERE run <> ''
        ) AS lead
        WHERE NOT stopped AND counted <= 3
      ), '') END
    $lead$
    """
#: Frozen copies of `tables.PROJECT_DOCUMENT_FOLDER` and `..._FAMILY_LEAD`.
_FOLDER: Final = "regexp_replace(tree_path, '/[^/]*$', '')"
_LEAD: Final = "knowledge.pdi_family_lead(item_name)"
_INDEX: Final = (
    "CREATE INDEX project_document_current_by_family ON "
    "knowledge.project_document_current "
    f"(principal_id, project_id, drive_id, ({_FOLDER}), ({_LEAD}))"
)
_DROP_INDEX: Final = "DROP INDEX knowledge.project_document_current_by_family"
_DROP_FUNCTION: Final = "DROP FUNCTION knowledge.pdi_family_lead(text)"


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_FUNCTION)
    op.execute(_INDEX)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_DROP_INDEX)
    op.execute(_DROP_FUNCTION)
