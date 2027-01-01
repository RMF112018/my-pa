"""The exchange with the researchers and the synthesizer outside (MPI-DDEP 08).

Revision ID: 4d9b7e2c6a15
Revises: 1a6e9f3b5c48
Create Date: 2026-12-30

Provisional: the parent and the identifier await the integrator's allocation.

* `knowledge.research_exchanges`: one row for each request, with the bytes that its folder holds,
  the roles that it asks and its times. An attempt of a prep job has one.
* `knowledge.research_exchange_wakes`: each wake that was laid for a role, and why it did not go
  out if that is certain. The hourly limit of the provider is counted here, over both pipelines:
  `BRIEFING` is the task that makes the daily notebook, and no Meeting wakes it.

Neither is one of the job tables whose open rows the daily briefing waits for.

* `a_research_record_stays` (`f0b7d24c8e16`) lets go of what belongs to a request that ended more
  than 14 days ago (the owner's rule of 2026-12-31); one that nobody closed ended when its
  synthesis was due. Until then, and for the policies, approvals
  and withdrawals for good, a record is still never changed or deleted.
* `forget_research_records` is the one way to delete them. A worker that is judged by these records
  has no right to write to their table, and gets none: it may only call this function, which takes
  what the trigger lets go of and nothing else. Nobody is granted it here.

Both tables are new and empty. Nothing that exists is granted or filled.

`downgrade` refuses with `restrict_violation` while a table holds a row, deleting nothing.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "4d9b7e2c6a15"
down_revision: str | None = "1a6e9f3b5c48"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_PRINCIPAL: Final = """CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"""
_TABLES: Final = {
    "research_exchanges": f"""
    CREATE TABLE knowledge.research_exchanges (
      principal_id TEXT NOT NULL,
      request_id TEXT NOT NULL,
      pipeline TEXT NOT NULL,
      roles TEXT[] NOT NULL,
      job_id TEXT,
      job_attempt INTEGER,
      body BYTEA NOT NULL,
      opened_at TIMESTAMP WITH TIME ZONE NOT NULL,
      lanes_due TIMESTAMP WITH TIME ZONE NOT NULL,
      synthesis_due TIMESTAMP WITH TIME ZONE NOT NULL,
      closed_at TIMESTAMP WITH TIME ZONE,
      outcome TEXT,
      CONSTRAINT research_exchanges_pkey PRIMARY KEY (principal_id, request_id),
      {_PRINCIPAL},
      CONSTRAINT a_research_exchange_id_names_a_folder CHECK (
          request_id ~ '^[A-Za-z0-9_-]{{8,80}}$'),
      CONSTRAINT a_research_exchange_pipeline_is_known CHECK (
          pipeline IN ('MPI-DDEP', 'SCI-EB')),
      CONSTRAINT a_research_exchange_asks_for_researchers CHECK (
          cardinality(roles) BETWEEN 1 AND 6 AND roles <@ ARRAY['DOCUMENTS', 'CORRESPONDENCE',
          'MEETINGS', 'PROJECT_CONTROLS', 'KNOWLEDGE_CAPTURE', 'ENTITY_RELATIONSHIP']),
      CONSTRAINT a_research_exchange_names_its_attempt CHECK (
          (job_id IS NULL) = (job_attempt IS NULL)),
      CONSTRAINT a_research_exchange_keeps_the_order_of_its_times CHECK (
          opened_at < lanes_due AND lanes_due < synthesis_due),
      CONSTRAINT a_research_exchange_is_closed_with_a_word CHECK (
          (closed_at IS NULL) = (outcome IS NULL)),
      CONSTRAINT one_research_exchange_per_attempt UNIQUE (principal_id, job_id, job_attempt)
    )
    """,
    "research_exchange_wakes": f"""
    CREATE TABLE knowledge.research_exchange_wakes (
      principal_id TEXT NOT NULL,
      nonce TEXT NOT NULL,
      request_id TEXT NOT NULL,
      role TEXT NOT NULL,
      attempt INTEGER NOT NULL,
      laid_at TIMESTAMP WITH TIME ZONE NOT NULL,
      not_sent TEXT,
      CONSTRAINT research_exchange_wakes_pkey PRIMARY KEY (principal_id, nonce),
      {_PRINCIPAL},
      CONSTRAINT a_research_wake_is_for_a_known_role CHECK (role IN (
          'DOCUMENTS', 'CORRESPONDENCE', 'MEETINGS', 'PROJECT_CONTROLS', 'KNOWLEDGE_CAPTURE',
          'ENTITY_RELATIONSHIP', 'SYNTHESIS', 'BRIEFING')),
      CONSTRAINT a_research_wake_is_for_a_known_attempt CHECK (attempt BETWEEN 1 AND 2),
      CONSTRAINT a_research_wake_is_for_a_request FOREIGN KEY (principal_id, request_id)
          REFERENCES knowledge.research_exchanges (principal_id, request_id) ON DELETE RESTRICT
    )
    """,
}
_INDEXES: Final = (
    "CREATE INDEX research_exchange_wakes_by_time ON knowledge.research_exchange_wakes"
    " (principal_id, laid_at)",
    "CREATE INDEX research_exchange_wakes_by_request ON knowledge.research_exchange_wakes"
    " (principal_id, request_id)",
)
_STAYS: Final = """
    CREATE OR REPLACE FUNCTION knowledge.a_research_record_stays() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'a research record is never changed or deleted'
        USING ERRCODE = 'restrict_violation';
    END; $$
    """
_STAYS_FOR_ITS_TIME: Final = """
    CREATE OR REPLACE FUNCTION knowledge.a_research_record_stays() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
      ended_before CONSTANT timestamptz := knowledge.research_store_clock() - INTERVAL '14 days';
    BEGIN
      IF TG_OP = 'DELETE' AND OLD.request_id IS NOT NULL AND OLD.written_at <= ended_before
         AND NOT EXISTS (
           SELECT 1 FROM knowledge.research_exchanges AS asked
           WHERE asked.principal_id = OLD.principal_id
             AND starts_with(asked.request_id, OLD.request_id || '-')
             AND COALESCE(asked.closed_at, asked.synthesis_due) > ended_before)
      THEN
        RETURN OLD;
      END IF;
      RAISE EXCEPTION 'a research record is never changed or deleted'
        USING ERRCODE = 'restrict_violation';
    END; $$
    """
_FORGET: Final = """
    CREATE FUNCTION knowledge.forget_research_records(of_principal text, ended_by timestamptz)
    RETURNS integer
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
      WITH gone AS (
        DELETE FROM knowledge.research_records AS kept
        WHERE kept.principal_id = of_principal AND kept.request_id IS NOT NULL
          AND kept.written_at
              <= LEAST(ended_by, knowledge.research_store_clock() - INTERVAL '14 days')
          AND NOT EXISTS (
            SELECT 1 FROM knowledge.research_exchanges AS asked
            WHERE asked.principal_id = kept.principal_id
              AND starts_with(asked.request_id, kept.request_id || '-')
              AND COALESCE(asked.closed_at, asked.synthesis_due)
                  > LEAST(ended_by, knowledge.research_store_clock() - INTERVAL '14 days'))
        RETURNING 1)
      SELECT count(*)::integer FROM gone;
    $$
    """
_CLOSED_TO_ALL: Final = (
    "REVOKE ALL ON FUNCTION knowledge.forget_research_records(text, timestamptz) FROM PUBLIC"
)
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      LOCK TABLE knowledge.research_exchanges, knowledge.research_exchange_wakes
        IN ACCESS EXCLUSIVE MODE;
      IF EXISTS (SELECT 1 FROM knowledge.research_exchanges) THEN
        RAISE EXCEPTION 'research exchange rows exist; refusing to downgrade 4d9b7e2c6a15'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for statement in (*_TABLES.values(), *_INDEXES, _STAYS_FOR_ITS_TIME, _FORGET, _CLOSED_TO_ALL):
        op.execute(statement)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute("DROP FUNCTION knowledge.forget_research_records(text, timestamptz)")
    op.execute(_STAYS)
    for name in reversed(_TABLES):
        op.execute(f"DROP TABLE knowledge.{name}")
