"""Project Document Intelligence: checkpoints of documents read in unit windows (WP-PDI-20e).

Revision ID: 7e3c5a91d2f4
Revises: 20899a0c4773
Create Date: 2026-12-17

The one revision of WP-PDI-20e (maximal capture), on `20899a0c4773`
(WP-PDI-20d corrective 3). A per-document cap no longer cuts content: it
paces it across passes. The paged extractors (`pdf`, `image`) were already
checkpointed by page; the documents of units (`docx`, `xlsx`, `pptx`, `text`,
`eml`) are now read in unit windows and checkpointed in the same table, their
unit ordinals as the range (`first_page`, `last_page`). The table's CHECK
`a_pdi_extraction_checkpoint_is_paged` admitted only `image` and `pdf`; this
revision widens it to every extractor that stages text. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `20899a0c4773`;
2. drops the CHECK and adds it again, under the same name, over
   `docx`, `eml`, `image`, `pdf`, `pptx`, `text` and `xlsx`, as `NOT VALID`
   (the `ALTER` takes an `ACCESS EXCLUSIVE` lock on the table, held to the
   end of this revision's transaction);
3. validates it (`VALIDATE CONSTRAINT`, a scan of the table). On its own that
   statement takes only a `SHARE UPDATE EXCLUSIVE` lock, but here it runs in
   the same transaction as step 2, so the `ACCESS EXCLUSIVE` lock is still
   held: reads and writes of the checkpoints table wait for the scan and the
   commit. `NOT VALID` then `VALIDATE` keeps the steps separate; it does not
   make the revision non-blocking. The table is small (one row per settled
   window of a document still being extracted), so the scan is short.

No column, no index, no data change, no `GRANT`, no `REVOKE`. It imports
nothing from the live domain.

`downgrade` never discards read progress: it locks the table and refuses with
`restrict_violation`, changing nothing, while any checkpoint belongs to an
extractor outside `image` and `pdf`; otherwise it restores the original CHECK.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "7e3c5a91d2f4"
down_revision: str | None = "20899a0c4773"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = "knowledge.project_document_extraction_checkpoints"
_CHECK: Final = "a_pdi_extraction_checkpoint_is_paged"
_PAGED: Final = "'image', 'pdf'"
_ALL: Final = "'docx', 'eml', 'image', 'pdf', 'pptx', 'text', 'xlsx'"

#: `downgrade` refuses while any checkpoint is of a document of units.
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM {_TABLE} WHERE extractor_id NOT IN ({_PAGED})) THEN
        RAISE EXCEPTION
          'extraction checkpoints hold unit windows; refusing to downgrade 7e3c5a91d2f4'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """  # noqa: S608 - module constants only


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CHECK}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CHECK} CHECK (extractor_id IN ({_ALL})) NOT VALID"
    )
    op.execute(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_CHECK}")


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CHECK}")
    op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CHECK} CHECK (extractor_id IN ({_PAGED}))")
