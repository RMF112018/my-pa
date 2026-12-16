"""Project Document Intelligence: resumable page-range extraction checkpoints (WP-PDI-20).

Revision ID: a4c7e2b9d150
Revises: e3a91c6f2b47
Create Date: 2026-12-16

The one additive revision of WP-PDI-20, on the head `e3a91c6f2b47` (WP-PDI-19).
It creates `knowledge.project_document_extraction_checkpoints` and alters no
existing table. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `e3a91c6f2b47`;
2. creates the table: one settled page range of a paged extraction job (PDF or
   image), keyed by the job (Principal, project, SHA-256, extractor id and
   profile version) and its first page, with the source it was read from
   (drive, path, local version), the extraction profile digest, the range's
   units, inspected and OCR'd page counts, settled gaps and a truncation flag.
   The job is a composite foreign key on `project_document_extraction_jobs`.

It matches the WP-PDI-10 extraction tables (`6a1d0c3e9b47`): the same frozen
identifier and job-key CHECKs, Principal partitioning in the store, and, like
them, no row-level security policy, no capability or purpose, no `GRANT`, no
`REVOKE`. Every closed set is a frozen literal and this revision imports
nothing from the live domain. No backfill: the first resumable pass of a job
starts its checkpoints.

`downgrade` locks the table and refuses with `restrict_violation`, deleting
nothing, while any checkpoint exists. Otherwise it drops the table.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "a4c7e2b9d150"
down_revision: str | None = "e3a91c6f2b47"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = "knowledge.project_document_extraction_checkpoints"
_KEY: Final = "principal_id, project_id, sha256, extractor_id, extractor_version"
_VERSION: Final = "'^fv1_[0-9a-f]{64}$'"

_CHECKPOINTS: Final = f"""
    CREATE TABLE {_TABLE} (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      first_page INTEGER NOT NULL,
      last_page INTEGER NOT NULL,
      total_pages INTEGER NOT NULL,
      source_drive_id TEXT NOT NULL,
      source_path TEXT NOT NULL,
      source_version TEXT NOT NULL,
      profile TEXT NOT NULL,
      units JSONB NOT NULL,
      inspected INTEGER NOT NULL,
      ocr_pages INTEGER NOT NULL,
      gaps JSONB NOT NULL,
      truncated BOOLEAN NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_extraction_checkpoints_pkey PRIMARY KEY ({_KEY},
        first_page),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT project_id_is_an_opaque_identifier CHECK (project_id ~
        '^prj_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_pdi_extraction_checkpoint_digest_is_sha256 CHECK (sha256 ~
        '^[0-9a-f]{{64}}$'),
      CONSTRAINT a_pdi_extraction_checkpoint_is_paged CHECK (extractor_id IN ('image', 'pdf')),
      CONSTRAINT a_pdi_extraction_checkpoint_profile_is_versioned CHECK (extractor_version ~
        '^pdi-[a-z]+-v[0-9]{{1,4}}$' AND profile ~ '^cp[0-9]+-[0-9a-f]{{16}}$'),
      CONSTRAINT a_pdi_extraction_checkpoint_range_is_ordered CHECK (first_page >= 1 AND
        last_page >= first_page AND total_pages >= last_page AND inspected BETWEEN 0 AND
        last_page - first_page + 1 AND ocr_pages BETWEEN 0 AND last_page - first_page + 1),
      CONSTRAINT a_pdi_extraction_checkpoint_source_is_bounded CHECK (char_length(
        source_drive_id) BETWEEN 1 AND 256 AND char_length(source_path) BETWEEN 1 AND 4096
        AND source_version ~ {_VERSION}),
      CONSTRAINT a_pdi_extraction_checkpoint_lists_are_lists CHECK (jsonb_typeof(units) =
        'array' AND jsonb_typeof(gaps) = 'array' AND jsonb_array_length(gaps) <= 1000),
      CONSTRAINT a_pdi_extraction_checkpoint_belongs_to_a_job FOREIGN KEY ({_KEY})
        REFERENCES knowledge.project_document_extraction_jobs ({_KEY}) ON DELETE RESTRICT
    )
    """

#: `downgrade` refuses while any checkpoint exists.
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM {_TABLE}) THEN
        RAISE EXCEPTION
          'project document extraction checkpoints exist; refusing to downgrade a4c7e2b9d150'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """  # noqa: S608 - module constants only


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_CHECKPOINTS)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(f"DROP TABLE {_TABLE} RESTRICT")
