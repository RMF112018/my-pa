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
id (`OWN_ID_KEYS`, the most specific kind first) resolves gains two: `citation`, the visible text
for a person, which has no id, and `citation_tag`, ``[id | visible text]``, only for text that is
handed in to My PA. Additive: no key is removed or renamed,
and an object that already carries a `citation` (the project-document reads) is
left as it is.

**Client-submitted content** (`submitted_texts`, `ASSEMBLED_SUBMISSIONS`,
`enforcement_payload`). Text a connected (remote) client submits for my-pa to
store or publish for the user is scanned with `BARE_ID` -- `gzip+base64` report
content decoded first, chunked uploads once assembled; `MY_PA_CITATION_ENFORCEMENT`
decides what a match does: ``refuse`` (nothing is written; the answer is an
`invalid_request` problem naming `bare_record_id` with the offending ids and
their citations), ``warn`` (the default: written, and the answer carries
`citation_warning` with the same list) or ``off``. Machine payloads (report
JSON data, machine-format documents and files, structured id fields) are never
scanned.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final

from my_pa.contracts.ports import CitationLookupRepository
from my_pa.contracts.v1.errors import MAX_BARE_RECORD_IDS
from my_pa.domain.common.citation import (
    CITATION_FORMATS,
    CitationEnforcement,
    cite,
    find_bare_ids,
    find_old_tags,
    human_readable,
    ids_without_words,
    shown_text,
    with_current_words,
)
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, parse_identifier
from my_pa.domain.identity.operation import Capability, granted_purposes
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.reports.content import is_gzip_content, validate_content
from my_pa.domain.reports.errors import ReportValidationError

__all__ = [
    "ASSEMBLED_SUBMISSIONS",
    "CITED_READS",
    "CLIENT_RULE",
    "CONTENT_SUBMISSIONS",
    "KIND_READS",
    "MAX_REPORTED_BARE_IDS",
    "OWN_ID_KEYS",
    "PROSE_SUFFIXES",
    "SEALED_KEYS",
    "SERVER_BUILT_FIELD_NAMES",
    "UNAVAILABLE",
    "CitationEnforcement",
    "admitted_kinds",
    "bare_ids_in",
    "capability_admitted",
    "cite_payload",
    "cite_records_payload",
    "enforcement_payload",
    "is_machine_format",
    "old_tags_in",
    "own_record_ids",
    "resolve_citations",
    "submitted_texts",
    "tag_of",
]

type Grants = frozenset[tuple[Capability, Purpose | None]]

#: What an id that cannot be cited answers.
UNAVAILABLE: Final = "unavailable"
#: The most offending ids one refusal or warning lists (the refusal's
#: `ProblemDetail.bare_record_ids` bound).
MAX_REPORTED_BARE_IDS: Final = MAX_BARE_RECORD_IDS


#: Every citable kind and the read capability that governs reading it. A
#: citable kind absent here is always `unavailable`: `per_`/`org_` have a format
#: but no capability serves those names yet (corrective cycle 1, L2: they wait
#: for a relationship read), and a relationship memory has no lookup.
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
        if kind not in CITATION_FORMATS or read is None:
            continue
        if capability_admitted(read, served=served, grants=grants, remote=remote):
            admitted.add(kind)
    return frozenset(admitted)


def capability_admitted(
    read: Capability,
    *,
    served: frozenset[Capability],
    grants: Grants | None,
    remote: bool,
) -> bool:
    """Whether the caller may use `read`: served here, and granted (a remote caller
    without grants never)."""
    if read not in served:
        return False
    if grants is None:
        return not remote
    return bool(granted_purposes(read, grants))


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
    """The visible text of each id's citation, or `None` when this caller gets none."""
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
                answer[record_id] = human_readable(kind, values)
    return answer


def cite_records_payload(
    record_ids: Sequence[str], resolved: Mapping[str, str | None]
) -> dict[str, Any]:
    """`records.cite`'s answer: one entry per requested id, in request order."""
    entries: list[dict[str, Any]] = []
    for record_id in record_ids:
        cited = resolved.get(record_id)
        if cited is None:
            entries.append(
                {"record_id": record_id, "citation": None, "citation_tag": None,
                 "status": UNAVAILABLE}
            )  # fmt: skip
        else:
            entries.append(
                {"record_id": record_id, "citation": cited,
                 "citation_tag": cite(record_id, cited), "status": "cited"}
            )  # fmt: skip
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
    # Not `("report_id", IdKind.INTELLIGENCE_ARTIFACT)`: a legacy `rpt_` artifact
    # read or listed under `report_id` is golden-pinned byte for byte
    # (corrective cycle 2), so it gains no `citation`; `records.cite` cites it.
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

#: The reads that answer a `citation` beside each record's own id, to a caller
#: that is not an operator surface (the CLI and the local web gateway render
#: their own shapes; corrective cycle 2). Not here:
#: `capabilities.get` and operator diagnostics (the development exception), the
#: v1 and v2 Commitment reads (S4 contract 7.3: a strict old client sees nothing
#: new, and a v2 Commitment is exactly the v1 keys plus the five references),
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


#: Keys whose value is never walked: a sealed document a digest is computed over
#: (a report manifest, its content blocks, an artifact's `structured_content`
#: under `structured_content_sha256`) or caller-supplied free JSON a read echoes
#: back as the caller sent it. A key whose sibling is `<key>_sha256`,
#: `<key>_digest` or `<key>_hash` is sealed on the same terms.
#:
#: Corrective cycle 1 (H1): every command field that accepts one free JSON
#: object is named here or in `SERVER_BUILT_FIELD_NAMES` with its reason;
#: `tests/unit/test_record_citations.py` derives that set from the `Command`
#: union, so a new free-JSON field cannot be walked by default.
SEALED_KEYS: Final = frozenset(
    {
        # Digest-bound documents.
        "manifest",
        "content",
        "data",
        "structured_content",
        # Caller-supplied free JSON, echoed verbatim.
        "associated_with",
        "attributes",
        "calendars",
        "change_set",
        "confidence",
        "coverage_period",
        "date_evidence",
        "extra",
        "manual_patch",
        "metadata",
        "p6",
        "patch",
        "payload",
        "period",
        "properties",
        "qualifier",
        "recording",
        "sort",
        "source_file",
        "structured_value",
    }
)
#: Free-JSON command field names that are *not* sealed, because the command
#: validates them into a domain value and a read never echoes the caller's JSON
#: under that name; the name instead holds a server-built record in a cited
#: read (`{"task": {...}}` in `tasks.read`, `{"document": {...}}` in
#: `documents.read`).
SERVER_BUILT_FIELD_NAMES: Final = frozenset(
    {
        "commitment",
        "document",
        "evidence_anchor",
        "from_record",
        "member",
        "origin",
        "task",
        "to_record",
        "transcription",
    }
)
_SEALED_KEYS: Final = SEALED_KEYS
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


#: The one text of the citation rule for every connected assistant: ChatLLM, ChatGPT, Grok and
#: Claude have the same (`ops/runbooks/record-citations.md` holds it to copy; a test compares).
CLIENT_RULE: Final = (
    "Name every My PA record the way My PA does. "
    "To a person, show its `citation` word for word, for example: Email from Alice Smith at "
    "9:14 AM on 12/30/2026 with subject Crane schedule. "
    "Never show an id, a `citation_tag`, a web address or a file path. "
    "In text you submit to My PA (reports, meeting preps, notes, documents), write the "
    "`citation_tag` instead, unchanged: My PA keeps the id and never shows it. "
    "If a read gives no citation, ask `records.cite`. If that has none either, say in plain words "
    "what the record is, and make up no name, date or time. "
    "To show a stored text, use its `body_for_reading` or `brief_for_reading` when it has one."
)

#: A stored text and, beside it, the same text as a person reads it.
_READING: Final[Mapping[str, str]] = MappingProxyType(
    {"body_markdown": "body_for_reading", "brief_markdown": "brief_for_reading"}
)


def _stored_texts(node: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """The texts of `node` that a person may ask to read, each with the key to show it under.

    A general report keeps its body in the sealed `content`: its text to show stands beside that.
    """
    for key, shown in _READING.items():
        if isinstance(text := node.get(key), str):
            yield text, shown
    content = node.get("content")
    if isinstance(content, Mapping) and isinstance(body := content.get("body"), str):
        yield body, "body_for_reading"


def own_record_ids(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Every own record id of every object in `payload`, and every id in its stored texts whose
    tag has old words or none, each once."""
    found: dict[str, None] = {}
    for node in _objects(payload):
        for text, _ in _stored_texts(node):
            found.update(dict.fromkeys((*find_old_tags(text), *ids_without_words(text))))
        if "citation" in node:
            continue
        record_id = _own_id(node)
        if record_id is not None:
            found.setdefault(record_id)
    return tuple(found)


def cite_payload(payload: dict[str, Any], resolved: Mapping[str, str | None]) -> dict[str, Any]:
    """`payload` with `citation` beside every object's resolved own record id.

    Mutates and returns `payload` (a handler's fresh dict). An object whose own
    id did not resolve, or that already carries a `citation`, is unchanged. A stored text
    with tags stays as it is, and gets beside it the text to show (`_READING`).
    """
    for node in _objects(payload):
        for text, shown in tuple(_stored_texts(node)):
            said = shown_text(with_current_words(text, resolved), resolved)
            if said != text:
                node[shown] = said
        if "citation" in node:
            continue
        record_id = _own_id(node)
        if record_id is None:
            continue
        cited = resolved.get(record_id)
        if cited is not None:
            node["citation"] = cited
            node["citation_tag"] = cite(record_id, cited)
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


#: The writes whose free text is assembled server-side from chunks, so it is
#: scanned by the handler once assembled (`ApplicationService._assembled_check`)
#: rather than from the command: a report transfer's staged content and a
#: text-kind file upload's staged bytes (corrective cycle 1, M1).
ASSEMBLED_SUBMISSIONS: Final = frozenset(
    {
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.FILES_UPLOAD_FINALIZE,
        Capability.FILES_UPLOAD_BEGIN,
    }
)

#: Machine formats (brief: report JSON data, CSV, YAML, XML) whose text is data,
#: not prose shown to the user, so it is never scanned: by media type
#: (`documents.*`) and by path suffix (`files.*`).
_MACHINE_MEDIA_TYPES: Final = frozenset(
    {
        "application/json",
        "text/csv",
        "text/tab-separated-values",
        "application/yaml",
        "application/x-yaml",
        "text/yaml",
        "text/x-yaml",
        "application/xml",
        "text/xml",
    }
)
_MACHINE_SUFFIXES: Final = (".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml", ".xml")
#: The path suffixes of a text-kind file upload, the only uploads scanned.
PROSE_SUFFIXES: Final = (".md", ".markdown", ".txt", ".text")


def is_machine_format(*, media_type: str | None = None, path: str | None = None) -> bool:
    """Whether a document's media type or a file's path names a machine format."""
    if media_type is not None:
        essence = media_type.split(";", 1)[0].strip().lower()
        if essence in _MACHINE_MEDIA_TYPES or essence.endswith(("+json", "+xml")):
            return True
    return path is not None and path.lower().endswith(_MACHINE_SUFFIXES)


def _report_content_texts(value: Mapping[str, Any]) -> Iterator[str]:
    """The prose of one inline `gzip+base64` report content: its decoded body.

    Decoded with the content pipeline itself (the caller holds the decode
    permit); a value the pipeline refuses yields nothing here and is refused by
    the handler. JSON `data` is a machine payload and is not scanned.
    """
    try:
        content = validate_content(value)
    except ReportValidationError:
        return
    if content.body is not None:
        yield content.body


#: A transcription's other printed fields: the typed transcription page prints
#: each one (`notebook_writes.transcription_items`), so each is scanned too.
_TRANSCRIPTION_KEYS: Final = _TEXT_KEYS | {"item_id", "project", "person", "row"}


def _texts_in(value: object, *, top: bool, keys: frozenset[str] = _TEXT_KEYS) -> Iterator[str]:
    if isinstance(value, Mapping) and is_gzip_content(value):
        yield from _report_content_texts(value)
    elif isinstance(value, str):
        yield value
    elif isinstance(value, bytes):
        try:
            yield value.decode("utf-8")
        except UnicodeDecodeError:
            return
    elif isinstance(value, Mapping):
        for key, child in value.items():
            if key in keys or (isinstance(child, (Mapping, list, tuple)) and key != "data"):
                yield from _texts_in(child, top=False, keys=keys)
    elif isinstance(value, (list, tuple)):
        for child in value:
            if isinstance(child, (Mapping, list, tuple)) or top:
                yield from _texts_in(child, top=False, keys=keys)


def submitted_texts(command: object) -> tuple[str, ...]:
    """The user-facing free texts `command` submits (empty for any other command)."""
    capability = getattr(command, "capability", None)
    attributes = CONTENT_SUBMISSIONS.get(capability) if isinstance(capability, Capability) else None
    if attributes is None:
        return ()
    if is_machine_format(
        media_type=_optional_str(getattr(command, "media_type", None)),
        path=_optional_str(getattr(command, "path", None)),
    ):
        # The content is data; a document's title is still prose.
        attributes = tuple(name for name in attributes if name == "title")
    texts: list[str] = []
    for attribute in attributes:
        keys = (
            _TRANSCRIPTION_KEYS
            if capability is Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT
            else _TEXT_KEYS
        )
        texts.extend(_texts_in(getattr(command, attribute, None), top=True, keys=keys))
    return tuple(texts)


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def bare_ids_in(texts: Iterable[str]) -> tuple[str, ...]:
    """Every distinct bare record id across `texts`, first seen first."""
    found: dict[str, None] = {}
    for text in texts:
        for record_id in find_bare_ids(text):
            found.setdefault(record_id)
    return tuple(found)


def tag_of(record_id: str, resolved: Mapping[str, str | None]) -> str | None:
    """What the submitted text has to say in place of this bare id."""
    said = resolved.get(record_id)
    return None if said is None else cite(record_id, said)


def old_tags_in(texts: Iterable[str]) -> tuple[str, ...]:
    """Every id across `texts` whose tag still has words of before 2026-12-31."""
    return tuple(dict.fromkeys(one for text in texts for one in find_old_tags(text)))


def enforcement_payload(
    bare_ids: Sequence[str],
    resolved: Mapping[str, str | None],
    old_tags: Sequence[str] = (),
) -> dict[str, Any]:
    """The bounded lists of ids without a tag, and of tags in the replaced words, each with the
    tag that belongs there."""
    listed = bare_ids[:MAX_REPORTED_BARE_IDS]
    old = [
        {"record_id": one, "citation_tag": tag_of(one, resolved)}
        for one in old_tags[:MAX_REPORTED_BARE_IDS]
    ]
    return {
        "code": "bare_record_id" if bare_ids else "old_citation_words",
        **({"old_citation_tags": old} if old else {}),
        "bare_record_ids": [
            {"record_id": record_id, "citation_tag": tag_of(record_id, resolved)}
            for record_id in listed
        ],
        "truncated": max(len(bare_ids), len(old_tags)) > MAX_REPORTED_BARE_IDS,
    }
