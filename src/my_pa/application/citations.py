"""Record citations, resolved under the caller's own grants (WP-CITE).

**Resolution** (`resolve_citations`). A citation discloses a record's title,
subject, name or number, so each record kind is cited only when the caller may
read that kind: `KIND_READS` names, for every citable kind, the read capability
that already governs reading it, and a kind is admitted only when this
composition serves that read and, for a caller with a grant set, the set grants
it (the `knowledge.semantic_search` admission rule). A remote transport without
a grant set admits nothing. An id of an unadmitted kind, an internal-only kind,
another Principal's record or no record at all resolves to `None`: the caller
learns only that it is `unavailable`, never which of those it was.

**Responses** (`cite_payload`). Every read in `CITED_READS` answers a
`citation` beside each record's own id field: a payload object whose own record
id (`OWN_ID_KEYS`, the most specific kind first) resolves gains
``"citation": "[id | human-readable]"``. Additive: no key is removed or renamed,
and an object that already carries a `citation` (the project-document reads) is
left as it is.

**Client-submitted content** (`submitted_texts`, `enforcement_payload`). Text a
connected client submits for my-pa to store or publish for the user is scanned
with `BARE_ID`; `MY_PA_CITATION_ENFORCEMENT` decides what a match does:
``refuse`` (nothing is written; the answer is `bare_record_id` with the
offending ids and their citations), ``warn`` (the default: written, and the
answer carries `citation_warning` with the same list) or ``off``. Machine
payloads (report JSON data, structured id fields) are never scanned.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final

from my_pa.contracts.ports import CitationLookupRepository
from my_pa.domain.common.citation import (
    CITATION_FORMATS,
    CitationEnforcement,
    citation,
    find_bare_ids,
)
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, parse_identifier
from my_pa.domain.identity.operation import Capability, granted_purposes
from my_pa.domain.identity.purpose import Purpose

__all__ = [
    "CITED_READS",
    "CONTENT_SUBMISSIONS",
    "KIND_READS",
    "MAX_REPORTED_BARE_IDS",
    "OWN_ID_KEYS",
    "UNAVAILABLE",
    "CitationEnforcement",
    "admitted_kinds",
    "bare_ids_in",
    "cite_payload",
    "cite_records_payload",
    "enforcement_payload",
    "own_record_ids",
    "resolve_citations",
    "submitted_texts",
]

type Grants = frozenset[tuple[Capability, Purpose | None]]

#: What an id that cannot be cited answers.
UNAVAILABLE: Final = "unavailable"
#: The most offending ids one refusal or warning lists.
MAX_REPORTED_BARE_IDS: Final = 20


#: Every citable kind and the read capability that governs reading it.
KIND_READS: Final[Mapping[IdKind, Capability]] = MappingProxyType(
    {
        IdKind.COMMUNICATION_MESSAGE: Capability.COMMUNICATIONS_READ,
        IdKind.MEETING: Capability.MEETINGS_READ,
        IdKind.MEETING_TRANSCRIPT: Capability.MEETINGS_RECORD_READ,
        IdKind.MEETING_PREP_VERSION: Capability.MEETINGS_READ,
        IdKind.MEETING_SERIES: Capability.MEETINGS_READ,
        IdKind.NOTEBOOK_READ: Capability.NOTEBOOKS_TRANSCRIPTION_PENDING,
        IdKind.TASK: Capability.TASKS_READ,
        IdKind.COMMITMENT: Capability.COMMITMENTS_READ,
        IdKind.ENTITY: Capability.ENTITIES_GET,
        IdKind.PERSON: Capability.ENTITIES_GET,
        IdKind.ORGANIZATION: Capability.ENTITIES_GET,
        IdKind.TIMELINE_ITEM: Capability.ENTITIES_PROFILE,
        IdKind.CONVERSATION: Capability.CAPTURE_READ,
        IdKind.PROJECT: Capability.CONTINUITY_PROJECTS_READ,
        IdKind.PROJECT_CONSTRAINT: Capability.CONSTRAINTS_READ,
        IdKind.CONSTRAINT_SIGNAL: Capability.CONSTRAINT_SIGNALS_LIST,
        IdKind.KNOWLEDGE_ASSERTION: Capability.KNOWLEDGE_ASSERTIONS_READ,
        IdKind.REPORT: Capability.REPORTS_READ,
        IdKind.INTELLIGENCE_ARTIFACT: Capability.REPORTS_READ,
        IdKind.SCHEDULE_ACTIVITY: Capability.SCHEDULE_ACTIVITIES_LIST,
        IdKind.SCHEDULE_PUBLICATION: Capability.SCHEDULE_PUBLICATIONS_READ,
        IdKind.STANDUP_SIGNAL: Capability.STANDUP_SIGNALS_LIST,
        IdKind.STANDUP_LIST_SNAPSHOT: Capability.STANDUP_SIGNALS_PACK,
        IdKind.INGEST_SNAPSHOT: Capability.PROJECT_REPORTS_CATALOG,
        IdKind.CAPTURE: Capability.CAPTURE_READ,
        IdKind.MANAGED_DOCUMENT: Capability.DOCUMENTS_READ,
        IdKind.SITUATION: Capability.CONTINUITY_SITUATIONS,
        IdKind.RELATIONSHIP_MEMORY: Capability.RELATIONSHIP_MEMORY_GET,
    }
)


def admitted_kinds(
    kinds: Iterable[IdKind],
    *,
    served: frozenset[Capability],
    grants: Grants | None,
    remote: bool,
) -> frozenset[IdKind]:
    """The citable kinds among `kinds` the caller may be shown a citation of."""
    admitted: set[IdKind] = set()
    for kind in kinds:
        read = KIND_READS.get(kind)
        if kind not in CITATION_FORMATS or read is None or read not in served:
            continue
        if grants is None:
            if remote:
                continue
        elif not granted_purposes(read, grants):
            continue
        admitted.add(kind)
    return frozenset(admitted)


def _kind_of(value: object) -> IdKind | None:
    if not isinstance(value, str):
        return None
    try:
        kind, _ = parse_identifier(value)
    except (InvalidIdentifierError, ValueError):
        return None
    return kind


def resolve_citations(
    lookup: CitationLookupRepository,
    principal_id: str,
    record_ids: Iterable[str],
    *,
    served: frozenset[Capability],
    grants: Grants | None,
    remote: bool,
) -> dict[str, str | None]:
    """Each id's citation, or `None` when it cannot be cited to this caller."""
    by_kind: dict[IdKind, list[str]] = {}
    answer: dict[str, str | None] = {}
    for record_id in dict.fromkeys(record_ids):
        answer[record_id] = None
        kind = _kind_of(record_id)
        if kind is not None:
            by_kind.setdefault(kind, []).append(record_id)
    admitted = admitted_kinds(by_kind, served=served, grants=grants, remote=remote)
    for kind in sorted(admitted, key=lambda k: k.value):
        found = lookup.values(principal_id, kind, by_kind[kind])
        for record_id, values in found.items():
            if record_id in answer:
                answer[record_id] = citation(kind, record_id, values)
    return answer


def cite_records_payload(
    record_ids: Sequence[str], resolved: Mapping[str, str | None]
) -> dict[str, Any]:
    """`records.cite`'s answer: one entry per requested id, in request order."""
    entries: list[dict[str, Any]] = []
    for record_id in record_ids:
        cited = resolved.get(record_id)
        if cited is None:
            entries.append({"record_id": record_id, "citation": None, "status": UNAVAILABLE})
        else:
            entries.append({"record_id": record_id, "citation": cited, "status": "cited"})
    return {"citations": entries}


# ---- responses --------------------------------------------------------------------

#: The id keys a payload object names its own record by, most specific kind
#: first: an object holding a transcript id and its Meeting's id is the
#: transcript, one holding a task id and its Project's id is the task.
OWN_ID_KEYS: Final[tuple[tuple[str, IdKind], ...]] = (
    ("transcript_id", IdKind.MEETING_TRANSCRIPT),
    ("prep_version_id", IdKind.MEETING_PREP_VERSION),
    ("read_id", IdKind.NOTEBOOK_READ),
    ("signal_id", IdKind.STANDUP_SIGNAL),
    ("signal_id", IdKind.CONSTRAINT_SIGNAL),
    ("message_id", IdKind.COMMUNICATION_MESSAGE),
    ("assertion_id", IdKind.KNOWLEDGE_ASSERTION),
    ("task_id", IdKind.TASK),
    ("commitment_id", IdKind.COMMITMENT),
    ("constraint_id", IdKind.PROJECT_CONSTRAINT),
    ("schedule_activity_id", IdKind.SCHEDULE_ACTIVITY),
    ("publication_id", IdKind.SCHEDULE_PUBLICATION),
    ("snapshot_id", IdKind.INGEST_SNAPSHOT),
    ("snapshot_id", IdKind.STANDUP_LIST_SNAPSHOT),
    ("report_id", IdKind.REPORT),
    # An Intelligence artifact is listed beside general reports under `report_id`.
    ("report_id", IdKind.INTELLIGENCE_ARTIFACT),
    ("artifact_id", IdKind.INTELLIGENCE_ARTIFACT),
    ("capture_id", IdKind.CAPTURE),
    ("memory_id", IdKind.RELATIONSHIP_MEMORY),
    ("document_id", IdKind.MANAGED_DOCUMENT),
    ("meeting_id", IdKind.MEETING),
    ("meeting_series_id", IdKind.MEETING_SERIES),
    ("situation_id", IdKind.SITUATION),
    ("entity_id", IdKind.ENTITY),
    ("person_id", IdKind.PERSON),
    ("organization_id", IdKind.ORGANIZATION),
    ("project_id", IdKind.PROJECT),
)

#: Generic keys that hold any record's id (a search hit's `id`, `source_id`,
#: `record_id`), checked after the named keys.
_GENERIC_ID_KEYS: Final = ("id", "record_id", "source_id", "item_ref", "reference_id")

#: The reads that answer a `citation` beside each record's own id. Not here:
#: `capabilities.get` and operator diagnostics (the development exception), the
#: v1 Commitment reads (S4 contract 7.3: a strict old client sees nothing new),
#: `records.lineage*` (ID/label pairs are its purpose), the project-document
#: reads (they cite files themselves) and every write.
CITED_READS: Final = frozenset(
    {
        Capability.COMMUNICATIONS_READ,
        Capability.COMMUNICATIONS_SEARCH,
        Capability.MEETINGS_READ,
        Capability.MEETINGS_LIST,
        Capability.MEETINGS_SEARCH,
        Capability.MEETINGS_CONTEXT_READ,
        Capability.MEETINGS_RECORD_READ,
        Capability.MEETINGS_NOTES_VERSIONS,
        Capability.TASKS_READ,
        Capability.TASKS_LIST,
        Capability.TASKS_SEARCH,
        Capability.COMMITMENTS_V2_READ,
        Capability.COMMITMENTS_V2_LIST,
        Capability.COMMITMENTS_V2_SEARCH,
        Capability.COMMITMENTS_V2_WAITING_ON,
        Capability.ENTITIES_SEARCH,
        Capability.ENTITIES_GET,
        Capability.ENTITIES_RESOLVE,
        Capability.ENTITIES_CONTEXT,
        Capability.ENTITIES_PROFILE,
        Capability.CONSTRAINTS_READ,
        Capability.CONSTRAINTS_LIST,
        Capability.CONSTRAINTS_SEARCH,
        Capability.CONSTRAINTS_PORTFOLIO_LIST,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
        Capability.CONSTRAINT_SIGNALS_LIST,
        Capability.PROJECT_REPORTS_CATALOG,
        Capability.PROJECT_REPORTS_QUERY,
        Capability.PROJECT_REPORTS_RECORD_HISTORY,
        Capability.PROJECT_REPORTS_COMPARE,
        Capability.REPORTS_READ,
        Capability.REPORTS_LATEST,
        Capability.REPORTS_LIST,
        Capability.REPORTS_SEARCH,
        Capability.KNOWLEDGE_SEARCH,
        Capability.KNOWLEDGE_READ,
        Capability.KNOWLEDGE_SEMANTIC_SEARCH,
        Capability.KNOWLEDGE_ENTITY_LINKS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.STANDUP_SIGNALS_PACK,
        Capability.STANDUP_SIGNALS_LIST,
        Capability.PREP_PLAN_READ,
        Capability.PREP_RUN_READ,
        Capability.CONTINUITY_PROJECTS,
        Capability.CONTINUITY_PROJECTS_READ,
        Capability.CONTINUITY_PULSE,
        Capability.CONTINUITY_SITUATIONS,
        Capability.CAPTURE_READ,
        Capability.CAPTURE_LIST,
        Capability.CAPTURE_SEARCH,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.DOCUMENTS_READ,
        Capability.DOCUMENTS_LIST,
        Capability.RELATIONSHIP_MEMORY_GET,
        Capability.RELATIONSHIP_MEMORY_LIST,
        Capability.RELATIONSHIP_MEMORY_SEARCH,
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING,
        Capability.CONTEXT_PREPARE,
    }
)


def _own_id(node: Mapping[str, Any]) -> str | None:
    """The id of the record `node` is, or `None` when it names none."""
    for key, kind in OWN_ID_KEYS:
        value = node.get(key)
        if _kind_of(value) is kind:
            return str(value)
    for key in _GENERIC_ID_KEYS:
        value = node.get(key)
        found = _kind_of(value)
        if found is not None and found in CITATION_FORMATS:
            return str(value)
    return None


#: Keys whose value is a sealed document: a digest is computed over it (a report
#: manifest, its content blocks, a client's JSON `data`), so nothing is added
#: inside it. A key whose sibling is `<key>_sha256`, `<key>_digest` or
#: `<key>_hash` is sealed on the same terms.
_SEALED_KEYS: Final = frozenset({"manifest", "content", "data"})
_DIGEST_SUFFIXES: Final = ("_sha256", "_digest", "_hash")


def _sealed(node: Mapping[str, Any], key: str) -> bool:
    return key in _SEALED_KEYS or any(f"{key}{suffix}" in node for suffix in _DIGEST_SUFFIXES)


def _objects(value: object) -> Iterator[dict[str, Any]]:
    """Every object in `value`, outside any sealed document."""
    if isinstance(value, dict):
        yield value
        for key, child in value.items():
            if isinstance(key, str) and _sealed(value, key):
                continue
            yield from _objects(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _objects(child)


def own_record_ids(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Every own record id of every object in `payload`, each once."""
    found: dict[str, None] = {}
    for node in _objects(payload):
        if "citation" in node:
            continue
        record_id = _own_id(node)
        if record_id is not None:
            found.setdefault(record_id)
    return tuple(found)


def cite_payload(payload: dict[str, Any], resolved: Mapping[str, str | None]) -> dict[str, Any]:
    """`payload` with `citation` beside every object's resolved own record id.

    Mutates and returns `payload` (a handler's fresh dict). An object whose own
    id did not resolve, or that already carries a `citation`, is unchanged.
    """
    for node in _objects(payload):
        if "citation" in node:
            continue
        record_id = _own_id(node)
        if record_id is None:
            continue
        cited = resolved.get(record_id)
        if cited is not None:
            node["citation"] = cited
    return payload


# ---- client-submitted content ------------------------------------------------------

#: The writes whose free text my-pa stores or publishes for the user, and the
#: command attributes that hold it. Only these attributes are scanned.
CONTENT_SUBMISSIONS: Final[Mapping[Capability, tuple[str, ...]]] = MappingProxyType(
    {
        Capability.REPORTS_PUBLISH: ("title", "summary", "content"),
        Capability.REPORTS_UPDATE: ("patch",),
        Capability.REPORTS_COMMIT: ("title", "body_markdown"),
        Capability.PREP_RUN_SUBMIT: ("items", "brief_markdown"),
        Capability.MEETINGS_CREATE: ("notes_markdown", "prep_markdown"),
        Capability.MEETINGS_UPDATE: ("notes_markdown", "prep_markdown"),
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT: ("transcription",),
        Capability.FILES_WRITE_TEXT: ("text",),
        Capability.DOCUMENTS_CREATE: ("title", "content"),
        Capability.DOCUMENTS_REVISE: ("title", "content"),
    }
)

#: Free-text keys inside a submitted structure (report content and patch, prep
#: items, a transcription's pages). Everything else in a structure -- report
#: JSON `data`, ids, kinds, versions -- is a machine payload and never scanned.
_TEXT_KEYS: Final = frozenset(
    {
        "title",
        "summary",
        "body",
        "content",
        "rationale",
        "text",
        "typed_text",
        "heading",
        "note",
        "notes",
        "markdown",
    }
)


def _texts_in(value: object, *, top: bool) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, bytes):
        try:
            yield value.decode("utf-8")
        except UnicodeDecodeError:
            return
    elif isinstance(value, Mapping):
        for key, child in value.items():
            if key in _TEXT_KEYS or (isinstance(child, (Mapping, list, tuple)) and key != "data"):
                yield from _texts_in(child, top=False)
    elif isinstance(value, (list, tuple)):
        for child in value:
            if isinstance(child, (Mapping, list, tuple)) or top:
                yield from _texts_in(child, top=False)


def submitted_texts(command: object) -> tuple[str, ...]:
    """The user-facing free texts `command` submits (empty for any other command)."""
    capability = getattr(command, "capability", None)
    attributes = CONTENT_SUBMISSIONS.get(capability) if isinstance(capability, Capability) else None
    if attributes is None:
        return ()
    texts: list[str] = []
    for attribute in attributes:
        texts.extend(_texts_in(getattr(command, attribute, None), top=True))
    return tuple(texts)


def bare_ids_in(texts: Iterable[str]) -> tuple[str, ...]:
    """Every distinct bare record id across `texts`, first seen first."""
    found: dict[str, None] = {}
    for text in texts:
        for record_id in find_bare_ids(text):
            found.setdefault(record_id)
    return tuple(found)


def enforcement_payload(
    bare_ids: Sequence[str], resolved: Mapping[str, str | None]
) -> dict[str, Any]:
    """The bounded list of offending ids and the citation each should be."""
    listed = bare_ids[:MAX_REPORTED_BARE_IDS]
    return {
        "code": "bare_record_id",
        "bare_record_ids": [
            {"record_id": record_id, "citation": resolved.get(record_id)} for record_id in listed
        ],
        "truncated": len(bare_ids) > MAX_REPORTED_BARE_IDS,
    }
