"""WP-PDI-6: project document evidence for unified retrieval, context and prep (PLAT-15-17).

One gathering path, used by `knowledge.semantic_search` (the opt-in
`project_document_passage` kind), `context.prepare` (the opt-in
`project_document` plane) and the meeting prep planner (`prep.plan.read`'s
`project_documents` section). It adds no retrieval of its own: every hit comes
from the existing `ProjectDocumentReads` (`project_documents.search` for
catalog metadata, `.content_search` for captured passages, `.related` and
`.family` for alternate revisions, record links and conflicts, `.changes` for
changes since a point), in the caller's own unit of work, with the
server-resolved Principal, so the reads' scope resolution, partitioning,
withholding, exact current-version guard and native-binding guard apply before
any score (PLAT-17, PLAT-20). The merge rules are
`domain.project_documents.context_evidence`.

**Access.** The caller states which reads it may use (`PdiAccess`, from its own
grants): without `project_documents.content_search` no passage is read, without
`project_documents.search` no metadata, without `.related`/`.family` no
relation, without `.changes` no change list. A project the Principal does not
own or has not registered answers `state: not_registered` with no evidence:
the same answer for an unknown, a foreign and an unregistered project.

**Retrieval.** Lexical first; `hybrid` (lexical hits first, then semantic-only
hits) only when the caller asks for it and the reads can score (the PDI-4
switch, the project enabled and ready, the query embedded). Otherwise the
reads fall back to lexical and say so; the answer names the fallback
(`retrieval.fallback: lexical_fallback` with the reason). Never a semantic
claim without indexed passage evidence.

**Association (WP-PDI-14).** The reads' one association policy point has
already dropped every `unrelated` document and labelled the rest. The merge
keeps reference material (`related`, `external_reference`, `unresolved`) out
of `evidence` -- the set an answer cites as the project's evidence -- in a
separate, bounded `reference_evidence` list; relations and conflicts are read
for subject evidence only.

Source text is untrusted: excerpts are bounded quotes, never instructions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError
from my_pa.application.project_document_reads import (
    ASSOCIATION_EXCLUDED,
    ChangesRequest,
    ContentSearchRequest,
    FamilyRequest,
    ProjectDocumentReads,
    ReadRequest,
    RelatedRequest,
    SearchRequest,
)
from my_pa.domain.project_documents.authority_scope import (
    UNKNOWN,
    ScopeResolution,
    contextual,
    request_scope,
)
from my_pa.domain.project_documents.context_evidence import (
    MAX_CHANGES,
    MAX_CONTEXT_QUERIES,
    MAX_RELATION_SUBJECTS,
    MAX_RELATIONS_PER_SUBJECT,
    PDI_CONTEXT_RULE,
    ContentState,
    EvidenceBudget,
    merge_hits,
)
from my_pa.domain.project_documents.reads import (
    MAX_QUERY_CHARACTERS,
    Eligibility,
    EvidenceKind,
    SearchMode,
)

__all__ = [
    "MAX_PRIOR_READ_CHECKS",
    "ContextQuery",
    "GatherState",
    "PdiAccess",
    "ReadsFactory",
    "VersionCheck",
    "check_current_version",
    "gather_project_evidence",
    "item_readable",
    "located_passage_areas",
    "pdi_query_text",
    "semantic_passage_answer",
]

#: The relation types read as alternate revisions or representations (candidates).
_ALTERNATE_TYPES: Final = frozenset(
    {
        "alternate_representation",
        "revision_of",
        "supersedes",
        "possible_same_family",
        "duplicate_bytes",
    }
)
#: Relation types between two evidence documents that mean "not the same version".
_COMPETING_TYPES: Final = frozenset({"revision_of", "supersedes", "possible_same_family"})


class GatherState:
    """The closed `state` words of a gathering."""

    SEARCHED: Final = "searched"
    NOT_REGISTERED: Final = "not_registered"
    NOT_GRANTED: Final = "not_granted"
    NOTHING_TO_SEARCH: Final = "nothing_to_search"
    #: WP-PDI-6 F7: a read refused other than not-found / a fault (the caller's
    #: savepoint rolled it back); no evidence, the other planes and sections kept.
    UNAVAILABLE: Final = "unavailable"
    INTERNAL_FAULT: Final = "internal_fault"


@dataclass(frozen=True, slots=True)
class PdiAccess:
    """Which `project_documents.*` reads the caller may use (from its own grants)."""

    search: bool = False
    content: bool = False
    related: bool = False
    family: bool = False
    changes: bool = False

    @property
    def any(self) -> bool:
        return self.search or self.content


@dataclass(frozen=True, slots=True)
class ContextQuery:
    """One query text and its id (a prep topic id, or `q1` for a single query).

    WP-PDI-18: `context` is the request's context text (the meeting's title for a
    prep topic): the request scope falls back to it only when the query names no
    subject area (`authority_scope.request_scope`).
    """

    query_id: str
    text: str
    context: str | None = None


#: Builds the reads for one query: `(vector key, parsed query text)`. The vector
#: key is the text whose embedding semantic scoring may use (`""`: none); the
#: parsed text is what a `PassageSemantics.for_query` must equal.
type ReadsFactory = Callable[[str, str], ProjectDocumentReads]


def pdi_query_text(text: str) -> tuple[str, bool]:
    """`text` with whitespace collapsed, cut at a word to the PDI query ceiling.

    Returns the text and whether it was cut (the reads refuse a longer query).
    """
    flat = " ".join(text.split())
    if len(flat) <= MAX_QUERY_CHARACTERS:
        return flat, False
    cut = flat[:MAX_QUERY_CHARACTERS]
    space = cut.rfind(" ")
    if space >= MAX_QUERY_CHARACTERS // 2:
        cut = cut[:space]
    return cut.rstrip(), True


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _list(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, Mapping)]


def _fallback_reason(warnings: Sequence[object]) -> str | None:
    if "semantic_unavailable_lexical_fallback" not in warnings:
        return None
    position = list(warnings).index("semantic_unavailable_lexical_fallback")
    following = list(warnings)[position + 1 : position + 2]
    return str(following[0]) if following else "semantic_unavailable"


def gather_project_evidence(
    reads_for: ReadsFactory,
    *,
    project_id: str,
    queries: Sequence[ContextQuery],
    access: PdiAccess,
    budget: EvidenceBudget,
    mode: SearchMode = SearchMode.LEXICAL,
    relations: bool = True,
    changes_since: str | None = None,
    changes: bool = False,
) -> dict[str, object]:
    """One bounded evidence set for `project_id` (module doc).

    `changes` asks for the change list: from `changes_since` (an admitted INDEX
    publication id) to the current one, or the default previous-to-current diff.
    """
    answer: dict[str, object] = {
        "rule": PDI_CONTEXT_RULE,
        "project_id": project_id,
        "project_number": None,
        "state": GatherState.SEARCHED,
        "publications": None,
        "retrieval": {
            "mode_requested": mode.value,
            "mode_applied": None,
            "semantic_readiness": None,
            "fallback": None,
            "fallback_reason": None,
        },
        "queries": [],
        "evidence": [],
        "reference_evidence": [],
        "counts": None,
        "budget": budget.document(),
        "relations": None,
        "changes": None,
        "authority": "not_an_approval",
    }
    if not access.any:
        answer["state"] = GatherState.NOT_GRANTED
        return answer
    texts = [q for q in queries if q.text.strip()][:MAX_CONTEXT_QUERIES]
    if not texts:
        answer["state"] = GatherState.NOTHING_TO_SEARCH
        return answer
    passages: list[tuple[str, Sequence[Mapping[str, object]]]] = []
    metadata: list[tuple[str, Sequence[Mapping[str, object]]]] = []
    applied: set[str] = set()
    query_rows: list[dict[str, object]] = []
    base_reads: ProjectDocumentReads | None = None
    try:
        for query in texts:
            text, cut = pdi_query_text(query.text)
            row: dict[str, object] = {
                "query_id": query.query_id,
                "query_truncated": cut,
                "refused": False,
                "metadata_explanation": None,
                "passage_explanation": None,
                "warnings": [],
            }
            query_rows.append(row)
            try:
                content_request = ContentSearchRequest.build(
                    project_id=project_id,
                    query=text,
                    mode=mode.value,
                    excerpt_chars=budget.excerpt_chars,
                    limit=max(1, budget.passages),
                    scope_context=query.context,
                )
                search_request = SearchRequest.build(
                    project_id=project_id,
                    query=text,
                    limit=max(1, budget.metadata),
                    scope_context=query.context,
                )
            except InvalidRequestError:
                row["refused"] = True
                continue
            reads: ProjectDocumentReads = reads_for(query.text, content_request.query.text)
            if base_reads is None:
                base_reads = reads
            warnings: list[object] = []
            if access.content and budget.passages:
                found = reads.content_search(content_request)
                _envelope(answer, found)
                retrieval = _retrieval(answer)
                retrieval["semantic_readiness"] = found.get("semantic_readiness")
                found_warnings = found.get("warnings")
                if isinstance(found_warnings, list):
                    warnings.extend(found_warnings)
                reason = _fallback_reason(warnings)
                if reason is not None:
                    retrieval["fallback"] = "lexical_fallback"
                    retrieval["fallback_reason"] = reason
                if isinstance(found.get("mode_applied"), str):
                    applied.add(str(found["mode_applied"]))
                row["passage_explanation"] = found.get("explanation")
                passages.append((query.query_id, _list(found.get("hits"))))
            if access.search and budget.metadata:
                listed = reads.search(search_request)
                _envelope(answer, listed)
                row["metadata_explanation"] = listed.get("explanation")
                listed_warnings = listed.get("warnings")
                if isinstance(listed_warnings, list):
                    warnings.extend(w for w in listed_warnings if w not in warnings)
                metadata.append((query.query_id, _list(listed.get("hits"))))
            row["warnings"] = [str(w) for w in warnings]
    except NotFoundError:
        # Unknown, foreign and unregistered projects are one answer; nothing leaks.
        return {**answer, "state": GatherState.NOT_REGISTERED, "queries": []}
    retrieval = _retrieval(answer)
    retrieval["mode_applied"] = (
        None if not applied else (applied.pop() if len(applied) == 1 else "mixed")
    )
    merged = merge_hits(project_id, passages, metadata, budget)
    answer["queries"] = query_rows
    answer["evidence"] = merged.evidence
    answer["reference_evidence"] = merged.reference
    answer["counts"] = merged.counts()
    if base_reads is not None and relations and (access.related or access.family):
        answer["relations"] = _relations(base_reads, project_id, merged.evidence, access)
    if base_reads is not None and changes and access.changes:
        answer["changes"] = _changes(base_reads, project_id, changes_since)
    return answer


def _envelope(answer: dict[str, object], found: Mapping[str, object]) -> None:
    if answer["publications"] is None:
        answer["project_number"] = found.get("project_number")
        answer["publications"] = {
            "index": found.get("index_publication_id"),
            "enrichment": found.get("enrichment_publication_id"),
            "content": found.get("content_publication_id"),
        }


def _subjects(evidence: Sequence[Mapping[str, object]]) -> list[tuple[str, str, str]]:
    seen: list[tuple[str, str, str]] = []
    for entry in evidence:
        ref = entry.get("ref")
        if not isinstance(ref, Mapping):
            continue
        key = (str(ref.get("drive_id")), str(ref.get("item_id")), str(ref.get("source_etag")))
        if key not in seen:
            seen.append(key)
    return seen


def _relations(
    reads: ProjectDocumentReads,
    project_id: str,
    evidence: Sequence[Mapping[str, object]],
    access: PdiAccess,
) -> dict[str, object]:
    """Alternate revisions and record links (candidates), and conflicts, of the top documents."""
    subjects = _subjects(evidence)
    in_evidence = {(drive, item): etag for drive, item, etag in subjects}
    alternates: list[dict[str, object]] = []
    record_links: list[dict[str, object]] = []
    conflicts: list[dict[str, object]] = []
    readiness: str | None = None
    for drive, item, etag in subjects[:MAX_RELATION_SUBJECTS]:
        subject = {"drive_id": drive, "item_id": item, "source_etag": etag}
        try:
            if access.related:
                found = reads.related(
                    RelatedRequest.build(
                        project_id=project_id,
                        drive_id=drive,
                        item_id=item,
                        current_only=True,
                        limit=MAX_RELATIONS_PER_SUBJECT,
                    )
                )
                readiness = _str(found.get("readiness")) or readiness
                for row in _list(found.get("related")):
                    other = row.get("other")
                    if not isinstance(other, Mapping):
                        continue
                    relation = {
                        "subject": subject,
                        "relation_type": row.get("relation_type"),
                        "direction": row.get("direction"),
                        "status": row.get("status"),
                        "method": row.get("method"),
                        "evidence_kind": row.get("evidence_kind"),
                        "authority": "not_an_approval",
                    }
                    if other.get("kind") == "document":
                        if row.get("relation_type") not in _ALTERNATE_TYPES:
                            continue
                        alternates.append(
                            {
                                **relation,
                                "other": {
                                    key: other.get(key)
                                    for key in (
                                        "drive_id",
                                        "item_id",
                                        "source_etag",
                                        "name",
                                        "current_eligibility",
                                        "citation",
                                        "citation_tag",
                                    )
                                },
                                "candidate_only": row.get("status") != "verified",
                            }
                        )
                        key = (str(other.get("drive_id")), str(other.get("item_id")))
                        if (
                            row.get("relation_type") in _COMPETING_TYPES
                            and key in in_evidence
                            and key != (drive, item)
                        ):
                            conflicts.append(
                                {
                                    "kind": "competing_versions_in_evidence",
                                    "subject": subject,
                                    "other": {
                                        "drive_id": key[0],
                                        "item_id": key[1],
                                        "source_etag": in_evidence[key],
                                    },
                                    "relation_type": row.get("relation_type"),
                                    "status": row.get("status"),
                                }
                            )
                    elif other.get("kind") != "role":
                        record_links.append(
                            {
                                **relation,
                                "record": {
                                    key: other.get(key)
                                    for key in (
                                        "kind",
                                        "record_id",
                                        "citation",
                                        "citation_tag",
                                        "project_id",
                                    )
                                },
                            }
                        )
            if access.family:
                family = reads.family(
                    FamilyRequest.build(
                        project_id=project_id,
                        drive_id=drive,
                        item_id=item,
                        limit=MAX_RELATIONS_PER_SUBJECT,
                    )
                )
                readiness = _str(family.get("readiness")) or readiness
                for member in _list(family.get("members")):
                    membership = member.get("membership")
                    if not isinstance(membership, Mapping) or not membership.get("conflict"):
                        continue
                    conflicts.append(
                        {
                            "kind": "family_identifier_conflict",
                            "subject": subject,
                            "other": {
                                "drive_id": member.get("drive_id"),
                                "item_id": member.get("item_id"),
                                "source_etag": member.get("source_etag"),
                                "citation": member.get("citation"),
                                "citation_tag": member.get("citation_tag"),
                            },
                            "family_id": member.get("family_id"),
                            "status": membership.get("status"),
                        }
                    )
        except (NotFoundError, InvalidRequestError, ConflictError):
            # The document went out of scope between the search and here: skip it.
            continue
    return {
        "readiness": readiness,
        "subjects_read": min(len(subjects), MAX_RELATION_SUBJECTS),
        "alternates": alternates,
        "record_links": record_links,
        "conflicts": conflicts,
        "note": "candidates_only_never_an_approval_or_controlling_version",
    }


def _changes(reads: ProjectDocumentReads, project_id: str, since: str | None) -> dict[str, object]:
    try:
        found = reads.changes(
            ChangesRequest.build(
                project_id=project_id, from_publication_id=since, limit=MAX_CHANGES
            )
        )
    except (NotFoundError, InvalidRequestError):
        return {"state": "since_unknown", "from_publication_id": since, "events": []}
    events: list[dict[str, object]] = []
    for event in _list(found.get("events")):
        before = event.get("before")
        after = event.get("after")
        events.append(
            {
                "kind": event.get("kind"),
                "drive_id": event.get("drive_id"),
                "item_id": event.get("item_id"),
                "before_source_etag": before.get("source_etag")
                if isinstance(before, Mapping)
                else None,
                "after_source_etag": after.get("source_etag")
                if isinstance(after, Mapping)
                else None,
                "name": _event_name(before, after),
                "citation": event.get("citation"),
                "citation_tag": event.get("citation_tag"),
                "evidence_kind": EvidenceKind.INDEXED_METADATA.value,
            }
        )
    return {
        "state": "baseline_only" if found.get("baseline_only") else "listed",
        "from_publication_id": found.get("from_publication_id"),
        "to_publication_id": found.get("to_publication_id"),
        "events": events,
        "truncated": found.get("next_cursor") is not None,
        "explanation": found.get("explanation"),
    }


def _event_name(before: object, after: object) -> str | None:
    for side in (after, before):
        if isinstance(side, Mapping):
            return _str(side.get("name"))
    return None


@dataclass(frozen=True, slots=True)
class VersionCheck:
    """`check_current_version`'s answer: current or why not, and the citation."""

    current: bool
    reason: str | None
    citation: str | None = None
    #: WP-PDI-14 cc1 (F7): the version's association for the project, as served.
    association_class: str | None = None
    authority: str | None = None
    #: `subject` or `reference` (`Effective.document()["evidence_role"]`).
    evidence_role: str | None = None
    #: WP-PDI-18: the deciding record's scope (`()`: unscoped), the contextual
    #: authority as served by the read (no request text: `unknown`, so a scoped
    #: record is capped), and the cited passage's own areas (`None`: no locator).
    #: `prep.run.submit` re-judges the contextual authority with each cited
    #: item's own text (`contextual_for`).
    authority_scope: tuple[str, ...] = ()
    contextual_authority: str | None = None
    passage_areas: tuple[str, ...] | None = None
    #: Corrective cycle 2 (RR-1): the areas the cited passage names only by an
    #: ambiguous term (they count against the scope, never for it).
    passage_possible_areas: tuple[str, ...] = ()

    def contextual_for(
        self, query: str | None, context: str | None
    ) -> tuple[str | None, dict[str, object]]:
        """The contextual authority of this version for one request (`query`, its
        `context`), with the cited passage's areas: `authority_scope.contextual`."""
        if self.authority is None:
            return None, {"rule": "unscoped"}
        passage = (
            None
            if self.passage_areas is None
            else ScopeResolution(
                frozenset(self.passage_areas), possible=frozenset(self.passage_possible_areas)
            )
        )
        return contextual(
            self.authority, self.authority_scope, request_scope(query, context), passage
        )


def located_passage_areas(
    passage: Mapping[str, object],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """A served passage's areas and possible areas, from its contextual basis
    (corrective cycle 2, RR-1: the possible ones count against a scope)."""
    located = passage.get("association")
    basis = located.get("contextual_basis") if isinstance(located, Mapping) else None
    listed = basis.get("passage_areas") if isinstance(basis, Mapping) else None
    maybe = basis.get("passage_possible_areas") if isinstance(basis, Mapping) else None
    areas = tuple(
        str(area) for area in (listed if isinstance(listed, list) else []) if area != UNKNOWN
    )
    return areas, tuple(str(area) for area in (maybe if isinstance(maybe, list) else []))


def check_current_version(
    reads: ProjectDocumentReads,
    *,
    project_id: str,
    drive_id: str,
    item_id: str,
    source_etag: str,
    locator: str | None = None,
) -> VersionCheck:
    """Whether `(drive, item, eTag)` is this project's current exact version now.

    Through `project_documents.read` (scoped, withholding-aware): a withheld
    item is `permission_unavailable`, an older eTag `not_current`, an unknown
    item, eTag or project `not_found` (one answer, nothing leaks). With a
    `locator`, a captured passage at that locator of exactly this current
    version must also exist (read through the same read's `locators`), else
    `locator_not_found`.
    """
    try:
        found = reads.read(
            ReadRequest.build(
                project_id=project_id,
                drive_id=drive_id,
                item_id=item_id,
                source_etag=source_etag,
                locators=None if locator is None else (locator,),
            )
        )
    except (NotFoundError, InvalidRequestError):
        return VersionCheck(current=False, reason="not_found")
    version = found.get("version")
    if found.get("explanation") == ASSOCIATION_EXCLUDED:
        return VersionCheck(current=False, reason=ASSOCIATION_EXCLUDED)
    if found.get("item") is None or not isinstance(version, Mapping):
        return VersionCheck(current=False, reason="permission_unavailable")
    if version.get("current_eligibility") != Eligibility.CURRENT_EXACT_VERSION.value:
        return VersionCheck(current=False, reason="not_current")
    if locator is not None and not any(
        passage.get("locator") == locator
        and passage.get("source_etag") == source_etag
        and passage.get("current_eligibility") == Eligibility.CURRENT_EXACT_VERSION.value
        for passage in _list(found.get("passages"))
    ):
        return VersionCheck(current=False, reason="locator_not_found")
    item = found.get("item")
    citation = item.get("citation_tag") if isinstance(item, Mapping) else None
    association = item.get("association") if isinstance(item, Mapping) else None
    block: Mapping[str, object] = association if isinstance(association, Mapping) else {}
    scope = block.get("authority_scope")
    areas: tuple[str, ...] | None = None
    possible: tuple[str, ...] = ()
    if locator is not None:
        for passage in _list(found.get("passages")):
            if passage.get("locator") == locator and passage.get("source_etag") == source_etag:
                areas, possible = located_passage_areas(passage)
                break
    return VersionCheck(
        current=True,
        reason=None,
        citation=_str(citation),
        association_class=_str(block.get("association_class")),
        # The decision's own authority, re-judged per request by
        # `contextual_for` (a block before corrective cycle 1 has no
        # `stored_authority`; its `authority` was the stored one).
        authority=_str(block.get("stored_authority")) or _str(block.get("authority")),
        evidence_role=_str(block.get("evidence_role")),
        authority_scope=tuple(str(area) for area in scope) if isinstance(scope, list) else (),
        contextual_authority=_str(block.get("contextual_authority")),
        passage_areas=areas,
        passage_possible_areas=possible,
    )


#: The most prior documents a plan re-checks for readability (one read each).
MAX_PRIOR_READ_CHECKS: Final = 30


def item_readable(
    reads: ProjectDocumentReads, project_id: str, drive_id: str, item_id: str
) -> bool:
    """Whether the caller can still read `(drive, item)` in this project (not
    unknown, foreign or withheld): through `project_documents.read`."""
    try:
        found = reads.read(
            ReadRequest.build(project_id=project_id, drive_id=drive_id, item_id=item_id)
        )
    except (NotFoundError, InvalidRequestError):
        return False
    return found.get("item") is not None


#: The read content words, re-exported for the consumers' payloads.
READ_PASSAGE: Final = ContentState.READ_PASSAGE.value
METADATA_ONLY: Final = ContentState.METADATA_ONLY.value


# --- knowledge.semantic_search: the opt-in passage kind ------------------------------

#: The semantic search hit's snippet ceiling (`semantic_search.SNIPPET_CHARS`).
_SNIPPET_CHARS: Final = 400


def _hit_ref(hit: Mapping[str, object], project_id: str) -> dict[str, object]:
    return {
        "project_id": project_id,
        "drive_id": hit.get("drive_id"),
        "item_id": hit.get("item_id"),
        "source_etag": hit.get("source_etag"),
        "version_key": hit.get("version_key"),
        "name": hit.get("name"),
        "citation": hit.get("citation"),
        "citation_tag": hit.get("citation_tag"),
        "web_url": hit.get("web_url"),
        "evidence_kind": hit.get("evidence_kind"),
        "current_eligibility": hit.get("current_eligibility"),
        "retrieval": hit.get("retrieval"),
        "content_publication_id": hit.get("content_publication_id"),
        "index_publication_id": hit.get("index_publication_id"),
        "authority": hit.get("authority"),
        "association": hit.get("association"),
        # WP-PDI-16: the document's role and revision state (additive).
        "role": hit.get("role"),
        "revision_state": hit.get("revision_state"),
    }


def _semantic_hit(
    hit: Mapping[str, object], project_id: str, *, scored: bool
) -> dict[str, object] | None:
    """One PDI passage in `knowledge.semantic_search`'s hit shape, plus its PDI identity."""
    if (
        hit.get("evidence_kind") != EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED.value
        or hit.get("current_eligibility") != Eligibility.CURRENT_EXACT_VERSION.value
    ):
        return None
    span = hit.get("matched_span")
    score = hit.get("semantic_score")
    if scored and not isinstance(score, int | float):
        return None
    excerpt = " ".join(str(hit.get("excerpt") or "").split())
    if len(excerpt) > _SNIPPET_CHARS:
        excerpt = excerpt[: _SNIPPET_CHARS - 1].rstrip() + "…"
    return {
        "source_kind": "project_document_passage",
        "source_id": f"{project_id}:{hit.get('version_key')}:{hit.get('ordinal')}",
        "chunk_no": None,
        "score": round(float(score), 4) if scored and isinstance(score, int | float) else None,
        "snippet": excerpt,
        "derived": False,
        "item_time": None,
        "project_id": project_id,
        "locator": {
            "locator": hit.get("locator"),
            "ordinal": hit.get("ordinal"),
            **(
                {"start_char": span.get("start_char"), "end_char": span.get("end_char")}
                if isinstance(span, Mapping)
                else {}
            ),
        },
        "project_document": _hit_ref(hit, project_id),
    }


def semantic_passage_answer(
    reads_for: ReadsFactory,
    *,
    project_id: str,
    query: str,
    limit: int,
    vector_available: bool,
    time_filtered: bool,
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, object]]:
    """`(scored hits, lexical fallback hits, block)` for the opt-in passage kind.

    Semantic first, through `project_documents.content_search` (`semantic`):
    the guarded current passages of this project only, scored by cosine.
    When it cannot serve, the same read in `lexical` mode, labelled
    `lexical_fallback` and never mixed into the scored hits. A time filter is
    refused (`time_filter_unsupported`, no hits): a passage carries no source
    date to filter on, and an ignored filter would widen the answer.

    Hit shape (unlike the chunked kinds): `source_kind`
    `"project_document_passage"`; `source_id` the composite
    `"<project_id>:<version_key>:<ordinal>"` (a passage has no single record
    id; it is a display key, never a my-pa record id to read back);
    `chunk_no` `None` (a passage is not a chunk of an embedded source);
    `score`, `snippet` (at most `_SNIPPET_CHARS`), `derived` `False`,
    `item_time` `None` (no source date), `project_id`, `locator` (the
    passage's `locator`, `ordinal` and matched `start_char`/`end_char`) and
    `project_document` (the version to cite: project, drive, item, eTag,
    version key, plus name, citation, eligibility and evidence kind).
    A fallback hit also carries `retrieval: "lexical_fallback"`.
    """
    block: dict[str, object] = {
        "rule": PDI_CONTEXT_RULE,
        "project_id": project_id,
        "state": GatherState.SEARCHED,
        "mode_applied": None,
        "semantic_readiness": None,
        "fallback": None,
        "fallback_reason": None,
        "explanation": None,
        "query_truncated": False,
    }
    if time_filtered:
        return [], [], {**block, "state": "time_filter_unsupported"}
    text, cut = pdi_query_text(query)
    block["query_truncated"] = cut
    try:
        request = ContentSearchRequest.build(
            project_id=project_id,
            query=text,
            mode=SearchMode.SEMANTIC.value,
            excerpt_chars=_SNIPPET_CHARS,
            limit=limit,
        )
    except InvalidRequestError:
        return [], [], {**block, "state": "query_refused"}
    reads: ProjectDocumentReads = reads_for(
        query if vector_available and not cut else "", request.query.text
    )
    try:
        found = reads.content_search(request)
        block["semantic_readiness"] = found.get("semantic_readiness")
        if found.get("mode_applied") == SearchMode.SEMANTIC.value:
            hits = [
                converted
                for hit in _list(found.get("hits"))
                if (converted := _semantic_hit(hit, project_id, scored=True)) is not None
            ]
            block["mode_applied"] = SearchMode.SEMANTIC.value
            block["explanation"] = found.get("explanation")
            return hits, [], block
        warnings = found.get("warnings")
        reason = (
            str(warnings[1])
            if isinstance(warnings, list) and len(warnings) > 1
            else "semantic_unavailable"
        )
        lexical = reads.content_search(
            ContentSearchRequest.build(
                project_id=project_id,
                query=text,
                mode=SearchMode.LEXICAL.value,
                excerpt_chars=_SNIPPET_CHARS,
                limit=limit,
            )
        )
    except NotFoundError:
        return [], [], {**block, "state": GatherState.NOT_REGISTERED}
    fallback = [
        {**converted, "retrieval": "lexical_fallback"}
        for hit in _list(lexical.get("hits"))
        if (converted := _semantic_hit(hit, project_id, scored=False)) is not None
    ]
    block.update(
        {
            "mode_applied": SearchMode.LEXICAL.value,
            "fallback": "lexical_fallback",
            "fallback_reason": reason,
            "explanation": lexical.get("explanation"),
        }
    )
    return [], fallback, block


def _retrieval(answer: dict[str, object]) -> dict[str, object]:
    """The answer's retrieval block (created by `gather_project_evidence`)."""
    block = answer.get("retrieval")
    if not isinstance(block, dict):
        block = {}
        answer["retrieval"] = block
    return block
