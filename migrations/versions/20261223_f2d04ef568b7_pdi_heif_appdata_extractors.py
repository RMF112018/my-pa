"""Project Document Intelligence: the HEIF and application-data extractor ids (WP-NIX-6).

Revision ID: f2d04ef568b7
Revises: be18c51d7e0f
Create Date: 2026-12-23

WP-NIX-6 added two extractors to the domain: `heif` (HEIC/HEIF photos, OCR) and
`appdata` (application data read as text). The seven CHECKs that name the
extractors a row may be of still held the WP-PDI-25 list (`a5423d559790`):

* `a_pdi_extraction_{job,attempt,passage}_extractor_is_known`,
* `a_pdi_classification_{job,attempt,value}_extractor_is_known`: every
  extractor, `none` included;
* `a_pdi_extraction_checkpoint_is_paged`: every extractor that stages text
  (never `none`), so both new ids.

Without this revision the first pass that routes a HEIC photo or an application
data file fails to enqueue it and stops. It follows `a5423d559790` exactly:

1. sets `lock_timeout` to 10 s for its transaction only (`SET LOCAL`), so a lock
   that cannot be taken aborts it whole with `55P03`, leaving `be18c51d7e0f`;
2. for each table, drops its CHECK and adds it again under the same name over
   the wider list, as `NOT VALID`, then validates it (one scan of the table).
   Every old id is still admitted, so no row can fail.

All seven run in one transaction, so each table's `ACCESS EXCLUSIVE` lock is
held until the commit. Run it with the extraction and classification workers
stopped.

No column, no index, no data change, no `GRANT`, no `REVOKE`. The lists are
frozen here and import nothing from the live domain; a guard test keeps the
schema's lists equal to `EXTRACTORS`.

`downgrade` never discards a result: it locks the seven tables and refuses with
`restrict_violation`, changing nothing, while any row is of `heif` or
`appdata`; otherwise it restores the `a5423d559790` CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "f2d04ef568b7"
down_revision: str | None = "be18c51d7e0f"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
#: The `a5423d559790` list (WP-PDI-25), besides `none`.
_OLD: Final = (
    "doc",
    "docm",
    "docx",
    "eml",
    "gif",
    "html",
    "image",
    "markup",
    "mpp",
    "msg",
    "pdf",
    "ppt",
    "pptm",
    "pptx",
    "sniff",
    "text",
    "xer",
    "xls",
    "xlsb",
    "xlsm",
    "xlsx",
    "zip",
)
#: The ids this revision adds (WP-NIX-6).
_NEW: Final = ("appdata", "heif")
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
          'heif or appdata rows exist; refusing to downgrade f2d04ef568b7'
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
