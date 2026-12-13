"""WP-PDI-5: document families, typed relations and cross-domain links, the pure half.

PDI-PLAT-10 and PDI-PLAT-11 (plan row REL-01). Standard library and the PDI
domain only: nothing here reads a table, a clock, a file or a model.

**Input.** One project's current document versions (`DocumentVersion`: exact
drive, item and source eTag, name, path, the safe web URL, the observed file
modification instant, the SHA-256 of the version's bytes when one is known and
its basis, and the admitted captured passages of that exact version when
CONTENT is current), the project's native records in scope (`NativeSource`:
read through the shared vector index's source registry, so a record is here
only when its own Project is this one), and the project's known parties (the
WP-PDI-11 entity graph rule). The deterministic rules of WP-PDI-11
(`classification.classify`, `classification.identifiers_in`) read the
passages; nothing is re-implemented here.

**Families** (`Membership`). A family groups candidate logical document
identities across versions, copies and representations. Membership is a row
of its own, never the item's key, and is keyed by the exact version (eTag), so
a version change leaves the old row behind as history. A family key is one of:

* an identifier of a family kind (`FAMILY_KINDS`: drawing, RFI, submittal and
  change order numbers) that the document states as its *own*: found by the
  WP-PDI-11 rules in its head passages (the title area, `HEAD_PASSAGES`), or in
  its file name by `name_identifiers`. A head with more than
  `MAX_OWN_IDENTIFIERS` values of one kind is a list (a sheet index), never an
  identity; values deeper in the body are references, never identity.
* the normalized name stem *and* the parent folder (`stem_of`), only for a
  document no identifier places: two names alone, in different folders, never
  make a family (PLAT-10: never collapse by filename or title alone).

An identifier read from the file name alone (no content) does place a version
in that identifier's family as a `candidate`, across folders: the identifier,
not the title, is the key, and the membership never verifies.

Equal bytes never make a family: they make a `duplicate_bytes` relation and
nothing else (PLAT-10: equal SHA is not the same applicability or authority).

Membership status: never `verified` (a stated identifier says what a document
is about, not that it is that drawing or RFI: a transmittal or a markup states
the same number). Every membership is a `candidate` (agreement of content and
name is recorded as the reason `content_and_name_agree`); `rejected` when a
file name places the document in a family whose
kind its own content contradicts (the row keeps the rejected provenance).
Several own values of one kind keep every competing membership, each marked
`conflict`; nothing picks one.

**Relations** (`Relation`). The vocabulary is the published filter enum of
`project_documents.related` (`RelationType`); every type but `supersedes` is
derived. `supersedes` asserts authority, which a document cannot state for
itself (`AUTHORITY`), so no rule derives it. A relation carries its scoped
source and target endpoints with exact versions, its method, rule version,
status, reason, confidence and bounded evidence (passage ordinal, locator and
span, a path segment, or the digest basis; never a quote).

Status rule (`status_for`): `verified` only for a method in
`VERIFIABLE_METHODS` -- equal SHA-256 of both exact versions, an explicit safe
web URL, an explicit PDI document citation or an explicit native record id --
whose evidence is complete; every other method (shared or referenced
identifiers, name stems, revision label order, exact file names, known party
names, activity codes, roles, responses, and any model hint) is `candidate`.

**Cross-domain** (PLAT-11). Document to native record: an explicit record id
in a captured passage (the WP-CITE `BARE_ID` shape), resolved only among this
project's records (anything else is counted `out_of_scope_reference` and
dropped); a known party (entity) the WP-PDI-11 party rule finds in the content;
a schedule activity code stated in the content. Native record to document: the
document's safe web URL or PDI citation (verified), its exact unique file name,
or its own identifier (candidates). Nothing here writes or proposes a native
record: a document mentioning a commitment, decision, RFI or constraint is
evidence for a person to act on, never a write.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from itertools import pairwise
from types import MappingProxyType
from typing import Final

from my_pa.domain.common.citation import BARE_ID
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_documents.classification import (
    HEAD_PASSAGES,
    ClassifiedValue,
    ContentBasis,
    DocumentInput,
    Field,
    KnownParty,
    Method,
    Passage,
    classify,
    identifiers_in,
)
from my_pa.domain.project_documents.reads import safe_web_url

__all__ = [
    "AUTHORITY",
    "CONTENT_SCAN_CHARS",
    "DERIVED_TYPES",
    "FAMILY_KINDS",
    "MAX_FAMILY_PAIR_MEMBERS",
    "MAX_OWN_IDENTIFIERS",
    "MAX_TARGETS_PER_REFERENCE",
    "NATIVE_ID_KINDS",
    "RULES_VERSION",
    "STATUS_RANK",
    "VERIFIABLE_METHODS",
    "Completeness",
    "CurrentDocument",
    "Derivation",
    "DocumentVersion",
    "Endpoint",
    "EndpointKind",
    "InputProbe",
    "Membership",
    "MembershipBasis",
    "NativeSource",
    "Relation",
    "RelationMethod",
    "RelationState",
    "RelationStatus",
    "RelationType",
    "StoredMember",
    "StoredRelation",
    "derive",
    "family_id_for",
    "name_identifiers",
    "normalize_identifier",
    "relation_id_for",
    "relation_readiness",
    "status_for",
    "stem_of",
]

#: The rules' version: part of every relation id, so a rule change re-derives
#: (the old rows become `stale`, reason `rules_changed`, and stay as history).
RULES_VERSION: Final = "pdi-relations-v1"
#: What a captured document says about its own authority: nothing.
AUTHORITY: Final = "not_an_approval"
#: The identifier kinds whose own value names a logical document.
FAMILY_KINDS: Final = (
    "change_order_number",
    "drawing_number",
    "rfi_number",
    "submittal_number",
)
#: More own values of one kind than this in a head are a list, not an identity.
MAX_OWN_IDENTIFIERS: Final = 3
#: Families with more members than this keep their memberships but derive no
#: pairwise `possible_same_family` / `alternate_representation` rows (counted).
MAX_FAMILY_PAIR_MEMBERS: Final = 20
#: One reference resolves to at most this many targets (counted when cut).
MAX_TARGETS_PER_REFERENCE: Final = 10
#: Equal-digest groups larger than this pair only their first members (counted).
MAX_DUPLICATE_GROUP: Final = 20
#: The most passage characters the WP-PDI-11 rules read per document version.
CONTENT_SCAN_CHARS: Final = 200_000
#: The shortest exact file name a native record may name a document by.
MIN_FILE_NAME_CHARS: Final = 8
#: The shortest activity code matched in content (letters and digits both).
MIN_ACTIVITY_CODE_CHARS: Final = 4


class RelationType(StrEnum):
    """The relation vocabulary (the published `relation_types` filter enum)."""

    POSSIBLE_SAME_FAMILY = "possible_same_family"
    REVISION_OF = "revision_of"
    SUPERSEDES = "supersedes"
    DUPLICATE_BYTES = "duplicate_bytes"
    ALTERNATE_REPRESENTATION = "alternate_representation"
    PACKAGE_CONTAINS_ROLE = "package_contains_role"
    REFERENCES_DOCUMENT = "references_document"
    RESPONSE_TO = "response_to"
    RELATED_SCOPE = "related_scope"


#: Every type a rule derives: `supersedes` is accepted as a filter, never derived.
DERIVED_TYPES: Final = frozenset(RelationType) - {RelationType.SUPERSEDES}


class RelationStatus(StrEnum):
    """The four states PLAT-10 keeps apart (the published `statuses` filter enum)."""

    CANDIDATE = "candidate"
    VERIFIED = "verified"
    REJECTED = "rejected"
    STALE = "stale"


#: The order a read ranks by (lower first).
STATUS_RANK: Final[Mapping[RelationStatus, int]] = MappingProxyType(
    {
        RelationStatus.VERIFIED: 0,
        RelationStatus.CANDIDATE: 1,
        RelationStatus.REJECTED: 2,
        RelationStatus.STALE: 3,
    }
)


class RelationMethod(StrEnum):
    """How one relation was derived (the stored CHECK's vocabulary)."""

    BYTE_DIGEST_EQUAL = "byte_digest_equal"
    EXPLICIT_WEB_URL = "explicit_web_url"
    EXPLICIT_DOCUMENT_CITATION = "explicit_document_citation"
    EXPLICIT_RECORD_ID = "explicit_record_id"
    SHARED_IDENTIFIER = "shared_identifier"
    IDENTIFIER_REFERENCE = "identifier_reference"
    NAME_STEM_FOLDER = "name_stem_folder"
    REVISION_LABEL_ORDER = "revision_label_order"
    EXACT_FILE_NAME = "exact_file_name"
    KNOWN_PARTY_NAME = "known_party_name"
    ACTIVITY_CODE = "activity_code"
    CONTENT_ROLE_RULE = "content_role_rule"
    RESPONSE_NAME = "response_name"
    #: Reserved for an optional model-extracted relation (no such rule ships, and
    #: none may ever be verified).
    MODEL_HINT = "model_hint"


#: The only methods whose complete evidence may make a relation `verified`.
VERIFIABLE_METHODS: Final = frozenset(
    {
        RelationMethod.BYTE_DIGEST_EQUAL,
        RelationMethod.EXPLICIT_WEB_URL,
        RelationMethod.EXPLICIT_DOCUMENT_CITATION,
        RelationMethod.EXPLICIT_RECORD_ID,
    }
)


class EndpointKind(StrEnum):
    """What one end of a relation is (the stored CHECK's vocabulary)."""

    DOCUMENT = "document"
    ROLE = "role"
    COMMUNICATION_MESSAGE = "communication_message"
    MEETING = "meeting"
    MEETING_NOTE = "meeting_note"
    MEETING_TRANSCRIPT = "meeting_transcript"
    CONSTRAINT = "constraint"
    TASK = "task"
    SCHEDULE_ACTIVITY = "schedule_activity"
    COMMITMENT = "commitment"
    ENTITY = "entity"


#: Each native endpoint kind and the id kind its record id has (a meeting note
#: is cited by its meeting). The read discloses a native endpoint only when the
#: caller may read that id kind (`application.citations.KIND_READS`).
NATIVE_ID_KINDS: Final[Mapping[EndpointKind, IdKind]] = MappingProxyType(
    {
        EndpointKind.COMMUNICATION_MESSAGE: IdKind.COMMUNICATION_MESSAGE,
        EndpointKind.MEETING: IdKind.MEETING,
        EndpointKind.MEETING_NOTE: IdKind.MEETING,
        EndpointKind.MEETING_TRANSCRIPT: IdKind.MEETING_TRANSCRIPT,
        EndpointKind.CONSTRAINT: IdKind.PROJECT_CONSTRAINT,
        EndpointKind.TASK: IdKind.TASK,
        EndpointKind.SCHEDULE_ACTIVITY: IdKind.SCHEDULE_ACTIVITY,
        EndpointKind.COMMITMENT: IdKind.COMMITMENT,
        EndpointKind.ENTITY: IdKind.ENTITY,
    }
)
#: An explicit id in content names a record of one of these kinds.
_ID_PREFIX_KINDS: Final[Mapping[str, EndpointKind]] = MappingProxyType(
    {
        IdKind.COMMUNICATION_MESSAGE.value: EndpointKind.COMMUNICATION_MESSAGE,
        IdKind.MEETING.value: EndpointKind.MEETING,
        IdKind.MEETING_TRANSCRIPT.value: EndpointKind.MEETING_TRANSCRIPT,
        IdKind.PROJECT_CONSTRAINT.value: EndpointKind.CONSTRAINT,
        IdKind.TASK.value: EndpointKind.TASK,
        IdKind.SCHEDULE_ACTIVITY.value: EndpointKind.SCHEDULE_ACTIVITY,
        IdKind.COMMITMENT.value: EndpointKind.COMMITMENT,
    }
)


class MembershipBasis(StrEnum):
    """What placed a version in a family."""

    CONTENT_AND_NAME_IDENTIFIER = "content_and_name_identifier"
    CONTENT_IDENTIFIER = "content_identifier"
    NAME_IDENTIFIER = "name_identifier"
    NAME_STEM_FOLDER = "name_stem_folder"


# --- records -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DocumentVersion:
    """One current document version of the project, as the derivation reads it."""

    drive_id: str
    item_id: str
    source_etag: str
    library: str
    name: str
    path: str
    web_url: str | None = None
    modified_utc: str | None = None
    #: SHA-256 of the exact version's bytes, when known, and where it came from
    #: (`mirror_binding`: verified local bytes; `content_object`: the admitted
    #: CONTENT object's source digest).
    digest: str | None = None
    digest_basis: str | None = None
    #: The admitted captured passages of this exact version (CONTENT current).
    passages: tuple[Passage, ...] = field(default=(), repr=False)
    #: Whether a character budget cut this version's passages: its stored
    #: statuses are then neither moved nor made stale by the pass.
    content_truncated: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.drive_id, self.item_id)

    def endpoint(self) -> Endpoint:
        return Endpoint(
            kind=EndpointKind.DOCUMENT,
            drive_id=self.drive_id,
            item_id=self.item_id,
            version=self.source_etag,
            digest=self.digest,
        )


@dataclass(frozen=True, slots=True)
class NativeSource:
    """One native record of the project in scope: its id, version and text."""

    kind: EndpointKind
    record_id: str
    version: str
    text: str = field(repr=False)

    def endpoint(self) -> Endpoint:
        return Endpoint(kind=self.kind, version=self.version, record_id=self.record_id)


@dataclass(frozen=True, slots=True, order=True)
class Endpoint:
    """One end of a relation: a document version, a role in it, or a native record."""

    kind: EndpointKind
    drive_id: str | None = None
    item_id: str | None = None
    #: The document's source eTag, or the native record's source version.
    version: str | None = None
    #: The native record id, the entity id or the role name.
    record_id: str | None = None
    digest: str | None = field(default=None, compare=False)

    def identity(self) -> str:
        return "\x1f".join(
            (
                self.kind.value,
                self.drive_id or "",
                self.item_id or "",
                self.version or "",
                self.record_id or "",
            )
        )


@dataclass(frozen=True, slots=True)
class Relation:
    """One typed relation, its derivation and its bounded evidence."""

    relation_type: RelationType
    source: Endpoint
    target: Endpoint
    method: RelationMethod
    status: RelationStatus
    reason: str
    confidence: float
    evidence: tuple[Mapping[str, object], ...]
    #: Whether any evidence is a captured passage (withheld while CONTENT is off).
    content_basis: bool
    family_id: str | None = None


@dataclass(frozen=True, slots=True)
class Membership:
    """One exact document version's membership of one family."""

    family_id: str
    key_kind: str
    key_value: str
    drive_id: str
    item_id: str
    source_etag: str
    status: RelationStatus
    reason: str
    basis: MembershipBasis
    conflict: bool
    content_basis: bool
    revision: str | None
    revision_basis: str | None
    evidence: tuple[Mapping[str, object], ...]


@dataclass(frozen=True, slots=True)
class Completeness:
    """What one pass read in full, per component (MINOR 2 of review cycle 2).

    A stored row may be moved or made stale only when every endpoint of it is
    *settled*: a document item that was read with uncut passages, or that is
    known to be gone (not read although no `max_documents` cut happened); a
    native record of a kind read without a cut; a role or a known party (always
    read in full).
    """

    read_documents: frozenset[tuple[str, str]] = frozenset()
    cut_documents: frozenset[tuple[str, str]] = frozenset()
    cut_native_kinds: frozenset[EndpointKind] = frozenset()
    #: Whether every current version was selected (no `max_documents` cut): an
    #: item not read is then known to be gone, which settles it too.
    documents_complete: bool = True

    def settles_member(self, drive_id: str, item_id: str) -> bool:
        key = (drive_id, item_id)
        if key in self.cut_documents:
            return False
        return key in self.read_documents or self.documents_complete

    def settles(self, endpoint: Endpoint) -> bool:
        if endpoint.kind is EndpointKind.DOCUMENT:
            return self.settles_member(endpoint.drive_id or "", endpoint.item_id or "")
        if endpoint.kind in (EndpointKind.ROLE, EndpointKind.ENTITY):
            return True
        return endpoint.kind not in self.cut_native_kinds


@dataclass(frozen=True, slots=True)
class InputProbe:
    """The cheap change probe of one project's derivation inputs (no text read).

    `digest` covers the selected current versions and their metadata, digests,
    current content object versions, native record ids and versions, known
    parties, the budgets and the rules version: an unchanged digest means an
    unchanged derivation, so no text is read.
    """

    digest: str
    documents: tuple[DocumentVersion, ...]
    documents_cut: bool
    content_keys: frozenset[tuple[str, str, str]]
    native_counts: Mapping[EndpointKind, int]
    cut_native_kinds: frozenset[EndpointKind]


@dataclass(frozen=True, slots=True)
class Derivation:
    """Everything one derivation found, and its closed counts."""

    relations: tuple[Relation, ...]
    members: tuple[Membership, ...]
    counts: Mapping[str, int]


# --- identities ----------------------------------------------------------------------


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def family_id_for(project_id: str, key_kind: str, key_value: str) -> str:
    """A stable, opaque family id: the project and the family key, nothing else."""
    return "fam_" + _digest("family", project_id, key_kind, key_value)[:32]


def relation_id_for(project_id: str, relation: Relation) -> str:
    """A stable, opaque relation id: type, both exact endpoints, method and rules."""
    return (
        "rel_"
        + _digest(
            "relation",
            project_id,
            relation.relation_type.value,
            relation.source.identity(),
            relation.target.identity(),
            relation.method.value,
            RULES_VERSION,
        )[:32]
    )


def status_for(method: RelationMethod, *, evidence_complete: bool) -> RelationStatus:
    """`verified` only for a verifiable method with complete evidence; else `candidate`."""
    if method in VERIFIABLE_METHODS and evidence_complete:
        return RelationStatus.VERIFIED
    return RelationStatus.CANDIDATE


# --- normalization -------------------------------------------------------------------

_NUMBER: Final = re.compile(r"\d+")
_SPACE: Final = re.compile(r"\s+")


def normalize_identifier(kind: str, value: str) -> str:
    """One comparable form: case, spacing and hyphens folded; numbers unpadded."""
    text = _SPACE.sub(" ", value).strip().upper()
    if kind in ("rfi_number", "change_order_number", "revision"):
        return _NUMBER.sub(lambda match: str(int(match.group(0))), text).replace(" ", "")
    if kind == "drawing_number":
        return text.replace("-", "").replace(" ", "")
    return text.replace(" ", "")


_NAME_RULES: Final = (
    ("rfi_number", re.compile(r"(?i)(?<![A-Za-z0-9])RFI[\s_#-]*(?:no\.?\s*)?(\d{1,4})(?!\d)")),
    (
        "submittal_number",
        re.compile(
            r"(?i)(?<![A-Za-z0-9])submittal[\s_#-]*(?:no\.?\s*)?([0-9][0-9A-Za-z.\-]{0,19})(?<![.\-])"
        ),
    ),
    (
        "change_order_number",
        re.compile(
            r"(?<![A-Za-z0-9])(?:(?i:change[\s_-]*order)|CO)[\s_#-]*(?:(?i:no)\.?\s*)?(\d{1,4})(?!\d)"
        ),
    ),
    (
        "drawing_number",
        re.compile(r"(?<![A-Za-z0-9])([A-Z]{1,2}-?(?:\d{3}|\d{1,3}\.\d{1,3}))(?![A-Za-z0-9])"),
    ),
)
#: Letter prefixes a drawing-number shape takes that name something else.
_NOT_DRAWING: Final = frozenset({"CO", "PO", "NO", "RFI", "V", "R", "Q", "ID"})
_NAME_REVISION: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:rev(?:ision)?|v)[\s_.#-]*([A-Z0-9]{1,3})(?![A-Za-z0-9])"
)
_STEM_NOISE: Final = re.compile(
    r"(?i)(?<![a-z0-9])(?:rev(?:ision)?[\s_.#-]*[a-z0-9]{1,3}|v\d{1,3}|final|draft|copy|"
    r"\d{4}[-_.]?\d{2}[-_.]?\d{2}|\d{1,2}[-_.]\d{1,2}[-_.]\d{2,4}|\(\d{1,3}\))(?![a-z0-9])"
)
_NON_WORD: Final = re.compile(r"[^a-z0-9]+")
#: A native (editable) source format, and the exported representations.
_NATIVE_FORMATS: Final = frozenset({"xlsx", "xlsm", "xls", "docx", "doc", "dwg", "pptx", "ppt"})
_EXPORT_FORMATS: Final = frozenset({"pdf"})


def _split_name(name: str) -> tuple[str, str]:
    if "." in name:
        stem, extension = name.rsplit(".", 1)
        return stem, extension.lower()
    return name, ""


def name_identifiers(name: str) -> dict[str, set[str]]:
    """The family-kind identifiers a file name states, normalized, by kind."""
    stem, _ = _split_name(name)
    found: dict[str, set[str]] = defaultdict(set)
    for kind, pattern in _NAME_RULES:
        for match in pattern.finditer(stem):
            value = match.group(1)
            if kind == "drawing_number":
                prefix = re.match(r"[A-Z]+", value)
                if prefix is None or prefix.group(0) in _NOT_DRAWING:
                    continue
            found[kind].add(normalize_identifier(kind, value))
    return dict(found)


def _name_revision(name: str) -> str | None:
    stem, _ = _split_name(name)
    labels = {normalize_identifier("revision", m.group(1)) for m in _NAME_REVISION.finditer(stem)}
    return next(iter(labels)) if len(labels) == 1 else None


def stem_of(name: str) -> str:
    """The name's stem without revision, version, date and copy noise (lowercase words)."""
    stem, _ = _split_name(name)
    cleaned = _STEM_NOISE.sub(" ", stem.lower())
    return " ".join(token for token in _NON_WORD.split(cleaned) if token)


def _folder(path: str) -> str:
    parts = [part for part in re.split(r"[\\/]", path) if part]
    return "/".join(parts[:-1])


def _revision_order(labels: Iterable[str]) -> list[str] | None:
    """The labels oldest first when they are all numbers or all single letters."""
    distinct = sorted(set(labels))
    if all(label.isdigit() for label in distinct):
        return sorted(distinct, key=int)
    if all(len(label) == 1 and label.isalpha() for label in distinct):
        return distinct
    return None


# --- per-document profile ------------------------------------------------------------


@dataclass(slots=True)
class _Profile:
    document: DocumentVersion
    #: kind -> {normalized value: first evidence}
    own: dict[str, dict[str, Mapping[str, object]]]
    references: dict[str, dict[str, Mapping[str, object]]]
    names: dict[str, set[str]]
    revision: str | None
    revision_basis: str | None
    revision_evidence: Mapping[str, object] | None
    roles: dict[str, tuple[Mapping[str, object], ...]]
    parties: dict[str, tuple[Mapping[str, object], ...]]
    stem: str
    folder: str
    extension: str
    response: bool
    counts: Counter[str]


def _passage_ref(value: ClassifiedValue) -> Mapping[str, object] | None:
    for ref in value.evidence:
        if ref.passage is not None:
            return {
                "side": "document",
                "passage": ref.passage,
                "locator": ref.locator,
                "start": ref.start,
                "end": ref.end,
            }
    return None


def _profile(document: DocumentVersion, parties: Sequence[KnownParty], scan_chars: int) -> _Profile:
    counts: Counter[str] = Counter()
    passages = tuple(sorted(document.passages, key=lambda p: p.ordinal))
    values = classify(
        DocumentInput(
            basis=ContentBasis.CONTENT if passages else ContentBasis.NO_CONTENT,
            path=document.path,
            passages=passages,
            parties=tuple(parties),
        ),
        max_scan_chars=scan_chars,
    )
    head = {passage.ordinal for passage in passages[:HEAD_PASSAGES]}
    own: dict[str, dict[str, Mapping[str, object]]] = defaultdict(dict)
    references: dict[str, dict[str, Mapping[str, object]]] = defaultdict(dict)
    revisions: dict[str, Mapping[str, object]] = {}
    roles: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    found_parties: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for value in values:
        ref = _passage_ref(value)
        if ref is None or value.method is Method.LOCAL_MODEL:
            continue
        if value.field is Field.IDENTIFIER and value.qualifier is not None:
            kind = value.qualifier
            normalized = normalize_identifier(kind, value.value)
            in_head = ref["passage"] in head
            if kind == "revision" and in_head:
                revisions.setdefault(normalized, ref)
            elif kind in FAMILY_KINDS:
                (own if in_head else references)[kind].setdefault(normalized, ref)
        elif value.field is Field.ROLE:
            roles[value.value].append(ref)
        elif value.field is Field.VENDOR and value.qualifier is not None:
            found_parties[value.qualifier].append(ref)
    for kind in list(own):
        if len(own[kind]) > MAX_OWN_IDENTIFIERS:
            # A sheet index or a list: references, never an identity.
            counts["identifier_list"] += 1
            references[kind].update(own.pop(kind))
    names = name_identifiers(document.name)
    for kind in list(names):
        if len(names[kind]) > MAX_OWN_IDENTIFIERS:
            names.pop(kind)
    revision: str | None = None
    basis: str | None = None
    evidence: Mapping[str, object] | None = None
    if len(revisions) == 1:
        revision, evidence = next(iter(revisions.items()))
        basis = "content"
    elif not revisions:
        revision = _name_revision(document.name)
        if revision is not None:
            basis = "name"
            evidence = {"side": "document", "segment": "name"}
    else:
        counts["revision_conflict"] += 1
    stem, extension = _split_name(document.name)
    tokens = set(_NON_WORD.split(stem.lower()))
    return _Profile(
        document=document,
        own={kind: dict(found) for kind, found in own.items() if found},
        references={kind: dict(found) for kind, found in references.items() if found},
        names=names,
        revision=revision,
        revision_basis=basis,
        revision_evidence=evidence,
        roles={role: tuple(refs) for role, refs in roles.items()},
        parties={entity: tuple(refs[:3]) for entity, refs in found_parties.items()},
        stem=stem_of(document.name),
        folder=_folder(document.path),
        extension=extension,
        response=bool(tokens & {"response", "responses", "answered", "answer"}),
        counts=counts,
    )


# --- the derivation ------------------------------------------------------------------


@dataclass(slots=True)
class _Collector:
    project_id: str
    relations: dict[tuple[str, str, str, str], Relation] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)
    #: `(type, source, target)` already linked by any method: a weaker method for
    #: the same pair adds nothing (an explicit link already says more).
    pairs: set[tuple[str, str, str]] = field(default_factory=set)

    def linked(self, relation_type: RelationType, source: Endpoint, target: Endpoint) -> bool:
        return (relation_type.value, source.identity(), target.identity()) in self.pairs

    def add(
        self,
        relation_type: RelationType,
        source: Endpoint,
        target: Endpoint,
        method: RelationMethod,
        *,
        reason: str,
        confidence: float,
        evidence: Iterable[Mapping[str, object]],
        evidence_complete: bool = True,
        family_id: str | None = None,
    ) -> None:
        if source.identity() == target.identity():
            return
        refs = tuple(evidence)
        key = (relation_type.value, source.identity(), target.identity(), method.value)
        if key in self.relations:
            return
        self.pairs.add((relation_type.value, source.identity(), target.identity()))
        self.relations[key] = Relation(
            relation_type=relation_type,
            source=source,
            target=target,
            method=method,
            status=status_for(method, evidence_complete=evidence_complete),
            reason=reason,
            confidence=confidence,
            evidence=refs[:6],
            content_basis=any("passage" in ref for ref in refs),
            family_id=family_id,
        )


def _ordered(first: DocumentVersion, second: DocumentVersion) -> tuple[Endpoint, Endpoint]:
    left, right = sorted((first, second), key=lambda d: (d.drive_id, d.item_id, d.source_etag))
    return left.endpoint(), right.endpoint()


def _families(
    project_id: str, profiles: Sequence[_Profile]
) -> tuple[list[Membership], Counter[str]]:
    counts: Counter[str] = Counter()
    members: list[Membership] = []
    placed: set[tuple[str, str]] = set()

    def member(
        profile: _Profile,
        kind: str,
        value: str,
        *,
        status: RelationStatus,
        reason: str,
        basis: MembershipBasis,
        conflict: bool,
        evidence: Sequence[Mapping[str, object]],
    ) -> None:
        document = profile.document
        members.append(
            Membership(
                family_id=family_id_for(project_id, kind, value),
                key_kind=kind,
                key_value=value,
                drive_id=document.drive_id,
                item_id=document.item_id,
                source_etag=document.source_etag,
                status=status,
                reason=reason,
                basis=basis,
                conflict=conflict,
                content_basis=any("passage" in ref for ref in evidence)
                or (profile.revision_basis == "content"),
                revision=profile.revision,
                revision_basis=profile.revision_basis,
                evidence=tuple(evidence),
            )
        )
        if status is not RelationStatus.REJECTED:
            placed.add(document.key)

    for profile in profiles:
        for kind in FAMILY_KINDS:
            if kind == "rfi_number" and profile.response:
                continue  # a response answers the RFI's family; `response_to` links it
            own = profile.own.get(kind, {})
            names = profile.names.get(kind, set())
            if own:
                conflict = len(own) > 1
                for value, ref in sorted(own.items()):
                    agreed = value in names
                    evidence: list[Mapping[str, object]] = [ref]
                    if agreed:
                        evidence.append({"side": "document", "segment": "name"})
                    member(
                        profile,
                        kind,
                        value,
                        status=RelationStatus.CANDIDATE,
                        reason="content_and_name_agree" if agreed else "content_identifier",
                        basis=MembershipBasis.CONTENT_AND_NAME_IDENTIFIER
                        if agreed
                        else MembershipBasis.CONTENT_IDENTIFIER,
                        conflict=conflict,
                        evidence=evidence,
                    )
                for value in sorted(names - set(own)):
                    counts["membership_rejected"] += 1
                    member(
                        profile,
                        kind,
                        value,
                        status=RelationStatus.REJECTED,
                        reason="contradicted_by_content_identifier",
                        basis=MembershipBasis.NAME_IDENTIFIER,
                        conflict=True,
                        evidence=[
                            {"side": "document", "segment": "name"},
                            *own.values(),
                        ],
                    )
            elif names:
                for value in sorted(names):
                    member(
                        profile,
                        kind,
                        value,
                        status=RelationStatus.CANDIDATE,
                        reason="name_identifier",
                        basis=MembershipBasis.NAME_IDENTIFIER,
                        conflict=len(names) > 1,
                        evidence=[{"side": "document", "segment": "name"}],
                    )
    # Name stem and folder, only for versions no identifier places.
    by_stem: dict[tuple[str, str], list[_Profile]] = defaultdict(list)
    for profile in profiles:
        if profile.document.key in placed or len(profile.stem) < 4:
            continue
        by_stem[(profile.folder, profile.stem)].append(profile)
    for (folder, stem), group in sorted(by_stem.items()):
        if len(group) < 2:
            continue
        for profile in group:
            member(
                profile,
                "name_stem",
                f"{folder}/{stem}",
                status=RelationStatus.CANDIDATE,
                reason="same_stem_same_folder",
                basis=MembershipBasis.NAME_STEM_FOLDER,
                conflict=False,
                evidence=[{"side": "document", "segment": "name"}, {"segment": "folder"}],
            )
    return members, counts


def _family_relations(
    collect: _Collector, members: Sequence[Membership], by_key: Mapping[tuple[str, str], _Profile]
) -> None:
    families: dict[str, list[Membership]] = defaultdict(list)
    for found in members:
        if found.status is not RelationStatus.REJECTED:
            families[found.family_id].append(found)
    for family_id, group in sorted(families.items()):
        profiles = [by_key[(m.drive_id, m.item_id)] for m in group]
        method = (
            RelationMethod.NAME_STEM_FOLDER
            if group[0].key_kind == "name_stem"
            else RelationMethod.SHARED_IDENTIFIER
        )
        key_evidence = {"family_key_kind": group[0].key_kind}
        if len(profiles) > MAX_FAMILY_PAIR_MEMBERS:
            collect.counts["family_pairs_skipped"] += 1
        else:
            for index, first in enumerate(profiles):
                for second in profiles[index + 1 :]:
                    source, target = _ordered(first.document, second.document)
                    collect.add(
                        RelationType.POSSIBLE_SAME_FAMILY,
                        source,
                        target,
                        method,
                        reason=group[0].key_kind,
                        confidence=0.6,
                        evidence=(key_evidence,),
                        family_id=family_id,
                    )
                    formats = {first.extension, second.extension}
                    if formats & _NATIVE_FORMATS and formats & _EXPORT_FORMATS:
                        export, native = (
                            (first, second)
                            if first.extension in _EXPORT_FORMATS
                            else (second, first)
                        )
                        collect.add(
                            RelationType.ALTERNATE_REPRESENTATION,
                            export.document.endpoint(),
                            native.document.endpoint(),
                            method,
                            reason=f"{export.extension}_of_{native.extension}",
                            confidence=0.6,
                            evidence=(
                                key_evidence,
                                {"source_format": export.extension},
                                {"target_format": native.extension},
                            ),
                            family_id=family_id,
                        )
        labelled = [p for p in profiles if p.revision is not None]
        order = _revision_order(p.revision for p in labelled if p.revision is not None)
        if order is None or len(order) < 2:
            continue
        by_label: dict[str, list[_Profile]] = defaultdict(list)
        for profile in labelled:
            if profile.revision is not None:
                by_label[profile.revision].append(profile)
        for older, newer in pairwise(order):
            for new in by_label[newer]:
                for old in by_label[older]:
                    evidence: list[Mapping[str, object]] = [
                        {**(new.revision_evidence or {}), "revision": newer, "end_side": "source"},
                        {**(old.revision_evidence or {}), "revision": older, "end_side": "target"},
                    ]
                    collect.add(
                        RelationType.REVISION_OF,
                        new.document.endpoint(),
                        old.document.endpoint(),
                        RelationMethod.REVISION_LABEL_ORDER,
                        reason="revision_label_order",
                        confidence=0.5,
                        evidence=evidence,
                        family_id=family_id,
                    )


def _duplicates(collect: _Collector, documents: Sequence[DocumentVersion]) -> None:
    groups: dict[str, list[DocumentVersion]] = defaultdict(list)
    for document in documents:
        if document.digest:
            groups[document.digest].append(document)
    for _, group in sorted(groups.items()):
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda d: (d.drive_id, d.item_id))
        if len(ordered) > MAX_DUPLICATE_GROUP:
            collect.counts["duplicate_group_cut"] += 1
            ordered = ordered[:MAX_DUPLICATE_GROUP]
        for index, first in enumerate(ordered):
            for second in ordered[index + 1 :]:
                source, target = _ordered(first, second)
                collect.add(
                    RelationType.DUPLICATE_BYTES,
                    source,
                    target,
                    RelationMethod.BYTE_DIGEST_EQUAL,
                    reason="equal_sha256_not_same_authority",
                    confidence=1.0,
                    evidence=(
                        {
                            "algorithm": "sha256",
                            "source_basis": first.digest_basis,
                            "target_basis": second.digest_basis,
                        },
                    ),
                    evidence_complete=first.digest_basis is not None
                    and second.digest_basis is not None,
                )


_URL: Final = re.compile(r"https://[^\s<>()\[\]\"'|]+")
#: A PDI document citation without a safe web URL: `[drive/item | file_name]`.
_DOCUMENT_CITATION: Final = re.compile(r"\[([^\s\[\]|/]{1,512})/([^\s\[\]|]{1,512}) \| file_")
_NAME_BREAK: Final = re.compile(r"[\s/\\\"'<>|]")
_FILE_TOKEN: Final = re.compile(
    r"(?i)([^\s/\\\"'<>|]{1,200}\.(?:pdf|docx?|xlsx|xlsm|xls|pptx?|dwg|csv|txt|zip))(?![A-Za-z0-9])"
)
_TOKEN: Final = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9-]{3,19})(?![A-Za-z0-9])")


def _first_url(text: str) -> Iterable[tuple[str, int, int]]:
    for match in _URL.finditer(text):
        url = safe_web_url(match.group(0).rstrip(".,;:"))
        if url is not None:
            yield url, match.start(), match.end()


def _passage_span(passage: Passage, start: int, end: int) -> Mapping[str, object]:
    return {
        "side": "document",
        "passage": passage.ordinal,
        "locator": passage.locator,
        "start": start,
        "end": end,
    }


def _record_span(start: int, end: int) -> Mapping[str, object]:
    return {"side": "record", "start": start, "end": end}


def _references(
    collect: _Collector,
    profiles: Sequence[_Profile],
    members: Sequence[Membership],
    natives: Sequence[NativeSource],
) -> None:
    by_url: dict[str, DocumentVersion] = {}
    by_key: dict[tuple[str, str], DocumentVersion] = {}
    names: dict[str, list[DocumentVersion]] = defaultdict(list)
    for profile in profiles:
        document = profile.document
        by_key[document.key] = document
        url = safe_web_url(document.web_url)
        if url is not None:
            by_url[url] = document
        names[document.name.lower()].append(document)
    by_suffix: dict[str, list[str]] = defaultdict(list)
    for name in names:
        by_suffix[_NAME_BREAK.split(name)[-1]].append(name)
    family_owners: dict[tuple[str, str], list[DocumentVersion]] = defaultdict(list)
    for found in members:
        if found.status is not RelationStatus.REJECTED and found.key_kind in FAMILY_KINDS:
            family_owners[(found.key_kind, found.key_value)].append(
                by_key[(found.drive_id, found.item_id)]
            )
    natives_by_id = {(native.kind, native.record_id): native for native in natives}
    activities: dict[str, NativeSource] = {}
    for native in natives:
        if native.kind is EndpointKind.SCHEDULE_ACTIVITY:
            code = native.text.split(" ", 1)[0] if native.text else ""
            if (
                len(code) >= MIN_ACTIVITY_CODE_CHARS
                and any(c.isdigit() for c in code)
                and any(c.isalpha() for c in code)
            ):
                activities[code.upper()] = native

    def owners(kind: str, value: str, exclude: tuple[str, str]) -> list[DocumentVersion]:
        found = [d for d in family_owners.get((kind, value), ()) if d.key != exclude]
        if len(found) > MAX_TARGETS_PER_REFERENCE:
            collect.counts["reference_targets_cut"] += 1
        return sorted(found, key=lambda d: d.key)[:MAX_TARGETS_PER_REFERENCE]

    # Document -> document and document -> native record.
    for profile in profiles:
        document = profile.document
        source = document.endpoint()
        for passage in document.passages:
            for url, start, end in _first_url(passage.text):
                target = by_url.get(url)
                if target is not None and target.key != document.key:
                    collect.add(
                        RelationType.REFERENCES_DOCUMENT,
                        source,
                        target.endpoint(),
                        RelationMethod.EXPLICIT_WEB_URL,
                        reason="web_url_in_content",
                        confidence=1.0,
                        evidence=(_passage_span(passage, start, end),),
                    )
            for match in BARE_ID.finditer(passage.text):
                record_id = match.group(0)
                id_kind = _ID_PREFIX_KINDS.get(record_id.split("_", 1)[0])
                if id_kind is None:
                    continue
                cited = natives_by_id.get((id_kind, record_id))
                if cited is None:
                    collect.counts["out_of_scope_reference"] += 1
                    continue
                collect.add(
                    RelationType.REFERENCES_DOCUMENT,
                    source,
                    cited.endpoint(),
                    RelationMethod.EXPLICIT_RECORD_ID,
                    reason="record_id_in_content",
                    confidence=1.0,
                    evidence=(_passage_span(passage, *match.span()),),
                )
            if activities:
                for match in _TOKEN.finditer(passage.text):
                    activity = activities.get(match.group(1).upper())
                    if activity is not None:
                        collect.add(
                            RelationType.RELATED_SCOPE,
                            source,
                            activity.endpoint(),
                            RelationMethod.ACTIVITY_CODE,
                            reason="activity_code_in_content",
                            confidence=0.4,
                            evidence=(_passage_span(passage, *match.span(1)),),
                        )
        for kind, values in sorted(profile.references.items()):
            for value, ref in sorted(values.items()):
                for target in owners(kind, value, document.key):
                    if collect.linked(RelationType.REFERENCES_DOCUMENT, source, target.endpoint()):
                        continue
                    collect.add(
                        RelationType.REFERENCES_DOCUMENT,
                        source,
                        target.endpoint(),
                        RelationMethod.IDENTIFIER_REFERENCE,
                        reason=kind,
                        confidence=0.5,
                        evidence=(ref, {"identifier_kind": kind}),
                    )
        if profile.response:
            answered = set(profile.names.get("rfi_number", set()))
            answered |= set(profile.own.get("rfi_number", {}))
            for value in sorted(answered):
                for target in owners("rfi_number", value, document.key):
                    collect.add(
                        RelationType.RESPONSE_TO,
                        source,
                        target.endpoint(),
                        RelationMethod.RESPONSE_NAME,
                        reason="response_names_rfi",
                        confidence=0.5,
                        evidence=({"side": "document", "segment": "name"},),
                    )
        for entity_id, refs in sorted(profile.parties.items()):
            collect.add(
                RelationType.RELATED_SCOPE,
                source,
                Endpoint(kind=EndpointKind.ENTITY, record_id=entity_id),
                RelationMethod.KNOWN_PARTY_NAME,
                reason="known_party_in_content",
                confidence=0.5,
                evidence=refs,
            )
        if len(profile.roles) >= 2:
            for role, refs in sorted(profile.roles.items()):
                collect.add(
                    RelationType.PACKAGE_CONTAINS_ROLE,
                    source,
                    Endpoint(kind=EndpointKind.ROLE, record_id=role),
                    RelationMethod.CONTENT_ROLE_RULE,
                    reason="role_inside_document_not_a_file",
                    confidence=0.5,
                    evidence=refs[:3],
                )
    # Native record -> document.
    for native in natives:
        source = native.endpoint()
        text = native.text
        for url, start, end in _first_url(text):
            target = by_url.get(url)
            if target is not None:
                collect.add(
                    RelationType.REFERENCES_DOCUMENT,
                    source,
                    target.endpoint(),
                    RelationMethod.EXPLICIT_WEB_URL,
                    reason="web_url_in_record",
                    confidence=1.0,
                    evidence=(_record_span(start, end),),
                )
        for match in _DOCUMENT_CITATION.finditer(text):
            target = by_key.get((match.group(1), match.group(2)))
            if target is not None:
                collect.add(
                    RelationType.REFERENCES_DOCUMENT,
                    source,
                    target.endpoint(),
                    RelationMethod.EXPLICIT_DOCUMENT_CITATION,
                    reason="document_citation_in_record",
                    confidence=1.0,
                    evidence=(_record_span(*match.span()),),
                )
        lowered = text.lower()
        for match in _FILE_TOKEN.finditer(text):
            token = match.group(1).lower()
            for name in by_suffix.get(token, ()):
                named = names[name]
                if len(named) != 1 or len(name) < MIN_FILE_NAME_CHARS or name not in lowered:
                    continue
                start = lowered.find(name)
                if collect.linked(RelationType.REFERENCES_DOCUMENT, source, named[0].endpoint()):
                    continue
                collect.add(
                    RelationType.REFERENCES_DOCUMENT,
                    source,
                    named[0].endpoint(),
                    RelationMethod.EXACT_FILE_NAME,
                    reason="unique_file_name_in_record",
                    confidence=0.6,
                    evidence=(_record_span(start, start + len(name)),),
                )
        for stated in identifiers_in((Passage(0, "record", text),)):
            stated_kind = stated.qualifier
            if stated_kind is None or stated_kind not in FAMILY_KINDS:
                continue
            normalized = normalize_identifier(stated_kind, stated.value)
            span = stated.evidence[0]
            for target in owners(stated_kind, normalized, ("", "")):
                if collect.linked(RelationType.REFERENCES_DOCUMENT, source, target.endpoint()):
                    continue
                collect.add(
                    RelationType.REFERENCES_DOCUMENT,
                    source,
                    target.endpoint(),
                    RelationMethod.IDENTIFIER_REFERENCE,
                    reason=stated_kind,
                    confidence=0.4,
                    evidence=(
                        _record_span(span.start or 0, span.end or 0),
                        {"identifier_kind": stated_kind},
                    ),
                )


def derive(
    project_id: str,
    documents: Sequence[DocumentVersion],
    natives: Sequence[NativeSource] = (),
    parties: Sequence[KnownParty] = (),
    *,
    scan_chars: int = CONTENT_SCAN_CHARS,
) -> Derivation:
    """Every family membership and relation of one project's current versions.

    Deterministic: the same input gives the same output in the same order.
    """
    ordered = sorted(documents, key=lambda d: (d.drive_id, d.item_id))
    profiles = [_profile(document, parties, scan_chars) for document in ordered]
    collect = _Collector(project_id)
    for profile in profiles:
        collect.counts.update(profile.counts)
    members, family_counts = _families(project_id, profiles)
    collect.counts.update(family_counts)
    by_key = {profile.document.key: profile for profile in profiles}
    _family_relations(collect, members, by_key)
    _duplicates(collect, ordered)
    natives_sorted = sorted(natives, key=lambda n: (n.kind.value, n.record_id))
    _references(collect, profiles, members, natives_sorted)
    relations = tuple(
        sorted(collect.relations.values(), key=lambda r: relation_id_for(project_id, r))
    )
    collect.counts["documents"] = len(ordered)
    collect.counts["native_records"] = len(natives_sorted)
    collect.counts["relations"] = len(relations)
    collect.counts["memberships"] = len(members)
    collect.counts["families"] = len({m.family_id for m in members})
    return Derivation(
        relations=relations,
        members=tuple(sorted(members, key=lambda m: (m.family_id, m.drive_id, m.item_id))),
        counts=MappingProxyType(dict(sorted(collect.counts.items()))),
    )


# --- stored rows (the read port's records) -------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredRelation:
    """One stored relation row as a read sees it (before its query-time guard)."""

    relation_id: str
    relation_type: str
    method: str
    rules_version: str
    status: str
    status_reason: str
    confidence: float
    source: Endpoint
    target: Endpoint
    family_id: str | None
    content_basis: bool
    evidence: tuple[Mapping[str, object], ...]
    derived_at: datetime
    status_since: datetime


@dataclass(frozen=True, slots=True)
class StoredMember:
    """One stored family membership row."""

    family_id: str
    key_kind: str
    key_value: str
    drive_id: str
    item_id: str
    source_etag: str
    rules_version: str
    status: str
    status_reason: str
    basis: str
    conflict: bool
    content_basis: bool
    revision: str | None
    revision_basis: str | None
    evidence: tuple[Mapping[str, object], ...]
    derived_at: datetime
    status_since: datetime


@dataclass(frozen=True, slots=True)
class RelationState:
    """One project's derivation state."""

    project_id: str
    passes: int
    failures: int
    last_pass_at: datetime | None
    last_outcome: str | None
    last_success_at: datetime | None
    rules_version: str | None
    input_digest: str | None
    documents: int | None
    native_records: int | None
    relations: int | None
    memberships: int | None
    truncated: bool


@dataclass(frozen=True, slots=True)
class CurrentDocument:
    """One item's current exact version, as the read's guard sees it."""

    drive_id: str
    item_id: str
    source_etag: str
    library: str
    name: str
    web_url: str | None
    modified_utc: str | None
    index_publication_id: str


def relation_readiness(state: RelationState | None) -> str:
    """`relations_not_built`, `stale` (rules changed since the last success) or `ready`."""
    if state is None or state.last_success_at is None:
        return "relations_not_built"
    if state.rules_version != RULES_VERSION:
        return "stale"
    return "ready"
