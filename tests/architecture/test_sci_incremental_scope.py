"""SCI-WP10 slice 1: the incremental invalidation domain stays pure (FAST).

Over every module of `src/my_pa/domain/sci_incremental`, by AST:

* imports are the standard library, the package itself, and exactly the reused
  SCI situation domain modules (`fence`, `records`, `vocabulary` of
  `my_pa.domain.sci_situations`). So no SQLAlchemy, application,
  infrastructure, apps, settings, adapter, model or network code is reachable
  from it, and no worker wiring lives here;
* no import of `random`, `time`, `datetime`, `secrets`, `uuid`, `os`, `io`,
  `pathlib`, `socket`, `subprocess`, `shutil`, `tempfile`, `logging`,
  `threading`, `asyncio` or `sqlite3`;
* no `now`/`today`/`utcnow`/`monotonic`/`open`/`print`/`input`/`sleep` call;
* no `float` (call, literal or name) and no `/` operator.

Planted controls prove the guard sees every forbidden form.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
PACKAGE: Final = ROOT / "src" / "my_pa" / "domain" / "sci_incremental"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
ALLOWED_MODULES: Final = frozenset(
    {
        "my_pa.domain.sci_situations.fence",
        "my_pa.domain.sci_situations.records",
        "my_pa.domain.sci_situations.vocabulary",
    }
)
OWN_PREFIX: Final = "my_pa.domain.sci_incremental"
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
    return name in ALLOWED_MODULES or name == OWN_PREFIX or name.startswith(f"{OWN_PREFIX}.")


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


def test_the_sci_incremental_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "events.py",
        "invalidation.py",
        "planner.py",
        "vocabulary.py",
        "watermark.py",
    ]


def test_sci_incremental_is_pure() -> None:
    wrong = [
        problem
        for path in MODULES
        for problem in _violations(path.read_text(encoding="utf-8"), path.name)
    ]
    assert not wrong, wrong


def test_the_guard_sees_each_forbidden_form() -> None:
    samples = {
        "import random\n": "imports random",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from sqlalchemy import select\n": "imports sqlalchemy",
        "from datetime import datetime\n": "imports datetime",
        "import time\n": "imports time",
        "from os import environ\n": "imports os",
        "import asyncio\n": "imports asyncio",
        "from my_pa.application import service\n": "imports my_pa.application",
        "from my_pa.infrastructure.jobs import cycle_scheduler\n": (
            "imports my_pa.infrastructure.jobs"
        ),
        "from my_pa.apps import worker\n": "imports my_pa.apps",
        "import my_pa.bootstrap.settings\n": "imports my_pa.bootstrap.settings",
        "from my_pa.domain.sci_situations.revision import decide_revision_append\n": (
            "imports my_pa.domain.sci_situations.revision"
        ),
        "from my_pa.domain.sci_situations import fence\n": ("imports my_pa.domain.sci_situations"),
        "x = clock.now()\n": "calls now()",
        "x = time.monotonic()\n": "calls monotonic()",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import planner\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "import heapq\n"
        "from collections import deque\n"
        "from my_pa.domain.sci_situations.fence import InputFence\n"
        "from my_pa.domain.sci_incremental.vocabulary import Severity\n"
        "x = 7 // 2\n"
    )
    assert _violations(clean, "ok.py") == []
