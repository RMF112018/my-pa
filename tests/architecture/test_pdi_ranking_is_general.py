"""WP-PDI-16: the PDI ranking carries no corpus-specific tuning (cc1 F5).

What would tune ranking to one corpus: a project number, a SharePoint or folder
path, a file name, a document id, or a comparison or lookup of a document's
identity (drive, item, eTag, name, path, URL) against a literal or a module
constant. This guard parses every module and function that ranks, expands a
query, infers a role or judges a revision, and fails on each of those shapes,
in nested functions and closures as well (every node under a scanned function
is visited):

* `literal`: a string literal holding a path separator (a lone `/` or `\\`
  separator is structure), a URL or `b!` drive id, or a file extension;
* `project_number`: an int, float or string literal with five or more digits
  in a run (or `NN-NNNN`), unless it is an exact power of ten (a band width);
* `identity_comparison`: `==`, `!=`, `in` or `not in` with an identity
  expression (`hit.item_name`, `hit.tree_path.lower()`, `path[...]`) on one
  side and a literal (longer than one character) or a module constant on the
  other, including `any(s in hit.tree_path for s in CONSTANT)`;
* `identity_lookup`: `CONSTANT.get(identity)`, `CONSTANT[identity]`,
  `identity.startswith/endswith(...)` with a literal or a constant, and
  `re.<function>(literal, identity)`;
* `vocabulary`: a module-level constant collection of strings (or a compiled
  pattern) that is not one of the named vocabulary constants below. The named
  vocabulary (the lexicon's terms and forms, the role cues, the query
  alternates) is the only vocabulary the ranking reads; its content is pinned
  by digest (`VOCABULARY_DIGEST`), so any change to it is a reviewed change
  here, and every entry must be a lower-case construction word (no digits run
  of five, no separator, no extension, no upper case).

Docstrings may show generic examples (`E-101`, `03 30 00`) and are not data.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest

ROOT: Final = Path(__file__).resolve().parents[2] / "src" / "my_pa"
DOMAIN: Final = ROOT / "domain" / "project_documents"


@dataclass(frozen=True, slots=True)
class Scope:
    """A module scanned whole (`functions` empty) or the named functions of it."""

    path: Path
    functions: frozenset[str] = frozenset()
    #: Module-level constants of this module that are vocabulary (pinned).
    vocabulary: frozenset[str] = frozenset()


SCOPES: Final = (
    Scope(DOMAIN / "ranking.py", vocabulary=frozenset({"_PAGE"})),
    Scope(
        DOMAIN / "lexicon.py",
        vocabulary=frozenset(
            {
                "TERMS",
                "FUNCTION_WORDS",
                "SHEET_PREFIXES",
                "NUMBERED_PREFIXES",
                "REVISION_WORDS",
                "SUPERSEDED_SEGMENTS",
                "_SHEET_JOINED",
                "_SHEET_NUMBER",
                "_CSI_PAIR",
                "_CSI_JOINED",
                "_NUMBERED_JOINED",
                "_REVISION_JOINED",
                "_REVISION_LABEL",
            }
        ),
    ),
    Scope(
        DOMAIN / "document_roles.py",
        vocabulary=frozenset({"ROLE_CUES", "QUERY_CUES", "_CONFIDENCE", "_SPLIT", "_EXTENSION"}),
    ),
    Scope(
        DOMAIN / "revisions.py",
        vocabulary=frozenset({"_SPLIT", "_EXTENSION", "_WORD", "_SUFFIX_R", "_SUFFIX_V"}),
    ),
    Scope(
        DOMAIN / "reads.py",
        functions=frozenset({"parse_query", "_group", "_chunk_tokens"}),
        vocabulary=frozenset({"ROLE_WORDS", "ALTERNATES"}),
    ),
    Scope(
        ROOT / "application" / "project_document_reads.py",
        functions=frozenset(
            {
                "_scored_search",
                "_rerank",
                "_labels",
                "_revision_status",
                "_role",
                "_load_roles",
                "_ranking_digest",
                "_fill",
                "_distinct_texts",
                "_after",
            }
        ),
    ),
    Scope(ROOT / "application" / "semantic_search.py", functions=frozenset({"_merge_in_order"})),
    Scope(DOMAIN / "association.py", functions=frozenset({"rank"})),
    Scope(
        ROOT / "infrastructure" / "persistence" / "project_document_reads.py",
        functions=frozenset(
            {
                "_matched_passages",
                "_form_query",
                "_forms_query",
                "_group_query",
                "_rank_query",
                "_score",
                "_field_vectors",
                "_phrase_within_a_field",
                "ranked_passages",
                "semantic_candidates",
                "folder_siblings",
                "opening_texts",
            }
        ),
    ),
)

#: The vocabulary's content (sha256 of its canonical JSON, `_vocabulary`). A
#: change to the lexicon, the role cues or the query alternates updates this
#: pin in the same reviewed diff.
VOCABULARY_DIGEST: Final = "a4bd285e0f6b2e463c1255f61caf3107581d5531f8ace465d7873224b92644ae"

#: Identity fields a hard-coded boost or suppression would read.
IDENTITY: Final = frozenset(
    {
        "drive_id",
        "item_id",
        "item_name",
        "name",
        "tree_path",
        "path",
        "web_url",
        "source_etag",
        "version_key",
    }
)
_EXTENSIONS: Final = (
    r"pdf|xlsx?|xlsm|docx?|dwg|dxf|csv|txt|msg|eml|pptx?|zip|xer|mpp|rvt|ifc|jpe?g|png|tiff?"
)
_LITERAL: Final = (
    ("url", re.compile(r"sharepoint|/sites/|://|\bb!", re.IGNORECASE)),
    # A path: words either side of `/`, a leading or trailing `/` on a word,
    # or `\` between words (regex escapes such as `\W_` are not paths).
    ("separator", re.compile(r"[\w ]/[\w ]|\A/\w|\w/\Z|[A-Za-z]{2,}\\[A-Za-z]{2,}")),
    ("extension", re.compile(rf"\w\.({_EXTENSIONS})\b", re.IGNORECASE)),
)
_NUMBER: Final = re.compile(r"[0-9]{5,}|\b[0-9]{2}-[0-9]{4}\b")
_WORD: Final = re.compile(r"\A[a-z][a-z0-9_ ]*\Z")
_RE_FUNCTIONS: Final = frozenset(
    {"search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split"}
)


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


def _functions(tree: ast.Module, names: frozenset[str]) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in names:
            yield node


def _module_constants(tree: ast.Module) -> dict[str, ast.AST]:
    """Every module-level assignment by target name."""
    found: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                found[node.target.id] = node.value
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found[target.id] = node.value
    return found


def _strings(node: ast.AST) -> list[str]:
    return [
        found.value
        for found in ast.walk(node)
        if isinstance(found, ast.Constant) and isinstance(found.value, str)
    ]


def _is_vocabulary(node: ast.AST) -> bool:
    """A collection of string literals or a compiled pattern."""
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "compile":
            return True
        if isinstance(func, ast.Name) and func.id in {"frozenset", "set", "tuple", "dict"}:
            return bool(_strings(node))
        return False
    return isinstance(node, ast.Dict | ast.Set | ast.Tuple | ast.List) and bool(_strings(node))


def _identity(node: ast.AST) -> bool:
    """`hit.item_name`, `name`, `hit.tree_path.lower()`, `path[...]`, `str(path)`."""
    while True:
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                node = node.func.value
                continue
            if node.args:
                node = node.args[0]
                continue
            return False
        if isinstance(node, ast.Subscript):
            node = node.value
            continue
        break
    if isinstance(node, ast.Attribute):
        return node.attr in IDENTITY
    return isinstance(node, ast.Name) and node.id in IDENTITY


def _constant_ref(node: ast.AST, constants: set[str]) -> bool:
    """A literal longer than one character, or a module constant (or its member)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return len(node.value) > 1
    if isinstance(node, ast.JoinedStr):
        return True
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Call):
        node = node.func if isinstance(node, ast.Call) else node.value
    return isinstance(node, ast.Name) and node.id in constants


def _number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    if isinstance(value, float) and not value.is_integer():
        return False
    magnitude = int(abs(value))
    return magnitude >= 10_000 and str(magnitude).rstrip("0") != "1"


def _comprehension_targets(scope: ast.AST, constants: set[str]) -> set[str]:
    """Loop names bound by iterating a module constant (`for s in SUPPRESS`)."""
    found: set[str] = set()
    for node in ast.walk(scope):
        if isinstance(node, ast.comprehension | ast.For) and _constant_ref(node.iter, constants):
            found |= {name.id for name in ast.walk(node.target) if isinstance(name, ast.Name)}
    return found


def violations(scope: Scope) -> list[str]:
    """Every corpus-specific shape in `scope`'s ranking code."""
    tree = ast.parse(scope.path.read_text(encoding="utf-8"))
    name = scope.path.name
    module_constants = _module_constants(tree)
    constants = {key for key in module_constants if key.isupper() or key.startswith("_")}
    found: list[str] = []
    for key, value in module_constants.items():
        if key == "__all__":
            continue
        if _is_vocabulary(value) and key not in scope.vocabulary and _scanned_constant(scope, key):
            found.append(f"{name}:{value.lineno}:vocabulary:{key}")
    roots: list[ast.AST] = (
        [tree] if not scope.functions else list(_functions(tree, scope.functions))
    )
    if scope.functions:
        # The constants the scanned functions read are scanned with them.
        used = {
            node.id
            for root in roots
            for node in ast.walk(root)
            if isinstance(node, ast.Name) and node.id in module_constants
        }
        roots += [module_constants[key] for key in sorted(used) if key not in scope.vocabulary]
    docs = _docstrings(tree)
    for root in roots:
        loop_names = _comprehension_targets(root, constants)
        refs = constants | loop_names
        for node in ast.walk(root):
            if isinstance(node, ast.Constant) and id(node) not in docs:
                value = node.value
                if isinstance(value, str):
                    for kind, pattern in _LITERAL:
                        if pattern.search(value):
                            found.append(f"{name}:{node.lineno}:literal:{kind}:{value!r}")
                    if _NUMBER.search(value):
                        found.append(f"{name}:{node.lineno}:project_number:{value!r}")
                elif _number(value):
                    found.append(f"{name}:{node.lineno}:project_number:{value!r}")
            elif isinstance(node, ast.Compare):
                sides = [node.left, *node.comparators]
                if any(_identity(side) for side in sides) and any(
                    not _identity(side) and _constant_ref(side, refs) for side in sides
                ):
                    found.append(f"{name}:{node.lineno}:identity_comparison")
            elif isinstance(node, ast.Call):
                found += [f"{name}:{node.lineno}:identity_lookup"] * _lookup(node, constants)
            elif (
                isinstance(node, ast.Subscript)
                and _identity(node.slice)
                and _constant_ref(node.value, constants)
            ):
                found.append(f"{name}:{node.lineno}:identity_lookup")
    return found


def _scanned_constant(scope: Scope, key: str) -> bool:
    """Whole modules check every constant; partly scanned modules only their
    vocabulary (the rest of such a module is not ranking code)."""
    return not scope.functions or key in scope.vocabulary


def _lookup(node: ast.Call, constants: set[str]) -> bool:
    func = node.func
    args = [*node.args, *(keyword.value for keyword in node.keywords)]
    if isinstance(func, ast.Attribute):
        if func.attr in {"get", "__getitem__", "__contains__", "count", "index"}:
            return any(_identity(arg) for arg in args) and _constant_ref(func.value, constants)
        if func.attr in {"startswith", "endswith", "removeprefix", "removesuffix"}:
            return _identity(func.value) and any(_constant_ref(arg, constants) for arg in args)
        if (
            func.attr in _RE_FUNCTIONS
            and isinstance(func.value, ast.Name)
            and func.value.id == "re"
        ):
            return any(_identity(arg) for arg in args) and any(
                isinstance(arg, ast.Constant | ast.JoinedStr) for arg in args
            )
    return False


def _vocabulary() -> dict[str, list[str]]:
    """Every pinned vocabulary constant's strings, in source order."""
    found: dict[str, list[str]] = {}
    for scope in SCOPES:
        constants = _module_constants(ast.parse(scope.path.read_text(encoding="utf-8")))
        for key in sorted(scope.vocabulary):
            found[f"{scope.path.name}:{key}"] = _strings(constants[key])
    return found


def vocabulary_digest() -> str:
    canonical = json.dumps(_vocabulary(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.parametrize("scope", SCOPES, ids=lambda scope: scope.path.name)
def test_ranking_code_holds_nothing_corpus_specific(scope: Scope) -> None:
    assert violations(scope) == []


def test_every_scanned_function_and_vocabulary_constant_exists() -> None:
    for scope in SCOPES:
        tree = ast.parse(scope.path.read_text(encoding="utf-8"))
        names = {node.name for node in _functions(tree, scope.functions)}
        assert names == scope.functions, scope.path.name
        assert scope.vocabulary <= set(_module_constants(tree)), scope.path.name


def test_the_vocabulary_is_pinned_and_generic() -> None:
    for key, words in _vocabulary().items():
        if key.rsplit(":", 1)[1].startswith("_") and key.split(":")[1] not in {"_CONFIDENCE"}:
            continue  # compiled patterns: pinned below, not words
        bad = [word for word in words if not _WORD.match(word) or _NUMBER.search(word)]
        assert bad == [], (key, bad)
    assert vocabulary_digest() == VOCABULARY_DIGEST


# --- the guard finds each planted bypass (cc1 F5) --------------------------------------

_HIT_PLANTS: Final = (
    ("TBRR_PROJECT = 230145\n\ndef f(hit):\n    return hit.project == TBRR_PROJECT\n"),
    (
        'BOOST = {"Geotechnical Report Final": 2.0}\n\n'
        "def f(hit):\n    return BOOST.get(hit.item_name, 1.0)\n"
    ),
    ('def f(hit):\n    return hit.item_name.lower() == "geotechnical report final"\n'),
    ('def f(hit):\n    return hit.item_name.startswith("Geotechnical Rep")\n'),
    (
        "import re\n\n"
        'def f(hit):\n    return re.search("Geotech.*Final", hit.tree_path) is not None\n'
    ),
    (
        'SUPPRESS = ("Superseded Bids Archive",)\n\n'
        "def f(hit):\n    return any(s in hit.tree_path for s in SUPPRESS)\n"
    ),
    ('HIDE = frozenset({"01ABCDEFGHIJKLMN"})\n\ndef f(hit):\n    return hit.item_id in HIDE\n'),
    ('TERMS = (("tampa", "bay", "rays"), ("tbrr",))\n'),
    (
        "def f(hits):\n"
        "    def inner(hit):\n"
        '        _boost = {"Geotechnical Report.pdf": 2.0, "/sites/TBRR/Shared Documents": 1.5}\n'
        "        return _boost.get(hit.item_name, 1.0)\n"
        "    return [inner(hit) for hit in hits]\n"
    ),
)


@pytest.mark.parametrize("planted", _HIT_PLANTS, ids=[f"plant{n}" for n in range(1, 10)])
def test_the_guard_finds_each_planted_bypass(tmp_path: Path, planted: str) -> None:
    module = tmp_path / "ranking.py"
    module.write_text('"""A docstring may say E-101 or Rev 3."""\n' + planted)
    assert violations(Scope(module)) != []


def test_the_guard_finds_a_closure_literal_in_a_scanned_function(tmp_path: Path) -> None:
    module = tmp_path / "project_document_reads.py"
    module.write_text(
        "class Reads:\n"
        "    def _scored_search(self, hits):\n"
        "        def ranked_pool(found):\n"
        '            _boost = {"Geotechnical Report.pdf": 2.0,\n'
        '                      "/sites/TBRR/Shared Documents": 1.5}\n'
        "            return [_boost.get(hit.item_name, 1.0) for hit in found]\n"
        "        return ranked_pool(hits)\n"
        "    def unrelated(self):\n"
        '        return "Team/Bids.pdf"\n'
    )
    found = violations(Scope(module, functions=frozenset({"_scored_search"})))
    assert any(":literal:" in entry for entry in found), found
    assert all(":5:" not in entry for entry in found if "Team/Bids" in entry)


def test_the_guard_finds_a_project_alternate_in_the_query_vocabulary(tmp_path: Path) -> None:
    module = tmp_path / "reads.py"
    module.write_text(
        'ALTERNATES = {"23-0145": ("tbrr",), "dwg": ("drawing",)}\n\n'
        "def _alternates(token):\n    return ALTERNATES.get(token, ())\n"
    )
    scope = Scope(module, functions=frozenset({"_alternates"}), vocabulary=frozenset())
    assert any(":project_number:" in entry for entry in violations(scope))
