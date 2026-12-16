"""WP-PDI-16: the PDI ranking carries no corpus-specific tuning (cc1 F5, cc2 RR-2).

What would tune ranking to one corpus: a project number, a SharePoint or folder
path, a file name, a document id, a word of one project's documents, or a
comparison or lookup of a document's identity (drive, item, eTag, name, path,
URL) against a literal or a constant. This guard parses every module and
function that produces, fuses, reranks, orders or serializes scores and
passages (`SCOPES`), in nested functions, closures and default arguments as
well (every node under a scanned function is visited), and the module constants
those functions read. Constant string expressions are folded first (`"a" +
"b"`, an f-string without fields, `"".join((...))`, `.lower()` and the like on
a constant), so a split literal is judged whole. Rules:

* `string`: a string literal (folded) that is neither in a pinned vocabulary
  constant nor in `ALLOWED_STRINGS`, the explicit allowlist of structural
  strings (SQL fragments, keys and codes of the output schema, separators,
  enum values, version labels), each entry with its justification. A new
  literal in ranking code is therefore always a reviewed change here;
* `literal`: a string holding a path separator (a lone `/` or `\\` separator
  is structure), a URL or `b!` drive id, or a file extension;
* `project_number`: a string with four or more digits in a run (or
  `NN-NNNN`), or an int or float of four or more digits that is neither an
  exact power of ten (a band width) nor in `ALLOWED_NUMBERS`;
* `identity_comparison`: `==`, `!=`, `in` or `not in` with an identity
  expression on one side and a literal (longer than one character), a module
  constant, a local literal collection or a parameter with a literal default
  on the other. An identity expression reads an identity field (`hit.item_name`,
  `getattr(hit, "item_name")`), through methods, subscripts, calls and
  concatenation (`hashlib.md5(hit.item_id.encode()).hexdigest()[:4]`), or is a
  local name assigned from one (`label = hit.item_name.lower()`);
* `identity_lookup`: `CONSTANT.get(identity)`, `CONSTANT[identity]`,
  `identity.startswith/endswith(...)` with a literal or a constant, and
  `re.<function>(literal, identity)`;
* `vocabulary`: a module-level constant collection of strings (or a compiled
  pattern) that is not one of the named vocabulary constants. The named
  vocabulary (the lexicon's terms and forms, the role cues, the query
  alternates, the name patterns) is the only vocabulary the ranking reads; its
  content is pinned by digest (`VOCABULARY_DIGEST`), so any change to it is a
  reviewed change here, and every word entry must be a lower-case construction
  word (no run of four digits, no separator, no extension, no upper case).

**Residual limit.** A static guard cannot prove the absence of tuning. It does
not see data read at run time (a database row, a file, an environment value),
code outside `SCOPES`, a literal built from non-constant parts (`chr(71) +
...`), numbers below 1,000 or ordinary words that happen to suit one corpus
inside the pinned vocabulary or the allowlist (a reviewer reads those diffs);
and a scope added later must be listed here. Its purpose is to stop the cheap
and accidental forms, and to make every vocabulary or allowlist change a
visible, reviewed diff. Docstrings may show generic examples (`E-101`,
`03 30 00`) and are not data.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import typing
from collections.abc import Iterator, Mapping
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
        vocabulary=frozenset(
            {
                "_SPLIT",
                "_EXTENSION",
                "_WORD",
                "_SUFFIX_R",
                "_SUFFIX_V",
                "_LEAD_STOP",
                "_LEAD_SPLIT",
                "_LEAD_WORD",
                "_LEAD_LABEL",
                "_LOWER_TO_ASCII",
                "_ASCII_LOWER",
            }
        ),
    ),
    # cc2 RR-2: the fusion that v4 reranks (`hybrid_order`, `semantic_order`,
    # `lexical_tail`) and every rule they call.
    Scope(DOMAIN / "semantic.py"),
    Scope(
        DOMAIN / "reads.py",
        functions=frozenset({"parse_query", "_group", "_chunk_tokens", "excerpt", "excerpt_at"}),
        vocabulary=frozenset({"ROLE_WORDS", "ALTERNATES", "_SPLIT", "_CONTROL", "_POSSESSIVE"}),
    ),
    Scope(
        ROOT / "application" / "project_document_reads.py",
        functions=frozenset(
            {
                "content_search",
                "_passage_payload",
                "_key",
                "_band",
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
    Scope(
        DOMAIN / "association.py",
        functions=frozenset({"rank", "in_context", "contextual", "contextual_fields"}),
    ),
    Scope(
        ROOT / "application" / "project_document_association_policy.py",
        functions=frozenset({"order", "in_passage"}),
    ),
    # WP-PDI-18: the scope vocabulary and its resolution (whole module).
    Scope(
        DOMAIN / "authority_scope.py",
        vocabulary=frozenset(
            {
                "SCOPE_AREAS",
                "AREA_TERMS",
                "AMBIGUOUS_TERMS",
                "ROLE_AREAS",
                "_AUTHORITY_ORDER",
                "CONTEXTUAL_FIELDS",
            }
        ),
    ),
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
#: change to the lexicon, the role cues, the query alternates or (WP-PDI-18) the
#: authority-scope areas, their terms and the role map updates this pin in the
#: same reviewed diff.
VOCABULARY_DIGEST: Final = "90e3a2f39e99e4ec7bc7992bac1126f342532cb58c1676970b998cec2a672705"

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
#: Why each kind of allowlisted string is structure, not corpus data.
_SEPARATOR: Final = "a separator or the empty string, joining or splitting text"
_SQL: Final = "an SQL operator, cast, keyword, CTE or column label of a read statement"
_KEY: Final = "a key of the content_search answer, a hit or the cursor state (output schema)"
_CODE: Final = "a warning, explanation, surface or band code of the answer (closed set)"
_ENUM: Final = "a value of a closed domain enum: role, revision, readiness, retrieval, basis"
_FIELD: Final = "a field name of a role basis, revision basis or ranking configuration"
_VERSION: Final = "a version label or a text encoding"
_RULE: Final = (
    "a generic token of the lexicon's or the revisions' own rules"
    " (plural s, CSI bound, revision word, form kind)"
)
_LOG: Final = "a logger name or a log format of counts and error types (no name, no path)"
_UNICODE: Final = "a Unicode general category prefix (M: a combining mark)"
#: cc2 RR-2: every string literal the scanned code may hold outside the pinned
#: vocabulary, each with its justification. A literal not listed fails `string`.
ALLOWED_STRINGS: Final[Mapping[str, str]] = {
    "": _SEPARATOR,
    " ": _SEPARATOR,
    "M": _UNICODE,
    "my_pa.pdi.reads": _LOG,
    "pdi revision judgment degraded documents=%d errors=%s": _LOG,
    "&&": _SQL,
    "'    '": _SQL,
    "'./_-'": _SQL,
    "'simple'::regconfig": _SQL,
    ",": _SEPARATOR,
    "/": _SEPARATOR,
    "0": _RULE,
    "50": _RULE,
    ":": _SEPARATOR,
    "@@": _SQL,
    "MATERIALIZED": _SQL,
    "NULL": _SQL,
    "a": _RULE,
    "after": _SQL,
    "association_policy": _KEY,
    "association_scan_bounded": _CODE,
    "authority": _KEY,
    "bid": _ENUM,
    "change_order": _ENUM,
    "chunk_locator": _SQL,
    "citation": _KEY,
    "confidence": _FIELD,
    "content": _KEY,
    "content_publication_id": _KEY,
    "contract": _ENUM,
    "coverage": _KEY,
    "coverage_weight": _FIELD,
    "csi": _RULE,
    "cue": _ENUM,
    "current": _ENUM,
    "current_eligibility": _KEY,
    "cursor_state": _KEY,
    "deferred": _ENUM,
    "disabled": _ENUM,
    "diversify": _FIELD,
    "doc_type": _ENUM,
    "drawing": _ENUM,
    "drive_id": _SQL,
    "empty": _ENUM,
    "end_char": _KEY,
    "enrichment": _KEY,
    "enrichment_publication_id": _KEY,
    "evidence_kind": _KEY,
    "excerpt": _KEY,
    "excerpt_end": _KEY,
    "excerpt_start": _KEY,
    "excerpt_truncated": _KEY,
    "explanation": _KEY,
    "extraction_method": _KEY,
    "extraction_profile": _KEY,
    "extractor_version": _KEY,
    "family_size": _FIELD,
    "folder": _SQL,
    "fused": _CODE,
    "historical": _KEY,
    "historical_version": _CODE,
    "hits": _KEY,
    "hybrid": _ENUM,
    "index": _KEY,
    "index_head": _SQL,
    "index_publication_id": _KEY,
    "inspected_units": _KEY,
    "item_doc_type": _SQL,
    "item_id": _KEY,
    "item_name": _SQL,
    "item_tree_path": _SQL,
    "item_web_url": _SQL,
    "label": _FIELD,
    "lead": _SQL,
    "leveling": _ENUM,
    "lexical": _ENUM,
    "lexical_rank": _KEY,
    "lexical_weight": _FIELD,
    "lexicon": _KEY,
    "library": _KEY,
    "locator": _KEY,
    "matched_span": _KEY,
    "meeting_minutes": _ENUM,
    "mode_applied": _KEY,
    "mode_requested": _KEY,
    "model_unavailable": _ENUM,
    "name": _KEY,
    "name_weight": _FIELD,
    "next_cursor": _KEY,
    "none": _ENUM,
    "not_an_approval": _CODE,
    "not_enabled": _ENUM,
    "not_ready": _ENUM,
    "numbered": _RULE,
    "ordinal": _KEY,
    "original_mirror": _KEY,
    "other": _ENUM,
    "others": _CODE,
    "page_weight": _FIELD,
    "partial": _ENUM,
    "passage_chars": _KEY,
    "passage_coverage": _KEY,
    "path": _ENUM,
    "path_segment": _ENUM,
    "pdi-lexicon-v4": _VERSION,
    "pdi-ranking-v4": _VERSION,
    "pdi_family_keys": _SQL,
    "pdi_folder_rows": _SQL,
    "pdi_matched_passages": _SQL,
    "permit": _ENUM,
    "position": _SQL,
    "project_documents.content_search": _CODE,
    "proposal": _ENUM,
    "proximity_weight": _FIELD,
    "query": _ENUM,
    "ranking": _KEY,
    "ranking_version": _KEY,
    "readiness": _KEY,
    "ready": _ENUM,
    "relevance_resolution": _FIELD,
    "report": _ENUM,
    "retrieval": _KEY,
    "rev": _RULE,
    "rev ": _RULE,
    "revision": _RULE,
    "revision_basis": _KEY,
    "revision_state": _KEY,
    "revision_token": _ENUM,
    "rfi": _ENUM,
    "role": _KEY,
    "role_basis": _KEY,
    "role_weight": _FIELD,
    "rrf_k": _FIELD,
    "rules": _FIELD,
    "s": _RULE,
    "schedule": _ENUM,
    "score": _KEY,
    "section_weight": _FIELD,
    "selected": _KEY,
    "semantic": _KEY,
    "semantic_candidates_truncated": _CODE,
    "semantic_constraint": _KEY,
    "semantic_disabled": _CODE,
    "semantic_partial_coverage": _CODE,
    "semantic_rank": _KEY,
    "semantic_readiness": _KEY,
    "semantic_score": _KEY,
    "semantic_unavailable": _CODE,
    "semantic_unavailable_lexical_fallback": _CODE,
    "semantic_weight": _FIELD,
    "sheet": _RULE,
    "source": _FIELD,
    "source_etag": _KEY,
    "source_sha256": _KEY,
    "source_verified_utc": _KEY,
    "spec": _ENUM,
    "ss": _RULE,
    "start_char": _KEY,
    "submittal": _ENUM,
    "superseded": _ENUM,
    "superseded_by": _FIELD,
    "superseded_factor": _FIELD,
    "tail": _CODE,
    "term": _RULE,
    "text": _SQL,
    "total_units": _KEY,
    "tree_path": _SQL,
    "unknown": _ENUM,
    "utf-8": _VERSION,
    "variant": _KEY,
    "version_key": _KEY,
    "versions": _KEY,
    "warnings": _KEY,
    "web_url": _SQL,
    "||": _SQL,
    # WP-PDI-18: the contextual authority's output keys, rule codes and version.
    "authority_scope": _KEY,
    "contextual_authority": _KEY,
    "contextual_basis": _KEY,
    "stored_authority": _KEY,
    "possible_areas": _KEY,
    "request_possible_areas": _KEY,
    "passage_possible_areas": _KEY,
    "request_areas": _KEY,
    "passage_areas": _KEY,
    "matched_areas": _KEY,
    "rule": _KEY,
    "areas": _KEY,
    "area": _KEY,
    "basis": _KEY,
    "vocabulary": _KEY,
    "unscoped": _CODE,
    "request_in_scope": _CODE,
    "request_out_of_scope": _CODE,
    "request_partly_out_of_scope": _CODE,
    "request_scope_unknown": _CODE,
    "passage_out_of_scope": _CODE,
    "context": _CODE,
    "passage_terms": _CODE,
    "document_role": _CODE,
    "supporting": _ENUM,
    "pdi-authority-scope-v2": _VERSION,
}
#: Numbers of four or more digits the scanned code may hold (bounds, not ids).
ALLOWED_NUMBERS: Final[Mapping[int, str]] = {
    2000: "a scan bound (`MAX_POLICY_SCAN`, `REVISION_SIBLINGS`)",
    4000: "a size bound (`MAX_FEATURE_CHARS`, `MAX_SEMANTIC_CANDIDATE_CHUNKS`)",
    999_999_999: "the semantic score scale (`_SEMANTIC_SCALE`), one below a power of ten",
}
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
_NUMBER: Final = re.compile(r"[0-9]{4,}|\b[0-9]{2}-[0-9]{4}\b")
_WORD: Final = re.compile(r"\A[a-z][a-z0-9_ ]*\Z")
_RE_FUNCTIONS: Final = frozenset(
    {"search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split"}
)
#: `str` methods whose result on a constant is a constant (folded).
_STRING_METHODS: Final = frozenset(
    {"lower", "upper", "casefold", "strip", "lstrip", "rstrip", "title", "capitalize"}
)


#: Conversions between text and bytes: on a constant, the same constant (cc3 C2-4).
_CODEC_METHODS: Final = frozenset({"decode", "encode"})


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


def _text(value: object) -> str | None:
    """A string constant's value; a bytes constant's, decoded (cc3 C2-4)."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", "backslashreplace")
    return None


def _strings(node: ast.AST) -> list[str]:
    return [
        text
        for found in ast.walk(node)
        if isinstance(found, ast.Constant) and (text := _text(found.value)) is not None
    ]


def fold(node: ast.AST) -> str | None:
    """The value of a constant string expression, or `None` (cc2 RR-2).

    `"a"`, `"a" + "b"`, `"%s" % "b"`, an f-string whose fields are constants,
    `"sep".join(<constants>)`, and `.lower()`-style methods on a constant. A
    bytes literal is its decoded text, and `.decode()`/`.encode()` of a constant
    is the constant (cc3 C2-4: `b"tower crane"`, `b"01AB".decode()`).
    """
    if isinstance(node, ast.Constant):
        return _text(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Mod):
        left, right = fold(node.left), fold(node.right)
        if left is None or right is None:
            return None
        return left + right if isinstance(node.op, ast.Add) else left % right
    if isinstance(node, ast.JoinedStr):
        parts = [
            fold(value.value if isinstance(value, ast.FormattedValue) else value)
            for value in node.values
        ]
        return (
            None if any(part is None for part in parts) else "".join(typing.cast(list[str], parts))
        )
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        receiver = fold(node.func.value)
        if receiver is None:
            return None
        if node.func.attr in _STRING_METHODS and not node.args:
            return str(getattr(receiver, node.func.attr)())
        if node.func.attr in _CODEC_METHODS and all(fold(arg) is not None for arg in node.args):
            return receiver
        if node.func.attr == "join" and len(node.args) == 1:
            items = node.args[0]
            if isinstance(items, ast.Tuple | ast.List):
                parts = [fold(item) for item in items.elts]
                if all(part is not None for part in parts):
                    return receiver.join(typing.cast(list[str], parts))
    return None


def _string_expressions(root: ast.AST, skip: set[int]) -> Iterator[tuple[ast.AST, str]]:
    """Every maximal constant string expression under `root` and its folded value."""
    stack = [root]
    while stack:
        node = stack.pop()
        if id(node) in skip:
            continue
        value = (
            fold(node)
            if not isinstance(node, ast.Constant) or isinstance(node.value, str | bytes)
            else None
        )
        if value is not None:
            yield node, value
            continue
        if isinstance(node, ast.JoinedStr):
            # Fields that are not constants: the constant parts are judged alone.
            stack.extend(part for part in node.values if isinstance(part, ast.Constant))
            stack.extend(part.value for part in node.values if isinstance(part, ast.FormattedValue))
            continue
        stack.extend(ast.iter_child_nodes(node))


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


def _identity(node: ast.AST, tainted: frozenset[str] = frozenset()) -> bool:
    """An expression reading a document identity (module docstring).

    Through attributes, method receivers and call arguments, subscripted
    values (not their keys: `served[folder]` is a count), concatenation and
    f-string fields; `getattr(x, "<identity field>")`; and local names
    assigned from an identity (`tainted`).
    """
    if isinstance(node, ast.Name):
        return node.id in IDENTITY or node.id in tainted
    if isinstance(node, ast.Attribute):
        return node.attr in IDENTITY or _identity(node.value, tainted)
    if isinstance(node, ast.Subscript):
        return _identity(node.value, tainted)
    if isinstance(node, ast.Call):
        func = node.func
        if (
            isinstance(func, ast.Name)
            and func.id == "getattr"
            and len(node.args) >= 2
            and fold(node.args[1]) in IDENTITY
        ):
            return True
        receiver = isinstance(func, ast.Attribute) and _identity(func.value, tainted)
        return receiver or any(_identity(arg, tainted) for arg in node.args)
    if isinstance(node, ast.BinOp):
        return _identity(node.left, tainted) or _identity(node.right, tainted)
    if isinstance(node, ast.JoinedStr):
        return any(
            _identity(part.value, tainted)
            for part in node.values
            if isinstance(part, ast.FormattedValue)
        )
    return False


def _assignments(root: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
    """`(target, value)` of every assignment under `root` (loops bind their items)."""
    for node in ast.walk(root):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                yield target, node.value
        elif isinstance(node, ast.AnnAssign | ast.AugAssign | ast.NamedExpr) and node.value:
            yield node.target, node.value
        elif isinstance(node, ast.For | ast.comprehension):
            yield node.target, node.iter


def _names(target: ast.AST) -> set[str]:
    return {name.id for name in ast.walk(target) if isinstance(name, ast.Name)}


def _tainted(root: ast.AST) -> frozenset[str]:
    """Local names assigned from an identity expression, to a fixed point."""
    found: set[str] = set()
    while True:
        more = {
            name
            for target, value in _assignments(root)
            if _identity(value, frozenset(found))
            for name in _names(target)
        } - found
        if not more:
            return frozenset(found)
        found |= more


def _literal_collection(node: ast.AST) -> bool:
    """A literal string or a literal collection holding strings."""
    if fold(node) is not None:
        return True
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "set", "tuple", "list", "dict"}
    ):
        return bool(_strings(node))
    return isinstance(node, ast.Dict | ast.Set | ast.Tuple | ast.List) and bool(_strings(node))


def _local_constants(root: ast.AST, constants: set[str]) -> set[str]:
    """Names that hold literals in `root`: local literal collections, loop names
    over a constant (`for s in SUPPRESS`) and parameters with literal defaults."""
    found: set[str] = set()
    for target, value in _assignments(root):
        if _literal_collection(value) or _constant_ref(value, constants):
            found |= _names(target)
    for node in ast.walk(root):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            arguments = node.args
            positional = [*arguments.posonlyargs, *arguments.args]
            pairs = [
                *zip(
                    positional[len(positional) - len(arguments.defaults) :],
                    arguments.defaults,
                    strict=True,
                ),
                *(
                    (argument, default)
                    for argument, default in zip(
                        arguments.kwonlyargs, arguments.kw_defaults, strict=True
                    )
                    if default is not None
                ),
            ]
            found |= {argument.arg for argument, default in pairs if _literal_collection(default)}
    return found


def _constant_ref(node: ast.AST, constants: set[str]) -> bool:
    """A literal longer than one character, or a constant (or its member)."""
    value = fold(node)
    if value is not None:
        return len(value) > 1
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Set | ast.Tuple | ast.List):
        return any(_constant_ref(item, constants) for item in node.elts)
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Call):
        node = node.func if isinstance(node, ast.Call) else node.value
    return isinstance(node, ast.Name) and node.id in constants


def _number(value: object) -> bool:
    """Four or more digits, not an exact power of ten, not allowlisted."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    if isinstance(value, float) and not value.is_integer():
        return False
    magnitude = int(abs(value))
    return (
        magnitude >= 1_000
        and str(magnitude).rstrip("0") != "1"
        and magnitude not in ALLOWED_NUMBERS
    )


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
    # Not judged as strings: docstrings, the pinned vocabulary, `__all__`.
    skip = _docstrings(tree) | {
        id(module_constants[key])
        for key in (*scope.vocabulary, "__all__")
        if key in module_constants
    }
    for root in roots:
        tainted = _tainted(root)
        refs = constants | _local_constants(root, constants)
        for node, value in _string_expressions(root, skip):
            line = getattr(node, "lineno", 0)
            for kind, pattern in _LITERAL:
                if pattern.search(value):
                    found.append(f"{name}:{line}:literal:{kind}:{value!r}")
            if _NUMBER.search(value):
                found.append(f"{name}:{line}:project_number:{value!r}")
            if value not in ALLOWED_STRINGS:
                found.append(f"{name}:{line}:string:{value!r}")
        for node in ast.walk(root):
            if isinstance(node, ast.Constant) and _number(node.value):
                found.append(f"{name}:{node.lineno}:project_number:{node.value!r}")
            elif isinstance(node, ast.Compare):
                sides = [node.left, *node.comparators]
                if any(_identity(side, tainted) for side in sides) and any(
                    not _identity(side, tainted) and _constant_ref(side, refs) for side in sides
                ):
                    found.append(f"{name}:{node.lineno}:identity_comparison")
            elif isinstance(node, ast.Call):
                found += [f"{name}:{node.lineno}:identity_lookup"] * _lookup(node, refs, tainted)
            elif (
                isinstance(node, ast.Subscript)
                and _identity(node.slice, tainted)
                and _constant_ref(node.value, refs)
            ):
                found.append(f"{name}:{node.lineno}:identity_lookup")
    return found


def _scanned_constant(scope: Scope, key: str) -> bool:
    """Whole modules check every constant; partly scanned modules only their
    vocabulary (the rest of such a module is not ranking code)."""
    return not scope.functions or key in scope.vocabulary


def _lookup(node: ast.Call, constants: set[str], tainted: frozenset[str]) -> bool:
    func = node.func
    args = [*node.args, *(keyword.value for keyword in node.keywords)]
    if isinstance(func, ast.Attribute):
        if func.attr in {"get", "__getitem__", "__contains__", "count", "index"}:
            return any(_identity(arg, tainted) for arg in args) and _constant_ref(
                func.value, constants
            )
        if func.attr in {"startswith", "endswith", "removeprefix", "removesuffix"}:
            return _identity(func.value, tainted) and any(
                _constant_ref(arg, constants) for arg in args
            )
        if (
            func.attr in _RE_FUNCTIONS
            and isinstance(func.value, ast.Name)
            and func.value.id == "re"
        ):
            return any(_identity(arg, tainted) for arg in args) and any(
                fold(arg) is not None or isinstance(arg, ast.JoinedStr) for arg in args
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


#: WP-PDI-18 corrective cycle 1 (B-12): each scope vocabulary version and the
#: digest of its content (`scope_vocabulary_digest`). A content change must come
#: with a new version, appended here: the version is what the ranking pin, the
#: cursors and every contextual basis carry, so a change under an old version
#: would let a pinned benchmark or a cursor continue across vocabularies.
SCOPE_VERSION_DIGESTS: Final[Mapping[str, str]] = {
    "pdi-authority-scope-v1": "111c759fe43b225c97ddcea31cef4a6987785465f5d99370b86a09b402e12d20",
    "pdi-authority-scope-v2": "25402e71ad6de90fb58d2b403c540157e6919078d55c11c4af091a484c081a00",
}
SCOPE_CONTENT: Final = ("SCOPE_AREAS", "AREA_TERMS", "AMBIGUOUS_TERMS", "ROLE_AREAS")


def scope_vocabulary_digest(source: str) -> str:
    """The digest of a scope vocabulary module's content constants (not its version)."""
    constants = _module_constants(ast.parse(source))
    content = {key: _strings(constants[key]) for key in SCOPE_CONTENT if key in constants}
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _scope_version(source: str) -> str:
    constants = _module_constants(ast.parse(source))
    (version,) = _strings(constants["SCOPE_VOCABULARY_VERSION"])
    return version


def test_the_scope_vocabulary_version_is_pinned_to_its_content() -> None:
    source = (DOMAIN / "authority_scope.py").read_text(encoding="utf-8")
    assert SCOPE_VERSION_DIGESTS[_scope_version(source)] == scope_vocabulary_digest(source)
    digests = list(SCOPE_VERSION_DIGESTS.values())
    assert len(set(digests)) == len(digests)  # no two versions share a content


def test_a_content_change_under_the_same_version_is_caught() -> None:
    source = (DOMAIN / "authority_scope.py").read_text(encoding="utf-8")
    planted = source.replace('("dewatering",),', '("dewatering",),\n        ("sump",),', 1)
    assert planted != source
    assert _scope_version(planted) == _scope_version(source)
    assert SCOPE_VERSION_DIGESTS[_scope_version(planted)] != scope_vocabulary_digest(planted)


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


def _scanned_strings() -> set[str]:
    """Every folded string the scanned code holds outside docstrings and vocabulary."""
    found: set[str] = set()
    for scope in SCOPES:
        tree = ast.parse(scope.path.read_text(encoding="utf-8"))
        constants = _module_constants(tree)
        roots: list[ast.AST] = (
            [tree] if not scope.functions else list(_functions(tree, scope.functions))
        )
        roots += [
            constants[node.id]
            for root in list(roots)
            for node in ast.walk(root)
            if scope.functions and isinstance(node, ast.Name) and node.id in constants
        ]
        skip = _docstrings(tree) | {
            id(constants[key]) for key in (*scope.vocabulary, "__all__") if key in constants
        }
        found |= {value for root in roots for _, value in _string_expressions(root, skip)}
    return found


def test_every_allowlisted_string_is_structural_justified_and_used() -> None:
    """cc2 RR-2: the allowlist holds no path, URL, extension or number, every
    entry says why it is structure, and none is stale (each is still read)."""
    for value, reason in ALLOWED_STRINGS.items():
        assert reason.strip(), value
        assert not any(pattern.search(value) for _, pattern in _LITERAL), value
        assert not _NUMBER.search(value), value
    assert all(reason.strip() for reason in ALLOWED_NUMBERS.values())
    assert set(ALLOWED_STRINGS) <= _scanned_strings(), set(ALLOWED_STRINGS) - _scanned_strings()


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


# --- cc2 RR-2: the eight bypasses of the cc1 guard, each caught by its rule ----------

#: `(plant, the rule kinds the guard must report)`: every listed rule must
#: catch the plant on its own (each is proved red alone), so most plants are
#: stopped twice -- by `string` and by the rule named for their shape.
_BYPASSES: Final = (
    (
        "def f(hit):\n"
        "    label = hit.item_name.lower()\n"
        '    return label == "geotechnical report final"\n',
        {"string", "identity_comparison"},
    ),
    (
        "def f(hit):\n"
        '    hide = {"geotechnical report final", "bid tab rev"}\n'
        "    return hit.item_name.lower() in hide\n",
        {"string", "identity_comparison"},
    ),
    (
        'def f(hit):\n    return getattr(hit, "item_name") == "Geotech Final"\n',
        {"string", "identity_comparison"},
    ),
    ("def f(n):\n    return n == 2301\n", {"project_number"}),
    (
        "def f(tokens, hit):\n"
        '    boost = "geotechnical" in tokens and "final" in tokens\n'
        '    return boost or "bearing capacity of the native sand" in hit.text\n',
        {"string"},
    ),
    (
        "import hashlib\n\n"
        "def f(hit):\n"
        '    return hashlib.md5(hit.item_id.encode()).hexdigest()[:4] == "abcd"\n',
        {"string", "identity_comparison"},
    ),
    (
        'def f(hit, special=("geotech final",)):\n    return hit.item_name in special\n',
        {"string", "identity_comparison"},
    ),
    (
        'def f(hit):\n    return hit.item_name == "Geotech Report" + "." + "pdf"\n',
        {"string", "literal", "identity_comparison"},
    ),
    # cc3 C2-4: bytes literals, and text decoded from them.
    ('def f(text):\n    return b"tower crane" in text.encode()\n', {"string"}),
    (
        'def f(hit):\n    return hit.item_id == b"01ABCXYZ".decode()\n',
        {"string", "identity_comparison"},
    ),
    (
        'def f(hit):\n    return hit.item_name.encode() in {b"Geotech Final", b"Bid Tab"}\n',
        {"string", "identity_comparison"},
    ),
    ('def f(name):\n    return name == b"M-2301".decode("ascii")\n', {"project_number"}),
)


@pytest.mark.parametrize(
    ("planted", "kinds"), _BYPASSES, ids=[f"bypass{n}" for n in range(1, len(_BYPASSES) + 1)]
)
def test_the_guard_finds_each_cc1_bypass_by_its_rule(
    tmp_path: Path, planted: str, kinds: set[str]
) -> None:
    module = tmp_path / "semantic.py"
    module.write_text(planted)
    found = {entry.split(":")[2] for entry in violations(Scope(module))}
    assert kinds <= found, found


def test_the_split_literal_is_judged_whole(tmp_path: Path) -> None:
    module = tmp_path / "semantic.py"
    module.write_text('def f(hit):\n    return hit.item_name == "Geotech Report" + "." + "pdf"\n')
    found = violations(Scope(module))
    assert any(entry.endswith(":string:'Geotech Report.pdf'") for entry in found), found
    assert any(":literal:extension:'Geotech Report.pdf'" in entry for entry in found), found


def test_semantic_fusion_and_the_hit_payload_are_scanned() -> None:
    """The reviewer's scope plants: `semantic.py` whole, and `_passage_payload`."""
    scanned = {(scope.path.name, function) for scope in SCOPES for function in scope.functions}
    assert any(scope.path.name == "semantic.py" and not scope.functions for scope in SCOPES)
    assert ("project_document_reads.py", "_passage_payload") in scanned
