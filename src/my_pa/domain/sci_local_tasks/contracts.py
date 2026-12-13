"""Source-free local task contracts: input schema, output schema, prompt identity, digest.

A contract is a value. Its input carries opaque evidence handles (each with a
code-point extent, never its text) and a bounded set of text fields, each
flagged with a `FieldClassification`; only a `local_only` field may hold raw
source text. Its output schema is a closed item shape: closed enums, bounded
counts, required evidence, and confidence as integer basis points.

Construction fails closed (`TaskRefusedError`): a contract cannot declare an
authority-claim field, an item without evidence, or a `cloud_eligible` output
text derived from a `local_only` input (`classification_violation`).

`contract_digest` is SHA-256 over the ADR-014 canonical JSON of
`contract_document` (reused from `my_pa.domain.lineage.canonical`) under the
domain prefix `b"sci-local-task-contract-v1\\n"`. The routing hint names the
task kind only: the LMO route and model are chosen elsewhere.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_local_tasks.vocabulary import (
    AUTHORITY_CLAIM_KEYS,
    DuplicatePolicy,
    FieldClassification,
    RefusalReason,
    SciTaskKind,
    TaskRefusedError,
    is_name,
)

__all__ = [
    "CONTRACT_DOMAIN",
    "BasisPointsField",
    "EnumField",
    "HandleField",
    "HandleSetField",
    "InputSchema",
    "InputTextField",
    "ItemField",
    "OutputSchema",
    "OutputTextField",
    "PromptTemplateIdentity",
    "RoutingHint",
    "SpanField",
    "TaskContract",
    "contract_document",
]

CONTRACT_DOMAIN: Final = b"sci-local-task-contract-v1\n"
_SCHEMA_VERSION: Final = 1
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")


def _malformed(detail: str) -> TaskRefusedError:
    return TaskRefusedError(RefusalReason.MALFORMED_CONTRACT, detail)


def _positive(value: object, what: str) -> None:
    if type(value) is not int or value < 1:
        raise _malformed(f"{what} must be an integer of at least 1")


def _name(value: object, what: str) -> None:
    if not is_name(value):
        raise _malformed(f"{what} must be a lower snake case name")
    if value in AUTHORITY_CLAIM_KEYS:
        raise _malformed(f"{what} may not be an authority-claim key")


@dataclass(frozen=True, slots=True)
class InputTextField:
    """One bounded text input. Only a `local_only` field may carry raw source text."""

    name: str
    max_characters: int
    classification: FieldClassification
    required: bool

    def __post_init__(self) -> None:
        _name(self.name, "input text field name")
        _positive(self.max_characters, "max_characters")
        if type(self.classification) is not FieldClassification or type(self.required) is not bool:
            raise _malformed("input text field needs a classification member and a bool")

    def document(self) -> dict[str, object]:
        return {
            "name": self.name,
            "max_characters": self.max_characters,
            "classification": self.classification.value,
            "required": self.required,
        }


@dataclass(frozen=True, slots=True)
class InputSchema:
    """Opaque evidence handles (with extents) and the named text inputs."""

    max_handles: int
    max_extent_characters: int
    text_fields: tuple[InputTextField, ...]

    def __post_init__(self) -> None:
        _positive(self.max_handles, "max_handles")
        _positive(self.max_extent_characters, "max_extent_characters")
        names = [text.name for text in self.text_fields]
        if any(type(text) is not InputTextField for text in self.text_fields) or len(
            set(names)
        ) != len(names):
            raise _malformed("input text fields are unique InputTextField values")

    def text_field(self, name: str) -> InputTextField | None:
        for text in self.text_fields:
            if text.name == name:
                return text
        return None

    def document(self) -> dict[str, object]:
        return {
            "max_handles": self.max_handles,
            "max_extent_characters": self.max_extent_characters,
            "text_fields": sorted(
                (text.document() for text in self.text_fields), key=lambda d: str(d["name"])
            ),
        }


@dataclass(frozen=True, slots=True)
class HandleField:
    """One opaque handle that must be one of the task input's handles."""

    name: str

    def document(self) -> dict[str, object]:
        return {"type": "handle", "name": self.name}


@dataclass(frozen=True, slots=True)
class HandleSetField:
    """A bounded set of input handles; `min_count >= 1` makes it required evidence."""

    name: str
    min_count: int
    max_count: int

    def __post_init__(self) -> None:
        if type(self.min_count) is not int or self.min_count < 0:
            raise _malformed("min_count must be a non-negative integer")
        _positive(self.max_count, "max_count")
        if self.min_count > self.max_count:
            raise _malformed("min_count exceeds max_count")

    def document(self) -> dict[str, object]:
        return {
            "type": "handle_set",
            "name": self.name,
            "min_count": self.min_count,
            "max_count": self.max_count,
        }


@dataclass(frozen=True, slots=True)
class EnumField:
    """A closed token; any other value is `enum_violation`."""

    name: str
    values: frozenset[str]

    def __post_init__(self) -> None:
        if not self.values or any(not is_name(value) for value in self.values):
            raise _malformed("an enum field has lower snake case values")

    def document(self) -> dict[str, object]:
        return {"type": "enum", "name": self.name, "values": sorted(self.values)}


@dataclass(frozen=True, slots=True)
class BasisPointsField:
    """Confidence as an integer 0..10000; a float is never accepted."""

    name: str

    def document(self) -> dict[str, object]:
        return {"type": "basis_points", "name": self.name}


@dataclass(frozen=True, slots=True)
class SpanField:
    """`{handle, start_cp, end_cp}` inside the handle's declared extent; the handle is evidence."""

    name: str
    max_span_characters: int

    def __post_init__(self) -> None:
        _positive(self.max_span_characters, "max_span_characters")

    def document(self) -> dict[str, object]:
        return {"type": "span", "name": self.name, "max_span_characters": self.max_span_characters}


@dataclass(frozen=True, slots=True)
class OutputTextField:
    """Bounded model-written text, its classification and the inputs it may draw on."""

    name: str
    max_characters: int
    classification: FieldClassification
    derived_from: frozenset[str]

    def __post_init__(self) -> None:
        _positive(self.max_characters, "max_characters")
        if type(self.classification) is not FieldClassification:
            raise _malformed("output text field needs a classification member")

    def document(self) -> dict[str, object]:
        return {
            "type": "text",
            "name": self.name,
            "max_characters": self.max_characters,
            "classification": self.classification.value,
            "derived_from": sorted(self.derived_from),
        }


ItemField = (
    HandleField | HandleSetField | EnumField | BasisPointsField | SpanField | OutputTextField
)
_ITEM_FIELD_TYPES: Final = (
    HandleField,
    HandleSetField,
    EnumField,
    BasisPointsField,
    SpanField,
    OutputTextField,
)


@dataclass(frozen=True, slots=True)
class OutputSchema:
    """The closed item shape of a candidate, its count bounds and its duplicate rule.

    `identity_fields` name an item's identity: two items with one identity and
    different content are always `duplicate_item`; identical items collapse or
    are rejected per `duplicate_policy`.
    """

    max_items: int
    item_fields: tuple[ItemField, ...]
    identity_fields: tuple[str, ...]
    duplicate_policy: DuplicatePolicy

    def __post_init__(self) -> None:
        _positive(self.max_items, "max_items")
        if not self.item_fields or any(
            not isinstance(item, _ITEM_FIELD_TYPES) for item in self.item_fields
        ):
            raise _malformed("an output schema has typed item fields")
        names = [item.name for item in self.item_fields]
        for name in names:
            _name(name, "item field name")
        if len(set(names)) != len(names):
            raise _malformed("item field names are unique")
        if not self.identity_fields or not set(self.identity_fields) <= set(names):
            raise _malformed("identity fields are item fields")
        if not any(
            isinstance(item, SpanField)
            or (isinstance(item, HandleSetField) and item.min_count >= 1)
            for item in self.item_fields
        ):
            raise _malformed("every item requires evidence (a span or a required handle set)")
        if type(self.duplicate_policy) is not DuplicatePolicy:
            raise _malformed("duplicate_policy must be a DuplicatePolicy member")

    def document(self) -> dict[str, object]:
        return {
            "max_items": self.max_items,
            "item_fields": sorted(
                (item.document() for item in self.item_fields), key=lambda d: str(d["name"])
            ),
            "identity_fields": sorted(self.identity_fields),
            "duplicate_policy": self.duplicate_policy.value,
        }


@dataclass(frozen=True, slots=True)
class PromptTemplateIdentity:
    """Which prompt template a route must use: id, version and SHA-256 of its text."""

    template_id: str
    version: int
    digest: str

    def __post_init__(self) -> None:
        if not is_name(self.template_id):
            raise _malformed("template_id must be a lower snake case name")
        _positive(self.version, "template version")
        if type(self.digest) is not str or not _SHA256_HEX.fullmatch(self.digest):
            raise _malformed("template digest must be lower-case SHA-256 hex")

    def document(self) -> dict[str, object]:
        return {"template_id": self.template_id, "version": self.version, "digest": self.digest}


@dataclass(frozen=True, slots=True)
class RoutingHint:
    """The task kind only. A route, model and budget are chosen by the LMO router elsewhere."""

    task_kind: SciTaskKind

    def document(self) -> dict[str, object]:
        return {"task_kind": self.task_kind.value}


@dataclass(frozen=True, slots=True)
class TaskContract:
    """One versioned local task contract and its canonical digest."""

    task_kind: SciTaskKind
    version: int
    input_schema: InputSchema
    output_schema: OutputSchema
    prompt_template: PromptTemplateIdentity
    routing_hint: RoutingHint
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        if type(self.task_kind) is not SciTaskKind:
            raise TaskRefusedError(RefusalReason.UNKNOWN_TASK_KIND, "task_kind is not a member")
        _positive(self.version, "contract version")
        if self.routing_hint.task_kind is not self.task_kind:
            raise _malformed("the routing hint names the contract's own task kind")
        for item in self.output_schema.item_fields:
            if not isinstance(item, OutputTextField):
                continue
            for source in sorted(item.derived_from):
                spec = self.input_schema.text_field(source)
                if spec is None:
                    raise _malformed("derived_from names an unknown input text field")
                if (
                    item.classification is FieldClassification.CLOUD_ELIGIBLE
                    and spec.classification is FieldClassification.LOCAL_ONLY
                ):
                    raise TaskRefusedError(
                        RefusalReason.CLASSIFICATION_VIOLATION,
                        "a cloud_eligible output cannot derive from a local_only input",
                    )
        document = canonical_json(contract_document(self)).encode("utf-8")
        object.__setattr__(self, "digest", hashlib.sha256(CONTRACT_DOMAIN + document).hexdigest())


def contract_document(contract: TaskContract) -> Mapping[str, object]:
    """The digested document of `contract`: every component, in canonical order."""
    return {
        "schema_version": _SCHEMA_VERSION,
        "task_kind": contract.task_kind.value,
        "version": contract.version,
        "input": contract.input_schema.document(),
        "output": contract.output_schema.document(),
        "prompt_template": contract.prompt_template.document(),
        "routing_hint": contract.routing_hint.document(),
    }
