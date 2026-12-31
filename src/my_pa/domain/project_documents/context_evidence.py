"""WP-PDI-6: project document evidence for unified retrieval, context and prep (PLAT-15-17).

Pure rules: nothing here reads, persists, mints an identifier or reads a clock.
The application (`application.project_document_context`) runs the existing
`project_documents.*` reads (the same guarded, scoped, version-exact queries
the standalone reads answer with) and hands their hit payloads here to be
merged into one bounded evidence set.

**Two evidence kinds, never confused.** A passage hit is
`source_passage_as_captured` text of an exact current version (`content:
read_passage`, with its locator and a bounded excerpt). A metadata hit is
`indexed_metadata` (`content: metadata_only`): a name, path and version, never
an excerpt, never labelled as read content. A hit of any other kind or
eligibility (a historical version, a stale row) is dropped and counted, so a
caller can never receive it as current (PLAT-20).

**No duplicates across adapters.** One passage (drive, item, version key,
ordinal) is listed once, whichever queries found it (it keeps every query id).
A repeated identical excerpt inside one document version is listed once. A
metadata hit for a document version that already has a passage in the set is
dropped (the passage is the stronger evidence of the same version). Identical
text in two distinct files keeps both: they are distinct physical citations.

**Bounded.** At most `budget.passages` passages and `budget.metadata` metadata
entries; each excerpt at most `budget.excerpt_chars`, and all excerpts together
at most `budget.total_excerpt_chars`. The order is deterministic: round robin
over the queries by rank, so every query contributes before any contributes
twice.

**Association (WP-PDI-14).** Every hit carries its `association` block (the
reads' one policy point decided it; `unrelated` documents never reach here).
Only *subject* evidence (`primary`, `multi_project`) enters `evidence`, the set
an answer cites as the project's evidence. `related`, `external_reference` and
`unresolved` hits go to a separate, labelled `reference` list, merged by the
same rules after the subject evidence and bounded by `MAX_REFERENCE_ENTRIES`
and the excerpt room the subject evidence left; what does not fit is counted
(`reference_omitted`), never moved into `evidence`. A hit without an
`association` block is subject evidence (the default).

**Since a prior preparation.** `compare_with_prior` labels each entry `new`
(the document was not in the prior set), `changed_version` (it was, at another
eTag) or `unchanged`, and lists prior documents no longer selected.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final

from my_pa.domain.project_documents.reads import Eligibility, EvidenceKind

__all__ = [
    "CHARS_PER_TOKEN",
    "CONTEXT_EXCERPT_CHARS",
    "DEFAULT_METADATA_HITS",
    "DEFAULT_PASSAGE_HITS",
    "MAX_CHANGES",
    "MAX_CONTEXT_EXCERPT_TOTAL",
    "MAX_CONTEXT_QUERIES",
    "MAX_METADATA_HITS",
    "MAX_PASSAGE_HITS",
    "MAX_PRIOR_LISTED",
    "MAX_REFERENCE_ENTRIES",
    "MAX_RELATIONS_PER_SUBJECT",
    "MAX_RELATION_SUBJECTS",
    "PDI_CONTEXT_RULE",
    "ContentState",
    "EvidenceBudget",
    "Merged",
    "PriorComparison",
    "SincePrior",
    "compare_with_prior",
    "controlling",
    "document_key",
    "estimate_tokens",
    "is_reference",
    "merge_hits",
    "passage_key",
    "ref_of",
]

#: The rule every gathered evidence set names (`versions.pdi_context_rule`).
PDI_CONTEXT_RULE: Final = "pdi_context_v1"
#: The most query texts one gathering runs (each runs one metadata and one passage search).
MAX_CONTEXT_QUERIES: Final = 6
#: Passages: the default and the ceiling of one evidence set.
DEFAULT_PASSAGE_HITS: Final = 8
MAX_PASSAGE_HITS: Final = 20
#: Metadata-only entries: the default and the ceiling.
DEFAULT_METADATA_HITS: Final = 4
MAX_METADATA_HITS: Final = 10
#: One excerpt, and all excerpts of one set, in characters.
CONTEXT_EXCERPT_CHARS: Final = 600
MAX_CONTEXT_EXCERPT_TOTAL: Final = 6000
#: Documents whose relations (alternate revisions, record links, conflicts) are read.
MAX_RELATION_SUBJECTS: Final = 3
MAX_RELATIONS_PER_SUBJECT: Final = 10
#: Change events listed, and prior documents listed as no longer selected.
MAX_CHANGES: Final = 10
MAX_PRIOR_LISTED: Final = 20
#: The token estimate's divisor (no tokenizer is composed: characters / 4, rounded up).
CHARS_PER_TOKEN: Final = 4
#: WP-PDI-14: reference (related, external, unresolved) entries listed apart.
MAX_REFERENCE_ENTRIES: Final = 4


class ContentState(StrEnum):
    """Whether an entry carries read source content or only catalog metadata."""

    READ_PASSAGE = "read_passage"
    METADATA_ONLY = "metadata_only"


class SincePrior(StrEnum):
    """An entry compared with the prior preparation's evidence set."""

    NEW = "new"
    CHANGED_VERSION = "changed_version"
    UNCHANGED = "unchanged"


@dataclass(frozen=True, slots=True)
class EvidenceBudget:
    """The bounds of one evidence set (module doc)."""

    passages: int = DEFAULT_PASSAGE_HITS
    metadata: int = DEFAULT_METADATA_HITS
    excerpt_chars: int = CONTEXT_EXCERPT_CHARS
    total_excerpt_chars: int = MAX_CONTEXT_EXCERPT_TOTAL

    def __post_init__(self) -> None:
        if not 0 <= self.passages <= MAX_PASSAGE_HITS:
            raise ValueError("passages is out of bounds")
        if not 0 <= self.metadata <= MAX_METADATA_HITS:
            raise ValueError("metadata is out of bounds")
        if not 80 <= self.excerpt_chars <= CONTEXT_EXCERPT_CHARS:
            raise ValueError("excerpt_chars is out of bounds")
        if not self.excerpt_chars <= self.total_excerpt_chars <= MAX_CONTEXT_EXCERPT_TOTAL:
            raise ValueError("total_excerpt_chars is out of bounds")

    def document(self) -> dict[str, int]:
        return {
            "passages": self.passages,
            "metadata": self.metadata,
            "excerpt_chars": self.excerpt_chars,
            "total_excerpt_chars": self.total_excerpt_chars,
        }


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def passage_key(hit: Mapping[str, object]) -> tuple[str, str, str, int]:
    """One passage's identity: (drive, item, version key, ordinal)."""
    ordinal = hit.get("ordinal")
    return (
        str(hit.get("drive_id")),
        str(hit.get("item_id")),
        str(hit.get("version_key")),
        ordinal if isinstance(ordinal, int) else -1,
    )


def document_key(hit: Mapping[str, object]) -> tuple[str, str, str]:
    """One document version's identity: (drive, item, source eTag)."""
    return (str(hit.get("drive_id")), str(hit.get("item_id")), str(hit.get("source_etag")))


def ref_of(project_id: str, hit: Mapping[str, object], *, passage: bool) -> dict[str, object]:
    """The versioned evidence ref of a hit: ids and locator only, never text."""
    return {
        "project_id": project_id,
        "drive_id": _text(hit.get("drive_id")),
        "item_id": _text(hit.get("item_id")),
        "source_etag": _text(hit.get("source_etag")),
        "version_key": _text(hit.get("version_key")) if passage else None,
        "locator": _text(hit.get("locator")) if passage else None,
        "ordinal": hit.get("ordinal") if passage and isinstance(hit.get("ordinal"), int) else None,
    }


def estimate_tokens(characters: int) -> int:
    """The token estimate of `characters` characters (`CHARS_PER_TOKEN` per token)."""
    return math.ceil(max(0, characters) / CHARS_PER_TOKEN)


def _cut(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip() + "…", True


@dataclass(slots=True)
class Merged:
    """One merged evidence set and what the merge dropped (counts only)."""

    evidence: list[dict[str, object]] = field(default_factory=list)
    reference: list[dict[str, object]] = field(default_factory=list)
    reference_omitted: int = 0
    budget_dropped: int = 0
    duplicates_dropped: int = 0
    metadata_covered_by_passage: int = 0
    not_current_dropped: int = 0
    truncated: bool = False
    excerpt_chars: int = 0

    def counts(self) -> dict[str, object]:
        return {
            "passages": sum(
                1 for e in self.evidence if e["content"] == ContentState.READ_PASSAGE.value
            ),
            "metadata_only": sum(
                1 for e in self.evidence if e["content"] == ContentState.METADATA_ONLY.value
            ),
            "duplicates_dropped": self.duplicates_dropped,
            "metadata_covered_by_passage": self.metadata_covered_by_passage,
            "not_current_dropped": self.not_current_dropped,
            "excerpt_chars": self.excerpt_chars,
            "estimated_tokens": estimate_tokens(self.excerpt_chars),
            "truncated": self.truncated,
            "reference": len(self.reference),
            "reference_omitted": self.reference_omitted,
        }


def _round_robin(
    lists: Sequence[tuple[str, Sequence[Mapping[str, object]]]],
) -> Iterable[tuple[str, Mapping[str, object]]]:
    depth = max((len(hits) for _, hits in lists), default=0)
    for rank in range(depth):
        for query_id, hits in lists:
            if rank < len(hits):
                yield query_id, hits[rank]


def _is_current_passage(hit: Mapping[str, object]) -> bool:
    return (
        hit.get("evidence_kind") == EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED.value
        and hit.get("current_eligibility") == Eligibility.CURRENT_EXACT_VERSION.value
    )


def _is_current_metadata(hit: Mapping[str, object]) -> bool:
    return (
        hit.get("evidence_kind") == EvidenceKind.INDEXED_METADATA.value
        and hit.get("current_eligibility") == Eligibility.CURRENT_EXACT_VERSION.value
    )


def _association(hit: Mapping[str, object]) -> Mapping[str, object] | None:
    found = hit.get("association")
    return found if isinstance(found, Mapping) else None


def controlling(hit: Mapping[str, object]) -> bool:
    """WP-PDI-18: whether a hit may be cited as controlling evidence: subject
    evidence whose *contextual* authority (for this request) is controlling. A
    block without the contextual field (an older payload) is never controlling."""
    association = _association(hit)
    return (
        association is not None
        and association.get("evidence_role") == "subject"
        and association.get("contextual_authority") == "controlling"
    )


def _common(project_id: str, hit: Mapping[str, object], *, passage: bool) -> dict[str, object]:
    return {
        "ref": ref_of(project_id, hit, passage=passage),
        "name": _text(hit.get("name")),
        "library": _text(hit.get("library")),
        "web_url": _text(hit.get("web_url")),
        "citation": _text(hit.get("citation")),
        "citation_tag": _text(hit.get("citation_tag")),
        "current_eligibility": Eligibility.CURRENT_EXACT_VERSION.value,
        "authority": _text(hit.get("authority")),
        "association": _association(hit),
        "controlling": controlling(hit),
        "publications": {
            "index": _text(hit.get("index_publication_id")),
            "enrichment": _text(hit.get("enrichment_publication_id")),
            "content": _text(hit.get("content_publication_id")),
        },
    }


def merge_hits(
    project_id: str,
    passages: Sequence[tuple[str, Sequence[Mapping[str, object]]]],
    metadata: Sequence[tuple[str, Sequence[Mapping[str, object]]]],
    budget: EvidenceBudget,
) -> Merged:
    """Merge per-query passage and metadata hits into one bounded set (module doc).

    `passages` and `metadata` are `(query_id, hits in rank order)` per query,
    the hit payloads of `project_documents.content_search` and
    `project_documents.search`.
    """
    merged = Merged()
    _merge(
        merged,
        merged.evidence,
        project_id,
        _split(passages, reference=False),
        _split(metadata, reference=False),
        budget,
    )
    # Reference material: the same rules, after the subject evidence, in the
    # excerpt room it left; never in `evidence`.
    room = Merged(excerpt_chars=merged.excerpt_chars)
    _merge(
        room,
        room.reference,
        project_id,
        _split(passages, reference=True),
        _split(metadata, reference=True),
        replace(budget, passages=MAX_REFERENCE_ENTRIES, metadata=MAX_REFERENCE_ENTRIES),
    )
    merged.reference = room.reference[:MAX_REFERENCE_ENTRIES]
    merged.reference_omitted = room.budget_dropped + len(room.reference) - len(merged.reference)
    merged.duplicates_dropped += room.duplicates_dropped
    merged.not_current_dropped += room.not_current_dropped
    merged.excerpt_chars += sum(len(str(entry.get("excerpt") or "")) for entry in merged.reference)
    return merged


def is_reference(hit: Mapping[str, object]) -> bool:
    """Whether a hit is reference material (labelled, never subject evidence)."""
    association = hit.get("association")
    return isinstance(association, Mapping) and association.get("evidence_role") == "reference"


def _split(
    lists: Sequence[tuple[str, Sequence[Mapping[str, object]]]], *, reference: bool
) -> list[tuple[str, Sequence[Mapping[str, object]]]]:
    return [
        (query_id, [hit for hit in hits if is_reference(hit) == reference])
        for query_id, hits in lists
    ]


def _merge(
    merged: Merged,
    target: list[dict[str, object]],
    project_id: str,
    passages: Sequence[tuple[str, Sequence[Mapping[str, object]]]],
    metadata: Sequence[tuple[str, Sequence[Mapping[str, object]]]],
    budget: EvidenceBudget,
) -> None:
    by_passage: dict[tuple[str, str, str, int], dict[str, object]] = {}
    texts: set[tuple[str, str, str, str]] = set()
    documents_with_passage: set[tuple[str, str, str]] = set()
    for query_id, hit in _round_robin(passages):
        if not _is_current_passage(hit):
            merged.not_current_dropped += 1
            continue
        key = passage_key(hit)
        held = by_passage.get(key)
        if held is not None:
            _add_query(held, query_id, hit)
            merged.duplicates_dropped += 1
            continue
        excerpt = str(hit.get("excerpt") or "")
        text_key = (*document_key(hit), " ".join(excerpt.split()).casefold())
        if text_key in texts:
            merged.duplicates_dropped += 1
            continue
        if len(by_passage) >= budget.passages:
            merged.truncated = True
            merged.budget_dropped += 1
            continue
        room = budget.total_excerpt_chars - merged.excerpt_chars
        if room < 80:
            merged.truncated = True
            merged.budget_dropped += 1
            continue
        shown, cut = _cut(excerpt, min(budget.excerpt_chars, room))
        entry = {
            **_common(project_id, hit, passage=True),
            "evidence_kind": EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED.value,
            "content": ContentState.READ_PASSAGE.value,
            "excerpt": shown,
            "excerpt_truncated": cut or bool(hit.get("excerpt_truncated")),
            "retrieval": _text(hit.get("retrieval")) or "lexical",
            "query_ids": [query_id],
        }
        _add_query(entry, query_id, hit)
        by_passage[key] = entry
        texts.add(text_key)
        documents_with_passage.add(document_key(hit))
        merged.excerpt_chars += len(shown)
        target.append(entry)
    shown_documents: set[tuple[str, str, str]] = set()
    metadata_count = 0
    for query_id, hit in _round_robin(metadata):
        if not _is_current_metadata(hit):
            merged.not_current_dropped += 1
            continue
        document = document_key(hit)
        if document in documents_with_passage:
            merged.metadata_covered_by_passage += 1
            continue
        if document in shown_documents:
            for entry in target:
                if entry["content"] == ContentState.METADATA_ONLY.value and (
                    _entry_document(entry) == document
                ):
                    _add_query(entry, query_id, hit)
            merged.duplicates_dropped += 1
            continue
        if metadata_count >= budget.metadata:
            merged.truncated = True
            merged.budget_dropped += 1
            continue
        shown_documents.add(document)
        metadata_count += 1
        entry = {
            **_common(project_id, hit, passage=False),
            "evidence_kind": EvidenceKind.INDEXED_METADATA.value,
            "content": ContentState.METADATA_ONLY.value,
            "excerpt": None,
            "path": _text(hit.get("path")),
            "observed_modified_utc": _text(hit.get("observed_modified_utc")),
            "coverage": hit.get("coverage"),
            "retrieval": "lexical",
            "query_ids": [query_id],
        }
        _add_query(entry, query_id, hit)
        target.append(entry)


#: The authorities from strongest to weakest; a missing one is weaker than all.
_STRENGTH: Final = ("controlling", "supporting", "reference_only", "none")


def _strength(authority: object) -> int:
    return _STRENGTH.index(authority) if authority in _STRENGTH else len(_STRENGTH)


def _add_query(entry: dict[str, object], query_id: str, hit: Mapping[str, object]) -> None:
    """Attribute `entry` to one more query, with that query's contextual authority.

    WP-PDI-18 corrective cycle 1 (B-1): each query judged the same evidence under
    its own request scope. The entry keeps every query's judgment
    (`contextual_by_query`) and is, as a whole, as weak as its weakest one: its
    `controlling` holds only when every query it is attributed to found it
    controlling, and its association block carries the weakest contextual
    authority and that query's basis. The fold does not depend on query order.
    """
    ids = entry.get("query_ids")
    if isinstance(ids, list) and query_id not in ids:
        ids.append(query_id)
    association = _association(hit) or {}
    judged = entry.setdefault("contextual_by_query", {})
    assert isinstance(judged, dict)  # noqa: S101 - set just above or by this function
    if query_id in judged:
        return
    judged[query_id] = {
        "contextual_authority": association.get("contextual_authority"),
        "contextual_basis": association.get("contextual_basis"),
        "controlling": controlling(hit),
    }
    entry["contextual_by_query"] = dict(sorted(judged.items()))
    weakest_id = max(sorted(judged), key=lambda one: _strength(judged[one]["contextual_authority"]))
    weakest = judged[weakest_id]
    entry["controlling"] = all(bool(one["controlling"]) for one in judged.values())
    block = entry.get("association")
    if isinstance(block, Mapping) and "contextual_authority" in block:
        entry["association"] = {
            **block,
            "authority": weakest["contextual_authority"],
            "contextual_authority": weakest["contextual_authority"],
            "contextual_basis": weakest["contextual_basis"],
        }


def _entry_document(entry: Mapping[str, object]) -> tuple[str, str, str]:
    ref = entry.get("ref")
    if not isinstance(ref, Mapping):
        return ("", "", "")
    return (str(ref.get("drive_id")), str(ref.get("item_id")), str(ref.get("source_etag")))


@dataclass(frozen=True, slots=True)
class PriorComparison:
    """`compare_with_prior`'s answer."""

    labels: tuple[str, ...]
    no_longer_selected: tuple[dict[str, object], ...]
    no_longer_selected_total: int


def compare_with_prior(
    current: Sequence[Mapping[str, object]], prior: Sequence[Mapping[str, object]] | None
) -> PriorComparison:
    """Label each current entry against the prior set (module doc).

    `prior` `None` (no prior preparation) labels every entry `new`. Prior
    documents not in the current set are listed (at most `MAX_PRIOR_LISTED`,
    by first appearance), each with its prior eTag: a prior entry is evidence
    of what was cited then, never of what is current now.
    """
    prior_etags: dict[tuple[str, str], str] = {}
    for entry in prior or ():
        drive, item, etag = _entry_document(entry)
        prior_etags.setdefault((drive, item), etag)
    labels: list[str] = []
    current_documents: set[tuple[str, str]] = set()
    for entry in current:
        drive, item, etag = _entry_document(entry)
        current_documents.add((drive, item))
        held = prior_etags.get((drive, item))
        if held is None:
            labels.append(SincePrior.NEW.value)
        elif held != etag:
            labels.append(SincePrior.CHANGED_VERSION.value)
        else:
            labels.append(SincePrior.UNCHANGED.value)
    gone: list[dict[str, object]] = [
        {"drive_id": drive, "item_id": item, "prior_source_etag": etag}
        for (drive, item), etag in prior_etags.items()
        if (drive, item) not in current_documents
    ]
    return PriorComparison(
        labels=tuple(labels),
        no_longer_selected=tuple(gone[:MAX_PRIOR_LISTED]),
        no_longer_selected_total=len(gone),
    )
