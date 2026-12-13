"""Project Document Intelligence: passage semantic index state (WP-PDI-4).

Revision ID: 5d8b1f3a6c92
Revises: 9c2e7a4d1b58
Create Date: 2026-12-13

The one additive revision of WP-PDI-4 (PDI-PLAT-09), on the sole head
`9c2e7a4d1b58` (WP-PDI-12 CONTENT writer). The passage vectors live in the
existing shared vector index (`embedding_chunks`, WP-LMR-1); lexical passage
search keeps the WP-PDI-3 GIN expression index unchanged. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `9c2e7a4d1b58`;
2. creates `project_document_semantic_states` -- per (Principal, project): the
   operator's semantic index enablement (`enabled`), pass and failure counts,
   the last pass's time, outcome, model, runtime version, index version and
   eligible/indexed passage counts, and the last successful pass;
3. restates `embedding_chunks.a_chunk_source_kind_is_known` with one more
   source kind, `project_document_passage`: dropped, added back `NOT VALID`,
   then `VALIDATE CONSTRAINT` (the validated end state is the same; the table
   is under this revision's lock throughout, since the revision is one
   transaction).

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks both tables and refuses with `restrict_violation`, deleting
nothing, while any semantic state row or any `project_document_passage` chunk
exists (PDI index state). Otherwise it restores the previous source-kind CHECK
and drops the table.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "5d8b1f3a6c92"
down_revision: str | None = "9c2e7a4d1b58"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_CHUNKS: Final = "LOCK TABLE knowledge.embedding_chunks IN ACCESS EXCLUSIVE MODE"
_LOCK_STATES: Final = (
    "LOCK TABLE knowledge.project_document_semantic_states IN ACCESS EXCLUSIVE MODE"
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"

_STATES: Final = f"""
    CREATE TABLE knowledge.project_document_semantic_states (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      enabled BOOLEAN NOT NULL,
      enabled_at TIMESTAMP WITH TIME ZONE NOT NULL,
      passes INTEGER NOT NULL,
      failures INTEGER NOT NULL,
      last_pass_at TIMESTAMP WITH TIME ZONE,
      last_outcome TEXT,
      last_success_at TIMESTAMP WITH TIME ZONE,
      model TEXT,
      runtime_version TEXT,
      index_version TEXT,
      eligible_passages INTEGER,
      indexed_passages INTEGER,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_semantic_states_pkey PRIMARY KEY (principal_id,
        project_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_semantic_state_is_counted CHECK (passes >= 0 AND failures BETWEEN 0
        AND passes AND (eligible_passages IS NULL OR eligible_passages >= 0) AND
        (indexed_passages IS NULL OR indexed_passages BETWEEN 0 AND eligible_passages)),
      CONSTRAINT a_pdi_semantic_outcome_is_a_code CHECK (last_outcome IS NULL OR last_outcome
        ~ {_CODE}),
      CONSTRAINT a_pdi_semantic_pass_says_when CHECK ((last_outcome IS NULL) = (last_pass_at
        IS NULL)),
      CONSTRAINT a_pdi_semantic_model_is_a_name CHECK ((model IS NULL OR model ~
        '^[A-Za-z0-9._:/-]{{1,128}}$') AND (index_version IS NULL OR index_version ~
        '^[a-z0-9_]{{1,64}}$') AND (runtime_version IS NULL OR (char_length(runtime_version)
        <= 128 AND runtime_version !~ '[[:cntrl:]]')))
    )
    """

_KINDS_NAME: Final = "a_chunk_source_kind_is_known"
_KINDS_BEFORE: Final = (
    "source_kind IN ('capture', 'communication_message', 'constraint', 'entity', 'file', "
    "'intelligence_artifact', 'knowledge_assertion', 'managed_document', 'meeting', "
    "'meeting_note', 'meeting_prep', 'meeting_transcript', 'schedule_activity', "
    "'standup_item', 'task')"
)
_KINDS_AT: Final = (
    "source_kind IN ('capture', 'communication_message', 'constraint', 'entity', 'file', "
    "'intelligence_artifact', 'knowledge_assertion', 'managed_document', 'meeting', "
    "'meeting_note', 'meeting_prep', 'meeting_transcript', 'project_document_passage', "
    "'schedule_activity', 'standup_item', 'task')"
)

#: `downgrade` refuses while any PDI semantic index state exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_semantic_states)
         OR EXISTS (
           SELECT 1 FROM knowledge.embedding_chunks
            WHERE source_kind = 'project_document_passage') THEN
        RAISE EXCEPTION
          'project document semantic index state exists; refusing to downgrade 5d8b1f3a6c92'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate_kinds(expression: str) -> None:
    op.drop_constraint(_KINDS_NAME, "embedding_chunks", schema=SCHEMA, type_="check")
    op.execute(
        f"ALTER TABLE {SCHEMA}.embedding_chunks ADD CONSTRAINT {_KINDS_NAME} "
        f"CHECK ({expression}) NOT VALID"
    )
    op.execute(f"ALTER TABLE {SCHEMA}.embedding_chunks VALIDATE CONSTRAINT {_KINDS_NAME}")


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_CHUNKS)
    op.execute(_STATES)
    _restate_kinds(_KINDS_AT)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_CHUNKS)
    op.execute(_LOCK_STATES)
    op.execute(_REFUSE_DOWNGRADE)
    _restate_kinds(_KINDS_BEFORE)
    op.execute(f"DROP TABLE {SCHEMA}.project_document_semantic_states RESTRICT")
