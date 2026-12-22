"""Project Document Intelligence: the extended formats' extractor ids (WP-PDI-25).

Revision ID: a5423d559790
Revises: 36fbb2ff93b7
Create Date: 2026-12-21

The one revision of WP-PDI-25, on `36fbb2ff93b7` (WP-PDI-22). Seven CHECKs name
the extractors a row may be of; all were written before the extended formats:

* `a_pdi_extraction_{job,attempt,passage}_extractor_is_known`,
* `a_pdi_classification_{job,attempt,value}_extractor_is_known`: every
  extractor, `none` included;
* `a_pdi_extraction_checkpoint_is_paged`: every extractor that stages text
  (never `none`).

Without this revision the first pass with the extended formats switched on
fails to enqueue its newly routed files and stops, every other format with it.
In order the revision:

1. sets `lock_timeout` to 10 s for its transaction only (`SET LOCAL`), so a lock
   that cannot be taken aborts it whole with `55P03`, leaving `36fbb2ff93b7`;
2. for each table, drops its CHECK and adds it again under the same name over
   the wider list, as `NOT VALID`, then validates it (`VALIDATE CONSTRAINT`, one
   scan of the table). Every old id is still admitted, so no row can fail.

All seven run in one transaction, so each table's `ACCESS EXCLUSIVE` lock is
held until the commit: extraction and classification reads and writes wait for
the scans. The largest table is the passages'. Run it with the extraction and
classification workers stopped.

No column, no index, no data change, no `GRANT`, no `REVOKE`. It imports nothing
from the live domain; a guard test keeps its list equal to `EXTRACTORS`.

`downgrade` never discards a result: it locks the seven tables and refuses with
`restrict_violation`, changing nothing, while any row is of an extractor this
revision added; otherwise it restores the original CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "a5423d559790"
down_revision: str | None = "36fbb2ff93b7"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_OLD: Final = ("docx", "eml", "image", "pdf", "pptx", "text", "xlsx")
_NEW: Final = (
    "doc",
    "docm",
    "gif",
    "html",
    "markup",
    "mpp",
    "msg",
    "ppt",
    "pptm",
    "sniff",
    "xer",
    "xls",
    "xlsb",
    "xlsm",
    "zip",
)
_NONE: Final = ("none",)
#: `(table, constraint, the ids besides text-staging ones it admits)`.
_CHECKS: Final = (
    (
        "knowledge.project_document_extraction_jobs",
        "a_pdi_extraction_job_extractor_is_known",
        _NONE,
    ),
    (
        "knowledge.project_document_extraction_attempts",
        "a_pdi_extraction_attempt_extractor_is_known",
        _NONE,
    ),
    (
        "knowledge.project_document_extraction_passages",
        "a_pdi_extraction_passage_extractor_is_known",
        _NONE,
    ),
    (
        "knowledge.project_document_extraction_checkpoints",
        "a_pdi_extraction_checkpoint_is_paged",
        (),
    ),
    (
        "knowledge.project_document_classification_jobs",
        "a_pdi_classification_job_extractor_is_known",
        _NONE,
    ),
    (
        "knowledge.project_document_classification_attempts",
        "a_pdi_classification_attempt_extractor_is_known",
        _NONE,
    ),
    (
        "knowledge.project_document_classification_values",
        "a_pdi_classification_value_extractor_is_known",
        _NONE,
    ),
)


def _list(ids: tuple[str, ...]) -> str:
    return ", ".join(f"'{name}'" for name in sorted(ids))


_HELD: Final = " OR ".join(
    f"EXISTS (SELECT 1 FROM {table} WHERE extractor_id IN ({_list(_NEW)}))"  # noqa: S608
    for table, _constraint, _extra in _CHECKS
)
#: `downgrade` refuses while any row is of an extractor this revision added.
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      IF {_HELD} THEN
        RAISE EXCEPTION
          'rows of the extended formats exist; refusing to downgrade a5423d559790'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for table, constraint, extra in _CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {constraint}")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {constraint} "
            f"CHECK (extractor_id IN ({_list(_OLD + _NEW + extra)})) NOT VALID"
        )
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint}")


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for table, _constraint, _extra in _CHECKS:
        op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    for table, constraint, extra in _CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {constraint}")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {constraint} "
            f"CHECK (extractor_id IN ({_list(_OLD + extra)}))"
        )
