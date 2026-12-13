"""SCI-WP03 slice 1: the situation ledger domain stays pure (FAST).

Over every module of `src/my_pa/domain/sci_situations`, by AST:

* imports are the standard library, the package itself, and exactly the reused
  domain contracts: ADR-014 canonical JSON and the ADR-015 request digest
  (`my_pa.domain.lineage.canonical`), the opaque identifier validator
  (`my_pa.domain.common.identifiers`) and the Knowledge review authority
  vocabulary (`my_pa.domain.knowledge_assertion.vocabulary`). So no
  SQLAlchemy, application, infrastructure, adapter, model or network code is
  reachable from it;
* no import of `random`, `time`, `datetime`, `secrets`, `uuid`, `os`, `io`,
  `pathlib`, `socket`, `subprocess`, `shutil`, `tempfile` or `logging`;
* no `now`/`today`/`utcnow`/`open`/`print`/`input` call;
* no `float` (call, literal or name) and no `/` operator.

Planted controls prove the guard sees every forbidden form.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
PACKAGE: Final = ROOT / "src" / "my_pa" / "domain" / "sci_situations"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
ALLOWED_MODULES: Final = frozenset(
    {
        "my_pa.domain.lineage.canonical",
        "my_pa.domain.common.identifiers",
        "my_pa.domain.knowledge_assertion.vocabulary",
    }
)
OWN_PREFIX: Final = "my_pa.domain.sci_situations"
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
    }
)
FORBIDDEN_CALLS: Final = frozenset({"now", "today", "utcnow", "open", "print", "input"})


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


def test_the_sci_situations_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "disposition.py",
        "fence.py",
        "idempotency.py",
        "identity.py",
        "outcome.py",
        "records.py",
        "revision.py",
        "vocabulary.py",
    ]


def test_sci_situations_is_pure() -> None:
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
        "from os import environ\n": "imports os",
        "from my_pa.application import service\n": "imports my_pa.application",
        "from my_pa.infrastructure.persistence import tables\n": (
            "imports my_pa.infrastructure.persistence"
        ),
        "import my_pa.bootstrap.settings\n": "imports my_pa.bootstrap.settings",
        "from my_pa.domain.lineage import model\n": "imports my_pa.domain.lineage",
        "from my_pa.domain.sci import receipt\n": "imports my_pa.domain.sci",
        "x = clock.now()\n": "calls now()",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import fence\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "import hashlib\n"
        "from my_pa.domain.lineage.canonical import canonical_json\n"
        "from my_pa.domain.sci_situations.fence import InputFence\n"
        "x = 7 // 2\n"
    )
    assert _violations(clean, "ok.py") == []
