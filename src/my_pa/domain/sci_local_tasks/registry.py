"""The closed registry of SCI local task contracts (version 1 of each kind).

`contract_for` is the only lookup: an unknown kind is `unknown_task_kind`, a
version other than the registered one is `contract_version_mismatch`. Nothing
falls back to another kind or version.

Prompt templates are not authored in this slice. Each registered contract binds
a *placeholder* template identity whose digest is SHA-256 over
`b"sci-local-task-template-unwritten-v1\\n"` plus the template id, so no real
template can match it by accident. A route that authors a template registers a
new contract version carrying the real template digest (a different contract
digest). All field names, enum tokens and bounds are provisional.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from my_pa.domain.sci_local_tasks.contracts import (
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
)
from my_pa.domain.sci_local_tasks.vocabulary import (
    DuplicatePolicy,
    FieldClassification,
    RefusalReason,
    SciTaskKind,
    TaskRefusedError,
    parse_token,
)
from my_pa.domain.sci_situations.vocabulary import QuestionFamily

__all__ = [
    "CONTRACTS",
    "UNWRITTEN_TEMPLATE_DOMAIN",
    "contract_for",
    "unwritten_template",
]

UNWRITTEN_TEMPLATE_DOMAIN: Final = b"sci-local-task-template-unwritten-v1\n"

_CONFIDENCE: Final = BasisPointsField("confidence_bp")
_CONTEXT_NOTE: Final = InputTextField(
    "context_note", 1_000, FieldClassification.CLOUD_ELIGIBLE, required=False
)
_LOCAL_EXCERPT: Final = InputTextField(
    "local_excerpt", 8_000, FieldClassification.LOCAL_ONLY, required=False
)


def unwritten_template(template_id: str) -> PromptTemplateIdentity:
    """The placeholder identity of a template this slice does not author (version 1)."""
    digest = hashlib.sha256(UNWRITTEN_TEMPLATE_DOMAIN + template_id.encode("ascii")).hexdigest()
    return PromptTemplateIdentity(template_id, 1, digest)


def _contract(
    kind: SciTaskKind, input_schema: InputSchema, output_schema: OutputSchema
) -> TaskContract:
    return TaskContract(
        task_kind=kind,
        version=1,
        input_schema=input_schema,
        output_schema=output_schema,
        prompt_template=unwritten_template(f"sci_{kind.value}"),
        routing_hint=RoutingHint(kind),
    )


_RELATION_PROPOSAL: Final = _contract(
    SciTaskKind.RELATION_PROPOSAL,
    InputSchema(32, 100_000, (_CONTEXT_NOTE, _LOCAL_EXCERPT)),
    OutputSchema(
        16,
        (
            HandleField("from_handle"),
            HandleField("to_handle"),
            EnumField(
                "relation_type",
                frozenset(
                    {"depends_on", "blocks", "supersedes", "same_subject", "related_context"}
                ),
            ),
            HandleSetField("evidence_handles", 1, 8),
            _CONFIDENCE,
        ),
        ("from_handle", "to_handle", "relation_type"),
        DuplicatePolicy.COLLAPSE,
    ),
)

_ENTITY_DISAMBIGUATION: Final = _contract(
    SciTaskKind.ENTITY_DISAMBIGUATION,
    InputSchema(32, 100_000, (_CONTEXT_NOTE, _LOCAL_EXCERPT)),
    OutputSchema(
        16,
        (
            HandleField("mention_handle"),
            HandleField("candidate_handle"),
            EnumField(
                "match", frozenset({"same_entity", "different_entity", "insufficient_evidence"})
            ),
            HandleSetField("evidence_handles", 1, 8),
            _CONFIDENCE,
        ),
        ("mention_handle", "candidate_handle"),
        DuplicatePolicy.REJECT,
    ),
)

_EVIDENCE_SPAN_EXTRACTION: Final = _contract(
    SciTaskKind.EVIDENCE_SPAN_EXTRACTION,
    InputSchema(16, 100_000, (_CONTEXT_NOTE,)),
    OutputSchema(
        32,
        (
            SpanField("span", 2_000),
            EnumField(
                "span_role",
                frozenset(
                    {
                        "date_commitment",
                        "dependency_statement",
                        "risk_statement",
                        "decision_statement",
                        "quantity_statement",
                    }
                ),
            ),
            _CONFIDENCE,
        ),
        ("span", "span_role"),
        DuplicatePolicy.COLLAPSE,
    ),
)

_SITUATION_SUMMARY_CANDIDATE: Final = _contract(
    SciTaskKind.SITUATION_SUMMARY_CANDIDATE,
    InputSchema(
        32,
        100_000,
        (
            InputTextField("question", 500, FieldClassification.CLOUD_ELIGIBLE, required=True),
            _CONTEXT_NOTE,
            _LOCAL_EXCERPT,
        ),
    ),
    OutputSchema(
        3,
        (
            OutputTextField(
                "summary",
                600,
                FieldClassification.CLOUD_ELIGIBLE,
                frozenset({"question", "context_note"}),
            ),
            EnumField("question_family", frozenset(family.value for family in QuestionFamily)),
            HandleSetField("evidence_handles", 1, 16),
            _CONFIDENCE,
        ),
        ("question_family", "summary"),
        DuplicatePolicy.REJECT,
    ),
)

_CLASSIFICATION_CANDIDATE: Final = _contract(
    SciTaskKind.CLASSIFICATION_CANDIDATE,
    InputSchema(32, 100_000, (_CONTEXT_NOTE, _LOCAL_EXCERPT)),
    OutputSchema(
        32,
        (
            HandleField("subject_handle"),
            EnumField(
                "label",
                frozenset(
                    {
                        "schedule",
                        "cost",
                        "design",
                        "procurement",
                        "safety_quality",
                        "permits_external",
                        "commissioning_closeout",
                        "communications",
                        "other",
                    }
                ),
            ),
            HandleSetField("evidence_handles", 1, 8),
            _CONFIDENCE,
        ),
        ("subject_handle",),
        DuplicatePolicy.COLLAPSE,
    ),
)

#: Every registered contract, one version per kind. Closed: no runtime registration.
CONTRACTS: Final[Mapping[SciTaskKind, TaskContract]] = MappingProxyType(
    {
        contract.task_kind: contract
        for contract in (
            _RELATION_PROPOSAL,
            _ENTITY_DISAMBIGUATION,
            _EVIDENCE_SPAN_EXTRACTION,
            _SITUATION_SUMMARY_CANDIDATE,
            _CLASSIFICATION_CANDIDATE,
        )
    }
)


def contract_for(task_kind: object, version: object) -> TaskContract:
    """The registered contract for `(task_kind, version)`; refuse anything else."""
    kind = parse_token(SciTaskKind, task_kind, RefusalReason.UNKNOWN_TASK_KIND)
    contract = CONTRACTS.get(kind)
    if contract is None:
        raise TaskRefusedError(RefusalReason.UNKNOWN_TASK_KIND, "task kind is not registered")
    if type(version) is not int or version != contract.version:
        raise TaskRefusedError(
            RefusalReason.CONTRACT_VERSION_MISMATCH, "contract version is not registered"
        )
    return contract
