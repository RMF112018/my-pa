"""Project Document Intelligence: project association and evidentiary authority (WP-PDI-14).

Revision ID: 9c4e2a7f1b3d
Revises: 3f8a6d2c9e17
Create Date: 2026-12-14

The one additive revision of WP-PDI-14, on the head `3f8a6d2c9e17`
(WP-PDI-13). A My PA native layer of versioned decisions over the unchanged
INDEX: no catalog, publication, original or classification table is touched.
In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `3f8a6d2c9e17`;
2. creates `project_document_associations` -- one append-only decision per
   (Principal, subject project, record id): the slot key (the SHA-256 of the
   subject project, decider and target), the target (`item`, `version` with
   its source eTag, or a `path_rule` prefix within one drive), the association
   class, authority and optional qualifier code, the other projects (bounded
   JSON), the basis refs (bounded JSON, never quoted text), the decider and
   actor, when it was decided and recorded, and the record it supersedes;
3. the chain: the superseded record must be of the same Principal, project and
   slot (a composite self foreign key over a `UNIQUE (principal_id,
   project_id, record_id, slot_key)`), one record per slot supersedes nothing
   (`project_document_associations_one_genesis_per_slot`) and every record is
   superseded at most once (`project_document_associations_one_successor`):
   each slot is one linear chain;
4. `project_document_associations_by_item` on (Principal, drive, item), which
   serves both a project's own records and other projects' records naming it;
5. `project_document_associations_are_append_only`: `UPDATE`, `DELETE` and
   `TRUNCATE` are refused with `restrict_violation`. A revocation is a new
   superseding record with no class.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill: with no rows every document keeps its default (`primary`).

`downgrade` locks the table and refuses with `restrict_violation`, deleting
nothing, while any association row exists. Otherwise it drops the triggers, the
function and the table.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "9c4e2a7f1b3d"
down_revision: str | None = "3f8a6d2c9e17"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"
TABLE: Final = "project_document_associations"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_PRINCIPAL: Final = "CHECK (principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"
_PROJECT: Final = "CHECK (project_id ~ '^prj_[A-Za-z0-9]{8,64}$')"
_RECORD: Final = "'^asc_[0-9a-f]{32}$'"
_CODE: Final = "'^[a-z][a-z0-9_]{0,63}$'"
_CLASSES: Final = (
    "('external_reference', 'multi_project', 'primary', 'related', 'unrelated', 'unresolved')"
)
_AUTHORITIES: Final = "('controlling', 'none', 'reference_only', 'supporting')"
_DECIDERS: Final = "('operator', 'owner', 'proposal', 'rule')"
_SCOPES: Final = "('item', 'path_rule', 'version')"

_TABLE: Final = f"""
    CREATE TABLE {SCHEMA}.{TABLE} (
      principal_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      record_id TEXT NOT NULL,
      slot_key TEXT NOT NULL,
      scope TEXT NOT NULL,
      drive_id TEXT NOT NULL,
      item_id TEXT,
      source_etag TEXT,
      path_prefix TEXT,
      association_class TEXT,
      authority TEXT,
      authority_qualifier TEXT,
      other_projects JSONB NOT NULL,
      basis JSONB NOT NULL,
      decided_by TEXT NOT NULL,
      actor_id TEXT NOT NULL,
      decided_at TIMESTAMP WITH TIME ZONE NOT NULL,
      supersedes TEXT,
      recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT project_document_associations_pkey PRIMARY KEY (principal_id, project_id,
        record_id),
      CONSTRAINT project_document_associations_chain_key UNIQUE (principal_id, project_id,
        record_id, slot_key),
      CONSTRAINT a_pdi_association_supersedes_its_own_slot FOREIGN KEY (principal_id,
        project_id, supersedes, slot_key) REFERENCES {SCHEMA}.{TABLE} (principal_id,
        project_id, record_id, slot_key) ON DELETE RESTRICT,
      CONSTRAINT principal_id_is_an_opaque_identifier {_PRINCIPAL},
      CONSTRAINT project_id_is_an_opaque_identifier {_PROJECT},
      CONSTRAINT a_pdi_association_ids_are_opaque CHECK (record_id ~ {_RECORD}
        AND (supersedes IS NULL OR supersedes ~ {_RECORD}) AND supersedes IS DISTINCT FROM
        record_id AND slot_key ~ '^[0-9a-f]{{64}}$'),
      CONSTRAINT a_pdi_association_scope_is_known CHECK (scope IN {_SCOPES}),
      CONSTRAINT a_pdi_association_decider_is_known CHECK (decided_by IN {_DECIDERS}),
      CONSTRAINT a_pdi_association_class_is_known CHECK (association_class IS NULL
        OR association_class IN {_CLASSES}),
      CONSTRAINT a_pdi_association_authority_is_known CHECK (authority IS NULL
        OR authority IN {_AUTHORITIES}),
      CONSTRAINT a_pdi_association_qualifier_is_a_code CHECK (authority_qualifier IS NULL
        OR authority_qualifier ~ {_CODE}),
      CONSTRAINT a_pdi_association_target_is_shaped CHECK (
        (scope = 'path_rule' AND item_id IS NULL AND source_etag IS NULL
          AND path_prefix IS NOT NULL AND decided_by = 'rule')
        OR (scope = 'item' AND item_id IS NOT NULL AND source_etag IS NULL
          AND path_prefix IS NULL AND decided_by <> 'rule')
        OR (scope = 'version' AND item_id IS NOT NULL AND source_etag IS NOT NULL
          AND path_prefix IS NULL AND decided_by <> 'rule')),
      CONSTRAINT a_pdi_association_target_is_bounded CHECK (
        char_length(drive_id) BETWEEN 1 AND 512
        AND char_length(coalesce(item_id, 'x')) BETWEEN 1 AND 512
        AND char_length(coalesce(source_etag, 'x')) BETWEEN 1 AND 512
        AND char_length(coalesce(path_prefix, 'x')) BETWEEN 1 AND 1024
        AND char_length(actor_id) BETWEEN 1 AND 128),
      CONSTRAINT a_pdi_association_decides_or_revokes CHECK (
        (association_class IS NULL AND authority IS NULL AND authority_qualifier IS NULL
          AND supersedes IS NOT NULL AND decided_by <> 'proposal'
          AND jsonb_array_length(other_projects) = 0)
        OR (association_class IS NOT NULL AND authority IS NOT NULL)),
      CONSTRAINT a_pdi_reference_is_never_controlling CHECK (association_class IS NULL
        OR association_class NOT IN ('related', 'external_reference', 'unresolved')
        OR authority <> 'controlling'),
      CONSTRAINT a_pdi_unrelated_has_no_authority CHECK (association_class IS DISTINCT FROM
        'unrelated' OR authority = 'none'),
      CONSTRAINT a_pdi_proposal_is_unresolved CHECK (decided_by <> 'proposal'
        OR (association_class = 'unresolved' AND authority = 'none')),
      CONSTRAINT a_pdi_association_json_is_bounded CHECK (jsonb_typeof(other_projects) =
        'array' AND jsonb_array_length(other_projects) <= 8 AND jsonb_typeof(basis) = 'array'
        AND jsonb_array_length(basis) <= 16 AND octet_length(other_projects::text) <= 4096
        AND octet_length(basis::text) <= 16384)
    )
    """
_ONE_GENESIS: Final = f"""
    CREATE UNIQUE INDEX project_document_associations_one_genesis_per_slot ON
      {SCHEMA}.{TABLE} (principal_id, project_id, slot_key) WHERE supersedes IS NULL
    """
_ONE_SUCCESSOR: Final = f"""
    CREATE UNIQUE INDEX project_document_associations_one_successor ON
      {SCHEMA}.{TABLE} (principal_id, project_id, supersedes) WHERE supersedes IS NOT NULL
    """
_BY_ITEM: Final = f"""
    CREATE INDEX project_document_associations_by_item ON {SCHEMA}.{TABLE}
      (principal_id, drive_id, item_id)
    """

_GUARD_FUNCTION: Final = "project_document_associations_are_append_only"
_GUARDS: Final = (
    f"""
    CREATE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION '% refuses %', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
    END; $$
    """,
    f"""
    CREATE TRIGGER {TABLE}_are_append_only
      BEFORE UPDATE OR DELETE ON {SCHEMA}.{TABLE}
      FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
    """,
    f"""
    CREATE TRIGGER {TABLE}_refuse_truncate
      BEFORE TRUNCATE ON {SCHEMA}.{TABLE}
      FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
    """,
)
_DROP_GUARDS: Final = (
    f"DROP TRIGGER {TABLE}_refuse_truncate ON {SCHEMA}.{TABLE}",
    f"DROP TRIGGER {TABLE}_are_append_only ON {SCHEMA}.{TABLE}",
    f"DROP FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()",
)

#: `downgrade` refuses while any association row exists.
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM {SCHEMA}.{TABLE}) THEN
        RAISE EXCEPTION
          'project document association rows exist; refusing to downgrade 9c4e2a7f1b3d'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """  # noqa: S608 - module constants only


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_TABLE)
    op.execute(_ONE_GENESIS)
    op.execute(_ONE_SUCCESSOR)
    op.execute(_BY_ITEM)
    for statement in _GUARDS:
        op.execute(statement)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {SCHEMA}.{TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    for statement in _DROP_GUARDS:
        op.execute(statement)
    op.execute(f"DROP TABLE {SCHEMA}.{TABLE} RESTRICT")
