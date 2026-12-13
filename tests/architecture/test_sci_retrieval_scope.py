"""SCI-WP07 slice 1: the scoped retrieval domain stays pure (FAST).

Over every module of `src/my_pa/domain/sci_retrieval`, by AST:

* imports are the standard library, the package itself, and exactly two
  reused modules: the schedule scenario instant axis
  (`my_pa.domain.schedule.scenario.model`, for `parse_instant` /
  `format_instant`, the axis every SCI package uses) and the schedule
  canonical JSON encoder (`my_pa.domain.schedule.canonical`, for digests). So
  no SQLAlchemy, application, infrastructure, apps, settings, adapter,
  embedding, vector index, model or network code is reachable from it;
* no import of `random`, `secrets`, `time`, `datetime`, `uuid`, `os`, `io`,
  `pathlib`, `socket`, `subprocess`, `shutil`, `tempfile`, `logging`,
  `threading`, `asyncio`, `sqlite3`, `urllib` or `http`;
* no `now`/`today`/`utcnow`/`monotonic`/`open`/`print`/`input`/`sleep` call;
* no `float` (call, literal or name) and no `/` operator: scores are `int` or
  `Decimal`, fusion and metrics are `Fraction`.

The module set is pinned, the reused package does not import this one, and
planted controls (on probe sources and on each real module) prove the guard
sees every forbidden form.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
DOMAIN: Final = ROOT / "src" / "my_pa" / "domain"
PACKAGE: Final = DOMAIN / "sci_retrieval"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
OWN_PREFIX: Final = "my_pa.domain.sci_retrieval"
ALLOWED_MODULES: Final = frozenset(
    {"my_pa.domain.schedule.canonical", "my_pa.domain.schedule.scenario.model"}
)
REUSED_PACKAGES: Final = ("schedule",)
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
        "urllib",
        "http",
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


def test_the_sci_retrieval_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "facts.py",
        "metrics.py",
        "package.py",
        "rank.py",
        "scope.py",
    ]
    assert not [path for path in PACKAGE.iterdir() if path.is_dir() and path.name != "__pycache__"]


def test_sci_retrieval_is_pure() -> None:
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
        "import urllib.request\n": "imports urllib.request",
        "from http import client\n": "imports http",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from sqlalchemy.orm import Session\n": "imports sqlalchemy.orm",
        "import numpy\n": "imports numpy",
        "from pgvector.sqlalchemy import Vector\n": "imports pgvector.sqlalchemy",
        "from my_pa.application import commands\n": "imports my_pa.application",
        "from my_pa.infrastructure import persistence\n": "imports my_pa.infrastructure",
        "from my_pa.settings import Settings\n": "imports my_pa.settings",
        "import apps.worker\n": "imports apps.worker",
        "from my_pa.domain.sci.receipt import InputRef\n": "imports my_pa.domain.sci.receipt",
        "from my_pa.domain.sci_design.facts import x\n": "imports my_pa.domain.sci_design",
        "from my_pa.domain.schedule.scenario import cpm\n": "imports my_pa.domain.schedule",
        "from my_pa.domain.sci_retrievalx import y\n": "imports my_pa.domain.sci_retrievalx",
        "x = clock.now()\n": "calls now()",
        "x = date.today()\n": "calls today()",
        "x = open('f')\n": "calls open()",
        "time.sleep(1)\n": "calls sleep()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import rank\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "import hashlib\n"
        "from decimal import Decimal\n"
        "from fractions import Fraction\n"
        "from my_pa.domain.schedule.canonical import canonical_json_bytes\n"
        "from my_pa.domain.schedule.scenario.model import parse_instant\n"
        "from my_pa.domain.sci_retrieval.facts import Candidate\n"
        "x = 7 // 2\n"
        "y = Fraction(1, 3)\n"
    )
    assert _violations(clean, "ok.py") == []


def test_a_plant_in_each_real_module_is_reported() -> None:
    """Each real module is clean, and the same source with one forbidden line appended is not."""
    plants = {
        "import datetime\n": "imports datetime",
        "from my_pa.infrastructure import db\n": "imports my_pa.infrastructure",
        "import random\n": "imports random",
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


def test_the_reused_package_does_not_depend_on_this_one() -> None:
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
