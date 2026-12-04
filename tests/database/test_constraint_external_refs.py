"""WP-CEREF: the pairing of a log row with a Constraint, against a live server.

The `database` tier, on a disposable head-migrated clone. What these tests are
for is what only a database can show: that the two partial unique indexes admit
exactly one live pairing per row key and per Constraint, that a refusal is one
pairing's outcome and never the batch's, that a retired pairing frees both, that
a second Principal sees nothing, and that the table's CHECKs refuse a shape the
domain would not construct.

Every identifier, key, and label here is synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

import pytest
from sqlalchemy import Engine, func, insert, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_controls.category import ConstraintCategory, ConstraintCategoryState
from my_pa.domain.project_controls.constraint import ProjectConstraint
from my_pa.domain.project_controls.external_ref import ExternalRefOrigin
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.constraints import SqlConstraintManagementRepository
from my_pa.infrastructure.persistence.tables import constraint_external_refs
from tests.database.test_constraint_persistence_adapter import (
    CATEGORY_A,
    CONSTRAINT_A,
    PRINCIPAL_A,
    PRINCIPAL_B,
    PROJECT_A,
    PROJECT_B,
    _published,
    _seed_all,
)

pytestmark = pytest.mark.database

SCOPE: Final = "sharepoint:site/drive/file"
OTHER_SCOPE: Final = "sharepoint:site/drive/other"
CONSTRAINT_B: Final = "cst_adapteraaaa0002aaaa"
CONSTRAINT_C: Final = "cst_adapteraaaa0003aaaa"
CONSTRAINT_FOREIGN: Final = "cst_adapterbbbb0001bbbb"
T0: Final = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
T1: Final = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _seed(connection: Connection) -> SqlConstraintManagementRepository:
    """A's Project with three published Constraints, and B's Project with one."""
    repository = _seed_all(connection)
    assert isinstance(repository, SqlConstraintManagementRepository)
    repository.insert_constraint(PRINCIPAL_A, _published())
    repository.insert_constraint(
        PRINCIPAL_A, _published(constraint_id=CONSTRAINT_B, constraint_code="1.11")
    )
    repository.insert_constraint(
        PRINCIPAL_A, _published(constraint_id=CONSTRAINT_C, constraint_code="1.12")
    )
    repository.insert_category(
        PRINCIPAL_B,
        ConstraintCategory(
            category_id="ccat_adapterbbbb0002bbb",
            principal_id=PRINCIPAL_B,
            project_id=PROJECT_B,
            prefix="DES",
            title="Design",
            state=ConstraintCategoryState.ACTIVE,
            created_at=T0,
            updated_at=T0,
        ),
    )
    foreign: ProjectConstraint = _published(
        constraint_id=CONSTRAINT_FOREIGN,
        principal_id=PRINCIPAL_B,
        project_id=PROJECT_B,
        category_id="ccat_adapterbbbb0002bbb",
        constraint_code="1.10",
    )
    repository.insert_constraint(PRINCIPAL_B, foreign)
    return repository


def _bind(
    repository: SqlConstraintManagementRepository,
    *pairs: tuple[str, str],
    principal: str = PRINCIPAL_A,
    project: str = PROJECT_A,
    scope: str = SCOPE,
    at: datetime = T0,
    origin: ExternalRefOrigin = ExternalRefOrigin.CLIENT,
) -> list[dict[str, object]]:
    return repository.bind_external_refs(
        principal,
        project,
        scope,
        [{"external_row_key": key, "constraint_id": constraint} for key, constraint in pairs],
        origin=origin,
        at=at,
    )


def _outcomes(answers: list[dict[str, object]]) -> list[object]:
    return [answer["outcome"] for answer in answers]


# --- bind ------------------------------------------------------------------------


def test_a_bind_creates_a_pairing_and_resolve_reads_it_back(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        answers = _bind(repository, ("xl:1.10", CONSTRAINT_A))
        assert _outcomes(answers) == ["created"]
        assert str(answers[0]["external_ref_id"]).startswith("cxr_")

        resolved = repository.resolve_external_refs(
            PRINCIPAL_A, PROJECT_A, SCOPE, ["xl:1.10", "xl:9.99"]
        )
        assert [item["bound"] for item in resolved] == [True, False]
        ref = resolved[0]["external_ref"]
        assert isinstance(ref, dict)
        assert ref["origin"] == "client"
        assert ref["version"] == 1
        assert ref["retired_at"] is None
        assert ref["constraint"] == {
            "constraint_id": CONSTRAINT_A,
            "constraint_code": "1.10",
            "title": "Long-lead switchgear submittal outstanding",
            "state": "identified",
            "due_date": _published().due_date,
        }


def test_a_bind_made_by_the_operator_records_its_origin(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        _bind(repository, ("xl:1.10", CONSTRAINT_A), origin=ExternalRefOrigin.OPERATOR)
        page = repository.list_external_refs(
            PRINCIPAL_A,
            PROJECT_A,
            external_scope=None,
            constraint_id=None,
            include_retired=False,
            limit=10,
            cursor=None,
        )
        assert page is not None
        refs = page["external_refs"]
        assert isinstance(refs, list)
        assert refs[0]["origin"] == "operator"


def test_a_repeated_bind_is_unchanged_and_writes_no_second_row(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        first = _bind(repository, ("xl:1.10", CONSTRAINT_A))
        second = _bind(repository, ("xl:1.10", CONSTRAINT_A), at=T1)
        assert _outcomes(second) == ["unchanged"]
        assert second[0]["external_ref_id"] == first[0]["external_ref_id"]
        count = connection.execute(
            select(func.count()).select_from(constraint_external_refs)
        ).scalar_one()
        assert count == 1


def test_a_taken_row_key_is_refused_and_names_who_holds_it(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        _bind(repository, ("xl:1.10", CONSTRAINT_A))
        refused = _bind(repository, ("xl:1.10", CONSTRAINT_B))
        assert _outcomes(refused) == ["row_key_taken"]
        assert refused[0]["existing_constraint_id"] == CONSTRAINT_A


def test_a_constraint_paired_to_another_row_is_refused(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        _bind(repository, ("xl:1.10", CONSTRAINT_A))
        refused = _bind(repository, ("xl:1.99", CONSTRAINT_A))
        assert _outcomes(refused) == ["constraint_already_bound"]
        assert refused[0]["existing_row_key"] == "xl:1.10"


def test_the_same_constraint_may_pair_in_another_workbook(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        _bind(repository, ("xl:1.10", CONSTRAINT_A))
        other = _bind(repository, ("xl:7.7", CONSTRAINT_A), scope=OTHER_SCOPE)
        assert _outcomes(other) == ["created"]


def test_an_unknown_or_foreign_constraint_is_not_found(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        absent = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        answers = _bind(
            repository, ("xl:a", absent), ("xl:b", CONSTRAINT_FOREIGN), ("xl:c", CONSTRAINT_A)
        )
        assert _outcomes(answers) == ["constraint_not_found", "constraint_not_found", "created"]


def test_a_constraint_of_another_project_of_the_same_principal_is_not_found(
    migrated_engine: Engine,
) -> None:
    """A Constraint must belong to the Project the bind names."""
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        answers = _bind(repository, ("xl:1.10", CONSTRAINT_A), project=PROJECT_B)
        assert _outcomes(answers) == ["constraint_not_found"]


def test_a_refusal_in_a_batch_leaves_the_other_pairings_standing(
    migrated_engine: Engine,
) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        _bind(repository, ("xl:1.10", CONSTRAINT_A))
        answers = _bind(
            repository,
            ("xl:1.10", CONSTRAINT_B),  # row key taken
            ("xl:1.11", CONSTRAINT_B),  # created
            ("xl:1.12", CONSTRAINT_A),  # constraint already bound
            ("xl:1.13", CONSTRAINT_C),  # created
            ("xl:1.11", CONSTRAINT_B),  # unchanged (the batch's own earlier pairing)
        )
        assert _outcomes(answers) == [
            "row_key_taken",
            "created",
            "constraint_already_bound",
            "created",
            "unchanged",
        ]


def test_the_unique_index_is_the_last_word_on_a_live_row_key(migrated_engine: Engine) -> None:
    """A row inserted behind `bind`'s reads is refused by the index, not admitted."""
    with migrated_engine.begin() as connection:
        _seed(connection)
        connection.execute(
            insert(constraint_external_refs).values(
                external_ref_id=issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF),
                principal_id=PRINCIPAL_A,
                project_id=PROJECT_A,
                constraint_id=CONSTRAINT_B,
                external_kind="excel_workbook",
                external_scope=SCOPE,
                external_row_key="xl:1.10",
                origin="client",
                version=1,
                created_at=T0,
                updated_at=T0,
            )
        )
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(
                insert(constraint_external_refs).values(
                    external_ref_id=issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF),
                    principal_id=PRINCIPAL_A,
                    project_id=PROJECT_A,
                    constraint_id=CONSTRAINT_A,
                    external_kind="excel_workbook",
                    external_scope=SCOPE,
                    external_row_key="xl:1.10",
                    origin="client",
                    version=1,
                    created_at=T0,
                    updated_at=T0,
                )
            )


# --- list ------------------------------------------------------------------------


def test_list_pages_in_row_key_order_and_filters(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        _bind(repository, ("xl:c", CONSTRAINT_C), ("xl:a", CONSTRAINT_A), ("xl:b", CONSTRAINT_B))
        _bind(repository, ("xl:z", CONSTRAINT_A), scope=OTHER_SCOPE)

        def page(**overrides: object) -> dict[str, object]:
            values: dict[str, object] = {
                "external_scope": SCOPE,
                "constraint_id": None,
                "include_retired": False,
                "limit": 2,
                "cursor": None,
            }
            values.update(overrides)
            result = repository.list_external_refs(PRINCIPAL_A, PROJECT_A, **values)  # type: ignore[arg-type]
            assert result is not None
            return result

        first = page()
        assert [ref["external_row_key"] for ref in first["external_refs"]] == ["xl:a", "xl:b"]  # type: ignore[index,union-attr]
        assert first["next_cursor"] is not None
        second = page(cursor=first["next_cursor"])
        assert [ref["external_row_key"] for ref in second["external_refs"]] == ["xl:c"]  # type: ignore[index,union-attr]
        assert second["next_cursor"] is None

        by_constraint = page(constraint_id=CONSTRAINT_B, limit=10)
        assert [ref["external_row_key"] for ref in by_constraint["external_refs"]] == ["xl:b"]  # type: ignore[index,union-attr]

        everywhere = page(external_scope=None, limit=10)
        assert len(everywhere["external_refs"]) == 4  # type: ignore[arg-type]


def test_an_unknown_cursor_is_answered_as_none(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        assert (
            repository.list_external_refs(
                PRINCIPAL_A,
                PROJECT_A,
                external_scope=None,
                constraint_id=None,
                include_retired=False,
                limit=5,
                cursor=issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF),
            )
            is None
        )


# --- unbind ----------------------------------------------------------------------


def test_unbind_retires_frees_both_keys_and_hides_the_pairing(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        ref_id = str(_bind(repository, ("xl:1.10", CONSTRAINT_A))[0]["external_ref_id"])

        result = repository.unbind_external_ref(PRINCIPAL_A, ref_id, 1, at=T1)
        assert result is not None
        assert result["disposition"] == "retired"
        ref = result["external_ref"]
        assert isinstance(ref, dict)
        assert ref["version"] == 2
        assert ref["retired_at"] == T1

        assert repository.resolve_external_refs(PRINCIPAL_A, PROJECT_A, SCOPE, ["xl:1.10"]) == [
            {"external_row_key": "xl:1.10", "bound": False}
        ]
        # Both the row key and the Constraint are free again.
        assert _outcomes(_bind(repository, ("xl:1.10", CONSTRAINT_B))) == ["created"]
        assert _outcomes(_bind(repository, ("xl:9.9", CONSTRAINT_A))) == ["created"]

        # The retired pairing is listed only when asked for.
        listed = repository.list_external_refs(
            PRINCIPAL_A,
            PROJECT_A,
            external_scope=SCOPE,
            constraint_id=CONSTRAINT_A,
            include_retired=True,
            limit=10,
            cursor=None,
        )
        assert listed is not None
        assert len(listed["external_refs"]) == 2  # type: ignore[arg-type]


def test_unbind_is_compare_and_swap_and_a_replay_is_unchanged(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        ref_id = str(_bind(repository, ("xl:1.10", CONSTRAINT_A))[0]["external_ref_id"])

        with pytest.raises(ValueError, match="stale"):
            repository.unbind_external_ref(PRINCIPAL_A, ref_id, 7, at=T1)

        repository.unbind_external_ref(PRINCIPAL_A, ref_id, 1, at=T1)
        replay = repository.unbind_external_ref(PRINCIPAL_A, ref_id, 1, at=T1)
        assert replay is not None
        assert replay["disposition"] == "unchanged"
        newer = repository.unbind_external_ref(PRINCIPAL_A, ref_id, 2, at=T1)
        assert newer is not None
        assert newer["disposition"] == "unchanged"
        with pytest.raises(ValueError, match="stale"):
            repository.unbind_external_ref(PRINCIPAL_A, ref_id, 9, at=T1)


def test_unbind_of_an_absent_ref_is_none(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        absent = issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF)
        assert repository.unbind_external_ref(PRINCIPAL_A, absent, 1, at=T1) is None


# --- isolation -------------------------------------------------------------------


def test_another_principal_sees_nothing_and_cannot_unbind(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        repository = _seed(connection)
        ref_id = str(_bind(repository, ("xl:1.10", CONSTRAINT_A))[0]["external_ref_id"])

        assert repository.resolve_external_refs(PRINCIPAL_B, PROJECT_A, SCOPE, ["xl:1.10"]) == [
            {"external_row_key": "xl:1.10", "bound": False}
        ]
        page = repository.list_external_refs(
            PRINCIPAL_B,
            PROJECT_A,
            external_scope=None,
            constraint_id=None,
            include_retired=True,
            limit=10,
            cursor=None,
        )
        assert page is not None
        assert page["external_refs"] == []
        # A foreign ref is answered exactly as an absent one.
        assert repository.unbind_external_ref(PRINCIPAL_B, ref_id, 1, at=T1) is None

        # B's pairing of its own row key does not collide with A's.
        mine = _bind(
            repository,
            ("xl:1.10", CONSTRAINT_FOREIGN),
            principal=PRINCIPAL_B,
            project=PROJECT_B,
        )
        assert _outcomes(mine) == ["created"]


# --- the table's own CHECKs ------------------------------------------------------


def _raw_insert(connection: Connection, **overrides: object) -> None:
    values: dict[str, object] = {
        "external_ref_id": issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF),
        "principal_id": PRINCIPAL_A,
        "project_id": PROJECT_A,
        "constraint_id": CONSTRAINT_A,
        "external_kind": "excel_workbook",
        "external_scope": SCOPE,
        "external_row_key": "xl:1.10",
        "origin": "client",
        "version": 1,
        "created_at": T0,
        "updated_at": T0,
    }
    values.update(overrides)
    connection.execute(insert(constraint_external_refs).values(values))


@pytest.mark.parametrize(
    "overrides",
    [
        {"external_ref_id": "cxr_short"},
        {"external_kind": "google_sheet"},
        {"external_scope": "has space"},
        {"external_scope": ""},
        {"external_row_key": "has space"},
        {"external_row_key": ""},
        {"external_row_key": "k" * 257},
        {"external_row_label": ""},
        {"origin": "sync_apply"},
        {"version": 0},
        {"retired_at": datetime(2026, 1, 1, tzinfo=UTC)},
        {"constraint_id": "cst_not_an_id"},
    ],
)
def test_the_table_refuses_a_shape_the_domain_would_not_construct(
    migrated_engine: Engine, overrides: dict[str, object]
) -> None:
    with migrated_engine.connect() as connection:
        transaction = connection.begin()
        try:
            _seed(connection)
            with pytest.raises(IntegrityError):
                _raw_insert(connection, **overrides)
        finally:
            transaction.rollback()


def test_the_composite_foreign_key_refuses_another_principals_constraint(
    migrated_engine: Engine,
) -> None:
    with migrated_engine.connect() as connection:
        transaction = connection.begin()
        try:
            _seed(connection)
            with pytest.raises(IntegrityError):
                _raw_insert(connection, constraint_id=CONSTRAINT_FOREIGN)
        finally:
            transaction.rollback()


def test_the_category_fixture_is_the_one_the_constraints_use() -> None:
    """Guards the shared fixture this module leans on from silently changing."""
    assert _published().category_id == CATEGORY_A
