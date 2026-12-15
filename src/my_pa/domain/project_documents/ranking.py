"""WP-PDI-16: the passage ranking of `project_documents.content_search` (ranking v4).

Standard library only. General features only: no project, file, folder or
query of any corpus appears here (`tests/architecture/test_pdi_ranking_is_general.py`).

**Where it applies.** To the *ranking pool*: in lexical and hybrid mode the
first `LEXICAL_POOL` *visible* lexical matches (every required group matched,
so every pool member is relevant by the query's AND), in hybrid mode fused
with their semantic ranks; in semantic mode the scored semantic candidates
(re-ranked and diversified like the others); and, below every tier-A hit,
hybrid's semantic-only tier B. The pools are screened by the association
policy before any rank is taken (cc1 F2), so a hidden document changes no
served rank, normalisation or fusion. A lexical match past the pool
keeps the lexical order (`semantic.lexical_tail`). Historical versions keep the
lexical order with the authority tie-break inside one page.

**Relevance** (`relevance`), per passage:

    base   = lexical_weight / (rrf_k + lexical_rank)
           + semantic_weight / (rrf_k + semantic_rank)        (each when present)
    factor = 1 + coverage_weight  * coverage                  (query groups in the passage)
               + proximity_weight * proximity                 (how close they are)
               + name_weight      * name_coverage             (query groups in name / path)
               + role_weight      * role_match                (a requested role, x confidence)
               + section_weight   * section                   (passage opens on the role's cue)
               + page_weight      * page                      (1 / page number)
    relevance = base * factor * (superseded_factor if superseded else 1)

Lexical ranks are competition ranks of the stored lexical score (equal scores,
equal rank), semantic ranks by cosine. Every feature is in [0, 1], so features
reorder relevant passages but the pool itself is fixed by the query.

**Best passage per document** (`diversify`). Each document version's passages
are ordered by their quality as evidence (`evidence`: coverage, proximity and
role section, with the same weights; then relevance, which also holds the page
prior and the semantic rank; then key). The
best is round 0, the next round 1, the rest round 2. Rounds order the pool
(`ROUNDS`), so the first page holds each relevant document's best evidence
passage (a precise locator) before any document's second passage. A round-0
passage carries its document's *strongest* relevance (the maximum over the
document's pool passages), so documents are ordered by their strongest match
while each shows its best evidence; later rounds carry their own relevance.

**Total order and tie-breaks.** Within a band and round, by quantized relevance
(`relevance_resolution`, in millionths: two relevances within that step are
a tie), then authority and class (`association.rank`: controlling <
supporting < reference_only < none, subject classes before reference
classes), then the passage key (drive, item, version key, ordinal). Authority
and class only break ties of the quantized relevance: they never lift a
passage over one more relevant than a quantization step. All of it is encoded in
one integer score per passage (`encode`), so a cursor's `(score, key)` keyset
continues across pages with the same total order (WP-PDI-14's deferred
page-only tie-break is now cross-page within the pool).

Parameters are `RankingConfig` (defaults documented there); every change to a
default or a rule bumps `domain.project_documents.reads.RANKING_VERSION`.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Hashable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from my_pa.domain.project_documents.document_roles import (
    QUERY_CUES,
    Role,
    RoleInference,
    tokens_of,
)
from my_pa.domain.project_documents.lexicon import FUNCTION_WORDS

__all__ = [
    "RANKING_RULES",
    "ROUNDS",
    "Candidate",
    "Placed",
    "RankingConfig",
    "Signals",
    "competition_ranks",
    "content_groups",
    "encode",
    "evidence",
    "name_coverage",
    "page_preference",
    "passage_signals",
    "place",
    "relevance",
]

RANKING_RULES: Final = "pdi-ranking-v4"
#: Best passage, second passage, the rest.
ROUNDS: Final = 3
#: The most characters of one passage the features read (cc1 F3: a bounded
#: window keeps the Python rerank cheap beside the SQL ranking).
MAX_FEATURE_CHARS: Final = 4000
#: How far into a passage a role cue counts as its section heading.
SECTION_CHARS: Final = 160
_PAGE: Final = re.compile(r"\Apage:([0-9]{1,6})\Z")


@dataclass(frozen=True, slots=True)
class RankingConfig:
    """The ranking parameters (module docstring). Defaults are ranking v4's."""

    rrf_k: int = 60
    lexical_weight: float = 1.0
    semantic_weight: float = 1.0
    coverage_weight: float = 0.5
    proximity_weight: float = 0.25
    name_weight: float = 0.75
    role_weight: float = 0.5
    section_weight: float = 0.1
    page_weight: float = 0.01
    superseded_factor: float = 0.6
    #: Relevance is compared in units of this many millionths.
    relevance_resolution: int = 10
    #: Best passage per document first (rounds); off: one round, by relevance.
    diversify: bool = True

    def describe(self) -> dict[str, object]:
        return {
            "rules": RANKING_RULES,
            "rrf_k": self.rrf_k,
            "lexical_weight": self.lexical_weight,
            "semantic_weight": self.semantic_weight,
            "coverage_weight": self.coverage_weight,
            "proximity_weight": self.proximity_weight,
            "name_weight": self.name_weight,
            "role_weight": self.role_weight,
            "section_weight": self.section_weight,
            "page_weight": self.page_weight,
            "superseded_factor": self.superseded_factor,
            "relevance_resolution": self.relevance_resolution,
            "diversify": self.diversify,
        }


@dataclass(frozen=True, slots=True)
class Signals:
    """What one passage's text says about the query."""

    coverage: float
    proximity: float
    section: float


@dataclass(frozen=True, slots=True)
class Candidate[K: Hashable]:
    """One pool passage and its features."""

    key: K
    #: The document version the passage belongs to.
    document: Hashable
    lexical_rank: int | None
    semantic_rank: int | None
    signals: Signals
    name_coverage: float
    role: RoleInference
    role_match: float
    page: float
    superseded: bool
    #: `association.rank` of the document version (lower first).
    authority_rank: int
    #: The passage key's total order (drive, item, version key, ordinal).
    order: tuple[object, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class Placed[K: Hashable]:
    key: K
    score: int
    relevance: float
    round: int


def competition_ranks[K: Hashable](scored: Sequence[tuple[K, int]]) -> dict[K, int]:
    """Ranks of `scored` (in order, best first): equal scores share a rank (1, 1, 3)."""
    ranks: dict[K, int] = {}
    previous: int | None = None
    current = 0
    for position, (key, score) in enumerate(scored, start=1):
        if score != previous:
            current = position
            previous = score
        ranks.setdefault(key, current)
    return ranks


def _positions(
    tokens: Sequence[str],
    forms: Sequence[tuple[str, ...]],
    where: Mapping[str, Sequence[int]] | None = None,
) -> list[int]:
    """Where any of `forms` starts in `tokens` (ascending). `where` is the
    tokens' own position index (`_index`), so a passage is read once."""
    if where is None:
        where = _index(tokens)
    found: set[int] = set()
    for form in forms:
        if not form:
            continue
        width = len(form)
        for index in where.get(form[0], ()):
            if width == 1 or tuple(tokens[index : index + width]) == form:
                found.add(index)
    return sorted(found)


def _index(tokens: Sequence[str], wanted: Collection[str] | None = None) -> dict[str, list[int]]:
    """Each token's positions (only the `wanted` tokens', when given)."""
    where: dict[str, list[int]] = {}
    if wanted is None:
        for index, token in enumerate(tokens):
            where.setdefault(token, []).append(index)
        return where
    for index in [index for index, token in enumerate(tokens) if token in wanted]:
        where.setdefault(tokens[index], []).append(index)
    return where


def _window(positions: Sequence[Sequence[int]]) -> int:
    """The fewest tokens spanning one position of every list (each non-empty)."""
    events = sorted(
        (position, group) for group, listed in enumerate(positions) for position in listed
    )
    need = len(positions)
    counts: dict[int, int] = {}
    best = 0
    left = 0
    for position, group in events:
        counts[group] = counts.get(group, 0) + 1
        while len(counts) == need:
            span = position - events[left][0] + 1
            best = span if best == 0 else min(best, span)
            first = events[left][1]
            counts[first] -= 1
            if counts[first] == 0:
                del counts[first]
            left += 1
    return best


def content_groups(
    groups: Sequence[Sequence[tuple[str, ...]]],
) -> list[Sequence[tuple[str, ...]]]:
    """The query groups that say what a passage is about: every group but a
    single function word (`lexicon.FUNCTION_WORDS`); all of them when the query
    is nothing else (cc1 addendum)."""
    content = [
        forms
        for forms in groups
        if not (len(forms) == 1 and len(forms[0]) == 1 and forms[0][0] in FUNCTION_WORDS)
    ]
    return content or list(groups)


def passage_signals(
    text: str, groups: Sequence[Sequence[tuple[str, ...]]], roles: frozenset[Role]
) -> Signals:
    """Coverage, proximity and section of one passage (module docstring).

    `groups` is each query group's forms (`QueryGroup.forms`, its function
    words left out by `content_groups`); `roles` the roles the query names
    (`document_roles.requested_roles`).
    """
    if not groups:
        return Signals(0.0, 0.0, 0.0)
    tokens = tokens_of(text[:MAX_FEATURE_CHARS])
    # Only the forms' first tokens are ever looked up.
    where = _index(tokens, {form[0] for forms in groups for form in forms if form})
    matched = [found for forms in groups if (found := _positions(tokens, forms, where))]
    coverage = len(matched) / len(groups)
    proximity = 0.0
    if len(matched) >= 2:
        span = _window(matched)
        proximity = min(1.0, len(matched) / span) if span else 0.0
    section = 0.0
    if roles:
        opening = tokens_of(text[:SECTION_CHARS])
        cues = [cue for role in roles for cue in QUERY_CUES.get(role, ())]
        section = 1.0 if _positions(opening, cues) else 0.0
    return Signals(coverage, proximity, section)


def name_coverage(
    name: str | None, path: str | None, groups: Sequence[Sequence[tuple[str, ...]]]
) -> float:
    """The share of query groups the name holds (1 each) or only the folders (0.5)."""
    if not groups:
        return 0.0
    in_name = tokens_of(name or "")
    folders = (path or "").split("/")[:-1]
    in_path = tokens_of(" ".join(folders))
    total = 0.0
    for forms in groups:
        if _positions(in_name, forms):
            total += 1.0
        elif _positions(in_path, forms):
            total += 0.5
    return total / len(groups)


def page_preference(locator: str | None) -> float:
    """`1 / page` for a `page:N` locator, else 0."""
    found = _PAGE.match(locator or "")
    if found is None:
        return 0.0
    page = int(found.group(1))
    return 1.0 / page if page > 0 else 0.0


def relevance[K: Hashable](candidate: Candidate[K], config: RankingConfig) -> float:
    """The passage's relevance (module docstring)."""
    base = 0.0
    if candidate.lexical_rank is not None:
        base += config.lexical_weight / (config.rrf_k + candidate.lexical_rank)
    if candidate.semantic_rank is not None:
        base += config.semantic_weight / (config.rrf_k + candidate.semantic_rank)
    factor = (
        1.0
        + config.coverage_weight * candidate.signals.coverage
        + config.proximity_weight * candidate.signals.proximity
        + config.name_weight * candidate.name_coverage
        + config.role_weight * candidate.role_match
        + config.section_weight * candidate.signals.section
        + config.page_weight * candidate.page
    )
    value = base * factor
    return value * config.superseded_factor if candidate.superseded else value


def encode(*, base: int, span: int, round_: int, quantized: int, authority_rank: int) -> int:
    """One integer score: band base, then round, then relevance, then authority."""
    inner = min(quantized * 8 + (7 - max(0, min(7, authority_rank))), span - 1)
    return base + (ROUNDS - 1 - round_) * span + inner


def evidence(candidate: Candidate[Hashable], config: RankingConfig) -> float:
    """How good one passage is as its document's evidence (module docstring)."""
    return (
        config.coverage_weight * candidate.signals.coverage
        + config.proximity_weight * candidate.signals.proximity
        + config.section_weight * candidate.signals.section
    )


def place[K: Hashable](
    candidates: Sequence[Candidate[K]], config: RankingConfig, *, base: int, span: int
) -> list[Placed[K]]:
    """The pool in its final order, each with its integer score (module docstring)."""
    scored = {candidate.key: relevance(candidate, config) for candidate in candidates}
    resolution = max(1, config.relevance_resolution)
    quantized = {key: round(value * 1_000_000) // resolution for key, value in scored.items()}
    rounds: dict[K, int] = {}
    #: The relevance each passage's score carries: a document's best passage
    #: carries the document's best relevance, so a document ranks by its
    #: strongest passage while showing its best evidence passage.
    carried = dict(scored)
    if config.diversify:
        documents: dict[Hashable, list[Candidate[K]]] = {}
        for candidate in candidates:
            documents.setdefault(candidate.document, []).append(candidate)
        for members in documents.values():
            members.sort(
                key=lambda found: (
                    -round(evidence(found, config) * 1_000_000),
                    -quantized[found.key],
                    found.order,
                )
            )
            strongest = max(scored[found.key] for found in members)
            for index, found in enumerate(members):
                rounds[found.key] = min(index, ROUNDS - 1)
            carried[members[0].key] = strongest
    placed = [
        Placed(
            key=candidate.key,
            score=encode(
                base=base,
                span=span,
                round_=rounds.get(candidate.key, 0),
                quantized=round(carried[candidate.key] * 1_000_000) // resolution,
                authority_rank=candidate.authority_rank,
            ),
            relevance=carried[candidate.key],
            round=rounds.get(candidate.key, 0),
        )
        for candidate in candidates
    ]
    order: Mapping[K, tuple[object, ...]] = {
        candidate.key: candidate.order for candidate in candidates
    }
    return sorted(placed, key=lambda found: (-found.score, order[found.key]))
