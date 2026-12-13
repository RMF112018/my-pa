"""The non-success answers every SCI ledger decision shares.

* `Replayed`: the same key with the same request digest; the recorded receipt
  is the answer and nothing is written.
* `Conflict`: a stale read or a lost race; a safe re-read can succeed.
* `Refused`: no re-read can make the write legal.
"""

from __future__ import annotations

from dataclasses import dataclass

from my_pa.domain.sci_situations.idempotency import IdempotencyReceipt
from my_pa.domain.sci_situations.vocabulary import ConflictReason, RefusalReason

__all__ = ["Conflict", "Refused", "Replayed"]


@dataclass(frozen=True, slots=True)
class Replayed:
    receipt: IdempotencyReceipt


@dataclass(frozen=True, slots=True)
class Conflict:
    reason: ConflictReason


@dataclass(frozen=True, slots=True)
class Refused:
    reason: RefusalReason
