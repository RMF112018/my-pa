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
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import ProfileKey, Role
from my_pa.infrastructure.persistence.local_model_admission import (
    AdmissionLease,
    BrokerStatus,
    SqlLocalModelAdmissionBroker,
)
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    partition_criterion,
    principal_bound_values,
)

_REF: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA256: Final = re.compile(r"[a-f0-9]{64}")

# Schema managed by Alembic revision bc08c11179a0.
_RECEIPTS: Final = Table(
    "local_model_execution_receipts",
    MetaData(),
    Column("principal_id", String(128), primary_key=True),
    Column("result_key", String(64), primary_key=True),
    Column("attempt_key", String(64), nullable=False),
    Column("domain_result_id", String(128), nullable=False),
    Column("domain_result_sha256", String(64), nullable=False),
    UniqueConstraint("principal_id", "attempt_key", name="local_model_execution_attempt_unique"),
    schema="knowledge",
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
    """Current owner context and source binding supplied by trusted composition."""

    owner: PrincipalContext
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


def _verify_current(
    identity: ExecutionIdentity, current: CurrentExecutionScope | None
) -> tuple[CurrentExecutionScope, str]:
    if type(current) is not CurrentExecutionScope:
        raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
    owner_key = _verified_owner_key(identity, current.owner)
    if (
        current.authorization_sha256 != identity.authorization_sha256
        or current.evidence_sha256 != identity.request.evidence_digest
        or current.profile != identity.request.profile
        or current.role is not identity.role
    ):
        raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
    return current, owner_key


def _verified_owner_key(identity: ExecutionIdentity, context: PrincipalContext) -> str:
    owner_key = context.capture_principal_id
    if (
        owner_key is None
        or not identity.matches_principal(owner_key)
        or context != capture_context(owner_key)
    ):
        raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
    return owner_key


def _result_lock(owner_key: str, result_key: str) -> int:
    raw = hashlib.blake2b(
        f"my-pa:lmo-result:{owner_key}:{result_key}".encode("ascii"), digest_size=8
    ).digest()
    return int.from_bytes(raw, byteorder="big", signed=True)


def _read_receipt(
    connection: Connection, owner: PrincipalContext, result_key: str
) -> DomainResultReference | None:
    columns = _RECEIPTS.c
    row = connection.execute(
        select(columns.domain_result_id, columns.domain_result_sha256).where(
            partition_criterion(_RECEIPTS, owner), columns.result_key == result_key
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
    current, _ = _verify_current(identity, read_current_scope(connection))
    keys = derive_execution_keys(
        identity, current_authorization_sha256=current.authorization_sha256, attempt_id=attempt_id
    )
    stored = _read_receipt(connection, current.owner, keys.result_key)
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
        _publish_receipt(
            connection,
            identity,
            lease.request_id,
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
    attempt_id: str,
    read_current_scope: Callable[[Connection], CurrentExecutionScope | None],
    write_domain_result: Callable[[Connection], DomainResultReference],
    verify_domain_result: Callable[[Connection, DomainResultReference], bool],
) -> None:
    current, owner_key = _verify_current(identity, read_current_scope(connection))
    keys = derive_execution_keys(
        identity, current_authorization_sha256=current.authorization_sha256, attempt_id=attempt_id
    )
    # Lock order is host -> result, with one nonblocking result lock. This
    # prevents two host reservations invoking the same result writer.
    locked = connection.scalar(
        select(func.pg_try_advisory_xact_lock(_result_lock(owner_key, keys.result_key)))
    )
    if not locked:
        raise _ContendedResultError
    prior = _read_receipt(connection, current.owner, keys.result_key)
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
    current, _ = _verify_current(identity, read_current_scope(connection))
    connection.execute(
        insert(_RECEIPTS).values(
            **principal_bound_values(
                {
                    "result_key": keys.result_key,
                    "attempt_key": keys.attempt_key,
                    "domain_result_id": result.result_id,
                    "domain_result_sha256": result.content_sha256,
                },
                _RECEIPTS,
                current.owner,
            )
        )
    )
