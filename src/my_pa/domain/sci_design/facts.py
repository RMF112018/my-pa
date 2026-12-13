"""SCI-R029 (UC02/11/12): typed design, RFI, submittal and workfront facts, strictly parsed.

A `DesignItem` is one source-bound record of one version of one design
document or decision record: a drawing, spec section, submittal, RFI,
coordination item, meeting decision or constraint. It carries its exact source
(`InputRef` with a mandatory version, plus the instant the source stated it),
its exact locator, its native number and comparable revision, a closed status,
the accountable authority role, explicit dates by kind, an optional stated
requirement (`attribute = value` on a subject), and optional native package,
workfront and activity references. Whether the record is PDI-enrolled, whether
its source currentness was verified and whether it is source-bound or only a
staged passage are explicit facts, never defaults.

A `Relation` joins two keys (item keys or native references) and states its
provenance: `source_link` (an exact source link) or `human_confirmed` (a
recorded confirmation) both need evidence; `candidate` (lexical or fuzzy, e.g.
text-only) never extends a dependency chain (see `findings.py`, `window.py`).

The vocabularies are closed. The parsers fail closed with a `DesignInputError`
on an unknown key, an unknown token, a missing field, a duplicated date kind
or a malformed instant. The literal status token `unknown` is accepted because
"we do not know" is a fact; it is never read as closed or approved.

Pure: no clock, I/O, randomness or `float`. Instants are integer minutes on the
schedule scenario axis (`parse_instant`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.scenario.model import parse_instant
from my_pa.domain.sci.receipt import InputRef

__all__ = [
    "CONFIRMED",
    "DECIDED_STATUSES",
    "DOCUMENT_KINDS",
    "TRACKED_KINDS",
    "AuthorityRole",
    "Binding",
    "DateKind",
    "DatedFact",
    "DesignInputError",
    "DesignItem",
    "ItemKind",
    "ItemStatus",
    "NativeRefs",
    "Provenance",
    "Relation",
    "RelationKind",
    "Requirement",
    "SourceStamp",
    "parse_design_item",
    "parse_relation",
]

_KEY: Final = re.compile(r"\A[A-Za-z0-9_.:/-]{1,64}\Z")
_TEXT_LIMIT: Final = 256


class ItemKind(StrEnum):
    DRAWING = "drawing"
    SPEC = "spec"
    SUBMITTAL = "submittal"
    RFI = "rfi"
    COORDINATION = "coordination"
    MEETING_DECISION = "meeting_decision"
    CONSTRAINT = "constraint"


#: Kinds whose current version is the latest *approved* revision.
DOCUMENT_KINDS: Final = frozenset({ItemKind.DRAWING, ItemKind.SPEC, ItemKind.SUBMITTAL})
#: Kinds tracked as a status log: the latest revision record is the current state.
TRACKED_KINDS: Final = frozenset(
    {ItemKind.RFI, ItemKind.COORDINATION, ItemKind.MEETING_DECISION, ItemKind.CONSTRAINT}
)


class ItemStatus(StrEnum):
    APPROVED = "approved"
    WORKING = "working"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"
    OPEN = "open"
    CLOSED = "closed"
    REOPENED = "reopened"
    UNKNOWN = "unknown"


#: The statuses that mean a decision or approval was actually given. `unknown` is not one.
DECIDED_STATUSES: Final = frozenset({ItemStatus.APPROVED, ItemStatus.CLOSED})


class AuthorityRole(StrEnum):
    OWNER = "owner"
    ARCHITECT = "architect"
    ENGINEER = "engineer"
    DESIGN_CONSULTANT = "design_consultant"
    CONTRACTOR = "contractor"
    SUBCONTRACTOR = "subcontractor"
    UNKNOWN = "unknown"


class DateKind(StrEnum):
    """Each kind is its own fact; a due date is never read as a response date."""

    REQUESTED = "requested"
    DUE = "due"
    RESPONDED = "responded"
    APPROVED = "approved"
    ISSUED = "issued"
    EFFECTIVE = "effective"


class Binding(StrEnum):
    """`source_bound` PDI content; a `staged` passage is never read as current."""

    SOURCE_BOUND = "source_bound"
    STAGED = "staged"


class RelationKind(StrEnum):
    RELIES_ON = "relies_on"  # from a dependent to the exact version it relied on
    REQUIRES = "requires"  # from a workfront/package/activity to a design item it needs
    AFFECTS = "affects"  # a dependency edge (decision -> downstream work -> target)
    REOPENS = "reopens"  # a record that re-asks or reopens an earlier decision


class Provenance(StrEnum):
    SOURCE_LINK = "source_link"
    HUMAN_CONFIRMED = "human_confirmed"
    CANDIDATE = "candidate"


#: Provenances that may support a dependency or a finding.
CONFIRMED: Final = frozenset({Provenance.SOURCE_LINK, Provenance.HUMAN_CONFIRMED})


class DesignInputError(ValueError):
    """A fail-closed parse refusal: `code` is a stable token, `path` the field."""

    def __init__(self, code: str, path: str) -> None:
        super().__init__(f"{code}: {path}")
        self.code = code
        self.path = path


def _is_key(value: object) -> bool:
    return isinstance(value, str) and _KEY.fullmatch(value) is not None


def _is_text(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= _TEXT_LIMIT


@dataclass(frozen=True, slots=True)
class SourceStamp:
    """A fact's source: a versioned `InputRef` and the instant it was stated."""

    ref: InputRef
    as_of: int

    def __post_init__(self) -> None:
        ref: object = self.ref
        if not isinstance(ref, InputRef) or ref.version is None:
            raise DesignInputError("version_missing", "source")
        if type(self.as_of) is not int:
            raise DesignInputError("instant_invalid", "source.as_of")

    def canonical(self) -> dict[str, object]:
        return {**self.ref.canonical(), "as_of": self.as_of}

    def sort_key(self) -> tuple[str, str, str, int]:
        return (*self.ref.sort_key(), self.as_of)

    def text(self) -> str:
        return f"{self.ref.family}:{self.ref.identity}@{self.ref.version}"


@dataclass(frozen=True, slots=True)
class DatedFact:
    kind: DateKind
    at: int

    def __post_init__(self) -> None:
        if not isinstance(self.kind, DateKind):
            raise DesignInputError("token_unknown", "date.kind")
        if type(self.at) is not int:
            raise DesignInputError("instant_invalid", f"date.{self.kind.value}")


@dataclass(frozen=True, slots=True)
class Requirement:
    """One stated requirement: `attribute` of the item's subject equals `value`."""

    attribute: str
    value: str

    def __post_init__(self) -> None:
        if not _is_key(self.attribute):
            raise DesignInputError("key_invalid", "requirement.attribute")
        if not _is_text(self.value):
            raise DesignInputError("text_expected", "requirement.value")


@dataclass(frozen=True, slots=True)
class NativeRefs:
    """Native package / workfront / activity references; `None` means not stated."""

    package: str | None
    workfront: str | None
    activity: str | None

    def __post_init__(self) -> None:
        for name in ("package", "workfront", "activity"):
            value: object = getattr(self, name)
            if value is not None and not _is_key(value):
                raise DesignInputError("key_invalid", f"refs.{name}")


@dataclass(frozen=True, slots=True)
class DesignItem:
    """One source-bound record of one version of one design document or decision.

    `native_number` `None` is an identity-missing record (it cannot be matched
    to its register). `revision` `None` is a revision that cannot be compared.
    Versions compare only within one `revision_scheme`.
    """

    key: str
    kind: ItemKind
    subject: str
    native_number: str | None
    revision: int | None
    revision_scheme: str
    status: ItemStatus
    authority: AuthorityRole
    source: SourceStamp
    locator: str
    binding: Binding
    current_verified: bool
    pdi_enrolled: bool
    hold_point: bool
    requirement: Requirement | None
    dates: tuple[DatedFact, ...]
    refs: NativeRefs

    def __post_init__(self) -> None:
        if not _is_key(self.key):
            raise DesignInputError("key_invalid", "key")
        checks: tuple[tuple[object, type[StrEnum], str], ...] = (
            (self.kind, ItemKind, "kind"),
            (self.status, ItemStatus, "status"),
            (self.authority, AuthorityRole, "authority"),
            (self.binding, Binding, "binding"),
        )
        for value, enum, name in checks:
            if not isinstance(value, enum):
                raise DesignInputError("token_unknown", name)
        if not _is_key(self.subject):
            raise DesignInputError("key_invalid", "subject")
        if self.native_number is not None and not _is_key(self.native_number):
            raise DesignInputError("key_invalid", "native_number")
        revision: object = self.revision
        if revision is not None and (type(revision) is not int or revision < 0):
            raise DesignInputError("revision_invalid", "revision")
        if not _is_key(self.revision_scheme):
            raise DesignInputError("key_invalid", "revision_scheme")
        if not _is_text(self.locator):
            raise DesignInputError("text_expected", "locator")
        for name in ("current_verified", "pdi_enrolled", "hold_point"):
            if type(getattr(self, name)) is not bool:
                raise DesignInputError("bool_expected", name)
        if not all(isinstance(item, DatedFact) for item in self.dates):
            raise DesignInputError("date_invalid", "dates")
        kinds = [item.kind for item in self.dates]
        if len(set(kinds)) != len(kinds):
            raise DesignInputError("date_duplicate", "dates")
        object.__setattr__(
            self,
            "dates",
            tuple(sorted(self.dates, key=lambda item: list(DateKind).index(item.kind))),
        )

    def date_of(self, kind: DateKind) -> int | None:
        return next((item.at for item in self.dates if item.kind is kind), None)

    @property
    def family(self) -> tuple[str, str]:
        """The document family: kind and native number (identity-missing: no family)."""
        return (self.kind.value, self.native_number or "")


@dataclass(frozen=True, slots=True)
class Relation:
    """A typed edge between two keys with its provenance (and evidence when confirmed)."""

    kind: RelationKind
    from_key: str
    to_key: str
    provenance: Provenance
    evidence: SourceStamp | None
    relied_at: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, RelationKind):
            raise DesignInputError("token_unknown", "relation.kind")
        if not isinstance(self.provenance, Provenance):
            raise DesignInputError("token_unknown", "relation.provenance")
        if not _is_key(self.from_key) or not _is_key(self.to_key):
            raise DesignInputError("key_invalid", "relation.key")
        if self.from_key == self.to_key:
            raise DesignInputError("relation_self", "relation.to_key")
        if self.provenance in CONFIRMED and self.evidence is None:
            raise DesignInputError("evidence_missing", "relation.evidence")
        relied: object = self.relied_at
        if self.kind is RelationKind.RELIES_ON:
            if type(relied) is not int:
                raise DesignInputError("instant_invalid", "relation.relied_at")
        elif relied is not None:
            raise DesignInputError("relied_at_unexpected", "relation.relied_at")

    @property
    def confirmed(self) -> bool:
        return self.provenance in CONFIRMED

    def sort_key(self) -> tuple[str, str, str, str]:
        return (self.kind.value, self.from_key, self.to_key, self.provenance.value)

    def text(self) -> str:
        return f"{self.kind.value}:{self.from_key}->{self.to_key}"


# --- strict parsing ----------------------------------------------------------------------


def _mapping(
    value: object, path: str, keys: frozenset[str], optional: frozenset[str] = frozenset()
) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise DesignInputError("object_expected", path)
    found = set(value)
    if not all(isinstance(key, str) for key in found):
        raise DesignInputError("key_unknown", path)
    unknown = found - keys - optional
    if unknown:
        raise DesignInputError("key_unknown", f"{path}.{sorted(unknown)[0]}")
    missing = keys - found
    if missing:
        raise DesignInputError("key_missing", f"{path}.{sorted(missing)[0]}")
    return dict(value)


def _text(value: object, path: str) -> str:
    if not _is_text(value) or not isinstance(value, str):
        raise DesignInputError("text_expected", path)
    return value


def _key(value: object, path: str) -> str:
    if not _is_key(value) or not isinstance(value, str):
        raise DesignInputError("key_invalid", path)
    return value


def _optional_key(value: object, path: str) -> str | None:
    return None if value is None else _key(value, path)


def _instant(value: object, path: str) -> int:
    try:
        return parse_instant(value)
    except ValueError:
        raise DesignInputError("instant_invalid", path) from None


def _bool(value: object, path: str) -> bool:
    if type(value) is not bool:
        raise DesignInputError("bool_expected", path)
    return value


def _token[E: StrEnum](enum: type[E], value: object, path: str) -> E:
    if not isinstance(value, str):
        raise DesignInputError("token_unknown", path)
    try:
        return enum(value)
    except ValueError:
        raise DesignInputError("token_unknown", path) from None


_SOURCE_KEYS: Final = frozenset({"family", "identity", "version", "as_of"})


def _source(value: object, path: str) -> SourceStamp:
    fields = _mapping(value, path, _SOURCE_KEYS)
    try:
        ref = InputRef(
            _text(fields["family"], f"{path}.family"),
            _text(fields["identity"], f"{path}.identity"),
            _text(fields["version"], f"{path}.version"),
        )
    except DesignInputError:
        raise
    except ValueError:
        raise DesignInputError("text_invalid", path) from None
    return SourceStamp(ref, _instant(fields["as_of"], f"{path}.as_of"))


def _revision(value: object, path: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise DesignInputError("revision_invalid", path)
    return value


def _requirement(value: object, path: str) -> Requirement | None:
    if value is None:
        return None
    fields = _mapping(value, path, frozenset({"attribute", "value"}))
    return Requirement(
        _key(fields["attribute"], f"{path}.attribute"), _text(fields["value"], f"{path}.value")
    )


def _dates(value: object, path: str) -> tuple[DatedFact, ...]:
    if not isinstance(value, list | tuple):
        raise DesignInputError("list_expected", path)
    found: list[DatedFact] = []
    for index, entry in enumerate(value):
        where = f"{path}[{index}]"
        fields = _mapping(entry, where, frozenset({"kind", "at"}))
        fact = DatedFact(
            _token(DateKind, fields["kind"], f"{where}.kind"),
            _instant(fields["at"], f"{where}.at"),
        )
        if any(item.kind is fact.kind for item in found):
            raise DesignInputError("date_duplicate", f"{where}.kind")
        found.append(fact)
    return tuple(found)


def _refs(value: object, path: str) -> NativeRefs:
    fields = _mapping(value, path, frozenset({"package", "workfront", "activity"}))
    return NativeRefs(
        _optional_key(fields["package"], f"{path}.package"),
        _optional_key(fields["workfront"], f"{path}.workfront"),
        _optional_key(fields["activity"], f"{path}.activity"),
    )


_ITEM_KEYS: Final = frozenset(
    {
        "key",
        "kind",
        "subject",
        "native_number",
        "revision",
        "revision_scheme",
        "status",
        "authority",
        "source",
        "locator",
        "binding",
        "current_verified",
        "pdi_enrolled",
        "hold_point",
        "requirement",
        "dates",
        "refs",
    }
)


def parse_design_item(document: object) -> DesignItem:
    """Strictly parse one design item; every field is required (some may be null)."""
    fields = _mapping(document, "item", _ITEM_KEYS)
    return DesignItem(
        key=_key(fields["key"], "item.key"),
        kind=_token(ItemKind, fields["kind"], "item.kind"),
        subject=_key(fields["subject"], "item.subject"),
        native_number=_optional_key(fields["native_number"], "item.native_number"),
        revision=_revision(fields["revision"], "item.revision"),
        revision_scheme=_key(fields["revision_scheme"], "item.revision_scheme"),
        status=_token(ItemStatus, fields["status"], "item.status"),
        authority=_token(AuthorityRole, fields["authority"], "item.authority"),
        source=_source(fields["source"], "item.source"),
        locator=_text(fields["locator"], "item.locator"),
        binding=_token(Binding, fields["binding"], "item.binding"),
        current_verified=_bool(fields["current_verified"], "item.current_verified"),
        pdi_enrolled=_bool(fields["pdi_enrolled"], "item.pdi_enrolled"),
        hold_point=_bool(fields["hold_point"], "item.hold_point"),
        requirement=_requirement(fields["requirement"], "item.requirement"),
        dates=_dates(fields["dates"], "item.dates"),
        refs=_refs(fields["refs"], "item.refs"),
    )


_RELATION_KEYS: Final = frozenset(
    {"kind", "from_key", "to_key", "provenance", "evidence", "relied_at"}
)


def parse_relation(document: object) -> Relation:
    """Strictly parse one relation; `evidence` and `relied_at` may be null."""
    fields = _mapping(document, "relation", _RELATION_KEYS)
    evidence = fields["evidence"]
    relied_at = fields["relied_at"]
    return Relation(
        kind=_token(RelationKind, fields["kind"], "relation.kind"),
        from_key=_key(fields["from_key"], "relation.from_key"),
        to_key=_key(fields["to_key"], "relation.to_key"),
        provenance=_token(Provenance, fields["provenance"], "relation.provenance"),
        evidence=None if evidence is None else _source(evidence, "relation.evidence"),
        relied_at=None if relied_at is None else _instant(relied_at, "relation.relied_at"),
    )
