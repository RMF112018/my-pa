"""Project Document Intelligence: native corpus roots (WP-NIX-1).

Revision ID: 7c1698fa0d84
Revises: b1d4d3c449c9
Create Date: 2026-12-22

My PA's own index covers the owner's NAS corpus, not only the SharePoint
libraries the producer INDEX lists (owner decision 2026-12-22). A mirror root
may now be `native`: a directory of a files workspace registered for a project
with no WP-PDI-1 registration, registry, sync receipt or INDEX. It is listed,
observed and hashed like a library mirror and feeds native extraction and
classification; it is never reconciled, so it never holds a binding. In order
this revision:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `b1d4d3c449c9`;
2. adds `knowledge.project_document_mirror_roots.root_kind`, `TEXT NOT NULL
   DEFAULT 'sharepoint'` (every existing root is a SharePoint mirror), with its
   CHECK `a_pdi_mirror_root_kind_is_known`;
3. adds `registered_project_id`, a stored generated column equal to
   `project_id` for a SharePoint root and NULL for a native one, and moves the
   registration foreign key `a_pdi_mirror_belongs_to_a_registration` onto
   (`principal_id`, `registered_project_id`): a SharePoint root still needs
   its registration, a native root needs none;
4. widens four CHECKs for native roots only: the side may be `Native` (and
   only a native root has it), the mirror root and receipt directory may be
   empty, and the registry digest may be empty; adds
   `a_pdi_mirror_native_root_is_bare` (a native root has no source prefix and
   a `nas_` drive id of 32 hex digits);
5. moves `project_document_extraction_jobs`' foreign key from the WP-PDI-1
   registration (`a_pdi_extraction_job_belongs_to_a_registration`) to the
   owned project (`a_pdi_extraction_job_belongs_to_a_project`, onto
   `projects (project_id, principal_id)`, the `5d3a9c7e1b42` precedent): a
   native corpus's bytes are extracted with no registration, while every job
   still names a project its Principal owns.

No index, no backfill, no `GRANT`, no `REVOKE`. It imports nothing from the
live domain.

`downgrade` locks both tables and refuses with `restrict_violation`, deleting
nothing, while any native root exists or any extraction job names a project
with no registration; otherwise it restores the five CHECKs, the foreign keys
of `2f7152aa90da` and `6a1d0c3e9b47`, and drops both columns.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "7c1698fa0d84"
down_revision: str | None = "b1d4d3c449c9"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = "knowledge.project_document_mirror_roots"
_SHA: Final = "'^[0-9a-f]{64}$'"


def _relative(column: str, *, empty: bool = False) -> str:
    """`2f7152aa90da`'s bounded relative path, restated (no live import)."""
    rule = (
        f"(char_length({column}) BETWEEN 1 AND 1024 AND {column} !~ '^/' AND "
        f"{column} !~ '\\\\' AND {column} !~ '(^|/)\\.{{0,2}}(/|$)')"
    )
    return f"({column} = '' OR {rule})" if empty else rule


_NATIVE: Final = "root_kind = 'native'"

#: (constraint, the AT text, the BEFORE text of `2f7152aa90da`).
_CHECKS: Final = (
    (
        "a_pdi_mirror_side_is_known",
        "(library_side IN ('Native', 'Precon', 'Shared', 'Team') AND "
        f"(library_side = 'Native') = ({_NATIVE}))",
        "(library_side IN ('Precon', 'Shared', 'Team'))",
    ),
    (
        "a_pdi_mirror_root_is_relative",
        f"(({_NATIVE} AND mirror_root = '') OR {_relative('mirror_root')})",
        _relative("mirror_root"),
    ),
    (
        "a_pdi_mirror_receipts_are_relative",
        f"(({_NATIVE} AND receipt_dir = '') OR {_relative('receipt_dir')})",
        _relative("receipt_dir"),
    ),
    (
        "a_pdi_mirror_registry_digest_is_sha256",
        f"(({_NATIVE} AND registry_sha256 = '') OR registry_sha256 ~ {_SHA})",
        f"(registry_sha256 ~ {_SHA})",
    ),
)

_FK: Final = "a_pdi_mirror_belongs_to_a_registration"
_FK_TARGET: Final = (
    "REFERENCES knowledge.project_document_registrations (principal_id, project_id) "
    "ON DELETE RESTRICT"
)

_JOBS: Final = "knowledge.project_document_extraction_jobs"
_JOB_FK_BEFORE: Final = "a_pdi_extraction_job_belongs_to_a_registration"
_JOB_FK_AT: Final = "a_pdi_extraction_job_belongs_to_a_project"

_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.project_document_mirror_roots
                 WHERE root_kind <> 'sharepoint') THEN
        RAISE EXCEPTION
          'native project document mirror roots exist; refusing to downgrade 7c1698fa0d84'
          USING ERRCODE = 'restrict_violation';
      END IF;
      IF EXISTS (SELECT 1 FROM knowledge.project_document_extraction_jobs j
                 WHERE NOT EXISTS (
                   SELECT 1 FROM knowledge.project_document_registrations r
                    WHERE r.principal_id = j.principal_id AND r.project_id = j.project_id)) THEN
        RAISE EXCEPTION
          'unregistered extraction jobs exist; refusing to downgrade 7c1698fa0d84'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(
        f"ALTER TABLE {_TABLE} ADD COLUMN root_kind TEXT NOT NULL DEFAULT 'sharepoint', "
        "ADD CONSTRAINT a_pdi_mirror_root_kind_is_known CHECK "
        "(root_kind IN ('native', 'sharepoint')), "
        "ADD COLUMN registered_project_id TEXT GENERATED ALWAYS AS "
        "(CASE WHEN root_kind = 'sharepoint' THEN project_id END) STORED"
    )
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_FK}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_FK} FOREIGN KEY "
        f"(principal_id, registered_project_id) {_FK_TARGET}"
    )
    for name, at, _before in _CHECKS:
        op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {name}")
        op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {name} CHECK {at}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT a_pdi_mirror_native_root_is_bare CHECK "
        f"(root_kind = 'sharepoint' OR (source_prefix = '' AND "
        "drive_id ~ '^nas_[0-9a-f]{32}$'))"
    )
    op.execute(f"ALTER TABLE {_JOBS} DROP CONSTRAINT {_JOB_FK_BEFORE}")
    op.execute(
        f"ALTER TABLE {_JOBS} ADD CONSTRAINT {_JOB_FK_AT} FOREIGN KEY (project_id, principal_id) "
        "REFERENCES knowledge.projects (project_id, principal_id) ON DELETE RESTRICT"
    )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {_TABLE}, {_JOBS} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(f"ALTER TABLE {_JOBS} DROP CONSTRAINT {_JOB_FK_AT}")
    op.execute(
        f"ALTER TABLE {_JOBS} ADD CONSTRAINT {_JOB_FK_BEFORE} FOREIGN KEY (principal_id, "
        "project_id) REFERENCES knowledge.project_document_registrations (principal_id, "
        "project_id) ON DELETE RESTRICT"
    )
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT a_pdi_mirror_native_root_is_bare")
    for name, _at, before in _CHECKS:
        op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {name}")
        op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {name} CHECK {before}")
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_FK}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_FK} FOREIGN KEY (principal_id, project_id) "
        f"{_FK_TARGET}"
    )
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT a_pdi_mirror_root_kind_is_known")
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN registered_project_id")
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN root_kind")
