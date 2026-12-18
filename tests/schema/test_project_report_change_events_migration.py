"""The one WP4P-2 revision, `106f6d1e620b` (Manager ruling P2-8).

`106f6d1e620b` restates seven `0d4e247d03cb` CHECKs to admit the record family
`change_events`, the views `change_event_lines` and `reconciliation_with_ids`
and the line kind `change_event_line`. This module proves:

* **the graph** -- exactly one head, this revision, directly on `7f4d9ac28631`;
* **the freeze** -- the revision imports nothing from the package it migrates,
  writes no row and creates nothing; its BEFORE texts are the `0d4e247d03cb`
  texts (whitespace aside); its AT texts are exactly what `tables.py` declares,
  and they admit exactly the WP4P-2 names on top of the BEFORE sets;
* **offline SQL** -- both directions take the locks first; the downgrade
  refuses before it restores anything;
* on disposable databases: at `7f4d9ac28631` the new names are refused and at
  head admitted (an unknown name is still refused: widened, never dropped);
  the server renders each restated CHECK exactly as it renders `tables.py`'s;
  the downgrade refuses while a derivation, a record or a line names a WP4P-2
  value, one clause at a time, deleting nothing; a clean downgrade restores
  the BEFORE checks byte for byte and upgrades again.

The file name routes the database tests here to the migration tiers
(`tests/db/fixtures.py`); tests with no `database` marker run in FAST. Every
value is synthetic.
"""

from __future__ import annotations

import ast
import io
import re
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from tests.pins import ALEMBIC_HEAD, ALEMBIC_REVISION_COUNT
from tests.schema.project_report_change_events_vocabulary_contract import (
    WP4P2_ADDED,
    WP4P2_FAMILIES,
    WP4P2_LINE_KINDS,
    WP4P2_OUTCOMES,
    WP4P2_PAIRS,
    WP4P2_RESTATED,
    WP4P2_VIEWS,
)
from tests.schema.project_report_register_views_contract import REGISTER_PAIRS, REGISTER_VIEWS
from tests.schema.test_project_report_evidence_migration import SHA_C, _Seed

from my_pa.domain.project_reports import model
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import PROJECT_REPORT_TABLES

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "106f6d1e620b"
PREVIOUS: Final = "7f4d9ac28631"
MIGRATIONS: Final = ROOT / "migrations" / "versions"
MIGRATION: Final = MIGRATIONS / "20261129_106f6d1e620b_project_report_change_events.py"
EVIDENCE: Final = MIGRATIONS / "20261124_0d4e247d03cb_project_report_evidence.py"
REFUSAL: Final = f"refusing to downgrade {REVISION}"
RESTRICT_VIOLATION: Final = "23001"
CHECK_VIOLATION: Final = "23514"
_WHITESPACE: Final = re.compile(r"\s+")
_TABLES: Final = {table.name: table for table in PROJECT_REPORT_TABLES}


def _config(buffer: io.StringIO | None = None) -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=buffer)


def _source(path: Path = MIGRATION) -> str:
    return path.read_text(encoding="utf-8")


def _code() -> str:
    return _source().split('"""', 2)[2]


def _namespace() -> dict[str, object]:
    namespace: dict[str, object] = {}
    exec(compile(_source(), str(MIGRATION), "exec"), namespace)  # noqa: S102
    return namespace


def _restated() -> tuple[tuple[str, str, str, str], ...]:
    found = _namespace()["_RESTATED"]
    assert isinstance(found, tuple)
    return found


def _literals(expression: str) -> set[str]:
    return set(re.findall(r"'([^']+)'", expression))


def _declared(table: str, name: str) -> str:
    (check,) = (c for c in _TABLES[table].constraints if c.name == name)
    return str(check.sqltext)  # type: ignore[attr-defined]


# ---- the graph --------------------------------------------------------------


def test_the_revision_is_on_the_one_chain_on_7f4d9ac28631() -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    # WP-MS1 (`dfbe616e7ccd`) stacks on this revision: it is on the one chain,
    # no longer the head.
    assert script.get_heads() == [ALEMBIC_HEAD]
    assert REVISION in {r.revision for r in script.walk_revisions("base", ALEMBIC_HEAD)}
    assert [path.name for path in MIGRATIONS.glob(f"*_{REVISION}_*.py")] == [MIGRATION.name]
    assert len(list(MIGRATIONS.glob("*.py"))) == ALEMBIC_REVISION_COUNT


# ---- the freeze -------------------------------------------------------------


def test_the_revision_imports_no_package_module() -> None:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(_source())):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert imported <= {"alembic", "__future__", "typing"}
    assert "my_pa" not in _source()


def test_the_revision_writes_no_row_and_creates_nothing() -> None:
    code = "\n".join(
        line for line in _code().splitlines() if not line.lstrip().startswith("#")
    ).upper()
    for statement in ("INSERT INTO", "UPDATE KNOWLEDGE", "DELETE FROM", "COPY ", "TRUNCATE"):
        assert statement not in code, statement
    for statement in ("CREATE TABLE", "ADD COLUMN", "CREATE INDEX", "CREATE TRIGGER", "DROP TABLE"):
        assert statement not in code, statement
    assert "CREATE FUNCTION" not in code and "CREATE OR REPLACE" not in code
    assert "GRANT " not in code and "REVOKE " not in code
    assert "AUDIT_EVENTS" not in code


def test_it_restates_exactly_the_eight_enumerating_checks_and_adds_one() -> None:
    assert tuple((table, name) for table, name, _b, _a in _restated()) == WP4P2_RESTATED
    table, name, expression = _namespace()["_ADDED"]  # type: ignore[misc]
    assert (table, name) == WP4P2_ADDED
    assert expression == _declared(table, name)
    assert name not in _source(EVIDENCE)
    # `match` stays exact: its CHECK is not restated.
    assert "a_matched_stated_total_equals_its_sum" not in _code()


def test_before_texts_are_the_evidence_revisions_texts() -> None:
    evidence = _WHITESPACE.sub(" ", _source(EVIDENCE))
    for _table, name, before, _at in _restated():
        assert f"CONSTRAINT {name} CHECK ({before})" in evidence, name


_REGISTER_VIEW_CHECKS: Final = frozenset(
    {
        "a_derivation_view_is_known",
        "a_derivation_view_belongs_to_its_family",
        "a_report_line_view_is_known",
    }
)


def test_at_texts_are_exactly_what_tables_py_declares() -> None:
    for table, name, _before, at in _restated():
        declared = _declared(table, name)
        if name in _REGISTER_VIEW_CHECKS:
            assert _literals(at) == _literals(declared) - REGISTER_VIEWS, name
        else:
            assert at == declared, name


def test_at_sets_admit_exactly_the_wp4p_2_names() -> None:
    added = {name: _literals(at) - _literals(before) for _t, name, before, at in _restated()}
    assert added == {
        "a_derivation_family_is_known": set(WP4P2_FAMILIES),
        "a_derivation_view_is_known": set(WP4P2_VIEWS),
        "a_derivation_view_belongs_to_its_family": set(WP4P2_VIEWS | WP4P2_FAMILIES),
        "a_report_record_family_is_known": set(WP4P2_FAMILIES),
        "a_report_line_family_is_known": set(WP4P2_FAMILIES),
        "a_report_line_view_is_known": set(WP4P2_VIEWS),
        "a_report_line_kind_is_known": set(WP4P2_LINE_KINDS),
        "a_stated_total_outcome_is_known": set(WP4P2_OUTCOMES),
    }
    by_name = {name: at for _t, name, _b, at in _restated()}
    assert _literals(by_name["a_derivation_family_is_known"]) == {
        m.value for m in model.RecordFamily
    }
    assert (
        _literals(by_name["a_report_line_view_is_known"])
        == {m.value for m in model.FamilyView} - REGISTER_VIEWS
    )
    assert _literals(by_name["a_report_line_kind_is_known"]) == {m.value for m in model.LineKind}
    pairs = set(
        re.findall(
            r"\('([a-z_]+)', '([a-z_]+)'\)", by_name["a_derivation_view_belongs_to_its_family"]
        )
    )
    assert pairs == {(f.value, v.value) for v, f in model.FAMILY_OF_VIEW.items()} - REGISTER_PAIRS
    assert pairs >= WP4P2_PAIRS


def test_the_downgrade_refusal_names_every_wp4p_2_value() -> None:
    refusal = str(_namespace()["_REFUSE_DOWNGRADE"])
    named = _literals(refusal) - {"restrict_violation"}
    named = {literal for literal in named if not literal.startswith("change-event")}
    assert named == WP4P2_FAMILIES | WP4P2_VIEWS | WP4P2_LINE_KINDS | WP4P2_OUTCOMES
    assert REFUSAL in refusal


# ---- offline SQL ---------------------------------------------------------------


def _offline(target: str, *, down: bool = False) -> str:
    buffer = io.StringIO()
    action = command.downgrade if down else command.upgrade
    action(_config(buffer), target, sql=True)
    return _WHITESPACE.sub(" ", buffer.getvalue())


def test_the_offline_upgrade_locks_first_then_restates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", "postgresql+psycopg://localhost/my_pa")
    rendered = _offline(f"{PREVIOUS}:{REVISION}")
    lock = rendered.index("LOCK TABLE knowledge.project_report_derivations")
    assert rendered.index("SET LOCAL lock_timeout = '10s'") < lock
    for _table, name, _before, _at in _restated():
        assert lock < rendered.index(f"DROP CONSTRAINT {name}")
    assert "'change_event_lines'" in rendered


def test_the_offline_downgrade_refuses_before_it_restores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", "postgresql+psycopg://localhost/my_pa")
    rendered = _offline(f"{REVISION}:{PREVIOUS}", down=True)
    lock = rendered.index("LOCK TABLE knowledge.project_report_derivations")
    refusal = rendered.index(REFUSAL)
    assert lock < refusal < rendered.index("DROP CONSTRAINT")


# ---- disposable databases -------------------------------------------------------


@pytest.fixture
def engine(cloned_database_url: str) -> Iterator[Engine]:
    """A current-head clone, downgraded to this revision (later revisions unwound, empty)."""
    built = create_database_engine(cloned_database_url)
    command.downgrade(_config(), REVISION)
    try:
        yield built
    finally:
        built.dispose()


def _version(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one())


def _checks(engine: Engine) -> dict[str, str]:
    names = [name for _table, name in (*WP4P2_RESTATED, WP4P2_ADDED)]
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT rel.relname || '.' || con.conname, pg_get_constraintdef(con.oid) "
                "FROM pg_constraint con JOIN pg_class rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace "
                "WHERE nsp.nspname = :schema AND con.conname = ANY(:names)"
            ),
            {"schema": SCHEMA, "names": names},
        ).all()
    return {str(name): str(definition) for name, definition in rows}


def _rendered(engine: Engine, expressions: dict[str, str]) -> dict[str, str]:
    """How the server renders each expression, on a scratch table rolled back."""
    found: dict[str, str] = {}
    with engine.connect() as connection, connection.begin() as transaction:
        connection.execute(
            text(
                "CREATE TEMP TABLE wp4p2_render (record_family text, family_view text, "
                "line_kind text, outcome text, scope text, value numeric(20, 4), "
                "computed_value numeric(20, 4))"
            )
        )
        for index, (key, expression) in enumerate(sorted(expressions.items())):
            name = f"wp4p2_render_{index}"
            connection.execute(
                text(f"ALTER TABLE wp4p2_render ADD CONSTRAINT {name} CHECK ({expression})")
            )
            found[key] = str(
                connection.execute(
                    text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
                    {"n": name},
                ).scalar_one()
            )
        transaction.rollback()
    return found


#: A planted seed plus one report snapshot (`sn3`) that the WP4P-2 rows stand on.
_DERIVATION: Final = "prdrv_prmigce000001"
_RECORD: Final = "prrec_prmigce000001"


def _plant(connection: Connection) -> _Seed:
    seed = _Seed()
    seed.plant(connection)
    connection.execute(
        insert(_TABLES["project_report_snapshots"]).values(
            **seed.snapshot(seed.sn3, SHA_C, data_row_count=1)
        )
    )
    connection.execute(insert(_TABLES["project_report_rows"]).values(**seed.raw_row(1, seed.sn3)))
    return seed


def _change_event_derivation(connection: Connection, seed: _Seed) -> None:
    connection.execute(
        insert(_TABLES["project_report_derivations"]).values(
            **seed.derivation(
                _DERIVATION,
                snapshot_id=seed.sn3,
                record_family="change_events",
                family_view="change_event_lines",
            )
        )
    )


def _change_event_rows(connection: Connection, seed: _Seed) -> None:
    """A full change-event derivation: its detail role, its record and its line."""
    _change_event_derivation(connection, seed)
    connection.execute(
        insert(_TABLES["project_report_row_roles"]).values(
            **seed.role(1, derivation_id=_DERIVATION, snapshot_id=seed.sn3, row_role="detail")
        )
    )
    connection.execute(
        insert(_TABLES["project_report_records"]).values(
            **seed.record(
                _RECORD,
                record_family="change_events",
                identity_key="change_event_line:900000000000011@900000000000101",
                identity_basis="exported_composite",
                created_by_derivation_id=_DERIVATION,
            )
        )
    )
    connection.execute(
        insert(_TABLES["project_report_lines"]).values(
            **seed.line(
                1,
                derivation_id=_DERIVATION,
                record_family="change_events",
                family_view="change_event_lines",
                line_kind="change_event_line",
                record_id=_RECORD,
                identifier_prefix=None,
                identifier_numeric_suffix=None,
            )
        )
    )


@pytest.mark.database
def test_the_new_names_are_refused_before_and_admitted_at_head(engine: Engine) -> None:
    assert _version(engine) == REVISION
    command.downgrade(_config(), PREVIOUS)
    with pytest.raises(DBAPIError) as refused, engine.begin() as connection:
        _change_event_derivation(connection, _plant(connection))
    assert getattr(refused.value.orig, "sqlstate", None) == CHECK_VIOLATION
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        seed = _plant(connection)
        _change_event_rows(connection, seed)
        # The v2 reconciliation view pairs with its family, as a re-derivation.
        connection.execute(
            insert(_TABLES["project_report_derivations"]).values(
                **seed.derivation(
                    "prdrv_prmigce000002",
                    snapshot_id=seed.sn6,
                    record_family="change_order_reconciliation",
                    family_view="reconciliation_with_ids",
                    trigger="rederive_adapter",
                    supersedes_derivation_id=seed.d_rec2,
                )
            )
        )
    # Widened, never dropped: an unknown view and a crossed pair are still refused.
    for overrides in (
        {"record_family": "change_events", "family_view": "not_a_view"},
        {"record_family": "change_events", "family_view": "reconciliation_with_ids"},
        {"record_family": "change_order_reconciliation", "family_view": "change_event_lines"},
    ):
        with pytest.raises(DBAPIError) as refused, engine.begin() as connection:
            connection.execute(
                insert(_TABLES["project_report_derivations"]).values(
                    **_Seed().derivation(
                        "prdrv_prmigce000009", snapshot_id=_Seed().sn4, **overrides
                    )
                )
            )
        assert getattr(refused.value.orig, "sqlstate", None) == CHECK_VIOLATION, overrides


@pytest.mark.database
def test_the_server_renders_each_restated_check_as_tables_py(engine: Engine) -> None:
    """Unchanged CHECKs still match `tables.py`. View CHECKs match this revision's AT text.

    `c3a91e7b4d20` widened the view and pair CHECKs after this revision, so those
    three no longer equal the live declarations.
    """
    at = {name: expression for _table, name, _before, expression in _restated()}
    declared = {
        f"{table}.{name}": at[name] if name in _REGISTER_VIEW_CHECKS else _declared(table, name)
        for table, name in WP4P2_RESTATED
    }
    added_table, added_name = WP4P2_ADDED
    declared[f"{added_table}.{added_name}"] = _declared(added_table, added_name)
    assert _checks(engine) == _rendered(engine, declared)


def _derivation_only(connection: Connection) -> None:
    _change_event_derivation(connection, _plant(connection))


def _record_only(connection: Connection) -> None:
    seed = _plant(connection)
    connection.execute(
        insert(_TABLES["project_report_records"]).values(
            **seed.record(
                _RECORD,
                record_family="change_events",
                identity_key="change_event_line:900000000000011@900000000000101",
            )
        )
    )


def _line_kind_only(connection: Connection) -> None:
    """A WP4P-2 line kind on an existing view: the line clause alone."""
    seed = _plant(connection)
    connection.execute(
        insert(_TABLES["project_report_lines"]).values(
            **seed.line(3, line_kind="change_event_line")
        )
    )


def _rounded_total(seed: _Seed, **overrides: object) -> dict[str, object]:
    """An Amendment A1 grand total on the seed's grand-total row (ordinal 4)."""
    row: dict[str, object] = {
        "row_ordinal": 4,
        "row_role": "grand_total",
        "scope": "grand",
        "group_level": None,
        "group_key": None,
        "field_key": "change_event_line.revenue_rom",
        "raw_text": "$3.01",
        "value": Decimal("3.01"),
        "additivity": "additive",
        "computed_value": Decimal("3.00"),
        "outcome": "match_within_rounding",
    }
    return seed.total(7, **{**row, **overrides})


def _rounded_total_only(connection: Connection) -> None:
    seed = _plant(connection)
    connection.execute(
        insert(_TABLES["project_report_stated_totals"]).values(**_rounded_total(seed))
    )


_REFUSAL_CASES: Final[dict[str, Callable[[Connection], None]]] = {
    "derivation": _derivation_only,
    "record": _record_only,
    "line": _line_kind_only,
    "stated_total": _rounded_total_only,
}


@pytest.mark.database
def test_a_rounded_total_is_only_an_inexact_grand_sum(engine: Engine) -> None:
    """Amendment A1's CHECK, each refused case alone; `match` stays exact."""
    with engine.begin() as connection:
        seed = _plant(connection)
        connection.execute(
            insert(_TABLES["project_report_stated_totals"]).values(**_rounded_total(seed))
        )
    refused_cases = (
        ("a_rounded_stated_total_is_an_inexact_grand_sum", {"computed_value": Decimal("3.01")}),
        ("a_rounded_stated_total_is_an_inexact_grand_sum", {"value": None, "raw_text": ""}),
        ("a_rounded_stated_total_is_an_inexact_grand_sum", {"computed_value": None}),
        (
            "a_rounded_stated_total_is_an_inexact_grand_sum",
            {
                "row_ordinal": 1,
                "row_role": "group_header",
                "scope": "group",
                "group_level": 1,
                "group_key": "Group A",
            },
        ),
        ("a_matched_stated_total_equals_its_sum", {"outcome": "match"}),
    )
    for constraint, overrides in refused_cases:
        with pytest.raises(DBAPIError) as refused, engine.begin() as connection:
            connection.execute(
                insert(_TABLES["project_report_stated_totals"]).values(
                    **_rounded_total(_Seed(), column_index=8, **overrides)
                )
            )
        assert getattr(refused.value.orig, "sqlstate", None) == CHECK_VIOLATION, overrides
        diag = getattr(refused.value.orig, "diag", None)
        assert getattr(diag, "constraint_name", None) == constraint, overrides
    # A cross-check is never `match_within_rounding`.
    with pytest.raises(DBAPIError) as refused, engine.begin() as connection:
        connection.execute(
            insert(_TABLES["project_report_cross_checks"]).values(
                **_Seed().cross_check(outcome="match_within_rounding")
            )
        )
    assert getattr(refused.value.orig, "sqlstate", None) == CHECK_VIOLATION


def _counts(engine: Engine) -> tuple[int, ...]:
    with engine.connect() as connection:
        return tuple(
            int(connection.execute(select(func.count()).select_from(_TABLES[t])).scalar_one())
            for t in (
                "project_report_derivations",
                "project_report_records",
                "project_report_lines",
            )
        )


@pytest.mark.database
@pytest.mark.parametrize("case", sorted(_REFUSAL_CASES))
def test_downgrade_refuses_while_a_wp4p_2_value_is_used(engine: Engine, case: str) -> None:
    """Each clause alone refuses; nothing is deleted and the head stays."""
    at_head = _checks(engine)
    with engine.begin() as connection:
        _REFUSAL_CASES[case](connection)
    before = _counts(engine)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == RESTRICT_VIOLATION
    assert REFUSAL in str(refused.value)
    assert _version(engine) == REVISION
    assert _checks(engine) == at_head
    assert _counts(engine) == before


@pytest.mark.database
def test_a_clean_downgrade_restores_the_before_checks_and_upgrades_again(
    engine: Engine,
) -> None:
    at_head = _checks(engine)
    command.downgrade(_config(), PREVIOUS)
    assert _version(engine) == PREVIOUS
    restored = _checks(engine)
    before = {f"{table}.{name}": b for table, name, b, _a in _restated()}
    assert restored == _rendered(engine, before)  # the added CHECK is gone
    assert restored != at_head
    command.upgrade(_config(), REVISION)
    assert _checks(engine) == at_head
