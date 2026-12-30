"""What watches the prep service: heartbeats, alerts, their receiver, enrolment, uploads.

Revision ID: 1a6e9f3b5c48
Revises: f0b7d24c8e16
Create Date: 2026-12-28

Provisional: the parent and the identifier await the integrator's allocation.

* `knowledge.prep_service_heartbeats`: when each part last ended a turn without an error.
* `knowledge.prep_service_alerts`: one row for one fact that somebody has to know, whoever found
  it and how often. Its states are those of the notices of held refreshes.
* `knowledge.prep_notice_inbox`: the receiver inside My PA. A notice is there once by its id;
  `acknowledged_at` is set when a person has seen it.
* `knowledge.prep_enrollment_checks`: each check of a series before the new step may own it, with
  every reason against. The last one counts.
* `knowledge.notebook_upload_attempts`: each upload that was begun, beside the record in the
  attempts' folder. A lost volume then never frees a path for a second upload.

All are new and empty. Nothing that exists is altered, granted or filled.

`downgrade` refuses with `restrict_violation` while a table holds a row, deleting nothing.

Applying this revision to a persistent, shared or production database requires separate
operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "1a6e9f3b5c48"
down_revision: str | None = "f0b7d24c8e16"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_PRINCIPAL: Final = """CONSTRAINT principal_id_is_an_opaque_identifier CHECK (
          principal_id ~ '^prn_[A-Za-z0-9]{8,64}$')"""
_TABLES: Final = {
    "prep_service_heartbeats": f"""
    CREATE TABLE knowledge.prep_service_heartbeats (
      principal_id TEXT NOT NULL,
      part TEXT NOT NULL,
      at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_service_heartbeats_pkey PRIMARY KEY (principal_id, part),
      {_PRINCIPAL},
      CONSTRAINT a_prep_service_part_has_a_name CHECK (length(part) BETWEEN 1 AND 60)
    )
    """,
    "prep_service_alerts": f"""
    CREATE TABLE knowledge.prep_service_alerts (
      principal_id TEXT NOT NULL,
      notice_id TEXT NOT NULL,
      kind TEXT NOT NULL,
      meeting_id TEXT,
      state TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      next_attempt_at TIMESTAMP WITH TIME ZONE,
      row_version INTEGER NOT NULL,
      body JSONB NOT NULL,
      CONSTRAINT prep_service_alerts_pkey PRIMARY KEY (principal_id, notice_id),
      {_PRINCIPAL},
      CONSTRAINT a_prep_alert_id_is_a_digest CHECK (notice_id ~ '^ntc_[0-9a-f]{{32}}$'),
      CONSTRAINT a_prep_alert_kind_is_a_word CHECK (kind ~ '^[a-z_]{{3,40}}$'),
      CONSTRAINT a_prep_alert_state_is_known CHECK (
          state IN ('pending', 'sending', 'uncertain', 'sent', 'withdrawn')),
      CONSTRAINT a_prep_alert_that_is_being_told_has_a_lease CHECK (
          state <> 'sending' OR next_attempt_at IS NOT NULL),
      CONSTRAINT a_prep_alert_row_version_is_positive CHECK (row_version >= 1),
      CONSTRAINT a_prep_alert_belongs_to_a_meeting_of_its_principal FOREIGN KEY (
          meeting_id, principal_id) REFERENCES knowledge.meetings (meeting_id, principal_id)
          ON DELETE RESTRICT
    )
    """,
    "prep_notice_inbox": f"""
    CREATE TABLE knowledge.prep_notice_inbox (
      principal_id TEXT NOT NULL,
      notice_id TEXT NOT NULL,
      content JSONB NOT NULL,
      received_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      acknowledged_at TIMESTAMP WITH TIME ZONE,
      acknowledged_by TEXT,
      CONSTRAINT prep_notice_inbox_pkey PRIMARY KEY (principal_id, notice_id),
      {_PRINCIPAL},
      CONSTRAINT a_received_notice_id_is_a_digest CHECK (notice_id ~ '^ntc_[0-9a-f]{{32}}$'),
      CONSTRAINT a_notice_is_acknowledged_by_somebody CHECK (
          (acknowledged_at IS NULL) = (acknowledged_by IS NULL))
    )
    """,
    "prep_enrollment_checks": f"""
    CREATE TABLE knowledge.prep_enrollment_checks (
      principal_id TEXT NOT NULL,
      check_no BIGINT GENERATED ALWAYS AS IDENTITY,
      meeting_series_id TEXT NOT NULL,
      settings_sha256 TEXT NOT NULL,
      passed BOOLEAN NOT NULL,
      reasons JSONB NOT NULL,
      checked_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT prep_enrollment_checks_pkey PRIMARY KEY (principal_id, check_no),
      {_PRINCIPAL},
      CONSTRAINT a_prep_enrollment_names_a_series CHECK (
          meeting_series_id ~ '^mser_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_prep_enrollment_names_its_settings CHECK (
          settings_sha256 ~ '^[0-9a-f]{{64}}$'),
      CONSTRAINT a_prep_enrollment_passes_without_a_reason CHECK (
          jsonb_typeof(reasons) = 'array' AND passed = (jsonb_array_length(reasons) = 0))
    )
    """,
    "notebook_upload_attempts": f"""
    CREATE TABLE knowledge.notebook_upload_attempts (
      principal_id TEXT NOT NULL,
      path_sha256 TEXT NOT NULL,
      edition_id TEXT NOT NULL,
      document_id TEXT NOT NULL,
      pdf_sha256 TEXT NOT NULL,
      acknowledged BOOLEAN DEFAULT false NOT NULL,
      begun_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
      CONSTRAINT notebook_upload_attempts_pkey PRIMARY KEY (principal_id, path_sha256),
      {_PRINCIPAL},
      CONSTRAINT an_upload_attempt_has_digests CHECK (
          path_sha256 ~ '^[0-9a-f]{{64}}$' AND pdf_sha256 ~ '^[0-9a-f]{{64}}$'),
      CONSTRAINT one_upload_attempt_per_document UNIQUE (principal_id, document_id)
    )
    """,
}
_INDEXES: Final = (
    "CREATE INDEX prep_service_alerts_to_tell ON knowledge.prep_service_alerts"
    " (principal_id, created_at) WHERE state IN ('pending', 'sending', 'uncertain')",
    "CREATE INDEX prep_enrollment_checks_by_series ON knowledge.prep_enrollment_checks"
    " (principal_id, meeting_series_id, check_no)",
)
_NAMES: Final = ", ".join(f"knowledge.{name}" for name in _TABLES)
_ANY: Final = " OR ".join(f"EXISTS (SELECT 1 FROM knowledge.{name})" for name in _TABLES)  # noqa: S608
_REFUSE_DOWNGRADE: Final = f"""
    DO $$
    BEGIN
      LOCK TABLE {_NAMES} IN ACCESS EXCLUSIVE MODE;
      IF {_ANY} THEN
        RAISE EXCEPTION 'prep watch rows exist; refusing to downgrade 1a6e9f3b5c48'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for statement in (*_TABLES.values(), *_INDEXES):
        op.execute(statement)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_DOWNGRADE)
    for name in _TABLES:
        op.execute(f"DROP TABLE knowledge.{name}")
