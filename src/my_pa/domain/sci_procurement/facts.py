"""SCI-R028 (UC01): the typed input facts for one long-lead item, and their strict parser.

A long-lead item is a need (required-on-site) instant, a chain of lead-time
components in business (working) time, a release/PO status, a submittal
approval status and the one calendar the item is planned on. Every stated
fact carries its source: an `InputRef` whose version token is mandatory here,
plus the instant (`as_of`) at which the source stated it.

The vocabularies are closed. `parse_long_lead_item` reads a plain mapping of
tokens (the shape a transport would hand over) and fails closed with a
`ProcurementInputError` on an unknown key, an unknown token, a missing field,
a non-decimal or negative duration, or a malformed instant. The literal token
`unknown` is accepted for the release and approval status, because "we do not
know" is a fact; it is never read as released (see `release.py`).

Pure: no clock, I/O, randomness or `float`. Instants are integer minutes on the
schedule scenario axis (`parse_instant`), durations are `Decimal`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.scenario.model import is_calendar_key, parse_instant
from my_pa.domain.sci.receipt import Duration, DurationUnit, InputRef

__all__ = [
    "CHAIN_ORDER",
    "MAX_COMPONENT_STATEMENTS",
    "ApprovalStatus",
    "LeadComponent",
    "LeadComponentKind",
    "LongLeadItem",
    "ProcurementInputError",
    "ReleaseStatus",
    "SourceStamp",
    "parse_long_lead_item",
]

MAX_COMPONENT_STATEMENTS: Final = 64
_DECIMAL_TEXT: Final = re.compile(r"\A[0-9]{1,9}(\.[0-9]{1,6})?\Z")
_ITEM_KEY: Final = re.compile(r"\A[A-Za-z0-9_.-]{1,48}\Z")


class LeadComponentKind(StrEnum):
    """The lead chain, declared in its finish-to-start order (need date last)."""

    SUBMITTAL_PREPARATION = "submittal_preparation"
    SUBMITTAL_REVIEW = "submittal_review"
    FABRICATION = "fabrication"
    SHIPPING = "shipping"
    INSPECTION = "inspection"


#: The fixed finish-to-start order of the chain. Spelled out (not derived from
#: the enum) so a new member cannot silently join the plan.
CHAIN_ORDER: Final[tuple[LeadComponentKind, ...]] = (
    LeadComponentKind.SUBMITTAL_PREPARATION,
    LeadComponentKind.SUBMITTAL_REVIEW,
    LeadComponentKind.FABRICATION,
    LeadComponentKind.SHIPPING,
    LeadComponentKind.INSPECTION,
)


class ReleaseStatus(StrEnum):
    NOT_RELEASED = "not_released"
    RELEASED = "released"
    DELIVERED = "delivered"
    UNKNOWN = "unknown"


class ApprovalStatus(StrEnum):
    NOT_SUBMITTED = "not_submitted"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class ProcurementInputError(ValueError):
    """A fail-closed parse refusal: `code` is a stable token, `path` the field."""

    def __init__(self, code: str, path: str) -> None:
        super().__init__(f"{code}: {path}")
        self.code = code
        self.path = path


@dataclass(frozen=True, slots=True)
class SourceStamp:
    """A fact's source: a versioned `InputRef` and the instant it was stated."""

    ref: InputRef
    as_of: int

    def __post_init__(self) -> None:
        ref: object = self.ref
        if not isinstance(ref, InputRef) or ref.version is None:
            raise ProcurementInputError("version_missing", "source")
        if type(self.as_of) is not int:
            raise ProcurementInputError("instant_invalid", "source.as_of")

    def canonical(self) -> dict[str, object]:
        return {**self.ref.canonical(), "as_of": self.as_of}


@dataclass(frozen=True, slots=True)
class LeadComponent:
    """One source's statement of one lead-time component, in working time.

    `calendar_id` is the calendar the source measured the duration on; `None`
    means the item's own calendar.
    """

    kind: LeadComponentKind
    duration: Duration
    source: SourceStamp
    calendar_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, LeadComponentKind):
            raise ProcurementInputError("token_unknown", "component.kind")
        if self.duration.value < 0:
            raise ProcurementInputError("duration_negative", f"component.{self.kind.value}")
        if self.calendar_id is not None and not is_calendar_key(self.calendar_id):
            raise ProcurementInputError("calendar_invalid", f"component.{self.kind.value}")

    def sort_key(self) -> tuple[int, str, str, str, str, str]:
        ref = self.source.ref
        return (
            CHAIN_ORDER.index(self.kind),
            ref.family,
            ref.identity,
            ref.version or "",
            str(self.duration.value),
            self.duration.unit.value,
        )


@dataclass(frozen=True, slots=True)
class LongLeadItem:
    """One long-lead item's facts. Components are stored in chain order."""

    item_key: str
    need_by: int
    need_source: SourceStamp
    components: tuple[LeadComponent, ...]
    release_status: ReleaseStatus
    approval_status: ApprovalStatus
    calendar_id: str
    released_at: int | None = None

    def __post_init__(self) -> None:
        key: object = self.item_key
        if not isinstance(key, str) or not _ITEM_KEY.fullmatch(key):
            raise ProcurementInputError("item_key_invalid", "item_key")
        if not isinstance(self.release_status, ReleaseStatus):
            raise ProcurementInputError("token_unknown", "release_status")
        if not isinstance(self.approval_status, ApprovalStatus):
            raise ProcurementInputError("token_unknown", "approval_status")
        if not is_calendar_key(self.calendar_id):
            raise ProcurementInputError("calendar_invalid", "calendar_id")
        if len(self.components) > MAX_COMPONENT_STATEMENTS:
            raise ProcurementInputError("too_many_components", "components")
        object.__setattr__(
            self, "components", tuple(sorted(set(self.components), key=LeadComponent.sort_key))
        )


# --- strict parsing ----------------------------------------------------------------------


def _mapping(
    value: object, path: str, keys: frozenset[str], optional: frozenset[str]
) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise ProcurementInputError("object_expected", path)
    found = set(value)
    if not all(isinstance(key, str) for key in found):
        raise ProcurementInputError("key_unknown", path)
    unknown = found - keys - optional
    if unknown:
        raise ProcurementInputError("key_unknown", f"{path}.{sorted(unknown)[0]}")
    missing = keys - found
    if missing:
        raise ProcurementInputError("key_missing", f"{path}.{sorted(missing)[0]}")
    return dict(value)


def _text(value: object, path: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProcurementInputError("text_expected", path)
    return value


def _instant(value: object, path: str) -> int:
    try:
        return parse_instant(value)
    except ValueError:
        raise ProcurementInputError("instant_invalid", path) from None


def _token[E: StrEnum](enum: type[E], value: object, path: str) -> E:
    if not isinstance(value, str):
        raise ProcurementInputError("token_unknown", path)
    try:
        return enum(value)
    except ValueError:
        raise ProcurementInputError("token_unknown", path) from None


_SOURCE_KEYS: Final = frozenset({"family", "identity", "version", "as_of"})


def _source(value: object, path: str) -> SourceStamp:
    fields = _mapping(value, path, _SOURCE_KEYS, frozenset())
    try:
        ref = InputRef(
            _text(fields["family"], f"{path}.family"),
            _text(fields["identity"], f"{path}.identity"),
            _text(fields["version"], f"{path}.version"),
        )
    except ProcurementInputError:
        raise
    except ValueError:
        raise ProcurementInputError("text_invalid", path) from None
    return SourceStamp(ref, _instant(fields["as_of"], f"{path}.as_of"))


def _decimal(value: object, path: str) -> Decimal:
    if not isinstance(value, str) or not _DECIMAL_TEXT.fullmatch(value):
        raise ProcurementInputError("decimal_invalid", path)
    try:
        return Decimal(value)
    except InvalidOperation:  # unreachable after the pattern; kept fail-closed
        raise ProcurementInputError("decimal_invalid", path) from None


_COMPONENT_KEYS: Final = frozenset({"kind", "value", "unit", "source"})
_COMPONENT_OPTIONAL: Final = frozenset({"calendar_id"})


def _component(value: object, path: str) -> LeadComponent:
    fields = _mapping(value, path, _COMPONENT_KEYS, _COMPONENT_OPTIONAL)
    kind = _token(LeadComponentKind, fields["kind"], f"{path}.kind")
    duration = Duration(
        _decimal(fields["value"], f"{path}.value"),
        _token(DurationUnit, fields["unit"], f"{path}.unit"),
    )
    calendar = fields.get("calendar_id")
    if calendar is not None and not is_calendar_key(calendar):
        raise ProcurementInputError("calendar_invalid", f"{path}.calendar_id")
    return LeadComponent(
        kind=kind,
        duration=duration,
        source=_source(fields["source"], f"{path}.source"),
        calendar_id=calendar if isinstance(calendar, str) else None,
    )


_ITEM_KEYS: Final = frozenset(
    {
        "item_key",
        "need_by",
        "need_source",
        "calendar_id",
        "release_status",
        "released_at",
        "approval_status",
        "components",
    }
)


def parse_long_lead_item(document: object) -> LongLeadItem:
    """Strictly parse one item; every field is required (`released_at` may be null)."""
    fields = _mapping(document, "item", _ITEM_KEYS, frozenset())
    components = fields["components"]
    if not isinstance(components, list | tuple):
        raise ProcurementInputError("list_expected", "item.components")
    if len(components) > MAX_COMPONENT_STATEMENTS:
        raise ProcurementInputError("too_many_components", "item.components")
    released_at = fields["released_at"]
    calendar = fields["calendar_id"]
    if not is_calendar_key(calendar):
        raise ProcurementInputError("calendar_invalid", "item.calendar_id")
    item_key = _text(fields["item_key"], "item.item_key")
    return LongLeadItem(
        item_key=item_key,
        need_by=_instant(fields["need_by"], "item.need_by"),
        need_source=_source(fields["need_source"], "item.need_source"),
        components=tuple(
            _component(item, f"item.components[{index}]") for index, item in enumerate(components)
        ),
        release_status=_token(ReleaseStatus, fields["release_status"], "item.release_status"),
        approval_status=_token(ApprovalStatus, fields["approval_status"], "item.approval_status"),
        calendar_id=calendar if isinstance(calendar, str) else "",
        released_at=None if released_at is None else _instant(released_at, "item.released_at"),
    )
