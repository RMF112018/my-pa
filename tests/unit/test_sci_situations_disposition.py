"""SCI-WP03 slice 1: the disposition state machine (SCI-T021/T022, ADR-025 decisions 3-5).

Interleaved reviewers on one case, `UNIQUE (review_case_id, sequence)` as pure
validation, expected-revision rules, source correction, stale and withheld
fences, same-key replay after commit, conflict, kind/field rules, outcome
labels and the effective-review read. Synthetic data only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

import pytest

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeDecisionChannel,
    KnowledgeReviewAuthorityClass,
)
from my_pa.domain.sci_situations.disposition import (
    ALLOWED_DISPOSITIONS,
    DispositionRequest,
    Recorded,
    ReviewCase,
    decide_disposition,
    effective_review,
    next_sequence,
)
from my_pa.domain.sci_situations.fence import FenceToken, FenceVerdict, InputFence, StaleInput
from my_pa.domain.sci_situations.idempotency import DISPOSITION_SCOPE, IdempotencyReceipt
from my_pa.domain.sci_situations.identity import TypedRef
from my_pa.domain.sci_situations.outcome import Conflict, Refused, Replayed
from my_pa.domain.sci_situations.records import DispositionRecord, OutcomeLabel, RevisionRecord
from my_pa.domain.sci_situations.vocabulary import (
    LIVE_ACTIONS,
    Censoring,
    ConflictReason,
    Disposition,
    DispositionKind,
    FenceFamily,
    FenceStatus,
    InvalidSciValueError,
    Outcome,
    RefusalReason,
    RevisionAction,
    StaleReason,
    parse_token,
)

PRINCIPAL = "prn_synthetic01"
ROOT = "sciroot-0001"
OTHER = "sciroot-0002"
CASE_1 = ReviewCase("rvw_case000001", ROOT, 1)
CASE_2 = ReviewCase("rvw_case000002", ROOT, 2)
FENCE = InputFence.of([FenceToken(FenceFamily.RECORD_EVENT, "task", 10)])
CURRENT = FenceVerdict(FenceStatus.CURRENT)
STALE = FenceVerdict(
    FenceStatus.STALE,
    (StaleInput(FenceFamily.RECORD_EVENT, "task", StaleReason.VERSION_CHANGED, 10, 11),),
)
WITHHELD = FenceVerdict(FenceStatus.WITHHELD)
LABEL = OutcomeLabel(
    Outcome.MATERIALIZED,
    Censoring.UNCENSORED,
    (TypedRef(IdKind.TASK, "tsk_synthetic01"),),
)


def _ledger(*actions: RevisionAction) -> tuple[RevisionRecord, ...]:
    return tuple(
        RevisionRecord(
            situation_root_id=ROOT,
            revision_no=number,
            action=action,
            related_root_id=OTHER if action is RevisionAction.MERGED_INTO else None,
            input_fence_digest=FENCE.digest() if action in LIVE_ACTIONS else None,
            review_case_id=f"rvw_case00000{number}",
            idempotency_key=f"seed-{number}",
            request_digest=f"seed-digest-{number}",
        )
        for number, action in enumerate(actions, start=1)
    )


def _request(
    *,
    key: str = "k-1",
    sequence: int = 1,
    expected: int = 1,
    case: ReviewCase = CASE_1,
    kind: DispositionKind = DispositionKind.REVIEW,
    disposition: Disposition = Disposition.ACCEPT_AS_ADVISORY,
    channel: KnowledgeDecisionChannel = KnowledgeDecisionChannel.LOCAL_WEB,
    reason: str | None = None,
    related: str | None = None,
    adopted: str | None = None,
    label: OutcomeLabel | None = None,
) -> DispositionRequest:
    return DispositionRequest(
        principal_id=PRINCIPAL,
        review_case_id=case.review_case_id,
        situation_root_id=case.situation_root_id,
        expected_revision_no=expected,
        sequence=sequence,
        kind=kind,
        disposition=disposition,
        authority_class=KnowledgeReviewAuthorityClass.LOCAL_OPERATOR,
        decision_channel=channel,
        idempotency_key=key,
        reason=reason,
        related_root_id=related,
        adopted_situation_id=adopted,
        label=label,
    )


def _decide(
    request: DispositionRequest,
    *,
    case: ReviewCase = CASE_1,
    revisions: Sequence[RevisionRecord] | None = None,
    verdict: FenceVerdict = CURRENT,
    dispositions: Sequence[DispositionRecord] = (),
    receipts: Sequence[IdempotencyReceipt] = (),
) -> object:
    ledger = _ledger(RevisionAction.DETECTED) if revisions is None else revisions
    return decide_disposition(case, ledger, verdict, dispositions, receipts, request)


def _recorded(outcome: object) -> DispositionRecord:
    assert isinstance(outcome, Recorded), outcome
    return outcome.record


def test_an_accepting_review_records_reviewed_intent_on_the_head() -> None:
    record = _recorded(_decide(_request()))
    assert (record.sequence, record.revision_no) == (1, 1)
    assert record.disposition is Disposition.ACCEPT_AS_ADVISORY
    assert record.authority_class is KnowledgeReviewAuthorityClass.LOCAL_OPERATOR


def test_interleaved_reviewers_serialize_on_the_case_sequence() -> None:
    # Both reviewers read an empty case; A commits sequence 1 first.
    alice = _request(key="alice-1", disposition=Disposition.ACCEPT_AS_ADVISORY)
    bob = _request(key="bob-1", disposition=Disposition.CONTEST, sequence=1)
    first = _recorded(_decide(alice))
    ledger = (first,)
    # B's write computed sequence 1 too: it lost the race (the unique index).
    assert _decide(bob, dispositions=ledger) == Conflict(ConflictReason.SEQUENCE_TAKEN)
    # B re-reads and retries at the next sequence; both decisions stay on the case.
    assert next_sequence(CASE_1, ledger) == 2
    second = _recorded(_decide(replace(bob, sequence=2), dispositions=ledger))
    ledger = (first, second)
    revisions = _ledger(RevisionAction.DETECTED)
    latest = effective_review(CASE_1, revisions, CURRENT, ledger)
    assert latest == second
    assert latest.disposition is Disposition.CONTEST
    # A late third reviewer that read at sequence 1 also loses, never overwrites.
    carol = _request(key="carol-1", disposition=Disposition.REJECT, sequence=2)
    assert _decide(carol, dispositions=ledger) == Conflict(ConflictReason.SEQUENCE_TAKEN)


def test_a_sequence_gap_is_refused() -> None:
    assert _decide(_request(sequence=3)) == Refused(RefusalReason.SEQUENCE_GAP)


def test_a_stale_expected_revision_is_a_conflict() -> None:
    revisions = _ledger(RevisionAction.DETECTED, RevisionAction.REVISED)
    outcome = _decide(_request(case=CASE_2, expected=1), case=CASE_2, revisions=revisions)
    assert outcome == Conflict(ConflictReason.STALE_EXPECTED_REVISION)


def test_a_review_is_never_carried_onto_a_newer_revision() -> None:
    revisions = _ledger(RevisionAction.DETECTED, RevisionAction.REVISED)
    # Reviewer read revision 1's case, the pass appended revision 2 meanwhile.
    assert _decide(_request(expected=1), revisions=revisions) == Conflict(
        ConflictReason.STALE_EXPECTED_REVISION
    )
    # Even naming the new head, the old case is superseded.
    assert _decide(_request(expected=2), revisions=revisions) == Conflict(
        ConflictReason.REVISION_SUPERSEDED
    )
    # The earlier acceptance no longer counts once revision 2 exists.
    accepted = _recorded(_decide(_request()))
    assert effective_review(CASE_1, revisions, CURRENT, (accepted,)) is None
    assert effective_review(CASE_2, revisions, CURRENT, ()) is None


def test_a_source_correction_invalidates_review_and_refuses_new_dispositions() -> None:
    accepted = _recorded(_decide(_request()))
    revisions = _ledger(RevisionAction.DETECTED, RevisionAction.INVALIDATED)
    case = ReviewCase("rvw_case000002", ROOT, 2)
    assert _decide(_request(case=case, expected=2), case=case, revisions=revisions) == Refused(
        RefusalReason.REVISION_NOT_DISPOSABLE
    )
    assert _decide(
        _request(key="k-2", sequence=2), dispositions=(accepted,), revisions=revisions
    ) == (Conflict(ConflictReason.STALE_EXPECTED_REVISION))
    assert effective_review(CASE_1, revisions, CURRENT, (accepted,)) is None


def test_a_stale_fence_refuses_disposition_until_rederived() -> None:
    assert _decide(_request(), verdict=STALE) == Conflict(ConflictReason.INPUT_FENCE_STALE)
    accepted = _recorded(_decide(_request()))
    revisions = _ledger(RevisionAction.DETECTED)
    assert effective_review(CASE_1, revisions, STALE, (accepted,)) is None
    assert effective_review(CASE_1, revisions, CURRENT, (accepted,)) == accepted


def test_a_withheld_input_refuses_without_detail() -> None:
    assert _decide(_request(), verdict=WITHHELD) == Refused(RefusalReason.INPUT_WITHHELD)
    label = _request(
        kind=DispositionKind.OUTCOME_LABEL, disposition=Disposition.LABELLED, label=LABEL
    )
    assert _decide(label, verdict=WITHHELD) == Refused(RefusalReason.INPUT_WITHHELD)


@pytest.mark.parametrize(
    "head",
    [RevisionAction.WITHDRAWN, RevisionAction.RESTRICTED, RevisionAction.MERGED_INTO],
)
def test_a_head_that_is_not_live_is_not_disposable(head: RevisionAction) -> None:
    revisions = _ledger(RevisionAction.DETECTED, head)
    assert _decide(_request(case=CASE_2, expected=2), case=CASE_2, revisions=revisions) == (
        Refused(RefusalReason.REVISION_NOT_DISPOSABLE)
    )


def test_an_outcome_label_survives_staleness_and_withdrawal_but_not_closure() -> None:
    label = _request(
        kind=DispositionKind.OUTCOME_LABEL,
        disposition=Disposition.LABELLED,
        label=LABEL,
        case=CASE_2,
        expected=2,
    )
    for head in (RevisionAction.WITHDRAWN, RevisionAction.INVALIDATED, RevisionAction.REVISED):
        revisions = _ledger(RevisionAction.DETECTED, head)
        record = _recorded(_decide(label, case=CASE_2, revisions=revisions, verdict=STALE))
        assert record.label == LABEL
    for head in (RevisionAction.RESTRICTED, RevisionAction.MERGED_INTO):
        revisions = _ledger(RevisionAction.DETECTED, head)
        assert _decide(label, case=CASE_2, revisions=revisions) == Refused(
            RefusalReason.REVISION_NOT_DISPOSABLE
        )


def _receipt(request: DispositionRequest, digest: str | None = None) -> IdempotencyReceipt:
    return IdempotencyReceipt(
        principal_id=PRINCIPAL,
        capability=DISPOSITION_SCOPE,
        key=request.idempotency_key,
        request_digest=request.request_digest() if digest is None else digest,
        result_ref="rvw_case000001#1",
    )


def test_same_key_replays_after_its_own_commit_moved_the_sequence() -> None:
    request = _request(key="retry")
    first = _recorded(_decide(request))
    # The retry re-reads the case: the server now assigns sequence 2.
    retry = replace(request, sequence=2)
    assert retry.request_digest() == request.request_digest()
    receipt = _receipt(request)
    assert _decide(retry, dispositions=(first,), receipts=[receipt]) == Replayed(receipt)


@pytest.mark.parametrize(
    "change",
    [
        {"disposition": Disposition.REJECT},
        {"reason": "different words"},
        {"expected_revision_no": 2},
        {"decision_channel": KnowledgeDecisionChannel.REMOTE_INTERACTIVE},
    ],
)
def test_same_key_different_content_is_a_conflict(change: dict[str, object]) -> None:
    request = _request(key="k")
    changed = replace(request, **change)  # type: ignore[arg-type]
    assert changed.request_digest() != request.request_digest()
    outcome = _decide(changed, receipts=[_receipt(request)])
    assert outcome == Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)


def test_a_request_for_another_case_is_refused() -> None:
    outcome = _decide(_request(case=ReviewCase("rvw_case000009", ROOT, 1)))
    assert outcome == Refused(RefusalReason.CASE_MISMATCH)


def test_every_kind_admits_only_its_dispositions() -> None:
    for kind in DispositionKind:
        for disposition in Disposition:
            extras: dict[str, object] = {}
            if kind in {DispositionKind.DECISION_STATEMENT, DispositionKind.ACTION_STATEMENT}:
                extras["reason"] = "Release the long-lead order by Friday."
            if kind is DispositionKind.MERGE:
                extras["related"] = OTHER
            if kind is DispositionKind.ADOPT_ISSUE:
                extras["adopted"] = "sit_issue00001"
            if kind is DispositionKind.OUTCOME_LABEL:
                extras["label"] = LABEL
            if disposition in ALLOWED_DISPOSITIONS[kind]:
                request = _request(kind=kind, disposition=disposition, **extras)  # type: ignore[arg-type]
                assert _recorded(_decide(request)).kind is kind
            else:
                with pytest.raises(InvalidSciValueError, match="does not belong"):
                    _request(kind=kind, disposition=disposition, **extras)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"kind": DispositionKind.DECISION_STATEMENT, "disposition": Disposition.RECORDED},
            "reason",
        ),
        ({"related": OTHER}, "merge"),
        (
            {"kind": DispositionKind.MERGE, "disposition": Disposition.APPROVED, "related": ROOT},
            "itself",
        ),
        ({"adopted": "sit_issue00001"}, "adopt_issue"),
        ({"kind": DispositionKind.ADOPT_ISSUE, "disposition": Disposition.ADOPTED}, "adopt_issue"),
        (
            {
                "kind": DispositionKind.ADOPT_ISSUE,
                "disposition": Disposition.ADOPTED,
                "adopted": "tsk_synthetic01",
            },
            "adopted_situation_id",
        ),
        ({"label": LABEL}, "outcome_label"),
        ({"kind": DispositionKind.OUTCOME_LABEL, "disposition": Disposition.LABELLED}, "outcome"),
        ({"reason": "   "}, "reason"),
        ({"sequence": 0}, "sequence"),
        ({"key": ""}, "idempotency_key"),
    ],
)
def test_a_malformed_disposition_fails_closed(changes: dict[str, object], message: str) -> None:
    with pytest.raises(InvalidSciValueError, match=message):
        _request(**changes)  # type: ignore[arg-type]


def test_raw_strings_never_stand_in_for_tokens() -> None:
    with pytest.raises(InvalidSciValueError, match="kind"):
        _request(kind="review")  # type: ignore[arg-type]
    with pytest.raises(InvalidSciValueError, match="decision_channel"):
        _request(channel="local_web")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("enum", "value"),
    [
        (DispositionKind, "approve_external"),
        (Disposition, "approved_external_decision"),
        (Disposition, "accept"),
        (Outcome, "maybe"),
        (Censoring, "left_censored"),
    ],
)
def test_unknown_disposition_tokens_fail_closed(enum: type, value: str) -> None:
    with pytest.raises(InvalidSciValueError):
        parse_token(enum, value)


def test_an_outcome_label_is_bounded_and_ordered() -> None:
    a = TypedRef(IdKind.TASK, "tsk_synthetic01")
    b = TypedRef(IdKind.COMMITMENT, "cmt_synthetic01")
    assert OutcomeLabel(Outcome.MITIGATED, Censoring.RIGHT_CENSORED, (a, b)).canonical() == (
        OutcomeLabel(Outcome.MITIGATED, Censoring.RIGHT_CENSORED, (b, a)).canonical()
    )
    with pytest.raises(InvalidSciValueError, match="repeats"):
        OutcomeLabel(Outcome.MITIGATED, Censoring.UNCENSORED, (a, a))
    with pytest.raises(InvalidSciValueError, match="outcome"):
        OutcomeLabel("mitigated", Censoring.UNCENSORED)  # type: ignore[arg-type]


def test_a_broken_case_ledger_fails_closed() -> None:
    first = _recorded(_decide(_request()))
    with pytest.raises(InvalidSciValueError, match="gap-free"):
        next_sequence(CASE_1, (replace(first, sequence=2),))
    with pytest.raises(InvalidSciValueError, match="one case"):
        next_sequence(CASE_2, (first,))
