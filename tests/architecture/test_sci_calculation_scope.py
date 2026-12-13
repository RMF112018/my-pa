"""SCI-WP04: the exact calculation services stay pure and reuse the schedule engine (FAST).

Over every module of `src/my_pa/domain/sci`, by AST:

* imports are the standard library, `my_pa.domain.schedule` (the reused
  compiled calendar, CPM engine and change-set grammar), `my_pa.domain.sci`
  and `my_pa.domain.common.identifiers` only, so no persistence, application,
  model, network or project-controls code (the legacy business-time helper)
  is reachable;
* no import of `random`, `time`, `secrets`, `uuid`, `os`, `io`, `pathlib`,
  `socket`, `subprocess`, `shutil`, `tempfile` or `logging`;
* no `now`/`today`/`utcnow`/`open`/`print`/`input` call;
* no `float` (call, literal or name) and no `/` operator: time is integer
  minutes and durations are `Decimal`.

And the package does not reimplement the engine: it calls `run_cpm` and the
`advance`/`retreat` calendar functions rather than defining its own.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
SCI: Final = ROOT / "src" / "my_pa" / "domain" / "sci"
MODULES: Final = tuple(sorted(SCI.glob("*.py")))
ALLOWED_PREFIXES: Final = (
    "my_pa.domain.schedule",
    "my_pa.domain.sci",
    "my_pa.domain.common.identifiers",
)
FORBIDDEN_ROOTS: Final = frozenset(
    {
        "random",
        "time",
        "secrets",
        "uuid",
        "os",
        "io",
        "pathlib",
        "socket",
        "subprocess",
        "shutil",
        "tempfile",
        "logging",
    }
)
FORBIDDEN_CALLS: Final = frozenset({"now", "today", "utcnow", "open", "print", "input"})


def _violations(source: str, where: str) -> list[str]:
    tree = ast.parse(source, filename=where)
    wrong: list[str] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                wrong.append(f"{where}:{node.lineno} relative import")
            names = [node.module or ""]
        for name in names:
            root = name.split(".")[0]
            allowed = root == "__future__" or (
                root in sys.stdlib_module_names and root not in FORBIDDEN_ROOTS
            )
            allowed = allowed or any(
                name == prefix or name.startswith(f"{prefix}.") for prefix in ALLOWED_PREFIXES
            )
            if not allowed:
                wrong.append(f"{where}:{node.lineno} imports {name}")
        if isinstance(node, ast.Call):
            function = node.func
            called = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr
                if isinstance(function, ast.Attribute)
                else None
            )
            if called in FORBIDDEN_CALLS:
                wrong.append(f"{where}:{node.lineno} calls {called}()")
        elif isinstance(node, ast.Constant) and type(node.value) is float:
            wrong.append(f"{where}:{node.lineno} float literal")
        elif isinstance(node, ast.BinOp | ast.AugAssign) and isinstance(node.op, ast.Div):
            wrong.append(f"{where}:{node.lineno} uses the / operator")
        elif isinstance(node, ast.Name) and node.id == "float":
            wrong.append(f"{where}:{node.lineno} names float")
    return wrong


def test_the_sci_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "planning.py",
        "receipt.py",
        "scenarios.py",
    ]


def test_sci_calculations_are_pure() -> None:
    wrong = [
        problem
        for path in MODULES
        for problem in _violations(path.read_text(encoding="utf-8"), path.name)
    ]
    assert not wrong, wrong


def test_the_guard_sees_each_forbidden_form() -> None:
    samples = {
        "import random\n": "imports random",
        "from os import environ\n": "imports os",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from my_pa.application import commands\n": "imports my_pa.application",
        "from my_pa.domain.project_controls import business_time\n": "imports my_pa.domain",
        "from my_pa.infrastructure import persistence\n": "imports my_pa.infrastructure",
        "x = date.today()\n": "calls today()",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "from . import receipt\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    assert _violations("from decimal import Decimal\nx = 7 // 2\n", "ok.py") == []


def _called_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def _defined_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}


def test_sci_reuses_the_engine_and_calendar_instead_of_reimplementing_them() -> None:
    called = set().union(*(_called_names(path) for path in MODULES))
    defined = set().union(*(_defined_names(path) for path in MODULES))
    assert {"run_cpm", "advance", "retreat", "apply_change_set", "compile_calendar"} <= called
    assert not defined & {"run_cpm", "advance", "retreat", "shift", "working_minutes"}
