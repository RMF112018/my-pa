"""WP-PDI-14: project association and evidentiary authority, the pure rules.

Standard library only. Nothing here touches a database, a clock or a request.

**Why.** Where a document is stored is not what project it belongs to, and
belonging to a project is not the same as being authoritative evidence for it.
A geotechnical report of another developer filed in this project's team files
is external reference material; an environmental report titled after another
facility can be this project's controlling site evidence. This module is the
My PA native layer that records that judgment over the unchanged INDEX: the
PDI-PUB INDEX and ENRICHMENT formats, the catalog, originals, paths, versions,
publications and classification lineage are never changed by it.

**Record** (`AssociationRecord`). One decision about one target in one subject
project of one Principal:

* the target (`Target`): an item (`drive_id`, `item_id`), narrowed to one
  version (`source_etag`), or broadened by a *path rule*: a source-path prefix
  within one drive, declared as data by an authorized decider (never a code
  constant: no filename, folder or suppression rule exists in code);
* `association_class` (`AssociationClass`) and `authority` (`Authority`), with
  an optional `authority_qualifier` (a lower-case code such as
  `submitted_not_approved`);
* `other_projects`: the other projects the document applies to, each with its
  own class and authority;
* `basis`: evidence refs (passage locators, publication ids, paths, notes);
* `decided_by` (`DecidedBy`) and the actor's id, `decided_at`;
* `supersedes`: the record it replaces in its *slot* (`slot_key`: the subject
  project, decider and target). A slot's records form one linear chain;
  nothing is updated in place. A revocation is a superseding record with no
  class (`revoked`): the slot then decides nothing until a later record.

**Shapes** (`validate`). A path rule is always `decided_by = rule`, and `rule`
is always a path rule. A proposal (`decided_by = proposal`) is always
`unresolved` with authority `none` and an item or version target. `unrelated`
carries authority `none`. `related`, `external_reference` and `unresolved`
never carry `controlling` (so they can never be presented as controlling
evidence, by construction).

**Default.** A document with no applicable decision is `primary` with authority
`supporting` (`DEFAULT`, `defaulted = True`): it is served exactly as before
this layer, as evidence of the project, and no controlling authority is
claimed without a decision.

**Precedence** (`resolve`, deterministic; since `pdi-association-v2`). Proposals
never decide anything. Among the live, unrevoked decisions that apply to one
item version:

1. the subject project's *own* decisions (any decider) beat every record
   *inherited* from another project's `other_projects` list: an inherited
   record applies only when the subject has no own decision that applies
   (WP-PDI-14 corrective cycle 1, so another project's chain can never
   overturn the subject's ruling or raise its authority);
2. the decider: `owner` > `operator` > `rule`;
3. the most specific scope: `version` > `item` > `path_rule`;
4. among path rules, the longest prefix;
5. the latest `decided_at`, then the smallest record id.

An inherited result names its source (`Effective.via_project`); the subject's
status counts inherited records and its history lists them, marked.

**Scoped authority** (WP-PDI-18, `pdi-association-v3`). A decision may carry
an `authority_scope` (areas of the closed vocabulary in `authority_scope`)
and a `scope_note`. Precedence is unchanged; the resolved `Effective` carries
the scope, and `Effective.in_context` binds it to a request (and a passage)
scope. `Effective.contextual_authority` is then the stored authority when the
record is unscoped or the request (and the passage, when it names an area)
falls inside the scope, else capped at `supporting`: a scope never widens.
`controlling`, `rank` and the served block use the contextual authority; the
served block adds `authority_scope`, `contextual_authority` and
`contextual_basis`. Since corrective cycle 1 the block's `authority` is the
contextual authority too, and `stored_authority` the decision's own. A
decision may also link the proposal it accepts (`proposal_id`); a proposal
carries structured `evidence` (passage locators with an excerpt hash, or an
equivalence measurement) and the decision it suggests (`proposed`). No quoted text is ever stored.

**Serving** (`Effective`). `unrelated` is never served for the subject project
(a policy exclusion, counted, never an error). `related`,
`external_reference` and `unresolved` are served only with their label
(`label`) and are never subject evidence: context and meeting prep keep them in
a separate reference section. `primary` and `multi_project` are the subject's
evidence; `multi_project` is served for each listed project with that project's
own authority. An association can only restrict or label within a project the
caller may already read: it never admits a document to another project (that
needs the other project's own registration, admission and grants).

**Ranking hook** (`rank`). Authority breaks score ties: controlling >
supporting > reference_only > none, and every reference class after every
subject class. WP-PDI-16 tunes ranking; this is the minimal hook.

**Proposals** (`propose`). A deterministic helper: a document whose captured
text names another of the Principal's projects (its name, an alias, its number
or its address) and none of the subject's, or whose title or path names a
different project than its text, is flagged as an `unresolved` proposal with
the signals and passage locators as its basis. Proposals never change serving.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.project_documents.authority_scope import (
    MAX_SCOPE_NOTE,
    ScopeResolution,
    contextual,
    normalized_scope,
)

__all__ = [
    "DEFAULT",
    "IMPORT_SCHEMA",
    "IMPORT_SCHEMAS",
    "IMPORT_SCHEMA_V2",
    "MAX_BASIS",
    "MAX_EVIDENCE",
    "MAX_OTHER_PROJECTS",
    "MIN_EQUIVALENCE_PASSAGES",
    "POLICY_VERSION",
    "REFERENCE_CLASSES",
    "SUBJECT_CLASSES",
    "AssociationClass",
    "AssociationError",
    "AssociationRecord",
    "Authority",
    "BasisRef",
    "DecidedBy",
    "Effective",
    "Equivalence",
    "EvidencePassage",
    "ImportedDecision",
    "OtherProject",
    "ProjectMarkers",
    "ProposalInput",
    "ProposalSignal",
    "Proposed",
    "Scope",
    "Target",
    "heads",
    "load_import",
    "path_matches",
    "path_rule_excludes",
    "path_rule_grants_control",
    "propose",
    "rank",
    "record_id_for",
    "resolve",
    "same_decision",
    "slot_key",
    "validate",
]

#: Named by every answer the policy shaped (`association_policy.version`).
#: v3 (WP-PDI-18): every served block carries the contextual authority.
POLICY_VERSION: Final = "pdi-association-v3"
#: The decisions file's schemas (`load_import`): v1 as before, and v2 (WP-PDI-18),
#: which also accepts `authority_scope`, `scope_note` and `proposal_id`.
IMPORT_SCHEMA: Final = "pdi-association-decisions-v1"
IMPORT_SCHEMA_V2: Final = "pdi-association-decisions-v2"
IMPORT_SCHEMAS: Final = (IMPORT_SCHEMA, IMPORT_SCHEMA_V2)
MAX_BASIS: Final = 16
#: WP-PDI-18: the most structured evidence entries one record carries.
MAX_EVIDENCE: Final = 16
MAX_LOCATOR: Final = 300
MAX_PAGE: Final = 100_000
MAX_OTHER_PROJECTS: Final = 8
#: WP-PDI-18 corrective cycle 1 (B-10): the fewest distinct passages either side
#: of a measured equivalence holds.
MIN_EQUIVALENCE_PASSAGES: Final = 5
MAX_IMPORT_DECISIONS: Final = 5000
MAX_TEXT: Final = 512
MAX_PREFIX: Final = 1024

_CODE: Final = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
_PROJECT: Final = re.compile(r"\Aprj_[A-Za-z0-9]{8,64}\Z")
_RECORD: Final = re.compile(r"\Aasc_[0-9a-f]{32}\Z")
_ACTOR: Final = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}\Z")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")
_EXCERPT_HASH: Final = re.compile(r"\A[0-9a-f]{16}\Z")
_PAGE: Final = re.compile(r"\Apage:([0-9]{1,6})\Z")


class AssociationError(ValueError):
    """A record or decisions file that is not the closed shape (a closed code)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AssociationClass(StrEnum):
    PRIMARY = "primary"
    MULTI_PROJECT = "multi_project"
    RELATED = "related"
    EXTERNAL_REFERENCE = "external_reference"
    UNRELATED = "unrelated"
    UNRESOLVED = "unresolved"


class Authority(StrEnum):
    CONTROLLING = "controlling"
    SUPPORTING = "supporting"
    REFERENCE_ONLY = "reference_only"
    NONE = "none"


class DecidedBy(StrEnum):
    OWNER = "owner"
    OPERATOR = "operator"
    RULE = "rule"
    PROPOSAL = "proposal"


class Scope(StrEnum):
    VERSION = "version"
    ITEM = "item"
    PATH_RULE = "path_rule"


#: Served as the subject project's own evidence.
SUBJECT_CLASSES: Final = frozenset({AssociationClass.PRIMARY, AssociationClass.MULTI_PROJECT})
#: Served only labelled, never as subject or controlling evidence.
REFERENCE_CLASSES: Final = frozenset(
    {
        AssociationClass.RELATED,
        AssociationClass.EXTERNAL_REFERENCE,
        AssociationClass.UNRESOLVED,
    }
)
_ALLOWED_AUTHORITY: Final[Mapping[AssociationClass, frozenset[Authority]]] = {
    AssociationClass.PRIMARY: frozenset(Authority),
    AssociationClass.MULTI_PROJECT: frozenset(Authority),
    AssociationClass.RELATED: frozenset(
        {Authority.SUPPORTING, Authority.REFERENCE_ONLY, Authority.NONE}
    ),
    AssociationClass.EXTERNAL_REFERENCE: frozenset(
        {Authority.SUPPORTING, Authority.REFERENCE_ONLY, Authority.NONE}
    ),
    AssociationClass.UNRESOLVED: frozenset(
        {Authority.SUPPORTING, Authority.REFERENCE_ONLY, Authority.NONE}
    ),
    AssociationClass.UNRELATED: frozenset({Authority.NONE}),
}
_DECIDER_RANK: Final = {DecidedBy.OWNER: 0, DecidedBy.OPERATOR: 1, DecidedBy.RULE: 2}
_SCOPE_RANK: Final = {Scope.VERSION: 0, Scope.ITEM: 1, Scope.PATH_RULE: 2}
_AUTHORITY_RANK: Final = {
    Authority.CONTROLLING: 0,
    Authority.SUPPORTING: 1,
    Authority.REFERENCE_ONLY: 2,
    Authority.NONE: 3,
}
_BASIS_KINDS: Final = frozenset({"passage", "publication", "path", "note", "signal"})


@dataclass(frozen=True, slots=True)
class OtherProject:
    project_id: str
    association_class: AssociationClass
    authority: Authority

    def document(self) -> dict[str, str]:
        return {
            "project_id": self.project_id,
            "association_class": self.association_class.value,
            "authority": self.authority.value,
        }


@dataclass(frozen=True, slots=True)
class BasisRef:
    """One evidence ref of a decision: a kind and a bounded value (never quoted text)."""

    kind: str
    value: str

    def document(self) -> dict[str, str]:
        return {"kind": self.kind, "value": self.value}


def page_of(locator: str) -> int | None:
    """The page number a `page:N` locator names, else `None`."""
    found = _PAGE.match(locator)
    return None if found is None else int(found.group(1))


def excerpt_hash(text: str) -> str:
    """WP-PDI-18: the short hash of a passage's text (whitespace collapsed).

    Sixteen hex digits of its SHA-256: enough to recognise the passage again,
    never enough to carry or recover its words. Evidence stores only this.
    """
    flat = " ".join(text.split())
    return hashlib.sha256(flat.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class EvidencePassage:
    """WP-PDI-18: one passage a reviewer relied on, by locator and hash only.

    `lineage` is the content version key the passage was captured from (the
    publication chain the catalog keeps), so the evidence names exactly the
    bytes that were read. Never quoted text.
    """

    drive_id: str
    item_id: str
    source_etag: str
    locator: str
    excerpt_hash: str
    reviewer_id: str
    page: int | None = None
    lineage: str | None = None

    def document(self) -> dict[str, object]:
        return {
            "kind": "passage",
            "drive_id": self.drive_id,
            "item_id": self.item_id,
            "source_etag": self.source_etag,
            "locator": self.locator,
            "page": self.page,
            "excerpt_hash": self.excerpt_hash,
            "reviewer_id": self.reviewer_id,
            "lineage": self.lineage,
        }


@dataclass(frozen=True, slots=True)
class Equivalence:
    """WP-PDI-18: a measured equivalence of this document to a decided one.

    `coverage` is the smaller of the two shares of passage hashes the
    documents hold in common (`shared / source_passages` and `shared /
    candidate_passages`), measured by `method`; `threshold` is the bound it met.
    """

    source_record_id: str
    source_drive_id: str
    source_item_id: str
    source_etag: str
    source_passages: int
    candidate_passages: int
    shared_passages: int
    coverage: float
    threshold: float
    method: str

    def document(self) -> dict[str, object]:
        return {
            "kind": "equivalence",
            "source_record_id": self.source_record_id,
            "source_drive_id": self.source_drive_id,
            "source_item_id": self.source_item_id,
            "source_etag": self.source_etag,
            "source_passages": self.source_passages,
            "candidate_passages": self.candidate_passages,
            "shared_passages": self.shared_passages,
            "coverage": self.coverage,
            "threshold": self.threshold,
            "method": self.method,
        }


type Evidence = EvidencePassage | Equivalence


@dataclass(frozen=True, slots=True)
class Proposed:
    """WP-PDI-18: the decision a proposal suggests (never applied by itself)."""

    association_class: AssociationClass
    authority: Authority
    authority_qualifier: str | None = None
    authority_scope: tuple[str, ...] = ()
    #: Corrective cycle 1 (B-3): the other projects the suggested decision names,
    #: so a decision accepting it inherits them too.
    other_projects: tuple[OtherProject, ...] = ()

    def document(self) -> dict[str, object]:
        return {
            "association_class": self.association_class.value,
            "authority": self.authority.value,
            "authority_qualifier": self.authority_qualifier,
            "authority_scope": list(self.authority_scope) or None,
            "other_projects": [other.document() for other in self.other_projects],
        }


@dataclass(frozen=True, slots=True)
class Target:
    """What a record decides about (module doc)."""

    scope: Scope
    drive_id: str
    item_id: str | None = None
    source_etag: str | None = None
    path_prefix: str | None = None

    def applies(
        self, drive_id: str, item_id: str, source_etag: str | None, path: str | None
    ) -> bool:
        if self.drive_id != drive_id:
            return False
        if self.scope is Scope.PATH_RULE:
            return path is not None and path_matches(self.path_prefix or "", path)
        if self.item_id != item_id:
            return False
        return self.scope is Scope.ITEM or self.source_etag == source_etag


@dataclass(frozen=True, slots=True)
class AssociationRecord:
    """One append-only decision (module doc). `association_class` is `None` only
    for a revocation."""

    record_id: str
    project_id: str
    target: Target
    association_class: AssociationClass | None
    authority: Authority | None
    decided_by: DecidedBy
    actor_id: str
    decided_at: datetime
    authority_qualifier: str | None = None
    other_projects: tuple[OtherProject, ...] = ()
    basis: tuple[BasisRef, ...] = ()
    supersedes: str | None = None
    #: WP-PDI-18: the subject areas the authority applies to (empty: every question),
    #: the owner's note on them, the proposal a decision accepts, the structured
    #: evidence (passage locators and hashes, equivalence measurements) and, on a
    #: proposal only, the decision it suggests.
    authority_scope: tuple[str, ...] = ()
    scope_note: str | None = None
    proposal_id: str | None = None
    evidence: tuple[Evidence, ...] = ()
    proposed: Proposed | None = None

    @property
    def revoked(self) -> bool:
        return self.association_class is None

    @property
    def slot(self) -> str:
        return slot_key(self.project_id, self.decided_by, self.target)

    def document(self) -> dict[str, object]:
        """The record as listed by the CLI and the history (ids, codes and hashes only)."""
        return {
            "record_id": self.record_id,
            "project_id": self.project_id,
            "scope": self.target.scope.value,
            "drive_id": self.target.drive_id,
            "item_id": self.target.item_id,
            "source_etag": self.target.source_etag,
            "path_prefix": self.target.path_prefix,
            "association_class": None
            if self.association_class is None
            else self.association_class.value,
            "authority": None if self.authority is None else self.authority.value,
            "authority_qualifier": self.authority_qualifier,
            "other_projects": [other.document() for other in self.other_projects],
            "basis": [ref.document() for ref in self.basis],
            "decided_by": self.decided_by.value,
            "actor_id": self.actor_id,
            "decided_at": self.decided_at.isoformat(),
            "supersedes": self.supersedes,
            "revoked": self.revoked,
            "authority_scope": list(self.authority_scope) or None,
            "scope_note": self.scope_note,
            "proposal_id": self.proposal_id,
            "evidence": [entry.document() for entry in self.evidence],
            "proposed": None if self.proposed is None else self.proposed.document(),
        }


def path_matches(prefix: str, path: str) -> bool:
    """Whether `path` is `prefix` or lies under it (whole segments, case kept)."""
    trimmed = prefix.strip("/")
    if not trimmed:
        return False
    candidate = path.strip("/")
    return candidate == trimmed or candidate.startswith(trimmed + "/")


def slot_key(project_id: str, decided_by: DecidedBy, target: Target) -> str:
    """The SHA-256 of one slot: (subject project, decider, target)."""
    material = json.dumps(
        [
            project_id,
            decided_by.value,
            target.scope.value,
            target.drive_id,
            target.item_id,
            target.source_etag,
            None if target.path_prefix is None else target.path_prefix.strip("/"),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def record_id_for(slot: str, supersedes: str | None, decided_at: datetime) -> str:
    """A deterministic opaque record id: one chain position of one slot."""
    material = f"{slot}|{supersedes or ''}|{decided_at.isoformat()}"
    return "asc_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _bounded(value: str | None, code: str, *, limit: int = MAX_TEXT) -> None:
    if value is None:
        return
    if not value or len(value) > limit or _CONTROL.search(value):
        raise AssociationError(code)


def validate(record: AssociationRecord) -> AssociationRecord:
    """`record` if it is the closed shape (module doc), else `AssociationError`."""
    if not _RECORD.match(record.record_id):
        raise AssociationError("record_id")
    if not _PROJECT.match(record.project_id):
        raise AssociationError("project_id")
    if record.supersedes is not None and not _RECORD.match(record.supersedes):
        raise AssociationError("supersedes")
    if not _ACTOR.match(record.actor_id):
        raise AssociationError("actor_id")
    target = record.target
    _bounded(target.drive_id, "drive_id")
    if target.scope is Scope.PATH_RULE:
        if target.item_id is not None or target.source_etag is not None:
            raise AssociationError("path_rule_target")
        _bounded(target.path_prefix, "path_prefix", limit=MAX_PREFIX)
        if target.path_prefix is None or not target.path_prefix.strip("/"):
            raise AssociationError("path_prefix")
        if record.decided_by is not DecidedBy.RULE:
            raise AssociationError("path_rule_is_decided_by_rule")
        if record.other_projects:
            raise AssociationError("path_rule_other_projects")
    else:
        if target.item_id is None or target.path_prefix is not None:
            raise AssociationError("item_target")
        _bounded(target.item_id, "item_id")
        if (target.scope is Scope.VERSION) != (target.source_etag is not None):
            raise AssociationError("version_target")
        _bounded(target.source_etag, "source_etag")
        if record.decided_by is DecidedBy.RULE:
            raise AssociationError("rule_is_a_path_rule")
    if record.revoked:
        if (
            record.authority is not None
            or record.authority_qualifier is not None
            or record.other_projects
        ):
            raise AssociationError("revocation_shape")
        if record.supersedes is None:
            raise AssociationError("revocation_supersedes_nothing")
        if record.decided_by is DecidedBy.PROPOSAL:
            raise AssociationError("proposal_revocation")
    else:
        klass = record.association_class
        assert klass is not None  # noqa: S101 -- `revoked` is `klass is None`
        if record.authority is None or record.authority not in _ALLOWED_AUTHORITY[klass]:
            raise AssociationError("authority_for_class")
        if record.decided_by is DecidedBy.PROPOSAL and (
            klass is not AssociationClass.UNRESOLVED or record.authority is not Authority.NONE
        ):
            raise AssociationError("proposal_is_unresolved")
    if record.authority_qualifier is not None and not _CODE.match(record.authority_qualifier):
        raise AssociationError("authority_qualifier")
    if len(record.other_projects) > MAX_OTHER_PROJECTS:
        raise AssociationError("other_projects")
    seen: set[str] = set()
    for other in record.other_projects:
        if not _PROJECT.match(other.project_id) or other.project_id == record.project_id:
            raise AssociationError("other_project_id")
        if other.project_id in seen:
            raise AssociationError("other_project_repeated")
        seen.add(other.project_id)
        if other.authority not in _ALLOWED_AUTHORITY[other.association_class]:
            raise AssociationError("other_project_authority")
    if (record.association_class is AssociationClass.MULTI_PROJECT) and not record.other_projects:
        raise AssociationError("multi_project_lists_projects")
    if len(record.basis) > MAX_BASIS:
        raise AssociationError("basis")
    for ref in record.basis:
        if ref.kind not in _BASIS_KINDS:
            raise AssociationError("basis_kind")
        _bounded(ref.value, "basis_value")
    _validate_scope(record)
    _validate_evidence(record.evidence)
    return record


def _scope_of(values: Sequence[str], code: str) -> tuple[str, ...]:
    try:
        found = normalized_scope(values)
    except ValueError:
        raise AssociationError(code) from None
    if found != tuple(values):
        # Each area once, in the vocabulary's order (one canonical form per scope).
        raise AssociationError(code)
    return found


def _validate_scope(record: AssociationRecord) -> None:
    """WP-PDI-18: scope, note, proposal link and suggested decision shapes."""
    if record.authority_scope:
        _scope_of(record.authority_scope, "authority_scope")
        if record.revoked or record.decided_by is DecidedBy.PROPOSAL:
            raise AssociationError("authority_scope_shape")
        if record.association_class is AssociationClass.UNRELATED:
            raise AssociationError("authority_scope_for_class")
    if record.scope_note is not None:
        _bounded(record.scope_note, "scope_note", limit=MAX_SCOPE_NOTE)
        if not record.authority_scope:
            raise AssociationError("scope_note_without_scope")
    if record.proposal_id is not None:
        if not _RECORD.match(record.proposal_id):
            raise AssociationError("proposal_id")
        if record.revoked or record.decided_by not in (DecidedBy.OWNER, DecidedBy.OPERATOR):
            raise AssociationError("proposal_link_shape")
    proposed = record.proposed
    if proposed is not None:
        if record.decided_by is not DecidedBy.PROPOSAL:
            raise AssociationError("proposed_shape")
        if proposed.authority not in _ALLOWED_AUTHORITY[proposed.association_class]:
            raise AssociationError("proposed_authority")
        if proposed.authority_qualifier is not None and not _CODE.match(
            proposed.authority_qualifier
        ):
            raise AssociationError("proposed_qualifier")
        if proposed.authority_scope:
            _scope_of(proposed.authority_scope, "proposed_scope")
            if proposed.association_class is AssociationClass.UNRELATED:
                raise AssociationError("proposed_scope")
        if len(proposed.other_projects) > MAX_OTHER_PROJECTS:
            raise AssociationError("proposed_other_projects")


def _validate_evidence(evidence: Sequence[Evidence]) -> None:
    if len(evidence) > MAX_EVIDENCE:
        raise AssociationError("evidence")
    for entry in evidence:
        if isinstance(entry, EvidencePassage):
            for value in (entry.drive_id, entry.item_id, entry.source_etag):
                _bounded(value, "evidence_target")
            _bounded(entry.locator, "evidence_locator", limit=MAX_LOCATOR)
            if not _EXCERPT_HASH.match(entry.excerpt_hash):
                raise AssociationError("evidence_hash")
            if not _ACTOR.match(entry.reviewer_id):
                raise AssociationError("evidence_reviewer")
            if entry.page is not None and not 1 <= entry.page <= MAX_PAGE:
                raise AssociationError("evidence_page")
            _bounded(entry.lineage, "evidence_lineage", limit=128)
        else:
            if not _RECORD.match(entry.source_record_id):
                raise AssociationError("evidence_source")
            for value in (entry.source_drive_id, entry.source_item_id, entry.source_etag):
                _bounded(value, "evidence_source")
            counts = (entry.source_passages, entry.candidate_passages, entry.shared_passages)
            if any(count < 0 for count in counts) or entry.shared_passages > min(counts[:2]):
                raise AssociationError("evidence_measurement")
            # Corrective cycle 1 (B-10): never an equivalence of a few passages
            # (a cover page, an empty OCR page), and the coverage is the smaller
            # of the two directions (shared over each side's own count).
            if min(counts[:2]) < MIN_EQUIVALENCE_PASSAGES:
                raise AssociationError("evidence_measurement")
            both = min(entry.shared_passages / counts[0], entry.shared_passages / counts[1])
            if abs(entry.coverage - round(both, 4)) > 1e-9:
                raise AssociationError("evidence_measurement")
            if not (0.0 <= entry.coverage <= 1.0 and 0.0 < entry.threshold <= 1.0):
                raise AssociationError("evidence_measurement")
            if entry.coverage < entry.threshold or not _CODE.match(entry.method):
                raise AssociationError("evidence_measurement")


def path_rule_excludes(
    association_class: AssociationClass | None, authority: Authority | None
) -> bool:
    """WP-PDI-18 corrective cycle 2 (owner decision D1): whether a path rule with
    this class and authority would hide or downgrade the documents under it (a
    class that is not subject evidence, or an authority below `supporting`).
    No new such rule is accepted (`path_rule_exclusion_refused`); one already
    stored stays readable and is reported by `status`."""
    if association_class is None:
        return False  # a revocation
    return association_class not in SUBJECT_CLASSES or authority in (
        Authority.REFERENCE_ONLY,
        Authority.NONE,
    )


def path_rule_grants_control(
    authority: Authority | None, other_projects: Sequence[OtherProject] = ()
) -> bool:
    """D1 clarification (Manager ruling, 2026-12-15): whether a path rule would
    grant `controlling`, directly or through `other_projects`. A folder-wide
    controlling grant would cover misfiled and later-added documents too;
    controlling is decided per document only. No new such rule is accepted
    (`path_rule_controlling_refused`); a stored one is reported by `status`."""
    return authority is Authority.CONTROLLING or any(
        other.authority is Authority.CONTROLLING for other in other_projects
    )


def heads(records: Iterable[AssociationRecord]) -> list[AssociationRecord]:
    """The live head of every chain: records no other record supersedes."""
    listed = list(records)
    superseded = {record.supersedes for record in listed if record.supersedes is not None}
    return [record for record in listed if record.record_id not in superseded]


# --- the effective association ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Effective:
    """What one item version is for one subject project, now (module doc)."""

    association_class: AssociationClass
    authority: Authority
    authority_qualifier: str | None = None
    decided_by: DecidedBy | None = None
    record_id: str | None = None
    scope: Scope | None = None
    via_project: str | None = None
    other_projects: tuple[OtherProject, ...] = ()
    #: WP-PDI-18: the deciding record's scope (empty: unscoped), and the request
    #: and passage scopes it is served under (`in_context`; `None`: no request
    #: text, which is `unknown`, or no passage).
    authority_scope: tuple[str, ...] = ()
    request: ScopeResolution | None = None
    passage: ScopeResolution | None = None

    @property
    def defaulted(self) -> bool:
        return self.record_id is None

    def in_context(
        self, request: ScopeResolution | None, passage: ScopeResolution | None = None
    ) -> Effective:
        """This association served for one request (and passage). An unscoped one
        is returned as it is: its contextual authority is its authority."""
        if not self.authority_scope:
            return self
        return replace(self, request=request, passage=passage)

    @property
    def contextual(self) -> tuple[Authority, dict[str, object]]:
        """The contextual authority and its basis (`authority_scope.contextual`)."""
        found, basis = contextual(
            self.authority.value, self.authority_scope, self.request, self.passage
        )
        return Authority(found), basis

    @property
    def contextual_authority(self) -> Authority:
        return self.contextual[0]

    @property
    def served(self) -> bool:
        return self.association_class is not AssociationClass.UNRELATED

    @property
    def subject_evidence(self) -> bool:
        """Served as the subject project's own evidence (never a reference)."""
        return self.association_class in SUBJECT_CLASSES

    @property
    def controlling(self) -> bool:
        """Controlling evidence for the request it is served under (WP-PDI-18:
        a scoped record is controlling only where its scope applies)."""
        return self.subject_evidence and self.contextual_authority is Authority.CONTROLLING

    @property
    def label(self) -> str | None:
        """The citation label: every non-primary class, and every primary whose
        authority is below supporting or qualified. `None`: no label."""
        if (
            self.association_class is AssociationClass.PRIMARY
            and self.authority in (Authority.CONTROLLING, Authority.SUPPORTING)
            and self.authority_qualifier is None
        ):
            return None
        parts = [self.association_class.value, self.authority.value]
        if self.authority_qualifier is not None:
            parts.append(self.authority_qualifier)
        return "_".join(parts)

    def document(self) -> dict[str, object]:
        """The `association` block every PDI result carries."""
        return {
            "association_class": self.association_class.value,
            # Corrective cycle 1: `authority` is the authority served for this
            # request (the contextual one); `stored_authority` is the decision's.
            # They differ only for a scoped record outside its scope.
            "authority": self.contextual_authority.value,
            "authority_qualifier": self.authority_qualifier,
            "evidence_role": "subject" if self.subject_evidence else "reference",
            "label": self.label,
            "defaulted": self.defaulted,
            "decided_by": None if self.decided_by is None else self.decided_by.value,
            "record_id": self.record_id,
            "scope": None if self.scope is None else self.scope.value,
            "via_project_id": self.via_project,
            "other_projects": [other.document() for other in self.other_projects],
            "policy_version": POLICY_VERSION,
            **self.contextual_fields(),
        }

    def contextual_fields(self) -> dict[str, object]:
        """WP-PDI-18's additive fields (`authority_scope.CONTEXTUAL_FIELDS`)."""
        found, basis = self.contextual
        return {
            "authority_scope": list(self.authority_scope) or None,
            "contextual_authority": found.value,
            "contextual_basis": basis,
            "stored_authority": self.authority.value,
        }


#: No applicable decision (module doc).
DEFAULT: Final = Effective(AssociationClass.PRIMARY, Authority.SUPPORTING)


def _candidate(
    record: AssociationRecord, project_id: str
) -> tuple[AssociationClass, Authority, bool] | None:
    """The class and authority `record` gives `project_id`, and whether directly."""
    if record.revoked or record.decided_by is DecidedBy.PROPOSAL:
        return None
    if record.project_id == project_id:
        assert record.association_class is not None and record.authority is not None  # noqa: S101
        return record.association_class, record.authority, True
    for other in record.other_projects:
        if other.project_id == project_id:
            return other.association_class, other.authority, False
    return None


def resolve(
    project_id: str,
    live: Iterable[AssociationRecord],
    *,
    drive_id: str,
    item_id: str,
    source_etag: str | None,
    path: str | None,
) -> Effective:
    """The effective association of one item version for `project_id` (module doc).

    `live` are chain heads (`heads`); anything else would be a defect of the
    caller, so a superseded record passed here is still honoured only if it is
    a head of the given set.
    """
    best: tuple[tuple[object, ...], Effective] | None = None
    for record in heads(live):
        found = _candidate(record, project_id)
        if found is None or not record.target.applies(drive_id, item_id, source_etag, path):
            continue
        klass, authority, direct = found
        prefix = len((record.target.path_prefix or "").strip("/"))
        key = (
            0 if direct else 1,
            _DECIDER_RANK[record.decided_by],
            _SCOPE_RANK[record.target.scope],
            -prefix,
            -record.decided_at.timestamp(),
            record.record_id,
        )
        effective = Effective(
            association_class=klass,
            authority=authority,
            authority_qualifier=record.authority_qualifier if direct else None,
            decided_by=record.decided_by,
            record_id=record.record_id,
            scope=record.target.scope,
            via_project=None if direct else record.project_id,
            other_projects=record.other_projects if direct else (),
            # A scope only narrows, so it bounds an inherited authority too.
            authority_scope=record.authority_scope,
        )
        if best is None or key < best[0]:
            best = (key, effective)
    return DEFAULT if best is None else best[1]


def rank(effective: Effective) -> int:
    """The ranking tie-break of one result (lower first; module doc).

    WP-PDI-18: by the *contextual* authority, so a scoped record out of its
    scope breaks a tie as the supporting evidence it is served as.
    """
    return _AUTHORITY_RANK[effective.contextual_authority] + (
        0 if effective.subject_evidence else 4
    )


def _canonical(record: AssociationRecord) -> tuple[object, ...]:
    """What a record decides, with `other_projects` and `basis` in a fixed order."""
    return (
        record.association_class,
        record.authority,
        record.authority_qualifier,
        tuple(
            sorted(
                (other.project_id, other.association_class.value, other.authority.value)
                for other in record.other_projects
            )
        ),
        tuple(sorted((ref.kind, ref.value) for ref in record.basis)),
        record.actor_id,
        record.authority_scope,
        record.scope_note,
        record.proposal_id,
        tuple(sorted(json.dumps(entry.document(), sort_keys=True) for entry in record.evidence)),
        record.proposed,
    )


def same_decision(a: AssociationRecord, b: AssociationRecord) -> bool:
    """Whether two records of one slot decide the same thing (import idempotency).

    The order of `other_projects` and `basis` does not matter: a reordered file
    re-imports as `unchanged`.
    """
    return _canonical(a) == _canonical(b)


# --- the decisions file ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ImportedDecision:
    """One decision of a decisions file, before it is placed in its slot's chain."""

    target: Target
    association_class: AssociationClass | None
    authority: Authority | None
    decided_by: DecidedBy
    actor_id: str
    authority_qualifier: str | None = None
    other_projects: tuple[OtherProject, ...] = ()
    basis: tuple[BasisRef, ...] = ()
    decided_at: datetime | None = None
    #: WP-PDI-18 (decisions-file v2 and the CLI): `AssociationRecord`'s fields.
    authority_scope: tuple[str, ...] = ()
    scope_note: str | None = None
    proposal_id: str | None = None
    evidence: tuple[Evidence, ...] = ()
    proposed: Proposed | None = None


_TOP_KEYS: Final = frozenset({"schema", "project_id", "decisions"})
_DECISION_KEYS: Final = frozenset(
    {
        "scope",
        "drive_id",
        "item_id",
        "source_etag",
        "path_prefix",
        "association_class",
        "authority",
        "authority_qualifier",
        "other_projects",
        "basis",
        "decided_by",
        "actor_id",
        "decided_at",
        "revoke",
    }
)
#: WP-PDI-18: what a v2 decision may state beyond v1.
_DECISION_KEYS_V2: Final = _DECISION_KEYS | {"authority_scope", "scope_note", "proposal_id"}
_OTHER_KEYS: Final = frozenset({"project_id", "association_class", "authority"})
_BASIS_KEYS: Final = frozenset({"kind", "value"})


def _strict(data: bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for key, value in items:
            if key in out:
                raise AssociationError("duplicate_key")
            out[key] = value
        return out

    def constant(_: str) -> object:
        raise AssociationError("not_json")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except AssociationError:
        raise
    except (UnicodeDecodeError, ValueError):
        raise AssociationError("not_json") from None


def _object(value: object, keys: frozenset[str], code: str) -> Mapping[str, object]:
    if not isinstance(value, dict) or not set(value) <= keys:
        raise AssociationError(code)
    return value


def _opt_text(value: object, code: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AssociationError(code)
    return value


def _enum[E: StrEnum](kind: type[E], value: object, code: str) -> E:
    if not isinstance(value, str):
        raise AssociationError(code)
    try:
        return kind(value)
    except ValueError:
        raise AssociationError(code) from None


def _other(value: object) -> OtherProject:
    entry = _object(value, _OTHER_KEYS, "other_project_keys")
    project_id = entry.get("project_id")
    if not isinstance(project_id, str):
        raise AssociationError("other_project_id")
    return OtherProject(
        project_id=project_id,
        association_class=_enum(
            AssociationClass, entry.get("association_class"), "other_project_class"
        ),
        authority=_enum(Authority, entry.get("authority"), "other_project_authority"),
    )


def _basis(value: object) -> BasisRef:
    entry = _object(value, _BASIS_KEYS, "basis_keys")
    kind, text = entry.get("kind"), entry.get("value")
    if not isinstance(kind, str) or not isinstance(text, str):
        raise AssociationError("basis_keys")
    return BasisRef(kind=kind, value=text)


def _scope_list(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise AssociationError("authority_scope")
    try:
        return normalized_scope(value)
    except ValueError:
        raise AssociationError("authority_scope") from None


def _decision(value: object, keys: frozenset[str] = _DECISION_KEYS) -> ImportedDecision:
    entry = _object(value, keys, "decision_keys")
    revoke = entry.get("revoke", False)
    if not isinstance(revoke, bool):
        raise AssociationError("revoke")
    scope = _enum(Scope, entry.get("scope"), "scope")
    drive_id = _opt_text(entry.get("drive_id"), "drive_id")
    if drive_id is None:
        raise AssociationError("drive_id")
    target = Target(
        scope=scope,
        drive_id=drive_id,
        item_id=_opt_text(entry.get("item_id"), "item_id"),
        source_etag=_opt_text(entry.get("source_etag"), "source_etag"),
        path_prefix=_opt_text(entry.get("path_prefix"), "path_prefix"),
    )
    others = entry.get("other_projects", [])
    basis = entry.get("basis", [])
    if not isinstance(others, list) or not isinstance(basis, list):
        raise AssociationError("decision_lists")
    decided_at_text = _opt_text(entry.get("decided_at"), "decided_at")
    decided_at = None
    if decided_at_text is not None:
        try:
            decided_at = datetime.fromisoformat(decided_at_text.replace("Z", "+00:00"))
        except ValueError:
            raise AssociationError("decided_at") from None
        if decided_at.tzinfo is None:
            raise AssociationError("decided_at")
    actor = _opt_text(entry.get("actor_id"), "actor_id")
    if actor is None:
        raise AssociationError("actor_id")
    if revoke and any(
        entry.get(key) not in (None, [])
        for key in (
            "association_class",
            "authority",
            "authority_qualifier",
            "other_projects",
            "authority_scope",
            "scope_note",
            "proposal_id",
        )
    ):
        raise AssociationError("revocation_shape")
    return ImportedDecision(
        target=target,
        association_class=None
        if revoke
        else _enum(AssociationClass, entry.get("association_class"), "association_class"),
        authority=None if revoke else _enum(Authority, entry.get("authority"), "authority"),
        decided_by=_enum(DecidedBy, entry.get("decided_by"), "decided_by"),
        actor_id=actor,
        authority_qualifier=_opt_text(entry.get("authority_qualifier"), "authority_qualifier"),
        other_projects=tuple(_other(other) for other in others),
        basis=tuple(_basis(ref) for ref in basis),
        decided_at=decided_at,
        authority_scope=_scope_list(entry.get("authority_scope")),
        scope_note=_opt_text(entry.get("scope_note"), "scope_note"),
        proposal_id=_opt_text(entry.get("proposal_id"), "proposal_id"),
    )


def load_import(data: bytes) -> tuple[str, tuple[ImportedDecision, ...]]:
    """`(project_id, decisions)` of a decisions file (`IMPORT_SCHEMAS`), strictly.

    Closed keys, no duplicate keys, no `NaN`; a proposal cannot be imported
    (proposals come only from `propose`). Each decision is validated again as a
    record when it is placed in its chain. A v1 file loads exactly as before
    (a scope key in it is `decision_keys`); a v2 file (WP-PDI-18) may also state
    `authority_scope` (a non-empty list of `authority_scope.SCOPE_AREAS`),
    `scope_note` and `proposal_id`.
    """
    top = _object(_strict(data), _TOP_KEYS, "top_keys")
    schema = top.get("schema")
    if schema not in IMPORT_SCHEMAS:
        raise AssociationError("schema")
    keys = _DECISION_KEYS_V2 if schema == IMPORT_SCHEMA_V2 else _DECISION_KEYS
    project_id = top.get("project_id")
    if not isinstance(project_id, str) or not _PROJECT.match(project_id):
        raise AssociationError("project_id")
    decisions = top.get("decisions")
    if not isinstance(decisions, list) or not 1 <= len(decisions) <= MAX_IMPORT_DECISIONS:
        raise AssociationError("decisions")
    loaded = tuple(_decision(entry, keys) for entry in decisions)
    if any(decision.decided_by is DecidedBy.PROPOSAL for decision in loaded):
        raise AssociationError("proposal_import")
    slots = [slot_key(project_id, d.decided_by, d.target) for d in loaded]
    if len(set(slots)) != len(slots):
        raise AssociationError("slot_repeated")
    return project_id, loaded


# --- proposals ----------------------------------------------------------------------------

_MIN_MARKER: Final = 4
_SPLIT: Final = re.compile(r"[^0-9a-z]+")


def _normal(text: str) -> str:
    return " " + " ".join(_SPLIT.split(text.casefold())).strip() + " "


@dataclass(frozen=True, slots=True)
class ProjectMarkers:
    """One project's identifying strings: name, aliases, number and address."""

    project_id: str
    markers: tuple[str, ...]

    def normalized(self) -> tuple[str, ...]:
        found = []
        for marker in self.markers:
            flat = _normal(marker).strip()
            if len(flat) >= _MIN_MARKER and flat not in found:
                found.append(flat)
        return tuple(found)


@dataclass(frozen=True, slots=True)
class ProposalInput:
    """One current document version and a bounded sample of its passages."""

    drive_id: str
    item_id: str
    source_etag: str
    name: str
    path: str
    passages: tuple[tuple[str, str], ...] = field(default=())  # (locator, text)
    #: WP-PDI-18: the content version key the passages were captured from (lineage).
    version_key: str | None = None


@dataclass(frozen=True, slots=True)
class ProposalSignal:
    """Why a document is proposed `unresolved`: closed signal codes and refs."""

    signals: tuple[str, ...]
    other_projects: tuple[str, ...]
    locators: tuple[str, ...]


def _named(text: str, markers: Mapping[str, tuple[str, ...]]) -> set[str]:
    flat = _normal(text)
    return {
        project_id
        for project_id, names in markers.items()
        if any(f" {name} " in flat for name in names)
    }


def propose(
    subject: ProjectMarkers, others: Sequence[ProjectMarkers], document: ProposalInput
) -> ProposalSignal | None:
    """An `unresolved` proposal for `document` in `subject`, or `None` (module doc).

    A marker both projects share identifies neither and is ignored.
    """
    own = set(subject.normalized())
    markers: dict[str, tuple[str, ...]] = {subject.project_id: tuple(sorted(own))}
    for other in others:
        if other.project_id == subject.project_id:
            continue
        names = tuple(sorted(set(other.normalized()) - own))
        if names:
            markers[other.project_id] = names
    shared = set()
    for project_id, names in markers.items():
        for other_id, other_names in markers.items():
            if other_id != project_id:
                shared |= set(names) & set(other_names)
    markers = {pid: tuple(n for n in names if n not in shared) for pid, names in markers.items()}
    title = _named(f"{document.name} {document.path}", markers)
    content: set[str] = set()
    locators: list[str] = []
    for locator, text in document.passages:
        named = _named(text, markers)
        if named - {subject.project_id} and locator not in locators and len(locators) < 4:
            locators.append(locator)
        content |= named
    signals: list[str] = []
    others_named: set[str] = set()
    content_others = content - {subject.project_id}
    if content_others and subject.project_id not in content:
        signals.append("content_names_other_project")
        others_named |= content_others
    if title and content and not (title & content):
        signals.append("title_path_content_disagree")
        others_named |= (title | content) - {subject.project_id}
    if not signals:
        return None
    return ProposalSignal(
        signals=tuple(signals),
        other_projects=tuple(sorted(others_named))[:MAX_OTHER_PROJECTS],
        locators=tuple(locators),
    )
