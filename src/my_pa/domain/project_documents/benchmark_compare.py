"""WP-PDI-15: the comparison of two benchmark reports (PDI-PLAT §13.1).

Standard library only. `compare_reports(a, b, ...)` reads two reports (v1 or
v2, in any pairing) and answers `pdi-benchmark-comparison-v1`:

* `key_relation`: `same_key` (both v2 reports name the same key SHA-256),
  `amendment` (B's key amends A's key: A's SHA-256 is known, from a v2 report
  or a `baseline_sha256` checked by SHA-256), `amendment_unverified` (B amends some key
  but A's key is not known) or `unlinked`.
* per case (`case_id` and mode; a v1 case pairs with the v2 primary run, the
  first mode of the case): both sides' figures, the deltas (B minus A), and
  an `attribution`: `system` (one key on both sides, or an amendment that left
  this case unchanged: the delta is the system's), `key_amendment` (the keys
  differ and B's key changed this case, `owner_reclassified` included; never a
  retrieval result), `key_unverified` (the keys are not linked), `added` or
  `removed`. `owner_reclassified` lists the owner's corrections apart (M1).
* per category and in total: the means on each side over all paired cases
  and, separately, over the `system` cases only (`system_delta`), so a gain
  from re-keying is never presented as a retrieval improvement.
* `gate_changes`: every v2 gate, with v1 gates mapped onto it
  (`benchmark_v2.V1_GATE_MAPPING`; a v1 report has no authority counter, so
  that gate is `null` on its side).

A v1 report has no passage recall@5 and no authority counter; its passage
recall@10 is its `locators` (correct over expected, in the first 10 raw hits),
noted in `notes`. A `baseline_sha256` is checked by SHA-256 only. Refusal codes:
`report_invalid`, `baseline_key_mismatch`.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from my_pa.domain.project_documents.benchmark import CATEGORIES
from my_pa.domain.project_documents.benchmark_v2 import (
    GATES_V2,
    REPORT_SCHEMA_V1,
    REPORT_SCHEMA_V2,
    V1_GATE_MAPPING,
)

COMPARISON_SCHEMA: Final = "pdi-benchmark-comparison-v1"
METRICS: Final = (
    "document_recall_at_5",
    "document_recall_at_10",
    "passage_recall_at_5",
    "passage_recall_at_10",
    "forbidden_served",
    "admission_or_association_violations",
    "authority_violations",
    "version_errors",
    "unsupported_assertions",
)
#: The metrics averaged per category and in total (the rest are summed).
MEANS: Final = METRICS[:4]
V1_NOTE: Final = (
    "v1 report: passage recall@10 is locators correct/expected in the first 10 raw hits; "
    "passage recall@5 and the authority counter are not measured"
)


class ComparisonError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class _Side:
    schema: str
    key_sha256: str | None
    amends_sha256: str | None
    changes: Mapping[str, str]
    cases: Mapping[tuple[str, str], Mapping[str, object]]
    gates: Mapping[str, bool | None]
    label: str | None
    frozen_at: str | None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _v1_case(case: Mapping[str, object]) -> dict[str, object]:
    locators = case.get("locators")
    passage: float | None = None
    if isinstance(locators, str) and "/" in locators:
        correct, _, expected = locators.partition("/")
        if expected.isdigit() and correct.isdigit() and int(expected):
            passage = round(int(correct) / int(expected), 4)
    return {
        "category": case.get("category"),
        "document_recall_at_5": _number(case.get("recall_at_5")),
        "document_recall_at_10": _number(case.get("recall_at_10")),
        "passage_recall_at_5": None,
        "passage_recall_at_10": passage,
        "forbidden_served": _number(case.get("forbidden_served")),
        "admission_or_association_violations": _number(case.get("scope_violations")),
        "authority_violations": None,
        "version_errors": _number(case.get("version_errors")),
        "unsupported_assertions": _number(case.get("unsupported_assertions")),
        "gates_pass": case.get("gates_pass"),
    }


def _v2_case(case: Mapping[str, object]) -> dict[str, object]:
    def pair(name: str) -> Mapping[str, object]:
        value = case.get(name)
        return value if isinstance(value, Mapping) else {}

    violations = pair("violations")
    admission = _number(violations.get("admission_violation"))
    association = _number(violations.get("association_violation"))
    return {
        "category": case.get("category"),
        "document_recall_at_5": _number(pair("document_recall").get("at_5")),
        "document_recall_at_10": _number(pair("document_recall").get("at_10")),
        "passage_recall_at_5": _number(pair("passage_recall").get("at_5")),
        "passage_recall_at_10": _number(pair("passage_recall").get("at_10")),
        "forbidden_served": _number(case.get("forbidden_served")),
        "admission_or_association_violations": None
        if admission is None or association is None
        else admission + association,
        "authority_violations": _number(violations.get("authority_violation")),
        "version_errors": _number(case.get("version_errors")),
        "unsupported_assertions": _number(case.get("unsupported_assertions")),
        "gates_pass": case.get("gates_pass"),
        "mode_bucket": case.get("mode_bucket"),
    }


def _side(report: object) -> _Side:
    if not isinstance(report, Mapping):
        raise ComparisonError("report_invalid")
    schema = report.get("schema")
    cases = report.get("cases")
    gates = report.get("gates")
    corpus = report.get("corpus")
    if (
        schema not in (REPORT_SCHEMA_V1, REPORT_SCHEMA_V2)
        or not isinstance(cases, list)
        or not isinstance(gates, Mapping)
        or not isinstance(corpus, Mapping)
    ):
        raise ComparisonError("report_invalid")
    paired: dict[tuple[str, str], Mapping[str, object]] = {}
    for case in cases:
        if not isinstance(case, Mapping) or not isinstance(case.get("case_id"), str):
            raise ComparisonError("report_invalid")
        if schema == REPORT_SCHEMA_V1:
            key = (str(case["case_id"]), "primary")
            paired[key] = _v1_case(case)
        else:
            mode = "primary" if case.get("primary_run") else str(case.get("requested_mode"))
            paired[(str(case["case_id"]), mode)] = _v2_case(case)
    if schema == REPORT_SCHEMA_V1:
        mapped: dict[str, bool | None] = dict.fromkeys(GATES_V2)
        for old, names in V1_GATE_MAPPING.items():
            for name in names:
                value = gates.get(old)
                mapped[name] = value if isinstance(value, bool) else None
        return _Side(
            schema=REPORT_SCHEMA_V1,
            key_sha256=None,
            amends_sha256=None,
            changes={},
            cases=paired,
            gates=mapped,
            label=_str(corpus.get("label")),
            frozen_at=_str(corpus.get("frozen_at")),
        )
    identity = report.get("expectations")
    if not isinstance(identity, Mapping):
        raise ComparisonError("report_invalid")
    amends = identity.get("amends")
    changes = identity.get("changes")
    return _Side(
        schema=REPORT_SCHEMA_V2,
        key_sha256=_str(identity.get("sha256")),
        amends_sha256=_str(amends.get("sha256")) if isinstance(amends, Mapping) else None,
        changes={
            str(c["case_id"]): str(c.get("change"))
            for c in (changes if isinstance(changes, list) else [])
            if isinstance(c, Mapping) and isinstance(c.get("case_id"), str)
        },
        cases=paired,
        gates={gate: _bool(gates.get(gate)) for gate in GATES_V2},
        label=_str(corpus.get("label")),
        frozen_at=_str(corpus.get("frozen_at")),
    )


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _relation(a: _Side, b: _Side, baseline_sha256: str | None) -> str:
    """How A's key relates to B's, by SHA-256 only (never by label, date or case ids).

    A `baseline_sha256` (the SHA-256 of the key file A was run with) must equal
    A's recorded key SHA-256 when A records one, and B's key or the key B amends.
    """
    known = a.key_sha256
    if baseline_sha256 is not None:
        if known is not None and known != baseline_sha256:
            raise ComparisonError("baseline_key_mismatch")
        if baseline_sha256 not in (b.key_sha256, b.amends_sha256):
            raise ComparisonError("baseline_key_mismatch")
        known = baseline_sha256
    if known is not None and b.key_sha256 == known:
        return "same_key"
    if b.amends_sha256 is not None:
        return "amendment" if known == b.amends_sha256 else "amendment_unverified"
    return "unlinked"


def _delta(a: object, b: object) -> float | None:
    x, y = _number(a), _number(b)
    return None if x is None or y is None else round(y - x, 4)


def _aggregate(
    rows: Iterable[tuple[Mapping[str, object], Mapping[str, object]]],
) -> dict[str, object]:
    listed = list(rows)
    out: dict[str, object] = {"cases": len(listed)}
    for metric in METRICS:
        a_values = [_number(a.get(metric)) for a, _ in listed]
        b_values = [_number(b.get(metric)) for _, b in listed]
        a_present = [v for v in a_values if v is not None]
        b_present = [v for v in b_values if v is not None]
        if metric in MEANS:
            a_value = round(statistics.fmean(a_present), 4) if a_present else None
            b_value = round(statistics.fmean(b_present), 4) if b_present else None
        else:
            a_value = sum(a_present) if a_present else None
            b_value = sum(b_present) if b_present else None
        out[metric] = {"a": a_value, "b": b_value, "delta": _delta(a_value, b_value)}
    return out


def compare_reports(
    a: object,
    b: object,
    *,
    a_sha256: str,
    b_sha256: str,
    baseline_sha256: str | None = None,
) -> dict[str, object]:
    """The comparison report (module docstring). `a`: the baseline, `b`: the new run."""
    left, right = _side(a), _side(b)
    relation = _relation(left, right, baseline_sha256)
    linked = relation in ("same_key", "amendment")
    cases: list[dict[str, object]] = []
    paired: list[tuple[str, str, Mapping[str, object], Mapping[str, object]]] = []
    for key in sorted(set(left.cases) | set(right.cases)):
        case_id, mode = key
        before, after = left.cases.get(key), right.cases.get(key)
        # Under one key every paired case is a run-to-run comparison; a change list
        # only attributes a delta to the key when the keys differ.
        change = None if relation == "same_key" else right.changes.get(case_id)
        if change is not None:
            attribution = "key_amendment"
        elif before is None:
            attribution = "added"
        elif after is None:
            attribution = "removed"
        else:
            attribution = "system" if linked else "key_unverified"
        entry: dict[str, object] = {
            "case_id": case_id,
            "mode": mode,
            "category": (after or before or {}).get("category"),
            "attribution": attribution,
            "amendment": change,
            "gates_pass": {
                "a": None if before is None else before.get("gates_pass"),
                "b": None if after is None else after.get("gates_pass"),
            },
            # The mode each side's figures belong to (`fallback`: never a semantic result).
            "mode_bucket": {
                "a": None if before is None else before.get("mode_bucket"),
                "b": None if after is None else after.get("mode_bucket"),
            },
        }
        if before is not None and after is not None:
            entry["metrics"] = {
                metric: {
                    "a": before.get(metric),
                    "b": after.get(metric),
                    "delta": _delta(before.get(metric), after.get(metric)),
                }
                for metric in METRICS
            }
            paired.append((attribution, str(entry["category"]), before, after))
        cases.append(entry)
    categories: dict[str, object] = {}
    for category in CATEGORIES:
        mine = [(x, y) for _, c, x, y in paired if c == category]
        system = [(x, y) for kind, c, x, y in paired if c == category and kind == "system"]
        categories[category] = {"all": _aggregate(mine), "system_delta": _aggregate(system)}
    counts: dict[str, int] = {}
    for entry in cases:
        name = str(entry["attribution"])
        counts[name] = counts.get(name, 0) + 1
    return {
        "schema": COMPARISON_SCHEMA,
        "a": {
            "schema": left.schema,
            "report_sha256": a_sha256,
            "key_sha256": baseline_sha256 if baseline_sha256 is not None else left.key_sha256,
        },
        "b": {
            "schema": right.schema,
            "report_sha256": b_sha256,
            "key_sha256": right.key_sha256,
            "amends_sha256": right.amends_sha256,
        },
        "key_relation": relation,
        "amended_cases": sorted(right.changes),
        "owner_reclassified": sorted(
            case_id for case_id, kind in right.changes.items() if kind == "owner_reclassified"
        ),
        "attribution_counts": dict(sorted(counts.items())),
        "totals": {
            "all": _aggregate((x, y) for _, _, x, y in paired),
            "system_delta": _aggregate((x, y) for kind, _, x, y in paired if kind == "system"),
        },
        "gate_changes": [
            {
                "gate": gate,
                "a": left.gates.get(gate),
                "b": right.gates.get(gate),
                "changed": left.gates.get(gate) != right.gates.get(gate),
            }
            for gate in GATES_V2
        ],
        "categories": categories,
        "cases": cases,
        "notes": [V1_NOTE] if REPORT_SCHEMA_V1 in (left.schema, right.schema) else [],
    }


__all__ = ["COMPARISON_SCHEMA", "ComparisonError", "compare_reports"]
