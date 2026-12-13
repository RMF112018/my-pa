"""SCI-WP03 slice 1: stable situation identity (SCI-T018, ADR-025 decision 1).

Golden digest, ordering independence, single-component sensitivity, Principal
outside the document, closed tokens and fail-closed construction. Synthetic data.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_situations.identity import (
    IDENTITY_DOMAIN,
    SituationIdentity,
    TypedRef,
)
from my_pa.domain.sci_situations.vocabulary import (
    InvalidSciValueError,
    QuestionFamily,
    parse_token,
)

PROJECT_A = TypedRef(IdKind.PROJECT, "prj_alpha0001")
PROJECT_B = TypedRef(IdKind.PROJECT, "prj_bravo0002")
TASK = TypedRef(IdKind.TASK, "tsk_synthetic01")
COMMITMENT = TypedRef(IdKind.COMMITMENT, "cmt_synthetic01")


def _identity(**changes: object) -> SituationIdentity:
    values: dict[str, object] = {
        "principal_id": "prn_synthetic01",
        "question_family": QuestionFamily.OUTCOME_RISK,
        "scope": (PROJECT_A,),
        "roots": (TASK, COMMITMENT),
    }
    values.update(changes)
    return SituationIdentity(**values)  # type: ignore[arg-type]


def test_the_digest_is_the_domain_separated_canonical_document() -> None:
    identity = _identity()
    expected_document = {
        "schema_version": 1,
        "question_family": "outcome_risk",
        "scope": [{"kind": "prj", "id": "prj_alpha0001"}],
        "roots": [
            {"kind": "cmt", "id": "cmt_synthetic01"},
            {"kind": "tsk", "id": "tsk_synthetic01"},
        ],
    }
    assert identity.document() == expected_document
    canonical = json.dumps(expected_document, sort_keys=True, separators=(",", ":"))
    assert identity.canonical() == canonical == canonical_json(expected_document)
    assert identity.digest() == hashlib.sha256(IDENTITY_DOMAIN + canonical.encode()).hexdigest()
    assert IDENTITY_DOMAIN == b"sci-situation-identity-v1\n"


def test_input_order_never_changes_the_identity() -> None:
    first = _identity(roots=(TASK, COMMITMENT), scope=(PROJECT_A, PROJECT_B))
    second = _identity(roots=(COMMITMENT, TASK), scope=(PROJECT_B, PROJECT_A))
    assert first == second
    assert first.digest() == second.digest()
    assert first.roots == (COMMITMENT, TASK)


@pytest.mark.parametrize(
    "change",
    [
        {"question_family": QuestionFamily.CONFLICT},
        {"scope": (PROJECT_B,)},
        {"scope": (PROJECT_A, PROJECT_B)},
        {"roots": (TASK,)},
        {"roots": (TASK, TypedRef(IdKind.COMMITMENT, "cmt_synthetic02"))},
    ],
)
def test_every_document_component_moves_the_digest(change: dict[str, object]) -> None:
    assert _identity(**change).digest() != _identity().digest()


def test_the_same_native_root_in_two_projects_is_two_identities() -> None:
    assert _identity(scope=(PROJECT_A,)).digest() != _identity(scope=(PROJECT_B,)).digest()


def test_the_principal_keys_the_identity_but_is_not_in_the_document() -> None:
    mine = _identity()
    theirs = _identity(principal_id="prn_synthetic02")
    assert mine.digest() == theirs.digest()
    assert mine.key() != theirs.key()
    assert "principal" not in mine.canonical()


def test_the_document_holds_no_version_text_or_revision() -> None:
    assert set(_identity().document()) == {"schema_version", "question_family", "scope", "roots"}
    assert _identity().canonical().isascii()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"question_family": "outcome_risk"}, "question_family"),
        ({"scope": ()}, "scope holds"),
        ({"roots": ()}, "roots holds"),
        ({"roots": (TASK, TASK)}, "repeats"),
        ({"scope": (TypedRef(IdKind.TASK, "tsk_synthetic09"),)}, "Project references only"),
        ({"roots": ("tsk_synthetic01",)}, "TypedRef values only"),
        ({"principal_id": ""}, "principal_id"),
        ({"principal_id": "prn with space"}, "principal_id"),
        ({"schema_version": 2}, "schema_version"),
        ({"schema_version": True}, "schema_version"),
    ],
)
def test_a_malformed_identity_fails_closed(change: dict[str, object], message: str) -> None:
    with pytest.raises(InvalidSciValueError, match=message):
        _identity(**change)


def test_a_reference_is_typed_by_its_id_kind() -> None:
    with pytest.raises(InvalidSciValueError):
        TypedRef(IdKind.PROJECT, "tsk_synthetic01")
    with pytest.raises(InvalidSciValueError):
        TypedRef(IdKind.PROJECT, "prj_ünïcode001")
    with pytest.raises(InvalidSciValueError):
        TypedRef("prj", "prj_alpha0001")  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["unknown_family", "OUTCOME_RISK", "", 1, None])
def test_an_unknown_question_family_token_fails_closed(value: object) -> None:
    with pytest.raises(InvalidSciValueError):
        parse_token(QuestionFamily, value)
    assert parse_token(QuestionFamily, "conflict") is QuestionFamily.CONFLICT


def test_an_identity_is_frozen() -> None:
    identity = _identity()
    with pytest.raises(AttributeError):
        identity.principal_id = "prn_other0001"  # type: ignore[misc]
