"""The prep worker's stages and the stores of the research roles (MPI-DDEP 07).

Revision ID: f0b7d24c8e16
Revises: e5a1c93d7f20
Create Date: 2026-12-28

Provisional: the parent and the identifier await the integrator's allocation.

* `knowledge.prep_worker_runs`: one row for each piece of work of a prep worker, with its stage.
  A worker has one open row, and an attempt of a job has one row.
* `knowledge.prep_research_attempts`, `prep_research_returns`, `prep_research_earlier`: which
  research attempts were used, what a researcher handed in, and what a refresh follows.
* `knowledge.research_role_members`: which database login is the owner, a controller, a reader or
  a worker of a principal. Only the owner of the table writes it.
* `knowledge.research_records`: what these logins stored. **The database says who wrote a record
  and when, and what its digest is**, whatever the writer gave. A login stores only the kinds of
  its own part; no row is changed, deleted or truncated.

Two functions that are new decide this; `research_store_clock` is the moment that they store.
Nothing that exists is altered, granted or filled. No login is created and nobody is a member: an
operator does both, with a decision of its own.

`downgrade` refuses with `restrict_violation` while a table holds a row, deleting nothing.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "f0b7d24c8e16"
down_revision: str | None = "e5a1c93d7f20"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_PRINCIPAL: Final = """CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"""
_MEETING: Final = """CONSTRAINT meeting_id_is_an_opaque_identifier CHECK (
          meeting_id ~ '^mtg_[A-Za-z0-9]{8,64}$')"""
_TABLES: Final = {
    "prep_worker_runs": f"""
    CREATE TABLE knowledge.prep_worker_runs (
      principal_id TEXT NOT NULL,
      run_id TEXT NOT NULL,
      worker TEXT NOT NULL,
      stage TEXT NOT NULL,
      is_open BOOLEAN NOT NULL,
      job_id TEXT,
      attempt INTEGER,
      row_version INTEGER NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      body JSONB NOT NULL,
      CONSTRAINT prep_worker_runs_pkey PRIMARY KEY (principal_id, run_id),
      {_PRINCIPAL},
      CONSTRAINT a_prep_worker_run_id_is_a_digest CHECK (run_id ~ '^pwr_[0-9a-f]{{32}}$'),
      CONSTRAINT a_prep_worker_has_a_name CHECK (length(worker) BETWEEN 1 AND 100),
      CONSTRAINT a_prep_worker_run_stage_is_known CHECK (stage IN (
          'claiming', 'wanting_request', 'researching', 'handing_over', 'ended')),
      CONSTRAINT a_prep_worker_run_ends_once CHECK (is_open = (stage <> 'ended')),
      CONSTRAINT a_prep_worker_run_has_its_job CHECK (
          (job_id IS NULL) = (attempt IS NULL) AND (job_id IS NOT NULL OR stage IN (
          'claiming', 'ended'))),
      CONSTRAINT a_prep_worker_run_version_is_positive CHECK (row_version >= 1),
      CONSTRAINT one_prep_worker_run_per_attempt UNIQUE (principal_id, job_id, attempt)
    )
    """,
    "prep_research_attempts": f"""
    CREATE TABLE knowledge.prep_research_attempts (
      principal_id TEXT NOT NULL,
      attempt_id TEXT NOT NULL,
      used_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      CONSTRAINT prep_research_attempts_pkey PRIMARY KEY (principal_id, attempt_id),
      {_PRINCIPAL},
      CONSTRAINT a_research_attempt_has_a_name CHECK (length(attempt_id) BETWEEN 1 AND 200)
    )
    """,
    "prep_research_returns": f"""
    CREATE TABLE knowledge.prep_research_returns (
      principal_id TEXT NOT NULL,
      job_id TEXT NOT NULL,
      attempt INTEGER NOT NULL,
      sha256 TEXT NOT NULL,
      body BYTEA NOT NULL,
      returned_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      CONSTRAINT prep_research_returns_pkey PRIMARY KEY (principal_id, job_id, attempt),
      {_PRINCIPAL},
      CONSTRAINT a_research_return_has_its_own_digest CHECK (
          sha256 = encode(sha256(body), 'hex')),
      CONSTRAINT a_research_return_answers_a_run FOREIGN KEY (principal_id, job_id, attempt)
          REFERENCES knowledge.prep_worker_runs (principal_id, job_id, attempt)
          ON DELETE RESTRICT
    )
    """,
    "prep_research_earlier": f"""
    CREATE TABLE knowledge.prep_research_earlier (
      principal_id TEXT NOT NULL,
      meeting_id TEXT NOT NULL,
      body BYTEA NOT NULL,
      kept_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      CONSTRAINT prep_research_earlier_pkey PRIMARY KEY (principal_id, meeting_id),
      {_PRINCIPAL},
      {_MEETING},
      CONSTRAINT earlier_research_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """,
    "research_role_members": f"""
    CREATE TABLE knowledge.research_role_members (
      principal_id TEXT NOT NULL,
      member TEXT NOT NULL,
      part TEXT NOT NULL,
      granted_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      revoked_at TIMESTAMP WITH TIME ZONE,
      CONSTRAINT research_role_members_pkey PRIMARY KEY (principal_id, member),
      {_PRINCIPAL},
      CONSTRAINT a_research_member_has_a_name CHECK (length(member) BETWEEN 1 AND 63),
      CONSTRAINT a_research_part_is_known CHECK (
          part IN ('owner', 'controller', 'reader', 'worker')),
      CONSTRAINT a_research_member_is_revoked_after_its_grant CHECK (
          revoked_at IS NULL OR revoked_at >= granted_at)
    )
    """,
    "research_records": f"""
    CREATE TABLE knowledge.research_records (
      principal_id TEXT NOT NULL,
      record_no BIGINT GENERATED ALWAYS AS IDENTITY,
      kind TEXT NOT NULL,
      request_id TEXT,
      name TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      body BYTEA NOT NULL,
      written_by TEXT NOT NULL,
      written_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT research_records_pkey PRIMARY KEY (principal_id, record_no),
      {_PRINCIPAL},
      CONSTRAINT a_research_record_kind_is_known CHECK (kind IN (
          'request', 'policy', 'authorization', 'approval', 'evidence', 'capture', 'judgement',
          'finished', 'withdrawal')),
      CONSTRAINT a_research_record_has_a_name CHECK (length(name) BETWEEN 1 AND 400),
      CONSTRAINT a_research_record_belongs_to_a_request CHECK (
          request_id IS NOT NULL OR kind IN ('policy', 'approval', 'withdrawal'))
    )
    """,
}
_INDEXES: Final = (
    "CREATE UNIQUE INDEX one_open_run_per_prep_worker ON knowledge.prep_worker_runs"
    " (principal_id, worker) WHERE is_open",
    "CREATE INDEX research_records_by_request ON knowledge.research_records"
    " (principal_id, request_id, kind)",
    "CREATE INDEX research_records_by_name ON knowledge.research_records"
    " (principal_id, kind, name)",
)
_FUNCTIONS: Final = (
    """
    CREATE FUNCTION knowledge.research_store_clock() RETURNS timestamptz
    LANGUAGE sql VOLATILE AS $$ SELECT pg_catalog.clock_timestamp() $$
    """,
    """
    CREATE FUNCTION knowledge.a_research_record_names_its_writer() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
      mine text;
      wanted text;
    BEGIN
      -- `session_user` is who logged in; neither SET ROLE nor this function changes it.
      SELECT m.part INTO mine FROM knowledge.research_role_members m
       WHERE m.principal_id = NEW.principal_id AND m.member = session_user::text
         AND m.revoked_at IS NULL;
      IF NEW.kind = 'withdrawal' THEN
        -- Of a record that this very login wrote.
        SELECT mine INTO wanted FROM knowledge.research_records r
         WHERE r.principal_id = NEW.principal_id AND r.sha256 = NEW.name
           AND r.written_by = session_user::text LIMIT 1;
      ELSE
        wanted := CASE NEW.kind
          WHEN 'approval' THEN 'owner'
          WHEN 'request' THEN 'controller'
          WHEN 'policy' THEN 'controller'
          WHEN 'authorization' THEN 'controller'
          ELSE 'reader' END;
      END IF;
      IF mine IS NULL OR wanted IS NULL OR mine <> wanted OR mine = 'worker' THEN
        RAISE EXCEPTION 'this login may not store such a research record'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
      NEW.written_by := session_user::text;
      NEW.written_at := knowledge.research_store_clock();
      NEW.sha256 := encode(sha256(NEW.body), 'hex');
      RETURN NEW;
    END; $$
    """,
    """
    CREATE FUNCTION knowledge.a_research_record_stays() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'a research record is never changed or deleted'
        USING ERRCODE = 'restrict_violation';
    END; $$
    """,
)
_TRIGGERS: Final = (
    "CREATE TRIGGER a_research_record_names_its_writer BEFORE INSERT ON knowledge.research_records"
    " FOR EACH ROW EXECUTE FUNCTION knowledge.a_research_record_names_its_writer()",
    "CREATE TRIGGER a_research_record_stays BEFORE UPDATE OR DELETE ON knowledge.research_records"
    " FOR EACH ROW EXECUTE FUNCTION knowledge.a_research_record_stays()",
    "CREATE TRIGGER research_records_are_not_truncated BEFORE TRUNCATE ON"
    " knowledge.research_records"
    " FOR EACH STATEMENT EXECUTE FUNCTION knowledge.a_research_record_stays()",
)
_NAMES: Final = ", ".join(f"knowledge.{name}" for name in _TABLES)
_ANY: Final = " OR ".join(f"EXISTS (SELECT 1 FROM knowledge.{name})" for name in _TABLES)  # noqa: S608
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      LOCK TABLE {_NAMES} IN ACCESS EXCLUSIVE MODE;
      IF {_ANY} THEN
        RAISE EXCEPTION 'prep service rows exist; refusing to downgrade f0b7d24c8e16'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for statement in (*_TABLES.values(), *_INDEXES, *_FUNCTIONS, *_TRIGGERS):
        op.execute(statement)
    op.execute("REVOKE ALL ON knowledge.research_records, knowledge.research_role_members"
               " FROM PUBLIC")  # fmt: skip


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    for name in ("prep_research_returns", *(n for n in _TABLES if n != "prep_research_returns")):
        op.execute(f"DROP TABLE knowledge.{name}")
    for name in ("a_research_record_names_its_writer", "a_research_record_stays",
                 "research_store_clock"):  # fmt: skip
        op.execute(f"DROP FUNCTION knowledge.{name}()")
