"""What the WP-MS3 override revision `e8c38d87a8c4` adds to the WP-MS2 status tables.

`tests/schema/test_communication_status_migration.py` proves revision
`4c1d7e0b9a52` against `tables.py`; since `e8c38d87a8c4` the status tables'
declarations also carry the override projection columns and their
constraints, which `4c1d7e0b9a52` never builds. They are named here once
(frozen literals, never derived from `tables.py`), so the older revision's
test compares against the declarations without them. This is a helper module,
not a test module: pytest does not collect it.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import Index, MetaData, PrimaryKeyConstraint, Table

from my_pa.infrastructure.persistence.tables import (
    COMMUNICATIONS_STATUS_TABLES,
    communication_messages,
)

__all__ = [
    "OVERRIDE_COLUMNS",
    "OVERRIDE_CONSTRAINTS",
    "status_tables_before_overrides",
]

#: The three columns `e8c38d87a8c4` adds to both status tables.
OVERRIDE_COLUMNS: Final = frozenset(
    {"active_override_event_id", "active_override_recorded_at", "newer_activity_since_override"}
)
#: The constraints it adds, by table.
OVERRIDE_CONSTRAINTS: Final = {
    table: frozenset(
        {
            "active_override_event_id_is_an_opaque_identifier",
            f"a_{prefix}_status_override_time_has_its_event",
            f"a_{prefix}_status_override_basis_has_its_event",
            f"a_{prefix}_status_newer_activity_has_its_override",
            f"a_{prefix}_status_override_names_an_event_of_its_principal",
        }
    )
    for table, prefix in (
        ("communication_status_messages", "message"),
        ("communication_status_conversations", "conversation"),
    )
}


def status_tables_before_overrides() -> tuple[Table, ...]:
    """The three status tables as `4c1d7e0b9a52` builds them, in a metadata of their own."""
    metadata = MetaData()
    communication_messages.to_metadata(metadata)
    built: list[Table] = []
    for table in COMMUNICATIONS_STATUS_TABLES:
        dropped = OVERRIDE_CONSTRAINTS.get(table.name, frozenset())
        columns = [column._copy() for column in table.c if column.name not in OVERRIDE_COLUMNS]
        constraints = [
            constraint._copy()
            for constraint in table.constraints
            if not isinstance(constraint, PrimaryKeyConstraint)
            and str(constraint.name) not in dropped
        ]
        primary = table.primary_key
        keys = (
            []
            if any(column.primary_key for column in columns)
            else [PrimaryKeyConstraint(*primary.columns.keys(), name=primary.name)]
        )
        copy = Table(table.name, metadata, *columns, *constraints, *keys, schema=table.schema)
        for index in table.indexes:
            Index(index.name, *(copy.c[c.name] for c in index.columns), unique=index.unique)
        built.append(copy)
    return tuple(built)
