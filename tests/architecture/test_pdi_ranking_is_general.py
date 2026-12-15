"""WP-PDI-16: the PDI ranking and lexicon carry no benchmark-specific tuning.

Ranking v4 (`domain.project_documents.ranking`), the construction lexicon
(`.lexicon`), document roles (`.document_roles`), revision states
(`.revisions`) and the application methods that apply them
(`ProjectDocumentReads._rerank`, `._labels`, `._revision_status`, `._role`)
must be general: no project number, no SharePoint or folder path, no file name
and no comparison of a document's identity (drive, item, name, path, URL) with
a literal, which is what a hard-coded boost or suppression of one document
would need.

Checked on the parsed source (every string and number literal outside
docstrings, and every comparison), so a literal hidden in a data table or a
helper is found as well. Docstrings may show generic examples (`E-101`,
`03 30 00`) and are not data.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

ROOT: Final = Path(__file__).resolve().parents[2] / "src" / "my_pa"
MODULES: Final = tuple(
    ROOT / "domain" / "project_documents" / name
    for name in ("ranking.py", "lexicon.py", "document_roles.py", "revisions.py")
)
READS: Final = ROOT / "application" / "project_document_reads.py"
METHODS: Final = frozenset({"_rerank", "_labels", "_revision_status", "_role"})
#: Identity fields a hard-coded boost or suppression would compare.
IDENTITY: Final = frozenset(
    {"drive_id", "item_id", "item_name", "name", "tree_path", "path", "web_url", "source_etag"}
)

#: What a corpus-specific literal looks like.
FORBIDDEN: Final = (
    ("sharepoint", re.compile(r"sharepoint|/sites/|://|\bb!", re.IGNORECASE)),
    ("path", re.compile(r"\w[/\\]\w")),
    (
        "file_name",
        re.compile(
            r"\w\.(pdf|xlsx?|xlsm|docx?|dwg|dxf|csv|txt|msg|eml|pptx?|zip|xer|mpp|rvt|ifc|jpe?g|png)\b",
            re.IGNORECASE,
        ),
    ),
    ("project_number", re.compile(r"\d{4,}|\b\d{2,}-\d{3,}\b")),
)


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


def _scoped(path: Path) -> Iterator[ast.AST]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    if path == READS:
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in METHODS:
                yield node
    else:
        yield tree


def _constant_names(tree: ast.AST) -> set[int]:
    """Integer literals that are a module constant's whole value (a documented limit)."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign | ast.Assign):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            if isinstance(node.value, ast.Constant) and all(
                isinstance(t, ast.Name) and t.id.isupper() for t in targets
            ):
                found.add(id(node.value))
    return found


def _identity(node: ast.AST) -> bool:
    name = (
        node.attr
        if isinstance(node, ast.Attribute)
        else node.id
        if isinstance(node, ast.Name)
        else None
    )
    return name in IDENTITY


def violations(path: Path) -> list[str]:
    """Every corpus-specific literal or identity comparison in `path`'s ranking code."""
    found: list[str] = []
    for scope in _scoped(path):
        docs = _docstrings(scope)
        limits = _constant_names(scope)
        for node in ast.walk(scope):
            if isinstance(node, ast.Constant) and id(node) not in docs:
                value = node.value
                if isinstance(value, str):
                    for kind, pattern in FORBIDDEN:
                        if pattern.search(value):
                            found.append(f"{path.name}:{node.lineno}:{kind}:{value!r}")
                elif (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and abs(value) >= 1000
                    and id(node) not in limits
                    and str(abs(value)).rstrip("0") != "1"
                ):
                    found.append(f"{path.name}:{node.lineno}:project_number:{value!r}")
            if isinstance(node, ast.Compare):
                sides = [node.left, *node.comparators]
                if any(_identity(side) for side in sides) and any(
                    # A one-character separator (`"/" in path`) is structure, not identity.
                    isinstance(side, ast.Constant)
                    and isinstance(side.value, str)
                    and len(side.value) > 1
                    for side in sides
                ):
                    found.append(f"{path.name}:{node.lineno}:identity_comparison")
    return found


@pytest.mark.parametrize("path", [*MODULES, READS], ids=lambda path: path.name)
def test_ranking_and_lexicon_code_holds_nothing_corpus_specific(path: Path) -> None:
    assert violations(path) == []


def test_every_ranking_method_is_scanned() -> None:
    tree = ast.parse(READS.read_text(encoding="utf-8"))
    names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    assert names >= METHODS


@pytest.mark.parametrize(
    ("planted", "kind"),
    [
        ('BOOST = {"Geotechnical Report.pdf": 2.0}', "file_name"),
        ('ROOT = "https://example.sharepoint.com/sites/X"', "sharepoint"),
        ('FOLDER = "Team/Bids"', "path"),
        ('PROJECT = "23-0145"', "project_number"),
        ("def f(x):\n    return 230145 * x\n", "project_number"),
        ('def f(hit):\n    return hit.item_id == "ITEM-7"\n', "identity_comparison"),
    ],
)
def test_the_guard_finds_each_kind_of_planted_tuning(
    tmp_path: Path, planted: str, kind: str
) -> None:
    module = tmp_path / "ranking.py"
    module.write_text('"""A docstring may say E-101 or Rev 3."""\n' + planted + "\n")
    assert any(f":{kind}" in found for found in violations(module)), violations(module)
