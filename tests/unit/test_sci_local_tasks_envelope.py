"""SCI-WP08 slice 1: the task envelope (SCI-T044, SCI-T046 fail-closed input bounds).

Order-independent document and digest, oversized input, classification
violation, malformed input. Synthetic handles and text only.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_local_tasks.envelope import (
    ENVELOPE_DOMAIN,
    EvidenceHandle,
    TextInput,
    build_task_envelope,
)
from my_pa.domain.sci_local_tasks.registry import contract_for
from my_pa.domain.sci_local_tasks.vocabulary import (
    FieldClassification,
    RefusalReason,
    TaskRefusedError,
)

CLOUD = FieldClassification.CLOUD_ELIGIBLE
LOCAL = FieldClassification.LOCAL_ONLY
RELATION = contract_for("relation_proposal", 1)
SUMMARY = contract_for("situation_summary_candidate", 1)

HANDLES = (EvidenceHandle("ev_a", 120), EvidenceHandle("ev_b", 40), EvidenceHandle("ev_c", 9))
TEXTS = (
    TextInput("context_note", "synthetic note about workfront alpha", CLOUD),
    TextInput("local_excerpt", "synthetic raw excerpt kept on the local machine only", LOCAL),
)


def _refused(reason: RefusalReason, *args: object) -> None:
    with pytest.raises(TaskRefusedError) as raised:
        build_task_envelope(*args)  # type: ignore[arg-type]
    assert raised.value.reason is reason


def test_envelope_is_the_exact_canonical_document_and_digest() -> None:
    envelope = build_task_envelope(RELATION, HANDLES, TEXTS)
    document = json.loads(envelope.canonical_document)
    assert document == {
        "schema_version": 1,
        "task_kind": "relation_proposal",
        "contract_version": 1,
        "contract_digest": RELATION.digest,
        "handles": [["ev_a", 120], ["ev_b", 40], ["ev_c", 9]],
        "texts": {
            "context_note": {
                "classification": "cloud_eligible",
                "value": "synthetic note about workfront alpha",
            },
            "local_excerpt": {
                "classification": "local_only",
                "value": "synthetic raw excerpt kept on the local machine only",
            },
        },
    }
    assert envelope.canonical_document == canonical_json(document)
    assert (
        envelope.digest
        == hashlib.sha256(ENVELOPE_DOMAIN + envelope.canonical_document.encode()).hexdigest()
    )
    assert dict(envelope.handles) == {"ev_a": 120, "ev_b": 40, "ev_c": 9}
    assert "synthetic" not in repr(envelope)


def test_reordering_inputs_does_not_change_the_digest() -> None:
    first = build_task_envelope(RELATION, HANDLES, TEXTS)
    second = build_task_envelope(RELATION, tuple(reversed(HANDLES)), tuple(reversed(TEXTS)))
    assert first.digest == second.digest
    assert first.canonical_document == second.canonical_document


@pytest.mark.parametrize(
    ("handles", "texts"),
    [
        (HANDLES[:2], TEXTS),
        ((EvidenceHandle("ev_a", 121), *HANDLES[1:]), TEXTS),
        (HANDLES, TEXTS[:1]),
        (HANDLES, (TextInput("context_note", "another synthetic note", CLOUD), TEXTS[1])),
    ],
)
def test_each_input_moves_the_digest(
    handles: tuple[EvidenceHandle, ...], texts: tuple[TextInput, ...]
) -> None:
    assert build_task_envelope(RELATION, handles, texts).digest != (
        build_task_envelope(RELATION, HANDLES, TEXTS).digest
    )


def test_the_contract_binds_the_digest() -> None:
    texts = (TextInput("question", "synthetic question", CLOUD),)
    summary = build_task_envelope(SUMMARY, HANDLES, texts)
    assert summary.contract_digest == SUMMARY.digest
    assert summary.digest != build_task_envelope(RELATION, HANDLES).digest


def test_local_only_text_into_a_cloud_eligible_field_is_a_classification_violation() -> None:
    _refused(
        RefusalReason.CLASSIFICATION_VIOLATION,
        RELATION,
        HANDLES,
        (TextInput("context_note", "synthetic raw body", LOCAL),),
    )
    _refused(
        RefusalReason.CLASSIFICATION_VIOLATION,
        RELATION,
        HANDLES,
        (TextInput("local_excerpt", "synthetic text", CLOUD),),
    )
    _refused(
        RefusalReason.CLASSIFICATION_VIOLATION,
        RELATION,
        HANDLES,
        (TextInput("context_note", "synthetic text", "cloud_eligible"),),  # type: ignore[arg-type]
    )


def test_oversized_inputs_are_refused() -> None:
    too_many = tuple(EvidenceHandle(f"ev_{index:03d}", 1) for index in range(33))
    _refused(RefusalReason.OVERSIZED_INPUT, RELATION, too_many)
    build_task_envelope(RELATION, too_many[:32])
    _refused(RefusalReason.OVERSIZED_INPUT, RELATION, (EvidenceHandle("ev_a", 100_001),))
    build_task_envelope(RELATION, (EvidenceHandle("ev_a", 100_000),))
    _refused(
        RefusalReason.OVERSIZED_INPUT,
        RELATION,
        HANDLES,
        (TextInput("context_note", "x" * 1_001, CLOUD),),
    )
    build_task_envelope(RELATION, HANDLES, (TextInput("context_note", "x" * 1_000, CLOUD),))


@pytest.mark.parametrize(
    ("handles", "texts"),
    [
        ((), ()),
        ((EvidenceHandle("ev a", 1),), ()),
        ((EvidenceHandle("", 1),), ()),
        ((EvidenceHandle("ev_a", 0),), ()),
        ((EvidenceHandle("ev_a", True),), ()),
        ((EvidenceHandle("ev_a", 1.0),), ()),  # type: ignore[arg-type]
        ((EvidenceHandle("ev_a", 1), EvidenceHandle("ev_a", 1)), ()),
        (("ev_a",), ()),
        (HANDLES, (TextInput("unknown_field", "synthetic", CLOUD),)),
        (HANDLES, (TextInput("context_note", "   ", CLOUD),)),
        (HANDLES, (TEXTS[0], TEXTS[0])),
    ],
)
def test_malformed_inputs_are_refused(
    handles: tuple[object, ...], texts: tuple[object, ...]
) -> None:
    _refused(RefusalReason.MALFORMED_INPUT, RELATION, handles, texts)


def test_a_required_text_input_must_be_present() -> None:
    _refused(RefusalReason.MALFORMED_INPUT, SUMMARY, HANDLES, ())
