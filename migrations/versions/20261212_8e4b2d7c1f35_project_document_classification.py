"""Project Document Intelligence: native classification of staged documents (WP-PDI-11).

Revision ID: 8e4b2d7c1f35
Revises: 5d3a9c7e1b42
Create Date: 2026-12-12

The one additive revision of WP-PDI-11 (PDI-PLAT-22), on the sole head
`5d3a9c7e1b42` (WP-MPL). It creates three
`knowledge.project_document_classification_*` tables and alters no existing
table. The legacy ENRICHMENT rows, heads and the current projection are not
touched: native classification is stored apart from them. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken (the foreign key takes `SHARE ROW
   EXCLUSIVE` on the extraction jobs) aborts the whole revision with `55P03` and
   leaves the database at `5d3a9c7e1b42`;
2. creates `project_document_classification_jobs` -- one job per (Principal,
   project, SHA-256, extractor id, extractor profile version, classifier id,
   classifier version): the queue status (closed set of five), lease, retry,
   the input it was built from, the content basis and the classification state
   (closed sets; `content_classified` only on a `content` basis, so missing
   content is never recorded as classified content), and the model stage's own
   state, prompt version, model and bounded input record. The extraction job is
   a composite foreign key (`ON DELETE RESTRICT`);
3. creates `project_document_classification_attempts` -- every deterministic
   or model attempt: outcome, reason, values kept, what was shown, timing;
4. creates `project_document_classification_values` -- the classified values:
   field (closed set), value, qualifier, method (`path_metadata`,
   `lexical_rule`, `local_model`), rule or prompt provenance, confidence,
   label (`captured`, `advisory`), uncertainty and a non-empty evidence list.
   A `local_model` value names its prompt version and model; the others name
   their rule.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any classification job exists (attempts and values hang off a
job). Otherwise it drops the three tables.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "8e4b2d7c1f35"
down_revision: str | None = "5d3a9c7e1b42"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLES: Final = (
    "project_document_classification_values",
    "project_document_classification_attempts",
    "project_document_classification_jobs",
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_SHA: Final = "'^[0-9a-f]{64}$'"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"
_EXTRACTORS: Final = "('docx', 'eml', 'image', 'none', 'pdf', 'pptx', 'text', 'xlsx')"
_STATUSES: Final = "('classified', 'classifying', 'eligible', 'failed', 'queued')"
_BASES: Final = "('content', 'no_content', 'unsupported')"
_STATES: Final = "('content_classified', 'path_fallback', 'unresolved', 'unsupported')"
_MODEL_STATES: Final = (
    "('bad_output', 'done', 'exhausted', 'not_applicable', 'not_requested', 'pending', 'retry')"
)
_FIELDS: Final = (
    "('csi_division', 'doc_type', 'identifier', 'keyword', 'observation', 'role', "
    "'summary', 'vendor')"
)
_METHODS: Final = "('lexical_rule', 'local_model', 'path_metadata')"
_LABELS: Final = "('advisory', 'captured')"
_KEY: Final = (
    "principal_id, project_id, sha256, extractor_id, extractor_version, classifier_id, "
    "classifier_version"
)
_EXTRACTION_KEY: Final = "principal_id, project_id, sha256, extractor_id, extractor_version"


def _shared(prefix: str) -> str:
    """The job-key checks every table repeats."""
    return f"""
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT {prefix}_digest_is_sha256 CHECK (sha256 ~ {_SHA}),
      CONSTRAINT {prefix}_extractor_is_known CHECK (extractor_id IN {_EXTRACTORS}),
      CONSTRAINT {prefix}_profile_is_versioned CHECK (extractor_version ~
        '^pdi-[a-z]+-v[0-9]{{1,4}}$'),
      CONSTRAINT {prefix}_classifier_is_named CHECK (classifier_id ~ '^[a-z][a-z0-9-]{{0,63}}$'
        AND classifier_version ~ '^pdi-[a-z]+-v[0-9]{{1,4}}$')"""


def _job_key(name: str) -> str:
    return f"""
      CONSTRAINT {name} FOREIGN KEY ({_KEY}) REFERENCES
        knowledge.project_document_classification_jobs ({_KEY}) ON DELETE RESTRICT"""


_JOBS: Final = f"""
    CREATE TABLE knowledge.project_document_classification_jobs (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      classifier_id TEXT NOT NULL,
      classifier_version TEXT NOT NULL,
      status TEXT NOT NULL,
      claimed_from TEXT,
      lease_until TIMESTAMP WITH TIME ZONE,
      reason TEXT,
      attempts INTEGER NOT NULL,
      failures INTEGER NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      input_marker TEXT NOT NULL,
      content_basis TEXT,
      classification_status TEXT,
      path_basis TEXT,
      scanned_passages INTEGER NOT NULL,
      scanned_chars INTEGER NOT NULL,
      model_state TEXT,
      model_attempts INTEGER NOT NULL,
      model_failures INTEGER NOT NULL,
      model_outages INTEGER NOT NULL,
      model_next_attempt_at TIMESTAMP WITH TIME ZONE,
      model_prompt_version TEXT,
      model_name TEXT,
      model_runtime_version TEXT,
      model_latency_ms INTEGER,
      model_input JSONB NOT NULL,
      model_dropped JSONB NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      classified_at TIMESTAMP WITH TIME ZONE,
      model_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT project_document_classification_jobs_pkey PRIMARY KEY ({_KEY}),{
    _shared("a_pdi_classification_job")
},
      CONSTRAINT a_pdi_classification_job_status_is_known CHECK (status IN {_STATUSES}),
      CONSTRAINT a_pdi_classification_claim_restores_a_resting_status CHECK (claimed_from IS
        NULL OR claimed_from IN ('eligible', 'classified')),
      CONSTRAINT a_leased_pdi_classification_job_has_a_lease CHECK (status NOT IN ('queued',
        'classifying') OR (lease_until IS NOT NULL AND claimed_from IS NOT NULL)),
      CONSTRAINT a_pdi_classification_reason_is_a_code CHECK (reason IS NULL OR reason ~
        {_CODE}),
      CONSTRAINT a_pdi_classification_input_is_marked CHECK (input_marker ~
        '^(content|no_content|unsupported):[0-9]{{1,9}}$'),
      CONSTRAINT a_pdi_classification_basis_is_known CHECK (content_basis IS NULL OR
        content_basis IN {_BASES}),
      CONSTRAINT a_pdi_classification_state_is_known CHECK (classification_status IS NULL OR
        classification_status IN {_STATES}),
      CONSTRAINT a_classified_pdi_document_has_a_state CHECK (status <> 'classified' OR
        (content_basis IS NOT NULL AND classification_status IS NOT NULL AND model_state IS
        NOT NULL AND classified_at IS NOT NULL)),
      CONSTRAINT only_content_is_pdi_content_classified CHECK (classification_status IS
        DISTINCT FROM 'content_classified' OR content_basis = 'content'),
      CONSTRAINT an_unsupported_pdi_document_is_unsupported CHECK (content_basis IS NULL OR
        (content_basis = 'unsupported') = (classification_status = 'unsupported')),
      CONSTRAINT a_pdi_model_state_is_known CHECK (model_state IS NULL OR model_state IN
        {_MODEL_STATES}),
      CONSTRAINT the_pdi_model_reads_only_content CHECK (model_state IS NULL OR
        (content_basis = 'content') = (model_state <> 'not_applicable')),
      CONSTRAINT a_pdi_classification_job_counts_are_bounded CHECK (attempts >= 0 AND failures
        BETWEEN 0 AND attempts AND scanned_passages >= 0 AND scanned_chars >= 0 AND
        model_attempts >= 0 AND model_failures BETWEEN 0 AND model_attempts AND model_outages
        >= 0 AND (model_latency_ms IS NULL OR model_latency_ms >= 0)),
      CONSTRAINT a_pdi_model_provenance_is_bounded CHECK ((model_prompt_version IS NULL OR
        char_length(model_prompt_version) BETWEEN 1 AND 128) AND (model_name IS NULL OR
        char_length(model_name) BETWEEN 1 AND 128) AND (model_runtime_version IS NULL OR
        char_length(model_runtime_version) BETWEEN 0 AND 128) AND (path_basis IS NULL OR
        char_length(path_basis) BETWEEN 1 AND 4096)),
      CONSTRAINT a_pdi_model_input_is_a_bounded_list CHECK (jsonb_typeof(model_input) =
        'array' AND jsonb_array_length(model_input) <= 50 AND jsonb_typeof(model_dropped) =
        'object'),
      CONSTRAINT a_pdi_classification_job_classifies_an_extraction_job FOREIGN KEY
        ({_EXTRACTION_KEY}) REFERENCES knowledge.project_document_extraction_jobs
        ({_EXTRACTION_KEY}) ON DELETE RESTRICT
    )
    """

_JOBS_INDEX: Final = """
    CREATE INDEX project_document_classification_jobs_by_status ON
      knowledge.project_document_classification_jobs (principal_id, status, model_state)
    """

_ATTEMPTS: Final = f"""
    CREATE TABLE knowledge.project_document_classification_attempts (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      classifier_id TEXT NOT NULL,
      classifier_version TEXT NOT NULL,
      attempt INTEGER NOT NULL,
      stage TEXT NOT NULL,
      outcome TEXT NOT NULL,
      reason TEXT,
      values_kept INTEGER NOT NULL,
      prompt_version TEXT,
      model_name TEXT,
      passages_shown INTEGER NOT NULL,
      chars_shown INTEGER NOT NULL,
      started_at TIMESTAMP WITH TIME ZONE NOT NULL,
      finished_at TIMESTAMP WITH TIME ZONE NOT NULL,
      duration_ms INTEGER NOT NULL,
      CONSTRAINT project_document_classification_attempts_pkey PRIMARY KEY ({_KEY},
        attempt),{_shared("a_pdi_classification_attempt")},
      CONSTRAINT a_pdi_classification_attempt_is_numbered CHECK (attempt >= 1),
      CONSTRAINT a_pdi_classification_attempt_stage_is_known CHECK (stage IN
        ('deterministic', 'model')),
      CONSTRAINT a_pdi_classification_attempt_outcome_is_a_code CHECK (outcome ~ {_CODE}),
      CONSTRAINT a_pdi_classification_attempt_reason_is_a_code CHECK (reason IS NULL OR
        reason ~ {_CODE}),
      CONSTRAINT a_pdi_classification_attempt_is_bounded CHECK (values_kept >= 0 AND
        passages_shown >= 0 AND chars_shown >= 0 AND duration_ms >= 0 AND finished_at >=
        started_at AND (prompt_version IS NULL OR char_length(prompt_version) BETWEEN 1 AND
        128) AND (model_name IS NULL OR char_length(model_name) BETWEEN 1 AND 128)),{
    _job_key("a_pdi_classification_attempt_belongs_to_a_job")
}
    )
    """

_VALUES: Final = f"""
    CREATE TABLE knowledge.project_document_classification_values (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      classifier_id TEXT NOT NULL,
      classifier_version TEXT NOT NULL,
      ordinal INTEGER NOT NULL,
      field TEXT NOT NULL,
      value TEXT NOT NULL,
      qualifier TEXT,
      method TEXT NOT NULL,
      rule_id TEXT,
      rule_version TEXT,
      prompt_version TEXT,
      model_name TEXT,
      confidence NUMERIC(3, 2) NOT NULL,
      label TEXT NOT NULL,
      uncertainty TEXT NOT NULL,
      evidence JSONB NOT NULL,
      CONSTRAINT project_document_classification_values_pkey PRIMARY KEY ({_KEY}, ordinal),{
    _shared("a_pdi_classification_value")
},
      CONSTRAINT a_pdi_classification_value_is_numbered CHECK (ordinal >= 1),
      CONSTRAINT a_pdi_classification_field_is_known CHECK (field IN {_FIELDS}),
      CONSTRAINT a_pdi_classification_method_is_known CHECK (method IN {_METHODS}),
      CONSTRAINT a_pdi_classification_label_is_known CHECK (label IN {_LABELS}),
      CONSTRAINT a_pdi_classification_value_is_bounded CHECK (char_length(value) BETWEEN 1
        AND 500 AND (qualifier IS NULL OR char_length(qualifier) BETWEEN 1 AND 128) AND
        uncertainty ~ {_CODE} AND confidence BETWEEN 0 AND 1),
      CONSTRAINT a_pdi_classification_value_has_provenance CHECK (CASE method WHEN
        'local_model' THEN prompt_version IS NOT NULL AND model_name IS NOT NULL AND rule_id
        IS NULL ELSE rule_id IS NOT NULL AND rule_version IS NOT NULL AND prompt_version IS
        NULL AND model_name IS NULL END),
      CONSTRAINT a_pdi_classification_value_has_evidence CHECK (jsonb_typeof(evidence) =
        'array' AND jsonb_array_length(evidence) BETWEEN 1 AND 3),
      CONSTRAINT a_pdi_summary_is_the_model_s CHECK (field <> 'summary' OR method =
        'local_model'),{_job_key("a_pdi_classification_value_belongs_to_a_job")}
    )
    """

_LOCK_ALL: Final = (
    "LOCK TABLE " + ", ".join(f"knowledge.{t}" for t in _TABLES) + " IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while any classification job (and so any value) exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_classification_jobs) THEN
        RAISE EXCEPTION
          'project document classification jobs exist; refusing to downgrade 8e4b2d7c1f35'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_JOBS)
    op.execute(_JOBS_INDEX)
    op.execute(_ATTEMPTS)
    op.execute(_VALUES)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_ALL)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE knowledge.{table} RESTRICT")
