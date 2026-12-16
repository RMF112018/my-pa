"""WP-PDI-17: benchmark harness v2.1, scoring, qualification, pinning and receipts (PDI-PLAT §13.1).

Standard library only (plus the v1 and v2 modules). Nothing here touches a
database, a clock or a model. v1 and v2 keys load and score exactly as before;
a `pdi-benchmark-expectations-v2.1` key (`benchmark_v2.load_key`) is scored
into `pdi-benchmark-report-v2.1`, the v2 report extended additively:

* **Association assertions (H01, H02).** `if_served_must_be` (optional if
  served: wherever it appears, exactly its class, authority, label and evidence
  role; never controlling, never subject evidence when its role is reference)
  and, on any serving expectation, an exact `source_etag`, provenance
  (`record_id`, `decided_by`), `authority_qualifier`, `evidence_role`,
  `other_projects` and `context_authority`, each checked and counted on its
  own (`benchmark.assertion_failures`). A contextual authority the system does
  not expose is `not_evaluable`, never passed; a key can require it.
* **Separate streams (H07).** Subject recall (expected bindings and subject
  associations, credited only in a subject position: a context answer's cited
  list, a search hit served as subject), labelled-reference recall (reference
  bindings and associations, credited only in a reference position and only
  when served exactly as expected) and authority leakage (non-controlling
  documents served that claim control or are used as subject), each with its
  own denominator. A located binding is credited only at its passage.
* **Qualification (H03, H06).** `qualified` is false on any failed gate, a
  required regression kind and polarity without a completed run, a missed
  positive or served negative regression, a requested or thresholded mode
  that is unqualified (no genuine run, a threshold missed, a genuine run
  failing its gates; a fallback never counts), a required contextual authority
  that cannot be evaluated, an unrecorded commit or a corpus drift.
* **Pinning (H05).** The run record holds the commit, start and end times, the
  pins at start (publications, admissions, an association-decision digest, the
  semantic generation and the ranking digest), how many observations were
  re-checked, and the drift that aborted the run (`corpus_drift`), if any.
  `validation_receipt` is the validator transcript, hashed into the report.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Final

from my_pa.domain.project_documents.benchmark import (
    ASSERTIONS,
    CITED,
    CONTROLLING,
    EXPECTED_ASSOCIATION,
    IF_SERVED_MUST_BE,
    MODES,
    MUST_NOT_BE_CONTROLLING,
    NOT_CONTROLLING,
    REFERENCE,
    REFERENCE_CLASSES,
    SUBJECT,
    AssociationExpectation,
    BenchmarkFormatError,
    Observation,
    ObservedHit,
    ViolationKind,
    _claims_control,
    _hit_violations,
    assertion_failures,
    context_authority_outcome,
)
from my_pa.domain.project_documents.benchmark_v2 import (
    ADDED,
    DEFAULT_GENUINE_SHARE,
    OWNER_REQUALIFIED,
    POLARITIES,
    REGRESSION_KINDS,
    THRESHOLD_FLOORS,
    AmendmentError,
    Evidence,
    Key,
    KeyCase,
    RunScore,
    effective_thresholds,
    evidence_of,
    load_key,
    percentile,
    score_run,
    sha256_of,
    summarize_v2,
    validate_amendment,
)

REPORT_SCHEMA_V21: Final = "pdi-benchmark-report-v2.1"
RECEIPT_SCHEMA: Final = "pdi-benchmark-validation-receipt-v1"
CORPUS_DRIFT: Final = "corpus_drift"
#: What a run pins at its start and re-reads after every observation.
PIN_KINDS: Final = (
    "index",
    "enrichment",
    "content",
    "index_admission",
    "enrichment_admission",
    "content_admission",
    "index_enabled",
    "enrichment_enabled",
    "content_enabled",
    "registration",
    "presence",
    "served",
    "native",
    "relations",
    "associations",
    "semantic_enabled",
    "semantic",
    "semantic_readiness",
    "ranking",
)
#: The cohorts a v2.1 report keeps apart (`cohort_of`).
COHORTS: Final = ("inherited_unchanged", "amended", OWNER_REQUALIFIED, "added")

type Doc = tuple[str, str]
#: `(drive_id, item_id, source_etag or None, locator or None)`: one expected binding.
type Binding = tuple[str, str, str | None, str | None]


def ranking_digest(described: Mapping[str, object]) -> str:
    """The digest of a ranking description (its rules, parameters and lexicon version),
    as the reads compute it for a cursor."""
    encoded = json.dumps(described, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def association_digest(records: Sequence[tuple[str | None, ...]]) -> str:
    """The digest of a project's live association heads `(record_id, supersedes,
    *authority_scope)` (WP-PDI-18: the scope areas follow; an unscoped head is the
    WP-PDI-17 pair, so its digest is unchanged).

    Records are append-only: a decision, a supersession or a revocation adds a
    record, so any change to what applies changes this digest.
    """
    encoded = json.dumps(sorted(records, key=lambda r: (r[0] or "", r[1] or "")))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def pin_drift(start: Mapping[str, str | None], now: Mapping[str, str | None]) -> list[str]:
    """The pinned kinds whose value differs (both directions: changed, added or gone)."""
    return sorted(kind for kind in set(start) | set(now) if start.get(kind) != now.get(kind))


# --- per-run extras --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Stream:
    """One recall stream of one run: its bindings and those credited within 5 and 10."""

    wanted: frozenset[Binding]
    found_at_5: frozenset[Binding]
    found_at_10: frozenset[Binding]

    def recall(self, k: int) -> float | None:
        found = self.found_at_5 if k == 5 else self.found_at_10
        if not self.wanted:
            return None
        return round(min(1.0, len(found) / min(len(self.wanted), k)), 4)


@dataclass(frozen=True, slots=True)
class RunExtras:
    """The v2.1 figures of one run, beside its v2 `RunScore`."""

    bindings_expected: int
    subject: Stream
    reference: Stream
    served_non_controlling: frozenset[Doc]
    leaked: frozenset[Doc]
    #: Per assertion name: (checked, failed), one per served hit it applied to.
    assertions: Mapping[str, tuple[int, int]]
    #: `pass`, `fail`, `not_evaluable`, `required_not_evaluable` and
    #: `required_unevaluated` (a required assertion whose document was never served),
    #: `not_served` (a `not_controlling` assertion on a document never served).
    context_authority: Mapping[str, int]
    no_answer: bool
    ranking_digest: str | None


def _checked(expected: AssociationExpectation) -> tuple[str, ...]:
    """The assertions `assertion_failures` checks for `expected`."""
    names: list[str] = []
    full = expected.expect == IF_SERVED_MUST_BE
    if full:
        names += ["association_class", "authority", "label"]
    if expected.evidence_role is not None:
        names.append("evidence_role")
    if expected.source_etag is not None:
        names.append("source_etag")
    if expected.record_id is not None or expected.decided_by is not None:
        names.append("provenance")
    if expected.asserts_qualifier:
        names.append("authority_qualifier")
    if expected.other_projects is not None:
        names.append("other_projects")
    if (full or expected.v21 or expected.evidence_role is not None) and expected.reference_role:
        names.append("subject_use")
    if full:
        names.append("controlling")
    return tuple(names)


def _passages(hits: Sequence[ObservedHit], k: int) -> list[ObservedHit]:
    """The first `k` passage ranks (hits de-duplicated by version and locator)."""
    seen: set[tuple[str, str, str | None, str | None]] = set()
    ranked: list[ObservedHit] = []
    for hit in hits:
        key = (hit.drive_id, hit.item_id, hit.source_etag, hit.locator)
        if key not in seen:
            seen.add(key)
            ranked.append(hit)
    return ranked[:k]


def _positions(
    surface: str, seen: Observation, k: int
) -> tuple[list[ObservedHit], list[ObservedHit]]:
    """`(subject positions, reference positions)` within the first `k` ranks.

    A context answer's cited list is its subject list and its `reference_evidence`
    its reference list, each ranked on its own; a search surface has one list,
    split by the evidence role each hit was served with.
    """
    if surface == "context":
        return _passages(seen.hits, k), _passages(seen.references, k)
    top = _passages(seen.hits, k)
    return (
        [hit for hit in top if hit.evidence_role != REFERENCE],
        [hit for hit in top if hit.evidence_role == REFERENCE],
    )


def _non_controlling(found: AssociationExpectation | None, hit: ObservedHit) -> bool:
    if found is None:
        return hit.association_class in REFERENCE_CLASSES
    if found.expect in (MUST_NOT_BE_CONTROLLING, IF_SERVED_MUST_BE):
        return True
    return found.expect == EXPECTED_ASSOCIATION and found.expected_authority != CONTROLLING


def _reference_role(found: AssociationExpectation | None, hit: ObservedHit) -> bool:
    if found is not None and found.expect in (EXPECTED_ASSOCIATION, IF_SERVED_MUST_BE):
        return found.reference_role
    return hit.association_class in REFERENCE_CLASSES


def score_run_v21(
    key_case: KeyCase, mode: str, seen: Observation, *, amended: str | None
) -> tuple[RunScore, RunExtras]:
    """One run's v2 figures and its v2.1 extras (module docstring)."""
    run = score_run(key_case, mode, seen, amended=amended)
    case = key_case.case
    associations = {(a.drive_id, a.item_id): a for a in key_case.associations}
    reference_docs = {
        doc
        for doc, a in associations.items()
        if a.expect in (EXPECTED_ASSOCIATION, IF_SERVED_MUST_BE) and a.reference_role
    }

    def credited(hit: ObservedHit, binding: Binding) -> bool:
        drive, item, etag, locator = binding
        if (hit.drive_id, hit.item_id) != (drive, item):
            return False
        if etag is not None and hit.source_etag != etag:
            return False
        if locator is not None and hit.locator != locator:
            return False
        found = associations.get((drive, item))
        # Credited only as expected: a served association must break none of its checks.
        return found is None or not _hit_violations(hit, found, not_admitted=False)

    subject_wanted: set[Binding] = set()
    reference_wanted: set[Binding] = set()
    for e in case.expected:
        binding: Binding = (e.drive_id, e.item_id, e.source_etag, e.locator)
        (reference_wanted if (e.drive_id, e.item_id) in reference_docs else subject_wanted).add(
            binding
        )
    named = {(e.drive_id, e.item_id) for e in case.expected}
    for doc, a in associations.items():
        if a.expect == EXPECTED_ASSOCIATION and doc not in named:
            binding = (*doc, a.source_etag, None)
            (reference_wanted if a.reference_role else subject_wanted).add(binding)

    def stream(wanted: set[Binding], index: int) -> Stream:
        found: dict[int, frozenset[Binding]] = {}
        for k in (5, 10):
            listed = _positions(case.surface, seen, k)[index]
            found[k] = frozenset(b for b in wanted if any(credited(h, b) for h in listed))
        return Stream(frozenset(wanted), found[5], found[10])

    served_nc: set[Doc] = set()
    leaked: set[Doc] = set()
    checks: dict[str, list[int]] = {name: [0, 0] for name in ASSERTIONS}
    context = {
        "pass": 0,
        "fail": 0,
        "not_evaluable": 0,
        "required_not_evaluable": 0,
        "required_unevaluated": 0,
        "not_served": 0,
    }
    observed: set[Doc] = set()
    for hit in (*seen.hits, *seen.references):
        doc = (hit.drive_id, hit.item_id)
        found = associations.get(doc)
        if found is not None:
            failed = set(assertion_failures(hit, found))
            for name in _checked(found):
                checks[name][0] += 1
                checks[name][1] += name in failed
            outcome = context_authority_outcome(hit, found)
            if outcome is not None:
                observed.add(doc)
                context[outcome] += 1
                if outcome == "not_evaluable" and found.context_authority_required:
                    context["required_not_evaluable"] += 1
        if not _non_controlling(found, hit):
            continue
        served_nc.add(doc)
        subject_use = _reference_role(found, hit) and (
            hit.evidence_role == SUBJECT or hit.listed == CITED
        )
        contextual = found is not None and context_authority_outcome(hit, found) == "fail"
        if _claims_control(hit) or subject_use or contextual:
            leaked.add(doc)
    # WP-PDI-18 corrective cycle 1 (B-4): a required context assertion whose
    # document this run never served was not evaluated, which is never a pass.
    # Corrective cycle 2: a `not_controlling` assertion is satisfied by a
    # document that is never served (it cannot be presented as controlling):
    # counted `not_served`, never a disqualifier.
    for doc, a in associations.items():
        if a.context_authority is None or doc in observed:
            continue
        if a.context_authority == NOT_CONTROLLING:
            context["not_served"] += 1
        elif a.context_authority_required:
            context["not_evaluable"] += 1
            context["required_unevaluated"] += 1
    if leaked:
        # Corrective cycle 1 (H01/H07): a non-controlling document (a reference class,
        # named by the key or not) used as subject evidence or presented as controlling
        # is an authority violation of this run.
        kind = ViolationKind.AUTHORITY.value
        violating = {**run.violating, kind: run.violating.get(kind, frozenset()) | leaked}
        run = replace(
            run,
            violating=violating,
            violations={**run.violations, kind: len(violating[kind])},
        )
    return run, RunExtras(
        bindings_expected=len(case.expected),
        subject=stream(subject_wanted, 0),
        reference=stream(reference_wanted, 1),
        served_non_controlling=frozenset(served_nc),
        leaked=frozenset(leaked),
        assertions={name: (c, f) for name, (c, f) in checks.items() if c},
        context_authority=context,
        no_answer=seen.error is None and not seen.hits and not seen.references,
        ranking_digest=seen.ranking_digest,
    )


# --- qualification ----------------------------------------------------------------------------


def _mean(values: Sequence[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return round(sum(present) / len(present), 4) if present else None


def _mode_block(
    mode: str,
    scored: Sequence[tuple[RunScore, RunExtras]],
    limits: Mapping[str, float | bool],
    readiness: str | None,
) -> dict[str, object]:
    """One requested mode: its eligible, genuine, fallback, error and no-answer runs, the
    metrics over genuine runs only, the thresholds it misses and its status."""
    eligible = [(r, x) for r, x in scored if r.mode == mode]
    genuine = [r for r, _ in eligible if r.bucket == mode]
    located = sum(len(r.located_hits) for r in genuine)
    correct = sum(len(r.located_correct) for r in genuine)
    metrics: dict[str, float | None] = {
        "min_genuine_share": round(len(genuine) / len(eligible), 4) if eligible else None,
        "min_document_recall_at_10": _mean([r.document_recall_at_10 for r in genuine]),
        "min_passage_recall_at_10": _mean([r.passage_recall_at_10 for r in genuine]),
        "min_locator_precision": round(correct / located, 4) if located else None,
        "max_p95_latency_ms": percentile([r.base.latency_ms for r in genuine], 95),
    }
    failed: list[str] = []
    for name, limit in sorted(limits.items()):
        if name == "require_semantic_ready":
            if limit and readiness != "ready":
                failed.append(name)
            continue
        value = metrics.get(name)
        floor = name in THRESHOLD_FLOORS
        if value is None:
            failed.append(name)  # no evidence never meets a threshold
        elif (value < float(limit)) if floor else (value > float(limit)):
            failed.append(name)
    gates_pass = all(r.gates_pass for r in genuine)
    return {
        "eligible_runs": len(eligible),
        "genuine_runs": len(genuine),
        "fallbacks": sum(1 for r, _ in eligible if r.bucket == "fallback"),
        "errors": sum(1 for r, _ in eligible if r.bucket == "error"),
        "no_answer": sum(1 for _, x in eligible if x.no_answer),
        "coverage": metrics["min_genuine_share"],
        "document_recall_at_10": metrics["min_document_recall_at_10"],
        "passage_recall_at_10": metrics["min_passage_recall_at_10"],
        "locator_precision": metrics["min_locator_precision"],
        "p95_latency_ms": metrics["max_p95_latency_ms"],
        "semantic_readiness": readiness,
        "thresholds": dict(limits),
        "failed_thresholds": failed,
        "genuine_gates_pass": gates_pass,
        "status": "qualified" if genuine and not failed and gates_pass else "unqualified",
    }


def qualify(
    key: Key,
    scored: Sequence[tuple[RunScore, RunExtras]],
    gates: Mapping[str, object],
    *,
    commit: str | None,
    drift: bool,
    readiness: str | None,
) -> dict[str, object]:
    """The overall verdict and its reasons (module docstring). Never `qualified`
    when any reason holds; an empty run list proves nothing."""
    reasons: list[str] = []
    if drift:
        reasons.append(CORPUS_DRIFT)
    if commit is None:
        reasons.append("commit_unrecorded")
    if not scored:
        reasons.append("no_runs")
    reasons += [f"gate_failed:{name}" for name, value in gates.items() if value is not True]
    covered: dict[str, int] = {}
    for run, _ in scored:
        if run.regression is not None and run.base.error is None:
            name = f"{run.regression.kind}:{run.regression.polarity}"
            covered[name] = covered.get(name, 0) + 1
    required = [f"{r.kind}:{r.polarity}" for r in key.required_regressions]
    reasons += [f"regression_missing:{name}" for name in required if name not in covered]
    for run, _ in scored:
        if run.regression is not None and not run.regression_pass:
            what = "missed" if run.regression.polarity == "positive" else "served"
            reasons.append(
                f"regression_{run.regression.polarity}_{what}:{run.base.case_id}:{run.mode}"
            )
    requested = {run.mode for run, _ in scored} | set(key.mode_thresholds)
    modes = {
        mode: _mode_block(mode, scored, effective_thresholds(key, mode), readiness)
        for mode in MODES
        if mode in requested
    }
    for mode, block in modes.items():
        stated = key.mode_thresholds.get(mode, {})
        share = stated.get("min_genuine_share")
        block["genuine_share_source"] = (
            "key" if share is not None else ("default" if mode != "lexical" else None)
        )
        block["relaxed"] = (
            mode != "lexical" and share is not None and float(share) < DEFAULT_GENUINE_SHARE
        )
    reasons += [f"mode_unqualified:{m}" for m, b in modes.items() if b["status"] != "qualified"]
    leaked = sum(len(x.leaked) for _, x in scored)
    if leaked:
        reasons.append("authority_leakage")
    blind = sum(x.context_authority["required_not_evaluable"] for _, x in scored)
    if blind:
        reasons.append("context_authority_not_evaluable")
    unserved = sum(x.context_authority["required_unevaluated"] for _, x in scored)
    if unserved:
        reasons.append("context_authority_unevaluated")
    return {
        "qualified": not reasons,
        "reasons": reasons,
        "regressions": {
            "required": required,
            "covered": dict(sorted(covered.items())),
            "missing": [name for name in required if name not in covered],
            "kinds": [f"{k}:{p}" for k in REGRESSION_KINDS for p in POLARITIES],
        },
        "modes": modes,
    }


# --- the report -------------------------------------------------------------------------------


def cohort_of(key: Key, case_id: str) -> str:
    """`added`, `owner_requalified`, `amended` (any other change) or `inherited_unchanged`."""
    change = key.change_of(case_id)
    if change is None:
        return "inherited_unchanged"
    if change == ADDED:
        return "added"
    return OWNER_REQUALIFIED if change == OWNER_REQUALIFIED else "amended"


def _stream_row(stream: Stream) -> dict[str, object]:
    return {
        "bindings": len(stream.wanted),
        "found_at_5": len(stream.found_at_5),
        "found_at_10": len(stream.found_at_10),
        "recall_at_5": stream.recall(5),
        "recall_at_10": stream.recall(10),
    }


def _stream_totals(streams: Sequence[Stream]) -> dict[str, object]:
    return {
        "bindings": sum(len(s.wanted) for s in streams),
        "found_at_5": sum(len(s.found_at_5) for s in streams),
        "found_at_10": sum(len(s.found_at_10) for s in streams),
        "recall_at_5": _mean([s.recall(5) for s in streams]),
        "recall_at_10": _mean([s.recall(10) for s in streams]),
        "scored_runs": sum(1 for s in streams if s.wanted),
    }


def _leakage(extras: Sequence[RunExtras]) -> dict[str, object]:
    served = sum(len(x.served_non_controlling) for x in extras)
    leaked = sum(len(x.leaked) for x in extras)
    union: set[Doc] = set()
    leaked_union: set[Doc] = set()
    for x in extras:
        union |= x.served_non_controlling
        leaked_union |= x.leaked
    return {
        "served_non_controlling": {"bindings": served, "unique": len(union)},
        "leaked": {"bindings": leaked, "unique": len(leaked_union)},
        "rate": round(leaked / served, 4) if served else None,
    }


def _assertion_totals(extras: Sequence[RunExtras]) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for x in extras:
        for name, (checked, failed) in x.assertions.items():
            entry = totals.setdefault(name, {"checked": 0, "failed": 0})
            entry["checked"] += checked
            entry["failed"] += failed
    return {name: totals[name] for name in ASSERTIONS if name in totals}


def _context_totals(extras: Sequence[RunExtras]) -> dict[str, int]:
    keys = (
        "pass",
        "fail",
        "not_evaluable",
        "required_not_evaluable",
        "required_unevaluated",
        "not_served",
    )
    return {k: sum(x.context_authority[k] for x in extras) for k in keys}


def summarize_v21(
    key: Key,
    scored: Sequence[tuple[RunScore, RunExtras]],
    served_publications: Mapping[str, str | None],
    *,
    run_record: Mapping[str, object],
    denominator: Mapping[str, Mapping[str, int]] | None = None,
    owner_evidence: Collection[Evidence] = (),
) -> dict[str, object]:
    """The v2.1 report: the v2 report (unchanged fields) plus the v2.1 blocks.

    `run_record` (from the runner): `commit`, `started_at`, `ended_at`, `pins`,
    `end_pins`, `observations_checked`, `drift` and `validation_receipt_sha256`.
    """
    runs = [run for run, _ in scored]
    extras = [x for _, x in scored]
    report = summarize_v2(
        key, runs, served_publications, denominator=denominator, owner_evidence=owner_evidence
    )
    report["schema"] = REPORT_SCHEMA_V21
    verified = frozenset(owner_evidence)
    identity = report["expectations"]
    assert isinstance(identity, dict)  # noqa: S101 - summarize_v2 builds it
    amendment = key.amendment
    identity["owner_requalified"] = [
        {
            "case_id": c.case_id,
            "owner_decision": {
                "path": c.owner_decision.path,
                "sha256": c.owner_decision.sha256,
                "association_record_id": c.owner_decision.association_record_id,
                "documents": [{"drive_id": d, "item_id": i} for d, i in c.owner_decision.documents],
            },
            "evidence_verified": evidence_of(c.owner_decision) in verified,
        }
        for c in (() if amendment is None else amendment.changes)
        if c.change == OWNER_REQUALIFIED and c.owner_decision is not None
    ]
    identity["required_regressions"] = [
        {"kind": r.kind, "polarity": r.polarity} for r in key.required_regressions
    ]
    identity["mode_thresholds"] = {m: dict(v) for m, v in key.mode_thresholds.items()}
    rows = report["cases"]
    assert isinstance(rows, list)  # noqa: S101
    for row, (run, x) in zip(rows, scored, strict=True):
        row.update(
            {
                "cohort": cohort_of(key, run.base.case_id),
                "bindings_expected": x.bindings_expected,
                "streams": {
                    "subject": _stream_row(x.subject),
                    "reference": _stream_row(x.reference),
                    "authority_leakage": {
                        "served_non_controlling": len(x.served_non_controlling),
                        "leaked": len(x.leaked),
                    },
                },
                "assertions": {
                    name: {"checked": c, "failed": f} for name, (c, f) in x.assertions.items()
                },
                "context_authority": dict(x.context_authority),
                "no_answer": x.no_answer,
            }
        )
    pins = run_record.get("pins")
    readiness = pins.get("semantic_readiness") if isinstance(pins, Mapping) else None
    gates = report["gates"]
    assert isinstance(gates, dict)  # noqa: S101
    commit = run_record.get("commit")
    report["streams"] = {
        "subject": _stream_totals([x.subject for x in extras]),
        "reference": _stream_totals([x.reference for x in extras]),
        "authority_leakage": _leakage(extras),
    }
    report["assertions"] = _assertion_totals(extras)
    report["context_authority"] = _context_totals(extras)
    report["denominators"] = {
        "declared_bindings": sum(len(kc.case.expected) for kc in key.cases),
        "mode_expanded_bindings": sum(len(kc.case.expected) * len(kc.modes) for kc in key.cases),
        "run_bindings": sum(x.bindings_expected for x in extras),
        "declared_cases": len(key.cases),
        "declared_runs": sum(len(kc.modes) for kc in key.cases),
    }
    cohorts: dict[str, object] = {}
    for cohort in COHORTS:
        mine = [(r, x) for r, x in scored if cohort_of(key, r.base.case_id) == cohort]
        cohorts[cohort] = {
            "cases": len({r.base.case_id for r, _ in mine}),
            "runs": len(mine),
            "bindings": sum(x.bindings_expected for _, x in mine),
            "document_recall_at_10": _mean([r.document_recall_at_10 for r, _ in mine]),
            "passage_recall_at_10": _mean([r.passage_recall_at_10 for r, _ in mine]),
            "subject_recall_at_10": _mean([x.subject.recall(10) for _, x in mine]),
            "reference_recall_at_10": _mean([x.reference.recall(10) for _, x in mine]),
            "gates_pass": all(r.gates_pass for r, _ in mine) if mine else None,
        }
    report["cohorts"] = cohorts
    report["run"] = dict(run_record)
    report["qualification"] = qualify(
        key,
        scored,
        gates,
        commit=commit if isinstance(commit, str) else None,
        drift=run_record.get("drift") is not None,
        readiness=readiness if isinstance(readiness, str) else None,
    )
    return report


# --- the validator transcript -------------------------------------------------------------------


def _file(name: str, data: bytes, schema: str | None) -> dict[str, object]:
    return {
        "name": PurePosixPath(name.replace("\\", "/")).name,
        "sha256": sha256_of(data),
        "bytes": len(data),
        "schema": schema,
    }


#: Where the running build's commit was read (`commit_check`).
BUILD_SOURCES: Final = ("env", "git", "unavailable")


def commit_check(commit: str | None, build: str | None) -> str:
    """The operator-typed `commit` against the running build's: `match` (one is a prefix
    of the other), `mismatch`, or `unavailable` (either unknown). Recorded, never
    refused: the receipt shows what was typed and what was running."""
    if commit is None or build is None:
        return "unavailable"
    typed, running = commit.lower(), build.lower()
    return "match" if running.startswith(typed) or typed.startswith(running) else "mismatch"


def validation_receipt(
    key_data: bytes,
    *,
    key_name: str,
    parent: tuple[str, bytes] | None,
    owner_evidence: Sequence[Evidence],
    commit: str | None,
    build: tuple[str | None, str] = (None, "unavailable"),
) -> tuple[dict[str, object], Key | None, dict[str, dict[str, int]] | None]:
    """The validator transcript of one key and its amendment link: the files used (name,
    hash, size, schema), each step and its outcome, and the verdict.

    Returns `(receipt, key, denominator)`; on a refusal the key or denominator is
    `None` and `receipt["refusal"]` holds the closed code (`expectations_invalid:` or
    `amendment_invalid:` prefixed, as the CLI reports it).
    """
    steps: list[dict[str, object]] = []
    receipt: dict[str, object] = {
        "schema": RECEIPT_SCHEMA,
        "commit": commit,
        "build_commit": {"value": build[0], "source": build[1]},
        "commit_check": commit_check(commit, build[0]),
        "key": _file(key_name, key_data, None),
        "parent": None,
        "amends": None,
        "owner_evidence": [{"name": n, "sha256": h} for n, h in owner_evidence],
        "steps": steps,
        "changes": [],
        "denominator_changes": {},
        "outcome": "refused",
        "refusal": None,
    }

    def refuse(step: str, code: str) -> tuple[dict[str, object], None, None]:
        steps.append({"step": step, "outcome": "refused", "code": code})
        receipt["refusal"] = code
        return receipt, None, None

    try:
        key = load_key(key_data)
    except AmendmentError as refused:
        return refuse("key_loaded", f"amendment_invalid:{refused.code}")
    except BenchmarkFormatError as refused:
        return refuse("key_loaded", f"expectations_invalid:{refused.code}")
    receipt["key"] = _file(key_name, key_data, key.schema)
    steps.append({"step": "key_loaded", "outcome": "pass", "cases": len(key.cases)})
    amendment = key.amendment
    if amendment is not None:
        receipt["amends"] = {"schema": amendment.parent_schema, "sha256": amendment.parent_sha256}
        receipt["changes"] = [
            {
                "case_id": c.case_id,
                "change": c.change,
                "owner_decision_sha256": None
                if c.owner_decision is None
                else c.owner_decision.sha256,
            }
            for c in amendment.changes
        ]
    if parent is not None:
        receipt["parent"] = _file(parent[0], parent[1], None)
        steps.append(
            {
                "step": "parent_hash",
                "outcome": "pass"
                if amendment is not None and sha256_of(parent[1]) == amendment.parent_sha256
                else "differs",
            }
        )
    try:
        denominator = validate_amendment(key, None if parent is None else parent[1], owner_evidence)
    except AmendmentError as refused:
        return refuse("amendment_validated", f"amendment_invalid:{refused.code}")
    steps.append(
        {
            "step": "amendment_validated",
            "outcome": "pass" if amendment is not None else "not_amending",
        }
    )
    receipt["denominator_changes"] = {k: dict(v) for k, v in sorted(denominator.items())}
    receipt["outcome"] = "valid"
    return receipt, key, denominator


def receipt_bytes(receipt: Mapping[str, object]) -> bytes:
    """The receipt as written (and hashed into the report)."""
    return (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode("utf-8")


#: A pin source: one read of every pinned value (`PIN_KINDS`).
type PinSource = Callable[[], Mapping[str, str | None]]


__all__ = [
    "BUILD_SOURCES",
    "COHORTS",
    "CORPUS_DRIFT",
    "PIN_KINDS",
    "RECEIPT_SCHEMA",
    "REPORT_SCHEMA_V21",
    "PinSource",
    "RunExtras",
    "Stream",
    "association_digest",
    "cohort_of",
    "commit_check",
    "pin_drift",
    "qualify",
    "ranking_digest",
    "receipt_bytes",
    "score_run_v21",
    "summarize_v21",
    "validation_receipt",
]
