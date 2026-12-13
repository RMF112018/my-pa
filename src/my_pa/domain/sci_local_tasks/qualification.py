"""Validator-level qualification counts (a hook for SCI-WP12; nothing runs a model here).

`qualification_counts` takes labelled cases, each a case id, the decision the
validator was expected to reach, and the validation result it reached, and
returns exact integer counts: accepted, rejected, rejected per reason (a case
counts once per distinct reason), and agreement with the expectation. It scores
the validator only, never model quality; case order does not change the answer.
A repeated case id is refused.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from my_pa.domain.sci_local_tasks.validator import CandidateValidation
from my_pa.domain.sci_local_tasks.vocabulary import (
    Decision,
    RefusalReason,
    RejectionReason,
    TaskRefusedError,
    is_handle,
)

__all__ = ["QualificationCase", "QualificationCounts", "qualification_counts"]


@dataclass(frozen=True, slots=True)
class QualificationCase:
    """One labelled case: its id, the expected decision and the validation reached."""

    case_id: str
    expected: Decision
    result: CandidateValidation


@dataclass(frozen=True, slots=True)
class QualificationCounts:
    """Exact integer counts over a case set; `rejected_by_reason` is sorted by reason."""

    cases: int
    accepted: int
    rejected: int
    rejected_by_reason: tuple[tuple[RejectionReason, int], ...]
    expected_accepted_and_accepted: int
    expected_accepted_but_rejected: int
    expected_rejected_and_rejected: int
    expected_rejected_but_accepted: int
    mismatched_case_ids: tuple[str, ...]


def qualification_counts(cases: Iterable[QualificationCase]) -> QualificationCounts:
    """Count validator outcomes over `cases`; refuse a malformed or repeated case id."""
    seen: set[str] = set()
    per_reason: dict[RejectionReason, int] = {}
    outcome: dict[tuple[Decision, Decision], int] = {}
    mismatched: list[str] = []
    for case in cases:
        if type(case) is not QualificationCase or not is_handle(case.case_id):
            raise TaskRefusedError(RefusalReason.MALFORMED_INPUT, "a case is malformed")
        if type(case.expected) is not Decision or type(case.result) is not CandidateValidation:
            raise TaskRefusedError(RefusalReason.MALFORMED_INPUT, "a case is malformed")
        if case.case_id in seen:
            raise TaskRefusedError(RefusalReason.MALFORMED_INPUT, "a case id repeats")
        seen.add(case.case_id)
        reached = case.result.decision
        outcome[(case.expected, reached)] = outcome.get((case.expected, reached), 0) + 1
        if reached is not case.expected:
            mismatched.append(case.case_id)
        for reason in set(case.result.reasons):
            per_reason[reason] = per_reason.get(reason, 0) + 1

    accepted, rejected = Decision.ACCEPTED, Decision.REJECTED
    return QualificationCounts(
        cases=len(seen),
        accepted=outcome.get((accepted, accepted), 0) + outcome.get((rejected, accepted), 0),
        rejected=outcome.get((accepted, rejected), 0) + outcome.get((rejected, rejected), 0),
        rejected_by_reason=tuple(sorted(per_reason.items(), key=lambda pair: pair[0].value)),
        expected_accepted_and_accepted=outcome.get((accepted, accepted), 0),
        expected_accepted_but_rejected=outcome.get((accepted, rejected), 0),
        expected_rejected_and_rejected=outcome.get((rejected, rejected), 0),
        expected_rejected_but_accepted=outcome.get((rejected, accepted), 0),
        mismatched_case_ids=tuple(sorted(mismatched)),
    )
