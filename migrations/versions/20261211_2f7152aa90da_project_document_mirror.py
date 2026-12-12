"""Project Document Intelligence: NAS mirror registration, observations and bindings (WP-PDI-9).

Revision ID: 2f7152aa90da
Revises: 8775d17c3ec0
Create Date: 2026-12-11

The one additive revision of WP-PDI-9 (PDI-PLAT-19, PDI-PLAT-20), on the sole
head `8775d17c3ec0` (WP-CITE). It creates five `knowledge.project_document_mirror_*`
tables and alters no existing table. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `8775d17c3ec0`;
2. creates `project_document_mirror_roots` -- one registered library mirror per
   (Principal, project, drive): the library side and name (from the project's
   registered registry), the files workspace alias, the project mirror root,
   the library directory and receipt directory under it, the INDEX path prefix
   the mirror drops, the exclusion patterns, the policy version and the
   enablement switch. The project is a composite foreign key on the WP-PDI-1
   registration, so a root can only name a registered project of its Principal;
3. creates `project_document_mirror_root_states` -- per root, the accepted
   receipt (file token, digest, header counts), the last pass's observation
   and binding counts, the path-prefix evidence and the failure code;
4. creates `project_document_mirror_receipt_rows` -- the accepted receipt's rows
   (path, binding, eTag, QuickXorHash, algorithm), replaced when a newer
   complete receipt is accepted;
5. creates `project_document_mirror_observations` -- one stable local
   observation per mirrored file: exact workspace-relative path, file token,
   size, mtime, SHA-256 and QuickXorHash of stable bytes, and when;
6. creates `project_document_mirror_bindings` -- per source item, the binding
   status (closed set of eleven), reason, source identity and version, the
   local observation and the receipt evidence, the method and the times. The
   item is a composite foreign key on `project_document_items`.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any mirror root exists (every other row hangs off one).
Otherwise it drops the five tables.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "2f7152aa90da"
down_revision: str | None = "8775d17c3ec0"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_TABLES: Final = (
    "project_document_mirror_bindings",
    "project_document_mirror_observations",
    "project_document_mirror_receipt_rows",
    "project_document_mirror_root_states",
    "project_document_mirror_roots",
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_SHA: Final = "'^[0-9a-f]{64}$'"
_VERSION: Final = "'^fv1_[0-9a-f]{64}$'"
_QXH: Final = "'^[A-Za-z0-9+/]{27}=$'"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"
_DRIVE: Final = "CHECK (char_length(drive_id) BETWEEN 1 AND 256)"


def _relative(column: str, *, empty: bool = False) -> str:
    """A bounded relative path: no leading slash, backslash, or empty/`.`/`..` part."""
    rule = (
        f"(char_length({column}) BETWEEN 1 AND 1024 AND {column} !~ '^/' AND "
        f"{column} !~ '\\\\' AND {column} !~ '(^|/)\\.{{0,2}}(/|$)')"
    )
    return f"({column} = '' OR {rule})" if empty else rule


_STATUSES: Final = (
    "('ambiguous', 'candidate', 'conflict', 'mirror_ahead', 'missing_local', 'pending_sync', "
    "'revoked', 'source_ahead', 'stale', 'unsupported', 'verified')"
)

_ROOTS: Final = f"""
    CREATE TABLE knowledge.project_document_mirror_roots (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      library_side TEXT NOT NULL,
      library_name TEXT NOT NULL,
      workspace_id TEXT NOT NULL,
      mirror_root TEXT NOT NULL,
      library_subroot TEXT NOT NULL,
      receipt_dir TEXT NOT NULL,
      source_prefix TEXT NOT NULL,
      exclusions JSONB NOT NULL,
      policy_version TEXT NOT NULL,
      enabled BOOLEAN NOT NULL,
      registry_sha256 TEXT NOT NULL,
      registered_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      disabled_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT project_document_mirror_roots_pkey PRIMARY KEY (principal_id, project_id,
        drive_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_mirror_drive_is_bounded {_DRIVE},
      CONSTRAINT a_pdi_mirror_side_is_known CHECK (library_side IN ('Precon', 'Shared', 'Team')),
      CONSTRAINT a_pdi_mirror_library_name_is_bounded CHECK (char_length(library_name) BETWEEN 1
        AND 256),
      CONSTRAINT a_pdi_mirror_workspace_is_an_alias CHECK (workspace_id ~
        '^[a-z][a-z0-9_]{{0,63}}$'),
      CONSTRAINT a_pdi_mirror_root_is_relative CHECK {_relative("mirror_root")},
      CONSTRAINT a_pdi_mirror_library_is_relative CHECK {_relative("library_subroot")},
      CONSTRAINT a_pdi_mirror_receipts_are_relative CHECK {_relative("receipt_dir")},
      CONSTRAINT a_pdi_mirror_prefix_is_relative CHECK {_relative("source_prefix", empty=True)},
      CONSTRAINT a_pdi_mirror_exclusions_are_a_list CHECK (jsonb_typeof(exclusions) = 'array'
        AND jsonb_array_length(exclusions) <= 64),
      CONSTRAINT a_pdi_mirror_policy_is_versioned CHECK (policy_version ~
        '^pdi-mirror-v[0-9]+$'),
      CONSTRAINT a_pdi_mirror_registry_digest_is_sha256 CHECK (registry_sha256 ~ {_SHA}),
      CONSTRAINT one_pdi_mirror_per_library_directory UNIQUE (principal_id, workspace_id,
        mirror_root, library_subroot),
      CONSTRAINT a_pdi_mirror_belongs_to_a_registration FOREIGN KEY (principal_id, project_id)
        REFERENCES knowledge.project_document_registrations (principal_id, project_id)
        ON DELETE RESTRICT
    )
    """


def _root_key(name: str) -> str:
    """The composite foreign key on the root every row hangs off."""
    return _ROOT_KEY.format(name=name)


_ROOT_KEY: Final = """
      CONSTRAINT {name} FOREIGN KEY (principal_id, project_id, drive_id) REFERENCES
        knowledge.project_document_mirror_roots (principal_id, project_id, drive_id)
        ON DELETE RESTRICT"""

_ROOT_STATES: Final = f"""
    CREATE TABLE knowledge.project_document_mirror_root_states (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      receipt_state TEXT NOT NULL,
      receipt_code TEXT,
      receipt_version TEXT,
      receipt_sha256 TEXT,
      receipt_generated_utc TIMESTAMP WITH TIME ZONE,
      receipt_listed INTEGER,
      receipt_matched INTEGER,
      receipt_prefix_dropped INTEGER,
      receipt_observed_at TIMESTAMP WITH TIME ZONE,
      enumeration_complete BOOLEAN NOT NULL,
      local_files INTEGER NOT NULL,
      local_unmapped INTEGER NOT NULL,
      local_pending_hash INTEGER NOT NULL,
      prefix_evidence JSONB NOT NULL,
      counts JSONB NOT NULL,
      reconciled_index_admission_id TEXT,
      last_pass_at TIMESTAMP WITH TIME ZONE,
      last_reconciled_at TIMESTAMP WITH TIME ZONE,
      failure_code TEXT,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_mirror_root_states_pkey PRIMARY KEY (principal_id,
        project_id, drive_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT a_pdi_mirror_receipt_state_is_known CHECK (receipt_state IN ('absent',
        'accepted', 'invalid', 'unavailable')),
      CONSTRAINT a_pdi_mirror_receipt_code_is_a_code CHECK (receipt_code IS NULL OR receipt_code
        ~ {_CODE}),
      CONSTRAINT a_pdi_mirror_receipt_version_is_a_token CHECK (receipt_version IS NULL OR
        receipt_version ~ {_VERSION}),
      CONSTRAINT a_pdi_mirror_receipt_digest_is_sha256 CHECK (receipt_sha256 IS NULL OR
        receipt_sha256 ~ {_SHA}),
      CONSTRAINT a_pdi_mirror_accepted_receipt_is_recorded CHECK (receipt_sha256 IS NOT NULL OR
        receipt_state <> 'accepted'),
      CONSTRAINT a_pdi_mirror_counts_are_bounded CHECK (local_files BETWEEN 0 AND 10000000 AND
        local_unmapped BETWEEN 0 AND 10000000 AND local_pending_hash BETWEEN 0 AND 10000000
        AND (receipt_listed IS NULL OR receipt_listed BETWEEN 0 AND 10000000) AND
        (receipt_matched IS NULL OR receipt_matched BETWEEN 0 AND 10000000) AND
        (receipt_prefix_dropped IS NULL OR receipt_prefix_dropped BETWEEN 0 AND 64)),
      CONSTRAINT a_pdi_mirror_state_json_is_shaped CHECK (jsonb_typeof(prefix_evidence) =
        'object' AND jsonb_typeof(counts) = 'object'),
      CONSTRAINT a_pdi_mirror_failure_is_a_code CHECK (failure_code IS NULL OR failure_code ~
        {_CODE}),{_root_key("a_pdi_mirror_state_belongs_to_a_root")}
    )
    """

_RECEIPT_ROWS: Final = f"""
    CREATE TABLE knowledge.project_document_mirror_receipt_rows (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      path TEXT NOT NULL,
      binding TEXT NOT NULL,
      etag TEXT,
      local_hash TEXT,
      hash_algorithm INTEGER,
      local_size BIGINT,
      CONSTRAINT project_document_mirror_receipt_rows_pkey PRIMARY KEY (principal_id,
        project_id, drive_id, path),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT a_pdi_receipt_row_path_is_relative CHECK (char_length(path) BETWEEN 1 AND 4096
        AND path !~ '^/'),
      CONSTRAINT a_pdi_receipt_row_binding_is_known CHECK (binding IN ('ambiguous', 'matched',
        'unmatched')),
      CONSTRAINT a_matched_pdi_receipt_row_names_an_etag CHECK (binding <> 'matched' OR etag IS
        NOT NULL),
      CONSTRAINT a_pdi_receipt_row_is_bounded CHECK ((etag IS NULL OR char_length(etag) BETWEEN
        1 AND 256) AND (local_hash IS NULL OR char_length(local_hash) BETWEEN 1 AND 256) AND
        (local_size IS NULL OR local_size >= 0)),{_root_key("a_pdi_receipt_row_belongs_to_a_root")}
    )
    """

_OBSERVATIONS: Final = f"""
    CREATE TABLE knowledge.project_document_mirror_observations (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      path TEXT NOT NULL,
      version TEXT NOT NULL,
      size BIGINT NOT NULL,
      mtime_ns BIGINT NOT NULL,
      state TEXT NOT NULL,
      reason TEXT,
      version_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
      sha256 TEXT,
      quickxorhash TEXT,
      hashed_at TIMESTAMP WITH TIME ZONE,
      receipt_sha256 TEXT,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_mirror_observations_pkey PRIMARY KEY (principal_id,
        project_id, drive_id, path),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT a_pdi_mirror_observation_path_is_relative CHECK (char_length(path) BETWEEN 1
        AND 4096 AND path !~ '^/'),
      CONSTRAINT a_pdi_mirror_observation_version_is_a_token CHECK (version ~ {_VERSION}),
      CONSTRAINT a_pdi_mirror_observation_size_is_bounded CHECK (size >= 0),
      CONSTRAINT a_pdi_mirror_observation_state_is_known CHECK (state IN ('hashed', 'seen',
        'unstable', 'unsupported')),
      CONSTRAINT a_pdi_mirror_observation_reason_is_a_code CHECK (reason IS NULL OR reason ~
        {_CODE}),
      CONSTRAINT a_pdi_mirror_observation_digests_are_shaped CHECK ((sha256 IS NULL OR sha256 ~
        {_SHA}) AND (quickxorhash IS NULL OR quickxorhash ~ {_QXH})),
      CONSTRAINT a_hashed_pdi_mirror_observation_has_both_digests CHECK (state <> 'hashed' OR
        (sha256 IS NOT NULL AND quickxorhash IS NOT NULL AND hashed_at IS NOT NULL)),
      CONSTRAINT a_pdi_mirror_observation_receipt_is_sha256 CHECK (receipt_sha256 IS NULL OR
        receipt_sha256 ~ {_SHA}),{_root_key("a_pdi_mirror_observation_belongs_to_a_root")}
    )
    """

_BINDING_ROOT: Final = _root_key("a_pdi_mirror_binding_belongs_to_a_root")

_BINDINGS: Final = f"""
    CREATE TABLE knowledge.project_document_mirror_bindings (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      status TEXT NOT NULL,
      reason TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      source_path TEXT NOT NULL,
      index_admission_id TEXT NOT NULL,
      mirror_path TEXT,
      local_version TEXT,
      sha256 TEXT,
      quickxorhash TEXT,
      receipt_etag TEXT,
      receipt_hash TEXT,
      receipt_sha256 TEXT,
      method TEXT NOT NULL,
      decided_at TIMESTAMP WITH TIME ZONE NOT NULL,
      status_since TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_mirror_bindings_pkey PRIMARY KEY (principal_id, project_id,
        drive_id, item_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT a_pdi_mirror_binding_status_is_known CHECK (status IN {_STATUSES}),
      CONSTRAINT a_pdi_mirror_binding_reason_is_a_code CHECK (reason ~ {_CODE}),
      CONSTRAINT a_pdi_mirror_binding_method_is_a_code CHECK (method ~ {_CODE}),
      CONSTRAINT a_pdi_mirror_binding_is_bounded CHECK (char_length(source_etag) BETWEEN 1 AND
        256 AND char_length(source_path) BETWEEN 1 AND 8192 AND (mirror_path IS NULL OR
        char_length(mirror_path) BETWEEN 1 AND 4096) AND (receipt_etag IS NULL OR
        char_length(receipt_etag) BETWEEN 1 AND 256) AND (receipt_hash IS NULL OR
        char_length(receipt_hash) BETWEEN 1 AND 256)),
      CONSTRAINT a_pdi_mirror_binding_version_is_a_token CHECK (local_version IS NULL OR
        local_version ~ {_VERSION}),
      CONSTRAINT a_pdi_mirror_binding_digests_are_shaped CHECK ((sha256 IS NULL OR sha256 ~
        {_SHA}) AND (quickxorhash IS NULL OR quickxorhash ~ {_QXH}) AND (receipt_sha256 IS
        NULL OR receipt_sha256 ~ {_SHA})),
      CONSTRAINT a_verified_pdi_mirror_binding_carries_its_evidence CHECK (status <> 'verified'
        OR (mirror_path IS NOT NULL AND local_version IS NOT NULL AND sha256 IS NOT NULL AND
        quickxorhash IS NOT NULL AND receipt_sha256 IS NOT NULL AND receipt_etag = source_etag
        AND receipt_hash = quickxorhash)),
      CONSTRAINT a_pdi_mirror_binding_names_an_item FOREIGN KEY (principal_id, project_id,
        drive_id, item_id) REFERENCES knowledge.project_document_items (principal_id,
        project_id, drive_id, item_id) ON DELETE RESTRICT,{_BINDING_ROOT}
    )
    """

_BINDINGS_INDEX: Final = """
    CREATE INDEX project_document_mirror_bindings_by_status ON
      knowledge.project_document_mirror_bindings (principal_id, project_id, drive_id, status)
    """

_LOCK_ALL: Final = (
    "LOCK TABLE " + ", ".join(f"knowledge.{t}" for t in _TABLES) + " IN ACCESS EXCLUSIVE MODE"
)

#: `downgrade` refuses while any mirror root exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_mirror_roots) THEN
        RAISE EXCEPTION
          'project document mirror roots exist; refusing to downgrade 2f7152aa90da'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_ROOTS)
    op.execute(_ROOT_STATES)
    op.execute(_RECEIPT_ROWS)
    op.execute(_OBSERVATIONS)
    op.execute(_BINDINGS)
    op.execute(_BINDINGS_INDEX)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_ALL)
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE knowledge.{table} RESTRICT")
