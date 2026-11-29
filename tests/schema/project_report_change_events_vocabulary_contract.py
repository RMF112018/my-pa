"""The one home of the WP4P-2 project-report vocabulary (Manager ruling P2-8).

The single WP4P-2 revision `106f6d1e620b` restates the eight `0d4e247d03cb`
CHECKs that enumerate a record family, a family view, the view-to-family pairs
or a line kind, admitting exactly these names; the domain declares them in the
same change, so there is no schema-ahead gap. Amendment A1 adds the stated-total
outcome `match_within_rounding` and one CHECK. `0d4e247d03cb`'s own freeze test
sets them aside as admitted later. Frozen literals, never derived from the
enums they are checked against. This is a helper module, not a test module:
pytest does not collect it.
"""

from __future__ import annotations

from typing import Final

WP4P2_FAMILIES: Final[frozenset[str]] = frozenset({"change_events"})
WP4P2_VIEWS: Final[frozenset[str]] = frozenset({"change_event_lines", "reconciliation_with_ids"})
WP4P2_PAIRS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("change_events", "change_event_lines"),
        ("change_order_reconciliation", "reconciliation_with_ids"),
    }
)
WP4P2_LINE_KINDS: Final[frozenset[str]] = frozenset({"change_event_line"})
#: Amendment A1: a stated-total outcome only (a cross-check never takes it).
WP4P2_OUTCOMES: Final[frozenset[str]] = frozenset({"match_within_rounding"})
#: `(table, constraint)` of each CHECK `106f6d1e620b` restates, in its order.
WP4P2_RESTATED: Final[tuple[tuple[str, str], ...]] = (
    ("project_report_derivations", "a_derivation_family_is_known"),
    ("project_report_derivations", "a_derivation_view_is_known"),
    ("project_report_derivations", "a_derivation_view_belongs_to_its_family"),
    ("project_report_records", "a_report_record_family_is_known"),
    ("project_report_lines", "a_report_line_family_is_known"),
    ("project_report_lines", "a_report_line_view_is_known"),
    ("project_report_lines", "a_report_line_kind_is_known"),
    ("project_report_stated_totals", "a_stated_total_outcome_is_known"),
)
#: `(table, constraint)` of the CHECK `106f6d1e620b` adds (Amendment A1).
WP4P2_ADDED: Final[tuple[str, str]] = (
    "project_report_stated_totals",
    "a_rounded_stated_total_is_an_inexact_grand_sum",
)
