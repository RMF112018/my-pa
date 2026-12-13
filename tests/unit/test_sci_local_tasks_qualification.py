"""SCI-WP08 slice 1: validator-level qualification counts (SCI-T045 hook for SCI-WP12).

Exact integer counts over labelled synthetic cases; order independence; repeated
case ids refused. No model runs and no model quality is scored.
"""

from __future__ import annotations

import pytest

from my_pa.domain.sci_local_tasks.envelope import EvidenceHandle, build_task_envelope
from my_pa.domain.sci_local_tasks.qualification import (
    QualificationCase,
    QualificationCounts,
    qualification_counts,
)
from my_pa.domain.sci_local_tasks.registry import contract_for
from my_pa.domain.sci_local_tasks.validator import CandidateValidation, validate_candidate
from my_pa.domain.sci_local_tasks.vocabulary import (
    Decision,
    RefusalReason,
    RejectionReason,
    TaskRefusedError,
)

CONTRACT = contract_for("classification_candidate", 1)
ENVELOPE = build_task_envelope(CONTRACT, (EvidenceHandle("ev_a", 10), EvidenceHandle("ev_b", 5)))


def _result(**overrides: object) -> CandidateValidation:
    item: dict[str, object] = {
        "subject_handle": "ev_a",
        "label": "schedule",
        "evidence_handles": ["ev_a"],
        "confidence_bp": 5_000,
    }
    item.update(overrides)
    document = {"task_kind": "classification_candidate", "contract_version": 1, "items": [item]}
    return validate_candidate(CONTRACT, ENVELOPE, document)


def _cases() -> list[QualificationCase]:
    return [
        QualificationCase("case_01", Decision.ACCEPTED, _result()),
        QualificationCase("case_02", Decision.REJECTED, _result(evidence_handles=["ev_z"])),
        QualificationCase("case_03", Decision.REJECTED, _result(confirmed=True)),
        QualificationCase(
            "case_04", Decision.REJECTED, _result(confidence_bp=0.5, evidence_handles=["ev_z"])
        ),
        # Labelled accepted, but the validator rejects it: a mismatch.
        QualificationCase("case_05", Decision.ACCEPTED, _result(label="weather")),
    ]


def test_counts_are_exact_integers() -> None:
    counts = qualification_counts(_cases())
    assert counts == QualificationCounts(
        cases=5,
        accepted=1,
        rejected=4,
        rejected_by_reason=(
            (RejectionReason.AUTHORITY_CLAIM, 1),
            (RejectionReason.ENUM_VIOLATION, 1),
            (RejectionReason.FLOAT_VALUE, 1),
            (RejectionReason.INVENTED_EVIDENCE, 2),
        ),
        expected_accepted_and_accepted=1,
        expected_accepted_but_rejected=1,
        expected_rejected_and_rejected=3,
        expected_rejected_but_accepted=0,
        mismatched_case_ids=("case_05",),
    )
    assert all(type(count) is int for _, count in counts.rejected_by_reason)


def test_counts_do_not_depend_on_case_order() -> None:
    assert qualification_counts(reversed(_cases())) == qualification_counts(_cases())


def test_an_empty_case_set_counts_zero() -> None:
    counts = qualification_counts(())
    assert (counts.cases, counts.accepted, counts.rejected) == (0, 0, 0)
    assert counts.rejected_by_reason == ()


@pytest.mark.parametrize(
    "cases",
    [
        [QualificationCase("case_01", Decision.ACCEPTED, _result())] * 2,
        [QualificationCase("case 01", Decision.ACCEPTED, _result())],
        [QualificationCase("case_01", "accepted", _result())],  # type: ignore[arg-type]
        [("case_01", Decision.ACCEPTED, _result())],
    ],
)
def test_malformed_or_repeated_cases_are_refused(cases: list[object]) -> None:
    with pytest.raises(TaskRefusedError) as raised:
        qualification_counts(cases)  # type: ignore[arg-type]
    assert raised.value.reason is RefusalReason.MALFORMED_INPUT
