"""The task envelope: the exact, order-independent input document of one local task.

`build_task_envelope` takes opaque evidence handles (each with its code-point
extent, never its text) and named text inputs (each with the classification the
caller asserts for it) and returns the input document and its digest. Handles
are sorted and text fields are keyed by name, so the same inputs in any order
give one document and one digest.

Fail closed (`TaskRefusedError`):

* more handles than the contract allows, an extent beyond its bound, or text
  longer than its field: `oversized_input`;
* text whose asserted classification differs from its field's (for example
  `local_only` text offered to a `cloud_eligible` field): `classification_violation`;
* an unknown or missing required field, a duplicate or malformed handle or field,
  or a non-integer extent: `malformed_input`.

The document is kept as its ADR-014 canonical JSON text (strings NFC-normalized)
and the digest is SHA-256 over `b"sci-local-task-envelope-v1\\n"` and that text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_local_tasks.contracts import TaskContract
from my_pa.domain.sci_local_tasks.vocabulary import (
    FieldClassification,
    RefusalReason,
    SciTaskKind,
    TaskRefusedError,
    is_handle,
    is_name,
)

__all__ = [
    "ENVELOPE_DOMAIN",
    "EvidenceHandle",
    "TaskEnvelope",
    "TextInput",
    "build_task_envelope",
]

ENVELOPE_DOMAIN: Final = b"sci-local-task-envelope-v1\n"
_SCHEMA_VERSION: Final = 1


@dataclass(frozen=True, slots=True)
class EvidenceHandle:
    """An opaque evidence handle and the code-point length of the text it names."""

    handle: str
    extent_characters: int


@dataclass(frozen=True, slots=True)
class TextInput:
    """One named text input and the classification its supplier asserts for it."""

    name: str
    value: str = field(repr=False)
    classification: FieldClassification


@dataclass(frozen=True, slots=True)
class TaskEnvelope:
    """The exact input of one task: its contract, its document and the document digest."""

    task_kind: SciTaskKind
    contract_version: int
    contract_digest: str
    handles: Mapping[str, int]
    texts: Mapping[str, TextInput] = field(repr=False)
    #: The exact input document as ADR-014 canonical JSON text (what the digest covers).
    canonical_document: str = field(repr=False)
    digest: str


def _refuse(reason: RefusalReason, detail: str) -> TaskRefusedError:
    return TaskRefusedError(reason, detail)


def build_task_envelope(
    contract: TaskContract,
    handles: Iterable[EvidenceHandle],
    texts: Iterable[TextInput] = (),
) -> TaskEnvelope:
    """The canonical input document and digest of a task under `contract`."""
    schema = contract.input_schema
    extents: dict[str, int] = {}
    for item in handles:
        if type(item) is not EvidenceHandle or not is_handle(item.handle):
            raise _refuse(RefusalReason.MALFORMED_INPUT, "a handle is not an opaque token")
        if type(item.extent_characters) is not int or item.extent_characters < 1:
            raise _refuse(RefusalReason.MALFORMED_INPUT, "an extent is a positive integer")
        if item.extent_characters > schema.max_extent_characters:
            raise _refuse(RefusalReason.OVERSIZED_INPUT, "an extent exceeds the contract bound")
        if item.handle in extents:
            raise _refuse(RefusalReason.MALFORMED_INPUT, "a handle is supplied twice")
        extents[item.handle] = item.extent_characters
        if len(extents) > schema.max_handles:
            raise _refuse(RefusalReason.OVERSIZED_INPUT, "more handles than the contract allows")
    if not extents:
        raise _refuse(RefusalReason.MALFORMED_INPUT, "a task carries at least one handle")

    supplied: dict[str, TextInput] = {}
    for text in texts:
        if type(text) is not TextInput or not is_name(text.name) or type(text.value) is not str:
            raise _refuse(RefusalReason.MALFORMED_INPUT, "a text input is malformed")
        spec = schema.text_field(text.name)
        if spec is None:
            raise _refuse(RefusalReason.MALFORMED_INPUT, "a text input names no contract field")
        if text.name in supplied:
            raise _refuse(RefusalReason.MALFORMED_INPUT, "a text input is supplied twice")
        if type(text.classification) is not FieldClassification:
            raise _refuse(
                RefusalReason.CLASSIFICATION_VIOLATION, "a text input carries no classification"
            )
        if text.classification is not spec.classification:
            raise _refuse(
                RefusalReason.CLASSIFICATION_VIOLATION,
                "a text input's classification differs from its field's",
            )
        if not text.value.strip():
            raise _refuse(RefusalReason.MALFORMED_INPUT, "a text input is blank")
        if len(text.value) > spec.max_characters:
            raise _refuse(RefusalReason.OVERSIZED_INPUT, "a text input exceeds its field bound")
        supplied[text.name] = text
    for spec in schema.text_fields:
        if spec.required and spec.name not in supplied:
            raise _refuse(RefusalReason.MALFORMED_INPUT, "a required text input is missing")

    ordered_handles = sorted(extents)
    document: dict[str, object] = {
        "schema_version": _SCHEMA_VERSION,
        "task_kind": contract.task_kind.value,
        "contract_version": contract.version,
        "contract_digest": contract.digest,
        "handles": [[handle, extents[handle]] for handle in ordered_handles],
        "texts": {
            name: {
                "classification": supplied[name].classification.value,
                "value": supplied[name].value,
            }
            for name in sorted(supplied)
        },
    }
    canonical_document = canonical_json(document)
    digest = hashlib.sha256(ENVELOPE_DOMAIN + canonical_document.encode("utf-8")).hexdigest()
    return TaskEnvelope(
        task_kind=contract.task_kind,
        contract_version=contract.version,
        contract_digest=contract.digest,
        handles=MappingProxyType({handle: extents[handle] for handle in ordered_handles}),
        texts=MappingProxyType({name: supplied[name] for name in sorted(supplied)}),
        canonical_document=canonical_document,
        digest=digest,
    )
