"""`c3a91e7b4d20` admits `rfi_register` and `observation_register`.

Vocabulary only. FAST: no database. The AT texts are what `tables.py` declares
now; the BEFORE texts are what `106f6d1e620b` wrote.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Final

from tests.schema.project_report_register_views_contract import REGISTER_PAIRS, REGISTER_VIEWS

ROOT: Final = Path(__file__).resolve().parents[2]
MIGRATION: Final = (
    ROOT / "migrations" / "versions" / "20261218_c3a91e7b4d20_project_report_register_views.py"
)
PREVIOUS: Final = (
    ROOT / "migrations" / "versions" / "20261129_106f6d1e620b_project_report_change_events.py"
)
REVISION: Final = "c3a91e7b4d20"


def _namespace() -> dict[str, object]:
    namespace: dict[str, object] = {}
    source = MIGRATION.read_text(encoding="utf-8")
    exec(compile(source, str(MIGRATION), "exec"), namespace)  # noqa: S102
    return namespace


def _declared(table: str, name: str) -> str:
    from my_pa.infrastructure.persistence.tables import (
        project_report_derivations,
        project_report_lines,
    )

    tables = {
        "project_report_derivations": project_report_derivations,
        "project_report_lines": project_report_lines,
    }
    (check,) = (c for c in tables[table].constraints if c.name == name)
    return str(check.sqltext)  # type: ignore[attr-defined]


def test_the_revision_is_vocabulary_only_and_imports_no_domain_module() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    namespace = _namespace()
    assert namespace["revision"] == REVISION
    assert namespace["down_revision"] == "7e3c5a91d2f4"
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert imported <= {"alembic", "__future__", "typing"}
    code = source.split('"""', 2)[2].upper()
    for statement in ("INSERT INTO", "UPDATE KNOWLEDGE", "DELETE FROM", "CREATE TABLE"):
        assert statement not in code, statement


def _previous_at() -> dict[str, str]:
    namespace: dict[str, object] = {}
    source = PREVIOUS.read_text(encoding="utf-8")
    exec(compile(source, str(PREVIOUS), "exec"), namespace)  # noqa: S102
    restated = namespace["_RESTATED"]
    assert isinstance(restated, tuple)
    return {name: at for _table, name, _before, at in restated}


def test_at_texts_match_tables_py_and_before_texts_match_the_previous_revision() -> None:
    previous = _previous_at()
    restated = _namespace()["_RESTATED"]
    assert isinstance(restated, tuple)
    assert len(restated) == 3
    for table, name, before, at in restated:
        assert at == _declared(table, name), name
        assert before == previous[name], name
    refusal = str(_namespace()["_REFUSE_DOWNGRADE"])
    named = {
        literal
        for literal in set(re.findall(r"'([^']+)'", refusal))
        if literal in REGISTER_VIEWS
    }
    assert named == REGISTER_VIEWS
    pairs = set(re.findall(r"\('([a-z_]+)', '([a-z_]+)'\)", restated[1][3]))
    assert pairs >= REGISTER_PAIRS
