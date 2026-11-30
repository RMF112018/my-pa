"""Remote grants: a revoked grant may be granted again (WP-GRANTFIX).

Revision ID: 23f8c68fb349
Revises: e8c38d87a8c4
Create Date: 2026-11-30

`identity.remote_capability_grants` carried the full UNIQUE
`one_remote_capability_grant` on `(remote_client_id, external_scope,
capability, capability_version, purpose, resource)`. It covered revoked rows
too, so once a grant was revoked the same tuple could never be granted again:
`remote_mcp.py grant` and `profile-apply` raised `UniqueViolation` (and
`profile-apply` lost its whole plan).

This revision, on the sole head `e8c38d87a8c4`, in order:

1. sets `lock_timeout` to 10 s for this revision's transaction only and takes
   `ACCESS EXCLUSIVE` on the grant table;
2. drops the full UNIQUE `one_remote_capability_grant`;
3. creates the partial UNIQUE index `one_active_remote_capability_grant` on the
   same six columns `WHERE revoked_at IS NULL` (the `auth_grants_one_live_per_purpose`
   precedent of `4e9a1c7b2d60`): at most one unrevoked row per tuple, any
   number of revoked history rows beside it. A revoked row keeps its
   `revoked_at`; a re-grant is a fresh row, never an un-revoke.

NULL semantics are unchanged: like the constraint it replaces, the index treats
a NULL `purpose` as distinct. An expired but unrevoked row still holds the
tuple's one active slot (renew it with `profile-apply`, or revoke it first).

`downgrade` locks the table and refuses with `restrict_violation`, deleting
nothing, while two or more rows share a tuple the restored constraint would
reject (every column non-NULL; the `61fafdfd2986` precedent: refuse rather than
delete grant history). Otherwise it drops the index and restores the
constraint with its original name and columns.

No row is written, no `GRANT`, no `REVOKE`, no backfill. Applying this revision
to a persistent, shared or production database requires separate operator
authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "23f8c68fb349"
down_revision: str | None = "e8c38d87a8c4"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLE: Final = "LOCK TABLE identity.remote_capability_grants IN ACCESS EXCLUSIVE MODE"

_ACTIVE_INDEX: Final = """
    CREATE UNIQUE INDEX one_active_remote_capability_grant
      ON identity.remote_capability_grants
      (remote_client_id, external_scope, capability, capability_version, purpose, resource)
      WHERE revoked_at IS NULL
    """

_FULL_CONSTRAINT: Final = """
    ALTER TABLE identity.remote_capability_grants
      ADD CONSTRAINT one_remote_capability_grant
        UNIQUE (remote_client_id, external_scope, capability, capability_version,
                purpose, resource)
    """

#: Refuses while history rows exist that the restored full UNIQUE would reject.
#: `purpose` is the one nullable column; the constraint treats NULLs as
#: distinct, so only rows with a non-NULL purpose can collide.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM identity.remote_capability_grants
         WHERE purpose IS NOT NULL
         GROUP BY remote_client_id, external_scope, capability, capability_version,
                  purpose, resource
        HAVING count(*) > 1) THEN
        RAISE EXCEPTION
          're-granted remote grants share a tuple; refusing to downgrade 23f8c68fb349'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLE)
    op.execute(
        "ALTER TABLE identity.remote_capability_grants "
        "DROP CONSTRAINT one_remote_capability_grant RESTRICT"
    )
    op.execute(_ACTIVE_INDEX)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLE)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute("DROP INDEX identity.one_active_remote_capability_grant RESTRICT")
    op.execute(_FULL_CONSTRAINT)
