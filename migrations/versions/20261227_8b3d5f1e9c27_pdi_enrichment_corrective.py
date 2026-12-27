"""Project Document Intelligence: the enrichment corrective (EIX-1b, PDI 7b).

Revision ID: 8b3d5f1e9c27
Revises: 3f2f8e7a54d9
Create Date: 2026-12-27

Provisional: the parent and the identifier await the integrator's allocation.

The one revision of EIX-1b, on EIX-2's head `3f2f8e7a54d9`. It alters only
`knowledge.pdi_enrichment_jobs` and creates no table. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with `55P03`;
2. admits the eighth job status `summary_unavailable` (every part settled, the
   synthesis text refused twice): `a_pdi_enrichment_status_is_known` and
   `a_pdi_enrichment_claim_restores_a_resting_status` are restated with it, and
   `an_unavailable_pdi_summary_states_its_scope` holds such a job to a scope
   line, no summary text and never `complete`;
3. adds `telemetry` (JSONB object, counts only), every existing row `{}`, and
   `a_pdi_enrichment_telemetry_is_an_object`. The column has no default: every
   write names it.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no
backfill beyond the new column's empty object.

`downgrade` locks the table and refuses with `restrict_violation`, changing
nothing, while any job is (or was claimed from) `summary_unavailable`.
Otherwise it drops the column and its check and restores the seven statuses.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "8b3d5f1e9c27"
down_revision: str | None = "3f2f8e7a54d9"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_JOBS: Final = "LOCK TABLE knowledge.pdi_enrichment_jobs IN ACCESS EXCLUSIVE MODE"
_TABLE: Final = "pdi_enrichment_jobs"
_SCHEMA: Final = "knowledge"

_STATUSES_BEFORE: Final = (
    "status IN ('claimed', 'empty', 'enriched', 'enriching', 'failed', 'partial', 'queued')"
)
_STATUSES_AT: Final = (
    "status IN ('claimed', 'empty', 'enriched', 'enriching', 'failed', 'partial', 'queued', "
    "'summary_unavailable')"
)
_CLAIMED_FROM_BEFORE: Final = (
    "claimed_from IS NULL OR claimed_from IN ('queued', 'partial', 'enriched')"
)
_CLAIMED_FROM_AT: Final = (
    "claimed_from IS NULL OR claimed_from IN ('queued', 'partial', 'enriched', "
    "'summary_unavailable')"
)
_UNAVAILABLE: Final = (
    "status <> 'summary_unavailable' OR (summary_scope IS NOT NULL AND summary_text IS NULL "
    "AND tier IS NOT NULL AND NOT complete)"
)
_TELEMETRY: Final = "jsonb_typeof(telemetry) = 'object'"

#: `downgrade` refuses while any job is, or was claimed from, `summary_unavailable`.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
           SELECT 1 FROM knowledge.pdi_enrichment_jobs
            WHERE status = 'summary_unavailable'
               OR claimed_from = 'summary_unavailable') THEN
        RAISE EXCEPTION
          'summary_unavailable enrichment jobs exist; refusing to downgrade 8b3d5f1e9c27'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(name: str, expression: str) -> None:
    op.drop_constraint(name, _TABLE, schema=_SCHEMA, type_="check")
    op.create_check_constraint(name, _TABLE, expression, schema=_SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_JOBS)
    _restate("a_pdi_enrichment_status_is_known", _STATUSES_AT)
    _restate("a_pdi_enrichment_claim_restores_a_resting_status", _CLAIMED_FROM_AT)
    op.create_check_constraint(
        "an_unavailable_pdi_summary_states_its_scope", _TABLE, _UNAVAILABLE, schema=_SCHEMA
    )
    op.execute(
        "ALTER TABLE knowledge.pdi_enrichment_jobs "
        "ADD COLUMN telemetry JSONB NOT NULL DEFAULT '{}'::jsonb"
    )
    op.execute("ALTER TABLE knowledge.pdi_enrichment_jobs ALTER COLUMN telemetry DROP DEFAULT")
    op.create_check_constraint(
        "a_pdi_enrichment_telemetry_is_an_object", _TABLE, _TELEMETRY, schema=_SCHEMA
    )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_JOBS)
    op.execute(_REFUSE_DOWNGRADE)
    op.drop_constraint(
        "a_pdi_enrichment_telemetry_is_an_object", _TABLE, schema=_SCHEMA, type_="check"
    )
    op.execute("ALTER TABLE knowledge.pdi_enrichment_jobs DROP COLUMN telemetry")
    op.drop_constraint(
        "an_unavailable_pdi_summary_states_its_scope", _TABLE, schema=_SCHEMA, type_="check"
    )
    _restate("a_pdi_enrichment_claim_restores_a_resting_status", _CLAIMED_FROM_BEFORE)
    _restate("a_pdi_enrichment_status_is_known", _STATUSES_BEFORE)
