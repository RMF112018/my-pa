"""SCI-WP09 slice 1: the frontier dossier domain stays pure (FAST).

Over every module of `src/my_pa/domain/sci_dossier`, by AST:

* imports are the standard library, the package itself, and exactly the reused
  domain contracts: the WP-CITE citation builder and bare-id detector
  (`my_pa.domain.common.citation`), the identifier kinds
  (`my_pa.domain.common.identifiers`), ADR-014 canonical JSON
  (`my_pa.domain.lineage.canonical`), the SCI-WP04 receipt
  (`my_pa.domain.sci.receipt`), the SCI-WP03 situation types and vocabulary
  helpers and the SCI-WP02 point-in-time catalog. So no SQLAlchemy,
  application, infrastructure, adapter, apps, bootstrap, inference client or
  network code is reachable from it;
* no import of `random`, `time`, `datetime`, `secrets`, `uuid`, `os`, `io`,
  `pathlib`, `socket`, `subprocess`, `shutil`, `tempfile`, `logging`, `urllib`,
  `http` or `json` (the canonical encoder is reused, not re-implemented);
* no `now`/`today`/`utcnow`/`open`/`print`/`input` call;
* no `float` (call, literal or name) and no `/` operator;
* no function or class whose name promotes or disposes (promotion is a human
  disposition, SCI-WP03).

Planted controls prove the guard sees every forbidden form.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
PACKAGE: Final = ROOT / "src" / "my_pa" / "domain" / "sci_dossier"
MODULES: Final = tuple(sorted(PACKAGE.glob("*.py")))
ALLOWED_MODULES: Final = frozenset(
    {
        "my_pa.domain.common.citation",
        "my_pa.domain.common.identifiers",
        "my_pa.domain.lineage.canonical",
        "my_pa.domain.sci.receipt",
        "my_pa.domain.sci_situations.identity",
        "my_pa.domain.sci_situations.records",
        "my_pa.domain.sci_situations.vocabulary",
        "my_pa.domain.sci_sources.capabilities",
    }
)
OWN_PREFIX: Final = "my_pa.domain.sci_dossier"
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
        "urllib",
        "http",
        "json",
    }
)
FORBIDDEN_CALLS: Final = frozenset({"now", "today", "utcnow", "open", "print", "input"})
FORBIDDEN_NAME_PARTS: Final = ("promot", "dispos")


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
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and any(
            part in node.name.lower() for part in FORBIDDEN_NAME_PARTS
        ):
            wrong.append(f"{where}:{node.lineno} defines {node.name}")
    return wrong


def test_the_sci_dossier_module_set_is_known() -> None:
    assert [path.name for path in MODULES] == [
        "__init__.py",
        "analysis.py",
        "disclosure.py",
        "document.py",
        "vocabulary.py",
    ]


def test_sci_dossier_is_pure() -> None:
    wrong = [
        problem
        for path in MODULES
        for problem in _violations(path.read_text(encoding="utf-8"), path.name)
    ]
    assert not wrong, wrong


def test_the_dossier_reuses_wp_cite_and_does_not_redefine_it() -> None:
    sources = {path.name: path.read_text(encoding="utf-8") for path in MODULES}
    assert "from my_pa.domain.common.citation import" in sources["document.py"]
    assert "citation_tag(kind, record_id, values)" in sources["document.py"]
    assert "find_bare_ids" in sources["analysis.py"]
    for name, source in sources.items():
        tree = ast.parse(source, filename=name)
        defined = {
            node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.ClassDef)
        }
        assert not defined & {"citation", "cite", "find_bare_ids", "canonical_json"}, name


def test_the_guard_sees_each_forbidden_form() -> None:
    samples = {
        "import random\n": "imports random",
        "import sqlalchemy\n": "imports sqlalchemy",
        "from sqlalchemy import select\n": "imports sqlalchemy",
        "from datetime import datetime\n": "imports datetime",
        "import json\n": "imports json",
        "import urllib.request\n": "imports urllib.request",
        "import httpx\n": "imports httpx",
        "from os import environ\n": "imports os",
        "from my_pa.application import service\n": "imports my_pa.application",
        "from my_pa.application.citations import cite_payload\n": (
            "imports my_pa.application.citations"
        ),
        "from my_pa.infrastructure.persistence import tables\n": (
            "imports my_pa.infrastructure.persistence"
        ),
        "from my_pa.apps import worker\n": "imports my_pa.apps",
        "import my_pa.bootstrap.settings\n": "imports my_pa.bootstrap.settings",
        "from my_pa.application.local_model_execution import run\n": (
            "imports my_pa.application.local_model_execution"
        ),
        "from my_pa.domain.sci_situations.fence import compare_fence\n": (
            "imports my_pa.domain.sci_situations.fence"
        ),
        "x = clock.now()\n": "calls now()",
        "x = open('f')\n": "calls open()",
        "x = 0.5\n": "float literal",
        "x = float('1')\n": "names float",
        "x = 3 / 2\n": "uses the / operator",
        "x /= 2\n": "uses the / operator",
        "from . import document\n": "relative import",
        "def promote_analysis():\n    pass\n": "defines promote_analysis",
        "class Disposition:\n    pass\n": "defines Disposition",
    }
    for source, expected in samples.items():
        found = _violations(source, "probe.py")
        assert any(expected in problem for problem in found), (source, found)
    clean = (
        "import hashlib\n"
        "from decimal import Decimal\n"
        "from my_pa.domain.lineage.canonical import canonical_json\n"
        "from my_pa.domain.common.citation import citation_tag\n"
        "from my_pa.domain.sci_dossier.document import Dossier\n"
        "x = 7 // 2\n"
    )
    assert _violations(clean, "ok.py") == []
