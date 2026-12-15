"""WP-PDI-14: every PDI read surface serves documents through the one association policy.

Project association and evidentiary authority are decided in exactly one place
(`application/project_document_association_policy.py`, over the pure rules in
`domain/project_documents/association.py`). A surface that served a document
without it could hand out an `unrelated` document, or present reference
material as controlling, and every other test would stay green. Five claims,
each with a planted control:

1. **Only the two read modules call a serving repository method.** The methods
   that return document rows to a caller (`SERVING`) are called only by
   `application/project_document_reads.py` and the relation reads it composes
   (`application/project_document_relation_reads.py`). Context, meeting prep,
   knowledge semantic search and SCI reach PDI only through
   `ProjectDocumentReads` (`application/project_document_context.py`).
2. **Every public `ProjectDocumentReads` method that reaches a serving read
   opens the policy** (`self._policy(...)`) and screens or admits through it
   (`.screen(` / `.admit(`), counting what it reached through its own private
   helpers and the relation-reads functions.
3. **Only the policy module resolves an association**: `resolve` is imported
   from the domain module nowhere else, and `AssociationPolicy` is constructed
   only by the reads (and the policy module's own status).
4. **The relation reads are composed only by the reads** (and the service
   imports only their non-serving names).
5. **No consumer of PDI evidence imports PDI persistence**: context,
   meeting prep, knowledge search and SCI import no
   `my_pa.infrastructure.persistence.project_document*` module.

Suppression by file name or by a code constant is not a rule here: the only
path rule is a `path_rule` record (data), applied by `association.path_matches`.

**The limit of this guard** (corrective cycle 1, F6). It proves reachability,
not data flow: a surface that opens the policy, screens, and then serves the
*unscreened* rows (or a field computed from them) stays green here, and claim 1
names a fixed `SERVING` list, so a new repository method name is not caught.
The data-flow half is `tests/database/test_pdi_association_data_flow.py`: one
synthetic corpus with an `unrelated` and an `external_reference` document,
every PDI surface called and serialized whole; the unrelated document appears
in no output and the external one is never controlling (prove-red: the
review's `search()` bypass fails it).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

ROOT: Final = Path(__file__).resolve().parents[2]
SRC: Final = ROOT / "src" / "my_pa"
READS: Final = "application/project_document_reads.py"
RELATION_READS: Final = "application/project_document_relation_reads.py"
POLICY: Final = "application/project_document_association_policy.py"
DOMAIN: Final = "domain/project_documents/association.py"

#: The repository methods that return document rows (items, versions, passages,
#: change events, relation endpoints, family members) to a reader.
SERVING: Final = frozenset(
    {
        "ranked_items",
        "ranked_passages",
        "semantic_candidates",
        "current_item",
        "item_history",
        "item_version",
        "item_variants",
        "located_passages",
        "generation_items",
        "changed_item_keys",
        "relation_page",
        "member_page",
    }
)
SERVERS: Final = frozenset({READS, RELATION_READS})
#: The `ProjectDocumentReads` methods that serve no document row.
NON_SERVING_PUBLIC: Final = frozenset({"coverage", "status"})
#: The relation-reads names other modules may import (no serving read).
RELATION_READ_EXPORTS: Final = frozenset({"NativeAccess", "native_kinds"})
#: Consumers of PDI evidence (module path prefixes under `src/my_pa`).
CONSUMERS: Final = (
    "application/project_document_context.py",
    "application/meeting_prep.py",
    "application/context/",
    "application/knowledge",
    "application/sci",
    "domain/sci",
)


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        yield relative, ast.parse(path.read_text(encoding="utf-8"), filename=relative)


def _source(relative: str) -> ast.Module:
    return ast.parse((SRC / relative).read_text(encoding="utf-8"), filename=relative)


def _serving_callers(modules: list[tuple[str, ast.Module]]) -> set[str]:
    found: set[str] = set()
    for relative, tree in modules:
        if relative.startswith("infrastructure/persistence/"):
            continue  # the implementations themselves
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in SERVING
            ):
                found.add(relative)
    return found


def test_only_the_read_modules_call_a_serving_repository_method() -> None:
    callers = _serving_callers(list(_modules()))
    assert callers == set(SERVERS), sorted(callers ^ SERVERS)


def test_a_planted_serving_call_elsewhere_is_caught() -> None:
    planted = ast.parse("def leak(repo):\n    return repo.ranked_passages('p', 'q')\n")
    assert _serving_callers([("application/meeting_prep.py", planted)]) == {
        "application/meeting_prep.py"
    }


# --- 2. every public serving method opens the policy -------------------------------------------


def _class(tree: ast.Module, name: str) -> ast.ClassDef:
    return next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)


def _calls(node: ast.AST) -> Iterator[ast.Call]:
    yield from (n for n in ast.walk(node) if isinstance(n, ast.Call))


def _reaches(
    method: ast.FunctionDef,
    methods: dict[str, ast.FunctionDef],
    functions: dict[str, ast.FunctionDef],
    relation_functions: frozenset[str],
) -> tuple[bool, bool]:
    """`(reaches a serving read, screens or admits through the policy)`, transitively."""
    seen: set[int] = set()
    stack: list[ast.FunctionDef] = [method]
    serving = screened = False
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        for call in _calls(current):
            func = call.func
            if isinstance(func, ast.Attribute):
                if func.attr in SERVING:
                    serving = True
                if func.attr in {"screen", "admit"}:
                    screened = True
                is_self = isinstance(func.value, ast.Name) and func.value.id == "self"
                if is_self and func.attr in methods:
                    stack.append(methods[func.attr])
                elif not is_self and func.attr in relation_functions:
                    serving = True  # a `RelationPages` page
            elif isinstance(func, ast.Name):
                if func.id in relation_functions:
                    serving = True
                if func.id in functions:
                    stack.append(functions[func.id])
    return serving, screened


def _relation_serving_functions() -> frozenset[str]:
    """The relation-reads functions and `RelationPages` methods that call a serving read."""
    tree = _source(RELATION_READS)
    candidates = [
        *(node for node in tree.body if isinstance(node, ast.FunctionDef)),
        *(
            member
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            for member in node.body
            if isinstance(member, ast.FunctionDef)
        ),
    ]
    return frozenset(
        node.name
        for node in candidates
        if any(
            isinstance(call.func, ast.Attribute) and call.func.attr in SERVING
            for call in _calls(node)
        )
    )


def _opens_policy(method: ast.FunctionDef) -> bool:
    return any(
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "_policy"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "self"
        for call in _calls(method)
    )


def _unguarded(tree: ast.Module) -> dict[str, str]:
    reads = _class(tree, "ProjectDocumentReads")
    methods = {n.name: n for n in reads.body if isinstance(n, ast.FunctionDef)}
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    relation_functions = _relation_serving_functions()
    problems: dict[str, str] = {}
    for name, method in methods.items():
        if name.startswith("_"):
            continue
        serving, screened = _reaches(method, methods, functions, relation_functions)
        if not serving:
            if name not in NON_SERVING_PUBLIC:
                problems[name] = "serves_nothing_but_is_not_declared_non_serving"
            continue
        if name in NON_SERVING_PUBLIC:
            problems[name] = "declared_non_serving_but_serves"
        elif not _opens_policy(method):
            problems[name] = "no_policy"
        elif not screened:
            problems[name] = "policy_not_applied"
    return problems


def test_every_public_serving_read_opens_and_applies_the_policy() -> None:
    assert _unguarded(_source(READS)) == {}


def test_the_relation_reads_have_serving_functions_to_guard() -> None:
    # Positive control: the transitive walk has something to find.
    assert {"related", "family"} <= _relation_serving_functions()


@pytest.mark.parametrize(
    ("needle", "replacement", "expected"),
    [
        (
            "policy: AssociationPolicy = self._policy(\n"
            "            request.project_id,"
            " request_scope(request.query.text, request.scope_context)\n"
            "        )\n"
            "        page, position, bounded = _fill(\n",
            "policy: AssociationPolicy = self._policy_off(\n"
            "            request.project_id,"
            " request_scope(request.query.text, request.scope_context)\n"
            "        )\n"
            "        page, position, bounded = _fill(\n",
            "no_policy",
        ),
    ],
)
def test_a_surface_without_the_policy_is_caught(
    needle: str, replacement: str, expected: str
) -> None:
    text = (SRC / READS).read_text(encoding="utf-8")
    assert needle in text
    mutated = ast.parse(text.replace(needle, replacement, 1))
    assert expected in _unguarded(mutated).values()


def test_a_new_public_serving_method_without_the_policy_is_caught() -> None:
    text = (SRC / READS).read_text(encoding="utf-8")
    anchor = "    def coverage(self, request: CoverageRequest)"
    assert anchor in text
    planted = (
        "    def leak(self, project_id):\n"
        "        return self._repository.ranked_passages(self._principal, project_id)\n\n"
    )
    mutated = ast.parse(text.replace(anchor, planted + anchor, 1))
    assert _unguarded(mutated) == {"leak": "no_policy"}


# --- 3. one resolver ---------------------------------------------------------------------------


def _resolvers(modules: list[tuple[str, ast.Module]]) -> tuple[set[str], set[str]]:
    importers: set[str] = set()
    constructors: set[str] = set()
    for relative, tree in modules:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "my_pa.domain.project_documents.association"
                and any(alias.name in {"resolve", "path_matches"} for alias in node.names)
            ):
                importers.add(relative)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "AssociationPolicy"
            ):
                constructors.add(relative)
    return importers, constructors


def test_only_the_policy_resolves_and_only_the_reads_construct_it() -> None:
    importers, constructors = _resolvers(list(_modules()))
    assert importers == {POLICY}
    # The reads per surface; the policy module's own status counts.
    assert constructors == {READS, POLICY}


def test_a_second_resolver_is_caught() -> None:
    planted = ast.parse(
        "from my_pa.domain.project_documents.association import resolve\n"
        "x = AssociationPolicy(None, principal_id='p', project_id='q')\n"
    )
    importers, constructors = _resolvers([("application/meeting_prep.py", planted)])
    assert importers == constructors == {"application/meeting_prep.py"}


# --- 4. and 5. composition -----------------------------------------------------------------------


def _imports(tree: ast.Module) -> Iterator[tuple[str, tuple[str, ...]]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            yield node.module, tuple(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, ()


def _composition(modules: list[tuple[str, ast.Module]]) -> list[str]:
    problems: list[str] = []
    for relative, tree in modules:
        for module, names in _imports(tree):
            if module == "my_pa.application.project_document_relation_reads" and relative != READS:
                extra = set(names) - RELATION_READ_EXPORTS
                if extra:
                    problems.append(f"{relative}: relation reads {sorted(extra)}")
            if relative.startswith(CONSUMERS) and module.startswith(
                "my_pa.infrastructure.persistence.project_document"
            ):
                problems.append(f"{relative}: {module}")
    return problems


def test_consumers_reach_pdi_only_through_the_reads() -> None:
    assert _composition(list(_modules())) == []


def test_the_consumer_set_is_not_empty() -> None:
    # Positive control: the consumer prefixes name modules that exist.
    names = {relative for relative, _ in _modules()}
    for prefix in CONSUMERS:
        assert any(name.startswith(prefix) for name in names), prefix


def test_a_consumer_importing_pdi_persistence_is_caught() -> None:
    planted = ast.parse(
        "from my_pa.infrastructure.persistence.project_document_reads import "
        "SqlProjectDocumentReads\n"
        "from my_pa.application.project_document_relation_reads import family_page\n"
    )
    assert len(_composition([("application/meeting_prep.py", planted)])) == 2
