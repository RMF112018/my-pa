"""The shared vector index: one row per chunk of one source version under one model (WP-LMR-1).

Revision ID: d6e0505b3e2e
Revises: 7e4b1c9d2a60
Create Date: 2026-12-05

The one additive revision of WP-LMR-1, on the sole head `7e4b1c9d2a60`. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET LOCAL`);
   it takes no lock on an existing table, because it touches none;
2. creates `embedding_chunks` -- per Principal, source kind, source id, source
   version, chunk number and model: the L2-normalised vector as little-endian
   float32 `bytea` of `4 * dims` bytes (no vector extension is installed, and none
   is installed here), its dimension count, the
   SHA-256 of the indexed text (never the text), the derived flag, the optional
   Project and item time a search prefilters on, an optional locator object and the
   chunking version;
3. creates the prefilter index on `(principal_id, source_kind, project_id,
   item_time)`.

The `source_kind` vocabulary is the design's whole set of fourteen, a frozen literal
(this revision imports nothing from the live domain), including kinds the sweep does
not index yet, so wiring one up needs no CHECK change. No foreign key: a row is a
derived, rebuildable copy whose source may vanish before the sweep removes it, and
the sweep is what removes it. No `GRANT`, no `REVOKE`, no backfill.

`downgrade` drops exactly what `upgrade` created. That deletes the index's rows, and
it is the one deliberate exception to the refuse-rather-than-delete precedent: every
row is derived from records the database still holds, so nothing canonical, no
evidence and no audit history is lost, and the sweep rebuilds the index after a
re-upgrade.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "d6e0505b3e2e"
down_revision: str | None = "7e4b1c9d2a60"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLE_DDL: Final = """
    CREATE TABLE knowledge.embedding_chunks (
      principal_id TEXT NOT NULL,
      source_kind TEXT NOT NULL,
      source_id TEXT NOT NULL,
      source_version TEXT NOT NULL,
      chunk_no INTEGER NOT NULL,
      model TEXT NOT NULL,
      dims INTEGER NOT NULL,
      vector BYTEA NOT NULL,
      text_digest TEXT NOT NULL,
      derived BOOLEAN NOT NULL,
      project_id TEXT,
      item_time TIMESTAMP WITH TIME ZONE,
      locator JSONB,
      chunking_version TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT embedding_chunks_pkey PRIMARY KEY (principal_id, source_kind, source_id,
        source_version, chunk_no, model),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_chunk_source_kind_is_known CHECK (source_kind IN ('capture',
        'communication_message', 'constraint', 'entity', 'file', 'intelligence_artifact',
        'knowledge_assertion', 'managed_document', 'meeting', 'meeting_note', 'meeting_prep',
        'meeting_transcript', 'schedule_activity', 'task')),
      CONSTRAINT a_chunk_source_reference_is_bounded CHECK (char_length(source_id) BETWEEN 1
        AND 256 AND char_length(source_version) BETWEEN 1 AND 256),
      CONSTRAINT a_chunk_number_is_bounded CHECK (chunk_no BETWEEN 0 AND 100000),
      CONSTRAINT a_chunk_model_is_a_name CHECK (model ~ '^[A-Za-z0-9._:/-]{1,128}$'),
      CONSTRAINT a_chunk_vector_has_its_dimensions CHECK (dims BETWEEN 1 AND 8192 AND
        octet_length(vector) = 4 * dims),
      CONSTRAINT a_chunk_text_digest_is_sha256 CHECK (text_digest ~ '^[0-9a-f]{64}$'),
      CONSTRAINT a_chunk_project_is_an_opaque_identifier CHECK (project_id IS NULL OR
        project_id ~ '^prj_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_chunk_locator_is_an_object CHECK (locator IS NULL OR
        jsonb_typeof(locator) = 'object'),
      CONSTRAINT a_chunk_chunking_version_is_a_name CHECK (chunking_version ~
        '^[a-z0-9_]{1,64}$')
    )
    """

_INDEX_NAME: Final = "embedding_chunks_by_prefilter"
_INDEX_DDL: Final = """
    CREATE INDEX embedding_chunks_by_prefilter ON knowledge.embedding_chunks
      (principal_id, source_kind, project_id, item_time)
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_TABLE_DDL)
    op.execute(_INDEX_DDL)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"DROP INDEX {SCHEMA}.{_INDEX_NAME}")
    op.execute(f"DROP TABLE {SCHEMA}.embedding_chunks RESTRICT")
