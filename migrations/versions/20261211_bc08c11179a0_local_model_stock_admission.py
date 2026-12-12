"""Register internal local-model admission and completion receipts.

Revision ID: bc08c11179a0
Revises: 6a1d0c3e9b47
Create Date: 2026-12-11

Store fenced host admission metadata and opaque completion references. No
source text, prompt, model response, connector capability or grant is added.
The downgrade may remove the two empty tables. It must preserve receipts and
admission history after the tables have been used.
"""

from __future__ import annotations

from alembic import op

revision: str = "bc08c11179a0"
down_revision: str | None = "6a1d0c3e9b47"
branch_labels: str | None = None
depends_on: str | None = None


_ADMISSION = """
CREATE TABLE knowledge.local_model_admission_requests (
    host_id varchar(128) NOT NULL,
    request_id varchar(128) NOT NULL,
    consumer_id varchar(128) NOT NULL,
    intent_sha256 varchar(64) NOT NULL,
    policy_revision varchar(128) NOT NULL,
    policy_sha256 varchar(64) NOT NULL,
    window_ms bigint NOT NULL,
    queued_at_ms bigint NOT NULL,
    deadline_ms bigint NOT NULL,
    attempt_ms bigint NOT NULL,
    max_attempts bigint NOT NULL,
    setup_ms bigint NOT NULL,
    peak_memory_bytes bigint NOT NULL,
    compute_ms bigint NOT NULL,
    state varchar(12) NOT NULL,
    granted_at_ms bigint,
    grant_order bigint,
    granted_lane varchar(12),
    fence varchar(32),
    expires_at_ms bigint,
    drained_at_ms bigint,
    publication_completed boolean NOT NULL DEFAULT false,
    stock_dispatch_claimed boolean NOT NULL DEFAULT false,
    runtime_incarnation_sha256 varchar(64),
    recovery_id varchar(128),
    recovery_operator_id varchar(128),
    recovery_evidence_sha256 varchar(64),
    recovery_kind varchar(24),
    PRIMARY KEY (host_id, request_id),
    CONSTRAINT local_model_admission_bounds CHECK (
        window_ms > 0 AND queued_at_ms >= 0 AND deadline_ms > queued_at_ms
        AND attempt_ms > 0 AND max_attempts > 0 AND setup_ms >= 0
        AND peak_memory_bytes > 0 AND compute_ms > 0
    ),
    CONSTRAINT local_model_admission_state_shape CHECK (
        (state = 'queued' AND granted_at_ms IS NULL AND grant_order IS NULL
         AND granted_lane IS NULL AND fence IS NULL AND expires_at_ms IS NULL)
        OR (state IN ('reserved', 'uncertain', 'drained') AND granted_at_ms IS NOT NULL
            AND grant_order IS NOT NULL AND grant_order > 0 AND granted_lane IS NOT NULL
            AND granted_lane IN ('interactive', 'background') AND fence IS NOT NULL
            AND fence ~ '^[0-9a-f]{32}$' AND granted_at_ms >= queued_at_ms
            AND granted_at_ms < deadline_ms AND expires_at_ms IS NOT NULL
            AND expires_at_ms > granted_at_ms)
    ),
    CONSTRAINT local_model_admission_drain_shape CHECK (
        (state = 'drained') = (drained_at_ms IS NOT NULL)
        AND (drained_at_ms IS NULL OR drained_at_ms >= granted_at_ms)
    ),
    CONSTRAINT local_model_admission_publication_shape CHECK (
        NOT publication_completed OR state = 'drained'
    ),
    CONSTRAINT local_model_admission_runtime_shape CHECK (
        runtime_incarnation_sha256 IS NULL
        OR (state <> 'queued' AND runtime_incarnation_sha256 ~ '^[0-9a-f]{64}$')
    ),
    CONSTRAINT local_model_admission_stock_claim_shape CHECK (
        NOT stock_dispatch_claimed OR
        (state <> 'queued' AND runtime_incarnation_sha256 IS NOT NULL)
    ),
    CONSTRAINT local_model_admission_recovery_shape CHECK (
        (recovery_id IS NULL AND recovery_operator_id IS NULL
         AND recovery_evidence_sha256 IS NULL AND recovery_kind IS NULL)
        OR (recovery_id IS NOT NULL AND recovery_operator_id IS NOT NULL
            AND recovery_evidence_sha256 IS NOT NULL AND recovery_kind IS NOT NULL
            AND recovery_evidence_sha256 ~ '^[0-9a-f]{64}$'
            AND recovery_kind IN ('runtime_finished', 'runtime_cancelled', 'fenced_absence')
            AND state = 'drained' AND NOT publication_completed
            AND runtime_incarnation_sha256 IS NOT NULL)
    ),
    CONSTRAINT local_model_admission_grant_order UNIQUE (host_id, grant_order),
    CONSTRAINT local_model_admission_recovery_unique UNIQUE (host_id, recovery_id)
)
"""

_RECEIPTS = """
CREATE TABLE knowledge.local_model_execution_receipts (
    principal_id varchar(128) NOT NULL,
    result_key varchar(64) NOT NULL,
    attempt_key varchar(64) NOT NULL,
    domain_result_id varchar(128) NOT NULL,
    domain_result_sha256 varchar(64) NOT NULL,
    PRIMARY KEY (principal_id, result_key),
    CONSTRAINT local_model_execution_attempt_unique UNIQUE (principal_id, attempt_key)
)
"""

_ASSERT_UNUSED = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM knowledge.local_model_admission_requests LIMIT 1)
       OR EXISTS (SELECT FROM knowledge.local_model_execution_receipts LIMIT 1)
    THEN
        RAISE EXCEPTION 'local model history exists; refusing to downgrade bc08c11179a0'
            USING ERRCODE = 'restrict_violation';
    END IF;
END $$;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_ADMISSION)
    op.execute(_RECEIPTS)
    op.create_index(
        "local_model_admission_state_idx",
        "local_model_admission_requests",
        ["host_id", "state", "deadline_ms"],
        schema="knowledge",
    )
    op.create_index(
        "local_model_admission_window_idx",
        "local_model_admission_requests",
        ["host_id", "drained_at_ms"],
        schema="knowledge",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "LOCK TABLE knowledge.local_model_admission_requests, "
        "knowledge.local_model_execution_receipts IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(_ASSERT_UNUSED)
    op.execute("DROP TABLE knowledge.local_model_execution_receipts RESTRICT")
    op.execute("DROP TABLE knowledge.local_model_admission_requests RESTRICT")
