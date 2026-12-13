"""Candidate validation: a model-produced document against its contract and task input.

The candidate is untrusted. `validate_candidate_text` parses it (refusing
duplicate keys, `NaN`/`Infinity` and every non-integer number) and
`validate_candidate` checks a parsed document. Every problem found is reported
as a closed `RejectionReason`; the reasons are sorted and unique, so the answer
is deterministic. A rejected candidate carries no output at all.

Checks: schema conformance (closed keys; an unknown key is `unknown_key`, a key
in `AUTHORITY_CLAIM_KEYS` anywhere is `authority_claim`), the declared task kind
and contract version, enum membership, evidence handles drawn only from the
task input (`invented_evidence`), spans inside the handle's extent, bounded
counts and text, basis points as integers 0..10000 (`float_value` for any
non-integer number), the duplicate rule of the contract, and a verbatim-copy
tripwire from `local_only` input text into a `cloud_eligible` output field
(`classification_violation`).

An accepted candidate is stamped `EpistemicClass.CANDIDATE`, never a fact. This
module exposes nothing that promotes it: promotion is an authorized human
disposition elsewhere (SCI-WP03).
"""

from __future__ import annotations

import hashlib
import json
import numbers
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_local_tasks.contracts import (
    BasisPointsField,
    EnumField,
    HandleField,
    HandleSetField,
    ItemField,
    SpanField,
    TaskContract,
)
from my_pa.domain.sci_local_tasks.envelope import TaskEnvelope
from my_pa.domain.sci_local_tasks.vocabulary import (
    AUTHORITY_CLAIM_KEYS,
    BASIS_POINTS_MAX,
    LEAK_WINDOW_CHARACTERS,
    MAX_CANDIDATE_CHARACTERS,
    Decision,
    DuplicatePolicy,
    EpistemicClass,
    FieldClassification,
    RejectionReason,
    SciTaskKind,
    is_handle,
)

__all__ = [
    "CANDIDATE_DOMAIN",
    "TOP_LEVEL_KEYS",
    "AcceptedCandidate",
    "CandidateValidation",
    "validate_candidate",
    "validate_candidate_text",
]

CANDIDATE_DOMAIN: Final = b"sci-local-task-candidate-v1\n"
TOP_LEVEL_KEYS: Final = frozenset({"task_kind", "contract_version", "items"})
_SPAN_KEYS: Final = frozenset({"handle", "start_cp", "end_cp"})
_MAX_DEPTH: Final = 8
_SCHEMA_VERSION: Final = 1


@dataclass(frozen=True, slots=True)
class AcceptedCandidate:
    """A validated candidate: canonical items, provenance digests, class `candidate` only."""

    epistemic_class: EpistemicClass
    task_kind: SciTaskKind
    contract_digest: str
    envelope_digest: str
    #: Each accepted item as canonical JSON text, in canonical order.
    items: tuple[str, ...]
    digest: str

    def __post_init__(self) -> None:
        if self.epistemic_class is not EpistemicClass.CANDIDATE:
            raise ValueError("a local-model output is only ever a candidate")


@dataclass(frozen=True, slots=True)
class CandidateValidation:
    """Accepted with its candidate and no reason, or rejected with reasons and nothing usable."""

    decision: Decision
    reasons: tuple[RejectionReason, ...]
    candidate: AcceptedCandidate | None

    def __post_init__(self) -> None:
        accepted = self.decision is Decision.ACCEPTED
        if accepted != (self.candidate is not None) or accepted == bool(self.reasons):
            raise ValueError("accepted iff a candidate and no reason")


class _FloatToken:
    """A parsed non-integer number or constant, kept so the walk can name it."""

    __slots__ = ()


_FLOAT_TOKEN: Final = _FloatToken()


def _rejected(reasons: set[RejectionReason]) -> CandidateValidation:
    ordered = tuple(sorted(reasons, key=lambda reason: reason.value))
    return CandidateValidation(Decision.REJECTED, ordered, None)


def validate_candidate_text(
    contract: TaskContract, envelope: TaskEnvelope, text: object
) -> CandidateValidation:
    """Parse untrusted JSON text strictly, then `validate_candidate`."""
    if type(text) is not str:
        return _rejected({RejectionReason.MALFORMED_JSON})
    if len(text) > MAX_CANDIDATE_CHARACTERS:
        return _rejected({RejectionReason.OVERSIZED_CANDIDATE})
    duplicate_keys: list[str] = []

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                duplicate_keys.append(key)
            result[key] = value
        return result

    try:
        document = json.loads(
            text,
            object_pairs_hook=pairs,
            parse_float=lambda _token: _FLOAT_TOKEN,
            parse_constant=lambda _token: _FLOAT_TOKEN,
        )
    except (ValueError, RecursionError):
        return _rejected({RejectionReason.MALFORMED_JSON})
    if duplicate_keys:
        return _rejected({RejectionReason.DUPLICATE_KEY})
    return validate_candidate(contract, envelope, document)


def _scan(value: object, depth: int, reasons: set[RejectionReason]) -> None:
    """Flag every non-JSON value, number that is not an integer, and authority key."""
    if depth > _MAX_DEPTH:
        reasons.add(RejectionReason.WRONG_TYPE)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                reasons.add(RejectionReason.WRONG_TYPE)
            elif key in AUTHORITY_CLAIM_KEYS:
                reasons.add(RejectionReason.AUTHORITY_CLAIM)
            _scan(item, depth + 1, reasons)
    elif isinstance(value, list):
        for item in value:
            _scan(item, depth + 1, reasons)
    elif value is None or isinstance(value, str | int):
        return
    elif value is _FLOAT_TOKEN or isinstance(value, numbers.Number):
        reasons.add(RejectionReason.FLOAT_VALUE)
    else:
        reasons.add(RejectionReason.WRONG_TYPE)


def _check_keys(
    document: Mapping[str, object], expected: frozenset[str], reasons: set[RejectionReason]
) -> None:
    for key in document:
        if key not in expected and key not in AUTHORITY_CLAIM_KEYS:
            reasons.add(RejectionReason.UNKNOWN_KEY)
    if not expected <= document.keys():
        reasons.add(RejectionReason.MISSING_KEY)


def _number_reason(value: object) -> RejectionReason:
    if value is _FLOAT_TOKEN or (isinstance(value, numbers.Number) and not isinstance(value, int)):
        return RejectionReason.FLOAT_VALUE
    return RejectionReason.WRONG_TYPE


def _leaks(text: str, envelope: TaskEnvelope) -> bool:
    """Whether `text` repeats `LEAK_WINDOW_CHARACTERS` consecutive code points of local text."""
    local = [
        source.value
        for source in envelope.texts.values()
        if source.classification is FieldClassification.LOCAL_ONLY
    ]
    if not local:
        return False
    last = len(text) - LEAK_WINDOW_CHARACTERS
    for start in range(last + 1):
        window = text[start : start + LEAK_WINDOW_CHARACTERS]
        if any(window in value for value in local):
            return True
    return False


def _field(
    spec: ItemField,
    value: object,
    envelope: TaskEnvelope,
    policy: DuplicatePolicy,
    reasons: set[RejectionReason],
) -> object:
    """Check one item field; return its normalized value (meaningful only if no reason)."""
    if isinstance(spec, HandleField):
        if not is_handle(value):
            reasons.add(RejectionReason.WRONG_TYPE)
        elif value not in envelope.handles:
            reasons.add(RejectionReason.INVENTED_EVIDENCE)
        return value
    if isinstance(spec, HandleSetField):
        if not isinstance(value, list):
            reasons.add(RejectionReason.WRONG_TYPE)
            return value
        if len(value) > spec.max_count:
            reasons.add(RejectionReason.COUNT_EXCEEDED)
        handles: set[str] = set()
        for handle in value:
            if not is_handle(handle):
                reasons.add(RejectionReason.WRONG_TYPE)
                continue
            if handle not in envelope.handles:
                reasons.add(RejectionReason.INVENTED_EVIDENCE)
            if handle in handles and policy is DuplicatePolicy.REJECT:
                reasons.add(RejectionReason.DUPLICATE_ITEM)
            handles.add(handle)
        if len(handles) < spec.min_count:
            reasons.add(RejectionReason.COUNT_BELOW_MINIMUM)
        return sorted(handles)
    if isinstance(spec, EnumField):
        if type(value) is not str:
            reasons.add(RejectionReason.WRONG_TYPE)
        elif value not in spec.values:
            reasons.add(RejectionReason.ENUM_VIOLATION)
        return value
    if isinstance(spec, BasisPointsField):
        if type(value) is not int:
            reasons.add(_number_reason(value))
        elif not 0 <= value <= BASIS_POINTS_MAX:
            reasons.add(RejectionReason.BASIS_POINTS_OUT_OF_RANGE)
        return value
    if isinstance(spec, SpanField):
        if not isinstance(value, dict):
            reasons.add(RejectionReason.WRONG_TYPE)
            return value
        _check_keys(value, _SPAN_KEYS, reasons)
        handle, start, end = value.get("handle"), value.get("start_cp"), value.get("end_cp")
        if not is_handle(handle):
            reasons.add(RejectionReason.WRONG_TYPE)
            return value
        extent = envelope.handles.get(str(handle))
        if extent is None:
            reasons.add(RejectionReason.INVENTED_EVIDENCE)
        if type(start) is not int:
            reasons.add(_number_reason(start))
            return value
        if type(end) is not int:
            reasons.add(_number_reason(end))
            return value
        if (
            start < 0
            or end <= start
            or end - start > spec.max_span_characters
            or (extent is not None and end > extent)
        ):
            reasons.add(RejectionReason.SPAN_OUT_OF_BOUNDS)
        return {"handle": handle, "start_cp": start, "end_cp": end}
    # The remaining member of ItemField: OutputTextField.
    if type(value) is not str:
        reasons.add(RejectionReason.WRONG_TYPE)
        return value
    if not value.strip() or len(value) > spec.max_characters:
        reasons.add(RejectionReason.TEXT_OUT_OF_BOUNDS)
    if spec.classification is FieldClassification.CLOUD_ELIGIBLE and _leaks(value, envelope):
        reasons.add(RejectionReason.CLASSIFICATION_VIOLATION)
    return value


def validate_candidate(
    contract: TaskContract, envelope: TaskEnvelope, document: object
) -> CandidateValidation:
    """Accept `document` as a candidate under `contract` for `envelope`, or reject it."""
    reasons: set[RejectionReason] = set()
    if (
        envelope.contract_digest != contract.digest
        or envelope.task_kind is not contract.task_kind
        or envelope.contract_version != contract.version
    ):
        reasons.add(RejectionReason.CONTRACT_MISMATCH)
    if not isinstance(document, dict):
        reasons.add(RejectionReason.NOT_AN_OBJECT)
        return _rejected(reasons)
    _scan(document, 0, reasons)
    _check_keys(document, TOP_LEVEL_KEYS, reasons)
    version = document.get("contract_version")
    if document.get("task_kind") != contract.task_kind.value or not (
        type(version) is int and version == contract.version
    ):
        reasons.add(RejectionReason.CONTRACT_MISMATCH)

    schema = contract.output_schema
    fields = {spec.name: spec for spec in schema.item_fields}
    raw_items = document.get("items")
    normalized: list[dict[str, object]] = []
    if not isinstance(raw_items, list):
        reasons.add(RejectionReason.WRONG_TYPE)
    else:
        if len(raw_items) > schema.max_items:
            reasons.add(RejectionReason.COUNT_EXCEEDED)
        for raw in raw_items:
            if not isinstance(raw, dict):
                reasons.add(RejectionReason.WRONG_TYPE)
                continue
            _check_keys(raw, frozenset(fields), reasons)
            normalized.append(
                {
                    name: _field(spec, raw[name], envelope, schema.duplicate_policy, reasons)
                    for name, spec in fields.items()
                    if name in raw
                }
            )
    if reasons:
        return _rejected(reasons)

    by_identity: dict[str, str] = {}
    kept: set[str] = set()
    for item in normalized:
        full = canonical_json(item)
        identity = canonical_json({name: item[name] for name in schema.identity_fields})
        seen = by_identity.get(identity)
        if seen is None:
            by_identity[identity] = full
            kept.add(full)
        elif seen != full or schema.duplicate_policy is DuplicatePolicy.REJECT:
            reasons.add(RejectionReason.DUPLICATE_ITEM)
    if reasons:
        return _rejected(reasons)

    items = tuple(sorted(kept))
    digest_document = {
        "schema_version": _SCHEMA_VERSION,
        "epistemic_class": EpistemicClass.CANDIDATE.value,
        "task_kind": contract.task_kind.value,
        "contract_digest": contract.digest,
        "envelope_digest": envelope.digest,
        "items": list(items),
    }
    digest = hashlib.sha256(
        CANDIDATE_DOMAIN + canonical_json(digest_document).encode("utf-8")
    ).hexdigest()
    return CandidateValidation(
        Decision.ACCEPTED,
        (),
        AcceptedCandidate(
            epistemic_class=EpistemicClass.CANDIDATE,
            task_kind=contract.task_kind,
            contract_digest=contract.digest,
            envelope_digest=envelope.digest,
            items=items,
            digest=digest,
        ),
    )
