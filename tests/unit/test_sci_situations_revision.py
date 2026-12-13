"""SCI-WP03 slice 1: the revision action state machine (SCI-T019/T020, ADR-025 decisions 4-6).

Opening actions, CAS on the predecessor, every transition from every head,
terminal roots, merge/split authorization, same-key replay and conflict, and
serve-time currency. Synthetic data only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

import pytest

from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeDecisionChannel,
    KnowledgeReviewAuthorityClass,
)
from my_pa.domain.sci_situations.fence import FenceToken, FenceVerdict, InputFence, StaleInput
from my_pa.domain.sci_situations.idempotency import (
    DISPOSITION_SCOPE,
    REVISION_SCOPE,
    IdempotencyReceipt,
)
from my_pa.domain.sci_situations.outcome import Conflict, Refused, Replayed
from my_pa.domain.sci_situations.records import DispositionRecord, RevisionRecord
from my_pa.domain.sci_situations.revision import (
    Appended,
    RevisionAppend,
    RevisionCurrency,
    decide_revision_append,
    revision_currency,
)
from my_pa.domain.sci_situations.vocabulary import (
    LIVE_ACTIONS,
    TERMINAL_ACTIONS,
    ConflictReason,
    Disposition,
    DispositionKind,
    FenceFamily,
    FenceStatus,
    InvalidSciValueError,
    RefusalReason,
    RevisionAction,
    StaleReason,
    parse_token,
)

PRINCIPAL = "prn_synthetic01"
ROOT = "sciroot-0001"
OTHER = "sciroot-0002"
FENCE = InputFence.of([FenceToken(FenceFamily.RECORD_EVENT, "task", 10)])
FENCE_2 = InputFence.of([FenceToken(FenceFamily.RECORD_EVENT, "task", 11)])
CURRENT = FenceVerdict(FenceStatus.CURRENT)
STALE = FenceVerdict(
    FenceStatus.STALE,
    (StaleInput(FenceFamily.RECORD_EVENT, "task", StaleReason.VERSION_CHANGED, 10, 11),),
)
WITHHELD = FenceVerdict(FenceStatus.WITHHELD)


def _request(
    action: RevisionAction,
    predecessor: int | None,
    *,
    key: str = "key-1",
    root: str = ROOT,
    related: str | None = None,
    fence: InputFence | None = FENCE,
    content: str | None = "content-a",
    authorization: DispositionRecord | None = None,
) -> RevisionAppend:
    live = action in LIVE_ACTIONS
    return RevisionAppend(
        principal_id=PRINCIPAL,
        situation_root_id=root,
        predecessor_revision_no=predecessor,
        action=action,
        idempotency_key=key,
        related_root_id=related,
        input_fence=fence if live else None,
        content_digest=content if live else None,
        authorization=authorization,
    )


def _ledger(*actions: RevisionAction, root: str = ROOT) -> tuple[RevisionRecord, ...]:
    return tuple(
        RevisionRecord(
            situation_root_id=root,
            revision_no=number,
            action=action,
            related_root_id=OTHER
            if action in {RevisionAction.MERGED_INTO, RevisionAction.SPLIT_FROM}
            else None,
            input_fence_digest=FENCE.digest() if action in LIVE_ACTIONS else None,
            review_case_id=None,
            idempotency_key=f"seed-{number}",
            request_digest=f"seed-digest-{number}",
        )
        for number, action in enumerate(actions, start=1)
    )


def _approval(kind: DispositionKind, root: str, related: str | None) -> DispositionRecord:
    return DispositionRecord(
        review_case_id="rvw_case000001",
        sequence=1,
        situation_root_id=root,
        revision_no=1,
        kind=kind,
        disposition=Disposition.APPROVED,
        related_root_id=related,
        adopted_situation_id=None,
        label=None,
        authority_class=KnowledgeReviewAuthorityClass.LOCAL_OPERATOR,
        decision_channel=KnowledgeDecisionChannel.LOCAL_WEB,
        idempotency_key="approve-1",
        request_digest="approve-digest-1",
    )


def _append(
    ledger: Sequence[RevisionRecord],
    request: RevisionAppend,
    receipts: Sequence[IdempotencyReceipt] = (),
) -> Appended | Replayed | Conflict | Refused:
    return decide_revision_append(ledger, receipts, request)


def test_detected_opens_a_root_at_revision_one() -> None:
    outcome = _append((), _request(RevisionAction.DETECTED, None))
    assert isinstance(outcome, Appended)
    assert outcome.record.revision_no == 1
    assert outcome.record.action is RevisionAction.DETECTED
    assert outcome.record.input_fence_digest == FENCE.digest()


@pytest.mark.parametrize(
    "action",
    [
        RevisionAction.REVISED,
        RevisionAction.INVALIDATED,
        RevisionAction.WITHDRAWN,
        RevisionAction.RESTRICTED,
    ],
)
def test_no_other_unrelated_action_opens_a_root(action: RevisionAction) -> None:
    assert _append((), _request(action, None)) == Refused(RefusalReason.ACTION_NOT_ALLOWED)


def test_detected_and_split_from_never_follow_a_revision() -> None:
    ledger = _ledger(RevisionAction.DETECTED)
    assert _append(ledger, _request(RevisionAction.DETECTED, 1)) == Refused(
        RefusalReason.ACTION_NOT_ALLOWED
    )
    split = _request(
        RevisionAction.SPLIT_FROM,
        1,
        related=OTHER,
        authorization=_approval(DispositionKind.SPLIT, OTHER, None),
    )
    assert _append(ledger, split) == Refused(RefusalReason.ACTION_NOT_ALLOWED)


@pytest.mark.parametrize("predecessor", [None, 2, 3])
def test_a_stale_predecessor_is_a_conflict(predecessor: int | None) -> None:
    ledger = _ledger(RevisionAction.DETECTED)
    outcome = _append(ledger, _request(RevisionAction.REVISED, predecessor))
    assert outcome == Conflict(ConflictReason.STALE_PREDECESSOR)


def test_revisions_append_in_sequence() -> None:
    ledger = _ledger(RevisionAction.DETECTED, RevisionAction.REVISED)
    outcome = _append(ledger, _request(RevisionAction.REVISED, 2, fence=FENCE_2))
    assert isinstance(outcome, Appended)
    assert outcome.record.revision_no == 3
    assert outcome.record.input_fence_digest == FENCE_2.digest()


# (head action, appended action) -> allowed?
_NON_TERMINAL_HEADS = (
    RevisionAction.DETECTED,
    RevisionAction.REVISED,
    RevisionAction.SPLIT_FROM,
    RevisionAction.INVALIDATED,
    RevisionAction.WITHDRAWN,
)


def _expected(head: RevisionAction, action: RevisionAction) -> bool:
    if head in TERMINAL_ACTIONS:
        return False
    if action is RevisionAction.INVALIDATED:
        return head in LIVE_ACTIONS
    if action is RevisionAction.WITHDRAWN:
        return head in LIVE_ACTIONS or head is RevisionAction.INVALIDATED
    return action in {
        RevisionAction.REVISED,
        RevisionAction.RESTRICTED,
        RevisionAction.MERGED_INTO,
    }


@pytest.mark.parametrize("head", list(RevisionAction))
@pytest.mark.parametrize(
    "action",
    [a for a in RevisionAction if a not in {RevisionAction.DETECTED, RevisionAction.SPLIT_FROM}],
)
def test_the_transition_table(head: RevisionAction, action: RevisionAction) -> None:
    ledger = _ledger(head)
    authorization = (
        _approval(DispositionKind.MERGE, ROOT, OTHER)
        if action is RevisionAction.MERGED_INTO
        else None
    )
    related = OTHER if action is RevisionAction.MERGED_INTO else None
    outcome = _append(ledger, _request(action, 1, related=related, authorization=authorization))
    if _expected(head, action):
        assert isinstance(outcome, Appended), outcome
        assert outcome.record.revision_no == 2
    elif head in TERMINAL_ACTIONS:
        assert outcome == Refused(RefusalReason.ROOT_CLOSED)
    else:
        assert outcome == Refused(RefusalReason.ACTION_NOT_ALLOWED)


def test_a_source_correction_invalidates_then_rederivation_reopens() -> None:
    ledger = _ledger(RevisionAction.DETECTED)
    invalidated = _append(ledger, _request(RevisionAction.INVALIDATED, 1, key="k-inv"))
    assert isinstance(invalidated, Appended)
    ledger = (*ledger, invalidated.record)
    assert _append(ledger, _request(RevisionAction.INVALIDATED, 2, key="k-inv2")) == Refused(
        RefusalReason.ACTION_NOT_ALLOWED
    )
    revised = _append(ledger, _request(RevisionAction.REVISED, 2, key="k-rev", fence=FENCE_2))
    assert isinstance(revised, Appended)
    assert revised.record.revision_no == 3


def test_merged_into_needs_an_approved_merge_naming_the_survivor() -> None:
    ledger = _ledger(RevisionAction.DETECTED)
    bare = _request(RevisionAction.MERGED_INTO, 1, related=OTHER)
    assert _append(ledger, bare) == Refused(RefusalReason.AUTHORIZATION_REQUIRED)
    wrong_root = _request(
        RevisionAction.MERGED_INTO,
        1,
        related=OTHER,
        authorization=_approval(DispositionKind.MERGE, OTHER, ROOT),
    )
    assert _append(ledger, wrong_root) == Refused(RefusalReason.AUTHORIZATION_REQUIRED)
    wrong_kind = _request(
        RevisionAction.MERGED_INTO,
        1,
        related=OTHER,
        authorization=_approval(DispositionKind.SPLIT, ROOT, None),
    )
    assert _append(ledger, wrong_kind) == Refused(RefusalReason.AUTHORIZATION_REQUIRED)
    rejected = replace(
        _approval(DispositionKind.MERGE, ROOT, OTHER), disposition=Disposition.REJECT
    )
    refused = _request(RevisionAction.MERGED_INTO, 1, related=OTHER, authorization=rejected)
    assert _append(ledger, refused) == Refused(RefusalReason.AUTHORIZATION_REQUIRED)
    good = _request(
        RevisionAction.MERGED_INTO,
        1,
        related=OTHER,
        authorization=_approval(DispositionKind.MERGE, ROOT, OTHER),
    )
    outcome = _append(ledger, good)
    assert isinstance(outcome, Appended)
    assert outcome.record.related_root_id == OTHER


def test_split_from_opens_a_root_only_with_an_approved_split_on_the_origin() -> None:
    new_root = "sciroot-0003"
    bare = _request(RevisionAction.SPLIT_FROM, None, root=new_root, related=ROOT)
    assert _append((), bare) == Refused(RefusalReason.AUTHORIZATION_REQUIRED)
    elsewhere = _request(
        RevisionAction.SPLIT_FROM,
        None,
        root=new_root,
        related=ROOT,
        authorization=_approval(DispositionKind.SPLIT, OTHER, None),
    )
    assert _append((), elsewhere) == Refused(RefusalReason.AUTHORIZATION_REQUIRED)
    good = _request(
        RevisionAction.SPLIT_FROM,
        None,
        root=new_root,
        related=ROOT,
        authorization=_approval(DispositionKind.SPLIT, ROOT, None),
    )
    outcome = _append((), good)
    assert isinstance(outcome, Appended)
    assert (outcome.record.revision_no, outcome.record.related_root_id) == (1, ROOT)


def _receipt(request: RevisionAppend, digest: str | None = None) -> IdempotencyReceipt:
    return IdempotencyReceipt(
        principal_id=request.principal_id,
        capability=REVISION_SCOPE,
        key=request.idempotency_key,
        request_digest=request.request_digest() if digest is None else digest,
        result_ref="sciroot-0001#2",
    )


def test_same_key_same_content_replays_even_after_the_head_moved() -> None:
    request = _request(RevisionAction.REVISED, 1, key="retry-me")
    first = _append(_ledger(RevisionAction.DETECTED), request)
    assert isinstance(first, Appended)
    ledger = (*_ledger(RevisionAction.DETECTED), first.record)
    receipt = _receipt(request)
    assert _append(ledger, request, [receipt]) == Replayed(receipt)


def test_same_key_different_content_is_a_conflict() -> None:
    ledger = _ledger(RevisionAction.DETECTED)
    original = _request(RevisionAction.REVISED, 1, key="k")
    changed = _request(RevisionAction.REVISED, 1, key="k", content="content-b")
    refenced = _request(RevisionAction.REVISED, 1, key="k", fence=FENCE_2)
    assert original.request_digest() != changed.request_digest() != refenced.request_digest()
    receipts = [_receipt(original)]
    assert _append(ledger, changed, receipts) == Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)
    assert _append(ledger, refenced, receipts) == Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)


def test_the_same_key_in_another_scope_or_principal_is_fresh() -> None:
    ledger = _ledger(RevisionAction.DETECTED)
    request = _request(RevisionAction.REVISED, 1, key="k")
    other_scope = IdempotencyReceipt(
        PRINCIPAL, DISPOSITION_SCOPE, "k", "unrelated-digest", "rvw_case000001#1"
    )
    other_principal = IdempotencyReceipt(
        "prn_synthetic02", REVISION_SCOPE, "k", "unrelated-digest", "sciroot-0009#1"
    )
    assert isinstance(_append(ledger, request, [other_scope, other_principal]), Appended)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"action": "revised"}, "action"),
        ({"input_fence": None}, "InputFence"),
        ({"content_digest": None}, "content digest"),
        ({"related_root_id": OTHER}, "name a root"),
        ({"idempotency_key": ""}, "idempotency_key"),
        ({"idempotency_key": "x" * 129}, "idempotency_key"),
        ({"predecessor_revision_no": 0}, "predecessor"),
        ({"predecessor_revision_no": True}, "predecessor"),
        ({"review_case_id": "case-1"}, "review_case_id"),
    ],
)
def test_a_malformed_append_fails_closed(changes: dict[str, object], message: str) -> None:
    values: dict[str, object] = {
        "principal_id": PRINCIPAL,
        "situation_root_id": ROOT,
        "predecessor_revision_no": 1,
        "action": RevisionAction.REVISED,
        "idempotency_key": "k",
        "input_fence": FENCE,
        "content_digest": "content-a",
    }
    values.update(changes)
    with pytest.raises(InvalidSciValueError, match=message):
        RevisionAppend(**values)  # type: ignore[arg-type]


def test_a_non_live_action_carries_no_fence_and_a_root_never_relates_to_itself() -> None:
    with pytest.raises(InvalidSciValueError):
        RevisionAppend(PRINCIPAL, ROOT, 1, RevisionAction.INVALIDATED, "k", input_fence=FENCE)
    with pytest.raises(InvalidSciValueError, match="itself"):
        RevisionAppend(PRINCIPAL, ROOT, 1, RevisionAction.MERGED_INTO, "k", related_root_id=ROOT)


@pytest.mark.parametrize("value", ["created", "superseded", "retired", "DETECTED", ""])
def test_an_unknown_action_token_fails_closed(value: str) -> None:
    with pytest.raises(InvalidSciValueError):
        parse_token(RevisionAction, value)


def test_a_broken_ledger_fails_closed() -> None:
    gap = (
        _ledger(RevisionAction.DETECTED)[0],
        _ledger(RevisionAction.DETECTED, RevisionAction.REVISED, RevisionAction.REVISED)[2],
    )
    with pytest.raises(InvalidSciValueError, match="gap-free"):
        _append(gap, _request(RevisionAction.REVISED, 3))
    foreign = _ledger(RevisionAction.DETECTED, root=OTHER)
    with pytest.raises(InvalidSciValueError, match="one root"):
        _append(foreign, _request(RevisionAction.REVISED, 1))


def test_only_the_live_head_with_a_current_fence_is_current() -> None:
    ledger = _ledger(RevisionAction.DETECTED, RevisionAction.REVISED)
    assert revision_currency(ledger, 2, CURRENT) is RevisionCurrency.CURRENT
    assert revision_currency(ledger, 2, STALE) is RevisionCurrency.STALE
    assert revision_currency(ledger, 1, CURRENT) is RevisionCurrency.SUPERSEDED
    assert revision_currency(ledger, 2, WITHHELD) is RevisionCurrency.WITHHELD
    assert revision_currency(ledger, 1, WITHHELD) is RevisionCurrency.WITHHELD
    invalidated = _ledger(RevisionAction.DETECTED, RevisionAction.INVALIDATED)
    assert revision_currency(invalidated, 2, CURRENT) is RevisionCurrency.NOT_LIVE
    assert revision_currency(invalidated, 1, CURRENT) is RevisionCurrency.SUPERSEDED
    with pytest.raises(InvalidSciValueError):
        revision_currency(ledger, 3, CURRENT)
    with pytest.raises(InvalidSciValueError):
        revision_currency((), 1, CURRENT)
