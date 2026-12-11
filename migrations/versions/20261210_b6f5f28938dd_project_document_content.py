"""Project Document Intelligence: native CONTENT admission and source-located evidence (WP-PDI-2).

Revision ID: b6f5f28938dd
Revises: c4e8a2f61b93
Create Date: 2026-12-10

The one additive revision of WP-PDI-2 (PDI-PLAT-07, 08), on the sole head
`c4e8a2f61b93` (WP-ELR-3a). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision and leaves
   the database at `c4e8a2f61b93`;
2. widens the WP-PDI-1 kind and publication-id CHECKs to admit `content` and
   `cnt_` ids, by restating each named constraint (drop, then add with the new
   frozen literal): a CONTENT admission, like an ENRICHMENT one, names its exact
   capture INDEX as its dependency;
3. adds a UNIQUE key on `project_document_observations` that includes the
   source eTag, so a content object and the content projection can name the
   exact observed source *version* through a composite foreign key;
4. creates `project_document_content_objects` -- one immutable content object
   per (Principal, project, `version_key`): the full identity, the extraction
   variant (profile, extractor version), provenance (source SHA-256, verified
   time, link, modalities, inspected/total units, gaps, coverage, model and
   prompt versions), the metadata/passages/classification digests, and a
   foreign key on the exact capture-INDEX observation of its source version;
5. creates `project_document_content_passages` -- each captured passage as
   published (ordinal, exact locator and text), the locator unique per object;
6. creates `project_document_content_observations` -- the optional structured
   classification rows, each tied to its exact passage (or explicitly to none)
   and labelled `captured`, `advisory`, `derived`, `inferred` or `unknown`;
7. creates `project_document_content_deltas` -- every delta row exactly as
   published (its origin), with its resolved object;
8. creates `project_document_content_chain` -- the applied linear chain: one
   position per admitted CONTENT generation and its predecessor;
9. creates `project_document_content_states` -- the latest record per object
   (`valid` / `invalidated`), each a foreign key on the exact delta row that set
   it;
10. creates `project_document_content_checkpoints` and
    `project_document_content_checkpoint_states` -- the compact native replay
    checkpoint of that fold at a chain position, with its digest;
11. creates `project_document_content_current` -- the current content
    projection: valid objects whose exact source version is the active INDEX's
    observation of a current live file, every variant with a deterministic
    `selected` one per item (a partial unique index);
12. creates `project_document_content_withheld` -- items a producer invalidation
    withheld (`access_revoked`, `out_of_scope`, `removed`): sticky, excluded from
    current and historical reads (WP-PDI-2 corrective cycle 1).

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose (WP-PDI-3), no `GRANT`, no backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any CONTENT admission or enabled CONTENT kind exists. Otherwise
it removes the disabled, never-admitted CONTENT kind states and their empty
heads (configuration rows only), drops the new tables and the observation key,
and restores the WP-PDI-1 CHECKs.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "b6f5f28938dd"
down_revision: str | None = "c4e8a2f61b93"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLES: Final = (
    "project_document_content_withheld",
    "project_document_content_current",
    "project_document_content_checkpoint_states",
    "project_document_content_checkpoints",
    "project_document_content_states",
    "project_document_content_chain",
    "project_document_content_deltas",
    "project_document_content_observations",
    "project_document_content_passages",
    "project_document_content_objects",
)
_EXISTING: Final = (
    "project_document_admissions",
    "project_document_heads",
    "project_document_kind_states",
    "project_document_observations",
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_SHA: Final = "'^[0-9a-f]{64}$'"
_VERSION_KEY: Final = "'^v_[0-9a-f]{64}$'"
_SIDE: Final = "library_side IN ('Precon', 'Shared', 'Team')"
_COVERAGE: Final = "('complete_for_profile', 'metadata_only', 'partial', 'unavailable')"
_IDENTITY: Final = (
    "char_length(drive_id) BETWEEN 1 AND 256 AND char_length(item_id) BETWEEN 1 AND 256 AND "
    "char_length(source_etag) BETWEEN 1 AND 512"
)

#: (table, constraint, WP-PDI-1 definition, WP-PDI-2 definition). Frozen literals.
_WIDENED: Final = (
    (
        "project_document_kind_states",
        "a_pdi_kind_state_kind_is_known",
        "CHECK (kind IN ('enrichment', 'index'))",
        "CHECK (kind IN ('content', 'enrichment', 'index'))",
    ),
    (
        "project_document_kind_states",
        "a_pdi_pointer_publication_is_an_id",
        "CHECK (pointer_publication_id IS NULL OR pointer_publication_id ~ "
        "'^(enr|idx)_[0-9a-f]{64}$')",
        "CHECK (pointer_publication_id IS NULL OR pointer_publication_id ~ "
        "'^(cnt|enr|idx)_[0-9a-f]{64}$')",
    ),
    (
        "project_document_kind_states",
        "a_pdi_failure_publication_is_an_id",
        "CHECK (failure_publication_id IS NULL OR failure_publication_id ~ "
        "'^(enr|idx)_[0-9a-f]{64}$')",
        "CHECK (failure_publication_id IS NULL OR failure_publication_id ~ "
        "'^(cnt|enr|idx)_[0-9a-f]{64}$')",
    ),
    (
        "project_document_admissions",
        "a_pdi_admission_kind_is_known",
        "CHECK (kind IN ('enrichment', 'index'))",
        "CHECK (kind IN ('content', 'enrichment', 'index'))",
    ),
    (
        "project_document_admissions",
        "a_pdi_admission_publication_matches_its_kind",
        "CHECK (publication_id ~ '^(enr|idx)_[0-9a-f]{64}$' AND (kind = 'index') = "
        "(publication_id LIKE 'idx\\_%'))",
        "CHECK (publication_id ~ '^(cnt|enr|idx)_[0-9a-f]{64}$' AND (kind = 'index') = "
        "(publication_id LIKE 'idx\\_%') AND (kind = 'enrichment') = (publication_id LIKE "
        "'enr\\_%') AND (kind = 'content') = (publication_id LIKE 'cnt\\_%'))",
    ),
    (
        "project_document_admissions",
        "a_pdi_admission_previous_is_a_same_kind_id",
        "CHECK (previous_publication_id IS NULL OR (pointer_path IS NOT NULL AND "
        "previous_publication_id ~ '^(enr|idx)_[0-9a-f]{64}$' AND left(previous_publication_id, "
        "4) = left(publication_id, 4)))",
        "CHECK (previous_publication_id IS NULL OR (pointer_path IS NOT NULL AND "
        "previous_publication_id ~ '^(cnt|enr|idx)_[0-9a-f]{64}$' AND "
        "left(previous_publication_id, 4) = left(publication_id, 4)))",
    ),
    (
        "project_document_admissions",
        "a_pdi_admission_dependency_matches_its_kind",
        "CHECK ((kind = 'enrichment') = (dependency_publication_id IS NOT NULL) AND "
        "(dependency_publication_id IS NULL) = (dependency_admission_id IS NULL) AND "
        "(dependency_publication_id IS NULL OR dependency_publication_id ~ "
        "'^idx_[0-9a-f]{64}$'))",
        "CHECK ((kind IN ('content', 'enrichment')) = (dependency_publication_id IS NOT NULL) "
        "AND (dependency_publication_id IS NULL) = (dependency_admission_id IS NULL) AND "
        "(dependency_publication_id IS NULL OR dependency_publication_id ~ "
        "'^idx_[0-9a-f]{64}$'))",
    ),
    (
        "project_document_heads",
        "a_pdi_head_kind_is_known",
        "CHECK (kind IN ('enrichment', 'index'))",
        "CHECK (kind IN ('content', 'enrichment', 'index'))",
    ),
)

_OBSERVATION_VERSION_KEY: Final = (
    "ALTER TABLE knowledge.project_document_observations ADD CONSTRAINT "
    "project_document_observations_version_is_unique UNIQUE (principal_id, project_id, "
    "admission_id, drive_id, item_id, source_etag)"
)

_OBJECTS: Final = f"""
    CREATE TABLE knowledge.project_document_content_objects (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      version_key TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      capture_index_admission_id TEXT NOT NULL,
      library_side TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      source_sha256 TEXT NOT NULL,
      metadata_path TEXT NOT NULL,
      metadata_sha256 TEXT NOT NULL,
      metadata_bytes INTEGER NOT NULL,
      payload_sha256 TEXT NOT NULL,
      passages_sha256 TEXT NOT NULL,
      passages_bytes BIGINT NOT NULL,
      passage_count INTEGER NOT NULL,
      classification_sha256 TEXT,
      classification_bytes INTEGER,
      classification_method TEXT,
      classification_confidence TEXT,
      classification_summary TEXT,
      extraction_profile TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      modalities JSONB NOT NULL,
      coverage TEXT NOT NULL,
      inspected_units INTEGER,
      total_units INTEGER,
      gaps JSONB NOT NULL,
      source_verified_utc TIMESTAMP WITH TIME ZONE NOT NULL,
      source_web_url TEXT,
      model_version TEXT,
      prompt_version TEXT,
      admitted_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_objects_pkey PRIMARY KEY (principal_id, project_id,
        version_key),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_object_key_is_a_version_key CHECK (version_key ~ {_VERSION_KEY}),
      CONSTRAINT a_pdi_content_object_identity_is_bounded CHECK ({_IDENTITY} AND {_SIDE}),
      CONSTRAINT a_pdi_content_object_digests_are_sha256 CHECK (source_sha256 ~ {_SHA} AND
        metadata_sha256 ~ {_SHA} AND payload_sha256 ~ {_SHA} AND passages_sha256 ~ {_SHA} AND
        (classification_sha256 IS NULL OR classification_sha256 ~ {_SHA})),
      CONSTRAINT a_pdi_content_object_metadata_path_is_its_folder CHECK (metadata_path LIKE
        'CONTENT/LIBRARIES/' || library_side || '/%/' || version_key || '/metadata.json' AND
        char_length(metadata_path) <= 1024),
      CONSTRAINT a_pdi_content_object_sizes_are_bounded CHECK (metadata_bytes BETWEEN 1 AND
        1048576 AND passages_bytes BETWEEN 0 AND 1073741824 AND passage_count BETWEEN 0 AND
        1000000 AND (inspected_units IS NULL OR inspected_units >= 0) AND (total_units IS NULL OR
        total_units >= 0)),
      CONSTRAINT a_pdi_content_object_classification_is_whole CHECK ((classification_sha256 IS
        NULL) = (classification_bytes IS NULL) AND (classification_sha256 IS NULL) =
        (classification_method IS NULL) AND (classification_sha256 IS NULL) =
        (classification_summary IS NULL) AND (classification_method IS NULL OR
        classification_method IN ('content_llm', 'path_fallback', 'unresolved')) AND
        (classification_confidence IS NULL OR classification_confidence IN ('high', 'low',
        'medium')) AND (classification_summary IS NULL OR char_length(classification_summary) <=
        500)),
      CONSTRAINT a_pdi_content_object_coverage_is_known CHECK (coverage IN {_COVERAGE}),
      CONSTRAINT a_pdi_content_object_text_is_bounded CHECK (char_length(extraction_profile) <=
        256 AND char_length(extractor_version) <= 256 AND (source_web_url IS NULL OR
        char_length(source_web_url) <= 8192) AND (model_version IS NULL OR
        char_length(model_version) <= 256) AND (prompt_version IS NULL OR
        char_length(prompt_version) <= 256)),
      CONSTRAINT a_pdi_content_object_json_is_shaped CHECK (jsonb_typeof(modalities) = 'array'
        AND jsonb_typeof(gaps) = 'array'),
      CONSTRAINT a_pdi_content_object_belongs_to_its_admission FOREIGN KEY (principal_id,
        project_id, admission_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_content_object_is_an_observed_source_version FOREIGN KEY (principal_id,
        project_id, capture_index_admission_id, drive_id, item_id, source_etag) REFERENCES
        knowledge.project_document_observations (principal_id, project_id, admission_id,
        drive_id, item_id, source_etag) ON DELETE RESTRICT
    )
    """

_OBJECTS_INDEX: Final = """
    CREATE INDEX project_document_content_objects_by_version ON
      knowledge.project_document_content_objects (principal_id, project_id, drive_id, item_id,
      source_etag)
    """

_PASSAGES: Final = f"""
    CREATE TABLE knowledge.project_document_content_passages (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      version_key TEXT NOT NULL,
      ordinal INTEGER NOT NULL,
      locator TEXT NOT NULL,
      text TEXT NOT NULL,
      extraction_method TEXT NOT NULL,
      coverage TEXT NOT NULL,
      CONSTRAINT project_document_content_passages_pkey PRIMARY KEY (principal_id, project_id,
        version_key, ordinal),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_passage_is_bounded CHECK (ordinal BETWEEN 1 AND 1000000 AND
        char_length(locator) BETWEEN 1 AND 300 AND char_length(text) BETWEEN 1 AND 20000 AND
        char_length(extraction_method) BETWEEN 1 AND 256),
      CONSTRAINT a_pdi_passage_coverage_is_known CHECK (coverage IN {_COVERAGE}),
      CONSTRAINT one_pdi_passage_per_locator UNIQUE (principal_id, project_id, version_key,
        locator),
      CONSTRAINT a_pdi_passage_belongs_to_its_object FOREIGN KEY (principal_id, project_id,
        version_key) REFERENCES knowledge.project_document_content_objects (principal_id,
        project_id, version_key) ON DELETE RESTRICT
    )
    """

_OBSERVATIONS: Final = f"""
    CREATE TABLE knowledge.project_document_content_observations (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      version_key TEXT NOT NULL,
      row_no INTEGER NOT NULL,
      kind TEXT NOT NULL,
      field TEXT NOT NULL,
      value TEXT NOT NULL,
      status TEXT NOT NULL,
      evidence_label TEXT NOT NULL,
      locator TEXT,
      quote TEXT,
      passage_ordinal INTEGER,
      quote_in_passage BOOLEAN,
      classification_sha256 TEXT NOT NULL,
      CONSTRAINT project_document_content_observations_pkey PRIMARY KEY (principal_id,
        project_id, version_key, row_no),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_observation_kind_is_known CHECK (kind IN ('observation',
        'primary_role', 'secondary_role')),
      CONSTRAINT a_pdi_content_observation_status_is_known CHECK (status IN ('advisory',
        'inferred', 'observed', 'unknown')),
      CONSTRAINT a_pdi_content_observation_label_is_known CHECK (evidence_label IN ('advisory',
        'captured', 'derived', 'inferred', 'unknown')),
      CONSTRAINT a_pdi_content_observation_evidence_is_whole CHECK ((locator IS NULL) = (quote IS
        NULL) AND (locator IS NULL) = (passage_ordinal IS NULL) AND (locator IS NULL) =
        (quote_in_passage IS NULL)),
      CONSTRAINT a_pdi_content_observation_is_bounded CHECK (row_no BETWEEN 1 AND 10000 AND
        char_length(field) <= 256 AND char_length(value) <= 20000 AND (locator IS NULL OR
        char_length(locator) BETWEEN 1 AND 300) AND (quote IS NULL OR char_length(quote) BETWEEN
        1 AND 20000) AND classification_sha256 ~ {_SHA}),
      CONSTRAINT a_pdi_content_observation_belongs_to_its_object FOREIGN KEY (principal_id,
        project_id, version_key) REFERENCES knowledge.project_document_content_objects
        (principal_id, project_id, version_key) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_content_observation_cites_its_passage FOREIGN KEY (principal_id,
        project_id, version_key, passage_ordinal) REFERENCES
        knowledge.project_document_content_passages (principal_id, project_id, version_key,
        ordinal) ON DELETE RESTRICT
    )
    """

_DELTAS: Final = f"""
    CREATE TABLE knowledge.project_document_content_deltas (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      row_no INTEGER NOT NULL,
      operation TEXT NOT NULL,
      library_side TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      metadata_path TEXT,
      metadata_sha256 TEXT,
      reason TEXT,
      version_key TEXT,
      CONSTRAINT project_document_content_deltas_pkey PRIMARY KEY (principal_id, project_id,
        admission_id, row_no),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_delta_operation_is_known CHECK (operation IN ('invalidate',
        'upsert')),
      CONSTRAINT a_pdi_content_delta_identity_is_bounded CHECK ({_IDENTITY} AND {_SIDE} AND
        row_no BETWEEN 1 AND 1000000),
      CONSTRAINT a_pdi_content_delta_names_its_object CHECK ((metadata_path IS NULL) =
        (metadata_sha256 IS NULL) AND (metadata_path IS NULL) = (version_key IS NULL) AND
        (operation = 'invalidate' OR version_key IS NOT NULL) AND (operation = 'upsert' OR reason
        IS NOT NULL) AND (metadata_sha256 IS NULL OR metadata_sha256 ~ {_SHA}) AND
        (metadata_path IS NULL OR char_length(metadata_path) <= 1024) AND (reason IS NULL OR
        char_length(reason) <= 512)),
      CONSTRAINT a_pdi_content_delta_belongs_to_its_admission FOREIGN KEY (principal_id,
        project_id, admission_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_content_delta_object_is_scoped FOREIGN KEY (principal_id, project_id,
        version_key) REFERENCES knowledge.project_document_content_objects (principal_id,
        project_id, version_key) ON DELETE RESTRICT
    )
    """

_CHAIN: Final = f"""
    CREATE TABLE knowledge.project_document_content_chain (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      publication_id TEXT NOT NULL,
      position INTEGER NOT NULL,
      predecessor_admission_id TEXT,
      applied_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_chain_pkey PRIMARY KEY (principal_id, project_id,
        admission_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_chain_link_is_content CHECK (publication_id ~ '^cnt_[0-9a-f]{{64}}$'),
      CONSTRAINT a_pdi_chain_position_is_linear CHECK (position BETWEEN 1 AND 100000000 AND
        (position = 1) = (predecessor_admission_id IS NULL)),
      CONSTRAINT one_pdi_chain_link_per_position UNIQUE (principal_id, project_id, position),
      CONSTRAINT one_pdi_chain_successor_per_link UNIQUE (principal_id, project_id,
        predecessor_admission_id),
      CONSTRAINT a_pdi_chain_link_is_its_admission FOREIGN KEY (principal_id, project_id,
        admission_id, publication_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id, publication_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_chain_predecessor_is_a_link FOREIGN KEY (principal_id, project_id,
        predecessor_admission_id) REFERENCES knowledge.project_document_content_chain
        (principal_id, project_id, admission_id) ON DELETE RESTRICT
    )
    """

_STATE_COLUMNS: Final = """
      status TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      row_no INTEGER NOT NULL,
      reason TEXT,"""

_STATE_CHECK: Final = """CHECK (status IN ('invalidated', 'valid') AND (status = 'valid' OR
        reason IS NOT NULL) AND (reason IS NULL OR char_length(reason) <= 512))"""

_STATES: Final = f"""
    CREATE TABLE knowledge.project_document_content_states (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      version_key TEXT NOT NULL,{_STATE_COLUMNS}
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_states_pkey PRIMARY KEY (principal_id, project_id,
        version_key),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_state_is_known {_STATE_CHECK},
      CONSTRAINT a_pdi_content_state_is_an_object FOREIGN KEY (principal_id, project_id,
        version_key) REFERENCES knowledge.project_document_content_objects (principal_id,
        project_id, version_key) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_content_state_names_its_delta_row FOREIGN KEY (principal_id, project_id,
        admission_id, row_no) REFERENCES knowledge.project_document_content_deltas
        (principal_id, project_id, admission_id, row_no) ON DELETE RESTRICT
    )
    """

_WITHHELD: Final = f"""
    CREATE TABLE knowledge.project_document_content_withheld (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      withholding TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      row_no INTEGER NOT NULL,
      withheld_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_withheld_pkey PRIMARY KEY (principal_id, project_id,
        drive_id, item_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_withholding_is_known CHECK (withholding IN ('access_revoked',
        'out_of_scope', 'removed') AND char_length(drive_id) BETWEEN 1 AND 256 AND
        char_length(item_id) BETWEEN 1 AND 256),
      CONSTRAINT a_pdi_content_withholding_names_its_delta_row FOREIGN KEY (principal_id,
        project_id, admission_id, row_no) REFERENCES knowledge.project_document_content_deltas
        (principal_id, project_id, admission_id, row_no) ON DELETE RESTRICT
    )
    """

_CHECKPOINTS: Final = f"""
    CREATE TABLE knowledge.project_document_content_checkpoints (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      position INTEGER NOT NULL,
      object_count INTEGER NOT NULL,
      state_sha256 TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_content_checkpoints_pkey PRIMARY KEY (principal_id,
        project_id, admission_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_checkpoint_is_bounded CHECK (position >= 1 AND object_count >= 0 AND
        state_sha256 ~ {_SHA}),
      CONSTRAINT a_pdi_checkpoint_is_a_chain_link FOREIGN KEY (principal_id, project_id,
        admission_id) REFERENCES knowledge.project_document_content_chain (principal_id,
        project_id, admission_id) ON DELETE RESTRICT
    )
    """

_CHECKPOINT_STATES: Final = f"""
    CREATE TABLE knowledge.project_document_content_checkpoint_states (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      checkpoint_admission_id TEXT NOT NULL,
      version_key TEXT NOT NULL,{_STATE_COLUMNS}
      CONSTRAINT project_document_content_checkpoint_states_pkey PRIMARY KEY (principal_id,
        project_id, checkpoint_admission_id, version_key),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_checkpoint_state_is_known {_STATE_CHECK},
      CONSTRAINT a_pdi_checkpoint_state_belongs_to_its_checkpoint FOREIGN KEY (principal_id,
        project_id, checkpoint_admission_id) REFERENCES
        knowledge.project_document_content_checkpoints (principal_id, project_id, admission_id)
        ON DELETE RESTRICT,
      CONSTRAINT a_pdi_checkpoint_state_is_an_object FOREIGN KEY (principal_id, project_id,
        version_key) REFERENCES knowledge.project_document_content_objects (principal_id,
        project_id, version_key) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_checkpoint_state_names_its_delta_row FOREIGN KEY (principal_id,
        project_id, admission_id, row_no) REFERENCES knowledge.project_document_content_deltas
        (principal_id, project_id, admission_id, row_no) ON DELETE RESTRICT
    )
    """

_CURRENT: Final = f"""
    CREATE TABLE knowledge.project_document_content_current (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      version_key TEXT NOT NULL,
      library_side TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      extraction_profile TEXT NOT NULL,
      extractor_version TEXT NOT NULL,
      coverage TEXT NOT NULL,
      variant_rank INTEGER NOT NULL,
      selected BOOLEAN NOT NULL,
      index_admission_id TEXT NOT NULL,
      index_publication_id TEXT NOT NULL,
      content_admission_id TEXT NOT NULL,
      content_publication_id TEXT NOT NULL,
      CONSTRAINT project_document_content_current_pkey PRIMARY KEY (principal_id, project_id,
        drive_id, item_id, version_key),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_content_current_is_bounded CHECK ({_IDENTITY} AND {_SIDE} AND
        variant_rank >= 1 AND selected = (variant_rank = 1) AND coverage IN {_COVERAGE} AND
        index_publication_id ~ '^idx_[0-9a-f]{{64}}$' AND content_publication_id ~
        '^cnt_[0-9a-f]{{64}}$'),
      CONSTRAINT a_pdi_content_current_is_the_observed_version FOREIGN KEY (principal_id,
        project_id, index_admission_id, drive_id, item_id, source_etag) REFERENCES
        knowledge.project_document_observations (principal_id, project_id, admission_id,
        drive_id, item_id, source_etag) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_content_current_index_is_its_admission FOREIGN KEY (principal_id,
        project_id, index_admission_id, index_publication_id) REFERENCES
        knowledge.project_document_admissions (principal_id, project_id, admission_id,
        publication_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_content_current_is_an_object FOREIGN KEY (principal_id, project_id,
        version_key) REFERENCES knowledge.project_document_content_objects (principal_id,
        project_id, version_key) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_content_current_content_is_its_admission FOREIGN KEY (principal_id,
        project_id, content_admission_id, content_publication_id) REFERENCES
        knowledge.project_document_admissions (principal_id, project_id, admission_id,
        publication_id) ON DELETE RESTRICT
    )
    """

_CURRENT_INDEXES: Final = (
    "CREATE UNIQUE INDEX one_pdi_selected_content_variant_per_item ON "
    "knowledge.project_document_content_current (principal_id, project_id, drive_id, item_id) "
    "WHERE selected",
)

_LOCK_ALL: Final = (
    "LOCK TABLE "
    + ", ".join(f"knowledge.{t}" for t in (*_TABLES, *_EXISTING))
    + " IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while any CONTENT admission or enabled CONTENT kind exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_admissions WHERE kind = 'content')
         OR EXISTS (SELECT 1 FROM knowledge.project_document_kind_states
                    WHERE kind = 'content' AND enabled)
         OR EXISTS (SELECT 1 FROM knowledge.project_document_content_objects) THEN
        RAISE EXCEPTION
          'project document content admissions exist; refusing to downgrade b6f5f28938dd'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """

#: Configuration rows only: a disabled, never-admitted CONTENT kind and its empty head.
_REMOVE_CONTENT_KINDS: Final = (
    "DELETE FROM knowledge.project_document_heads WHERE kind = 'content' AND "
    "active_admission_id IS NULL AND previous_admission_id IS NULL",
    "DELETE FROM knowledge.project_document_kind_states WHERE kind = 'content'",
)


def _restate(table: str, name: str, definition: str) -> None:
    op.execute(f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {name}")
    op.execute(f"ALTER TABLE knowledge.{table} ADD CONSTRAINT {name} {definition}")


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for table, name, _, widened in _WIDENED:
        _restate(table, name, widened)
    op.execute(_OBSERVATION_VERSION_KEY)
    op.execute(_OBJECTS)
    op.execute(_OBJECTS_INDEX)
    op.execute(_PASSAGES)
    op.execute(_OBSERVATIONS)
    op.execute(_DELTAS)
    op.execute(_CHAIN)
    op.execute(_STATES)
    op.execute(_WITHHELD)
    op.execute(_CHECKPOINTS)
    op.execute(_CHECKPOINT_STATES)
    op.execute(_CURRENT)
    for statement in _CURRENT_INDEXES:
        op.execute(statement)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_ALL)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE knowledge.{table} RESTRICT")
    op.execute(
        "ALTER TABLE knowledge.project_document_observations DROP CONSTRAINT "
        "project_document_observations_version_is_unique"
    )
    for statement in _REMOVE_CONTENT_KINDS:
        op.execute(statement)
    for table, name, original, _ in _WIDENED:
        _restate(table, name, original)
