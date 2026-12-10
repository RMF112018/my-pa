"""WP-ELR-2b: the published contracts of the standup name checks and the entity filter notes.

What a client reads off the tool list: `knowledge.semantic_search`'s `entity_ids`
states that `not_indexed` is reported before `not_linkable` and that a hit is
identified by `(source_kind, source_id)`; `standup_signals.pack`'s request is
unchanged (the member and name checks are additive answer fields, documented on
the command), and the answer fields are built by the domain's pure checks.

Unmarked: FAST. Reads the published schemas; writes nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime

from my_pa.adapters.mcp.tools import payload_schema_for
from my_pa.application.commands import PackStandupSignals, SemanticSearch
from my_pa.domain.search.entity_links import DirectoryEntry, KeyKind
from my_pa.domain.search.entity_name_checks import (
    MAX_NAME_CHECKS,
    MEMBER_AMBIGUOUS,
    MEMBER_UNRESOLVED,
    NAME_NEAR_MATCH,
    NameCheckDirectory,
)


def test_the_entity_filter_documents_the_exclusion_order_and_hit_identity() -> None:
    entity_ids = payload_schema_for(SemanticSearch)["properties"]["entity_ids"]
    text = entity_ids["description"]
    assert text.index("not_indexed") < text.index("not_linkable")
    assert "`source_kind` and `source_id` together" in text


def test_the_pack_request_is_unchanged_and_its_answer_fields_are_documented() -> None:
    schema = payload_schema_for(PackStandupSignals)
    assert set(schema["properties"]) == {"meeting_id", "team_member", "project", "cursor", "limit"}
    documentation = PackStandupSignals.__doc__ or ""
    for name in (
        "member_entity",
        "name_checks",
        MEMBER_AMBIGUOUS,
        MEMBER_UNRESOLVED,
        NAME_NEAR_MATCH,
    ):
        assert name in documentation


def test_the_answer_fields_have_the_documented_shape() -> None:
    directory = NameCheckDirectory.build(
        [
            DirectoryEntry(
                "ent_a", "person", "active", KeyKind.NAME, "Jo Sampleton", is_display_name=True
            )
        ],
        datetime(2026, 12, 10, tzinfo=UTC),
    )
    checks = directory.checks("Jo Smapleton", "Ask Jo Sampelton")
    assert 1 <= len(checks) <= MAX_NAME_CHECKS
    for check in checks:
        payload = check.payload()
        assert set(payload) == {"kind", "text", "suggestion"}
        assert payload["kind"] in {MEMBER_AMBIGUOUS, MEMBER_UNRESOLVED, NAME_NEAR_MATCH}
        assert payload["suggestion"] == {"entity_id": "ent_a", "display_name": "Jo Sampleton"}
