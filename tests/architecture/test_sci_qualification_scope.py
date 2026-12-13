"""SCI-WP12: the qualification protocol primitives stay pure (FAST).

Over every module of `src/my_pa/domain/sci_qualification`, by AST:

* imports are the standard library, `my_pa.domain.sci_qualification` itself
  and the reused ADR-014 canonical JSON encoder
  (`my_pa.domain.lineage.canonical`) only, so no persistence (SQLAlchemy),
  application, infrastructure, apps, model or network code is reachable;
* no import of `random`, `time`, `secrets`, `uuid`, `os`, `io`, `pathlib`,
  `socket`, `subprocess`, `shutil`, `tempfile`, `logging` or `statistics`;
* no `now`/`today`/`utcnow`/`fromtimestamp`/`open`/`print`/`input` call, and
  no argument-less `astimezone()` (it reads the host time zone);
* no `float` (call, literal or name) and no `/` operator: every quantity is
  an `int` or a `Fraction`, divided through `exact.ratio`.

The module set is pinned, so a new module is a conscious change here. The
planted controls prove the scanner sees each forbidden form.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
PACKAGE: Final = ROOT / "src" / "my_pa" / "domain" / "sci_qualification"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
ALLOWED_PREFIXES: Final = (
    "my_pa.domain.sci_qualification",
    "my_pa.domain.lineage.canonical",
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
        "statistics",
    }
)
FORBIDDEN_CALLS: Final = frozenset(
    {"now", "today", "utcnow", "fromtimestamp", "open", "print", "input"}
)


def _violations(source: str, where: str) -> list[str]:
    tree = ast.parse(source, filename=where)
    wrong: list[str] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                wrong.append(f"{where}:{line} relative import")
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
                wrong.append(f"{where}:{line} imports {name}")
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
                wrong.append(f"{where}:{line} calls {called}()")
            if called == "astimezone" and not node.args and not node.keywords:
                wrong.append(f"{where}:{line} calls astimezone() without a zone")
        elif isinstance(node, ast.Constant) and type(node.value) is float:
            wrong.append(f"{where}:{line} float literal")
        elif isinstance(node, ast.BinOp | ast.AugAssign) and isinstance(node.op, ast.Div):
            wrong.append(f"{where}:{line} uses the / operator")
        elif isinstance(node, ast.Name) and node.id == "float":
            wrong.append(f"{where}:{line} names float")
    return wrong


def test_the_sci_qualification_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "acceptance.py",
        "cases.py",
        "comparison.py",
        "exact.py",
        "registration.py",
    ]


def test_sci_qualification_is_pure() -> None:
    wrong = [
        problem
        for path in MODULES
        for problem in _violations(path.read_text(encoding="utf-8"), path.name)
    ]
    assert not wrong, wrong


def test_the_guard_sees_each_forbidden_form() -> None:
    samples = {
        "import random\n": "imports random",
        "import time\n": "imports time",
        "from os import environ\n": "imports os",
        "import statistics\n": "imports statistics",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from sqlalchemy.orm import Session\n": "imports sqlalchemy.orm",
        "from my_pa.application import service\n": "imports my_pa.application",
        "from my_pa.infrastructure import persistence\n": "imports my_pa.infrastructure",
        "import apps.worker\n": "imports apps.worker",
        "from my_pa.domain.lineage import model\n": "imports my_pa.domain.lineage",
        "from my_pa.domain.sci import receipt\n": "imports my_pa.domain.sci",
        "x = datetime.now(UTC)\n": "calls now()",
        "x = date.today()\n": "calls today()",
        "x = datetime.fromtimestamp(0, UTC)\n": "calls fromtimestamp()",
        "x = value.astimezone()\n": "astimezone() without a zone",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import exact\n": "relative import",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "from fractions import Fraction\n"
        "from my_pa.domain.lineage.canonical import canonical_json\n"
        "from my_pa.domain.sci_qualification.exact import ratio\n"
        "x = Fraction(7, 2) // 2\n"
        "y = value.astimezone(UTC)\n"
    )
    assert _violations(clean, "ok.py") == []
