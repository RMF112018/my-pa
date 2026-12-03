"""Pure vocabulary for the pairing of an external log row with a Constraint (WP-CEREF).

A pairing joins a key the owner of an external constraints log issues (a
workbook's item ID) to a Constraint, so the map lives in My PA and a connected
client reads and maintains it through `constraint_external_refs.*` without
opening a file. This module holds the closed sets and shape rules only; it
reads no row, opens no workbook and calls no provider.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

__all__ = [
    "EXTERNAL_KINDS",
    "MAX_EXTERNAL_REF_BATCH",
    "MAX_EXTERNAL_ROW_KEY",
    "MAX_EXTERNAL_ROW_LABEL",
    "MAX_EXTERNAL_SCOPE",
    "ExternalRefBindOutcome",
    "ExternalRefOrigin",
    "is_opaque_external_token",
]

#: The one external system a pairing can name today: an Excel workbook.
EXTERNAL_KINDS: Final = ("excel_workbook",)

#: The most pairings one `bind`, or row keys one `resolve`, may carry. Equal to
#: the sync preview's row limit, so a whole log fits in one call.
MAX_EXTERNAL_REF_BATCH: Final = 100
MAX_EXTERNAL_SCOPE: Final = 1024
MAX_EXTERNAL_ROW_KEY: Final = 256
MAX_EXTERNAL_ROW_LABEL: Final = 256


class ExternalRefOrigin(StrEnum):
    """Who made a pairing: a connected client, or the operator's own command line."""

    CLIENT = "client"
    OPERATOR = "operator"


class ExternalRefBindOutcome(StrEnum):
    """The disposition of one pairing in a `bind`; refusals are outcomes, never errors."""

    CREATED = "created"
    UNCHANGED = "unchanged"
    ROW_KEY_TAKEN = "row_key_taken"
    CONSTRAINT_ALREADY_BOUND = "constraint_already_bound"
    CONSTRAINT_NOT_FOUND = "constraint_not_found"


def is_opaque_external_token(value: object, maximum: int) -> bool:
    """A non-empty string with no whitespace, at most `maximum` characters.

    The shape the database CHECKs state for a scope and a row key: an opaque
    key the log's owner issues, never a cell coordinate or a sentence.
    """
    return (
        isinstance(value, str)
        and 1 <= len(value) <= maximum
        and not any(character.isspace() for character in value)
    )
