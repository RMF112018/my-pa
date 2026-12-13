"""WP-PDI-4: the pure rules of passage semantic indexing and hybrid search (PDI-PLAT-09, 13).

Standard library only. Nothing here touches a database, a clock or a model.

**Source identity.** One indexed source is one admitted captured passage: its id
is `<project_id>:<version_key>:<ordinal>` (`passage_source_id`), so it is bound
to the exact admitted object (a `v_` version key derives from the source eTag,
bytes, extraction profile and payload) and to the project; identical text in
two drives, items or projects stays two sources with two rows. Its source
version is `PASSAGE_INDEX_VERSION` (`domain.search.semantic_sources`); the
embed model is each row's `model`.

**Readiness** (`semantic_readiness`) is reported apart from admitted content
coverage and lexical readiness:

* `disabled`: the semantic index switch is off in this composition (or no
  local model is composed);
* `not_enabled`: the switch is on but an operator has not enabled the project;
* `empty`: enabled, and the project has no current eligible passage;
* `ready`: every current eligible passage is indexed under the configured
  model and index version;
* `deferred`: not every passage is indexed and the last pass found the model
  unreachable (lexical search keeps working; the index already built is kept);
* `partial`: some, not all, are indexed;
* `not_ready`: none is indexed yet.

**Hybrid ranking** (`hybrid_order`). Structured filters (project, drive,
item, exact current version, authorization) are SQL predicates applied before
anything is scored, so no score can bring in another version or item.
Then two tiers:

* tier A: every passage the lexical query matches (every required subject
  group, `domain.project_documents.reads.parse_query`) ranked by reciprocal
  rank fusion of its lexical rank and, when it has an indexed vector, its
  semantic rank: `1/(RRF_K + lexical) + 1/(RRF_K + semantic)`;
* tier B, below every tier-A hit: passages only the semantic scoring found,
  ranked by cosine. A query that names an identifier (a required group with a
  digit: `E-101`, `RFI-012`, `2026`) admits a tier-B passage only if the
  passage contains that identifier (the SQL candidate filter), so concept
  ranking never replaces an exact identifier constraint; under `match = all`
  a tier-B passage must contain every required group. Pure semantic mode
  applies the same constraint.

Fusion covers the first `LEXICAL_POOL` lexical matches. When the query matches
more, tier A continues past the fused pool in lexical order (`lexical_tail`,
scores in the band from `LEXICAL_TAIL_TIER`, paged through the lexical search
with its own cursor position), and tier B begins only after the last lexical
match; so no lexical match is ever displaced by a semantic-only passage.

Scores are integers (`HYBRID_TIER`, `semantic_score`) so the cursor's total order
`(score desc, drive, item, version key, ordinal)` is exact.
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.project_documents.reads import ParsedQuery, PassageHit

__all__ = [
    "HYBRID_TIER",
    "LEXICAL_POOL",
    "LEXICAL_TAIL_TIER",
    "MAX_SEMANTIC_CANDIDATE_CHUNKS",
    "RRF_K",
    "SEMANTIC_POOL",
    "Ranked",
    "Retrieval",
    "SemanticCoverage",
    "SemanticPassage",
    "SemanticReadiness",
    "SemanticState",
    "hybrid_order",
    "identifier_query",
    "lexical_tail",
    "passage_source_id",
    "semantic_order",
    "semantic_readiness",
    "semantic_score",
]

#: Reciprocal rank fusion constant (the usual 60).
RRF_K: Final = 60
#: The most lexical hits one hybrid answer fuses.
LEXICAL_POOL: Final = 200
#: The most semantic hits (best chunk per passage) one answer keeps.
SEMANTIC_POOL: Final = 200
#: The most stored chunks one semantic or hybrid query decodes and scores; the
#: candidates are those matching a query group first, then the rest in index order.
MAX_SEMANTIC_CANDIDATE_CHUNKS: Final = 4000
#: Every fused tier-A hybrid score is at least this; everything else below.
HYBRID_TIER: Final = 1_000_000_000_000_000
#: A tier-A match past the fused pool scores this plus its lexical score (always
#: below `HYBRID_TIER`); every tier-B score is below this.
LEXICAL_TAIL_TIER: Final = 1_000_000_000_000
_SEMANTIC_SCALE: Final = 999_999_999
_RRF_SCALE: Final = 1_000_000_000


class SemanticReadiness(StrEnum):
    DISABLED = "disabled"
    NOT_ENABLED = "not_enabled"
    EMPTY = "empty"
    NOT_READY = "not_ready"
    DEFERRED = "deferred"
    PARTIAL = "partial"
    READY = "ready"


#: The pass outcome that makes an incomplete index `deferred`.
MODEL_UNAVAILABLE: Final = "model_unavailable"


@dataclass(frozen=True, slots=True)
class SemanticCoverage:
    """Current eligible passages of one project and how many are indexed (live)."""

    eligible: int
    indexed: int


@dataclass(frozen=True, slots=True)
class SemanticPassage:
    """One scored current passage: its best chunk's cosine and that chunk's span.

    `start_char`/`end_char` are offsets into the stored passage text; the passage's
    own locator is `hit.locator` (a chunk never has a locator of its own).
    """

    hit: PassageHit
    cosine: float
    chunk_no: int
    start_char: int
    end_char: int


@dataclass(frozen=True, slots=True)
class SemanticState:
    """One project's stored semantic index state (enablement and last pass)."""

    project_id: str
    enabled: bool
    enabled_at: datetime
    passes: int
    failures: int
    last_pass_at: datetime | None
    last_outcome: str | None
    last_success_at: datetime | None
    model: str | None
    runtime_version: str | None
    index_version: str | None
    eligible_passages: int | None
    indexed_passages: int | None


class Retrieval(StrEnum):
    """How one returned passage was found."""

    LEXICAL = "lexical"
    SEMANTIC = "semantic"
    HYBRID = "hybrid"


def passage_source_id(project_id: str, version_key: str, ordinal: int) -> str:
    """The index source id of one admitted passage (module docstring)."""
    return f"{project_id}:{version_key}:{ordinal}"


def semantic_readiness(
    *,
    switch_on: bool,
    project_enabled: bool,
    eligible: int,
    indexed: int,
    last_outcome: str | None,
) -> SemanticReadiness:
    """The project's semantic readiness (module docstring)."""
    if not switch_on:
        return SemanticReadiness.DISABLED
    if not project_enabled:
        return SemanticReadiness.NOT_ENABLED
    if eligible <= 0:
        return SemanticReadiness.EMPTY
    if indexed >= eligible:
        return SemanticReadiness.READY
    if last_outcome == MODEL_UNAVAILABLE:
        return SemanticReadiness.DEFERRED
    if indexed > 0:
        return SemanticReadiness.PARTIAL
    return SemanticReadiness.NOT_READY


def semantic_score(cosine: float) -> int:
    """A cosine in [-1, 1] as an integer in [0, LEXICAL_TAIL_TIER)."""
    bounded = max(-1.0, min(1.0, cosine))
    return round((bounded + 1.0) / 2.0 * _SEMANTIC_SCALE)


@dataclass(frozen=True, slots=True)
class Ranked[K: Hashable]:
    key: K
    score: int
    retrieval: Retrieval
    lexical_rank: int | None
    semantic_rank: int | None
    cosine: float | None


def _semantic_ranks[K: Hashable](
    semantic: Mapping[K, float], order: Mapping[K, tuple[object, ...]]
) -> dict[K, int]:
    ranked = sorted(semantic, key=lambda key: (-semantic[key], order[key]))
    return {key: number for number, key in enumerate(ranked, start=1)}


def semantic_order[K: Hashable](
    semantic: Mapping[K, float], order: Mapping[K, tuple[object, ...]]
) -> list[Ranked[K]]:
    """Semantic mode: by cosine, best first; ties by the key's total order."""
    ranks = _semantic_ranks(semantic, order)
    return sorted(
        (
            Ranked(
                key=key,
                score=semantic_score(cosine),
                retrieval=Retrieval.SEMANTIC,
                lexical_rank=None,
                semantic_rank=ranks[key],
                cosine=cosine,
            )
            for key, cosine in semantic.items()
        ),
        key=lambda found: (-found.score, order[found.key]),
    )


def hybrid_order[K: Hashable](
    lexical: Sequence[K],
    semantic: Mapping[K, float],
    order: Mapping[K, tuple[object, ...]],
) -> list[Ranked[K]]:
    """Hybrid mode (module docstring): tier A fused, tier B semantic-only below it.

    `lexical` is the lexical hits in lexical rank order; `semantic` each scored
    passage's best cosine (already filtered by the identifier constraint);
    `order` every key's total-order tiebreak `(drive, item, version key,
    ordinal)`.
    """
    ranks = _semantic_ranks(semantic, order)
    found: list[Ranked[K]] = []
    seen: set[K] = set()
    for number, key in enumerate(lexical, start=1):
        if key in seen:
            continue
        seen.add(key)
        rank = ranks.get(key)
        fused = 1.0 / (RRF_K + number) + (0.0 if rank is None else 1.0 / (RRF_K + rank))
        found.append(
            Ranked(
                key=key,
                score=HYBRID_TIER + round(fused * _RRF_SCALE),
                retrieval=Retrieval.LEXICAL if rank is None else Retrieval.HYBRID,
                lexical_rank=number,
                semantic_rank=rank,
                cosine=semantic.get(key),
            )
        )
    for key, cosine in semantic.items():
        if key in seen:
            continue
        found.append(
            Ranked(
                key=key,
                score=semantic_score(cosine),
                retrieval=Retrieval.SEMANTIC,
                lexical_rank=None,
                semantic_rank=ranks[key],
                cosine=cosine,
            )
        )
    return sorted(found, key=lambda hit: (-hit.score, order[hit.key]))


def lexical_tail[K: Hashable](hits: Sequence[tuple[K, int]]) -> list[Ranked[K]]:
    """Tier A past the fused pool: lexical matches in lexical order (module docstring).

    `hits` are `(key, lexical score)` in the lexical search's own order (score
    desc, key asc), so `LEXICAL_TAIL_TIER + score` keeps that order exactly. The
    absolute lexical rank is not counted past the pool (`lexical_rank` None).
    """
    return [
        Ranked(
            key=key,
            score=LEXICAL_TAIL_TIER + min(max(score, 0), HYBRID_TIER - LEXICAL_TAIL_TIER - 1),
            retrieval=Retrieval.LEXICAL,
            lexical_rank=None,
            semantic_rank=None,
            cosine=None,
        )
        for key, score in hits
    ]


def identifier_query(query: ParsedQuery) -> ParsedQuery | None:
    """The query's identifier constraint: its required groups holding a digit, or `None`.

    `E-101`, `RFI-012`, `03 30 00` or `2026` name one exact thing; a passage that
    only the semantic scoring found must contain them (module docstring).
    """
    identifiers = tuple(
        group
        for group in query.required
        if any(character.isdigit() for token in group.tokens for character in token)
    )
    if not identifiers:
        return None
    return ParsedQuery(text=query.text, required=identifiers, ranking_only=(), exact=query.exact)
