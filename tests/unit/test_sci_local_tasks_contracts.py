"""SCI-WP08 slice 1: local task contracts and the closed registry (SCI-T044).

Contract construction, canonical digest, registry lookup with fail-closed
unknown kind and version mismatch, and the contract-level classification rule.
Synthetic only; no model, route or I/O.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_local_tasks.contracts import (
    CONTRACT_DOMAIN,
    BasisPointsField,
    EnumField,
    HandleField,
    HandleSetField,
    InputSchema,
    InputTextField,
    OutputSchema,
    OutputTextField,
    PromptTemplateIdentity,
    RoutingHint,
    SpanField,
    TaskContract,
    contract_document,
)
from my_pa.domain.sci_local_tasks.registry import CONTRACTS, contract_for, unwritten_template
from my_pa.domain.sci_local_tasks.vocabulary import (
    DuplicatePolicy,
    FieldClassification,
    RefusalReason,
    SciTaskKind,
    TaskRefusedError,
)


def _output(**overrides: object) -> OutputSchema:
    values: dict[str, object] = {
        "max_items": 4,
        "item_fields": (
            HandleField("subject_handle"),
            HandleSetField("evidence_handles", 1, 4),
            BasisPointsField("confidence_bp"),
        ),
        "identity_fields": ("subject_handle",),
        "duplicate_policy": DuplicatePolicy.COLLAPSE,
    }
    values.update(overrides)
    return OutputSchema(**values)  # type: ignore[arg-type]


def _contract(**overrides: object) -> TaskContract:
    values: dict[str, object] = {
        "task_kind": SciTaskKind.CLASSIFICATION_CANDIDATE,
        "version": 1,
        "input_schema": InputSchema(4, 1_000, ()),
        "output_schema": _output(),
        "prompt_template": unwritten_template("probe"),
        "routing_hint": RoutingHint(SciTaskKind.CLASSIFICATION_CANDIDATE),
    }
    values.update(overrides)
    return TaskContract(**values)  # type: ignore[arg-type]


def test_every_task_kind_has_exactly_one_registered_contract() -> None:
    assert set(CONTRACTS) == set(SciTaskKind)
    for kind, contract in CONTRACTS.items():
        assert contract.task_kind is kind
        assert contract.version == 1
        assert contract.routing_hint == RoutingHint(kind)
        assert contract_for(kind.value, 1) is contract


def test_registered_digests_are_distinct_and_canonical() -> None:
    digests = {contract.digest for contract in CONTRACTS.values()}
    assert len(digests) == len(CONTRACTS)
    for contract in CONTRACTS.values():
        expected = hashlib.sha256(
            CONTRACT_DOMAIN + canonical_json(contract_document(contract)).encode("utf-8")
        ).hexdigest()
        assert contract.digest == expected


def test_contract_digest_ignores_declaration_order() -> None:
    first = _contract()
    reordered = _contract(
        output_schema=_output(
            item_fields=(
                BasisPointsField("confidence_bp"),
                HandleSetField("evidence_handles", 1, 4),
                HandleField("subject_handle"),
            )
        ),
    )
    assert first.digest == reordered.digest


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"prompt_template": PromptTemplateIdentity("probe", 1, "a" * 64)},
        {"prompt_template": PromptTemplateIdentity("probe", 2, unwritten_template("probe").digest)},
        {"input_schema": InputSchema(5, 1_000, ())},
        {"output_schema": _output(max_items=5)},
        {"output_schema": _output(duplicate_policy=DuplicatePolicy.REJECT)},
    ],
)
def test_each_component_moves_the_digest(change: dict[str, object]) -> None:
    assert _contract(**change).digest != _contract().digest


def test_the_routing_hint_names_the_task_kind_only() -> None:
    contract = contract_for("relation_proposal", 1)
    assert contract_document(contract)["routing_hint"] == {"task_kind": "relation_proposal"}
    with pytest.raises(TaskRefusedError) as raised:
        _contract(routing_hint=RoutingHint(SciTaskKind.RELATION_PROPOSAL))
    assert raised.value.reason is RefusalReason.MALFORMED_CONTRACT


@pytest.mark.parametrize("kind", ["relation", "RELATION_PROPOSAL", "", 3, None])
def test_unknown_task_kind_is_refused(kind: object) -> None:
    with pytest.raises(TaskRefusedError) as raised:
        contract_for(kind, 1)
    assert raised.value.reason is RefusalReason.UNKNOWN_TASK_KIND


@pytest.mark.parametrize("version", [0, 2, "1", True, 1.0, None])
def test_contract_version_mismatch_is_refused(version: object) -> None:
    with pytest.raises(TaskRefusedError) as raised:
        contract_for("relation_proposal", version)
    assert raised.value.reason is RefusalReason.CONTRACT_VERSION_MISMATCH


def test_a_raw_string_is_not_a_task_kind_member() -> None:
    with pytest.raises(TaskRefusedError) as raised:
        _contract(task_kind="classification_candidate")
    assert raised.value.reason is RefusalReason.UNKNOWN_TASK_KIND


def test_cloud_eligible_output_cannot_derive_from_local_only_input() -> None:
    local = InputTextField("excerpt", 100, FieldClassification.LOCAL_ONLY, required=False)
    leaking = _output(
        item_fields=(
            OutputTextField("note", 50, FieldClassification.CLOUD_ELIGIBLE, frozenset({"excerpt"})),
            HandleSetField("evidence_handles", 1, 4),
        ),
        identity_fields=("note",),
    )
    with pytest.raises(TaskRefusedError) as raised:
        _contract(input_schema=InputSchema(4, 1_000, (local,)), output_schema=leaking)
    assert raised.value.reason is RefusalReason.CLASSIFICATION_VIOLATION
    allowed = _output(
        item_fields=(
            OutputTextField("note", 50, FieldClassification.LOCAL_ONLY, frozenset({"excerpt"})),
            HandleSetField("evidence_handles", 1, 4),
        ),
        identity_fields=("note",),
    )
    _contract(input_schema=InputSchema(4, 1_000, (local,)), output_schema=allowed)


def test_no_registered_cloud_eligible_output_derives_from_local_only_input() -> None:
    for contract in CONTRACTS.values():
        for item in contract.output_schema.item_fields:
            if isinstance(item, OutputTextField):
                for source in item.derived_from:
                    spec = contract.input_schema.text_field(source)
                    assert spec is not None
                    assert not (
                        item.classification is FieldClassification.CLOUD_ELIGIBLE
                        and spec.classification is FieldClassification.LOCAL_ONLY
                    )


@pytest.mark.parametrize(
    "build",
    [
        # An authority-claim name can never be a contract field.
        lambda: _output(
            item_fields=(
                HandleSetField("evidence_handles", 1, 2),
                EnumField("status", frozenset({"a"})),
            ),
            identity_fields=("evidence_handles",),
        ),
        # An item without required evidence.
        lambda: _output(item_fields=(HandleField("subject_handle"),)),
        lambda: _output(
            item_fields=(HandleField("subject_handle"), HandleSetField("evidence_handles", 0, 2))
        ),
        # Identity fields must be item fields.
        lambda: _output(identity_fields=("missing",)),
        lambda: _output(identity_fields=()),
        # Duplicate field names.
        lambda: _output(
            item_fields=(HandleSetField("evidence_handles", 1, 2), HandleField("evidence_handles")),
            identity_fields=("evidence_handles",),
        ),
        lambda: _output(max_items=0),
        lambda: HandleSetField("evidence_handles", 3, 2),
        lambda: SpanField("span", 0),
        lambda: EnumField("label", frozenset()),
        lambda: EnumField("label", frozenset({"Not Snake"})),
        lambda: PromptTemplateIdentity("probe", 1, "A" * 64),
        lambda: PromptTemplateIdentity("probe", 0, "a" * 64),
        lambda: InputTextField("Bad Name", 10, FieldClassification.CLOUD_ELIGIBLE, required=False),
        lambda: InputTextField("note", 0, FieldClassification.CLOUD_ELIGIBLE, required=False),
        lambda: InputTextField("note", 10, "cloud_eligible", required=False),
        lambda: InputSchema(
            1,
            1,
            (
                InputTextField("note", 10, FieldClassification.CLOUD_ELIGIBLE, required=False),
                InputTextField("note", 20, FieldClassification.LOCAL_ONLY, required=False),
            ),
        ),
        lambda: _contract(
            output_schema=_output(
                item_fields=(
                    OutputTextField(
                        "note", 50, FieldClassification.LOCAL_ONLY, frozenset({"nowhere"})
                    ),
                    HandleSetField("evidence_handles", 1, 4),
                ),
                identity_fields=("note",),
            )
        ),
    ],
)
def test_malformed_contracts_are_refused(build: object) -> None:
    with pytest.raises(TaskRefusedError) as raised:
        build()  # type: ignore[operator]
    assert raised.value.reason is RefusalReason.MALFORMED_CONTRACT


def test_contracts_are_immutable_values() -> None:
    contract = contract_for("classification_candidate", 1)
    with pytest.raises(AttributeError):
        contract.version = 2  # type: ignore[misc]
    assert replace(contract).digest == contract.digest


def test_placeholder_templates_are_marked_unwritten() -> None:
    for contract in CONTRACTS.values():
        assert contract.prompt_template == unwritten_template(f"sci_{contract.task_kind.value}")
