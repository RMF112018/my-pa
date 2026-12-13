"""Project Document Intelligence: families, typed relations and cross-domain links (WP-PDI-5).

Revision ID: b7e3c1a9d4f2
Revises: 7a4c2e9b5d13
Create Date: 2026-12-13

The one additive revision of WP-PDI-5 (PDI-PLAT-10, PDI-PLAT-11), on the sole
head `7a4c2e9b5d13` (SCI-WP03 situation ledger). Derived, rebuildable rows; no
native record table is touched. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `7a4c2e9b5d13`;
2. creates `project_document_relations` -- one typed relation per (Principal,
   project, relation id): type, method, rules version, status and reason,
   confidence, both scoped endpoints with exact versions (a document's drive,
   item and source eTag and, for a byte relation, its SHA-256; a native
   record's kind, id and source version; a role name), the family it was
   derived in, whether any evidence is a captured passage, bounded evidence
   descriptors (never quoted text), and when it was first derived, last
   derived and last changed status; indexed on the scoped source and target
   item keys and on the family;
3. creates `project_document_family_members` -- one row per (Principal,
   project, family, drive, item, source eTag): the family key, membership
   status, reason and basis, conflict flag, revision label and its basis, and
   bounded evidence; indexed on the scoped item key;
4. creates `project_document_relation_states` -- per (Principal, project): the
   derivation pass counts, last outcome and times, rules version, the input
   digest an unchanged pass compares (the cheap change probe's: ids, versions,
   metadata and digests, never text), and the last pass's sizes.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the three tables and refuses with `restrict_violation`,
deleting nothing, while any relation, membership or state row exists (PDI
relation state). Otherwise it drops the three tables.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "b7e3c1a9d4f2"
down_revision: str | None = "7a4c2e9b5d13"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLES: Final = (
    "project_document_relations",
    "project_document_family_members",
    "project_document_relation_states",
)

_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"
_SHA: Final = "'^[0-9a-f]{64}$'"
_RULES: Final = "'^pdi-relations-v[0-9]{1,4}$'"
_TYPES: Final = (
    "('alternate_representation', 'duplicate_bytes', 'package_contains_role', "
    "'possible_same_family', 'references_document', 'related_scope', 'response_to', "
    "'revision_of', 'supersedes')"
)
_STATUSES: Final = "('candidate', 'rejected', 'stale', 'verified')"
_METHODS: Final = (
    "('activity_code', 'byte_digest_equal', 'content_role_rule', 'exact_file_name', "
    "'explicit_document_citation', 'explicit_record_id', 'explicit_web_url', "
    "'identifier_reference', 'known_party_name', 'model_hint', 'name_stem_folder', "
    "'response_name', 'revision_label_order', 'shared_identifier')"
)
_KINDS: Final = (
    "('commitment', 'communication_message', 'constraint', 'document', 'entity', "
    "'meeting', 'meeting_note', 'meeting_transcript', 'role', 'schedule_activity', 'task')"
)
_BASES: Final = (
    "('content_and_name_identifier', 'content_identifier', 'name_identifier', 'name_stem_folder')"
)
_FAMILY_KINDS: Final = (
    "('change_order_number', 'drawing_number', 'name_stem', 'rfi_number', 'submittal_number')"
)


def _endpoint(side: str) -> str:
    """One endpoint's shape: a document version, a role, or a native record."""
    return f"""
      CONSTRAINT a_pdi_relation_{side}_kind_is_known CHECK ({side}_kind IN {_KINDS}),
      CONSTRAINT a_pdi_relation_{side}_is_shaped CHECK (
        ({side}_kind = 'document' AND {side}_drive_id IS NOT NULL AND {side}_item_id IS NOT NULL
          AND {side}_version IS NOT NULL AND {side}_record_id IS NULL)
        OR ({side}_kind <> 'document' AND {side}_drive_id IS NULL AND {side}_item_id IS NULL
          AND {side}_record_id IS NOT NULL AND {side}_sha256 IS NULL)),
      CONSTRAINT a_pdi_relation_{side}_is_bounded CHECK (
        char_length(coalesce({side}_drive_id, '')) <= 512
        AND char_length(coalesce({side}_item_id, '')) <= 512
        AND char_length(coalesce({side}_version, '')) <= 512
        AND char_length(coalesce({side}_record_id, '')) <= 256
        AND ({side}_sha256 IS NULL OR {side}_sha256 ~ {_SHA}))"""


_RELATIONS: Final = f"""
    CREATE TABLE knowledge.project_document_relations (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      relation_id TEXT NOT NULL,
      relation_type TEXT NOT NULL,
      method TEXT NOT NULL,
      rules_version TEXT NOT NULL,
      status TEXT NOT NULL,
      status_reason TEXT NOT NULL,
      confidence NUMERIC(3, 2) NOT NULL,
      source_kind TEXT NOT NULL,
      source_drive_id TEXT,
      source_item_id TEXT,
      source_version TEXT,
      source_record_id TEXT,
      source_sha256 TEXT,
      target_kind TEXT NOT NULL,
      target_drive_id TEXT,
      target_item_id TEXT,
      target_version TEXT,
      target_record_id TEXT,
      target_sha256 TEXT,
      family_id TEXT,
      content_basis BOOLEAN NOT NULL,
      evidence JSONB NOT NULL,
      derived_at TIMESTAMP WITH TIME ZONE NOT NULL,
      last_derived_at TIMESTAMP WITH TIME ZONE NOT NULL,
      status_since TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_relations_pkey PRIMARY KEY (principal_id, project_id,
        relation_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_relation_id_is_opaque CHECK (relation_id ~ '^rel_[0-9a-f]{{32}}$'),
      CONSTRAINT a_pdi_relation_type_is_known CHECK (relation_type IN {_TYPES}),
      CONSTRAINT a_pdi_relation_method_is_known CHECK (method IN {_METHODS}),
      CONSTRAINT a_pdi_relation_rules_are_versioned CHECK (rules_version ~ {_RULES}),
      CONSTRAINT a_pdi_relation_status_is_known CHECK (status IN {_STATUSES}),
      CONSTRAINT a_pdi_relation_reason_is_a_code CHECK (status_reason ~ {_CODE}),
      CONSTRAINT a_pdi_relation_confidence_is_a_fraction CHECK (confidence BETWEEN 0 AND 1),
      CONSTRAINT a_pdi_model_hint_is_never_verified CHECK (NOT (method = 'model_hint'
        AND status = 'verified')),
      CONSTRAINT a_pdi_relation_family_is_opaque CHECK (family_id IS NULL OR family_id ~
        '^fam_[0-9a-f]{{32}}$'),
      CONSTRAINT a_pdi_relation_evidence_is_bounded CHECK (jsonb_typeof(evidence) = 'array'
        AND jsonb_array_length(evidence) <= 8 AND octet_length(evidence::text) <= 4096),
      CONSTRAINT a_pdi_relation_times_are_ordered CHECK (derived_at <= last_derived_at),
      {_endpoint("source")},
      {_endpoint("target")}
    )
    """
_RELATIONS_BY_SOURCE: Final = """
    CREATE INDEX project_document_relations_by_source ON knowledge.project_document_relations
      (principal_id, project_id, source_drive_id, source_item_id)
    """
_RELATIONS_BY_TARGET: Final = """
    CREATE INDEX project_document_relations_by_target ON knowledge.project_document_relations
      (principal_id, project_id, target_drive_id, target_item_id)
    """
_RELATIONS_BY_FAMILY: Final = """
    CREATE INDEX project_document_relations_by_family ON knowledge.project_document_relations
      (principal_id, project_id, family_id) WHERE family_id IS NOT NULL
    """

_MEMBERS: Final = f"""
    CREATE TABLE knowledge.project_document_family_members (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      family_id TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT NOT NULL,
      source_etag TEXT NOT NULL,
      key_kind TEXT NOT NULL,
      key_value TEXT NOT NULL,
      rules_version TEXT NOT NULL,
      status TEXT NOT NULL,
      status_reason TEXT NOT NULL,
      basis TEXT NOT NULL,
      conflict BOOLEAN NOT NULL,
      content_basis BOOLEAN NOT NULL,
      revision TEXT,
      revision_basis TEXT,
      evidence JSONB NOT NULL,
      derived_at TIMESTAMP WITH TIME ZONE NOT NULL,
      status_since TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_family_members_pkey PRIMARY KEY (principal_id, project_id,
        family_id, drive_id, item_id, source_etag),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_family_id_is_opaque CHECK (family_id ~ '^fam_[0-9a-f]{{32}}$'),
      CONSTRAINT a_pdi_family_key_is_known CHECK (key_kind IN {_FAMILY_KINDS}
        AND char_length(key_value) BETWEEN 1 AND 1024),
      CONSTRAINT a_pdi_member_rules_are_versioned CHECK (rules_version ~ {_RULES}),
      CONSTRAINT a_pdi_member_status_is_known CHECK (status IN {_STATUSES}),
      CONSTRAINT a_pdi_member_reason_is_a_code CHECK (status_reason ~ {_CODE}),
      CONSTRAINT a_pdi_member_basis_is_known CHECK (basis IN {_BASES}),
      CONSTRAINT a_pdi_member_source_is_bounded CHECK (char_length(drive_id) BETWEEN 1 AND 512
        AND char_length(item_id) BETWEEN 1 AND 512 AND char_length(source_etag) BETWEEN 1
        AND 512),
      CONSTRAINT a_pdi_member_revision_is_bounded CHECK ((revision IS NULL) = (revision_basis
        IS NULL) AND (revision IS NULL OR char_length(revision) BETWEEN 1 AND 8)
        AND (revision_basis IS NULL OR revision_basis IN ('content', 'name'))),
      CONSTRAINT a_pdi_member_evidence_is_bounded CHECK (jsonb_typeof(evidence) = 'array'
        AND jsonb_array_length(evidence) <= 8 AND octet_length(evidence::text) <= 4096)
    )
    """
_MEMBERS_BY_ITEM: Final = """
    CREATE INDEX project_document_family_members_by_item ON
      knowledge.project_document_family_members (principal_id, project_id, drive_id, item_id)
    """

_STATES: Final = f"""
    CREATE TABLE knowledge.project_document_relation_states (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      passes INTEGER NOT NULL,
      failures INTEGER NOT NULL,
      last_pass_at TIMESTAMP WITH TIME ZONE,
      last_outcome TEXT,
      last_success_at TIMESTAMP WITH TIME ZONE,
      rules_version TEXT,
      input_digest TEXT,
      documents INTEGER,
      native_records INTEGER,
      relations INTEGER,
      memberships INTEGER,
      truncated BOOLEAN NOT NULL,
      duration_ms INTEGER,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_relation_states_pkey PRIMARY KEY (principal_id, project_id),
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_relation_pass_is_counted CHECK (passes >= 0 AND failures BETWEEN 0
        AND passes AND coalesce(documents, 0) >= 0 AND coalesce(native_records, 0) >= 0
        AND coalesce(relations, 0) >= 0 AND coalesce(memberships, 0) >= 0
        AND coalesce(duration_ms, 0) >= 0),
      CONSTRAINT a_pdi_relation_outcome_is_a_code CHECK (last_outcome IS NULL OR last_outcome
        ~ {_CODE}),
      CONSTRAINT a_pdi_relation_pass_says_when CHECK ((last_outcome IS NULL) = (last_pass_at
        IS NULL)),
      CONSTRAINT a_pdi_relation_state_is_versioned CHECK ((rules_version IS NULL OR
        rules_version ~ {_RULES}) AND (input_digest IS NULL OR input_digest ~ {_SHA}))
    )
    """

#: `downgrade` refuses while any PDI relation state exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_relations)
         OR EXISTS (SELECT 1 FROM knowledge.project_document_family_members)
         OR EXISTS (SELECT 1 FROM knowledge.project_document_relation_states) THEN
        RAISE EXCEPTION
          'project document relation state exists; refusing to downgrade b7e3c1a9d4f2'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_RELATIONS)
    op.execute(_RELATIONS_BY_SOURCE)
    op.execute(_RELATIONS_BY_TARGET)
    op.execute(_RELATIONS_BY_FAMILY)
    op.execute(_MEMBERS)
    op.execute(_MEMBERS_BY_ITEM)
    op.execute(_STATES)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for table in _TABLES:
        op.execute(f"LOCK TABLE {SCHEMA}.{table} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    for table in _TABLES:
        op.execute(f"DROP TABLE {SCHEMA}.{table} RESTRICT")
