"""The communications tables hold no raw body, no raw HTML and no display name (ADR-022 dec. 10).

Manager ruling m13. `communication_messages.search_text` is the one text column
the plane stores beyond the subject: the bounded, derived projection of contract
section 6, never the body. The `body_*` columns that do exist describe a body --
its state, digest and byte count -- and never hold it. Read off the declarations
in `tables.py`, which the schema tests prove equal to the revision.

WP-MS1 adds the two signal tables (D0 finding F-D): Outlook's last verb is
stored as its code, never its name, so no signal column says `name`; and every
text column of the two is argued below, so a new one has to be argued here.

WP-MS2 adds the three status tables (D0 section 3, "Guards"): closed codes,
message ids, Outlook's verb code and flag times, and digests. Every text column
of the three is argued below too; none holds a subject, a note or an address.

WP-MS3 adds the override events table and the override projection columns
(D0 section 3, "Guards"; the ADR-022 amendment, ruling Q1). Every text column
is argued below; `reason` is the one owner-authored free-text column: a product
annotation the owner writes, never mail content.
"""

from __future__ import annotations

import re
from typing import Final

from sqlalchemy import ARRAY, Text

from my_pa.infrastructure.persistence.tables import (
    COMMUNICATIONS_INGESTION_TABLES,
    COMMUNICATIONS_SIGNAL_TABLES,
    COMMUNICATIONS_STATUS_OVERRIDE_TABLES,
    COMMUNICATIONS_STATUS_TABLES,
)

_TABLES: Final = (
    *COMMUNICATIONS_INGESTION_TABLES,
    *COMMUNICATIONS_SIGNAL_TABLES,
    *COMMUNICATIONS_STATUS_TABLES,
    *COMMUNICATIONS_STATUS_OVERRIDE_TABLES,
)

#: Every column of the twelve tables whose name says `body`, `html`, `name`,
#: `display`, `content` or `raw`, and why it is not content.
_DESCRIBES_CONTENT_WITHOUT_HOLDING_IT: Final = {
    ("communication_messages", "body_state"): "a closed state",
    ("communication_messages", "body_sha256"): "a digest",
    ("communication_messages", "body_utf8_bytes"): "a byte count",
    ("communication_messages", "content_type"): "a closed media kind",
    ("communication_observations", "body_sha256"): "a digest",
    ("communication_observations", "unique_body_sha256"): "a digest",
    # WP-MS1 ruling F1: two booleans about the unique body, never its text or
    # the collector's derivation string.
    ("communication_observation_signals", "unique_body_new_only"): "a boolean",
    ("communication_observation_signals", "unique_body_truncated_at_quote"): "a boolean",
}

_CONTENT_WORD: Final = re.compile(r"(^|_)(body|html|name|names|display|content|raw)($|_)")


#: Every text column of the WP-MS1 signal tables, and why it is not content.
_SIGNAL_TEXT_COLUMNS: Final = {
    ("communication_observation_signals", "observation_id"): "an opaque identifier",
    ("communication_observation_signals", "principal_id"): "an opaque identifier",
    ("communication_observation_signals", "signals_version"): "a closed version token",
    ("communication_observation_signals", "last_verb_state"): "a closed state",
    ("communication_observation_signals", "last_verb_time_state"): "a closed state",
    ("communication_observation_signals", "item_modified_state"): "a closed state",
    ("communication_observation_signals", "flag_status"): "a closed status",
    ("communication_observation_signals", "flag_state"): "a closed state",
    ("communication_observation_signals", "conversation_index_hex"): "binary threading key, hex",
    ("communication_observation_signals", "in_reply_to"): "a Message-ID, like identity_value",
    ("communication_observation_signals", "reference_ids"): "Message-IDs, like identity_value",
    ("communication_signal_passes", "principal_id"): "an opaque identifier",
    ("communication_signal_passes", "snapshot_id"): "an opaque identifier",
    ("communication_signal_passes", "signals_version"): "a closed version token",
}


#: Every text column of the WP-MS2 status tables, and why it is not content.
_STATUS_TEXT_COLUMNS: Final = {
    **{
        (table, column): "an opaque identifier"
        for table in ("communication_status_messages", "communication_status_conversations")
        for column in ("principal_id", "evidence_message_ids")
    },
    ("communication_status_messages", "message_id"): "an opaque identifier",
    ("communication_status_messages", "conversation_id"): "the provider's conversation key",
    ("communication_status_conversations", "conversation_id"): "the provider's conversation key",
    ("communication_status_conversations", "latest_message_id"): "an opaque identifier",
    **{
        (table, column): "a closed token"
        for table in ("communication_status_messages", "communication_status_conversations")
        for column in ("rule_version", "status", "basis", "reasons")
    },
    ("communication_status_messages", "outlook_flag_status"): "a closed status",
    **{
        (table, column): "a digest"
        for table in ("communication_status_messages", "communication_status_conversations")
        for column in ("self_fingerprint", "inputs_sha256")
    },
    ("communication_status_state", "principal_id"): "an opaque identifier",
    ("communication_status_state", "rule_version"): "a closed token",
    ("communication_status_state", "full_pass_rule_version"): "a closed token",
    ("communication_status_state", "self_state"): "a closed state",
    ("communication_status_state", "self_fingerprint"): "a digest",
    # WP-MS3: the override that decided the row.
    ("communication_status_messages", "active_override_event_id"): "an opaque identifier",
    ("communication_status_conversations", "active_override_event_id"): "an opaque identifier",
}

#: Every text column of the WP-MS3 override events table, and why it is not content.
_OVERRIDE_TEXT_COLUMNS: Final = {
    **{
        ("communication_status_override_events", column): "an opaque identifier"
        for column in (
            "event_id",
            "principal_id",
            "message_id",
            "supersedes_event_id",
            "correlation_id",
        )
    },
    ("communication_status_override_events", "conversation_id"): "the provider's conversation key",
    ("communication_status_override_events", "target_key"): "a message id or conversation key",
    ("communication_status_override_events", "target_kind"): "a closed token",
    ("communication_status_override_events", "action"): "a closed token",
    ("communication_status_override_events", "status"): "a closed token",
    ("communication_status_override_events", "idempotency_key"): "a caller's opaque key",
    ("communication_status_override_events", "request_sha256"): "a digest",
    # Ruling Q1: the owner's own annotation (1-500 code points), never mail content.
    ("communication_status_override_events", "reason"): "the owner's annotation",
}


def test_every_status_text_column_is_argued() -> None:
    """Text (or text-array) columns of the status tables, exactly (D0 section 3, "Guards")."""
    text_columns = {
        (table.name, column.name)
        for table in COMMUNICATIONS_STATUS_TABLES
        for column in table.c
        if isinstance(column.type, Text)
        or (isinstance(column.type, ARRAY) and isinstance(column.type.item_type, Text))
    }
    assert text_columns == set(_STATUS_TEXT_COLUMNS)


def test_every_override_text_column_is_argued() -> None:
    """Text columns of the override events table, exactly; `reason` the one free text."""
    text_columns = {
        (table.name, column.name)
        for table in COMMUNICATIONS_STATUS_OVERRIDE_TABLES
        for column in table.c
        if isinstance(column.type, Text)
        or (isinstance(column.type, ARRAY) and isinstance(column.type.item_type, Text))
    }
    assert text_columns == set(_OVERRIDE_TEXT_COLUMNS)


def test_the_fourteen_tables_are_the_ones_checked() -> None:
    assert len(COMMUNICATIONS_INGESTION_TABLES) == 12
    assert [t.name for t in COMMUNICATIONS_SIGNAL_TABLES] == [
        "communication_observation_signals",
        "communication_signal_passes",
    ]
    assert [t.name for t in COMMUNICATIONS_STATUS_TABLES] == [
        "communication_status_messages",
        "communication_status_conversations",
        "communication_status_state",
    ]
    assert [t.name for t in COMMUNICATIONS_STATUS_OVERRIDE_TABLES] == [
        "communication_status_override_events",
    ]


def test_no_column_holds_a_body_html_or_display_name() -> None:
    flagged = {
        (table.name, column.name)
        for table in _TABLES
        for column in table.c
        if _CONTENT_WORD.search(column.name)
    }
    assert flagged == set(_DESCRIBES_CONTENT_WITHOUT_HOLDING_IT)


def test_the_only_free_text_columns_are_the_subject_and_the_derived_search_text() -> None:
    """Every unbounded-by-vocabulary text column, listed, so a new one is argued here."""
    free_text = {
        (table.name, column.name)
        for table in _TABLES
        for column in table.c
        if column.name in {"subject", "search_text", "description", "text", "notes", "summary"}
    }
    assert free_text == {
        ("communication_messages", "subject"),
        ("communication_messages", "search_text"),
    }
    # WP-MS3 (ruling Q1): the owner's override reason is the one owner-authored
    # free text, on the override events table only.
    assert {
        (table.name, column.name)
        for table in _TABLES
        for column in table.c
        if column.name == "reason"
    } == {("communication_status_override_events", "reason")}


def test_every_signal_text_column_is_argued() -> None:
    """Text (or text-array) columns of the signal tables, exactly; the verb name is not one."""
    text_columns = {
        (table.name, column.name)
        for table in COMMUNICATIONS_SIGNAL_TABLES
        for column in table.c
        if isinstance(column.type, Text)
        or (isinstance(column.type, ARRAY) and isinstance(column.type.item_type, Text))
    }
    assert text_columns == set(_SIGNAL_TEXT_COLUMNS)
    assert not any("verb_name" in name for _table, name in text_columns)


def test_the_planted_html_column_would_be_caught() -> None:
    """Prove-red for the matcher: content-shaped names are flagged."""
    for name in (
        "body", "body_html", "raw_body", "display_name", "sender_name", "html", "last_verb_name",
    ):  # fmt: skip
        assert _CONTENT_WORD.search(name), name
    for name in ("body_sha256", "subject", "search_text", "sender_address"):
        assert (name in {"body_sha256"}) == bool(_CONTENT_WORD.search(name)), name
