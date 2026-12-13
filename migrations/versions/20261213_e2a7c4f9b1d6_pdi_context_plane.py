"""Project Document Intelligence: the `project_document` context plane (WP-PDI-6).

Revision ID: e2a7c4f9b1d6
Revises: b7e3c1a9d4f2
Create Date: 2026-12-13

The one additive revision of WP-PDI-6 (PDI-PLAT-15, PDI-PLAT-16), on the sole
head `b7e3c1a9d4f2` (WP-PDI-5 relations). `context.prepare` persists one row of
`context_run_items` per disclosed item (ids and the excerpt digest, never the
text); a project document item needs its plane, its authority class and the
exact document version it cited. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `b7e3c1a9d4f2`;
2. restates `context_run_item_plane_is_known` with `project_document` added
   (7 planes) and `context_run_item_authority_is_known` with
   `project_document_capture` added (7 classes), each dropped, added back
   `NOT VALID` and validated in the same statement sequence;
3. adds `context_run_items.project_document_ref` (nullable text: the cited
   version's ids as canonical JSON -- project, drive, item, source eTag, version
   key, locator, ordinal, evidence kind -- never text), bounded to 2048
   characters, and `context_run_item_project_document_identity`: the plane, the
   authority class and a ref travel together, and such an item names no other
   plane's identity. The table is append-only by trigger, which `ADD COLUMN ...
   NULL` does not fire; every existing row satisfies the CHECK (false = false).

**Locks and scans.** Splitting `NOT VALID` from `VALIDATE` gives no lock
benefit here: Alembic runs the revision in one transaction, and the first
`ALTER TABLE` takes `ACCESS EXCLUSIVE` on `context_run_items`, held to commit.
The two `VALIDATE`s and the identity CHECK's `ADD CONSTRAINT` (validated on
add) are three full scans under that lock (the `ADD COLUMN ... NULL` is
metadata only). That is acceptable for this table: it holds one row per item a
`context.prepare` run disclosed, a small, single-Principal volume whose scans
take milliseconds to seconds, and `lock_timeout` bounds the wait to take the
lock; nothing else blocks behind it for longer than those scans. The split is
kept only because it is the house pattern for restated CHECKs.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability, purpose or grant changes; no backfill.

`downgrade` locks `context_run_items` and refuses with `restrict_violation`,
deleting nothing, while any item of the plane, the class or with a ref exists
(PDI context state). Otherwise it drops the column and CHECK and restores the
previous plane and authority CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "e2a7c4f9b1d6"
down_revision: str | None = "b7e3c1a9d4f2"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"
_TABLE: Final = "context_run_items"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_PLANE_CHECK: Final = "context_run_item_plane_is_known"
_AUTHORITY_CHECK: Final = "context_run_item_authority_is_known"
_PLANES_BEFORE: Final = (
    "plane IN ('capture', 'continuity', 'knowledge', 'knowledge_assertion', "
    "'managed_document', 'relationship')"
)
_PLANES_AT: Final = (
    "plane IN ('capture', 'continuity', 'knowledge', 'knowledge_assertion', "
    "'managed_document', 'project_document', 'relationship')"
)
_AUTHORITIES_BEFORE: Final = (
    "authority_class IN ('enrolled_source', 'managed_document', 'product_owned_capture', "
    "'product_owned_continuity', 'product_owned_knowledge_assertion', "
    "'product_owned_relationship')"
)
_AUTHORITIES_AT: Final = (
    "authority_class IN ('enrolled_source', 'managed_document', 'product_owned_capture', "
    "'product_owned_continuity', 'product_owned_knowledge_assertion', "
    "'product_owned_relationship', 'project_document_capture')"
)

_ADD_REF: Final = """
    ALTER TABLE knowledge.context_run_items
      ADD COLUMN project_document_ref text NULL,
      ADD CONSTRAINT context_run_item_project_document_ref_is_bounded CHECK
          (project_document_ref IS NULL OR length(project_document_ref) BETWEEN 1 AND 2048),
      ADD CONSTRAINT context_run_item_project_document_identity CHECK
          (((plane = 'project_document') = (authority_class = 'project_document_capture'))
          AND ((authority_class = 'project_document_capture') = (project_document_ref IS NOT
          NULL)) AND (authority_class <> 'project_document_capture' OR (source_id IS NULL AND
          source_object_id IS NULL AND source_version_id IS NULL AND knowledge_id IS NULL AND
          capture_id IS NULL AND capture_version_id IS NULL AND product_id IS NULL AND
          managed_document_id IS NULL AND managed_document_version_id IS NULL AND
          knowledge_assertion_id IS NULL)))
    """
_DROP_REF: Final = """
    ALTER TABLE knowledge.context_run_items
      DROP CONSTRAINT context_run_item_project_document_identity,
      DROP CONSTRAINT context_run_item_project_document_ref_is_bounded,
      DROP COLUMN project_document_ref
    """

#: `downgrade` refuses, deleting nothing, while any PDI context item exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM knowledge.context_run_items
        WHERE plane = 'project_document'
           OR authority_class = 'project_document_capture'
           OR project_document_ref IS NOT NULL
      )
      THEN
        RAISE EXCEPTION 'PDI context state exists; refusing to downgrade e2a7c4f9b1d6'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(name: str, expression: str) -> None:
    op.execute(f"ALTER TABLE {SCHEMA}.{_TABLE} DROP CONSTRAINT {name}")
    op.execute(
        f"ALTER TABLE {SCHEMA}.{_TABLE} ADD CONSTRAINT {name} CHECK ({expression}) NOT VALID"
    )
    op.execute(f"ALTER TABLE {SCHEMA}.{_TABLE} VALIDATE CONSTRAINT {name}")


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    _restate(_PLANE_CHECK, _PLANES_AT)
    _restate(_AUTHORITY_CHECK, _AUTHORITIES_AT)
    op.execute(_ADD_REF)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {SCHEMA}.{_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(_DROP_REF)
    _restate(_AUTHORITY_CHECK, _AUTHORITIES_BEFORE)
    _restate(_PLANE_CHECK, _PLANES_BEFORE)
