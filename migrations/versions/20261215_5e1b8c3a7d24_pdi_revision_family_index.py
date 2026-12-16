"""Index the current projection by folder and revision-family lead (WP-PDI-16).

Revision ID: 5e1b8c3a7d24
Revises: 9c4e2a7f1b3d
Create Date: 2026-12-15

The one additive revision of WP-PDI-16, on the head `9c4e2a7f1b3d`
(WP-PDI-14). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `9c4e2a7f1b3d`;
2. creates `knowledge.pdi_family_lead(text)`, an `IMMUTABLE` PL/pgSQL function: the
   file name's ASCII letter-or-digit runs (every other character separates
   runs; ASCII letters lower-cased by `translate`, so neither the database's
   locale nor its collation changes a lead), without a leading revision-like
   run (and the label run after a bare revision word: `Rev 3 - Plans.pdf`
   leads `plans pdf`), up to the next revision-like run
   (exactly a revision word, alone or joined to a label -- `rev`, `rev3`,
   `revc`, `revision`, `version4` -- or `r`/`v` and digits), at most three,
   joined by one space; `''` for a name holding U+0130 or U+212A, the two
   characters whose lower case is ASCII. `COST 500` states what a call
   measures (about 13 us, against the default 100 operator costs), so the
   planner seeks the index rather than compute the lead over a whole small
   projection. PL/pgSQL, not SQL: a per-call nicety only (PL/pgSQL caches its
   plan per session; neither language can be inlined into the index
   expression). Measured directly, both cost about 20 us a row (12,000 index
   inserts: 236 ms SQL, 250 ms PL/pgSQL), and the body is the same expression
   with the same results. It is *not* what made a 12,000-row projection rewrite
   slow: that was the admission's `project_document_current` INSERT, whose item
   join a stale row estimate turned into a quadratic nested loop (14-24 s); the
   admission now finds each item and enrichment row by its whole key through a
   LATERAL subquery (`infrastructure/persistence/project_documents.py`,
   `_rebuild_current`; `test_the_projection_rewrite_is_linear_without_statistics`).
3. creates `project_document_current_by_family`, a b-tree expression index on
   `project_document_current (principal_id, project_id, drive_id,
   md5(regexp_replace(tree_path, '/[^/]*$', '')),
   md5(knowledge.pdi_family_lead(item_name)))`. The folder and the lead are
   indexed through `md5` (32 characters) so no path or name the contract admits
   (a tree path up to 8192 characters) can exceed the b-tree's 2704-byte entry
   limit and fail a projection insert (cc3 C2-2); the reader recomputes each
   row's folder and family from its path and name, so a collision only adds
   rows.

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

The function body and the index expressions are frozen here as literals; the
live side names them (`tables.PROJECT_DOCUMENT_FOLDER`,
`tables.PROJECT_DOCUMENT_FAMILY_LEAD`, and the two `_KEY` forms) and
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
    LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE COST 500 AS $lead$
    BEGIN
      RETURN (SELECT CASE WHEN name ~ '[\u0130\u212a]' THEN '' ELSE coalesce((
        SELECT string_agg(run, ' ' ORDER BY position)
        FROM (
          SELECT run, position,
                 bool_or(run ~ '^(rev|revision|revised|version)([0-9]{1,3}|[a-z])?$'
                         OR run ~ '^[rv][0-9]+$')
                   OVER (ORDER BY position) AS stopped,
                 row_number() OVER (ORDER BY position) AS counted
          FROM (
            SELECT array_remove(regexp_split_to_array(
                     translate(name, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ',
                               'abcdefghijklmnopqrstuvwxyz'),
                     '[^a-z0-9]+'), '') AS runs
          ) AS split,
          LATERAL (
            SELECT CASE
              WHEN runs[1] ~ '^(rev|revision|revised|version)([0-9]{1,3}|[a-z])?$'
                   OR runs[1] ~ '^[rv][0-9]+$'
              THEN CASE
                WHEN runs[1] ~ '^(rev|revision|revised|version)$'
                     AND runs[2] ~ '^([0-9]{1,3}|[a-z])$'
                THEN 2 ELSE 1 END
              ELSE 0 END AS skipped
          ) AS opening,
          LATERAL unnest(split.runs[opening.skipped + 1:])
            WITH ORDINALITY AS kept(run, position)
        ) AS lead
        WHERE NOT stopped AND counted <= 3
      ), '') END);
    END
    $lead$
    """
#: Frozen copies of `tables.PROJECT_DOCUMENT_FOLDER_KEY` and `..._FAMILY_LEAD_KEY`.
_FOLDER_KEY: Final = "md5(regexp_replace(tree_path, '/[^/]*$', ''))"
_LEAD_KEY: Final = "md5(knowledge.pdi_family_lead(item_name))"
_INDEX: Final = (
    "CREATE INDEX project_document_current_by_family ON "
    "knowledge.project_document_current "
    f"(principal_id, project_id, drive_id, ({_FOLDER_KEY}), ({_LEAD_KEY}))"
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
