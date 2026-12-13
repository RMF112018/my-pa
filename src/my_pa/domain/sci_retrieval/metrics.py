"""SCI-R042: exact benchmark calculators over frozen labeled retrieval cases.

A `LabeledCase` is one frozen case run by one method (`exact`, `lexical`,
`vector`, `hybrid` or `relationship`): its graded relevance labels, the
ranked source ids the method returned, the ids the principal was authorized
to see, whether abstention was expected and whether the method abstained,
whether an eligible corpus existed, and caller-measured integer latency
(milliseconds) and cost (caller units). This module measures nothing itself.

Every number is exact; no float is used anywhere.

* recall@k (default k = 20): `|relevant in top k| / |relevant|`, a `Fraction`.
* nDCG@k: linear gain (the grade, an integer >= 1; binary relevance is grade
  1), discount `1 / log2(rank + 1)`. The logarithm is irrational, so the
  discount uses a deterministic integer-scaled log table: `log2_fixed(n)` is
  `log2(n)` truncated to 64 fractional bits, computed by integer
  square-and-compare with 128 working bits; the discount is the exact
  `Fraction(2**64, log2_fixed(rank + 1))`. Ranks whose `rank + 1` is a power
  of two (1, 3, 7, 15) get exact discounts (1, 1/2, 1/3, 1/4). nDCG is the
  exact ratio of the two resulting rationals and is reported as a decimal
  string with 6 places, rounded half-even by integer arithmetic. The table
  error (below 2**-60 relative) cannot move a 6-place result except at an
  exact rounding boundary.
* abstention accuracy: the share of eligible-corpus cases where the method
  abstained exactly when abstention was expected.
* authorization violations: returned ids outside the authorized set, counted
  over every case; a benchmark passes only when this is 0.
* missing eligible corpus: such cases are listed separately and excluded from
  recall, nDCG and abstention, never scored as a miss.
* latency p50/p95: nearest rank (`ceil(p * n / 100)`-th smallest); cost is a
  total. Both are caller-supplied integers, aggregated only.

Rollups are reported overall and per method, in the fixed method order.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from typing import Final

from my_pa.domain.schedule.canonical import canonical_json_bytes

__all__ = [
    "CASES_DIGEST_PREFIX",
    "DEFAULT_K",
    "BenchMethod",
    "BenchmarkReport",
    "LabeledCase",
    "MetricsInputError",
    "Rollup",
    "cases_digest",
    "decimal6",
    "discount",
    "evaluate",
    "log2_fixed",
    "ndcg_at_k",
    "nearest_rank",
    "parse_case",
    "recall_at_k",
]

DEFAULT_K: Final = 20
CASES_DIGEST_PREFIX: Final = b"sci-retrieval-benchmark-cases-v1\n"
LOG_BITS: Final = 64
_WORK_BITS: Final = 128
_KEY: Final = re.compile(r"\A[A-Za-z0-9_.:/-]{1,64}\Z")
_MAX_GRADE: Final = 3
_MAX_LIST: Final = 1_000


class BenchMethod(StrEnum):
    EXACT = "exact"
    LEXICAL = "lexical"
    VECTOR = "vector"
    HYBRID = "hybrid"
    RELATIONSHIP = "relationship"


class MetricsInputError(ValueError):
    def __init__(self, code: str, path: str) -> None:
        super().__init__(f"{code}: {path}")
        self.code = code
        self.path = path


# --- exact arithmetic --------------------------------------------------------------------


def log2_fixed(n: int) -> int:
    """`floor`-truncated `log2(n) * 2**64` for an integer `n >= 1`, integer arithmetic only."""
    if type(n) is not int or n < 1:
        raise MetricsInputError("log_argument_invalid", "n")
    power = n.bit_length() - 1
    result = power << LOG_BITS
    one = 1 << _WORK_BITS
    y = (n << _WORK_BITS) >> power  # n / 2**power in [1, 2), scaled by 2**128
    for bit in range(LOG_BITS - 1, -1, -1):
        y = (y * y) >> _WORK_BITS
        if y >= 2 * one:
            y >>= 1
            result |= 1 << bit
    return result


def discount(rank: int) -> Fraction:
    """The nDCG discount `1 / log2(rank + 1)` from the integer-scaled log table."""
    if type(rank) is not int or rank < 1:
        raise MetricsInputError("rank_invalid", "rank")
    return Fraction(1 << LOG_BITS, log2_fixed(rank + 1))


def decimal6(value: Fraction) -> str:
    """A non-negative `Fraction` as a 6-place decimal string, rounded half-even."""
    if value < 0:
        raise MetricsInputError("value_negative", "value")
    quotient, remainder = divmod(value.numerator * 10**6, value.denominator)
    twice = 2 * remainder
    if twice > value.denominator or (twice == value.denominator and quotient % 2 == 1):
        quotient += 1
    whole, part = divmod(quotient, 10**6)
    return f"{whole}.{part:06d}"


def _mean(values: list[Fraction]) -> Fraction | None:
    if not values:
        return None
    total = sum(values, Fraction(0))
    return Fraction(total.numerator, total.denominator * len(values))


def nearest_rank(values: Iterable[int], percent: int) -> int | None:
    """The nearest-rank percentile: the `ceil(percent * n / 100)`-th smallest value."""
    ordered = sorted(values)
    if not ordered:
        return None
    if type(percent) is not int or not 1 <= percent <= 100:
        raise MetricsInputError("percent_invalid", "percent")
    position = -((-percent * len(ordered)) // 100)
    return ordered[position - 1]


# --- cases -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LabeledCase:
    case_id: str
    method: BenchMethod
    relevant: Mapping[str, int]
    retrieved: tuple[str, ...]
    authorized: frozenset[str]
    expect_abstain: bool
    abstained: bool
    eligible_corpus: bool
    latency_ms: int
    cost: int

    def canonical(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "method": self.method.value,
            "relevant": dict(sorted(self.relevant.items())),
            "retrieved": list(self.retrieved),
            "authorized": sorted(self.authorized),
            "expect_abstain": self.expect_abstain,
            "abstained": self.abstained,
            "eligible_corpus": self.eligible_corpus,
            "latency_ms": self.latency_ms,
            "cost": self.cost,
        }


def _mapping(value: object, path: str, keys: frozenset[str]) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise MetricsInputError("object_expected", path)
    found = set(value)
    if not all(isinstance(key, str) for key in found):
        raise MetricsInputError("key_unknown", path)
    if found - keys:
        raise MetricsInputError("key_unknown", f"{path}.{sorted(found - keys)[0]}")
    if keys - found:
        raise MetricsInputError("key_missing", f"{path}.{sorted(keys - found)[0]}")
    return dict(value)


def _key(value: object, path: str) -> str:
    if not isinstance(value, str) or _KEY.fullmatch(value) is None:
        raise MetricsInputError("key_invalid", path)
    return value


def _keys(value: object, path: str) -> tuple[str, ...]:
    if not isinstance(value, list | tuple) or len(value) > _MAX_LIST:
        raise MetricsInputError("list_expected", path)
    found = tuple(_key(item, f"{path}[{index}]") for index, item in enumerate(value))
    if len(set(found)) != len(found):
        raise MetricsInputError("id_duplicate", path)
    return found


def _bool(value: object, path: str) -> bool:
    if type(value) is not bool:
        raise MetricsInputError("bool_expected", path)
    return value


def _count(value: object, path: str) -> int:
    if type(value) is not int or value < 0:
        raise MetricsInputError("count_invalid", path)
    return value


def _relevant(value: object, path: str) -> dict[str, int]:
    if not isinstance(value, list | tuple) or len(value) > _MAX_LIST:
        raise MetricsInputError("list_expected", path)
    labels: dict[str, int] = {}
    for index, entry in enumerate(value):
        where = f"{path}[{index}]"
        fields = _mapping(entry, where, frozenset({"source_id", "grade"}))
        source = _key(fields["source_id"], f"{where}.source_id")
        grade = fields["grade"]
        if type(grade) is not int or not 1 <= grade <= _MAX_GRADE:
            raise MetricsInputError("grade_invalid", f"{where}.grade")
        if source in labels:
            raise MetricsInputError("id_duplicate", f"{where}.source_id")
        labels[source] = grade
    return labels


_CASE_KEYS: Final = frozenset(
    {
        "case_id",
        "method",
        "relevant",
        "retrieved",
        "authorized",
        "expect_abstain",
        "abstained",
        "eligible_corpus",
        "latency_ms",
        "cost",
    }
)


def parse_case(document: object) -> LabeledCase:
    """Strictly parse one frozen labeled case."""
    fields = _mapping(document, "case", _CASE_KEYS)
    method = fields["method"]
    if not isinstance(method, str) or method not in BenchMethod._value2member_map_:
        raise MetricsInputError("token_unknown", "case.method")
    relevant = _relevant(fields["relevant"], "case.relevant")
    retrieved = _keys(fields["retrieved"], "case.retrieved")
    expect_abstain = _bool(fields["expect_abstain"], "case.expect_abstain")
    abstained = _bool(fields["abstained"], "case.abstained")
    eligible = _bool(fields["eligible_corpus"], "case.eligible_corpus")
    if abstained and retrieved:
        raise MetricsInputError("abstained_with_results", "case.retrieved")
    if expect_abstain and relevant:
        raise MetricsInputError("abstain_with_relevant", "case.relevant")
    if not expect_abstain and eligible and not relevant:
        raise MetricsInputError("relevant_missing", "case.relevant")
    return LabeledCase(
        case_id=_key(fields["case_id"], "case.case_id"),
        method=BenchMethod(method),
        relevant=relevant,
        retrieved=retrieved,
        authorized=frozenset(_keys(fields["authorized"], "case.authorized")),
        expect_abstain=expect_abstain,
        abstained=abstained,
        eligible_corpus=eligible,
        latency_ms=_count(fields["latency_ms"], "case.latency_ms"),
        cost=_count(fields["cost"], "case.cost"),
    )


def cases_digest(cases: Iterable[LabeledCase]) -> str:
    """Order-independent digest of a frozen case set."""
    ordered = sorted(
        (case.canonical() for case in cases),
        key=lambda item: (str(item["case_id"]), str(item["method"])),
    )
    return hashlib.sha256(CASES_DIGEST_PREFIX + canonical_json_bytes(ordered)).hexdigest()


# --- metrics -----------------------------------------------------------------------------


def _check_k(k: int) -> None:
    if type(k) is not int or k < 1:
        raise MetricsInputError("k_invalid", "k")


def recall_at_k(case: LabeledCase, k: int = DEFAULT_K) -> Fraction | None:
    """`None` when the case has no relevant label (nothing to recall)."""
    _check_k(k)
    if not case.relevant:
        return None
    hits = sum(1 for source in case.retrieved[:k] if source in case.relevant)
    return Fraction(hits, len(case.relevant))


def _dcg(grades: Iterable[int]) -> Fraction:
    return sum(
        (grade * discount(rank) for rank, grade in enumerate(grades, start=1) if grade),
        Fraction(0),
    )


def ndcg_at_k(case: LabeledCase, k: int = DEFAULT_K) -> Fraction | None:
    """Exact ratio over the log table; `None` when the case has no relevant label."""
    _check_k(k)
    if not case.relevant:
        return None
    gained = _dcg(case.relevant.get(source, 0) for source in case.retrieved[:k])
    ideal = _dcg(sorted(case.relevant.values(), reverse=True)[:k])
    return Fraction(gained.numerator * ideal.denominator, gained.denominator * ideal.numerator)


@dataclass(frozen=True, slots=True)
class Rollup:
    method: str
    cases: int
    scored_cases: int
    recall: Fraction | None
    ndcg: Fraction | None
    abstention_accuracy: Fraction | None
    authorization_violations: int
    latency_p50: int | None
    latency_p95: int | None
    cost_total: int
    missing_corpus_cases: tuple[str, ...]

    def canonical(self) -> dict[str, object]:
        def text(value: Fraction | None) -> str | None:
            return None if value is None else decimal6(value)

        return {
            "method": self.method,
            "cases": self.cases,
            "scored_cases": self.scored_cases,
            "recall": text(self.recall),
            "ndcg": text(self.ndcg),
            "abstention_accuracy": text(self.abstention_accuracy),
            "authorization_violations": self.authorization_violations,
            "latency_p50": self.latency_p50,
            "latency_p95": self.latency_p95,
            "cost_total": self.cost_total,
            "missing_corpus_cases": list(self.missing_corpus_cases),
        }


def _rollup(name: str, cases: list[LabeledCase], k: int) -> Rollup:
    eligible = [case for case in cases if case.eligible_corpus]
    recalls = [value for case in eligible if (value := recall_at_k(case, k)) is not None]
    ndcgs = [value for case in eligible if (value := ndcg_at_k(case, k)) is not None]
    correct = sum(1 for case in eligible if case.abstained == case.expect_abstain)
    return Rollup(
        method=name,
        cases=len(cases),
        scored_cases=len(recalls),
        recall=_mean(recalls),
        ndcg=_mean(ndcgs),
        abstention_accuracy=Fraction(correct, len(eligible)) if eligible else None,
        authorization_violations=sum(
            1 for case in cases for source in case.retrieved if source not in case.authorized
        ),
        latency_p50=nearest_rank((case.latency_ms for case in cases), 50),
        latency_p95=nearest_rank((case.latency_ms for case in cases), 95),
        cost_total=sum(case.cost for case in cases),
        missing_corpus_cases=tuple(
            sorted(case.case_id for case in cases if not case.eligible_corpus)
        ),
    )


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    k: int
    cases_digest: str
    overall: Rollup
    by_method: tuple[Rollup, ...]

    @property
    def passed_authorization(self) -> bool:
        return self.overall.authorization_violations == 0

    def canonical(self) -> dict[str, object]:
        return {
            "k": self.k,
            "cases_digest": self.cases_digest,
            "passed_authorization": self.passed_authorization,
            "overall": self.overall.canonical(),
            "by_method": [rollup.canonical() for rollup in self.by_method],
        }


def evaluate(cases: Iterable[LabeledCase], k: int = DEFAULT_K) -> BenchmarkReport:
    """Overall and per-method rollups of a frozen case set."""
    _check_k(k)
    pool = list(cases)
    if not all(isinstance(case, LabeledCase) for case in pool):
        raise MetricsInputError("case_invalid", "cases")
    keys = [(case.case_id, case.method) for case in pool]
    if len(set(keys)) != len(keys):
        raise MetricsInputError("case_duplicate", "cases")
    pool.sort(key=lambda case: (case.case_id, case.method.value))
    return BenchmarkReport(
        k=k,
        cases_digest=cases_digest(pool),
        overall=_rollup("all", pool, k),
        by_method=tuple(
            _rollup(method.value, [case for case in pool if case.method is method], k)
            for method in BenchMethod
            if any(case.method is method for case in pool)
        ),
    )
