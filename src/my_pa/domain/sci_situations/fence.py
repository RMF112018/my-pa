"""The input fence of an SCI revision (ADR-025 decision 6, SCI-R020).

A revision's input fence is the immutable set of input heads it was derived
from: one typed version token per input, keyed by `(family, key)`. Its document::

    {"schema_version": 1,
     "tokens": [{"family": <FenceFamily>, "key": <token>, "version": <int|token>}, ...]}

is sorted by `(family, key)`, encoded with ADR-014 decision 6 canonical JSON and
hashed as `sha256(b"sci-situation-input-fence-v1\\n" + canonical_json(document))`
(`input_fence_digest`). One input has one head, so a repeated `(family, key)` is
refused. A version is an `int` (a sequence, a `version` column) or an opaque
ASCII token (a derivation or revision ID); `1` and `"1"` are different versions.

`compare_fence` is the pure half of the before-serve and before-commit check:
given the heads the caller re-read (under `FOR SHARE` in the writer, through the
ordinary authorization path in a read), it answers

* `withheld` when any fenced input is denied to the caller, with no reasons, so
  no ID or count leaks (F010);
* `stale` with one reason per input whose head moved or is gone;
* `current` otherwise. A current head the fence does not name is ignored: it was
  not an input.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_situations.vocabulary import (
    MAX_FENCE_TOKENS,
    FenceFamily,
    FenceStatus,
    InvalidSciValueError,
    StaleReason,
    opaque_token,
    require_member,
)

__all__ = [
    "FENCE_DOMAIN",
    "FENCE_SCHEMA_VERSION",
    "FenceToken",
    "FenceVerdict",
    "InputFence",
    "InputKey",
    "StaleInput",
    "Version",
    "compare_fence",
]

#: Domain separator of the input-fence digest (chosen by SCI-WP03; ADR-025 names none).
FENCE_DOMAIN: Final = b"sci-situation-input-fence-v1\n"
FENCE_SCHEMA_VERSION: Final = 1

type Version = int | str
type InputKey = tuple[FenceFamily, str]


def _version(value: object) -> Version:
    if type(value) is int:
        if value < 0:
            raise InvalidSciValueError("an integer version is not negative")
        return value
    if type(value) is str:
        return opaque_token(value, "version")
    raise InvalidSciValueError("a version is an int or an opaque token")


@dataclass(frozen=True, slots=True)
class FenceToken:
    """One input head: the family, the input's key within it, and its version."""

    family: FenceFamily
    key: str
    version: Version

    def __post_init__(self) -> None:
        require_member(FenceFamily, self.family, "family")
        opaque_token(self.key, "key")
        _version(self.version)

    @property
    def input_key(self) -> InputKey:
        return (self.family, self.key)

    def as_object(self) -> dict[str, object]:
        return {"family": self.family.value, "key": self.key, "version": self.version}


@dataclass(frozen=True, slots=True)
class InputFence:
    """The immutable, sorted set of input heads one revision was derived from."""

    tokens: tuple[FenceToken, ...]
    schema_version: int = FENCE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != FENCE_SCHEMA_VERSION:
            raise InvalidSciValueError("unsupported fence schema_version")
        collected = tuple(self.tokens)
        if any(type(token) is not FenceToken for token in collected):
            raise InvalidSciValueError("a fence holds FenceToken values only")
        ordered = tuple(sorted(collected, key=lambda t: (t.family.value, t.key)))
        if not 0 < len(ordered) <= MAX_FENCE_TOKENS:
            raise InvalidSciValueError(f"a fence holds 1-{MAX_FENCE_TOKENS} tokens")
        if len({token.input_key for token in ordered}) != len(ordered):
            raise InvalidSciValueError("a fence names one head per input")
        object.__setattr__(self, "tokens", ordered)

    @classmethod
    def of(cls, tokens: Iterable[FenceToken]) -> InputFence:
        return cls(tokens=tuple(tokens))

    def document(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "tokens": [token.as_object() for token in self.tokens],
        }

    def digest(self) -> str:
        """`input_fence_digest`: lowercase hex SHA-256 of the domain-separated document."""
        encoded = canonical_json(self.document())
        return hashlib.sha256(FENCE_DOMAIN + encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class StaleInput:
    """One fenced input that no longer matches: what was fenced and what is current."""

    family: FenceFamily
    key: str
    reason: StaleReason
    fenced_version: Version
    current_version: Version | None


@dataclass(frozen=True, slots=True)
class FenceVerdict:
    """The compare answer. `stale_inputs` is empty unless `status` is `stale`."""

    status: FenceStatus
    stale_inputs: tuple[StaleInput, ...] = ()

    @property
    def is_current(self) -> bool:
        return self.status is FenceStatus.CURRENT


def compare_fence(
    fence: InputFence,
    current_heads: Mapping[InputKey, Version],
    *,
    denied: frozenset[InputKey] = frozenset(),
) -> FenceVerdict:
    """Is a revision derived under `fence` still current against `current_heads`?

    `current_heads` maps each input the caller could re-read to its current
    version; an absent key means the input is gone. `denied` names the inputs
    the caller may not read: any of them in the fence withholds the revision.
    """
    if type(fence) is not InputFence:
        raise InvalidSciValueError("compare_fence needs an InputFence")
    if any(token.input_key in denied for token in fence.tokens):
        return FenceVerdict(FenceStatus.WITHHELD)
    stale: list[StaleInput] = []
    for token in fence.tokens:
        if token.input_key not in current_heads:
            stale.append(
                StaleInput(token.family, token.key, StaleReason.INPUT_ABSENT, token.version, None)
            )
            continue
        current = _version(current_heads[token.input_key])
        if type(current) is not type(token.version) or current != token.version:
            stale.append(
                StaleInput(
                    token.family, token.key, StaleReason.VERSION_CHANGED, token.version, current
                )
            )
    if stale:
        return FenceVerdict(FenceStatus.STALE, tuple(stale))
    return FenceVerdict(FenceStatus.CURRENT)
