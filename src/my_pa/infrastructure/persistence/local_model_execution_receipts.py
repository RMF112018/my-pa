"""Exact-role LMO completion receipts over an owner-domain transaction.

A receipt contains only an opaque domain reference and hashes. It does not
authorize source access, attest runtime identity, or expose a domain result.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from sqlalchemy import (
    Column,
    Connection,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    func,
    insert,
    select,
)

from my_pa.domain.modeling.local_model_admission import Reason
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    ExecutionKeys,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import ProfileKey, Role
from my_pa.infrastructure.persistence.local_model_admission import (
    AdmissionLease,
    BrokerStatus,
    SqlLocalModelAdmissionBroker,
)

_REF: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA256: Final = re.compile(r"[a-f0-9]{64}")

# Deliberately unregistered. Production schema changes require separate approval.
_RECEIPTS: Final = Table(
    "local_model_execution_receipts",
    MetaData(),
    Column("principal_id", String(128), primary_key=True),
    Column("result_key", String(64), primary_key=True),
    Column("attempt_key", String(64), nullable=False),
    Column("domain_result_id", String(128), nullable=False),
    Column("domain_result_sha256", String(64), nullable=False),
    UniqueConstraint("principal_id", "attempt_key", name="local_model_execution_attempt_unique"),
)


class ReceiptRejection(StrEnum):
    SCOPE_CHANGED = "scope_changed"
    DOMAIN_REFERENCE_INVALID = "domain_reference_invalid"
    DOMAIN_REFERENCE_STALE = "domain_reference_stale"
    OUTSIDE_TRANSACTION = "outside_transaction"


class ExecutionReceiptError(ValueError):
    def __init__(self, reason: ReceiptRejection) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True, repr=False)
class CurrentExecutionScope:
    """Current source-owner binding checked by trusted composition."""

    principal_id: str
    authorization_sha256: str
    evidence_sha256: str
    profile: ProfileKey
    role: Role


@dataclass(frozen=True, slots=True, repr=False)
class DomainResultReference:
    """Opaque reference returned by the owner-domain ledger writer."""

    result_id: str
    content_sha256: str

    def __post_init__(self) -> None:
        if (
            type(self.result_id) is not str
            or not _REF.fullmatch(self.result_id)
            or type(self.content_sha256) is not str
            or not _SHA256.fullmatch(self.content_sha256)
        ):
            raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_INVALID)


class _ContendedResultError(Exception):
    pass


def _verify_current(identity: ExecutionIdentity, current: CurrentExecutionScope | None) -> str:
    if type(current) is not CurrentExecutionScope or (
        current.principal_id != identity.principal_id
        or current.authorization_sha256 != identity.authorization_sha256
        or current.evidence_sha256 != identity.request.evidence_digest
        or current.profile != identity.request.profile
        or current.role is not identity.role
    ):
        raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
    return current.authorization_sha256


def _result_lock(principal_id: str, result_key: str) -> int:
    raw = hashlib.blake2b(
        f"my-pa:lmo-result:{principal_id}:{result_key}".encode("ascii"), digest_size=8
    ).digest()
    return int.from_bytes(raw, byteorder="big", signed=True)


def _read_receipt(
    connection: Connection, principal_id: str, result_key: str
) -> DomainResultReference | None:
    columns = _RECEIPTS.c
    row = connection.execute(
        select(columns.domain_result_id, columns.domain_result_sha256).where(
            columns.principal_id == principal_id, columns.result_key == result_key
        )
    ).one_or_none()
    return None if row is None else DomainResultReference(row[0], row[1])


def find_completed_local_model_result(
    connection: Connection,
    identity: ExecutionIdentity,
    *,
    attempt_id: str,
    read_current_scope: Callable[[Connection], CurrentExecutionScope | None],
    verify_domain_result: Callable[[Connection, DomainResultReference], bool],
) -> DomainResultReference | None:
    """Find an exact role result inside the consumer's current rights transaction.

    Resolve authorization and source evidence using the supplied transaction.
    The owner-domain verifier must recheck current visibility, sealing and
    the referenced result's exact digest in this transaction. A missing,
    changed or invisible result is not reusable.
    """
    if not connection.in_transaction():
        raise ExecutionReceiptError(ReceiptRejection.OUTSIDE_TRANSACTION)
    current = _verify_current(identity, read_current_scope(connection))
    keys = derive_execution_keys(
        identity, current_authorization_sha256=current, attempt_id=attempt_id
    )
    stored = _read_receipt(connection, identity.principal_id, keys.result_key)
    if stored is not None and verify_domain_result(connection, stored) is True:
        _verify_current(identity, read_current_scope(connection))
        return stored
    return None


def settle_local_model_result(
    broker: SqlLocalModelAdmissionBroker,
    lease: AdmissionLease,
    identity: ExecutionIdentity,
    *,
    read_current_scope: Callable[[Connection], CurrentExecutionScope | None],
    write_domain_result: Callable[[Connection], DomainResultReference],
    verify_domain_result: Callable[[Connection, DomainResultReference], bool],
) -> Reason | BrokerStatus:
    """Complete a confirmed exchange without owning or duplicating its domain result.

    Enqueue and reserve with the exact derived attempt key as the broker intent.
    Scope is re-checked on the publication connection before and after the
    domain write. The callbacks must use that same transaction, retaining any
    required authorization and source-version locks until commit. They must
    not commit it, call inference or perform other external effects.
    """
    keys = derive_execution_keys(
        identity,
        current_authorization_sha256=identity.authorization_sha256,
        attempt_id=lease.request_id,
    )

    def publish(connection: Connection) -> None:
        _verify_current(identity, read_current_scope(connection))
        _publish_receipt(
            connection,
            identity,
            keys,
            read_current_scope,
            write_domain_result,
            verify_domain_result,
        )

    try:
        return broker.settle_completed(lease, intent_sha256=keys.attempt_key, publish=publish)
    except _ContendedResultError:
        return BrokerStatus.BUSY


def _publish_receipt(
    connection: Connection,
    identity: ExecutionIdentity,
    keys: ExecutionKeys,
    read_current_scope: Callable[[Connection], CurrentExecutionScope | None],
    write_domain_result: Callable[[Connection], DomainResultReference],
    verify_domain_result: Callable[[Connection, DomainResultReference], bool],
) -> None:
    # Lock order is host -> result, with one nonblocking result lock. This
    # prevents two host reservations invoking the same result writer.
    locked = connection.scalar(
        select(func.pg_try_advisory_xact_lock(_result_lock(identity.principal_id, keys.result_key)))
    )
    if not locked:
        raise _ContendedResultError
    prior = _read_receipt(connection, identity.principal_id, keys.result_key)
    if prior is not None:
        if verify_domain_result(connection, prior) is not True:
            raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_STALE)
        _verify_current(identity, read_current_scope(connection))
        return
    result = write_domain_result(connection)
    if type(result) is not DomainResultReference:
        raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_INVALID)
    if verify_domain_result(connection, result) is not True:
        raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_STALE)
    _verify_current(identity, read_current_scope(connection))
    connection.execute(
        insert(_RECEIPTS).values(
            principal_id=identity.principal_id,
            result_key=keys.result_key,
            attempt_key=keys.attempt_key,
            domain_result_id=result.result_id,
            domain_result_sha256=result.content_sha256,
        )
    )
