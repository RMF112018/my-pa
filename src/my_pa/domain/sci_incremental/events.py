"""Source change events since a watermark (ADR-025 decisions 6 and 10, SCI-R050).

A change event says that one fenced input has a new head::

    {"sequence": <int >= 1>, "family": <FenceFamily token>,
     "native_id": <opaque token>, "version": <int >= 0 | opaque token>,
     "recorded_at": <int >= 0>}

`(family, native_id)` is the fence's `(family, key)` input key and `version` its
typed version (`1` and `"1"` differ, as in the fence). `sequence` is the
watermark coordinate: the position of the event in the committed change feed
(the `record_events` sequence for native families; ADR-025 decision 10).
`recorded_at` is the database commit stamp as integer microseconds; this slice
only orders by it and never reads a clock.

A `ChangeBatch` is the reader's claim "these are all the events with
`after < sequence <= through`". Events are kept sorted by sequence; an exact
duplicate (a re-delivered event) is folded, so replaying a batch is a no-op,
while two different events at one sequence are refused.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from my_pa.domain.sci_incremental.vocabulary import MAX_BATCH_EVENTS
from my_pa.domain.sci_situations.fence import FenceToken, InputKey, Version
from my_pa.domain.sci_situations.vocabulary import (
    FenceFamily,
    InvalidSciValueError,
    opaque_token,
    parse_token,
    positive_int,
    require_member,
)

__all__ = [
    "EVENT_FIELDS",
    "ChangeBatch",
    "ChangeEvent",
    "parse_change_event",
]

#: The exact keys of an event document; any other key is refused.
EVENT_FIELDS: Final = frozenset({"sequence", "family", "native_id", "version", "recorded_at"})


def _non_negative(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidSciValueError(f"{field} must be an integer of at least 0")
    return value


@dataclass(frozen=True, slots=True)
class ChangeEvent:
    """One committed source change: input `(family, native_id)` is now at `version`."""

    sequence: int
    family: FenceFamily
    native_id: str
    version: Version
    recorded_at: int

    def __post_init__(self) -> None:
        positive_int(self.sequence, "sequence")
        require_member(FenceFamily, self.family, "family")
        # FenceToken carries the fence's own key and version checks.
        FenceToken(self.family, self.native_id, self.version)
        _non_negative(self.recorded_at, "recorded_at")

    @property
    def input_key(self) -> InputKey:
        return (self.family, self.native_id)


def parse_change_event(document: object) -> ChangeEvent:
    """A `ChangeEvent` from an external document; refuse anything malformed."""
    if not isinstance(document, Mapping) or set(document) != EVENT_FIELDS:
        raise InvalidSciValueError(f"a change event has exactly the keys {sorted(EVENT_FIELDS)}")
    native_id = opaque_token(document["native_id"], "native_id")
    return ChangeEvent(
        sequence=positive_int(document["sequence"], "sequence"),
        family=parse_token(FenceFamily, document["family"]),
        native_id=native_id,
        version=_version(document["version"]),
        recorded_at=_non_negative(document["recorded_at"], "recorded_at"),
    )


def _version(value: object) -> Version:
    if type(value) is int:
        return _non_negative(value, "version")
    return opaque_token(value, "version")


@dataclass(frozen=True, slots=True)
class ChangeBatch:
    """All change events with `after < sequence <= through`, sorted by sequence."""

    after: int
    through: int
    events: tuple[ChangeEvent, ...]

    def __post_init__(self) -> None:
        _non_negative(self.after, "after")
        _non_negative(self.through, "through")
        if self.through < self.after:
            raise InvalidSciValueError("a batch reads forward: through >= after")
        collected = tuple(self.events)
        if any(type(event) is not ChangeEvent for event in collected):
            raise InvalidSciValueError("a batch holds ChangeEvent values only")
        by_sequence: dict[int, ChangeEvent] = {}
        for event in collected:
            if not self.after < event.sequence <= self.through:
                raise InvalidSciValueError("every event lies in (after, through]")
            seen = by_sequence.get(event.sequence)
            if seen is not None and seen != event:
                raise InvalidSciValueError("two different events share one sequence")
            by_sequence[event.sequence] = event
        if len(by_sequence) > MAX_BATCH_EVENTS:
            raise InvalidSciValueError(f"a batch holds at most {MAX_BATCH_EVENTS} events")
        ordered = tuple(by_sequence[sequence] for sequence in sorted(by_sequence))
        object.__setattr__(self, "events", ordered)

    @classmethod
    def of(cls, after: int, through: int, events: Iterable[ChangeEvent]) -> ChangeBatch:
        return cls(after=after, through=through, events=tuple(events))
