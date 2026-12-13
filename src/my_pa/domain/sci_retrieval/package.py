"""SCI-R042: the bounded evidence package.

`assemble` admits, ranks and expands (`rank.rank`), then keeps at most
`max_items` results (one per source) and at most `max_chars_per_item`
characters of each excerpt, never a whole mailbox, transcript or document.
Each item keeps its source and candidate provenance: source kind, id,
version, project scope, role, locator, indexed instant, the lanes that found
it with their raw scores, the exact fused score, whether it was found directly
or via an accepted or a proposed edge (with the edge chain), and a digest.

When nothing is admitted the package abstains with a named reason:

* `missing_eligible_corpus`: no requested source kind has an eligible corpus;
* `no_relevant_evidence`: some requested kind has a corpus, nothing matched.

A proposed-edge result is only ever reached from direct evidence, so it never
stands alone in a package.

`missing_eligible_corpus` (with the missing kinds) is reported on every
package, separately from the abstention, so a missing corpus is never read as
"no relevant hit". A denied lookup abstains exactly as a not-found lookup
does: the package carries nothing about what scope removed.

Digests are SHA-256 over the schedule canonical JSON with a domain prefix.
The output order is canonical, so the package digest does not depend on the
order of the inputs.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from typing import Final

from my_pa.domain.schedule.canonical import canonical_json_bytes
from my_pa.domain.schedule.scenario.model import format_instant
from my_pa.domain.sci_retrieval.facts import (
    UNKNOWN_PROJECT,
    Bounds,
    Candidate,
    Edge,
    Query,
    SourceKind,
)
from my_pa.domain.sci_retrieval.rank import Provenance, Ranked, rank

__all__ = [
    "ITEM_DIGEST_PREFIX",
    "PACKAGE_DIGEST_PREFIX",
    "AbstainReason",
    "EvidenceItem",
    "EvidencePackage",
    "assemble",
]

ITEM_DIGEST_PREFIX: Final = b"sci-retrieval-evidence-item-v1\n"
PACKAGE_DIGEST_PREFIX: Final = b"sci-retrieval-evidence-package-v1\n"


class AbstainReason(StrEnum):
    MISSING_ELIGIBLE_CORPUS = "missing_eligible_corpus"
    NO_RELEVANT_EVIDENCE = "no_relevant_evidence"


def _fraction(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """One packaged result; `excerpt` is already cut to the per-item bound."""

    ranked: Ranked
    excerpt: str
    truncated: bool

    def canonical(self) -> dict[str, object]:
        candidate = self.ranked.candidate
        return {
            "source_kind": candidate.source_kind.value,
            "source_id": candidate.source_id,
            "version": candidate.version,
            "project": UNKNOWN_PROJECT if candidate.project is None else candidate.project,
            "role": candidate.role.value,
            "locator": candidate.locator,
            "indexed_at": format_instant(candidate.indexed_at),
            "methods": [method.value for method in self.ranked.methods],
            "scores": {method.value: str(score) for method, score in self.ranked.scores},
            "fused": _fraction(self.ranked.fused),
            "provenance": self.ranked.provenance.value,
            "candidate": self.ranked.provenance is Provenance.VIA_PROPOSED_EDGE,
            "chain": [edge.canonical() for edge in self.ranked.chain],
            "excerpt": self.excerpt,
            "truncated": self.truncated,
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            ITEM_DIGEST_PREFIX + canonical_json_bytes(self.canonical())
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class EvidencePackage:
    as_of: int
    bounds: Bounds
    items: tuple[EvidenceItem, ...]
    abstained: AbstainReason | None
    missing_kinds: tuple[SourceKind, ...]

    @property
    def missing_eligible_corpus(self) -> bool:
        return bool(self.missing_kinds)

    def canonical(self) -> dict[str, object]:
        return {
            "as_of": format_instant(self.as_of),
            "bounds": self.bounds.canonical(),
            "items": [{**item.canonical(), "digest": item.digest} for item in self.items],
            "abstained": None if self.abstained is None else self.abstained.value,
            "missing_eligible_corpus": self.missing_eligible_corpus,
            "missing_kinds": [kind.value for kind in self.missing_kinds],
        }

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.canonical())

    @property
    def digest(self) -> str:
        return hashlib.sha256(PACKAGE_DIGEST_PREFIX + self.canonical_bytes()).hexdigest()


def _item(ranked: Ranked, limit: int) -> EvidenceItem:
    text = ranked.candidate.excerpt
    return EvidenceItem(ranked, text[:limit], len(text) > limit)


def assemble(
    candidates: Iterable[Candidate], edges: Iterable[Edge], query: Query
) -> EvidencePackage:
    results = rank(candidates, edges, query)
    missing = tuple(sorted(query.kinds - query.corpus_present))
    reason: AbstainReason | None = None
    if not results:
        reason = (
            AbstainReason.MISSING_ELIGIBLE_CORPUS
            if not query.kinds & query.corpus_present
            else AbstainReason.NO_RELEVANT_EVIDENCE
        )
    bounds = query.bounds
    items = (
        ()
        if reason is not None
        else tuple(_item(item, bounds.max_chars_per_item) for item in results[: bounds.max_items])
    )
    return EvidencePackage(
        as_of=query.as_of,
        bounds=bounds,
        items=items,
        abstained=reason,
        missing_kinds=missing,
    )
