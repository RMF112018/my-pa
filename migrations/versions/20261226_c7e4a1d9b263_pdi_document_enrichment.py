"""Project Document Intelligence: whole-document summaries and key facts (EIX-1, PDI 7b).

Revision ID: c7e4a1d9b263
Revises: 3013c0589d52
Create Date: 2026-12-26

Provisional: the parent and the identifier await the integrator's allocation.

The one additive revision of EIX-1, on the sole head `3013c0589d52`. It creates
three `knowledge.pdi_enrichment_*` tables and alters no existing table. Nothing
is read from them by any capability yet (EIX-2 exposes them); every model text
in them is `private_local`. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken (the foreign key takes `SHARE ROW
   EXCLUSIVE` on the extraction jobs) aborts the whole revision with `55P03` and
   leaves the database at `3013c0589d52`;
2. creates `pdi_enrichment_jobs` -- one job per (Principal, project, SHA-256,
   extractor id, extractor profile version, enricher id, enricher version): the
   queue status (closed set of seven), lease, retry, the input it was built
   from, the plan it reads under, the model stage (closed set of five; none
   only for an `empty` job), the coverage of what the model read (bounded:
   nothing read exceeds its total, parts read and parts left unreadable never
   exceed the parts, and `complete` means everything was read), when its served
   content last changed (`content_at`), and the stored summary with its
   deterministic scope line, citations and topics. An `enriched` job has a
   scope line. The extraction job is a composite foreign key (`ON DELETE
   RESTRICT`);
3. creates `pdi_enrichment_chunks` -- each stored notes call (level 1) or
   digest (level 2 and up): its passage range, notes, citations and the facts
   its call kept, with the prompt version and model; or a part whose notes
   call failed (`read` false, `failures` counted, nothing kept);
4. creates `pdi_enrichment_facts` -- the merged key facts: kind, modality and
   polarity (closed sets), subject, value, unit, date, condition, the conflict
   group shared by differing values, and a non-empty evidence list. Method is
   `local_model` with its prompt version and model.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any enrichment job exists (chunks and facts hang off a job).
Otherwise it drops the three tables.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "c7e4a1d9b263"
down_revision: str | None = "3013c0589d52"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLES: Final = ("pdi_enrichment_facts", "pdi_enrichment_chunks", "pdi_enrichment_jobs")

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_SHA: Final = "'^[0-9a-f]{64}$'"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"
_STATUSES: Final = "('claimed', 'empty', 'enriched', 'enriching', 'failed', 'partial', 'queued')"
_MODEL_STATES: Final = "('bad_output', 'done', 'exhausted', 'pending', 'retry')"
_TIERS: Final = "('hierarchical', 'whole')"
_KINDS: Final = (
    "('amount', 'date', 'duration', 'identifier', 'other', 'party', 'percentage', 'place', "
    "'quantity', 'requirement')"
)
_MODALITIES: Final = (
    "('conditional_requirement', 'historical', 'planned', 'proposed', 'requirement', "
    "'stated', 'unknown')"
)
_POLARITIES: Final = "('affirmed', 'negated')"
_KEY: Final = (
    "principal_id, project_id, sha256, extractor_id, extractor_version, enricher_id, "
    "enricher_version"
)
_EXTRACTION_KEY: Final = "principal_id, project_id, sha256, extractor_id, extractor_version"


def _shared(prefix: str) -> str:
    """The job-key checks every table repeats."""
    return f"""
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT {prefix}_digest_is_sha256 CHECK (sha256 ~ {_SHA}),
      CONSTRAINT {prefix}_profile_is_versioned CHECK (extractor_id ~ '^[a-z][a-z0-9_-]{{0,31}}$'
        AND extractor_version ~ '^pdi-[a-z]+-v[0-9]{{1,4}}$'),
      CONSTRAINT {prefix}_enricher_is_named CHECK (enricher_id ~ '^[a-z][a-z0-9-]{{0,63}}$'
        AND enricher_version ~ '^pdi-[a-z]+-v[0-9]{{1,4}}$')"""


def _job_key(name: str) -> str:
    return f"""
      CONSTRAINT {name} FOREIGN KEY ({_KEY}) REFERENCES
        knowledge.pdi_enrichment_jobs ({_KEY}) ON DELETE RESTRICT"""


_JOBS: Final = f"""
    CREATE TABLE knowledge.pdi_enrichment_jobs (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      enricher_id TEXT NOT NULL,
      enricher_version TEXT NOT NULL,
      status TEXT NOT NULL,
      claimed_from TEXT,
      lease_until TIMESTAMP WITH TIME ZONE,
      reason TEXT,
      attempts INTEGER NOT NULL,
      failures INTEGER NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      input_marker TEXT NOT NULL,
      plan_marker TEXT,
      model_state TEXT,
      model_calls INTEGER NOT NULL,
      model_failures INTEGER NOT NULL,
      model_outages INTEGER NOT NULL,
      model_next_attempt_at TIMESTAMP WITH TIME ZONE,
      prompt_version TEXT,
      model_name TEXT,
      runtime_version TEXT,
      model_ms BIGINT NOT NULL,
      tier TEXT,
      chars_total BIGINT NOT NULL,
      chars_read BIGINT NOT NULL,
      passages_total INTEGER NOT NULL,
      passages_read INTEGER NOT NULL,
      chunks_total INTEGER NOT NULL,
      chunks_done INTEGER NOT NULL,
      chunks_failed INTEGER NOT NULL,
      sections_total INTEGER NOT NULL,
      sections_read INTEGER NOT NULL,
      complete BOOLEAN NOT NULL,
      next_chunk INTEGER NOT NULL,
      summary_text TEXT,
      summary_scope TEXT,
      summary_evidence JSONB NOT NULL,
      topics JSONB NOT NULL,
      dropped JSONB NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      content_at TIMESTAMP WITH TIME ZONE NOT NULL,
      started_at TIMESTAMP WITH TIME ZONE,
      finished_at TIMESTAMP WITH TIME ZONE,
      enriched_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT pdi_enrichment_jobs_pkey PRIMARY KEY ({_KEY}),{_shared("a_pdi_enrichment_job")},
      CONSTRAINT a_pdi_enrichment_status_is_known CHECK (status IN {_STATUSES}),
      CONSTRAINT a_pdi_enrichment_claim_restores_a_resting_status CHECK (claimed_from IS NULL
        OR claimed_from IN ('queued', 'partial', 'enriched')),
      CONSTRAINT a_leased_pdi_enrichment_job_has_a_lease CHECK (status NOT IN ('claimed',
        'enriching') OR (lease_until IS NOT NULL AND claimed_from IS NOT NULL)),
      CONSTRAINT a_pdi_enrichment_reason_is_a_code CHECK (reason IS NULL OR reason ~ {_CODE}),
      CONSTRAINT a_pdi_enrichment_input_is_marked CHECK (input_marker ~
        '^(content|no_content|unsupported):[0-9]{{1,9}}$'),
      CONSTRAINT a_pdi_enrichment_model_state_is_known CHECK (model_state IS NULL OR
        model_state IN {_MODEL_STATES}),
      CONSTRAINT only_an_empty_pdi_enrichment_has_no_model_state CHECK ((model_state IS NULL)
        = (status = 'empty')),
      CONSTRAINT a_pdi_enrichment_tier_is_known CHECK (tier IS NULL OR tier IN {_TIERS}),
      CONSTRAINT a_pdi_enrichment_reads_within_the_document CHECK (attempts >= 0 AND failures
        BETWEEN 0 AND attempts AND model_calls >= 0 AND model_failures >= 0 AND
        model_outages >= 0 AND model_ms >= 0 AND chars_read BETWEEN 0 AND chars_total AND
        passages_read BETWEEN 0 AND passages_total AND chunks_done BETWEEN 0 AND
        chunks_total AND chunks_failed >= 0 AND chunks_done + chunks_failed <= chunks_total
        AND sections_read BETWEEN 0 AND sections_total AND next_chunk BETWEEN 0 AND
        chunks_total),
      CONSTRAINT a_complete_pdi_enrichment_read_everything CHECK (NOT complete OR
        ((status = 'enriched' OR (status IN ('claimed', 'enriching') AND claimed_from =
        'enriched')) AND chunks_done = chunks_total AND chunks_failed = 0 AND
        chars_read = chars_total AND
        passages_read = passages_total AND sections_read = sections_total)),
      CONSTRAINT an_enriched_pdi_document_states_its_scope CHECK (status <> 'enriched' OR
        (summary_scope IS NOT NULL AND tier IS NOT NULL AND enriched_at IS NOT NULL)),
      CONSTRAINT a_pdi_enrichment_summary_is_bounded CHECK ((summary_text IS NULL OR
        char_length(summary_text) BETWEEN 1 AND 1500) AND (summary_scope IS NULL OR
        char_length(summary_scope) BETWEEN 1 AND 200) AND jsonb_typeof(summary_evidence) =
        'array' AND jsonb_typeof(topics) = 'array' AND jsonb_array_length(topics) <= 12 AND
        jsonb_typeof(dropped) = 'object'),
      CONSTRAINT a_pdi_enrichment_provenance_is_bounded CHECK ((prompt_version IS NULL OR
        char_length(prompt_version) BETWEEN 1 AND 128) AND (model_name IS NULL OR
        char_length(model_name) BETWEEN 1 AND 128) AND (runtime_version IS NULL OR
        char_length(runtime_version) BETWEEN 0 AND 128) AND (plan_marker IS NULL OR
        char_length(plan_marker) BETWEEN 1 AND 128)),
      CONSTRAINT a_pdi_enrichment_summary_names_its_model CHECK (summary_text IS NULL OR
        (prompt_version IS NOT NULL AND model_name IS NOT NULL)),
      CONSTRAINT a_pdi_enrichment_job_enriches_an_extraction_job FOREIGN KEY
        ({_EXTRACTION_KEY}) REFERENCES knowledge.project_document_extraction_jobs
        ({_EXTRACTION_KEY}) ON DELETE RESTRICT
    )
    """

_JOBS_INDEXES: Final = (
    "CREATE INDEX pdi_enrichment_jobs_by_status ON knowledge.pdi_enrichment_jobs "
    "(principal_id, status, model_state)",
    "CREATE INDEX pdi_enrichment_jobs_by_project ON knowledge.pdi_enrichment_jobs "
    "(principal_id, project_id, status)",
)

_CHUNKS: Final = f"""
    CREATE TABLE knowledge.pdi_enrichment_chunks (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      enricher_id TEXT NOT NULL,
      enricher_version TEXT NOT NULL,
      level INTEGER NOT NULL,
      chunk_index INTEGER NOT NULL,
      first_ordinal INTEGER NOT NULL,
      last_ordinal INTEGER NOT NULL,
      chars INTEGER NOT NULL,
      covers JSONB NOT NULL,
      notes_text TEXT,
      notes_evidence JSONB NOT NULL,
      facts JSONB NOT NULL,
      prompt_version TEXT NOT NULL,
      model_name TEXT NOT NULL,
      done_at TIMESTAMP WITH TIME ZONE NOT NULL,
      read BOOLEAN NOT NULL,
      failures INTEGER NOT NULL,
      CONSTRAINT pdi_enrichment_chunks_pkey PRIMARY KEY ({_KEY}, level, chunk_index),{
    _shared("a_pdi_enrichment_chunk")
},
      CONSTRAINT a_pdi_enrichment_chunk_is_placed CHECK (level >= 1 AND chunk_index >= 0 AND
        first_ordinal >= 0 AND last_ordinal >= first_ordinal AND chars >= 0),
      CONSTRAINT a_pdi_enrichment_note_is_bounded CHECK ((notes_text IS NULL OR
        char_length(notes_text) BETWEEN 1 AND 800) AND jsonb_typeof(notes_evidence) = 'array'
        AND jsonb_typeof(covers) = 'array' AND jsonb_typeof(facts) = 'array' AND
        jsonb_array_length(facts) <= 50 AND char_length(prompt_version) BETWEEN 1 AND 128 AND
        char_length(model_name) BETWEEN 1 AND 128),
      CONSTRAINT only_a_pdi_chunk_note_keeps_facts CHECK (level = 1 OR
        jsonb_array_length(facts) = 0),
      CONSTRAINT a_failed_pdi_part_kept_nothing CHECK (failures >= 0 AND (read OR (level = 1
        AND failures >= 1 AND notes_text IS NULL AND jsonb_array_length(facts) = 0 AND
        jsonb_array_length(notes_evidence) = 0))),{
    _job_key("a_pdi_enrichment_chunk_belongs_to_a_job")
}
    )
    """

_FACTS: Final = f"""
    CREATE TABLE knowledge.pdi_enrichment_facts (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      enricher_id TEXT NOT NULL,
      enricher_version TEXT NOT NULL,
      fact_id TEXT NOT NULL,
      ordinal INTEGER NOT NULL,
      kind TEXT NOT NULL,
      subject TEXT NOT NULL,
      value TEXT NOT NULL,
      unit TEXT,
      date DATE,
      condition TEXT,
      modality TEXT NOT NULL,
      polarity TEXT NOT NULL,
      conflict_group TEXT,
      evidence JSONB NOT NULL,
      method TEXT NOT NULL,
      model_name TEXT NOT NULL,
      prompt_version TEXT NOT NULL,
      CONSTRAINT pdi_enrichment_facts_pkey PRIMARY KEY ({_KEY}, fact_id),{
    _shared("a_pdi_enrichment_fact")
},
      CONSTRAINT a_pdi_enrichment_fact_is_identified CHECK (fact_id ~ '^[0-9a-f]{{32}}$' AND
        ordinal >= 1 AND (conflict_group IS NULL OR conflict_group ~ '^[0-9a-f]{{32}}$')),
      CONSTRAINT a_pdi_enrichment_fact_kind_is_known CHECK (kind IN {_KINDS}),
      CONSTRAINT a_pdi_enrichment_fact_modality_is_known CHECK (modality IN {_MODALITIES}),
      CONSTRAINT a_pdi_enrichment_fact_polarity_is_known CHECK (polarity IN {_POLARITIES}),
      CONSTRAINT a_pdi_enrichment_fact_is_bounded CHECK (char_length(subject) BETWEEN 1 AND
        120 AND char_length(value) BETWEEN 1 AND 200 AND (unit IS NULL OR char_length(unit)
        BETWEEN 1 AND 40) AND (condition IS NULL OR char_length(condition) BETWEEN 1 AND 160)),
      CONSTRAINT a_pdi_enrichment_fact_has_evidence CHECK (jsonb_typeof(evidence) = 'array'
        AND jsonb_array_length(evidence) >= 1),
      CONSTRAINT a_pdi_enrichment_fact_is_the_model_s CHECK (method = 'local_model' AND
        char_length(model_name) BETWEEN 1 AND 128 AND char_length(prompt_version) BETWEEN 1
        AND 128),{_job_key("a_pdi_enrichment_fact_belongs_to_a_job")}
    )
    """

_FACTS_INDEX: Final = (
    "CREATE INDEX pdi_enrichment_facts_by_project ON knowledge.pdi_enrichment_facts "
    "(principal_id, project_id, kind)"
)

_LOCK_ALL: Final = (
    "LOCK TABLE " + ", ".join(f"knowledge.{t}" for t in _TABLES) + " IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while any enrichment job (and so any chunk or fact) exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.pdi_enrichment_jobs) THEN
        RAISE EXCEPTION
          'pdi enrichment jobs exist; refusing to downgrade c7e4a1d9b263'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_JOBS)
    for index in _JOBS_INDEXES:
        op.execute(index)
    op.execute(_CHUNKS)
    op.execute(_FACTS)
    op.execute(_FACTS_INDEX)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_ALL)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE knowledge.{table} RESTRICT")
