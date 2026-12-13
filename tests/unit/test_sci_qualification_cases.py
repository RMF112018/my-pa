"""SCI-WP12 leakage screen (SCI-SR-F002) and rolling-origin splits (FAST).

Synthetic cases only: one case per day, evidence known an hour before the
cutoff, labels determined two days after it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from my_pa.domain.sci_qualification.cases import (
    CaseRefusal,
    CaseSetLeakError,
    EvidenceUse,
    FrozenCaseSet,
    LabeledCase,
    LeakageReason,
    check_partitions,
    rolling_origin_folds,
    screen_cases,
)
from my_pa.domain.sci_qualification.registration import (
    CutoffPolicy,
    InvalidRegistrationError,
    LabelProvenance,
)

T0 = datetime(2026, 2, 2, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


def case(
    index: int,
    *,
    evidence_offset: timedelta = -HOUR,
    label_delay: timedelta = 2 * DAY,
    extra_evidence: tuple[EvidenceUse, ...] = (),
    label_evidence: frozenset[str] | None = None,
    provenance: LabelProvenance = LabelProvenance.INDEPENDENT,
    label: str = "late",
    case_id: str | None = None,
) -> LabeledCase:
    as_of = T0 + index * DAY
    return LabeledCase(
        case_id=case_id or f"c{index:02d}",
        as_of=as_of,
        evidence=(EvidenceUse(f"ev-{index}", as_of + evidence_offset), *extra_evidence),
        label_determined_at=as_of + label_delay,
        label_evidence_ids=label_evidence
        if label_evidence is not None
        else frozenset({f"lab-{index}"}),
        label_provenance=provenance,
        label=label,
    )


def reasons(refusals: tuple[CaseRefusal, ...]) -> list[tuple[str, str]]:
    return [(item.case_id, str(item.reason)) for item in refusals]


def test_a_clean_case_is_admitted_and_evidence_at_the_cutoff_is_allowed() -> None:
    screened = screen_cases([case(0), case(1, evidence_offset=timedelta(0))])
    assert [item.case_id for item in screened.admitted] == ["c00", "c01"]
    assert screened.refusals == ()


def test_evidence_known_after_the_cutoff_is_a_future_evidence_leak() -> None:
    leaky = case(0, evidence_offset=timedelta(seconds=1))
    screened = screen_cases([leaky])
    assert screened.admitted == ()
    assert screened.refusals == (CaseRefusal("c00", LeakageReason.FUTURE_EVIDENCE_LEAK, "ev-0"),)


def test_label_evidence_used_as_input_is_refused_even_when_known_in_time() -> None:
    # The label's own source document was known before the cutoff and fed to the
    # method; the label itself was determined after the cutoff.
    leaky = case(0, label_evidence=frozenset({"ev-0", "lab-0"}))
    screened = screen_cases([leaky])
    assert reasons(screened.refusals) == [("c00", "label_used_as_input")]
    assert screened.refusals[0].detail == "ev-0"


def test_an_outcome_already_known_at_the_cutoff_is_refused() -> None:
    at_cutoff = case(0, label_delay=timedelta(0))
    before = case(1, label_delay=-HOUR)
    just_after = case(2, label_delay=timedelta(seconds=1))
    screened = screen_cases([at_cutoff, before, just_after])
    assert reasons(screened.refusals) == [
        ("c00", "outcome_known_at_cutoff"),
        ("c01", "outcome_known_at_cutoff"),
    ]
    assert [item.case_id for item in screened.admitted] == ["c02"]


def test_one_case_can_carry_several_refusals() -> None:
    leaky = case(
        0,
        evidence_offset=HOUR,
        label_delay=-DAY,
        label_evidence=frozenset({"ev-0"}),
    )
    assert sorted(reasons(screen_cases([leaky]).refusals)) == [
        ("c00", "future_evidence_leak"),
        ("c00", "label_used_as_input"),
        ("c00", "outcome_known_at_cutoff"),
    ]


def test_a_duplicated_case_id_refuses_both_copies() -> None:
    first = case(0)
    second = case(5, case_id="c00")
    screened = screen_cases([first, case(1), second])
    assert [item.case_id for item in screened.admitted] == ["c01"]
    assert screened.refusals == (CaseRefusal("c00", LeakageReason.DUPLICATE_CASE_ID, "2"),)


def test_screening_does_not_depend_on_input_order() -> None:
    pool = [case(i) for i in range(6)] + [case(9, evidence_offset=HOUR)]
    shuffled = list(pool)
    shuffled = shuffled[3:] + shuffled[:3][::-1]
    assert screen_cases(pool) == screen_cases(shuffled)


def test_a_naive_instant_is_refused() -> None:
    with pytest.raises(InvalidRegistrationError):
        EvidenceUse("ev", datetime(2026, 1, 1))


def test_a_case_needs_exactly_one_outcome() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        LabeledCase(
            "c",
            T0,
            (),
            T0 + DAY,
            frozenset(),
            LabelProvenance.INDEPENDENT,
        )


def test_a_frozen_case_set_refuses_leaky_cases() -> None:
    with pytest.raises(CaseSetLeakError) as raised:
        FrozenCaseSet((case(0), case(1, evidence_offset=HOUR)))
    assert reasons(raised.value.refusals) == [("c01", "future_evidence_leak")]


def test_the_case_set_digest_ignores_order_and_tracks_content() -> None:
    pool = [case(i) for i in range(5)]
    shuffled = list(reversed(pool))
    assert FrozenCaseSet(tuple(pool)).digest == FrozenCaseSet(tuple(shuffled)).digest
    relabeled = [*pool[:4], case(4, label="on_time")]
    assert FrozenCaseSet(tuple(relabeled)).digest != FrozenCaseSet(tuple(pool)).digest
    fewer = FrozenCaseSet(tuple(pool[:4]))
    assert fewer.digest != FrozenCaseSet(tuple(pool)).digest


def test_case_set_provenance_is_independent_only_when_every_label_is() -> None:
    independent = FrozenCaseSet((case(0), case(1)))
    mixed = FrozenCaseSet((case(0), case(1, provenance=LabelProvenance.MODEL_ASSISTED)))
    assert independent.label_provenance is LabelProvenance.INDEPENDENT
    assert mixed.label_provenance is LabelProvenance.MODEL_ASSISTED


POLICY = CutoffPolicy(initial_train=4, test_size=2, step=2, max_folds=3)


def test_rolling_origin_folds_embargo_labels_not_yet_known() -> None:
    cases = FrozenCaseSet(tuple(case(i) for i in range(8)))
    folds = rolling_origin_folds(cases, POLICY)
    assert [(f.index, f.origin, f.train_ids, f.test_ids, f.embargoed_ids) for f in folds] == [
        # Origin day 4: c02's label is determined exactly at day 4 (known), c03's on day 5.
        (0, T0 + 4 * DAY, ("c00", "c01", "c02"), ("c04", "c05"), ("c03",)),
        (1, T0 + 6 * DAY, ("c00", "c01", "c02", "c03", "c04"), ("c06", "c07"), ("c05",)),
    ]


def test_rolling_origin_folds_are_order_independent_and_leakage_safe() -> None:
    pool = [case(i) for i in range(12)]
    shuffled = list(pool)
    shuffled = shuffled[5:][::-1] + shuffled[:5]
    first = rolling_origin_folds(FrozenCaseSet(tuple(pool)), POLICY)
    second = rolling_origin_folds(FrozenCaseSet(tuple(shuffled)), POLICY)
    assert first == second
    assert len(first) == 3
    frozen = FrozenCaseSet(tuple(pool))
    for fold in first:
        assert check_partitions(frozen, train_ids=fold.train_ids, test_ids=fold.test_ids) == ()


def test_check_partitions_refuses_a_case_in_both_train_and_test() -> None:
    frozen = FrozenCaseSet(tuple(case(i) for i in range(8)))
    refusals = check_partitions(frozen, train_ids=["c00", "c01", "c05"], test_ids=["c05", "c06"])
    assert ("c05", "duplicate_across_split") in reasons(refusals)


def test_check_partitions_refuses_a_case_in_calibration_and_test() -> None:
    frozen = FrozenCaseSet(tuple(case(i) for i in range(8)))
    refusals = check_partitions(
        frozen, train_ids=["c00"], calibration_ids=["c01", "c06"], test_ids=["c06", "c07"]
    )
    assert reasons(refusals) == [("c06", "duplicate_across_split")]
    assert refusals[0].detail == "calibration"


def test_check_partitions_refuses_a_training_label_from_after_the_test_cutoff() -> None:
    frozen = FrozenCaseSet(tuple(case(i) for i in range(8)))
    # c03's label is determined on day 5, after the day-4 test cutoff.
    refusals = check_partitions(frozen, train_ids=["c00", "c03"], test_ids=["c04", "c05"])
    assert reasons(refusals) == [("c03", "train_label_after_test_cutoff")]


def test_check_partitions_refuses_unknown_cases() -> None:
    frozen = FrozenCaseSet(tuple(case(i) for i in range(4)))
    refusals = check_partitions(frozen, train_ids=["c00"], test_ids=["c03", "zz"])
    assert reasons(refusals) == [("zz", "unknown_case")]
