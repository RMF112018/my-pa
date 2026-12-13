"""SCI-R060 / SCI-SR-F002: leakage-safe labeled cases and rolling-origin splits.

A `LabeledCase` is one historical question asked *as of* a cutoff instant
(`as_of`, the as-known-at point of the forecast), with the evidence items the
method was allowed to use (each with the instant it became known), the label
(a category, or a numeric actual for interval forecasts), when the label was
determined, the evidence the label was determined from, and the label's
provenance (`independent` or `model_assisted`).

`screen_cases` refuses, per case and with a closed reason:

* `future_evidence_leak`: an evidence item known after the cutoff;
* `label_used_as_input`: an input evidence item is one the label was
  determined from (the outcome leaks into the input even when that item was
  already known at the cutoff);
* `outcome_known_at_cutoff`: the label was determined at or before the
  cutoff, so the "forecast" was already answered when it was made;
* `duplicate_case_id`: two cases share one id (both are refused; neither is
  privileged by input order).

A `FrozenCaseSet` holds screened cases only (construction re-screens and
raises on any refusal), sorted by id, with a digest independent of input
order. `rolling_origin_folds` builds time-ordered folds from it
deterministically; `check_partitions` validates any externally supplied
train/calibration/test partition, refusing `duplicate_across_split` (one case
in test and in train or calibration), `train_label_after_test_cutoff` (a
training label not yet known at the earliest test cutoff) and
`unknown_case`.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fractions import Fraction
from typing import Final

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_qualification.registration import (
    CutoffPolicy,
    LabelProvenance,
    encode_fraction,
    encode_instant,
    is_exact,
    require_aware,
)

__all__ = [
    "CASE_SET_DIGEST_PREFIX",
    "CaseRefusal",
    "CaseSetLeakError",
    "EvidenceUse",
    "Fold",
    "FrozenCaseSet",
    "LabeledCase",
    "LeakageReason",
    "ScreenedCases",
    "check_partitions",
    "rolling_origin_folds",
    "screen_cases",
]

CASE_SET_DIGEST_PREFIX: Final = b"sci-qualification-case-set-v1\n"


class LeakageReason(StrEnum):
    FUTURE_EVIDENCE_LEAK = "future_evidence_leak"
    LABEL_USED_AS_INPUT = "label_used_as_input"
    OUTCOME_KNOWN_AT_CUTOFF = "outcome_known_at_cutoff"
    DUPLICATE_CASE_ID = "duplicate_case_id"
    DUPLICATE_ACROSS_SPLIT = "duplicate_across_split"
    TRAIN_LABEL_AFTER_TEST_CUTOFF = "train_label_after_test_cutoff"
    UNKNOWN_CASE = "unknown_case"


@dataclass(frozen=True)
class EvidenceUse:
    """An evidence item a method used as input, and when it became known."""

    evidence_id: str
    known_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.known_at, "evidence known_at")

    def canonical(self) -> dict[str, object]:
        return {"evidence_id": self.evidence_id, "known_at": encode_instant(self.known_at)}


@dataclass(frozen=True)
class LabeledCase:
    """One historical question with its cutoff, inputs and label."""

    case_id: str
    as_of: datetime
    evidence: tuple[EvidenceUse, ...]
    label_determined_at: datetime
    label_evidence_ids: frozenset[str]
    label_provenance: LabelProvenance
    label: str | None = None
    actual: Fraction | None = None

    def __post_init__(self) -> None:
        require_aware(self.as_of, "as_of")
        require_aware(self.label_determined_at, "label_determined_at")
        if (self.label is None) == (self.actual is None):
            raise ValueError(f"case {self.case_id}: exactly one of label or actual")
        if self.actual is not None and not is_exact(self.actual):
            raise ValueError(f"case {self.case_id}: actual must be a Fraction")
        object.__setattr__(
            self,
            "evidence",
            tuple(sorted(self.evidence, key=lambda item: (item.evidence_id, item.known_at))),
        )
        object.__setattr__(self, "label_evidence_ids", frozenset(self.label_evidence_ids))

    def canonical(self) -> dict[str, object]:
        return {
            "actual": None if self.actual is None else encode_fraction(self.actual),
            "as_of": encode_instant(self.as_of),
            "case_id": self.case_id,
            "evidence": [item.canonical() for item in self.evidence],
            "label": self.label,
            "label_determined_at": encode_instant(self.label_determined_at),
            "label_evidence_ids": sorted(self.label_evidence_ids),
            "label_provenance": str(self.label_provenance),
        }


@dataclass(frozen=True)
class CaseRefusal:
    case_id: str
    reason: LeakageReason
    detail: str


@dataclass(frozen=True)
class ScreenedCases:
    admitted: tuple[LabeledCase, ...]
    refusals: tuple[CaseRefusal, ...]


def _case_refusals(case: LabeledCase) -> list[CaseRefusal]:
    refusals: list[CaseRefusal] = []
    late = sorted(item.evidence_id for item in case.evidence if item.known_at > case.as_of)
    if late:
        refusals.append(
            CaseRefusal(case.case_id, LeakageReason.FUTURE_EVIDENCE_LEAK, ",".join(late))
        )
    label_inputs = sorted({item.evidence_id for item in case.evidence} & case.label_evidence_ids)
    if label_inputs:
        refusals.append(
            CaseRefusal(case.case_id, LeakageReason.LABEL_USED_AS_INPUT, ",".join(label_inputs))
        )
    if case.label_determined_at <= case.as_of:
        refusals.append(
            CaseRefusal(
                case.case_id,
                LeakageReason.OUTCOME_KNOWN_AT_CUTOFF,
                encode_instant(case.label_determined_at),
            )
        )
    return refusals


def _refusal_key(refusal: CaseRefusal) -> tuple[str, str, str]:
    return (refusal.case_id, str(refusal.reason), refusal.detail)


def screen_cases(cases: Iterable[LabeledCase]) -> ScreenedCases:
    """Admit the leakage-free cases; refuse the rest with their reasons."""
    pool = list(cases)
    counts = Counter(case.case_id for case in pool)
    refusals: list[CaseRefusal] = []
    admitted: list[LabeledCase] = []
    duplicated: set[str] = set()
    for case in pool:
        if counts[case.case_id] > 1:
            if case.case_id not in duplicated:
                duplicated.add(case.case_id)
                refusals.append(
                    CaseRefusal(
                        case.case_id,
                        LeakageReason.DUPLICATE_CASE_ID,
                        str(counts[case.case_id]),
                    )
                )
            continue
        found = _case_refusals(case)
        if found:
            refusals.extend(found)
        else:
            admitted.append(case)
    return ScreenedCases(
        admitted=tuple(sorted(admitted, key=lambda case: case.case_id)),
        refusals=tuple(sorted(refusals, key=_refusal_key)),
    )


class CaseSetLeakError(ValueError):
    """A case set was frozen from cases the leakage screen refuses."""

    def __init__(self, refusals: tuple[CaseRefusal, ...]) -> None:
        super().__init__(
            "; ".join(f"{item.case_id}: {item.reason} ({item.detail})" for item in refusals)
        )
        self.refusals = refusals


@dataclass(frozen=True)
class FrozenCaseSet:
    """A leakage-screened, id-sorted, digested set of labeled cases."""

    cases: tuple[LabeledCase, ...]

    def __post_init__(self) -> None:
        if not self.cases:
            raise ValueError("a case set needs at least one case")
        screened = screen_cases(self.cases)
        if screened.refusals:
            raise CaseSetLeakError(screened.refusals)
        object.__setattr__(self, "cases", screened.admitted)

    @property
    def case_ids(self) -> tuple[str, ...]:
        return tuple(case.case_id for case in self.cases)

    def case(self, case_id: str) -> LabeledCase | None:
        return next((case for case in self.cases if case.case_id == case_id), None)

    @property
    def label_provenance(self) -> LabelProvenance:
        """`independent` only when every label is independent."""
        if all(case.label_provenance is LabelProvenance.INDEPENDENT for case in self.cases):
            return LabelProvenance.INDEPENDENT
        return LabelProvenance.MODEL_ASSISTED

    @property
    def digest(self) -> str:
        document = {"cases": [case.canonical() for case in self.cases], "schema_version": 1}
        return hashlib.sha256(
            CASE_SET_DIGEST_PREFIX + canonical_json(document).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True)
class Fold:
    """One rolling-origin fold: train labels known at `origin`, then the test window."""

    index: int
    origin: datetime
    train_ids: tuple[str, ...]
    test_ids: tuple[str, ...]
    embargoed_ids: tuple[str, ...]


def _time_order(case: LabeledCase) -> tuple[datetime, str]:
    return (case.as_of, case.case_id)


def rolling_origin_folds(case_set: FrozenCaseSet, policy: CutoffPolicy) -> tuple[Fold, ...]:
    """Deterministic rolling-origin folds over the cases in time order.

    Cases are ordered by `(as_of, case_id)`, so input order never matters.
    Fold `k` tests the `test_size` cases starting at position `initial_train
    + k * step`; its origin is the earliest test cutoff. Earlier cases train
    only when their label was determined at or before the origin; the others
    are embargoed for that fold. A fold whose window would be short is not
    built.
    """
    ordered = sorted(case_set.cases, key=_time_order)
    folds: list[Fold] = []
    for index in range(policy.max_folds):
        start = policy.initial_train + index * policy.step
        window = ordered[start : start + policy.test_size]
        if len(window) < policy.test_size:
            break
        origin = window[0].as_of
        earlier = ordered[:start]
        folds.append(
            Fold(
                index=index,
                origin=origin,
                train_ids=tuple(
                    sorted(c.case_id for c in earlier if c.label_determined_at <= origin)
                ),
                test_ids=tuple(sorted(c.case_id for c in window)),
                embargoed_ids=tuple(
                    sorted(c.case_id for c in earlier if c.label_determined_at > origin)
                ),
            )
        )
    return tuple(folds)


def check_partitions(
    case_set: FrozenCaseSet,
    *,
    train_ids: Iterable[str],
    test_ids: Iterable[str],
    calibration_ids: Iterable[str] = (),
) -> tuple[CaseRefusal, ...]:
    """Refusals for a supplied partition; empty when it is leakage-safe."""
    train = set(train_ids)
    calibration = set(calibration_ids)
    test = set(test_ids)
    refusals: list[CaseRefusal] = []
    for case_id in sorted(train | calibration | test):
        if case_set.case(case_id) is None:
            refusals.append(CaseRefusal(case_id, LeakageReason.UNKNOWN_CASE, "not in the set"))
    for case_id in sorted(test & (train | calibration)):
        where = "train" if case_id in train else "calibration"
        refusals.append(CaseRefusal(case_id, LeakageReason.DUPLICATE_ACROSS_SPLIT, where))
    test_cases = [case for case in case_set.cases if case.case_id in test]
    if test_cases:
        earliest = min(case.as_of for case in test_cases)
        for case in case_set.cases:
            fitted = case.case_id in train or case.case_id in calibration
            if fitted and case.case_id not in test and case.label_determined_at > earliest:
                refusals.append(
                    CaseRefusal(
                        case.case_id,
                        LeakageReason.TRAIN_LABEL_AFTER_TEST_CUTOFF,
                        encode_instant(earliest),
                    )
                )
    return tuple(sorted(refusals, key=_refusal_key))
