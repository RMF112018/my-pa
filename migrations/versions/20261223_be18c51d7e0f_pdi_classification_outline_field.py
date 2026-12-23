"""Admit the document outline as a classification value field (WP-NIX-7a).

Revision ID: be18c51d7e0f
Revises: ec898bdc44f6
Create Date: 2026-12-23

The one revision of WP-NIX-7a, on `ec898bdc44f6` (WP-NIX-5). Owner direction
(2026-12-23): the register stores, from each file's own contents, enough to
tell what the file is without opening it. The native classifier
(`pdi-classify-v3`) now captures each document's outline -- e-mail subject and
header lines, the page or slide extent, named parts and members, heading lines
-- as classification values of field `outline`. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the revision with `55P03` and
   leaves the database at `ec898bdc44f6`; then takes `ACCESS EXCLUSIVE` on
   `project_document_classification_values`;
2. restates `a_pdi_classification_field_is_known` with the frozen field set
   plus `outline`. The values already stored all satisfy it.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No other table, no column, no `GRANT`, no `REVOKE`, no backfill.

`downgrade` refuses with `restrict_violation`, deleting nothing, while any
`outline` value exists (the `61fafdfd2986` precedent). Otherwise it restores the
previous CHECK.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "be18c51d7e0f"
down_revision: str | None = "ec898bdc44f6"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_TABLE: Final = "knowledge.project_document_classification_values"
_CONSTRAINT: Final = "a_pdi_classification_field_is_known"
_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK: Final = f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE"

_FIELDS_BEFORE: Final = (
    "('csi_division', 'doc_type', 'identifier', 'keyword', 'observation', 'role', "
    "'summary', 'vendor')"
)
_FIELDS_AFTER: Final = (
    "('csi_division', 'doc_type', 'identifier', 'keyword', 'observation', 'outline', "
    "'role', 'summary', 'vendor')"
)

_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_classification_values
                 WHERE field = 'outline') THEN
        RAISE EXCEPTION
          'outline classification values exist; refusing to downgrade be18c51d7e0f'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(fields: str) -> None:
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} CHECK (field IN {fields})")


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK)
    _restate(_FIELDS_AFTER)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK)
    op.execute(_REFUSE_DOWNGRADE)
    _restate(_FIELDS_BEFORE)
