"""Project Document Intelligence: native INDEX and ENRICHMENT admission catalog (WP-PDI-1).

Revision ID: 02b6d8252972
Revises: b5d9f3a7c218
Create Date: 2026-12-10

The one additive revision of WP-PDI-1 (PDI-PLAT-01, 03-06), on the sole head
`b5d9f3a7c218` (WP-RMNT-2). It creates eight `knowledge.project_document_*`
tables and alters no existing table. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `b5d9f3a7c218`;
2. creates `project_document_registrations` -- one consumer registration per
   (Principal, project): the workspace alias, the project root, the registry
   path, revision, SHA-256 and file version. The project is a composite foreign
   key on `projects (project_id, principal_id)`, so a registration can only name
   a project its Principal owns;
3. creates `project_document_kind_states` -- per registration and publication
   kind, the enablement switch and the durable poll, retry and failure state.
   This is not the catalog: no row here is read to choose a generation;
4. creates `project_document_admissions` -- one validated immutable generation
   per (Principal, project, kind, publication id) (UNIQUE): the pointer and
   envelope references, the pointer's declared `previous_publication_id`
   (recorded, same kind), the registry digest, the dependency (for ENRICHMENT, a
   scoped foreign key on the exact INDEX admission), the predecessor, source and
   coverage states, timestamps, artifact descriptors and validated counts, and
   the state `active`, `historical` or `dependency_only`;
5. creates `project_document_heads` -- the one row per (Principal, project,
   kind) current reads use. Its admission and publication ids are one composite
   foreign key on the admission, so they can never disagree;
6. creates `project_document_observations` -- one INDEX row as published, per
   admission and `(drive_id, item_id)`, immutable, with the file eTag conflict
   flag;
7. creates `project_document_items` -- stable source identity per
   `(drive_id, item_id)` with its presence (closed set) and the observation it
   was last seen in;
8. creates `project_document_enrichment_rows` -- one ENRICHMENT row as
   published (the 12 fields raw), its dependency join and its derived current
   join, the latter keyed to the INDEX admission it was computed against;
9. creates `project_document_current` -- the searchable current projection of
   live files with their current eligible enrichment, a generated `simple`
   `tsvector` (name A, path B, classification terms C), a GIN index and the
   structured indexes. Composite foreign keys tie each row to its exact
   observation and enrichment row.

`kind` admits `index` and `enrichment`; WP-PDI-2 widens the CHECKs for
`content` by restating them. Every closed set is a frozen literal and this
revision imports nothing from the live domain. No capability or purpose is added
(WP-PDI-3), no `GRANT`, no `REVOKE`, no backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any registration exists (every other row hangs off one).
Otherwise it drops the eight tables.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "02b6d8252972"
down_revision: str | None = "b5d9f3a7c218"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLES: Final = (
    "project_document_current",
    "project_document_enrichment_rows",
    "project_document_items",
    "project_document_heads",
    "project_document_observations",
    "project_document_admissions",
    "project_document_kind_states",
    "project_document_registrations",
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_KIND: Final = "CHECK (kind IN ('enrichment', 'index'))"
_SHA: Final = "'^[0-9a-f]{64}$'"
_VERSION: Final = "'^fv1_[0-9a-f]{64}$'"
_PUBLICATION: Final = "'^(enr|idx)_[0-9a-f]{64}$'"
_ADMISSION: Final = "'^pdadm_[A-Za-z0-9]{8,64}$'"
_JOINS: Final = (
    "('current_content', 'current_path_fallback', 'invalid', 'orphaned_unmatched', 'stale', "
    "'unresolved')"
)

_REGISTRATIONS: Final = f"""
    CREATE TABLE knowledge.project_document_registrations (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      project_number TEXT NOT NULL,
      folder_code TEXT NOT NULL,
      workspace_id TEXT NOT NULL,
      project_root TEXT NOT NULL,
      registry_path TEXT NOT NULL,
      registry_revision TEXT NOT NULL,
      registry_sha256 TEXT NOT NULL,
      registry_version TEXT NOT NULL,
      registered_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_registrations_pkey PRIMARY KEY (principal_id, project_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_registration_project_number_is_known CHECK (project_number ~
        '^[A-Z][0-9]{{6}}$'),
      CONSTRAINT a_pdi_registration_folder_code_is_known CHECK (folder_code ~
        '^[A-Z0-9]{{1,32}}$'),
      CONSTRAINT a_pdi_registration_workspace_is_an_alias CHECK (workspace_id ~
        '^[a-z][a-z0-9_]{{0,63}}$'),
      CONSTRAINT a_pdi_registration_root_is_relative CHECK (char_length(project_root) BETWEEN 1
        AND 1024 AND project_root !~ '^/' AND project_root !~ '\\\\' AND project_root !~
        '(^|/)\\.{{0,2}}(/|$)'),
      CONSTRAINT a_pdi_registration_registry_is_at_its_root CHECK (registry_path = project_root
        || '/registry.json'),
      CONSTRAINT a_pdi_registration_revision_is_semantic CHECK (registry_revision ~
        '^[0-9]+\\.[0-9]+\\.[0-9]+$'),
      CONSTRAINT a_pdi_registration_registry_digest_is_sha256 CHECK (registry_sha256 ~ {_SHA}),
      CONSTRAINT a_pdi_registration_registry_version_is_a_token CHECK (registry_version ~
        {_VERSION}),
      CONSTRAINT one_pdi_registration_per_root UNIQUE (principal_id, workspace_id, project_root),
      CONSTRAINT a_pdi_registration_names_a_project_of_its_principal FOREIGN KEY (project_id,
        principal_id) REFERENCES knowledge.projects (project_id, principal_id) ON DELETE RESTRICT
    )
    """

_KIND_STATES: Final = f"""
    CREATE TABLE knowledge.project_document_kind_states (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      kind TEXT NOT NULL,
      enabled BOOLEAN NOT NULL,
      pointer_state TEXT NOT NULL,
      pointer_version TEXT,
      pointer_size BIGINT,
      pointer_sha256 TEXT,
      pointer_publication_id TEXT,
      observed_at TIMESTAMP WITH TIME ZONE,
      pending_reason TEXT,
      attempts INTEGER NOT NULL,
      last_attempt_at TIMESTAMP WITH TIME ZONE,
      last_success_at TIMESTAMP WITH TIME ZONE,
      last_failure_at TIMESTAMP WITH TIME ZONE,
      failure_code TEXT,
      failure_publication_id TEXT,
      failure_pointer_version TEXT,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_kind_states_pkey PRIMARY KEY (principal_id, project_id, kind),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_kind_state_kind_is_known {_KIND},
      CONSTRAINT a_pdi_pointer_state_is_known CHECK (pointer_state IN ('changing', 'invalid',
        'not_published', 'observed', 'unavailable', 'unobserved')),
      CONSTRAINT a_pdi_pointer_version_is_a_token CHECK (pointer_version IS NULL OR
        pointer_version ~ {_VERSION}),
      CONSTRAINT a_pdi_pointer_size_is_bounded CHECK (pointer_size IS NULL OR pointer_size
        BETWEEN 0 AND 1048576),
      CONSTRAINT a_pdi_pointer_digest_is_sha256 CHECK (pointer_sha256 IS NULL OR pointer_sha256
        ~ {_SHA}),
      CONSTRAINT a_pdi_pointer_publication_is_an_id CHECK (pointer_publication_id IS NULL OR
        pointer_publication_id ~ {_PUBLICATION}),
      CONSTRAINT a_pdi_pending_reason_is_known CHECK (pending_reason IS NULL OR pending_reason IN
        ('pointer_advanced', 'superseded')),
      CONSTRAINT a_pdi_attempt_count_is_bounded CHECK (attempts BETWEEN 0 AND 1000000),
      CONSTRAINT a_pdi_failure_code_is_a_code CHECK (failure_code IS NULL OR failure_code ~
        '^[a-z][a-z0-9_]{{0,63}}$'),
      CONSTRAINT a_pdi_failure_names_its_time CHECK (failure_code IS NULL OR last_failure_at IS
        NOT NULL),
      CONSTRAINT a_pdi_failure_publication_is_an_id CHECK (failure_publication_id IS NULL OR
        failure_publication_id ~ {_PUBLICATION}),
      CONSTRAINT a_pdi_failure_pointer_is_a_token CHECK (failure_pointer_version IS NULL OR
        failure_pointer_version ~ {_VERSION}),
      CONSTRAINT a_pdi_kind_state_belongs_to_a_registration FOREIGN KEY (principal_id,
        project_id) REFERENCES knowledge.project_document_registrations (principal_id,
        project_id) ON DELETE RESTRICT
    )
    """

_ADMISSIONS: Final = f"""
    CREATE TABLE knowledge.project_document_admissions (
      admission_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      kind TEXT NOT NULL,
      publication_id TEXT NOT NULL,
      state TEXT NOT NULL,
      pointer_path TEXT,
      pointer_version TEXT,
      pointer_sha256 TEXT,
      committed_utc TIMESTAMP WITH TIME ZONE,
      previous_publication_id TEXT,
      envelope_path TEXT NOT NULL,
      envelope_sha256 TEXT NOT NULL,
      envelope_bytes INTEGER NOT NULL,
      registry_revision TEXT NOT NULL,
      registry_sha256 TEXT NOT NULL,
      dependency_publication_id TEXT,
      dependency_admission_id TEXT,
      predecessor_admission_id TEXT,
      source_state TEXT NOT NULL,
      source_manifest_sha256 TEXT,
      source_last_sync_et TEXT,
      coverage_state TEXT NOT NULL,
      source_observed_utc TIMESTAMP WITH TIME ZONE NOT NULL,
      created_utc TIMESTAMP WITH TIME ZONE NOT NULL,
      producer JSONB NOT NULL,
      libraries JSONB NOT NULL,
      artifacts JSONB NOT NULL,
      warnings JSONB NOT NULL,
      counts JSONB NOT NULL,
      item_count INTEGER NOT NULL,
      file_count INTEGER NOT NULL,
      folder_count INTEGER NOT NULL,
      row_count INTEGER NOT NULL,
      admitted_at TIMESTAMP WITH TIME ZONE NOT NULL,
      activated_at TIMESTAMP WITH TIME ZONE,
      retired_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT project_document_admissions_pkey PRIMARY KEY (admission_id),
      CONSTRAINT admission_id_is_an_opaque_identifier CHECK (admission_id ~ {_ADMISSION}),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_admission_kind_is_known {_KIND},
      CONSTRAINT a_pdi_admission_publication_matches_its_kind CHECK (publication_id ~
        {_PUBLICATION} AND (kind = 'index') = (publication_id LIKE 'idx\\_%')),
      CONSTRAINT a_pdi_admission_state_is_known CHECK (state IN ('active', 'dependency_only',
        'historical')),
      CONSTRAINT a_pdi_admission_pointer_is_whole CHECK ((pointer_path IS NULL) = (pointer_version
        IS NULL) AND (pointer_version IS NULL) = (pointer_sha256 IS NULL) AND (pointer_sha256 IS
        NULL) = (committed_utc IS NULL)),
      CONSTRAINT a_pdi_admission_previous_is_a_same_kind_id CHECK (previous_publication_id IS
        NULL OR (pointer_path IS NOT NULL AND previous_publication_id ~ {_PUBLICATION} AND
        left(previous_publication_id, 4) = left(publication_id, 4))),
      CONSTRAINT a_pdi_admission_pointer_is_a_token CHECK (pointer_version IS NULL OR
        pointer_version ~ {_VERSION}),
      CONSTRAINT a_pdi_admission_digests_are_sha256 CHECK (envelope_sha256 ~ {_SHA} AND
        registry_sha256 ~ {_SHA} AND (pointer_sha256 IS NULL OR pointer_sha256 ~ {_SHA}) AND
        (source_manifest_sha256 IS NULL OR source_manifest_sha256 ~ {_SHA})),
      CONSTRAINT a_pdi_admission_paths_are_bounded CHECK (char_length(envelope_path) BETWEEN 1
        AND 1024 AND (pointer_path IS NULL OR char_length(pointer_path) BETWEEN 1 AND 1024)),
      CONSTRAINT a_pdi_admission_dependency_matches_its_kind CHECK ((kind = 'enrichment') =
        (dependency_publication_id IS NOT NULL) AND (dependency_publication_id IS NULL) =
        (dependency_admission_id IS NULL) AND (dependency_publication_id IS NULL OR
        dependency_publication_id ~ '^idx_[0-9a-f]{{64}}$')),
      CONSTRAINT a_pdi_admission_activation_matches_its_state CHECK ((state = 'dependency_only')
        = (activated_at IS NULL) AND (state = 'historical') = (retired_at IS NOT NULL)),
      CONSTRAINT a_pdi_admission_source_state_is_eligible CHECK (source_state IN
        ('legacy_observed', 'verified_sharepoint_publication')),
      CONSTRAINT a_pdi_admission_coverage_is_known CHECK (coverage_state IN ('complete_snapshot',
        'incremental_delta', 'partial_snapshot')),
      CONSTRAINT a_pdi_admission_text_is_bounded CHECK (char_length(registry_revision) BETWEEN 1
        AND 64 AND (source_last_sync_et IS NULL OR char_length(source_last_sync_et) <= 200)),
      CONSTRAINT a_pdi_admission_json_is_shaped CHECK (jsonb_typeof(producer) = 'object' AND
        jsonb_typeof(libraries) = 'object' AND jsonb_typeof(artifacts) = 'array' AND
        jsonb_typeof(warnings) = 'array' AND jsonb_typeof(counts) = 'object'),
      CONSTRAINT a_pdi_admission_counts_are_bounded CHECK (envelope_bytes BETWEEN 1 AND 1048576
        AND item_count BETWEEN 0 AND 10000000 AND file_count BETWEEN 0 AND 10000000 AND
        folder_count BETWEEN 0 AND 10000000 AND row_count BETWEEN 0 AND 10000000),
      CONSTRAINT one_pdi_admission_per_publication UNIQUE (principal_id, project_id, kind,
        publication_id),
      CONSTRAINT project_document_admissions_scoped_is_unique UNIQUE (principal_id, project_id,
        admission_id),
      CONSTRAINT project_document_admissions_head_is_unique UNIQUE (principal_id, project_id,
        kind, admission_id, publication_id),
      CONSTRAINT project_document_admissions_publication_is_unique UNIQUE (principal_id,
        project_id, admission_id, publication_id),
      CONSTRAINT a_pdi_admission_belongs_to_a_registration FOREIGN KEY (principal_id, project_id)
        REFERENCES knowledge.project_document_registrations (principal_id, project_id)
        ON DELETE RESTRICT,
      CONSTRAINT a_pdi_admission_dependency_is_its_exact_index FOREIGN KEY (principal_id,
        project_id, dependency_admission_id, dependency_publication_id) REFERENCES
        knowledge.project_document_admissions (principal_id, project_id, admission_id,
        publication_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_admission_predecessor_is_scoped FOREIGN KEY (principal_id, project_id,
        predecessor_admission_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id) ON DELETE RESTRICT
    )
    """

_HEADS: Final = f"""
    CREATE TABLE knowledge.project_document_heads (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      kind TEXT NOT NULL,
      active_admission_id TEXT,
      active_publication_id TEXT,
      previous_admission_id TEXT,
      activated_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT project_document_heads_pkey PRIMARY KEY (principal_id, project_id, kind),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_head_kind_is_known {_KIND},
      CONSTRAINT a_pdi_head_is_whole CHECK ((active_admission_id IS NULL) = (active_publication_id
        IS NULL) AND (active_admission_id IS NULL) = (activated_at IS NULL)),
      CONSTRAINT a_pdi_head_belongs_to_a_kind_state FOREIGN KEY (principal_id, project_id, kind)
        REFERENCES knowledge.project_document_kind_states (principal_id, project_id, kind)
        ON DELETE RESTRICT,
      CONSTRAINT a_pdi_head_names_its_exact_admission FOREIGN KEY (principal_id, project_id, kind,
        active_admission_id, active_publication_id) REFERENCES
        knowledge.project_document_admissions (principal_id, project_id, kind, admission_id,
        publication_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_head_previous_is_scoped FOREIGN KEY (principal_id, project_id,
        previous_admission_id) REFERENCES knowledge.project_document_admissions (principal_id,
        project_id, admission_id) ON DELETE RESTRICT
    )
    """

_TEXT_BOUNDS: Final = """
      CONSTRAINT {name} CHECK (char_length(drive_id) BETWEEN 1 AND 256 AND
        char_length(item_id) BETWEEN 1 AND 256 AND library_side IN ('Precon', 'Shared', 'Team')
        AND row_no BETWEEN 1 AND 10000000)"""

_OBSERVATIONS: Final = f"""
    CREATE TABLE knowledge.project_document_observations (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      library_side TEXT NOT NULL,
      row_no INTEGER NOT NULL,
      item_kind TEXT NOT NULL,
      match_status TEXT NOT NULL,
      tree_path TEXT NOT NULL,
      sharepoint_path TEXT NOT NULL,
      item_name TEXT NOT NULL,
      web_url TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      last_modified_utc TEXT NOT NULL,
      last_modified_by TEXT NOT NULL,
      size_bytes TEXT NOT NULL,
      first_seen_utc TEXT NOT NULL,
      last_changed_utc TEXT NOT NULL,
      last_change_type TEXT NOT NULL,
      etag_conflict BOOLEAN NOT NULL,
      CONSTRAINT project_document_observations_pkey PRIMARY KEY (principal_id, project_id,
        admission_id, drive_id, item_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      {_TEXT_BOUNDS.format(name="a_pdi_observation_identity_is_bounded").strip()},
      CONSTRAINT a_pdi_observation_kind_is_known CHECK (item_kind IN ('file', 'folder')),
      CONSTRAINT a_pdi_observation_text_is_bounded CHECK (char_length(match_status) <= 64 AND
        char_length(tree_path) BETWEEN 1 AND 8192 AND char_length(sharepoint_path) <= 8192 AND
        char_length(item_name) <= 2048 AND char_length(web_url) <= 8192 AND
        char_length(source_etag) <= 512 AND char_length(last_modified_utc) <= 64 AND
        char_length(last_modified_by) <= 512 AND char_length(size_bytes) <= 32 AND
        char_length(first_seen_utc) <= 64 AND char_length(last_changed_utc) <= 64 AND
        char_length(last_change_type) <= 64),
      CONSTRAINT a_pdi_observation_belongs_to_its_admission FOREIGN KEY (principal_id,
        project_id, admission_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id) ON DELETE RESTRICT
    )
    """

_OBSERVATIONS_INDEX: Final = """
    CREATE INDEX project_document_observations_by_item ON
      knowledge.project_document_observations (principal_id, project_id, drive_id, item_id)
    """

_ITEMS: Final = f"""
    CREATE TABLE knowledge.project_document_items (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      library_side TEXT NOT NULL,
      item_kind TEXT NOT NULL,
      presence TEXT NOT NULL,
      first_seen_admission_id TEXT NOT NULL,
      last_seen_admission_id TEXT NOT NULL,
      presence_changed_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_items_pkey PRIMARY KEY (principal_id, project_id, drive_id,
        item_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_item_identity_is_bounded CHECK (char_length(drive_id) BETWEEN 1 AND 256
        AND char_length(item_id) BETWEEN 1 AND 256 AND library_side IN ('Precon', 'Shared',
        'Team')),
      CONSTRAINT a_pdi_item_kind_is_known CHECK (item_kind IN ('file', 'folder')),
      CONSTRAINT a_pdi_item_presence_is_known CHECK (presence IN ('access_revoked', 'current',
        'deleted_confirmed', 'etag_conflict', 'not_observed', 'out_of_scope', 'unknown')),
      CONSTRAINT a_pdi_item_first_seen_is_scoped FOREIGN KEY (principal_id, project_id,
        first_seen_admission_id) REFERENCES knowledge.project_document_admissions (principal_id,
        project_id, admission_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_item_last_seen_is_its_observation FOREIGN KEY (principal_id, project_id,
        last_seen_admission_id, drive_id, item_id) REFERENCES
        knowledge.project_document_observations (principal_id, project_id, admission_id,
        drive_id, item_id) ON DELETE RESTRICT
    )
    """

_ENRICHMENT_ROWS: Final = f"""
    CREATE TABLE knowledge.project_document_enrichment_rows (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      admission_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      library_side TEXT NOT NULL,
      row_no INTEGER NOT NULL,
      source_etag TEXT NOT NULL,
      doc_type TEXT NOT NULL,
      csi_division TEXT NOT NULL,
      vendor TEXT NOT NULL,
      keywords TEXT NOT NULL,
      summary TEXT NOT NULL,
      confidence TEXT NOT NULL,
      classification_method TEXT NOT NULL,
      enrichment_status TEXT NOT NULL,
      enriched_utc TEXT NOT NULL,
      enrichment_version TEXT NOT NULL,
      dependency_join TEXT NOT NULL,
      current_join TEXT,
      current_join_index_admission_id TEXT,
      CONSTRAINT project_document_enrichment_rows_pkey PRIMARY KEY (principal_id, project_id,
        admission_id, drive_id, item_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      {_TEXT_BOUNDS.format(name="a_pdi_enrichment_identity_is_bounded").strip()},
      CONSTRAINT a_pdi_enrichment_text_is_bounded CHECK (char_length(source_etag) <= 512 AND
        char_length(doc_type) <= 512 AND char_length(csi_division) <= 512 AND
        char_length(vendor) <= 2048 AND char_length(keywords) <= 20000 AND
        char_length(summary) <= 20000 AND char_length(confidence) <= 64 AND
        char_length(classification_method) <= 64 AND char_length(enrichment_status) <= 64 AND
        char_length(enriched_utc) <= 64 AND char_length(enrichment_version) <= 64),
      CONSTRAINT a_pdi_enrichment_joins_are_known CHECK (dependency_join IN {_JOINS} AND
        (current_join IS NULL OR current_join IN {_JOINS})),
      CONSTRAINT a_pdi_current_join_names_its_index CHECK ((current_join IS NULL) =
        (current_join_index_admission_id IS NULL)),
      CONSTRAINT a_pdi_enrichment_row_belongs_to_its_admission FOREIGN KEY (principal_id,
        project_id, admission_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_current_join_index_is_scoped FOREIGN KEY (principal_id, project_id,
        current_join_index_admission_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id) ON DELETE RESTRICT
    )
    """

_CURRENT: Final = f"""
    CREATE TABLE knowledge.project_document_current (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      library_side TEXT NOT NULL,
      item_name TEXT NOT NULL,
      tree_path TEXT NOT NULL,
      sharepoint_path TEXT NOT NULL,
      web_url TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      size_bytes TEXT NOT NULL,
      last_modified_utc TEXT NOT NULL,
      index_admission_id TEXT NOT NULL,
      index_publication_id TEXT NOT NULL,
      enrichment_admission_id TEXT,
      enrichment_publication_id TEXT,
      enrichment_join TEXT,
      doc_type TEXT,
      csi_division TEXT,
      vendor TEXT,
      keywords TEXT,
      summary TEXT,
      confidence TEXT,
      classification_method TEXT,
      enrichment_status TEXT,
      enriched_utc TEXT,
      enrichment_version TEXT,
      search_document TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('simple'::regconfig, translate(item_name, './_-', '    ')), 'A') ||
        setweight(to_tsvector('simple'::regconfig, translate(tree_path, './_-', '    ')), 'B') ||
        setweight(to_tsvector('simple'::regconfig, coalesce(doc_type, '') || ' ' ||
          coalesce(vendor, '') || ' ' || coalesce(keywords, '')), 'C')
      ) STORED,
      CONSTRAINT project_document_current_pkey PRIMARY KEY (principal_id, project_id, drive_id,
        item_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_current_side_is_known CHECK (library_side IN ('Precon', 'Shared', 'Team')),
      CONSTRAINT a_pdi_current_index_is_an_index CHECK (index_publication_id ~
        '^idx_[0-9a-f]{{64}}$'),
      CONSTRAINT a_pdi_current_enrichment_is_eligible CHECK ((enrichment_admission_id IS NULL) =
        (enrichment_join IS NULL) AND (enrichment_admission_id IS NULL) =
        (enrichment_publication_id IS NULL) AND (enrichment_join IS NULL OR enrichment_join IN
        ('current_content', 'current_path_fallback')) AND (enrichment_publication_id IS NULL OR
        enrichment_publication_id ~ '^enr_[0-9a-f]{{64}}$')),
      CONSTRAINT a_pdi_current_is_its_observation FOREIGN KEY (principal_id, project_id,
        index_admission_id, drive_id, item_id) REFERENCES knowledge.project_document_observations
        (principal_id, project_id, admission_id, drive_id, item_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_current_index_is_its_admission FOREIGN KEY (principal_id, project_id,
        index_admission_id, index_publication_id) REFERENCES knowledge.project_document_admissions
        (principal_id, project_id, admission_id, publication_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_current_enrichment_is_its_row FOREIGN KEY (principal_id, project_id,
        enrichment_admission_id, drive_id, item_id) REFERENCES
        knowledge.project_document_enrichment_rows (principal_id, project_id, admission_id,
        drive_id, item_id) ON DELETE RESTRICT,
      CONSTRAINT a_pdi_current_enrichment_is_its_admission FOREIGN KEY (principal_id,
        project_id, enrichment_admission_id, enrichment_publication_id) REFERENCES
        knowledge.project_document_admissions (principal_id, project_id, admission_id,
        publication_id) ON DELETE RESTRICT
    )
    """

_CURRENT_INDEXES: Final = (
    "CREATE INDEX project_document_current_search ON knowledge.project_document_current "
    "USING gin (search_document)",
    "CREATE INDEX project_document_current_by_name ON knowledge.project_document_current "
    "(principal_id, project_id, item_name)",
    "CREATE INDEX project_document_current_by_side ON knowledge.project_document_current "
    "(principal_id, project_id, library_side)",
    "CREATE INDEX project_document_current_by_doc_type ON knowledge.project_document_current "
    "(principal_id, project_id, doc_type)",
)

_LOCK_ALL: Final = (
    "LOCK TABLE " + ", ".join(f"knowledge.{t}" for t in _TABLES) + (" IN ACCESS EXCLUSIVE MODE")
)

#: `downgrade` refuses while any registration exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_registrations) THEN
        RAISE EXCEPTION
          'project document registrations exist; refusing to downgrade 02b6d8252972'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REGISTRATIONS)
    op.execute(_KIND_STATES)
    op.execute(_ADMISSIONS)
    op.execute(_HEADS)
    op.execute(_OBSERVATIONS)
    op.execute(_OBSERVATIONS_INDEX)
    op.execute(_ITEMS)
    op.execute(_ENRICHMENT_ROWS)
    op.execute(_CURRENT)
    for statement in _CURRENT_INDEXES:
        op.execute(statement)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_ALL)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE knowledge.{table} RESTRICT")
