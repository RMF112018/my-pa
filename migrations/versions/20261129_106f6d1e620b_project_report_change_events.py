"""Project reports: the change-event family and the reconciliation view with IDs (WP4P-2).

Revision ID: 106f6d1e620b
Revises: 7f4d9ac28631
Create Date: 2026-11-29

The one additive revision of WP4P-2 (Manager ruling P2-8), on the sole head
`7f4d9ac28631`. Vocabulary only: no table, column, index, view, trigger,
function, `GRANT`, `REVOKE` or backfill. It admits

* the record family `change_events`,
* the family views `change_event_lines` (family `change_events`) and
  `reconciliation_with_ids` (family `change_order_reconciliation`),
* the line kind `change_event_line`,
* and (Amendment A1) the stated-total outcome `match_within_rounding`,

by restating, in order, the eight CHECKs of `0d4e247d03cb` that enumerate a
family, a view, the view-to-family pairs, a line kind or a stated-total
outcome (the `_restate` precedent: `DROP CONSTRAINT` then `ADD CONSTRAINT ...
CHECK`), and adding one CHECK:

1. `SET LOCAL lock_timeout = '10s'`, then `ACCESS EXCLUSIVE` on
   `project_report_derivations`, `project_report_records`,
   `project_report_lines` and `project_report_stated_totals`, in that order,
   held to commit;
2. `project_report_derivations`: `a_derivation_family_is_known`,
   `a_derivation_view_is_known`, `a_derivation_view_belongs_to_its_family`;
3. `project_report_records`: `a_report_record_family_is_known`;
4. `project_report_lines`: `a_report_line_family_is_known`,
   `a_report_line_view_is_known`, `a_report_line_kind_is_known`;
5. `project_report_stated_totals`: `a_stated_total_outcome_is_known`, then the
   new `a_rounded_stated_total_is_an_inexact_grand_sum` (a
   `match_within_rounding` total is a grand total holding both values, which
   differ). `a_matched_stated_total_equals_its_sum` is untouched, so `match`
   stays exact. The cross-check outcome CHECK is untouched: a cross-check is
   never `match_within_rounding`.

Every AT set is a frozen literal, sorted as `tables.py` renders it (the pairs
in the domain's view order), and every BEFORE text is a byte copy (whitespace
aside) of what `0d4e247d03cb` wrote. This revision imports nothing from the
live domain; the domain declares the same names in the same change. A widened
CHECK admits every existing row, so the upgrade validates without a backfill.
The cross-check role guard is unchanged: the buyout pair still reads the
`reconciliation` view only.

`downgrade` takes the same locks and refuses with `restrict_violation`,
deleting nothing, while any derivation, record, line or stated total names a
value this revision admits (the `3b3373d8268e` precedent: refuse rather than
delete evidence). Otherwise it drops the added CHECK and restores the eight
BEFORE checks in reverse order.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "106f6d1e620b"
down_revision: str | None = "7f4d9ac28631"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = (
    "LOCK TABLE knowledge.project_report_derivations, knowledge.project_report_records, "
    "knowledge.project_report_lines, knowledge.project_report_stated_totals "
    "IN ACCESS EXCLUSIVE MODE"
)

# ---- the closed sets, frozen ----------------------------------------------------

_FAMILIES_BEFORE: Final = (
    "'budget_changes', 'buyout', 'change_order_reconciliation', 'coordination_issues', "
    "'daily_log', 'meeting_items', 'observations', 'rfis'"
)
_FAMILIES_AT: Final = (
    "'budget_changes', 'buyout', 'change_events', 'change_order_reconciliation', "
    "'coordination_issues', 'daily_log', 'meeting_items', 'observations', 'rfis'"
)
_VIEWS_BEFORE: Final = (
    "'buyout_summary', 'by_code', 'by_status', 'delays', 'grouped_by_change', "
    "'linked_to_drawings', 'manpower', 'notes', 'oac', 'open_by_vendor', "
    "'open_outstanding', 'recently_closed', 'reconciliation', 'weather', "
    "'with_date_closed'"
)
_VIEWS_AT: Final = (
    "'buyout_summary', 'by_code', 'by_status', 'change_event_lines', 'delays', "
    "'grouped_by_change', 'linked_to_drawings', 'manpower', 'notes', 'oac', "
    "'open_by_vendor', 'open_outstanding', 'recently_closed', 'reconciliation', "
    "'reconciliation_with_ids', 'weather', 'with_date_closed'"
)
_PAIRS_BEFORE: Final = (
    "('meeting_items', 'oac'), ('observations', 'with_date_closed'), "
    "('observations', 'open_by_vendor'), ('coordination_issues', 'by_status'), "
    "('rfis', 'linked_to_drawings'), ('rfis', 'open_outstanding'), "
    "('rfis', 'recently_closed'), ('budget_changes', 'grouped_by_change'), "
    "('budget_changes', 'by_code'), ('buyout', 'buyout_summary'), "
    "('change_order_reconciliation', 'reconciliation'), ('daily_log', 'delays'), "
    "('daily_log', 'manpower'), ('daily_log', 'notes'), ('daily_log', 'weather')"
)
_PAIRS_AT: Final = (
    f"{_PAIRS_BEFORE}, ('change_events', 'change_event_lines'), "
    "('change_order_reconciliation', 'reconciliation_with_ids')"
)
_LINE_KINDS_BEFORE: Final = (
    "'budget_change', 'budget_change_line', 'budget_line', 'commitment', "
    "'commitment_change_order', 'commitment_co_line', 'delay', 'issue', 'item', "
    "'manpower', 'note', 'observation', 'prime_change_order', 'prime_pco_line', "
    "'rfi_drawing_link', 'rfi_row', 'vendor_only', 'weather'"
)
_LINE_KINDS_AT: Final = (
    "'budget_change', 'budget_change_line', 'budget_line', 'change_event_line', "
    "'commitment', 'commitment_change_order', 'commitment_co_line', 'delay', 'issue', "
    "'item', 'manpower', 'note', 'observation', 'prime_change_order', 'prime_pco_line', "
    "'rfi_drawing_link', 'rfi_row', 'vendor_only', 'weather'"
)

_OUTCOMES_BEFORE: Final = "'both_empty', 'match', 'mismatch', 'not_checked'"
_OUTCOMES_AT: Final = "'both_empty', 'match', 'match_within_rounding', 'mismatch', 'not_checked'"

#: `(table, constraint, BEFORE expression, AT expression)`, in upgrade order.
_RESTATED: Final = (
    (
        "project_report_derivations",
        "a_derivation_family_is_known",
        f"record_family IS NULL OR record_family IN ({_FAMILIES_BEFORE})",
        f"record_family IS NULL OR record_family IN ({_FAMILIES_AT})",
    ),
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
        "project_report_records",
        "a_report_record_family_is_known",
        f"record_family IN ({_FAMILIES_BEFORE})",
        f"record_family IN ({_FAMILIES_AT})",
    ),
    (
        "project_report_lines",
        "a_report_line_family_is_known",
        f"record_family IN ({_FAMILIES_BEFORE})",
        f"record_family IN ({_FAMILIES_AT})",
    ),
    (
        "project_report_lines",
        "a_report_line_view_is_known",
        f"family_view IN ({_VIEWS_BEFORE})",
        f"family_view IN ({_VIEWS_AT})",
    ),
    (
        "project_report_lines",
        "a_report_line_kind_is_known",
        f"line_kind IN ({_LINE_KINDS_BEFORE})",
        f"line_kind IN ({_LINE_KINDS_AT})",
    ),
    (
        "project_report_stated_totals",
        "a_stated_total_outcome_is_known",
        f"outcome IN ({_OUTCOMES_BEFORE})",
        f"outcome IN ({_OUTCOMES_AT})",
    ),
)

#: `(table, constraint, expression)` of the CHECK this revision adds (Amendment A1).
_ADDED: Final = (
    "project_report_stated_totals",
    "a_rounded_stated_total_is_an_inexact_grand_sum",
    "outcome <> 'match_within_rounding' OR (scope = 'grand' AND value IS NOT NULL "
    "AND computed_value IS NOT NULL AND computed_value <> value)",
)

# ---- downgrade -------------------------------------------------------------------

#: `downgrade` refuses while any row names what `7f4d9ac28631` cannot hold,
#: rather than deleting evidence to make the downgrade pass.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
           SELECT 1 FROM knowledge.project_report_derivations
            WHERE record_family IN ('change_events')
               OR family_view IN ('change_event_lines', 'reconciliation_with_ids'))
         OR EXISTS (
           SELECT 1 FROM knowledge.project_report_records
            WHERE record_family IN ('change_events'))
         OR EXISTS (
           SELECT 1 FROM knowledge.project_report_lines
            WHERE record_family IN ('change_events')
               OR family_view IN ('change_event_lines', 'reconciliation_with_ids')
               OR line_kind IN ('change_event_line'))
         OR EXISTS (
           SELECT 1 FROM knowledge.project_report_stated_totals
            WHERE outcome IN ('match_within_rounding')) THEN
        RAISE EXCEPTION 'change-event project-report rows exist; refusing to downgrade 106f6d1e620b'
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
    table, name, expression = _ADDED
    op.create_check_constraint(name, table, expression, schema=SCHEMA)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(_REFUSE_DOWNGRADE)
    table, name, _expression = _ADDED
    op.drop_constraint(name, table, schema=SCHEMA, type_="check")
    for table, name, before, _at in reversed(_RESTATED):
        _restate(table, name, before)
