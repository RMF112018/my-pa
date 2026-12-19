"""Project reports: the flat RFI and observation register views.

Revision ID: c3a91e7b4d20
Revises: 7e3c5a91d2f4
Create Date: 2026-12-18

Vocabulary only: no table, column, index, view, trigger, function, `GRANT`,
`REVOKE` or backfill. It admits the family views `rfi_register` (family
`rfis`) and `observation_register` (family `observations`) by restating the
three CHECKs of `106f6d1e620b` that enumerate a view or the view-to-family
pairs. Families, line kinds and stated-total outcomes are unchanged, so those
CHECKs are not restated.

Every AT set is a frozen literal, sorted as `tables.py` renders it (the pairs
in the domain's view order), and every BEFORE text is the AT text
`106f6d1e620b` wrote. This revision imports nothing from the live domain.

`downgrade` takes the same locks and refuses with `restrict_violation`,
deleting nothing, while any derivation or line names a view this revision
admits.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "c3a91e7b4d20"
down_revision: str | None = "7e3c5a91d2f4"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = (
    "LOCK TABLE knowledge.project_report_derivations, knowledge.project_report_lines "
    "IN ACCESS EXCLUSIVE MODE"
)

_VIEWS_BEFORE: Final = (
    "'buyout_summary', 'by_code', 'by_status', 'change_event_lines', 'delays', "
    "'grouped_by_change', 'linked_to_drawings', 'manpower', 'notes', 'oac', "
    "'open_by_vendor', 'open_outstanding', 'recently_closed', 'reconciliation', "
    "'reconciliation_with_ids', 'weather', 'with_date_closed'"
)
_VIEWS_AT: Final = (
    "'buyout_summary', 'by_code', 'by_status', 'change_event_lines', 'delays', "
    "'grouped_by_change', 'linked_to_drawings', 'manpower', 'notes', 'oac', "
    "'observation_register', 'open_by_vendor', 'open_outstanding', 'recently_closed', "
    "'reconciliation', 'reconciliation_with_ids', 'rfi_register', 'weather', "
    "'with_date_closed'"
)
_PAIRS_BEFORE: Final = (
    "('meeting_items', 'oac'), ('observations', 'with_date_closed'), "
    "('observations', 'open_by_vendor'), ('coordination_issues', 'by_status'), "
    "('rfis', 'linked_to_drawings'), ('rfis', 'open_outstanding'), "
    "('rfis', 'recently_closed'), ('budget_changes', 'grouped_by_change'), "
    "('budget_changes', 'by_code'), ('buyout', 'buyout_summary'), "
    "('change_order_reconciliation', 'reconciliation'), ('daily_log', 'delays'), "
    "('daily_log', 'manpower'), ('daily_log', 'notes'), ('daily_log', 'weather'), "
    "('change_events', 'change_event_lines'), "
    "('change_order_reconciliation', 'reconciliation_with_ids')"
)
_PAIRS_AT: Final = (
    f"{_PAIRS_BEFORE}, ('rfis', 'rfi_register'), ('observations', 'observation_register')"
)

#: `(table, constraint, BEFORE expression, AT expression)`, in upgrade order.
_RESTATED: Final = (
    (
        "project_report_derivations",
        "a_derivation_view_is_known",
        f"family_view IS NULL OR family_view IN ({_VIEWS_BEFORE})",
        f"family_view IS NULL OR family_view IN ({_VIEWS_AT})",
    ),
    (
        "project_report_derivations",
        "a_derivation_view_belongs_to_its_family",
        f"family_view IS NULL OR (record_family, family_view) IN ({_PAIRS_BEFORE})",
        f"family_view IS NULL OR (record_family, family_view) IN ({_PAIRS_AT})",
    ),
    (
        "project_report_lines",
        "a_report_line_view_is_known",
        f"family_view IN ({_VIEWS_BEFORE})",
        f"family_view IN ({_VIEWS_AT})",
    ),
)

_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
           SELECT 1 FROM knowledge.project_report_derivations
            WHERE family_view IN ('observation_register', 'rfi_register'))
         OR EXISTS (
           SELECT 1 FROM knowledge.project_report_lines
            WHERE family_view IN ('observation_register', 'rfi_register')) THEN
        RAISE EXCEPTION
          'register-view project-report rows exist; refusing to downgrade c3a91e7b4d20'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(table: str, name: str, expression: str) -> None:
    op.drop_constraint(name, table, schema=SCHEMA, type_="check")
    op.create_check_constraint(name, table, expression, schema=SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    for table, name, _before, at in _RESTATED:
        _restate(table, name, at)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(_REFUSE_DOWNGRADE)
    for table, name, before, _at in reversed(_RESTATED):
        _restate(table, name, before)
