"""Register dormant exact local-review grants and append-only advisory seals.

Revision ID: 2b90b55ba8a4
Revises: 8e4b2d7c1f35
Create Date: 2026-12-12

The tables are internal storage. This revision issues no grants, backfills
nothing, and enables no consumer. Downgrade refuses to erase populated tables.
"""

from __future__ import annotations

from alembic import op

revision: str = "2b90b55ba8a4"
down_revision: str | None = "8e4b2d7c1f35"
branch_labels: str | None = None
depends_on: str | None = None

_GRANTS = """
CREATE TABLE knowledge.constraint_review_local_grants (
    principal_id varchar(128) NOT NULL,
    project_id varchar(128) NOT NULL,
    message_id varchar(128) NOT NULL,
    constraint_id varchar(128) NOT NULL,
    scan_digest varchar(64) NOT NULL,
    purpose varchar(64) NOT NULL,
    grant_revision varchar(128) NOT NULL,
    message_unit jsonb NOT NULL,
    constraint_unit jsonb NOT NULL,
    message_classification varchar(32) NOT NULL,
    constraint_classification varchar(32) NOT NULL,
    message_entitlement_sha256 varchar(64) NOT NULL,
    message_entitlement_expires_at timestamptz NOT NULL,
    message_entitlement_revoked_at timestamptz,
    constraint_entitlement_sha256 varchar(64) NOT NULL,
    constraint_entitlement_expires_at timestamptz NOT NULL,
    constraint_entitlement_revoked_at timestamptz,
    valid_from timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (principal_id, project_id, message_id, constraint_id, scan_digest)
)
"""

_SEALS = """
CREATE TABLE knowledge.constraint_review_advisory_seals (
    principal_id varchar(128) NOT NULL,
    result_key varchar(64) NOT NULL,
    attempt_key varchar(64) NOT NULL,
    role varchar(16) NOT NULL,
    authorization_sha256 varchar(64) NOT NULL,
    seal_sha256 varchar(64) NOT NULL,
    seal bytea NOT NULL,
    PRIMARY KEY (principal_id, result_key),
    CONSTRAINT constraint_review_seals_attempt_unique UNIQUE (principal_id, attempt_key)
)
"""

_ASSERT_UNUSED = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM knowledge.constraint_review_local_grants LIMIT 1)
       OR EXISTS (SELECT FROM knowledge.constraint_review_advisory_seals LIMIT 1)
    THEN
        RAISE EXCEPTION 'owner review history exists; refusing to downgrade 2b90b55ba8a4'
            USING ERRCODE = 'restrict_violation';
    END IF;
END $$;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_GRANTS)
    op.execute(_SEALS)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "LOCK TABLE knowledge.constraint_review_local_grants, "
        "knowledge.constraint_review_advisory_seals IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_ASSERT_UNUSED)
    op.execute("DROP TABLE knowledge.constraint_review_advisory_seals RESTRICT")
    op.execute("DROP TABLE knowledge.constraint_review_local_grants RESTRICT")
