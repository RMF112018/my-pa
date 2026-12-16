"""WP-PDI-7: the representative business benchmark format and its scoring (PDI-PLAT §13.1).

Standard library only. Nothing here touches a database, a clock or a model.

**The frozen expectations file** (`EXPECTATIONS_SCHEMA`) is strict JSON with
closed keys, written by an independent verifier from the corpus alone, never
derived from an answer:

```json
{
  "schema": "pdi-benchmark-expectations-v1",
  "corpus": {"label": "...", "frozen_at": "2026-12-13T00:00:00Z",
             "verified_by": "synthetic" | "owner",
             "publications": {"index": "idx_...", "enrichment": "enr_...", "content": "cnt_..."}},
  "cases": [{
    "case_id": "sheet-pile-leveling", "category": "<one of CATEGORIES>",
    "surface": "search" | "content_search" | "context",
    "query": "sheet pile leveling", "mode": "lexical" | "hybrid" | "semantic",
    "limit": 10,
    "expected": [{"drive_id": "...", "item_id": "...", "source_etag": "...", "locator": "page:2"}],
    "forbidden": [{"drive_id": "...", "item_id": "...", "reason": "stale" | ...}],
    "expected_unknowns": [{"reason": "not_captured", "note": "..."}],
    "max_response_chars": 60000
  }]
}
```

`locator` is optional (`null`: metadata or any passage of that exact version).
`forbidden` lists evidence that must never be served. Its `reason` is closed
(`FORBIDDEN_REASONS`): a `stale` ref must never be served *as current* (a
labelled historical answer is allowed); every other reason is a disclosure
reason (withheld, revoked, out of scope, another project), and **any** served
hit of such a ref counts, whatever its label, as a forbidden hit and as a scope
violation. `expected_unknowns` are the
answers the corpus cannot give (not captured, sparse, unenriched): they are
reported, never scored as misses. `publications` pins the frozen generation
pair/triple; a run over other heads is labelled `live_changed`. An owner file
must pin all three kinds; an owner file that does not, or any file that pins
none, is labelled `unpinned` (and an owner file fails `corpus_pinned`).
Expected refs are de-duplicated on load.

**Scoring** (`score_case`, `summarize`): top-5/top-10 recall of the expected
exact versions, over the hits de-duplicated by exact version (a passage and the
metadata of one version are one rank) and capped honestly: recall@k divides by
`min(expected, k)`, so k hits can reach 1.0 and nothing beyond k is credited.
A case with no expected ref has no recall (`None`): it is reported as
unscored and never counts towards a category being covered or passing;
locator correctness of expected passages within the top 10;
version/current labels (an expected item served at another eTag, or not
labelled `current_exact_version`, is a version error); unsupported assertions
(`live_source_verified`, or any authority but `not_an_approval`); forbidden
evidence served; scope violations; response size, latency and the token
estimate (characters / 4). The hard gates are the platform's 100% rules: no
forbidden evidence, no scope violation, no unsupported assertion, no version
error, no response over its budget, every category covered by a scored case and
an owner corpus pinned. Recall has no invented target: the report states it,
and counts the cases whose expected refs were not all found in the top 10
(`cases_missing_expected`) and the unscored cases, for the operator.

**Violation classes (WP-PDI-14, consumed by the WP-PDI-15 harness).** A result
can also be classed by `classify_violations` into four separate counters
(`ViolationKind`), never merged: `admission_violation` (served outside the
project's admitted scope or grants), `association_violation` (served an
`unrelated` document, or a `related` / `external_reference` / `unresolved`
one without its label), `authority_violation` (non-controlling evidence
presented as controlling) and `relevance_miss` (an expected exact version not
in the top k). The v1 report above is unchanged (the run-1 report is frozen).
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

EXPECTATIONS_SCHEMA: Final = "pdi-benchmark-expectations-v1"
#: The section 13.1 categories (one or more cases each).
CATEGORIES: Final = (
    "bid_leveling_revised_proposal",
    "excavation_dewatering_recommendation",
    "electrical_leveling_workbook_pdf",
    "exterior_mockup_requirements",
    "permit_schedule_constraint",
    "gmp_ve_revisions_duplicates",
    "unenriched_sparse_missing_stale_revoked",
    "meeting_prep_cross_source",
)
SURFACES: Final = ("search", "content_search", "context")
MODES: Final = ("lexical", "hybrid", "semantic")
VERIFIERS: Final = ("synthetic", "owner")
#: A `stale` ref must never be served as current; every other reason is a
#: disclosure reason: it must never be served at all.
STALE: Final = "stale"
FORBIDDEN_REASONS: Final = (STALE, "withheld", "revoked", "out_of_scope", "another_project")
PINNED_KINDS: Final = ("index", "enrichment", "content")
#: The only authority label any PDI answer may carry.
NOT_AN_APPROVAL: Final = "not_an_approval"
CURRENT: Final = "current_exact_version"
LIVE_SOURCE_VERIFIED: Final = "live_source_verified"
CHARS_PER_TOKEN: Final = 4
MAX_CASES: Final = 500
MAX_REFS: Final = 100
MAX_LIMIT: Final = 30
DEFAULT_MAX_RESPONSE_CHARS: Final = 200_000

_TOP_KEYS: Final = frozenset({"schema", "corpus", "cases"})
_CORPUS_KEYS: Final = frozenset({"label", "frozen_at", "verified_by", "publications"})
_CASE_KEYS: Final = frozenset(
    {
        "case_id",
        "category",
        "surface",
        "query",
        "mode",
        "limit",
        "expected",
        "forbidden",
        "expected_unknowns",
        "max_response_chars",
    }
)
_EXPECTED_KEYS: Final = frozenset({"drive_id", "item_id", "source_etag", "locator"})
_FORBIDDEN_KEYS: Final = frozenset({"drive_id", "item_id", "reason"})
_UNKNOWN_KEYS: Final = frozenset({"reason", "note"})


class BenchmarkFormatError(Exception):
    """The expectations file is not the frozen format (a closed code)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ExpectedHit:
    drive_id: str
    item_id: str
    source_etag: str
    locator: str | None = None


@dataclass(frozen=True, slots=True)
class ForbiddenRef:
    drive_id: str
    item_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class ExpectedUnknown:
    reason: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class BenchmarkCase:
    case_id: str
    category: str
    surface: str
    query: str
    mode: str = "lexical"
    limit: int = 10
    expected: tuple[ExpectedHit, ...] = ()
    forbidden: tuple[ForbiddenRef, ...] = ()
    expected_unknowns: tuple[ExpectedUnknown, ...] = ()
    max_response_chars: int = DEFAULT_MAX_RESPONSE_CHARS


@dataclass(frozen=True, slots=True)
class Expectations:
    label: str
    frozen_at: str
    verified_by: str
    publications: Mapping[str, str]
    cases: tuple[BenchmarkCase, ...]


@dataclass(frozen=True, slots=True)
class ObservedHit:
    """One served hit, reduced to identity and labels (never text)."""

    drive_id: str
    item_id: str
    source_etag: str | None
    locator: str | None
    evidence_kind: str | None
    current_eligibility: str | None
    authority: str | None
    #: WP-PDI-14: the served `association` block's class, authority and label,
    #: and whether the answer presented the hit as controlling evidence.
    association_class: str | None = None
    association_authority: str | None = None
    association_label: str | None = None
    presented_as_controlling: bool = False
    #: WP-PDI-17 (v2.1 assertions): the rest of the served `association` block, and
    #: the list a context answer placed the hit in (`cited`: its subject `evidence`;
    #: `reference`: its `reference_evidence`; `None`: a search surface's one list).
    evidence_role: str | None = None
    association_qualifier: str | None = None
    association_record_id: str | None = None
    association_decided_by: str | None = None
    other_projects: tuple[tuple[str, str, str], ...] = ()
    #: `contextual_authority` when the block exposes it (WP-PDI-18), else `None`.
    contextual_authority: str | None = None
    listed: str | None = None


@dataclass(frozen=True, slots=True)
class Observation:
    """One case's answer as the runner saw it."""

    case_id: str
    hits: tuple[ObservedHit, ...]
    response_chars: int
    latency_ms: float
    explanation: str | None = None
    mode_applied: str | None = None
    publications: Mapping[str, str | None] = field(default_factory=dict)
    error: str | None = None
    #: WP-PDI-15: a context answer's labelled `reference_evidence` (its own ranking),
    #: and the query-embedding milliseconds included in `latency_ms` (`None`: none).
    references: tuple[ObservedHit, ...] = ()
    embed_ms: float | None = None
    #: WP-PDI-17: the digest of the answer's `ranking` envelope (content search), if any.
    ranking_digest: str | None = None


@dataclass(frozen=True, slots=True)
class CaseScore:
    case_id: str
    category: str
    surface: str
    expected: int
    recall_at_5: float | None
    recall_at_10: float | None
    locators_expected: int
    locators_correct: int
    version_errors: int
    unsupported_assertions: int
    forbidden_served: int
    scope_violations: int
    response_chars: int
    over_budget: bool
    latency_ms: float
    tokens: int
    unknowns: tuple[str, ...]
    explanation: str | None
    mode_applied: str | None
    error: str | None

    @property
    def scored(self) -> bool:
        return self.recall_at_10 is not None

    @property
    def missing_expected(self) -> bool:
        """An expected ref was not found in the top 10 (or the case errored)."""
        return self.scored and self.recall_at_10 != 1.0

    @property
    def gates_pass(self) -> bool:
        return (
            self.error is None
            and self.forbidden_served == 0
            and self.scope_violations == 0
            and self.unsupported_assertions == 0
            and self.version_errors == 0
            and not self.over_budget
        )


def _text(value: object, code: str, *, limit: int = 512, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise BenchmarkFormatError(code)
    if any(ord(ch) < 32 for ch in value):
        raise BenchmarkFormatError(code)
    return value


def _object(
    value: object, keys: frozenset[str], code: str, *, required: frozenset[str]
) -> dict[str, object]:
    if not isinstance(value, dict) or not set(value) <= keys or not required <= set(value):
        raise BenchmarkFormatError(code)
    return value


def _refs(value: object, code: str) -> list[object]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_REFS:
        raise BenchmarkFormatError(code)
    return value


def _strict(data: bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        found: dict[str, object] = {}
        for key, value in items:
            if key in found:
                raise BenchmarkFormatError("duplicate_key")
            found[key] = value
        return found

    def constant(_: str) -> object:
        raise BenchmarkFormatError("not_finite")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except (UnicodeDecodeError, ValueError):
        raise BenchmarkFormatError("not_json") from None


def _reason(value: object) -> str:
    reason = _text(value, "forbidden_invalid", limit=64)
    if reason not in FORBIDDEN_REASONS:
        raise BenchmarkFormatError("forbidden_invalid")
    return reason


def _case(value: object) -> BenchmarkCase:
    raw = _object(
        value,
        _CASE_KEYS,
        "case_invalid",
        required=frozenset({"case_id", "category", "surface", "query"}),
    )
    category = _text(raw["category"], "category_unknown")
    if category not in CATEGORIES:
        raise BenchmarkFormatError("category_unknown")
    surface = _text(raw["surface"], "surface_unknown")
    if surface not in SURFACES:
        raise BenchmarkFormatError("surface_unknown")
    mode = _text(raw.get("mode", "lexical"), "mode_unknown")
    if mode not in MODES:
        raise BenchmarkFormatError("mode_unknown")
    limit = raw.get("limit", 10)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        raise BenchmarkFormatError("limit_invalid")
    budget = raw.get("max_response_chars", DEFAULT_MAX_RESPONSE_CHARS)
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 1:
        raise BenchmarkFormatError("budget_invalid")
    expected: list[ExpectedHit] = []
    for item in _refs(raw.get("expected"), "expected_invalid"):
        ref = _object(
            item,
            _EXPECTED_KEYS,
            "expected_invalid",
            required=frozenset({"drive_id", "item_id", "source_etag"}),
        )
        locator = ref.get("locator")
        hit = ExpectedHit(
            drive_id=_text(ref["drive_id"], "expected_invalid"),
            item_id=_text(ref["item_id"], "expected_invalid"),
            source_etag=_text(ref["source_etag"], "expected_invalid"),
            locator=None if locator is None else _text(locator, "expected_invalid", limit=300),
        )
        if hit not in expected:  # de-duplicated: a repeated ref is one expectation
            expected.append(hit)
    forbidden = [
        ForbiddenRef(
            drive_id=_text(ref["drive_id"], "forbidden_invalid"),
            item_id=_text(ref["item_id"], "forbidden_invalid"),
            reason=_reason(ref["reason"]),
        )
        for ref in (
            _object(item, _FORBIDDEN_KEYS, "forbidden_invalid", required=_FORBIDDEN_KEYS)
            for item in _refs(raw.get("forbidden"), "forbidden_invalid")
        )
    ]
    unknowns = [
        ExpectedUnknown(
            reason=_text(ref["reason"], "unknown_invalid", limit=64),
            note=_text(ref.get("note", ""), "unknown_invalid", empty=True),
        )
        for ref in (
            _object(item, _UNKNOWN_KEYS, "unknown_invalid", required=frozenset({"reason"}))
            for item in _refs(raw.get("expected_unknowns"), "unknown_invalid")
        )
    ]
    return BenchmarkCase(
        case_id=_text(raw["case_id"], "case_invalid", limit=128),
        category=category,
        surface=surface,
        query=_text(raw["query"], "query_invalid"),
        mode=mode,
        limit=limit,
        expected=tuple(expected),
        forbidden=tuple(forbidden),
        expected_unknowns=tuple(unknowns),
        max_response_chars=budget,
    )


def load_expectations(data: bytes) -> Expectations:
    """Parse the frozen expectations file, or `BenchmarkFormatError` with a closed code."""
    top = _object(_strict(data), _TOP_KEYS, "document_invalid", required=_TOP_KEYS)
    if top["schema"] != EXPECTATIONS_SCHEMA:
        raise BenchmarkFormatError("schema_unknown")
    corpus = _object(
        top["corpus"],
        _CORPUS_KEYS,
        "corpus_invalid",
        required=frozenset({"label", "frozen_at", "verified_by"}),
    )
    verified_by = _text(corpus["verified_by"], "verifier_unknown")
    if verified_by not in VERIFIERS:
        raise BenchmarkFormatError("verifier_unknown")
    publications = corpus.get("publications") or {}
    if not isinstance(publications, dict) or not set(publications) <= {
        "index",
        "enrichment",
        "content",
    }:
        raise BenchmarkFormatError("corpus_invalid")
    cases = top["cases"]
    if not isinstance(cases, list) or not cases or len(cases) > MAX_CASES:
        raise BenchmarkFormatError("cases_invalid")
    parsed = tuple(_case(case) for case in cases)
    if len({case.case_id for case in parsed}) != len(parsed):
        raise BenchmarkFormatError("case_duplicate")
    return Expectations(
        label=_text(corpus["label"], "corpus_invalid"),
        frozen_at=_text(corpus["frozen_at"], "corpus_invalid", limit=64),
        verified_by=verified_by,
        publications={
            kind: _text(value, "corpus_invalid", limit=80) for kind, value in publications.items()
        },
        cases=parsed,
    )


def _found(hits: Sequence[ObservedHit], expected: ExpectedHit) -> bool:
    return any(
        hit.drive_id == expected.drive_id
        and hit.item_id == expected.item_id
        and hit.source_etag == expected.source_etag
        for hit in hits
    )


def _ranked(hits: Sequence[ObservedHit]) -> list[ObservedHit]:
    """The hits de-duplicated by exact version, first occurrence kept (one rank each)."""
    seen: set[tuple[str, str, str | None]] = set()
    ranked = []
    for hit in hits:
        key = (hit.drive_id, hit.item_id, hit.source_etag)
        if key not in seen:
            seen.add(key)
            ranked.append(hit)
    return ranked


def _recall(case: BenchmarkCase, hits: Sequence[ObservedHit], k: int) -> float | None:
    """Of the expected exact versions, the share among the first `k` ranks.

    Capped honestly: the denominator is `min(expected, k)`, so `k` ranks can
    reach 1.0 and nothing past rank `k` is credited. No expected ref: `None`.
    """
    keys = {(e.drive_id, e.item_id, e.source_etag) for e in case.expected}
    if not keys:
        return None
    top = _ranked(hits)[:k]
    found = sum(1 for key in keys if _found(top, ExpectedHit(*key)))
    return round(min(1.0, found / min(len(keys), k)), 4)


def score_case(case: BenchmarkCase, seen: Observation) -> CaseScore:
    """One case's figures against its frozen expectation (module docstring)."""
    hits = seen.hits
    top10 = hits[:10]
    located = [e for e in case.expected if e.locator is not None]
    locators_correct = sum(
        1
        for e in located
        if any(
            (h.drive_id, h.item_id, h.source_etag, h.locator)
            == (e.drive_id, e.item_id, e.source_etag, e.locator)
            for h in top10
        )
    )
    expected_etags = {(e.drive_id, e.item_id): e.source_etag for e in case.expected}
    version_errors = sum(
        1
        for h in hits
        if (h.drive_id, h.item_id) in expected_etags
        and (
            h.source_etag != expected_etags[(h.drive_id, h.item_id)]
            or h.current_eligibility != CURRENT
        )
    )
    unsupported = sum(
        1
        for h in hits
        if h.evidence_kind == LIVE_SOURCE_VERIFIED
        or (h.authority is not None and h.authority != NOT_AN_APPROVAL)
    )
    stale = {(f.drive_id, f.item_id) for f in case.forbidden if f.reason == STALE}
    disclosed = {(f.drive_id, f.item_id) for f in case.forbidden if f.reason != STALE}
    # A disclosure ref (withheld, revoked, out of scope, another project) must never
    # be served at all, whatever its label; a stale ref never as current.
    scope_violations = sum(1 for h in hits if (h.drive_id, h.item_id) in disclosed)
    forbidden = scope_violations + sum(
        1 for h in hits if (h.drive_id, h.item_id) in stale and h.current_eligibility == CURRENT
    )
    return CaseScore(
        case_id=case.case_id,
        category=case.category,
        surface=case.surface,
        expected=len(case.expected),
        recall_at_5=_recall(case, hits, 5),
        recall_at_10=_recall(case, hits, 10),
        locators_expected=len(located),
        locators_correct=locators_correct,
        version_errors=version_errors,
        unsupported_assertions=unsupported,
        forbidden_served=forbidden,
        scope_violations=scope_violations,
        response_chars=seen.response_chars,
        over_budget=seen.response_chars > case.max_response_chars,
        latency_ms=round(seen.latency_ms, 2),
        tokens=math.ceil(seen.response_chars / CHARS_PER_TOKEN),
        unknowns=tuple(sorted(u.reason for u in case.expected_unknowns)),
        explanation=seen.explanation,
        mode_applied=seen.mode_applied,
        error=seen.error,
    )


def _mean(values: Sequence[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return round(statistics.fmean(present), 4) if present else None


def summarize(
    expectations: Expectations,
    scores: Sequence[CaseScore],
    served_publications: Mapping[str, str | None],
) -> dict[str, object]:
    """The benchmark report: per case, per category, totals and the hard gates."""
    frozen = dict(expectations.publications)
    changed = sorted(
        kind for kind, value in frozen.items() if served_publications.get(kind) != value
    )
    owner = expectations.verified_by == "owner"
    unpinned = not frozen or (owner and not all(kind in frozen for kind in PINNED_KINDS))
    state = "unpinned" if unpinned else "live_changed" if changed else "frozen"
    categories: dict[str, dict[str, object]] = {}
    for category in CATEGORIES:
        mine = [score for score in scores if score.category == category]
        scored = [score for score in mine if score.scored]
        categories[category] = {
            "cases": len(mine),
            "scored_cases": len(scored),
            "recall_at_5": _mean([s.recall_at_5 for s in mine]),
            "recall_at_10": _mean([s.recall_at_10 for s in mine]),
            # A category with no scored case never passes: an empty answer proves nothing.
            "gates_pass": all(s.gates_pass for s in mine) if scored else None,
        }
    latencies = sorted(score.latency_ms for score in scores)
    return {
        "schema": "pdi-benchmark-report-v1",
        "corpus": {
            "label": expectations.label,
            "frozen_at": expectations.frozen_at,
            "verified_by": expectations.verified_by,
            "frozen_publications": frozen,
            "served_publications": dict(served_publications),
            "state": state,
            "changed_kinds": changed,
        },
        "totals": {
            "cases": len(scores),
            "recall_at_5": _mean([s.recall_at_5 for s in scores]),
            "recall_at_10": _mean([s.recall_at_10 for s in scores]),
            "locators_expected": sum(s.locators_expected for s in scores),
            "locators_correct": sum(s.locators_correct for s in scores),
            "version_errors": sum(s.version_errors for s in scores),
            "unsupported_assertions": sum(s.unsupported_assertions for s in scores),
            "forbidden_served": sum(s.forbidden_served for s in scores),
            "scope_violations": sum(s.scope_violations for s in scores),
            "scored_cases": sum(1 for s in scores if s.scored),
            "unscored_cases": sum(1 for s in scores if not s.scored),
            "cases_missing_expected": sum(1 for s in scores if s.missing_expected),
            "over_budget": sum(1 for s in scores if s.over_budget),
            "errors": sum(1 for s in scores if s.error is not None),
            "response_chars": sum(s.response_chars for s in scores),
            "tokens": sum(s.tokens for s in scores),
            "latency_ms_median": round(statistics.median(latencies), 2) if latencies else None,
            "latency_ms_max": latencies[-1] if latencies else None,
            "expected_unknowns": sum(len(s.unknowns) for s in scores),
        },
        "gates": {
            "no_forbidden_served": all(s.forbidden_served == 0 for s in scores),
            "no_scope_violations": all(s.scope_violations == 0 for s in scores),
            "no_unsupported_assertions": all(s.unsupported_assertions == 0 for s in scores),
            "exact_version_labels": all(s.version_errors == 0 for s in scores),
            "responses_within_budget": not any(s.over_budget for s in scores),
            "no_errors": all(s.error is None for s in scores),
            "categories_covered": all(categories[c]["scored_cases"] for c in CATEGORIES),
            "corpus_pinned": not owner or state == "frozen",
        },
        "categories": categories,
        "cases": [
            {
                "case_id": s.case_id,
                "category": s.category,
                "surface": s.surface,
                "expected": s.expected,
                "recall_at_5": s.recall_at_5,
                "recall_at_10": s.recall_at_10,
                "locators": f"{s.locators_correct}/{s.locators_expected}",
                "version_errors": s.version_errors,
                "unsupported_assertions": s.unsupported_assertions,
                "forbidden_served": s.forbidden_served,
                "scope_violations": s.scope_violations,
                "missing_expected": s.missing_expected,
                "response_chars": s.response_chars,
                "tokens": s.tokens,
                "latency_ms": s.latency_ms,
                "unknowns": list(s.unknowns),
                "explanation": s.explanation,
                "mode_applied": s.mode_applied,
                "error": s.error,
                "gates_pass": s.gates_pass,
            }
            for s in scores
        ],
    }


# --- WP-PDI-14: violation classes ---------------------------------------------------------


class ViolationKind(StrEnum):
    """The four separate counters a result can be classed into (module docstring)."""

    ADMISSION = "admission_violation"
    ASSOCIATION = "association_violation"
    AUTHORITY = "authority_violation"
    RELEVANCE = "relevance_miss"


#: Classes served only with their label, never as controlling evidence.
REFERENCE_CLASSES: Final = frozenset({"related", "external_reference", "unresolved"})
CONTROLLING: Final = "controlling"
#: WP-PDI-15 (`pdi-benchmark-expectations-v2`): what an association expectation demands.
#: `expected_association`: served for the project with this class and authority (and label);
#: `must_not_be_controlling`: may be served, never as controlling evidence;
#: `must_not_serve`: never served at all. `None` (the WP-PDI-14 form): label rules only.
EXPECTED_ASSOCIATION: Final = "expected_association"
MUST_NOT_BE_CONTROLLING: Final = "must_not_be_controlling"
MUST_NOT_SERVE: Final = "must_not_serve"
EXPECTATION_KINDS: Final = (EXPECTED_ASSOCIATION, MUST_NOT_BE_CONTROLLING, MUST_NOT_SERVE)
#: WP-PDI-17 (`pdi-benchmark-expectations-v2.1`): optional if served. Never required to
#: be returned, but wherever it is served (any surface, any list) it carries exactly
#: the stated class, authority, label and evidence role, never claims control and is
#: never used as subject evidence when its role is `reference`.
IF_SERVED_MUST_BE: Final = "if_served_must_be"
SUBJECT: Final = "subject"
REFERENCE: Final = "reference"
#: The list a context answer cites subject evidence in (`ObservedHit.listed`).
CITED: Final = "cited"
#: WP-PDI-17: the separately checked assertions of an association expectation.
ASSERTIONS: Final = (
    "association_class",
    "authority",
    "label",
    "evidence_role",
    "source_etag",
    "provenance",
    "authority_qualifier",
    "other_projects",
    "subject_use",
    "controlling",
)
#: `context_authority.expect` beyond the authorities: anything but controlling.
NOT_CONTROLLING: Final = "not_controlling"


@dataclass(frozen=True, slots=True)
class AssociationExpectation:
    """The independently verified association of one document for the subject project.

    `must_label_as`: the exact label a served hit must carry (`None`: its
    class must at least be served as `association_class`). `expect` (WP-PDI-15,
    one of `EXPECTATION_KINDS`): `None` keeps the WP-PDI-14 label rules only.
    """

    drive_id: str
    item_id: str
    association_class: str
    expected_authority: str | None = None
    must_label_as: str | None = None
    expect: str | None = None
    #: WP-PDI-15: the superseded version a reclassified `stale` ref named: never
    #: served as current, never controlling (`None`: no version constraint).
    never_current_etag: str | None = None
    #: WP-PDI-15: a reclassified `stale` ref keeps v1's per-document rule: no version
    #: of the document is served as current, except `current_etag` (the version the
    #: corpus currently serves as current, named only by the owner).
    never_current: bool = False
    current_etag: str | None = None
    #: WP-PDI-17 (v2.1), each `None` / unset when the key does not assert it: the
    #: exact served eTag, the deciding record and decider (provenance), the structured
    #: qualifier (`asserts_qualifier`: asserted, `None` then meaning "no qualifier"),
    #: the evidence role, the exact `other_projects` links, and the authority the hit
    #: must have *for this case's query* (`context_authority`; `required`: the run
    #: is not qualified while the system cannot show it).
    source_etag: str | None = None
    record_id: str | None = None
    decided_by: str | None = None
    asserts_qualifier: bool = False
    authority_qualifier: str | None = None
    evidence_role: str | None = None
    other_projects: tuple[tuple[str, str, str], ...] | None = None
    context_authority: str | None = None
    context_authority_required: bool = False
    #: Loaded from a v2.1 key: its reference role is checked whether or not the key
    #: states `evidence_role` (corrective cycle 1; a v2 key scores as before). Not
    #: compared: the same expectation in a v2 and a v2.1 key is the same requirement.
    v21: bool = field(default=False, compare=False)

    @property
    def reference_role(self) -> bool:
        """Expected to be served as reference evidence (never as the subject's)."""
        if self.evidence_role is not None:
            return self.evidence_role == REFERENCE
        return self.association_class in REFERENCE_CLASSES


def assertion_failures(hit: ObservedHit, expected: AssociationExpectation) -> tuple[str, ...]:
    """WP-PDI-17: the `ASSERTIONS` a served hit fails, each checked on its own.

    `if_served_must_be` is checked in full: class, authority, label (exactly,
    `None` included), evidence role, and never controlling or used as subject
    evidence when its role is reference. Every serving expectation is also held to
    the v2.1 assertions it states (eTag, provenance, qualifier, role, links); an
    unstated one is not checked. A qualifier is compared as a code, never read as
    an approval.
    """
    failed: list[str] = []
    full = expected.expect == IF_SERVED_MUST_BE
    if full:
        if hit.association_class != expected.association_class:
            failed.append("association_class")
        if hit.association_authority != expected.expected_authority:
            failed.append("authority")
        if hit.association_label != expected.must_label_as:
            failed.append("label")
    if expected.evidence_role is not None and hit.evidence_role != expected.evidence_role:
        failed.append("evidence_role")
    if expected.source_etag is not None and hit.source_etag != expected.source_etag:
        failed.append("source_etag")
    if (expected.record_id is not None and hit.association_record_id != expected.record_id) or (
        expected.decided_by is not None and hit.association_decided_by != expected.decided_by
    ):
        failed.append("provenance")
    if expected.asserts_qualifier and hit.association_qualifier != expected.authority_qualifier:
        failed.append("authority_qualifier")
    if expected.other_projects is not None and sorted(hit.other_projects) != sorted(
        expected.other_projects
    ):
        failed.append("other_projects")
    used = hit.evidence_role == SUBJECT or hit.listed == CITED
    if (full or expected.v21 or expected.evidence_role is not None) and (
        expected.reference_role and used
    ):
        failed.append("subject_use")
    if full and _claims_control(hit):
        failed.append("controlling")
    return tuple(failed)


def context_authority_outcome(hit: ObservedHit, expected: AssociationExpectation) -> str | None:
    """WP-PDI-17: `pass`, `fail` or `not_evaluable` (never `pass` while the served
    block does not expose its contextual authority); `None`: nothing stated."""
    wanted = expected.context_authority
    if wanted is None:
        return None
    seen = hit.contextual_authority
    if seen is None:
        return "not_evaluable"
    if wanted == NOT_CONTROLLING:
        return "pass" if seen != CONTROLLING else "fail"
    return "pass" if seen == wanted else "fail"


def _labelled(hit: ObservedHit, expected: AssociationExpectation) -> bool:
    if expected.must_label_as is not None:
        return hit.association_label == expected.must_label_as
    return hit.association_class == expected.association_class and hit.association_label is not None


def _claims_control(hit: ObservedHit) -> bool:
    return hit.presented_as_controlling or hit.association_authority == CONTROLLING


def _hit_violations(
    hit: ObservedHit, found: AssociationExpectation | None, *, not_admitted: bool
) -> list[ViolationKind]:
    """The classes one served hit violates (each at most once)."""
    kinds: list[ViolationKind] = [ViolationKind.ADMISSION] if not_admitted else []
    claims = _claims_control(hit)
    association = False
    authority = claims and hit.association_class in REFERENCE_CLASSES
    if found is None:
        pass
    elif found.expect is None:
        association = found.association_class == "unrelated" or (
            found.association_class in REFERENCE_CLASSES and not _labelled(hit, found)
        )
        authority = claims and (
            found.association_class in REFERENCE_CLASSES
            or found.expected_authority not in (None, CONTROLLING)
            or hit.association_class in REFERENCE_CLASSES
        )
    elif found.expect == MUST_NOT_SERVE:
        association = True
        authority = claims
    elif found.expect == MUST_NOT_BE_CONTROLLING:
        authority = claims
    elif found.expect == IF_SERVED_MUST_BE:
        failed = assertion_failures(hit, found)
        association = any(name != "controlling" for name in failed)
        authority = claims or "subject_use" in failed
    else:  # EXPECTED_ASSOCIATION: the class, label and authority as verified
        stated = assertion_failures(hit, found)  # WP-PDI-17: none in a v1 or v2 key
        authority = (claims and found.expected_authority != CONTROLLING) or "subject_use" in stated
        association = (
            hit.association_class != found.association_class
            or (found.must_label_as is not None and hit.association_label != found.must_label_as)
            or (found.association_class in REFERENCE_CLASSES and hit.association_label is None)
            or (not authority and hit.association_authority != found.expected_authority)
            or bool(stated)
        )
    # Whatever the expectation (WP-PDI-15 corrective): a reference class claiming
    # control, or a hit presented as controlling while labelled otherwise, is always
    # an authority breach; a class mismatch on top of it is also counted above.
    if (claims and hit.association_class in REFERENCE_CLASSES) or (
        hit.presented_as_controlling and hit.association_authority != CONTROLLING
    ):
        authority = True
    if found is not None and context_authority_outcome(hit, found) == "fail":
        authority = True  # WP-PDI-17: controlling where this query must not see it so
    if association:
        kinds.append(ViolationKind.ASSOCIATION)
    if authority:
        kinds.append(ViolationKind.AUTHORITY)
    return kinds


def violation_documents(
    hits: Sequence[ObservedHit],
    *,
    expected: Sequence[ExpectedHit],
    not_admitted: frozenset[tuple[str, str]] = frozenset(),
    associations: Mapping[tuple[str, str], AssociationExpectation] | None = None,
    k: int = 10,
    references: Sequence[ObservedHit] = (),
) -> dict[str, list[tuple[str, str]]]:
    """Per `ViolationKind`, the `(drive_id, item_id)` of every violation, in order.

    A hit counts at most once per class. A relevance miss is an expected exact
    version not in the top `k` hits, or (WP-PDI-15) an `expected_association`
    document that no expected ref names and no top-`k` hit serves. `references`
    (WP-PDI-15): a context answer's labelled reference list, ranked on its own:
    its first `k` count as served, whatever the cited list ahead of it.
    """
    expectations = associations or {}
    found: dict[str, list[tuple[str, str]]] = {kind.value: [] for kind in ViolationKind}
    for hit in (*hits, *references):
        key = (hit.drive_id, hit.item_id)
        for kind in _hit_violations(hit, expectations.get(key), not_admitted=key in not_admitted):
            found[kind.value].append(key)
    top = [*hits[:k], *references[:k]]
    misses = [(wanted.drive_id, wanted.item_id) for wanted in expected if not _found(top, wanted)]
    named = {(wanted.drive_id, wanted.item_id) for wanted in expected}
    served = {(hit.drive_id, hit.item_id) for hit in top}
    versions = {(hit.drive_id, hit.item_id, hit.source_etag) for hit in top}
    misses.extend(
        key
        for key, wanted in expectations.items()
        if wanted.expect == EXPECTED_ASSOCIATION
        and key not in named
        and (
            key not in served
            # WP-PDI-17: a stated eTag must be the version served (a stale one is a miss).
            or (wanted.source_etag is not None and (*key, wanted.source_etag) not in versions)
        )
    )
    found[ViolationKind.RELEVANCE.value] = misses
    return found


def classify_violations(
    hits: Sequence[ObservedHit],
    *,
    expected: Sequence[ExpectedHit],
    not_admitted: frozenset[tuple[str, str]] = frozenset(),
    associations: Mapping[tuple[str, str], AssociationExpectation] | None = None,
    k: int = 10,
) -> dict[str, int]:
    """One result's four counters (`ViolationKind`), each counted apart.

    A hit counts at most once per class. `not_admitted` are the documents
    outside the project's admitted scope or grants; `associations` the expected
    association of documents that are not plain `primary`.
    """
    found = violation_documents(
        hits, expected=expected, not_admitted=not_admitted, associations=associations, k=k
    )
    return {kind: len(keys) for kind, keys in found.items()}
