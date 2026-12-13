"""SCI-WP06: the forecast and option services stay pure (FAST).

Over every module of `src/my_pa/domain/sci_forecast`, by AST:

* imports are the standard library, `my_pa.domain.sci` (the SCI-WP04 receipt
  and scenario types, read-only), `my_pa.domain.schedule.canonical` (the one
  canonical JSON encoder) and the package itself, so no persistence,
  application, infrastructure, app, model or network code is reachable;
* no import of `random`, `secrets`, `time`, `datetime`, `uuid`, `os`, `io`,
  `pathlib`, `socket`, `subprocess`, `shutil`, `tempfile`, `logging` or
  `sqlalchemy`: no randomness and no clock (a forecast is seed-free and every
  time is an integer instant on the scenario axis);
* no `now`/`today`/`utcnow`/`open`/`print`/`input` call;
* no `float` (call, literal or name) and no `/` operator: values are `int`,
  `Decimal` or `Fraction`, and division goes through exact constructors.

And the dependency runs one way: the SCI-WP04 package does not import this one.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
PACKAGE: Final = ROOT / "src" / "my_pa" / "domain" / "sci_forecast"
SCI: Final = ROOT / "src" / "my_pa" / "domain" / "sci"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
ALLOWED_PREFIXES: Final = (
    "my_pa.domain.sci",
    "my_pa.domain.sci_forecast",
    "my_pa.domain.schedule.canonical",
)
FORBIDDEN_ROOTS: Final = frozenset(
    {
        "random",
        "secrets",
        "time",
        "datetime",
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


def _allowed(name: str) -> bool:
    root = name.split(".")[0]
    if root == "__future__":
        return True
    if root in sys.stdlib_module_names:
        return root not in FORBIDDEN_ROOTS
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in ALLOWED_PREFIXES)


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
        wrong.extend(
            f"{where}:{node.lineno} imports {name}" for name in names if not _allowed(name)
        )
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


def test_the_sci_forecast_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "backtest.py",
        "baseline.py",
        "envelope.py",
        "options.py",
        "series.py",
    ]


def test_sci_forecast_is_pure() -> None:
    wrong = [
        problem
        for path in MODULES
        for problem in _violations(path.read_text(encoding="utf-8"), path.name)
    ]
    assert not wrong, wrong


def test_the_guard_sees_each_forbidden_form() -> None:
    samples = {
        "import random\n": "imports random",
        "from random import Random\n": "imports random",
        "import secrets\n": "imports secrets",
        "from datetime import datetime\n": "imports datetime",
        "import time\n": "imports time",
        "from os import environ\n": "imports os",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from sqlalchemy.orm import Session\n": "imports sqlalchemy.orm",
        "from my_pa.application import commands\n": "imports my_pa.application",
        "from my_pa.infrastructure import persistence\n": "imports my_pa.infrastructure",
        "import apps.worker\n": "imports apps.worker",
        "from my_pa.domain.schedule.scenario import cpm\n": "imports my_pa.domain.schedule",
        "from my_pa.domain.project_controls import business_time\n": "imports my_pa.domain",
        "x = clock.now()\n": "calls now()",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import series\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "from decimal import Decimal\n"
        "from fractions import Fraction\n"
        "from my_pa.domain.sci.receipt import InputRef\n"
        "from my_pa.domain.schedule.canonical import canonical_json_bytes\n"
        "x = Fraction(7, 2) // 2\n"
    )
    assert _violations(clean, "ok.py") == []


def test_the_wp04_package_does_not_depend_on_this_one() -> None:
    importing = [
        f"{path.name}:{node.lineno}"
        for path in sorted(SCI.glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom | ast.Import)
        and any(
            name.startswith("my_pa.domain.sci_forecast")
            for name in (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
        )
    ]
    assert importing == []
