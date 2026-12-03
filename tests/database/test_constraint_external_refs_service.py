"""WP-CEREF through the one entry point, against a live PostgreSQL server.

`ApplicationService.invoke` is what every transport calls. This module drives the
four `constraint_external_refs.*` capabilities through it on a disposable
head-migrated clone and measures what the repository tests cannot: that the
authenticated Principal (never a payload field) partitions every read and write,
that a Project another Principal owns answers as an absent one, that the purpose
gate precedes any write, that a stale version is a conflict and an absent
pairing is not found, and that a pairing made without a remote client is
recorded as the operator's.

Every identifier, key, and label here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select

from my_pa.application.commands import (
    BindConstraintExternalRefs,
    Command,
    ListConstraintExternalRefs,
    ResolveConstraintExternalRefs,
    UnbindConstraintExternalRef,
)
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.tables import constraint_external_refs
from tests.database.test_constraint_authoring_transport import _invoke as _invoke_as
from tests.database.test_constraint_external_refs import (
    CONSTRAINT_B,
    CONSTRAINT_FOREIGN,
    OTHER_SCOPE,
    SCOPE,
    _seed,
)
from tests.database.test_constraint_persistence_adapter import (
    CONSTRAINT_A,
    PRINCIPAL_A,
    PRINCIPAL_B,
    PROJECT_A,
    PROJECT_B,
)

pytestmark = [pytest.mark.database, pytest.mark.database_clone]

ACTING: Final = Principal(principal_id=PRINCIPAL_A, kind=PrincipalKind.GATEWAY, authenticated=True)
OTHER: Final = Principal(principal_id=PRINCIPAL_B, kind=PrincipalKind.GATEWAY, authenticated=True)


@pytest.fixture
def staged(migrated_engine: Engine) -> Iterator[Engine]:
    with migrated_engine.begin() as connection:
        _seed(connection)
    yield migrated_engine


def _call(
    engine: Engine,
    command: Command,
    *,
    purpose: Purpose = Purpose.CONSTRAINT_AUTHORING,
    principal: Principal = ACTING,
) -> ResponseEnvelope:
    return _invoke_as(engine, command, purpose=purpose, principal=principal)


def _read(engine: Engine, command: Command, *, principal: Principal = ACTING) -> ResponseEnvelope:
    return _call(engine, command, purpose=Purpose.CONSTRAINT_READ, principal=principal)


def _bind(
    engine: Engine, *pairs: tuple[str, str], project: str = PROJECT_A, scope: str = SCOPE
) -> ResponseEnvelope:
    return _call(
        engine,
        BindConstraintExternalRefs(
            project_id=project,
            external_scope=scope,
            bindings=tuple(
                {"external_row_key": key, "constraint_id": constraint} for key, constraint in pairs
            ),
        ),
    )


def _rows(engine: Engine) -> int:
    with engine.begin() as connection:
        return int(
            connection.execute(
                select(func.count()).select_from(constraint_external_refs)
            ).scalar_one()
        )


def test_bind_resolve_list_and_unbind_round_trip_through_the_service(staged: Engine) -> None:
    bound = _bind(staged, ("xl:1.10", CONSTRAINT_A), ("xl:1.11", CONSTRAINT_B))
    assert bound.error is None
    outcomes = [item["outcome"] for item in bound.result["bindings"]]
    assert outcomes == ["created", "created"]

    resolved = _read(
        staged,
        ResolveConstraintExternalRefs(
            project_id=PROJECT_A, external_scope=SCOPE, row_keys=("xl:1.10", "xl:nope")
        ),
    )
    assert resolved.error is None
    first, second = resolved.result["resolutions"]
    assert first["bound"] is True
    assert first["external_ref"]["constraint"]["constraint_id"] == CONSTRAINT_A
    assert first["external_ref"]["constraint"]["constraint_code"] == "1.10"
    assert second == {"external_row_key": "xl:nope", "bound": False}

    listed = _read(staged, ListConstraintExternalRefs(project_id=PROJECT_A, external_scope=SCOPE))
    assert listed.error is None
    refs: list[dict[str, Any]] = listed.result["external_refs"]
    assert [ref["external_row_key"] for ref in refs] == ["xl:1.10", "xl:1.11"]
    assert listed.result["next_cursor"] is None

    unbound = _call(
        staged,
        UnbindConstraintExternalRef(external_ref_id=refs[0]["external_ref_id"], expected_version=1),
    )
    assert unbound.error is None
    assert unbound.result["disposition"] == "retired"
    assert unbound.result["external_ref"]["retired_at"] is not None

    replay = _call(
        staged,
        UnbindConstraintExternalRef(external_ref_id=refs[0]["external_ref_id"], expected_version=1),
    )
    assert replay.error is None
    assert replay.result["disposition"] == "unchanged"


def test_a_pairing_made_without_a_remote_client_is_recorded_as_the_operators(
    staged: Engine,
) -> None:
    assert _bind(staged, ("xl:1.10", CONSTRAINT_A)).error is None
    with staged.begin() as connection:
        origin = connection.execute(select(constraint_external_refs.c.origin)).scalar_one()
    assert origin == "operator"


def test_the_same_bind_twice_is_unchanged_and_a_conflict_is_an_outcome(staged: Engine) -> None:
    _bind(staged, ("xl:1.10", CONSTRAINT_A))
    again = _bind(staged, ("xl:1.10", CONSTRAINT_A), ("xl:1.10", CONSTRAINT_B))
    assert again.error is None
    assert [item["outcome"] for item in again.result["bindings"]] == ["unchanged", "row_key_taken"]
    assert _rows(staged) == 1


def test_a_workbook_is_its_own_namespace(staged: Engine) -> None:
    assert _bind(staged, ("xl:1.10", CONSTRAINT_A)).error is None
    other = _bind(staged, ("xl:1.10", CONSTRAINT_B), scope=OTHER_SCOPE)
    assert other.result["bindings"][0]["outcome"] == "created"


def test_a_project_another_principal_owns_answers_as_an_unavailable_project(
    staged: Engine,
) -> None:
    for command in (
        BindConstraintExternalRefs(
            project_id=PROJECT_B,
            external_scope=SCOPE,
            bindings=({"external_row_key": "xl:1", "constraint_id": CONSTRAINT_FOREIGN},),
        ),
        ResolveConstraintExternalRefs(
            project_id=PROJECT_B, external_scope=SCOPE, row_keys=("xl:1",)
        ),
        ListConstraintExternalRefs(project_id=PROJECT_B),
    ):
        purpose = (
            Purpose.CONSTRAINT_AUTHORING
            if isinstance(command, BindConstraintExternalRefs)
            else Purpose.CONSTRAINT_READ
        )
        envelope = _call(staged, command, purpose=purpose)
        assert envelope.error is not None
        # The shared Project check answers a foreign, unknown or unconfigured Project
        # as one thing, so nothing says which it was.
        assert envelope.error.code is ErrorCode.UNAVAILABLE, command.capability
        assert envelope.error.safe_details == ("project_id",)
    assert _rows(staged) == 0


def test_another_principals_ref_is_not_found_on_unbind(staged: Engine) -> None:
    bound = _bind(staged, ("xl:1.10", CONSTRAINT_A))
    ref_id = bound.result["bindings"][0]["external_ref_id"]
    envelope = _call(
        staged,
        UnbindConstraintExternalRef(external_ref_id=ref_id, expected_version=1),
        principal=OTHER,
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.NOT_FOUND
    with staged.begin() as connection:
        retired = connection.execute(select(constraint_external_refs.c.retired_at)).scalar_one()
    assert retired is None


def test_a_stale_version_is_a_conflict_and_an_absent_ref_is_not_found(staged: Engine) -> None:
    ref_id = _bind(staged, ("xl:1.10", CONSTRAINT_A)).result["bindings"][0]["external_ref_id"]

    stale = _call(staged, UnbindConstraintExternalRef(external_ref_id=ref_id, expected_version=9))
    assert stale.error is not None
    assert stale.error.code is ErrorCode.CONFLICT

    absent = _call(
        staged,
        UnbindConstraintExternalRef(
            external_ref_id=issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF), expected_version=1
        ),
    )
    assert absent.error is not None
    assert absent.error.code is ErrorCode.NOT_FOUND


def test_an_unknown_cursor_is_an_invalid_request(staged: Engine) -> None:
    envelope = _read(
        staged,
        ListConstraintExternalRefs(
            project_id=PROJECT_A, cursor=issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF)
        ),
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.INVALID_REQUEST


def test_the_purpose_gate_precedes_every_write(staged: Engine) -> None:
    """A read purpose cannot bind or unbind, and the denial writes no row."""
    denied = _call(
        staged,
        BindConstraintExternalRefs(
            project_id=PROJECT_A,
            external_scope=SCOPE,
            bindings=({"external_row_key": "xl:1.10", "constraint_id": CONSTRAINT_A},),
        ),
        purpose=Purpose.CONSTRAINT_READ,
    )
    assert denied.error is not None
    assert denied.error.code is ErrorCode.DENIED
    assert _rows(staged) == 0

    # The converse: an authoring purpose does not reach the reads' answers either.
    refused = _call(
        staged,
        ListConstraintExternalRefs(project_id=PROJECT_A),
        purpose=Purpose.CONSTRAINT_AUTHORING,
    )
    assert refused.error is not None
    assert refused.error.code is ErrorCode.DENIED


def test_the_pages_follow_the_cursor(staged: Engine) -> None:
    _bind(staged, ("xl:a", CONSTRAINT_A), ("xl:b", CONSTRAINT_B))
    first = _read(staged, ListConstraintExternalRefs(project_id=PROJECT_A, limit=1))
    assert [ref["external_row_key"] for ref in first.result["external_refs"]] == ["xl:a"]
    cursor = first.result["next_cursor"]
    assert cursor is not None
    second = _read(staged, ListConstraintExternalRefs(project_id=PROJECT_A, limit=1, cursor=cursor))
    assert [ref["external_row_key"] for ref in second.result["external_refs"]] == ["xl:b"]
    assert second.result["next_cursor"] is None
