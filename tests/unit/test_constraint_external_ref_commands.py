"""WP-CEREF: the four `constraint_external_refs.*` commands and their shape rules.

Pure construction tests: no database, no transport. What a malformed request
reaches is `InvalidRequestError`, before any handler runs.
"""

from __future__ import annotations

from typing import Any, Final

import pytest

from my_pa.application.commands import (
    BindConstraintExternalRefs,
    ListConstraintExternalRefs,
    ResolveConstraintExternalRefs,
    UnbindConstraintExternalRef,
)
from my_pa.application.errors import InvalidRequestError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import (
    Capability,
    is_destructive_capability,
    is_write_capability,
    permitted_purposes,
)
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.project_controls.external_ref import (
    MAX_EXTERNAL_REF_BATCH,
    MAX_EXTERNAL_ROW_KEY,
    MAX_EXTERNAL_SCOPE,
    is_opaque_external_token,
)
from my_pa.domain.source.registry import issue_identifier

SCOPE: Final = "sharepoint:site/drive/file"
PROJECT: Final = issue_identifier(IdKind.PROJECT)
CONSTRAINT: Final = issue_identifier(IdKind.PROJECT_CONSTRAINT)
REF: Final = issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF)


def _binding(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {"external_row_key": "xl:1.1", "constraint_id": CONSTRAINT}
    values.update(overrides)
    return values


# --- the shared token rule -----------------------------------------------------


@pytest.mark.parametrize("value", ["xl:1.1", "a", "sharepoint:site/drive/file", "x" * 256])
def test_an_opaque_token_is_one_to_the_limit_with_no_whitespace(value: str) -> None:
    assert is_opaque_external_token(value, MAX_EXTERNAL_ROW_KEY)


@pytest.mark.parametrize("value", ["", " ", "a b", "a\tb", "a\nb", "x" * 257, None, 7, b"x"])
def test_an_opaque_token_refuses_empty_spaced_long_and_non_string(value: object) -> None:
    assert not is_opaque_external_token(value, MAX_EXTERNAL_ROW_KEY)


# --- list ----------------------------------------------------------------------


def test_list_takes_a_project_alone() -> None:
    command = ListConstraintExternalRefs(project_id=PROJECT)
    assert command.include_retired is False
    assert command.external_scope is None
    assert command.constraint_id is None


def test_list_accepts_every_narrowing() -> None:
    command = ListConstraintExternalRefs(
        project_id=PROJECT,
        external_scope=SCOPE,
        constraint_id=CONSTRAINT,
        include_retired=True,
        limit=10,
    )
    assert command.constraint_id == CONSTRAINT


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_id": "prj_not-an-id"},
        {"project_id": CONSTRAINT},
        {"external_scope": "has space"},
        {"external_scope": "s" * (MAX_EXTERNAL_SCOPE + 1)},
        {"constraint_id": PROJECT},
        {"include_retired": "yes"},
        {"limit": 0},
    ],
)
def test_list_refuses_a_malformed_selector(overrides: dict[str, Any]) -> None:
    values: dict[str, Any] = {"project_id": PROJECT}
    values.update(overrides)
    with pytest.raises(InvalidRequestError):
        ListConstraintExternalRefs(**values)


# --- resolve -------------------------------------------------------------------


def test_resolve_takes_one_to_a_hundred_row_keys() -> None:
    keys = tuple(f"xl:{index}" for index in range(MAX_EXTERNAL_REF_BATCH))
    assert ResolveConstraintExternalRefs(PROJECT, SCOPE, keys).row_keys == keys


@pytest.mark.parametrize(
    "row_keys",
    [
        (),
        tuple(f"k{index}" for index in range(MAX_EXTERNAL_REF_BATCH + 1)),
        ("xl:1", "has space"),
        ("",),
        ["xl:1"],
    ],
)
def test_resolve_refuses_an_empty_oversized_or_malformed_key_list(row_keys: object) -> None:
    with pytest.raises(InvalidRequestError):
        ResolveConstraintExternalRefs(PROJECT, SCOPE, row_keys)  # type: ignore[arg-type]


def test_resolve_publishes_a_bounded_array_schema() -> None:
    schema: Any = ResolveConstraintExternalRefs.mcp_payload_properties["row_keys"]
    assert schema["type"] == "array"
    assert schema["maxItems"] == MAX_EXTERNAL_REF_BATCH
    assert schema["items"]["pattern"] == r"^\S+$"


# --- bind ----------------------------------------------------------------------


def test_bind_takes_a_batch_with_an_optional_label() -> None:
    command = BindConstraintExternalRefs(
        PROJECT, SCOPE, (_binding(), _binding(external_row_key="xl:1.2", external_row_label=None))
    )
    assert len(command.bindings) == 2


@pytest.mark.parametrize(
    "binding",
    [
        _binding(external_row_key="has space"),
        _binding(external_row_key=""),
        _binding(constraint_id="cst_not-an-id"),
        _binding(constraint_id=PROJECT),
        _binding(external_row_label=""),
        _binding(external_row_label="x" * 257),
        _binding(external_row_label=3),
        {"external_row_key": "xl:1.1"},
        {"constraint_id": CONSTRAINT},
        _binding(principal_id="prn_forged"),
        _binding(origin="operator"),
    ],
)
def test_bind_refuses_a_malformed_or_extra_field_binding(binding: dict[str, Any]) -> None:
    with pytest.raises(InvalidRequestError):
        BindConstraintExternalRefs(PROJECT, SCOPE, (binding,))


@pytest.mark.parametrize("count", [0, MAX_EXTERNAL_REF_BATCH + 1])
def test_bind_refuses_an_empty_or_oversized_batch(count: int) -> None:
    bindings = tuple(_binding(external_row_key=f"xl:{index}") for index in range(count))
    with pytest.raises(InvalidRequestError):
        BindConstraintExternalRefs(PROJECT, SCOPE, bindings)


def test_bind_schema_is_closed_and_requires_the_pair() -> None:
    schema: Any = BindConstraintExternalRefs.mcp_payload_properties["bindings"]
    item = schema["items"]
    assert item["additionalProperties"] is False
    assert set(item["required"]) == {"external_row_key", "constraint_id"}
    assert set(item["properties"]) == {"external_row_key", "constraint_id", "external_row_label"}


# --- unbind --------------------------------------------------------------------


def test_unbind_takes_a_ref_and_the_version_it_read() -> None:
    command = UnbindConstraintExternalRef(external_ref_id=REF, expected_version=1)
    assert command.expected_version == 1


@pytest.mark.parametrize(
    ("ref", "version"),
    [("cxr_short", 1), (CONSTRAINT, 1), (REF, -1), (REF, True)],
    # Explicit ids: the identifiers are issued at import, so generated ids would
    # differ between xdist workers and fail collection.
    ids=["short-ref", "wrong-kind", "negative-version", "bool-version"],
)
def test_unbind_refuses_a_malformed_ref_or_version(ref: str, version: object) -> None:
    with pytest.raises(InvalidRequestError):
        UnbindConstraintExternalRef(external_ref_id=ref, expected_version=version)  # type: ignore[arg-type]


# --- none of the four carries a server-owned field ----------------------------


@pytest.mark.parametrize(
    "command",
    [
        ListConstraintExternalRefs,
        ResolveConstraintExternalRefs,
        BindConstraintExternalRefs,
        UnbindConstraintExternalRef,
    ],
)
def test_no_command_carries_a_principal_key_or_origin(command: type) -> None:
    fields = set(command.__dataclass_fields__)  # type: ignore[attr-defined]
    assert not fields & {"principal_id", "idempotency_key", "request_id", "purpose", "origin"}


# --- the vocabulary each capability sits in -----------------------------------


def test_the_two_reads_are_constraint_reads_and_not_writes() -> None:
    for capability in (
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST,
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE,
    ):
        assert permitted_purposes(capability) == frozenset({Purpose.CONSTRAINT_READ})
        assert not is_write_capability(capability)


def test_bind_is_an_additive_write_and_unbind_a_destructive_one() -> None:
    bind = Capability.CONSTRAINT_EXTERNAL_REFS_BIND
    unbind = Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND
    for capability in (bind, unbind):
        assert permitted_purposes(capability) == frozenset({Purpose.CONSTRAINT_AUTHORING})
        assert is_write_capability(capability)
    assert not is_destructive_capability(bind)
    assert is_destructive_capability(unbind)


def test_the_family_is_not_under_the_constraints_prefix() -> None:
    """A `constraints.` grant must not sweep the pairing capabilities in."""
    for capability in Capability:
        if capability.value.startswith("constraint_external_refs."):
            assert not capability.value.startswith("constraints.")
