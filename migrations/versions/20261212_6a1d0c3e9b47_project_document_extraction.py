"""Project Document Intelligence: durable native extraction and OCR staging (WP-PDI-10).

Revision ID: 6a1d0c3e9b47
Revises: 2f7152aa90da
Create Date: 2026-12-12

The one additive revision of WP-PDI-10 (PDI-PLAT-21), on the sole head
`2f7152aa90da` (WP-PDI-9). It creates three `knowledge.project_document_extraction_*`
tables and alters no existing table. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `2f7152aa90da`;
2. creates `project_document_extraction_jobs` -- one job per (Principal,
   project, SHA-256 of the stable mirrored bytes, extractor id, extractor
   profile version): its status (closed set of eight), reason, retry and lease
   times, the observation last read, coverage, counts and gaps. The project is
   a composite foreign key on the WP-PDI-1 registration;
3. creates `project_document_extraction_attempts` -- every attempt at a job:
   outcome, reason, what was read, pages, timing;
4. creates `project_document_extraction_passages` -- the job's privately
   staged passages, shaped as PDI-PUB CONTENT passages (locator at most 300
   characters and unique per job, text at most 20,000 characters, extraction
   method, coverage), with the offset of a split unit, a truncation flag and
   the OCR confidence. Staged passages are never current content.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any job exists (attempts and passages hang off a job).
Otherwise it drops the three tables.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "6a1d0c3e9b47"
down_revision: str | None = "2f7152aa90da"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLES: Final = (
    "project_document_extraction_passages",
    "project_document_extraction_attempts",
    "project_document_extraction_jobs",
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_SHA: Final = "'^[0-9a-f]{64}$'"
_VERSION: Final = "'^fv1_[0-9a-f]{64}$'"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"
_STATUSES: Final = (
    "('deferred', 'eligible', 'extracting', 'failed', 'partial', 'queued', 'staged', 'unsupported')"
)
_OUTCOMES: Final = "('deferred', 'failed', 'partial', 'staged', 'unsupported')"
_EXTRACTORS: Final = "('docx', 'eml', 'image', 'none', 'pdf', 'pptx', 'text', 'xlsx')"
_COVERAGE: Final = "('complete_for_profile', 'metadata_only', 'partial', 'unavailable')"
_KEY: Final = "principal_id, project_id, sha256, extractor_id, extractor_version"


def _shared(prefix: str) -> str:
    """The job-key checks every table repeats."""
    return f"""
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT {prefix}_digest_is_sha256 CHECK (sha256 ~ {_SHA}),
      CONSTRAINT {prefix}_extractor_is_known CHECK (extractor_id IN {_EXTRACTORS}),
      CONSTRAINT {prefix}_profile_is_versioned CHECK (extractor_version ~
        '^pdi-[a-z]+-v[0-9]{{1,4}}$')"""


def _job_key(name: str) -> str:
    return f"""
      CONSTRAINT {name} FOREIGN KEY ({_KEY}) REFERENCES
        knowledge.project_document_extraction_jobs ({_KEY}) ON DELETE RESTRICT"""


_JOBS: Final = f"""
    CREATE TABLE knowledge.project_document_extraction_jobs (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      size BIGINT NOT NULL,
      status TEXT NOT NULL,
      reason TEXT,
      attempts INTEGER NOT NULL,
      failures INTEGER NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      lease_until TIMESTAMP WITH TIME ZONE,
      engine_version TEXT,
      coverage TEXT,
      total_units INTEGER,
      inspected_units INTEGER,
      pages INTEGER NOT NULL,
      ocr_pages INTEGER NOT NULL,
      passages INTEGER NOT NULL,
      chars BIGINT NOT NULL,
      truncated BOOLEAN NOT NULL,
      gaps JSONB NOT NULL,
      source_drive_id TEXT,
      source_path TEXT,
      source_version TEXT,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      staged_at TIMESTAMP WITH TIME ZONE,
      claimed_from TEXT,
      staged_attempt INTEGER,
      CONSTRAINT project_document_extraction_jobs_pkey PRIMARY KEY ({_KEY}),{
    _shared("a_pdi_extraction_job")
},
      CONSTRAINT a_pdi_extraction_job_status_is_known CHECK (status IN {_STATUSES}),
      CONSTRAINT a_pdi_extraction_job_reason_is_a_code CHECK (reason IS NULL OR reason ~
        {_CODE}),
      CONSTRAINT a_pdi_extraction_job_coverage_is_known CHECK (coverage IS NULL OR coverage IN
        {_COVERAGE}),
      CONSTRAINT a_pdi_extraction_job_counts_are_bounded CHECK (size >= 0 AND attempts >= 0
        AND failures BETWEEN 0 AND attempts AND pages >= 0 AND ocr_pages >= 0 AND passages
        BETWEEN 0 AND 1000000 AND chars >= 0 AND (total_units IS NULL OR
        total_units >= 0) AND (inspected_units IS NULL OR inspected_units >= 0)),
      CONSTRAINT a_pdi_extraction_job_gaps_are_a_list CHECK (jsonb_typeof(gaps) = 'array' AND
        jsonb_array_length(gaps) <= 1000),
      CONSTRAINT a_leased_pdi_extraction_job_has_a_lease CHECK (status NOT IN ('queued',
        'extracting') OR (lease_until IS NOT NULL AND claimed_from IS NOT NULL)),
      CONSTRAINT a_pdi_extraction_claim_restores_a_resting_status CHECK (claimed_from IS NULL
        OR claimed_from IN ('eligible', 'deferred', 'partial')),
      CONSTRAINT a_pdi_extraction_staged_attempt_is_numbered CHECK (staged_attempt IS NULL OR
        (staged_attempt BETWEEN 1 AND attempts)),
      CONSTRAINT a_staged_pdi_extraction_job_carries_its_coverage CHECK (status NOT IN
        ('staged', 'partial') OR (coverage IS NOT NULL AND staged_at IS NOT NULL)),
      CONSTRAINT a_pdi_extraction_job_source_is_bounded CHECK ((source_drive_id IS NULL OR
        char_length(source_drive_id) BETWEEN 1 AND 256) AND (source_path IS NULL OR
        char_length(source_path) BETWEEN 1 AND 4096) AND (source_version IS NULL OR
        source_version ~ {_VERSION}) AND (engine_version IS NULL OR char_length(engine_version)
        BETWEEN 1 AND 256)),
      CONSTRAINT a_pdi_extraction_job_belongs_to_a_registration FOREIGN KEY (principal_id,
        project_id) REFERENCES knowledge.project_document_registrations (principal_id,
        project_id) ON DELETE RESTRICT
    )
    """

_JOBS_INDEX: Final = """
    CREATE INDEX project_document_extraction_jobs_by_status ON
      knowledge.project_document_extraction_jobs (principal_id, status, next_attempt_at)
    """

_ATTEMPTS: Final = f"""
    CREATE TABLE knowledge.project_document_extraction_attempts (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      attempt INTEGER NOT NULL,
      status TEXT NOT NULL,
      reason TEXT,
      source_drive_id TEXT,
      source_path TEXT,
      source_version TEXT,
      bytes_read BIGINT NOT NULL,
      pages INTEGER NOT NULL,
      ocr_pages INTEGER NOT NULL,
      engine_version TEXT,
      started_at TIMESTAMP WITH TIME ZONE NOT NULL,
      finished_at TIMESTAMP WITH TIME ZONE NOT NULL,
      duration_ms INTEGER NOT NULL,
      CONSTRAINT project_document_extraction_attempts_pkey PRIMARY KEY ({_KEY}, attempt),{
    _shared("a_pdi_extraction_attempt")
},
      CONSTRAINT a_pdi_extraction_attempt_is_numbered CHECK (attempt >= 1),
      CONSTRAINT a_pdi_extraction_attempt_outcome_is_known CHECK (status IN {_OUTCOMES}),
      CONSTRAINT a_pdi_extraction_attempt_reason_is_a_code CHECK (reason IS NULL OR reason ~
        {_CODE}),
      CONSTRAINT a_pdi_extraction_attempt_is_bounded CHECK (bytes_read >= 0 AND pages >= 0 AND
        ocr_pages >= 0 AND duration_ms >= 0 AND finished_at >= started_at AND
        (source_drive_id IS NULL OR char_length(source_drive_id) BETWEEN 1 AND 256) AND
        (source_path IS NULL OR char_length(source_path) BETWEEN 1 AND 4096) AND
        (source_version IS NULL OR source_version ~ {_VERSION}) AND (engine_version IS NULL OR
        char_length(engine_version) BETWEEN 1 AND 256)),{
    _job_key("a_pdi_extraction_attempt_belongs_to_a_job")
}
    )
    """

_PASSAGES: Final = f"""
    CREATE TABLE knowledge.project_document_extraction_passages (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      ordinal INTEGER NOT NULL,
      locator TEXT NOT NULL,
      text TEXT NOT NULL,
      char_count INTEGER NOT NULL,
      char_start INTEGER NOT NULL,
      extraction_method TEXT NOT NULL,
      coverage TEXT NOT NULL,
      truncated BOOLEAN NOT NULL,
      ocr_confidence NUMERIC(5, 2),
      CONSTRAINT project_document_extraction_passages_pkey PRIMARY KEY ({_KEY}, ordinal),{
    _shared("a_pdi_extraction_passage")
},
      CONSTRAINT a_pdi_extraction_passage_is_numbered CHECK (ordinal >= 1),
      CONSTRAINT a_pdi_extraction_passage_locator_is_bounded CHECK (char_length(locator)
        BETWEEN 1 AND 300),
      CONSTRAINT a_pdi_extraction_passage_text_is_bounded CHECK (char_length(text) BETWEEN 1
        AND 20000 AND char_count = char_length(text) AND char_start >= 0),
      CONSTRAINT a_pdi_extraction_passage_method_is_a_code CHECK (extraction_method ~
        {_CODE}),
      CONSTRAINT a_pdi_extraction_passage_coverage_is_known CHECK (coverage IN
        ('complete_for_profile', 'partial')),
      CONSTRAINT a_pdi_extraction_passage_confidence_is_a_percentage CHECK (ocr_confidence IS
        NULL OR ocr_confidence BETWEEN 0 AND 100),
      CONSTRAINT one_pdi_extraction_passage_per_locator UNIQUE ({_KEY}, locator),{
    _job_key("a_pdi_extraction_passage_belongs_to_a_job")
}
    )
    """

_LOCK_ALL: Final = (
    "LOCK TABLE " + ", ".join(f"knowledge.{t}" for t in _TABLES) + " IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while any extraction job (and so any staged passage) exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_extraction_jobs) THEN
        RAISE EXCEPTION
          'project document extraction jobs exist; refusing to downgrade 6a1d0c3e9b47'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_JOBS)
    op.execute(_JOBS_INDEX)
    op.execute(_ATTEMPTS)
    op.execute(_PASSAGES)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_ALL)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE knowledge.{table} RESTRICT")
