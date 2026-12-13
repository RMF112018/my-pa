"""SCI-WP08 slice 1: the local task contract domain stays pure and inference-free (FAST).

Over every module of `src/my_pa/domain/sci_local_tasks`, by AST:

* imports are the standard library, the package itself, and exactly the reused
  ADR-014 canonical JSON (`my_pa.domain.lineage.canonical`) and the SCI
  question-family tokens (`my_pa.domain.sci_situations.vocabulary`). So no
  SQLAlchemy, application, infrastructure, apps, settings or contracts code, no
  LMO policy or router (`my_pa.domain.modeling`), no local-model port
  (`my_pa.contracts.local_model`), no adapter (`my_pa.infrastructure.local_model`)
  and no third-party inference or HTTP client is reachable from it;
* no import of `random`, `time`, `datetime`, `secrets`, `uuid`, `os`, `io`,
  `pathlib`, `socket`, `ssl`, `http`, `urllib`, `subprocess`, `shutil`,
  `tempfile`, `logging`, `threading`, `asyncio`, `multiprocessing` or `sqlite3`;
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
PACKAGE: Final = ROOT / "src" / "my_pa" / "domain" / "sci_local_tasks"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
ALLOWED_MODULES: Final = frozenset(
    {
        "my_pa.domain.lineage.canonical",
        "my_pa.domain.sci_situations.vocabulary",
    }
)
OWN_PREFIX: Final = "my_pa.domain.sci_local_tasks"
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
        "ssl",
        "http",
        "urllib",
        "subprocess",
        "shutil",
        "tempfile",
        "logging",
        "threading",
        "asyncio",
        "multiprocessing",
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


def test_the_sci_local_tasks_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "contracts.py",
        "envelope.py",
        "qualification.py",
        "registry.py",
        "validator.py",
        "vocabulary.py",
    ]


def test_sci_local_tasks_is_pure() -> None:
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
        "import urllib.request\n": "imports urllib.request",
        "from http import client\n": "imports http",
        "import socket\n": "imports socket",
        "import httpx\n": "imports httpx",
        "import requests\n": "imports requests",
        "import ollama\n": "imports ollama",
        "import anthropic\n": "imports anthropic",
        "from openai import OpenAI\n": "imports openai",
        "from my_pa.application import local_model_execution\n": "imports my_pa.application",
        "from my_pa.infrastructure.local_model import ollama\n": (
            "imports my_pa.infrastructure.local_model"
        ),
        "from my_pa.contracts.local_model import LocalModelPort\n": (
            "imports my_pa.contracts.local_model"
        ),
        "from my_pa.domain.modeling.local_model_policy import Task\n": (
            "imports my_pa.domain.modeling.local_model_policy"
        ),
        "from my_pa.bootstrap import local_model\n": "imports my_pa.bootstrap",
        "from my_pa.apps import worker\n": "imports my_pa.apps",
        "from my_pa.domain.sci_situations.revision import decide_revision_append\n": (
            "imports my_pa.domain.sci_situations.revision"
        ),
        "from my_pa.domain.lineage import canonical\n": "imports my_pa.domain.lineage",
        "x = clock.now()\n": "calls now()",
        "x = time.monotonic()\n": "calls monotonic()",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import validator\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "import json\n"
        "import numbers\n"
        "from my_pa.domain.lineage.canonical import canonical_json\n"
        "from my_pa.domain.sci_situations.vocabulary import QuestionFamily\n"
        "from my_pa.domain.sci_local_tasks.vocabulary import SciTaskKind\n"
        "x = 7 // 2\n"
    )
    assert _violations(clean, "ok.py") == []
