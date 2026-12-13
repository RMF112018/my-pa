"""SCI-R042: typed retrieval candidates, relationship edges and queries, strictly parsed.

A `Candidate` is one passage of one version of one source, produced by one
existing retrieval lane (`exact`, `lexical`, `vector` or `relationship`) with
that lane's raw score. It carries its source kind and native id, version,
project scope (an exact project id, or `unknown`), authoring role, locator,
the instant it was indexed, the instant it became available, its availability
status and a bounded excerpt. Scores are exact: an `int` or a decimal string,
never a `float`. Scores are comparable only within one lane.

`relationship` candidates are the passages a caller's graph lookup can reach;
they enter a result only through a relationship edge from admitted direct
evidence (`rank.py`), never on their own.

An `Edge` is a labeled relation between two source ids: `accepted` (a
confirmed link) or `proposed` (a candidate link that was never confirmed).

A `Query` states the principal's explicit project grants, the target project,
whether cross-project and unknown scope are each requested and authorized, the
as-of instant, the source-kind, role, method and version-pin filters, the
kinds for which an eligible corpus exists, and the bounds.

The vocabularies are closed. The parsers fail closed with a
`RetrievalInputError` on an unknown key, an unknown token, a missing field, a
malformed instant or score, or an out-of-range bound. The literal availability
token `unknown` is accepted because "we do not know" is a fact; it is never
read as current.

Pure: no clock, I/O, randomness or `float`. Instants are integer minutes on the
schedule scenario axis (`parse_instant`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.scenario.model import format_instant, parse_instant

__all__ = [
    "AUTHORITY_TIER",
    "DIRECT_METHODS",
    "MAX_BOUND",
    "UNKNOWN_PROJECT",
    "Availability",
    "Bounds",
    "Candidate",
    "Edge",
    "EdgeLabel",
    "Query",
    "RelationKind",
    "RetrievalInputError",
    "RetrievalMethod",
    "Role",
    "ScopeGrant",
    "SourceKind",
    "parse_candidate",
    "parse_edge",
    "parse_query",
]

_KEY: Final = re.compile(r"\A[A-Za-z0-9_.:/-]{1,64}\Z")
_SCORE: Final = re.compile(r"\A-?(0|[1-9][0-9]{0,17})(\.[0-9]{1,9})?\Z")
_SCORE_LIMIT: Final = 10**18
_TEXT_LIMIT: Final = 256
_EXCERPT_LIMIT: Final = 100_000
#: The literal project token for a candidate whose project is not known.
UNKNOWN_PROJECT: Final = "unknown"


class SourceKind(StrEnum):
    RECORD = "record"  # a native structured record (task, project field, register row)
    DOCUMENT = "document"  # a source-bound PDI document passage
    KNOWLEDGE = "knowledge"  # an existing knowledge-layer item
    EMAIL = "email"
    TRANSCRIPT = "transcript"


#: Evidence authority tier by source kind: lower is more authoritative. A native
#: record outranks a source-bound document, which outranks a derived knowledge
#: item, which outranks correspondence and transcripts.
AUTHORITY_TIER: Final[Mapping[SourceKind, int]] = {
    SourceKind.RECORD: 0,
    SourceKind.DOCUMENT: 1,
    SourceKind.KNOWLEDGE: 2,
    SourceKind.EMAIL: 3,
    SourceKind.TRANSCRIPT: 3,
}


class Role(StrEnum):
    OWNER = "owner"
    ARCHITECT = "architect"
    ENGINEER = "engineer"
    DESIGN_CONSULTANT = "design_consultant"
    CONTRACTOR = "contractor"
    SUBCONTRACTOR = "subcontractor"
    UNKNOWN = "unknown"


class Availability(StrEnum):
    """Only `current` is retrievable; `unknown` is a status, never current."""

    CURRENT = "current"
    STAGED = "staged"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"
    UNKNOWN = "unknown"


class RetrievalMethod(StrEnum):
    EXACT = "exact"
    LEXICAL = "lexical"
    VECTOR = "vector"
    RELATIONSHIP = "relationship"


#: The lanes that find evidence directly (relationship candidates need an edge).
DIRECT_METHODS: Final = frozenset(
    {RetrievalMethod.EXACT, RetrievalMethod.LEXICAL, RetrievalMethod.VECTOR}
)


class EdgeLabel(StrEnum):
    ACCEPTED = "accepted"
    PROPOSED = "proposed"


class RelationKind(StrEnum):
    REFERENCES = "references"
    SUPERSEDES = "supersedes"
    RESPONDS_TO = "responds_to"
    ATTACHED_TO = "attached_to"
    SAME_SUBJECT = "same_subject"


class RetrievalInputError(ValueError):
    """A fail-closed parse refusal: `code` is a stable token, `path` the field."""

    def __init__(self, code: str, path: str) -> None:
        super().__init__(f"{code}: {path}")
        self.code = code
        self.path = path


def _is_key(value: object) -> bool:
    return isinstance(value, str) and _KEY.fullmatch(value) is not None


def _is_project(value: object) -> bool:
    return _is_key(value) and value != UNKNOWN_PROJECT


def _is_instant(value: object) -> bool:
    if type(value) is not int:
        return False
    try:
        format_instant(value)
    except ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class Candidate:
    """One passage from one lane. `project` `None` is the `unknown` project scope."""

    source_kind: SourceKind
    source_id: str
    version: str
    project: str | None
    role: Role
    locator: str
    indexed_at: int
    available_from: int
    status: Availability
    method: RetrievalMethod
    score: Decimal
    excerpt: str

    def __post_init__(self) -> None:
        checks: tuple[tuple[object, type[StrEnum], str], ...] = (
            (self.source_kind, SourceKind, "source_kind"),
            (self.role, Role, "role"),
            (self.status, Availability, "status"),
            (self.method, RetrievalMethod, "method"),
        )
        for value, enum, name in checks:
            if not isinstance(value, enum):
                raise RetrievalInputError("token_unknown", name)
        if not _is_key(self.source_id):
            raise RetrievalInputError("key_invalid", "source_id")
        if not _is_key(self.version):
            raise RetrievalInputError("key_invalid", "version")
        if self.project is not None and not _is_project(self.project):
            raise RetrievalInputError("key_invalid", "project")
        locator: object = self.locator
        if not isinstance(locator, str) or not 1 <= len(locator) <= _TEXT_LIMIT:
            raise RetrievalInputError("text_expected", "locator")
        for name in ("indexed_at", "available_from"):
            if not _is_instant(getattr(self, name)):
                raise RetrievalInputError("instant_invalid", name)
        score: object = self.score
        if not isinstance(score, Decimal) or not score.is_finite():
            raise RetrievalInputError("score_invalid", "score")
        excerpt: object = self.excerpt
        if not isinstance(excerpt, str) or len(excerpt) > _EXCERPT_LIMIT:
            raise RetrievalInputError("text_expected", "excerpt")

    @property
    def passage(self) -> tuple[str, str, str]:
        """The passage identity, independent of the lane that found it."""
        return (self.source_id, self.version, self.locator)

    @property
    def tier(self) -> int:
        return AUTHORITY_TIER[self.source_kind]

    def sort_key(self) -> tuple[str, str, str, str]:
        return (*self.passage, self.method.value)


@dataclass(frozen=True, slots=True)
class Edge:
    """A labeled relation from `src` to `dst` (source ids). Never an access grant."""

    src: str
    dst: str
    label: EdgeLabel
    relation: RelationKind

    def __post_init__(self) -> None:
        if not isinstance(self.label, EdgeLabel):
            raise RetrievalInputError("token_unknown", "edge.label")
        if not isinstance(self.relation, RelationKind):
            raise RetrievalInputError("token_unknown", "edge.relation")
        if not _is_key(self.src) or not _is_key(self.dst):
            raise RetrievalInputError("key_invalid", "edge.key")
        if self.src == self.dst:
            raise RetrievalInputError("edge_self", "edge.dst")

    def sort_key(self) -> tuple[str, str, str, str]:
        return (self.src, self.dst, self.relation.value, self.label.value)

    def canonical(self) -> dict[str, object]:
        return {
            "src": self.src,
            "dst": self.dst,
            "label": self.label.value,
            "relation": self.relation.value,
        }


@dataclass(frozen=True, slots=True)
class ScopeGrant:
    """A widening of scope: it takes effect only when both requested and authorized."""

    requested: bool
    authorized: bool

    def __post_init__(self) -> None:
        flags: tuple[object, object] = (self.requested, self.authorized)
        if not all(type(flag) is bool for flag in flags):
            raise RetrievalInputError("bool_expected", "grant")

    @property
    def effective(self) -> bool:
        return self.requested and self.authorized


#: Every bound is an integer in `[minimum, MAX_BOUND[name]]`.
MAX_BOUND: Final[Mapping[str, int]] = {
    "max_items": 50,
    "max_chars_per_item": 4_000,
    "max_hops": 3,
    "max_expansion": 50,
    "rrf_k": 1_000,
}
_MIN_BOUND: Final[Mapping[str, int]] = {
    "max_items": 1,
    "max_chars_per_item": 1,
    "max_hops": 0,
    "max_expansion": 0,
    "rrf_k": 1,
}


@dataclass(frozen=True, slots=True)
class Bounds:
    max_items: int
    max_chars_per_item: int
    max_hops: int
    max_expansion: int
    rrf_k: int

    def __post_init__(self) -> None:
        for name, ceiling in MAX_BOUND.items():
            value: object = getattr(self, name)
            if type(value) is not int or not _MIN_BOUND[name] <= value <= ceiling:
                raise RetrievalInputError("bound_invalid", f"bounds.{name}")

    def canonical(self) -> dict[str, object]:
        return {name: getattr(self, name) for name in MAX_BOUND}


@dataclass(frozen=True, slots=True)
class Query:
    """The principal's scope and the retrieval filters. `roles` `None` means every role."""

    project: str
    grants: frozenset[str]
    cross_project: ScopeGrant
    unknown_scope: ScopeGrant
    as_of: int
    kinds: frozenset[SourceKind]
    roles: frozenset[Role] | None
    methods: frozenset[RetrievalMethod]
    version_pins: Mapping[str, str]
    corpus_present: frozenset[SourceKind]
    bounds: Bounds

    def __post_init__(self) -> None:
        if not _is_project(self.project):
            raise RetrievalInputError("key_invalid", "query.project")
        grants: object = self.grants
        if not isinstance(grants, frozenset) or not all(_is_project(item) for item in grants):
            raise RetrievalInputError("key_invalid", "query.grants")
        for name in ("cross_project", "unknown_scope"):
            if not isinstance(getattr(self, name), ScopeGrant):
                raise RetrievalInputError("grant_invalid", f"query.{name}")
        if not _is_instant(self.as_of):
            raise RetrievalInputError("instant_invalid", "query.as_of")
        sets: tuple[tuple[object, type[StrEnum], str], ...] = (
            (self.kinds, SourceKind, "kinds"),
            (self.methods, RetrievalMethod, "methods"),
            (self.corpus_present, SourceKind, "corpus_present"),
        )
        for value, enum, name in sets:
            if not isinstance(value, frozenset) or not all(isinstance(i, enum) for i in value):
                raise RetrievalInputError("token_unknown", f"query.{name}")
        if not self.kinds:
            raise RetrievalInputError("list_empty", "query.kinds")
        if not self.methods & DIRECT_METHODS:
            raise RetrievalInputError("direct_method_missing", "query.methods")
        roles: object = self.roles
        if roles is not None and (
            not isinstance(roles, frozenset)
            or not roles
            or not all(isinstance(item, Role) for item in roles)
        ):
            raise RetrievalInputError("token_unknown", "query.roles")
        pins: object = self.version_pins
        if not isinstance(pins, Mapping) or not all(
            _is_key(key) and _is_key(value) for key, value in pins.items()
        ):
            raise RetrievalInputError("key_invalid", "query.version_pins")
        if not isinstance(self.bounds, Bounds):
            raise RetrievalInputError("bounds_invalid", "query.bounds")


# --- strict parsing ----------------------------------------------------------------------


def _mapping(value: object, path: str, keys: frozenset[str]) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise RetrievalInputError("object_expected", path)
    found = set(value)
    if not all(isinstance(key, str) for key in found):
        raise RetrievalInputError("key_unknown", path)
    unknown = found - keys
    if unknown:
        raise RetrievalInputError("key_unknown", f"{path}.{sorted(unknown)[0]}")
    missing = keys - found
    if missing:
        raise RetrievalInputError("key_missing", f"{path}.{sorted(missing)[0]}")
    return dict(value)


def _key(value: object, path: str) -> str:
    if not _is_key(value) or not isinstance(value, str):
        raise RetrievalInputError("key_invalid", path)
    return value


def _project(value: object, path: str) -> str:
    if not _is_project(value) or not isinstance(value, str):
        raise RetrievalInputError("key_invalid", path)
    return value


def _text(value: object, path: str, limit: int, minimum: int = 1) -> str:
    if not isinstance(value, str) or not minimum <= len(value) <= limit:
        raise RetrievalInputError("text_expected", path)
    return value


def _instant(value: object, path: str) -> int:
    try:
        return parse_instant(value)
    except ValueError:
        raise RetrievalInputError("instant_invalid", path) from None


def _bool(value: object, path: str) -> bool:
    if type(value) is not bool:
        raise RetrievalInputError("bool_expected", path)
    return value


def _token[E: StrEnum](enum: type[E], value: object, path: str) -> E:
    if not isinstance(value, str):
        raise RetrievalInputError("token_unknown", path)
    try:
        return enum(value)
    except ValueError:
        raise RetrievalInputError("token_unknown", path) from None


def _tokens[E: StrEnum](enum: type[E], value: object, path: str) -> frozenset[E]:
    if not isinstance(value, list | tuple):
        raise RetrievalInputError("list_expected", path)
    found = [_token(enum, item, f"{path}[{index}]") for index, item in enumerate(value)]
    if len(set(found)) != len(found):
        raise RetrievalInputError("token_duplicate", path)
    return frozenset(found)


def _score(value: object, path: str) -> Decimal:
    """An exact integer or a plain decimal string; never a float, exponent or sign `+`."""
    if type(value) is int:
        if not -_SCORE_LIMIT < value < _SCORE_LIMIT:
            raise RetrievalInputError("score_invalid", path)
        return Decimal(value)
    if not isinstance(value, str) or _SCORE.fullmatch(value) is None:
        raise RetrievalInputError("score_invalid", path)
    return Decimal(value)


_CANDIDATE_KEYS: Final = frozenset(
    {
        "source_kind",
        "source_id",
        "version",
        "project",
        "role",
        "locator",
        "indexed_at",
        "available_from",
        "status",
        "method",
        "score",
        "excerpt",
    }
)


def parse_candidate(document: object) -> Candidate:
    """Strictly parse one candidate; every field is required."""
    fields = _mapping(document, "candidate", _CANDIDATE_KEYS)
    project = fields["project"]
    return Candidate(
        source_kind=_token(SourceKind, fields["source_kind"], "candidate.source_kind"),
        source_id=_key(fields["source_id"], "candidate.source_id"),
        version=_key(fields["version"], "candidate.version"),
        project=None if project == UNKNOWN_PROJECT else _project(project, "candidate.project"),
        role=_token(Role, fields["role"], "candidate.role"),
        locator=_text(fields["locator"], "candidate.locator", _TEXT_LIMIT),
        indexed_at=_instant(fields["indexed_at"], "candidate.indexed_at"),
        available_from=_instant(fields["available_from"], "candidate.available_from"),
        status=_token(Availability, fields["status"], "candidate.status"),
        method=_token(RetrievalMethod, fields["method"], "candidate.method"),
        score=_score(fields["score"], "candidate.score"),
        excerpt=_text(fields["excerpt"], "candidate.excerpt", _EXCERPT_LIMIT, 0),
    )


_EDGE_KEYS: Final = frozenset({"src", "dst", "label", "relation"})


def parse_edge(document: object) -> Edge:
    """Strictly parse one edge; the label is `accepted` or `proposed`, nothing else."""
    fields = _mapping(document, "edge", _EDGE_KEYS)
    return Edge(
        src=_key(fields["src"], "edge.src"),
        dst=_key(fields["dst"], "edge.dst"),
        label=_token(EdgeLabel, fields["label"], "edge.label"),
        relation=_token(RelationKind, fields["relation"], "edge.relation"),
    )


def _grant(value: object, path: str) -> ScopeGrant:
    fields = _mapping(value, path, frozenset({"requested", "authorized"}))
    return ScopeGrant(
        _bool(fields["requested"], f"{path}.requested"),
        _bool(fields["authorized"], f"{path}.authorized"),
    )


def _bounds(value: object, path: str) -> Bounds:
    fields = _mapping(value, path, frozenset(MAX_BOUND))
    values: dict[str, int] = {}
    for name in MAX_BOUND:
        bound = fields[name]
        if type(bound) is not int or not _MIN_BOUND[name] <= bound <= MAX_BOUND[name]:
            raise RetrievalInputError("bound_invalid", f"{path}.{name}")
        values[name] = bound
    return Bounds(
        max_items=values["max_items"],
        max_chars_per_item=values["max_chars_per_item"],
        max_hops=values["max_hops"],
        max_expansion=values["max_expansion"],
        rrf_k=values["rrf_k"],
    )


def _pins(value: object, path: str) -> dict[str, str]:
    if not isinstance(value, list | tuple):
        raise RetrievalInputError("list_expected", path)
    pins: dict[str, str] = {}
    for index, entry in enumerate(value):
        where = f"{path}[{index}]"
        fields = _mapping(entry, where, frozenset({"source_id", "version"}))
        source = _key(fields["source_id"], f"{where}.source_id")
        if source in pins:
            raise RetrievalInputError("pin_duplicate", f"{where}.source_id")
        pins[source] = _key(fields["version"], f"{where}.version")
    return pins


def _grants(value: object, path: str) -> frozenset[str]:
    if not isinstance(value, list | tuple):
        raise RetrievalInputError("list_expected", path)
    found = [_project(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if len(set(found)) != len(found):
        raise RetrievalInputError("grant_duplicate", path)
    return frozenset(found)


_QUERY_KEYS: Final = frozenset(
    {
        "project",
        "grants",
        "cross_project",
        "unknown_scope",
        "as_of",
        "kinds",
        "roles",
        "methods",
        "version_pins",
        "corpus_present",
        "bounds",
    }
)


def parse_query(document: object) -> Query:
    """Strictly parse one query; `roles` may be null (every role), nothing else may."""
    fields = _mapping(document, "query", _QUERY_KEYS)
    roles = fields["roles"]
    return Query(
        project=_project(fields["project"], "query.project"),
        grants=_grants(fields["grants"], "query.grants"),
        cross_project=_grant(fields["cross_project"], "query.cross_project"),
        unknown_scope=_grant(fields["unknown_scope"], "query.unknown_scope"),
        as_of=_instant(fields["as_of"], "query.as_of"),
        kinds=_tokens(SourceKind, fields["kinds"], "query.kinds"),
        roles=None if roles is None else _tokens(Role, roles, "query.roles"),
        methods=_tokens(RetrievalMethod, fields["methods"], "query.methods"),
        version_pins=_pins(fields["version_pins"], "query.version_pins"),
        corpus_present=_tokens(SourceKind, fields["corpus_present"], "query.corpus_present"),
        bounds=_bounds(fields["bounds"], "query.bounds"),
    )
