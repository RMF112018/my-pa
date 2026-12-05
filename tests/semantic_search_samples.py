"""Synthetic sample payloads for the WP-LMR-2 semantic search capability.

The transport suites keep one valid payload (and one built command) per
handler-backed capability. The synthetic worlds compose no local model, so a
local caller (every source kind admitted) reaches the model and
`knowledge.semantic_search` answers `unavailable` there
(`SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD`).
"""

from __future__ import annotations

from typing import Any, Final

from my_pa.application.commands import SemanticSearch
from my_pa.domain.identity.operation import Capability

__all__ = [
    "SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD",
    "semantic_search_commands",
    "semantic_search_payloads",
]

#: No local model is composed in a synthetic world.
SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {Capability.KNOWLEDGE_SEMANTIC_SEARCH}
)

_QUERY: Final = "synthetic slab pour delayed by rain"


def semantic_search_payloads(tag: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload; `tag` marks the suite (unused: the query names no record)."""
    del tag
    return {
        Capability.KNOWLEDGE_SEMANTIC_SEARCH: {
            "query": _QUERY,
            "source_kinds": ["task", "constraint"],
            "limit": 5,
        }
    }


def semantic_search_commands(tag: str) -> dict[Capability, Any]:
    """The same sample as a built command."""
    del tag
    return {
        Capability.KNOWLEDGE_SEMANTIC_SEARCH: SemanticSearch(
            query=_QUERY, source_kinds=("task", "constraint"), limit=5
        )
    }
