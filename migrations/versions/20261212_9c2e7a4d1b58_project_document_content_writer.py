"""Project Document Intelligence: the native CONTENT writer's durable state (WP-PDI-12).

Revision ID: 9c2e7a4d1b58
Revises: 2b90b55ba8a4
Create Date: 2026-12-12

The one additive revision of WP-PDI-12 (PDI-PLAT-23), on the sole head
`2b90b55ba8a4` (LMO R10 owner store). The CONTENT objects, deltas, envelopes and pointer
themselves live in the files workspace (PDI-PUB v1.0.0) and are admitted into
the WP-PDI-2 catalog unchanged; this revision only adds the writer's own
records. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `2b90b55ba8a4`;
2. creates `project_document_content_writer_states` -- per (Principal,
   project): the operator's writer claim (`enabled`, the single authorised
   writer of that project's CONTENT head), the pass lease, attempts, failures,
   backoff, the last outcome and the last written and admitted generations;
3. creates `project_document_content_writer_items` -- one row per build key
   (the exact source version, its stable bytes, the extractor profile, the
   staging attempt and the classification input): the built object's version
   key and digests, the verification time and source link it was first
   written with (so a rebuild is byte-identical), coverage, the generation
   that introduced it, or a closed failure reason with attempts and backoff;
4. creates `project_document_content_writer_generations` -- every generation
   the writer staged: predecessor, capture INDEX, state (`staged`,
   `committed`, `admitted`, `refused`), the delta rows it carries, sizes,
   envelope digest and the pointer version it committed. One successor per
   predecessor (a unique index), so the writer's own chain is linear;
5. admits the file-version cause `project_documents.content_pointer` (the
   preimage a pointer compare-and-swap preserves) in
   `file_workspace_versions.a_file_version_cause_is_known`.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any writer state, item or generation, or any preserved pointer
preimage, exists. Otherwise it drops the three tables and restores the cause
CHECK.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "9c2e7a4d1b58"
down_revision: str | None = "2b90b55ba8a4"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLES: Final = (
    "project_document_content_writer_generations",
    "project_document_content_writer_items",
    "project_document_content_writer_states",
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_SHA: Final = "'^[0-9a-f]{64}$'"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"
_CNT: Final = "'^cnt_[0-9a-f]{64}$'"
_IDX: Final = "'^idx_[0-9a-f]{64}$'"
_VKEY: Final = "'^v_[0-9a-f]{64}$'"
_COVERAGE: Final = "('complete_for_profile', 'metadata_only', 'partial', 'unavailable')"

_STATES: Final = f"""
    CREATE TABLE knowledge.project_document_content_writer_states (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      enabled BOOLEAN NOT NULL,
      claimed_at TIMESTAMP WITH TIME ZONE NOT NULL,
      lease_until TIMESTAMP WITH TIME ZONE,
      attempts INTEGER NOT NULL,
      failures INTEGER NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      failure_code TEXT,
      last_pass_at TIMESTAMP WITH TIME ZONE,
      last_outcome TEXT,
      last_publication_id TEXT,
      last_admitted_publication_id TEXT,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_writer_states_pkey PRIMARY KEY (principal_id,
        project_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_writer_state_is_counted CHECK (attempts >= 0 AND failures
        BETWEEN 0 AND attempts),
      CONSTRAINT a_pdi_content_writer_codes_are_codes CHECK ((failure_code IS NULL OR
        failure_code ~ {_CODE}) AND (last_outcome IS NULL OR last_outcome ~ {_CODE})),
      CONSTRAINT a_pdi_content_writer_generations_are_content CHECK ((last_publication_id IS
        NULL OR last_publication_id ~ {_CNT}) AND (last_admitted_publication_id IS NULL OR
        last_admitted_publication_id ~ {_CNT}))
    )
    """

_ITEMS: Final = f"""
    CREATE TABLE knowledge.project_document_content_writer_items (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      build_key TEXT NOT NULL,
      library_side TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      extractor_id TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      status TEXT NOT NULL,
      reason TEXT,
      attempts INTEGER NOT NULL,
      failures INTEGER NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      version_key TEXT,
      verified_utc TIMESTAMP WITH TIME ZONE,
      web_url TEXT,
      metadata_sha256 TEXT,
      object_bytes BIGINT,
      passages INTEGER,
      has_classification BOOLEAN,
      coverage TEXT,
      build_ms INTEGER,
      publication_id TEXT,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_writer_items_pkey PRIMARY KEY (principal_id,
        project_id, build_key),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_writer_build_key_is_a_digest CHECK (build_key ~ {_SHA}),
      CONSTRAINT a_pdi_content_writer_source_is_bytes CHECK (sha256 ~ {_SHA}),
      CONSTRAINT a_pdi_content_writer_side_is_known CHECK (library_side IN ('Precon',
        'Shared', 'Team')),
      CONSTRAINT a_pdi_content_writer_profile_is_versioned CHECK (extractor_version ~
        '^pdi-[a-z]+-v[0-9]{{1,4}}$'),
      CONSTRAINT a_pdi_content_writer_item_status_is_known CHECK (status IN ('built',
        'failed')),
      CONSTRAINT a_pdi_content_writer_item_reason_is_a_code CHECK (reason IS NULL OR reason ~
        {_CODE}),
      CONSTRAINT a_pdi_content_writer_item_is_counted CHECK (attempts >= 0 AND failures
        BETWEEN 0 AND attempts AND (object_bytes IS NULL OR object_bytes >= 0) AND (passages
        IS NULL OR passages >= 0) AND (build_ms IS NULL OR build_ms >= 0)),
      CONSTRAINT a_built_pdi_content_object_is_recorded CHECK (status <> 'built' OR
        (version_key IS NOT NULL AND version_key ~ {_VKEY} AND metadata_sha256 IS NOT NULL AND
        metadata_sha256 ~ {_SHA} AND verified_utc IS NOT NULL AND object_bytes IS NOT NULL
        AND passages IS NOT NULL AND has_classification IS NOT NULL AND coverage IS NOT NULL
        AND coverage IN {_COVERAGE})),
      CONSTRAINT a_failed_pdi_content_build_says_why CHECK (status <> 'failed' OR reason IS
        NOT NULL),
      CONSTRAINT a_pdi_content_writer_item_generation_is_content CHECK (publication_id IS
        NULL OR publication_id ~ {_CNT}),
      CONSTRAINT a_pdi_content_writer_item_is_bounded CHECK (char_length(drive_id) BETWEEN 1
        AND 256 AND char_length(item_id) BETWEEN 1 AND 256 AND char_length(source_etag)
        BETWEEN 1 AND 512 AND char_length(extractor_id) BETWEEN 1 AND 64 AND (web_url IS NULL
        OR char_length(web_url) <= 8192))
    )
    """

_ITEMS_INDEX: Final = """
    CREATE INDEX project_document_content_writer_items_by_version ON
      knowledge.project_document_content_writer_items (principal_id, project_id, version_key)
    """

_GENERATIONS: Final = f"""
    CREATE TABLE knowledge.project_document_content_writer_generations (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      publication_id TEXT NOT NULL,
      predecessor_publication_id TEXT,
      index_publication_id TEXT NOT NULL,
      state TEXT NOT NULL,
      ops JSONB NOT NULL,
      rows INTEGER NOT NULL,
      objects INTEGER NOT NULL,
      bytes BIGINT NOT NULL,
      envelope_sha256 TEXT NOT NULL,
      pointer_version TEXT,
      failure_code TEXT,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      committed_at TIMESTAMP WITH TIME ZONE,
      admitted_at TIMESTAMP WITH TIME ZONE,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_writer_generations_pkey PRIMARY KEY (principal_id,
        project_id, publication_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_writer_generation_is_content CHECK (publication_id ~ {_CNT}
        AND (predecessor_publication_id IS NULL OR predecessor_publication_id ~ {_CNT}) AND
        index_publication_id ~ {_IDX} AND envelope_sha256 ~ {_SHA}),
      CONSTRAINT a_pdi_content_writer_generation_state_is_known CHECK (state IN ('admitted',
        'committed', 'refused', 'staged')),
      CONSTRAINT a_committed_pdi_content_generation_names_its_pointer CHECK (state NOT IN
        ('committed', 'admitted') OR (pointer_version IS NOT NULL AND committed_at IS NOT
        NULL)),
      CONSTRAINT an_admitted_pdi_content_generation_says_when CHECK (state <> 'admitted' OR
        admitted_at IS NOT NULL),
      CONSTRAINT a_pdi_content_writer_generation_is_counted CHECK (rows BETWEEN 1 AND 1000000
        AND objects >= 0 AND bytes >= 0 AND (failure_code IS NULL OR failure_code ~ {_CODE})),
      CONSTRAINT a_pdi_content_writer_generation_ops_are_a_list CHECK (jsonb_typeof(ops) =
        'array' AND jsonb_array_length(ops) = rows)
    )
    """

#: One successor per predecessor; one first generation per project.
_GENERATIONS_LINEAR: Final = (
    """
    CREATE UNIQUE INDEX project_document_content_writer_generations_successor ON
      knowledge.project_document_content_writer_generations (principal_id, project_id,
      predecessor_publication_id) WHERE predecessor_publication_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX project_document_content_writer_generations_first ON
      knowledge.project_document_content_writer_generations (principal_id, project_id)
      WHERE predecessor_publication_id IS NULL
    """,
)

_LOCK_VERSIONS: Final = "LOCK TABLE knowledge.file_workspace_versions IN ACCESS EXCLUSIVE MODE"
_CAUSES_BEFORE_THIS_REVISION: Final = (
    "cause IN ('files.upload.finalize', 'files.write_text', 'meeting_notebooks.nas_copy')"
)
_CAUSES_AT_THIS_REVISION: Final = (
    "cause IN ('files.upload.finalize', 'files.write_text', 'meeting_notebooks.nas_copy', "
    "'project_documents.content_pointer')"
)

_LOCK_ALL: Final = (
    "LOCK TABLE " + ", ".join(f"knowledge.{t}" for t in _TABLES) + " IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while any writer row or preserved pointer preimage exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_content_writer_states)
         OR EXISTS (SELECT 1 FROM knowledge.project_document_content_writer_items)
         OR EXISTS (SELECT 1 FROM knowledge.project_document_content_writer_generations)
         OR EXISTS (
           SELECT 1 FROM knowledge.file_workspace_versions
            WHERE cause = 'project_documents.content_pointer') THEN
        RAISE EXCEPTION
          'project document content writer state exists; refusing to downgrade 9c2e7a4d1b58'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(expression: str) -> None:
    op.drop_constraint(
        "a_file_version_cause_is_known", "file_workspace_versions", schema=SCHEMA, type_="check"
    )
    op.create_check_constraint(
        "a_file_version_cause_is_known", "file_workspace_versions", expression, schema=SCHEMA
    )


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_VERSIONS)
    op.execute(_STATES)
    op.execute(_ITEMS)
    op.execute(_ITEMS_INDEX)
    op.execute(_GENERATIONS)
    for statement in _GENERATIONS_LINEAR:
        op.execute(statement)
    _restate(_CAUSES_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_VERSIONS)
    op.execute(_LOCK_ALL)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE {SCHEMA}.{table} RESTRICT")
    _restate(_CAUSES_BEFORE_THIS_REVISION)
