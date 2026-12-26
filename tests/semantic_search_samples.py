"""Synthetic sample payloads for the WP-LMR-2 semantic search capability.

The transport suites keep one valid payload (and one built command) per
handler-backed capability. The synthetic worlds compose no local model, so a
local caller (every source kind admitted) reaches the model and
`knowledge.semantic_search` answers `unavailable` there
(`SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD`). WP-ELR-2a's
`knowledge.entity_links.read` rides along: a synthetic world holds no entity it
could name, so it answers `not_found` (`ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD`).
WP-PDI-3's eight `project_documents.*` reads ride along too: a synthetic world
registers no project-document catalog, so each answers `not_found`
(`PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD`). WP-CITE's `records.cite` too: it
answers its one synthetic id `unavailable`. WP-NIX-2's register and corpus
search too: a synthetic world owns no project, so each answers `not_found`.
"""

from __future__ import annotations

from typing import Any, Final

from my_pa.application.commands import (
    CiteRecords,
    ReadEntityLinks,
    ReadProjectDocument,
    ReadProjectDocumentChanges,
    ReadProjectDocumentCoverage,
    ReadProjectDocumentEnrichment,
    ReadProjectDocumentFacts,
    ReadProjectDocumentFamily,
    ReadProjectDocumentRegister,
    ReadProjectDocumentStatus,
    ReadRelatedProjectDocuments,
    SearchProjectDocumentContent,
    SearchProjectDocumentCorpus,
    SearchProjectDocuments,
    SemanticSearch,
)
from my_pa.domain.identity.operation import Capability

__all__ = [
    "ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD",
    "PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD",
    "SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD",
    "semantic_search_commands",
    "semantic_search_payloads",
]

#: No local model is composed in a synthetic world.
SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {Capability.KNOWLEDGE_SEMANTIC_SEARCH}
)

#: WP-ELR-2a: no entity exists in a synthetic world, so the read is `not_found`.
ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {Capability.KNOWLEDGE_ENTITY_LINKS_READ}
)

#: WP-PDI-3: no project-document registration exists in a synthetic world.
PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PROJECT_DOCUMENTS_SEARCH,
        Capability.PROJECT_DOCUMENTS_READ,
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH,
        Capability.PROJECT_DOCUMENTS_FAMILY,
        Capability.PROJECT_DOCUMENTS_RELATED,
        Capability.PROJECT_DOCUMENTS_CHANGES,
        Capability.PROJECT_DOCUMENTS_COVERAGE,
        Capability.PROJECT_DOCUMENTS_STATUS,
        # WP-NIX-2: a synthetic world owns no project either.
        Capability.PROJECT_DOCUMENTS_REGISTER,
        Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH,
        # EIX-2: so are the enrichment reads.
        Capability.PROJECT_DOCUMENTS_FACTS,
        Capability.PROJECT_DOCUMENTS_DOCUMENT,
    }
)

_QUERY: Final = "synthetic slab pour delayed by rain"
_PROJECT: Final = "prj_" + "d0c5" * 8
#: WP-CITE: the synthetic id `records.cite` samples ask for.
_CITED: Final = "tsk_" + "c17e" * 8
_DRIVE: Final = "b!synthetic-team-drive"
_ITEM: Final = "SYN-ITEM-1"
_ENTITY: Final = "ent_synthetic0entitylinks"


def semantic_search_payloads(tag: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload; `tag` marks the suite (unused: the query names no record)."""
    del tag
    return {
        Capability.KNOWLEDGE_SEMANTIC_SEARCH: {
            "query": _QUERY,
            "source_kinds": ["task", "constraint"],
            "limit": 5,
        },
        Capability.KNOWLEDGE_ENTITY_LINKS_READ: {"entity_id": _ENTITY, "limit": 5},
        **_project_document_payloads(),
        # WP-CITE: one synthetic id; an empty world cites it `unavailable`.
        Capability.RECORDS_CITE: {"record_ids": [_CITED]},
    }


def _project_document_payloads() -> dict[Capability, dict[str, Any]]:
    item = {"project_id": _PROJECT, "drive_id": _DRIVE, "item_id": _ITEM}
    return {
        Capability.PROJECT_DOCUMENTS_SEARCH: {
            "project_id": _PROJECT,
            "query": "synthetic bid leveling",
            "limit": 5,
        },
        Capability.PROJECT_DOCUMENTS_READ: {**item, "locators": ["page:1"]},
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH: {
            "project_id": _PROJECT,
            "query": "synthetic switchgear",
            "limit": 5,
        },
        Capability.PROJECT_DOCUMENTS_FAMILY: dict(item),
        Capability.PROJECT_DOCUMENTS_RELATED: dict(item),
        Capability.PROJECT_DOCUMENTS_CHANGES: {"project_id": _PROJECT, "limit": 5},
        Capability.PROJECT_DOCUMENTS_COVERAGE: {"project_id": _PROJECT},
        Capability.PROJECT_DOCUMENTS_STATUS: {"project_id": _PROJECT},
        Capability.PROJECT_DOCUMENTS_REGISTER: {"project_id": _PROJECT, "limit": 5},
        Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH: {
            "project_id": _PROJECT,
            "query": "synthetic slump test",
            "limit": 5,
        },
        Capability.PROJECT_DOCUMENTS_FACTS: {
            "project_id": _PROJECT,
            "query": "synthetic slump test",
            "limit": 5,
        },
        Capability.PROJECT_DOCUMENTS_DOCUMENT: {
            "project_id": _PROJECT,
            "drive_id": "nas_" + "d0c5" * 8,
            "path": "Synthetic/Specs/slump.pdf",
        },
    }


def semantic_search_commands(tag: str) -> dict[Capability, Any]:
    """The same sample as a built command."""
    del tag
    return {
        Capability.KNOWLEDGE_SEMANTIC_SEARCH: SemanticSearch(
            query=_QUERY, source_kinds=("task", "constraint"), limit=5
        ),
        Capability.KNOWLEDGE_ENTITY_LINKS_READ: ReadEntityLinks(entity_id=_ENTITY, limit=5),
        Capability.PROJECT_DOCUMENTS_SEARCH: SearchProjectDocuments(
            project_id=_PROJECT, query="synthetic bid leveling", limit=5
        ),
        Capability.PROJECT_DOCUMENTS_READ: ReadProjectDocument(
            project_id=_PROJECT, drive_id=_DRIVE, item_id=_ITEM, locators=("page:1",)
        ),
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH: SearchProjectDocumentContent(
            project_id=_PROJECT, query="synthetic switchgear", limit=5
        ),
        Capability.PROJECT_DOCUMENTS_FAMILY: ReadProjectDocumentFamily(
            project_id=_PROJECT, drive_id=_DRIVE, item_id=_ITEM
        ),
        Capability.PROJECT_DOCUMENTS_RELATED: ReadRelatedProjectDocuments(
            project_id=_PROJECT, drive_id=_DRIVE, item_id=_ITEM
        ),
        Capability.PROJECT_DOCUMENTS_CHANGES: ReadProjectDocumentChanges(
            project_id=_PROJECT, limit=5
        ),
        Capability.PROJECT_DOCUMENTS_COVERAGE: ReadProjectDocumentCoverage(project_id=_PROJECT),
        Capability.PROJECT_DOCUMENTS_STATUS: ReadProjectDocumentStatus(project_id=_PROJECT),
        Capability.PROJECT_DOCUMENTS_REGISTER: ReadProjectDocumentRegister(
            project_id=_PROJECT, limit=5
        ),
        Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH: SearchProjectDocumentCorpus(
            project_id=_PROJECT, query="synthetic slump test", limit=5
        ),
        Capability.PROJECT_DOCUMENTS_FACTS: ReadProjectDocumentFacts(
            project_id=_PROJECT, query="synthetic slump test", limit=5
        ),
        Capability.PROJECT_DOCUMENTS_DOCUMENT: ReadProjectDocumentEnrichment(
            project_id=_PROJECT,
            drive_id="nas_" + "d0c5" * 8,
            path="Synthetic/Specs/slump.pdf",
        ),
        Capability.RECORDS_CITE: CiteRecords(record_ids=(_CITED,)),
    }
