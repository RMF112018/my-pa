"""SCI-WP05 slice 2: the design / RFI / submittal package stays pure and reuses WP04 (FAST).

Over every module of `src/my_pa/domain/sci_design`, by AST:

* imports are the standard library (minus clock, randomness, I/O, process and
  logging modules), `my_pa.domain.sci` (the WP04 receipt and backplan, read
  only), `my_pa.domain.schedule` (the scenario model the WP04 types are
  written in) and the package itself; so no SQLAlchemy, application,
  infrastructure, apps, model or network code is reachable;
* no `now`/`today`/`utcnow`/`open`/`print`/`input` call;
* no `float` (literal or name) and no `/` operator;
* nothing is assigned onto an imported `my_pa.domain.sci` module or object
  (read-only reuse, no monkeypatching).

And it reuses WP04 rather than re-deriving dates: the package calls
`backplan`, `offset_on_calendar`, `reportable_receipt` and `refused_receipt`,
and neither defines nor calls the low-level calendar functions (`advance`,
`retreat`, `shift`, `working_minutes`) or `run_cpm` itself.

`tests/architecture/test_sci_calculation_scope.py` pins `domain/sci` and
`test_sci_procurement_scope.py` pins `domain/sci_procurement`; this package is a
sibling of both (it does not import the procurement package) so those pins are
unchanged.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
PACKAGE: Final = ROOT / "src" / "my_pa" / "domain" / "sci_design"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
ALLOWED_PREFIXES: Final = (
    "my_pa.domain.sci",  # exact module or a submodule: see _allowed
    "my_pa.domain.schedule",
    "my_pa.domain.sci_design",
)
FORBIDDEN_ROOTS: Final = frozenset(
    {
        "random",
        "time",
        "datetime",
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
        "asyncio",
        "threading",
        "urllib",
        "http",
        "sqlite3",
    }
)
FORBIDDEN_CALLS: Final = frozenset({"now", "today", "utcnow", "open", "print", "input"})
LOW_LEVEL: Final = frozenset({"advance", "retreat", "shift", "working_minutes", "run_cpm"})


def _allowed(name: str) -> bool:
    root = name.split(".")[0]
    if root == "__future__":
        return True
    if root in sys.stdlib_module_names:
        return root not in FORBIDDEN_ROOTS
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in ALLOWED_PREFIXES)


def target_line(node: ast.AST) -> int:
    line: object = getattr(node, "lineno", 0)
    return line if isinstance(line, int) else 0


def _violations(source: str, where: str) -> list[str]:
    tree = ast.parse(source, filename=where)
    wrong: list[str] = []
    sci_names: set[str] = set()
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                wrong.append(f"{where}:{node.lineno} relative import")
            names = [node.module or ""]
            if (node.module or "").startswith("my_pa.domain.sci."):
                sci_names |= {alias.asname or alias.name for alias in node.names}
        for name in names:
            if not _allowed(name):
                wrong.append(f"{where}:{target_line(node)} imports {name}")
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
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AugAssign | ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id in sci_names
            ):
                wrong.append(f"{where}:{target_line(node)} assigns onto {target.value.id}")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "setattr"
            and node.args
        ):
            first = node.args[0]
            if isinstance(first, ast.Name) and first.id in sci_names:
                wrong.append(f"{where}:{node.lineno} setattr on {first.id}")
    return wrong


def test_the_sci_design_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "facts.py",
        "findings.py",
        "precedence.py",
        "window.py",
    ]
    assert not [path for path in PACKAGE.iterdir() if path.is_dir() and path.name != "__pycache__"]


def test_sci_design_is_pure() -> None:
    wrong = [
        problem
        for path in MODULES
        for problem in _violations(path.read_text(encoding="utf-8"), path.name)
    ]
    assert not wrong, wrong


def test_the_guard_sees_each_forbidden_form() -> None:
    """Planted controls: every forbidden shape is reported by `_violations`."""
    samples = {
        "import random\n": "imports random",
        "import time\n": "imports time",
        "from datetime import datetime\n": "imports datetime",
        "x = datetime.now()\n": "calls now()",
        "x = date.today()\n": "calls today()",
        "from os import environ\n": "imports os",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from sqlalchemy import select\n": "imports sqlalchemy",
        "from my_pa.application import commands\n": "imports my_pa.application",
        "from my_pa.infrastructure import persistence\n": "imports my_pa.infrastructure",
        "from my_pa.apps import worker\n": "imports my_pa.apps",
        "import my_pa.apps.worker\n": "imports my_pa.apps.worker",
        "from my_pa.domain.project_controls import business_time\n": "imports my_pa.domain",
        "from my_pa.domain.scix import x\n": "imports my_pa.domain.scix",
        "from my_pa.domain.sci_procurement import facts\n": "imports my_pa.domain.sci_procurement",
        "import hashlib, random\n": "imports random",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "from . import facts\n": "relative import",
        "from my_pa.domain.sci.planning import backplan\nbackplan.x = 1\n": "assigns onto backplan",
        "from my_pa.domain.sci.receipt import REFUSAL_STATUS\nsetattr(REFUSAL_STATUS, 'a', 1)\n": (
            "setattr on REFUSAL_STATUS"
        ),
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "from decimal import Decimal\n"
        "from my_pa.domain.sci.planning import backplan\n"
        "from my_pa.domain.schedule.scenario.model import format_instant\n"
        "x = 7 // 2\n"
        "y = backplan\n"
    )
    assert _violations(clean, "ok.py") == []


def test_a_plant_in_each_real_module_is_reported() -> None:
    """Planted controls on the real sources: each module is clean, and the same source
    with one forbidden line appended (import, clock call, float, `/`) is not."""
    plants = {
        "import datetime\n": "imports datetime",
        "from my_pa.infrastructure import db\n": "imports my_pa.infrastructure",
        "x = clock.now()\n": "calls now()",
        "x = 1.5\n": "float literal",
        "x = 7 / 2\n": "uses the / operator",
    }
    for path in MODULES:
        text = path.read_text(encoding="utf-8")
        assert _violations(text, path.name) == []
        for plant, expected in plants.items():
            found = _violations(text + plant, path.name)
            assert any(expected in problem for problem in found), (path.name, plant, found)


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


def test_sci_design_reuses_wp04_instead_of_reimplementing_dates() -> None:
    called = set().union(*(_called_names(path) for path in MODULES))
    defined = set().union(*(_defined_names(path) for path in MODULES))
    assert {"backplan", "offset_on_calendar", "reportable_receipt", "refused_receipt"} <= called
    assert not called & LOW_LEVEL
    assert not defined & (LOW_LEVEL | {"backplan", "offset_on_calendar"})
