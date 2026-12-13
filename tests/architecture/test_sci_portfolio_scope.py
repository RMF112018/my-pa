"""SCI-WP06 slice 2: the portfolio and workload domain stays pure (FAST).

Over every module of `src/my_pa/domain/sci_portfolio`, by AST:

* imports are the standard library, the package itself, and exactly the
  reused modules: the SCI-WP04 receipt (`my_pa.domain.sci.receipt`), the
  SCI-WP06 slice 1 envelope and `Money` (`my_pa.domain.sci_forecast.envelope`,
  `.options`), the SCI-WP10 severity vocabulary
  (`my_pa.domain.sci_incremental.vocabulary`) and the schedule package's
  canonical JSON encoder. So no SQLAlchemy, application, infrastructure, apps,
  settings, adapter, model or network code is reachable from it;
* no import of `random`, `secrets`, `time`, `datetime`, `uuid`, `os`, `io`,
  `pathlib`, `socket`, `subprocess`, `shutil`, `tempfile`, `logging`,
  `threading`, `asyncio` or `sqlite3`;
* no `now`/`today`/`utcnow`/`monotonic`/`open`/`print`/`input`/`sleep` call;
* no `float` (call, literal or name) and no `/` operator: minutes are `int`,
  money is `Decimal`.

The module set is pinned, the reused packages do not import this one, and
planted controls prove the guard sees every forbidden form.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
DOMAIN: Final = ROOT / "src" / "my_pa" / "domain"
PACKAGE: Final = DOMAIN / "sci_portfolio"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
OWN_PREFIX: Final = "my_pa.domain.sci_portfolio"
ALLOWED_MODULES: Final = frozenset(
    {
        "my_pa.domain.schedule.canonical",
        "my_pa.domain.sci.receipt",
        "my_pa.domain.sci_forecast.envelope",
        "my_pa.domain.sci_forecast.options",
        "my_pa.domain.sci_incremental.vocabulary",
    }
)
REUSED_PACKAGES: Final = ("sci", "sci_forecast", "sci_incremental", "schedule")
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
        "threading",
        "asyncio",
        "sqlite3",
    }
)
FORBIDDEN_CALLS: Final = frozenset(
    {"now", "today", "utcnow", "monotonic", "open", "print", "input", "sleep"}
)


def _allowed(name: str) -> bool:
    root = name.split(".")[0]
    if root == "__future__":
        return True
    if root in sys.stdlib_module_names:
        return root not in FORBIDDEN_ROOTS
    if name == OWN_PREFIX or name.startswith(f"{OWN_PREFIX}."):
        return True
    return name in ALLOWED_MODULES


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
            f"{where}:{getattr(node, 'lineno', 0)} imports {name}"
            for name in names
            if not _allowed(name)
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


def test_the_sci_portfolio_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "ranking.py",
        "receipt.py",
        "workload.py",
    ]


def test_sci_portfolio_is_pure() -> None:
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
        "from datetime import date\n": "imports datetime",
        "import time\n": "imports time",
        "from os import environ\n": "imports os",
        "import asyncio\n": "imports asyncio",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from sqlalchemy.orm import Session\n": "imports sqlalchemy.orm",
        "from my_pa.application import commands\n": "imports my_pa.application",
        "from my_pa.infrastructure import persistence\n": "imports my_pa.infrastructure",
        "from my_pa.settings import Settings\n": "imports my_pa.settings",
        "import apps.worker\n": "imports apps.worker",
        "from my_pa.domain.sci.scenarios import compare\n": "imports my_pa.domain.sci.scenarios",
        "from my_pa.domain.sci_forecast.baseline import x\n": "imports my_pa.domain.sci_forecast",
        "from my_pa.domain.sci_incremental.planner import x\n": "imports my_pa.domain.sci_inc",
        "from my_pa.domain.schedule.scenario import cpm\n": "imports my_pa.domain.schedule",
        "x = clock.now()\n": "calls now()",
        "x = open('f')\n": "calls open()",
        "time.sleep(1)\n": "calls sleep()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import ranking\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "import heapq\n"
        "from decimal import Decimal\n"
        "from my_pa.domain.sci.receipt import InputRef\n"
        "from my_pa.domain.sci_forecast.options import Money\n"
        "from my_pa.domain.sci_incremental.vocabulary import Severity\n"
        "from my_pa.domain.schedule.canonical import canonical_json_bytes\n"
        "from my_pa.domain.sci_portfolio.receipt import check_token\n"
        "x = 7 // 2\n"
    )
    assert _violations(clean, "ok.py") == []


def test_the_reused_packages_do_not_depend_on_this_one() -> None:
    importing = [
        f"{package}/{path.name}:{node.lineno}"
        for package in REUSED_PACKAGES
        for path in sorted((DOMAIN / package).rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom | ast.Import)
        and any(
            name.startswith(OWN_PREFIX)
            for name in (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
        )
    ]
    assert importing == []
