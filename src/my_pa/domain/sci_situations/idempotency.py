"""Same-key replay and conflict for SCI writes (ADR-025 decision 5).

After ADR-015 decision 11 and `meeting_write_requests`: an idempotency key is
scoped to `(principal_id, capability, key)` and recorded with the request
digest. Re-sending the same key with the same digest replays the recorded
receipt and writes nothing; the same key with a different digest is a conflict.
The same key under another Principal or capability is a different scope.

The request digest reuses the ADR-015 encoder (`domain.lineage.canonical.
request_digest`): the capability and Principal are inside the hashed document,
and free text is hashed as received (no NFC). The capability names here are
logical scope names only; the served capability names are allocated in
SCI-WP09/WP10 through the vocabulary and `tests/pins.json`.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.lineage.canonical import request_digest
from my_pa.domain.sci_situations.vocabulary import (
    MAX_IDEMPOTENCY_KEY_CHARACTERS,
    InvalidSciValueError,
    opaque_token,
)

__all__ = [
    "DISPOSITION_SCOPE",
    "REVISION_SCOPE",
    "IdempotencyCheck",
    "IdempotencyReceipt",
    "IdempotencyStatus",
    "check_idempotency",
    "idempotency_key",
    "sci_request_digest",
]

#: Logical idempotency scope of a revision append (not a served capability name).
REVISION_SCOPE: Final = "sci.situations.revisions.append"
#: Logical idempotency scope of a disposition (not a served capability name).
DISPOSITION_SCOPE: Final = "sci.situations.dispositions.record"
_SCOPES: Final = frozenset({REVISION_SCOPE, DISPOSITION_SCOPE})


def idempotency_key(value: object) -> str:
    """A client idempotency key: printable ASCII, 1..128 characters."""
    return opaque_token(value, "idempotency_key", limit=MAX_IDEMPOTENCY_KEY_CHARACTERS)


def sci_request_digest(capability: str, principal_id: str, document: Mapping[str, object]) -> str:
    """The request digest of one SCI write, through the ADR-015 encoder."""
    if capability not in _SCOPES:
        raise InvalidSciValueError("unknown SCI idempotency scope")
    return request_digest(capability, principal_id, document)


class IdempotencyStatus(StrEnum):
    FRESH = "fresh"
    REPLAY = "replay"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class IdempotencyReceipt:
    """One recorded write: its scope, key, request digest and what it produced."""

    principal_id: str
    capability: str
    key: str
    request_digest: str
    result_ref: str

    def __post_init__(self) -> None:
        opaque_token(self.principal_id, "principal_id")
        if self.capability not in _SCOPES:
            raise InvalidSciValueError("unknown SCI idempotency scope")
        idempotency_key(self.key)
        opaque_token(self.request_digest, "request_digest")
        opaque_token(self.result_ref, "result_ref")


@dataclass(frozen=True, slots=True)
class IdempotencyCheck:
    status: IdempotencyStatus
    receipt: IdempotencyReceipt | None = None


def check_idempotency(
    receipts: Iterable[IdempotencyReceipt],
    *,
    principal_id: str,
    capability: str,
    key: str,
    digest: str,
) -> IdempotencyCheck:
    """Replay, conflict or fresh for one `(principal_id, capability, key)`."""
    idempotency_key(key)
    for receipt in receipts:
        if (receipt.principal_id, receipt.capability, receipt.key) != (
            principal_id,
            capability,
            key,
        ):
            continue
        if receipt.request_digest == digest:
            return IdempotencyCheck(IdempotencyStatus.REPLAY, receipt)
        return IdempotencyCheck(IdempotencyStatus.CONFLICT, receipt)
    return IdempotencyCheck(IdempotencyStatus.FRESH)
