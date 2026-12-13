"""SCI-WP03 slice 1: the input fence and its compare (SCI-T020, ADR-025 decision 6).

Golden digest, ordering independence, one-head-per-input, typed versions, and
the current / stale / withheld verdicts including source correction. Synthetic.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from my_pa.domain.sci_situations.fence import (
    FENCE_DOMAIN,
    FenceToken,
    FenceVerdict,
    InputFence,
    StaleInput,
    compare_fence,
)
from my_pa.domain.sci_situations.vocabulary import (
    FenceFamily,
    FenceStatus,
    InvalidSciValueError,
    StaleReason,
    parse_token,
)

DERIVATION = FenceToken(FenceFamily.REPORT_DERIVATION, "snapshot-s1/family-cost", "prd_aaaa0001")
EVENTS = FenceToken(FenceFamily.RECORD_EVENT, "task", 4812)
ISSUE = FenceToken(FenceFamily.ISSUE_VERSION, "sit_issue00001", 3)


def _heads(fence: InputFence) -> dict[tuple[FenceFamily, str], int | str]:
    return {token.input_key: token.version for token in fence.tokens}


def test_the_digest_is_the_domain_separated_canonical_document() -> None:
    fence = InputFence.of([EVENTS, DERIVATION])
    document = {
        "schema_version": 1,
        "tokens": [
            {"family": "record_event", "key": "task", "version": 4812},
            {
                "family": "report_derivation",
                "key": "snapshot-s1/family-cost",
                "version": "prd_aaaa0001",
            },
        ],
    }
    assert fence.document() == document
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    assert fence.digest() == hashlib.sha256(FENCE_DOMAIN + encoded).hexdigest()


def test_token_order_never_changes_the_fence() -> None:
    first = InputFence.of([DERIVATION, EVENTS, ISSUE])
    second = InputFence.of([ISSUE, EVENTS, DERIVATION])
    assert first == second
    assert first.digest() == second.digest()


@pytest.mark.parametrize(
    "replacement",
    [
        FenceToken(FenceFamily.RECORD_EVENT, "task", 4813),
        FenceToken(FenceFamily.RECORD_EVENT, "task", "4812"),
        FenceToken(FenceFamily.RECORD_EVENT, "commitment", 4812),
        FenceToken(FenceFamily.POLICY_REVISION, "task", 4812),
    ],
)
def test_any_token_change_moves_the_digest(replacement: FenceToken) -> None:
    base = InputFence.of([DERIVATION, EVENTS])
    assert InputFence.of([DERIVATION, replacement]).digest() != base.digest()


@pytest.mark.parametrize(
    ("tokens", "message"),
    [
        ((), "1-"),
        ((EVENTS, FenceToken(FenceFamily.RECORD_EVENT, "task", 4900)), "one head per input"),
        (("record_event",), "FenceToken values only"),
    ],
)
def test_a_malformed_fence_fails_closed(tokens: tuple[object, ...], message: str) -> None:
    with pytest.raises(InvalidSciValueError, match=message):
        InputFence(tokens=tokens)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("family", "key", "version"),
    [
        ("record_event", "task", 1),
        (FenceFamily.RECORD_EVENT, "", 1),
        (FenceFamily.RECORD_EVENT, "has space", 1),
        (FenceFamily.RECORD_EVENT, "task", -1),
        (FenceFamily.RECORD_EVENT, "task", True),
        (FenceFamily.RECORD_EVENT, "task", None),
        (FenceFamily.RECORD_EVENT, "task", ""),
    ],
)
def test_a_malformed_token_fails_closed(family: object, key: object, version: object) -> None:
    with pytest.raises(InvalidSciValueError):
        FenceToken(family, key, version)  # type: ignore[arg-type]


def test_an_unknown_fence_family_token_fails_closed() -> None:
    with pytest.raises(InvalidSciValueError):
        parse_token(FenceFamily, "vector_index")


def test_unchanged_heads_are_current_and_extra_heads_are_ignored() -> None:
    fence = InputFence.of([DERIVATION, EVENTS])
    heads = _heads(fence) | {(FenceFamily.CALENDAR, "my-pa-us-40h-v1"): "v1"}
    assert compare_fence(fence, heads) == FenceVerdict(FenceStatus.CURRENT)
    assert compare_fence(fence, heads).is_current


def test_a_source_correction_stales_the_fence_with_its_reason() -> None:
    fence = InputFence.of([DERIVATION, EVENTS, ISSUE])
    heads = _heads(fence)
    heads[DERIVATION.input_key] = "prd_bbbb0002"
    verdict = compare_fence(fence, heads)
    assert verdict.status is FenceStatus.STALE
    assert verdict.stale_inputs == (
        StaleInput(
            FenceFamily.REPORT_DERIVATION,
            "snapshot-s1/family-cost",
            StaleReason.VERSION_CHANGED,
            "prd_aaaa0001",
            "prd_bbbb0002",
        ),
    )


def test_a_vanished_input_and_a_retyped_version_are_both_stale() -> None:
    fence = InputFence.of([DERIVATION, EVENTS])
    heads = _heads(fence)
    del heads[DERIVATION.input_key]
    heads[EVENTS.input_key] = "4812"
    verdict = compare_fence(fence, heads)
    assert verdict.status is FenceStatus.STALE
    assert [stale.reason for stale in verdict.stale_inputs] == [
        StaleReason.VERSION_CHANGED,
        StaleReason.INPUT_ABSENT,
    ]


def test_a_denied_input_withholds_without_detail() -> None:
    fence = InputFence.of([DERIVATION, EVENTS])
    heads = _heads(fence)
    heads[EVENTS.input_key] = 9999
    verdict = compare_fence(fence, heads, denied=frozenset({DERIVATION.input_key}))
    assert verdict == FenceVerdict(FenceStatus.WITHHELD)
    assert verdict.stale_inputs == ()


def test_a_denied_input_outside_the_fence_does_not_withhold() -> None:
    fence = InputFence.of([EVENTS])
    denied = frozenset({DERIVATION.input_key})
    assert compare_fence(fence, _heads(fence), denied=denied).is_current


def test_a_malformed_current_head_fails_closed() -> None:
    fence = InputFence.of([EVENTS])
    with pytest.raises(InvalidSciValueError):
        compare_fence(fence, {EVENTS.input_key: 1.5})  # type: ignore[dict-item]
