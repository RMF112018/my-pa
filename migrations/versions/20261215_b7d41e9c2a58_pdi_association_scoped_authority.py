"""Project Document Intelligence: scoped authority and adjudication (WP-PDI-18).

Revision ID: b7d41e9c2a58
Revises: 5e1b8c3a7d24
Create Date: 2026-12-15

The one additive revision of WP-PDI-18, on the head `5e1b8c3a7d24`
(WP-PDI-16). It adds five nullable or defaulted columns to the append-only
`knowledge.project_document_associations` (WP-PDI-14) and nothing else. In
order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `5e1b8c3a7d24`;
2. adds `authority_scope TEXT[]` (NULL: the record's authority applies to
   every question, exactly as before) and `scope_note TEXT`: the subject areas
   of the closed vocabulary `pdi-authority-scope-v1`
   (`domain.project_documents.authority_scope.SCOPE_AREAS`, frozen here as a
   literal), at least one and at most twelve (the domain also keeps each area
   once and in vocabulary order: a CHECK cannot hold a subquery); never on a
   revocation, a proposal or an `unrelated` record; a note only with a scope,
   1..512 characters, no control character;
3. adds `proposal_id TEXT`: the proposal a decision accepts. Only an owner or
   operator decision names one, and it must be a record of the same Principal
   and project (a composite foreign key onto the primary key). That it is a
   proposal is checked by the service, which reads it in the same transaction;
4. adds `evidence JSONB NOT NULL DEFAULT '[]'`: structured evidence (passage
   locators with eTag, page, a 16-hex excerpt hash, reviewer and lineage; or an
   equivalence measurement), a bounded array, never quoted text;
5. adds `proposed JSONB`: on a proposal only, the decision it suggests (a
   bounded object).

Existing rows stay valid with no rewrite: every new column is NULL or the
constant default, which PostgreSQL 11+ stores in the catalog (`ADD COLUMN`
with a constant default rewrites nothing and fires no row trigger, so the
append-only triggers are untouched). Each `ADD CONSTRAINT` validates the
existing rows under the table's `ACCESS EXCLUSIVE` lock: at about 20 rows in
production that is well under a millisecond. The handoff records the measured
runtime on a synthetic table.

No index, no `GRANT`, no `REVOKE`, no backfill. Every closed set is a frozen
literal and this revision imports nothing from the live domain.

`downgrade` refuses with `restrict_violation`, dropping nothing, while any row
uses a new column (a scope, a note, a proposal link, evidence or a suggested
decision); otherwise it drops the constraints and the columns.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "b7d41e9c2a58"
down_revision: str | None = "5e1b8c3a7d24"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"
TABLE: Final = "project_document_associations"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
#: `pdi-authority-scope-v1`, frozen.
_AREAS: Final = (
    "ARRAY['site_environmental', 'soil_geotechnical', 'dewatering', 'permits_municipal', "
    "'schedule', 'cost_budget', 'structural', 'mep', 'civil_site', 'life_safety', "
    "'contract_commercial', 'general']::text[]"
)
_RECORD: Final = "'^asc_[0-9a-f]{32}$'"

_COLUMNS: Final = (
    f"ALTER TABLE {SCHEMA}.{TABLE} ADD COLUMN authority_scope TEXT[]",
    f"ALTER TABLE {SCHEMA}.{TABLE} ADD COLUMN scope_note TEXT",
    f"ALTER TABLE {SCHEMA}.{TABLE} ADD COLUMN proposal_id TEXT",
    f"ALTER TABLE {SCHEMA}.{TABLE} ADD COLUMN evidence JSONB NOT NULL DEFAULT '[]'::jsonb",
    f"ALTER TABLE {SCHEMA}.{TABLE} ADD COLUMN proposed JSONB",
)
_CONSTRAINTS: Final = (
    (
        "a_pdi_association_authority_scope_is_known",
        f"""CHECK (authority_scope IS NULL OR (
          cardinality(authority_scope) BETWEEN 1 AND 12
          AND array_position(authority_scope, NULL) IS NULL
          AND authority_scope <@ {_AREAS}))""",
    ),
    (
        "a_pdi_association_authority_scope_is_a_decision",
        """CHECK (authority_scope IS NULL OR (association_class IS NOT NULL
          AND association_class <> 'unrelated' AND decided_by <> 'proposal'))""",
    ),
    (
        "a_pdi_association_scope_note_is_bounded",
        """CHECK (scope_note IS NULL OR (authority_scope IS NOT NULL
          AND char_length(scope_note) BETWEEN 1 AND 512
          AND scope_note !~ '[[:cntrl:]]'))""",
    ),
    (
        "a_pdi_association_proposal_link_is_a_decision",
        f"""CHECK (proposal_id IS NULL OR (proposal_id ~ {_RECORD}
          AND association_class IS NOT NULL AND decided_by IN ('owner', 'operator')
          AND proposal_id <> record_id))""",
    ),
    (
        "a_pdi_association_evidence_is_bounded",
        """CHECK (jsonb_typeof(evidence) = 'array' AND jsonb_array_length(evidence) <= 16
          AND octet_length(evidence::text) <= 16384)""",
    ),
    (
        "a_pdi_association_proposed_is_a_proposal",
        """CHECK (proposed IS NULL OR (decided_by = 'proposal'
          AND jsonb_typeof(proposed) = 'object' AND octet_length(proposed::text) <= 2048))""",
    ),
)
_PROPOSAL_FK: Final = (
    "a_pdi_association_accepts_a_proposal_of_its_project",
    f"""FOREIGN KEY (principal_id, project_id, proposal_id) REFERENCES
      {SCHEMA}.{TABLE} (principal_id, project_id, record_id) ON DELETE RESTRICT""",
)

#: `downgrade` refuses while any row uses a column of this revision.
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM {SCHEMA}.{TABLE} WHERE authority_scope IS NOT NULL
          OR scope_note IS NOT NULL OR proposal_id IS NOT NULL OR proposed IS NOT NULL
          OR evidence <> '[]'::jsonb) THEN
        RAISE EXCEPTION
          'scoped association rows exist; refusing to downgrade b7d41e9c2a58'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """  # noqa: S608 - module constants only


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for statement in _COLUMNS:
        op.execute(statement)
    for name, body in (*_CONSTRAINTS, _PROPOSAL_FK):
        op.execute(f"ALTER TABLE {SCHEMA}.{TABLE} ADD CONSTRAINT {name} {body}")


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {SCHEMA}.{TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    for name, _ in (_PROPOSAL_FK, *reversed(_CONSTRAINTS)):
        op.execute(f"ALTER TABLE {SCHEMA}.{TABLE} DROP CONSTRAINT {name}")
    for column in ("proposed", "evidence", "proposal_id", "scope_note", "authority_scope"):
        op.execute(f"ALTER TABLE {SCHEMA}.{TABLE} DROP COLUMN {column}")
