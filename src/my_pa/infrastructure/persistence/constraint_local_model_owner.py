"""Exact owner grants and append-only advisory role seals for constraint review."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC
from typing import Final

from sqlalchemy import (
    Column,
    Connection,
    DateTime,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, insert

from my_pa.domain.common.classification import Classification, classification_max
from my_pa.domain.modeling.local_model_evidence import EvidenceUnitIdentity, _is_unit_identity
from my_pa.domain.modeling.local_model_reconciliation import AttemptRole
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    DomainResultReference,
    ExecutionReceiptError,
    ReceiptRejection,
)
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    partition_criterion,
    principal_bound_values,
)

_LOCAL_PURPOSE: Final = "constraint_material_local_review"
_SHA256: Final = re.compile(r"[a-f0-9]{64}")
_REVISION: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}")
_RESULT_PREFIX: Final = "constraint-review:"
_MAX_SEAL_BYTES: Final = 131_072

_OWNER_SCHEMA: Final = MetaData(schema="knowledge")
# These declarations are dormant pending the separately sequenced migration.
# No application operation issues, edits, or revokes a grant row.
_GRANTS: Final = Table(
    "constraint_review_local_grants",
    _OWNER_SCHEMA,
    Column("principal_id", String(128), primary_key=True),
    Column("project_id", String(128), primary_key=True),
    Column("message_id", String(128), primary_key=True),
    Column("constraint_id", String(128), primary_key=True),
    Column("scan_digest", String(64), primary_key=True),
    Column("purpose", String(64), nullable=False),
    Column("grant_revision", String(128), nullable=False),
    Column("message_unit", JSONB, nullable=False),
    Column("constraint_unit", JSONB, nullable=False),
    Column("message_classification", String(32), nullable=False),
    Column("constraint_classification", String(32), nullable=False),
    Column("message_entitlement_sha256", String(64), nullable=False),
    Column("message_entitlement_expires_at", DateTime(timezone=True), nullable=False),
    Column("message_entitlement_revoked_at", DateTime(timezone=True)),
    Column("constraint_entitlement_sha256", String(64), nullable=False),
    Column("constraint_entitlement_expires_at", DateTime(timezone=True), nullable=False),
    Column("constraint_entitlement_revoked_at", DateTime(timezone=True)),
    Column("valid_from", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
)
_SEALS: Final = Table(
    "constraint_review_advisory_seals",
    _OWNER_SCHEMA,
    Column("principal_id", String(128), primary_key=True),
    Column("result_key", String(64), primary_key=True),
    Column("attempt_key", String(64), nullable=False),
    Column("role", String(16), nullable=False),
    Column("authorization_sha256", String(64), nullable=False),
    Column("seal_sha256", String(64), nullable=False),
    Column("seal", LargeBinary, nullable=False),
    UniqueConstraint("principal_id", "attempt_key", name="constraint_review_seals_attempt_unique"),
)


@dataclass(frozen=True, slots=True, repr=False)
class ConstraintReviewPair:
    """Exact project/source coordinates, scoped by the store's owner context."""

    project_id: str
    message_id: str
    constraint_id: str
    scan_digest: str


@dataclass(frozen=True, slots=True, repr=False)
class StoredConstraintReviewGrant:
    message: EvidenceUnitIdentity
    constraint: EvidenceUnitIdentity
    authorization_sha256: str
    classification: Classification


@dataclass(frozen=True, slots=True, repr=False)
class StoredConstraintReviewSeal:
    """Opaque, prevalidated advisory bytes with independently indexed provenance."""

    result_key: str
    attempt_key: str
    role: AttemptRole
    authorization_sha256: str
    payload: bytes


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def _evidence(value: object) -> EvidenceUnitIdentity | None:
    if type(value) is not dict:
        return None
    try:
        unit = EvidenceUnitIdentity(**value)
    except TypeError:
        return None
    return unit if _is_unit_identity(unit) else None


def _digest_token(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


class SqlConstraintReviewOwnerStore:
    """Use one trusted Principal context and the supplied owner transaction."""

    def __init__(self, context: PrincipalContext) -> None:
        owner_key = context.capture_principal_id
        if owner_key is None or context != capture_context(owner_key):
            raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
        self._context = context
        self._owner_key = owner_key

    def read_current_grant(
        self, connection: Connection, pair: ConstraintReviewPair
    ) -> StoredConstraintReviewGrant | None:
        if not connection.in_transaction() or type(pair) is not ConstraintReviewPair:
            return None
        columns = _GRANTS.c
        row = (
            connection.execute(
                select(_GRANTS)
                .where(
                    partition_criterion(_GRANTS, self._context),
                    columns.project_id == pair.project_id,
                    columns.message_id == pair.message_id,
                    columns.constraint_id == pair.constraint_id,
                    columns.scan_digest == pair.scan_digest,
                    columns.purpose == _LOCAL_PURPOSE,
                    columns.revoked_at.is_(None),
                    columns.valid_from <= func.statement_timestamp(),
                    columns.expires_at > func.statement_timestamp(),
                    columns.message_entitlement_revoked_at.is_(None),
                    columns.message_entitlement_expires_at > func.statement_timestamp(),
                    columns.constraint_entitlement_revoked_at.is_(None),
                    columns.constraint_entitlement_expires_at > func.statement_timestamp(),
                )
                .with_for_update(read=True, nowait=True)
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        message = _evidence(row["message_unit"])
        constraint = _evidence(row["constraint_unit"])
        revision = row["grant_revision"]
        if (
            message is None
            or message.source_id != pair.message_id
            or message.content_sha256 != pair.scan_digest
            or constraint is None
            or constraint.source_id != pair.constraint_id
            or type(revision) is not str
            or not _REVISION.fullmatch(revision)
            or not _digest_token(row["message_entitlement_sha256"])
            or not _digest_token(row["constraint_entitlement_sha256"])
        ):
            return None
        try:
            classification = classification_max(
                Classification(row["message_classification"]),
                Classification(row["constraint_classification"]),
            )
        except ValueError:
            return None
        # Every grant or source-policy revision changes the execution identity.
        # This digest is a binding to owner-administered metadata, not a grant.
        binding = {
            "seed": {"principal_id": self._owner_key, **asdict(pair)},
            "message": asdict(message),
            "constraint": asdict(constraint),
        }
        authorization = hashlib.sha256(
            _canonical(
                (
                    _LOCAL_PURPOSE,
                    binding,
                    revision,
                    row["message_classification"],
                    row["constraint_classification"],
                    row["message_entitlement_sha256"],
                    row["constraint_entitlement_sha256"],
                    row["valid_from"].astimezone(UTC).isoformat(),
                    row["expires_at"].astimezone(UTC).isoformat(),
                    row["message_entitlement_expires_at"].astimezone(UTC).isoformat(),
                    row["constraint_entitlement_expires_at"].astimezone(UTC).isoformat(),
                )
            )
        ).hexdigest()
        return StoredConstraintReviewGrant(message, constraint, authorization, classification)

    def read_seal(
        self, connection: Connection, pair: ConstraintReviewPair, ref: DomainResultReference
    ) -> tuple[StoredConstraintReviewGrant, StoredConstraintReviewSeal] | None:
        grant = self.read_current_grant(connection, pair)
        key = ref.result_id.removeprefix(_RESULT_PREFIX)
        if grant is None or ref.result_id != _RESULT_PREFIX + key or not _digest_token(key):
            return None
        columns = _SEALS.c
        row = connection.execute(
            select(columns.attempt_key, columns.role, columns.seal).where(
                partition_criterion(_SEALS, self._context),
                columns.result_key == key,
                columns.authorization_sha256 == grant.authorization_sha256,
                columns.seal_sha256 == ref.content_sha256,
            )
        ).one_or_none()
        if row is None or not _digest_token(row.attempt_key):
            return None
        payload = row.seal
        if (
            type(payload) is not bytes
            or not 0 < len(payload) <= _MAX_SEAL_BYTES
            or hashlib.sha256(payload).hexdigest() != ref.content_sha256
        ):
            return None
        try:
            role = AttemptRole(row.role)
        except ValueError:
            return None
        return grant, StoredConstraintReviewSeal(
            key, row.attempt_key, role, grant.authorization_sha256, payload
        )

    def append_seal(
        self, connection: Connection, pair: ConstraintReviewPair, seal: StoredConstraintReviewSeal
    ) -> DomainResultReference:
        grant = self.read_current_grant(connection, pair)
        if grant is None or seal.authorization_sha256 != grant.authorization_sha256:
            raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
        if (
            not _digest_token(seal.result_key)
            or not _digest_token(seal.attempt_key)
            or type(seal.role) is not AttemptRole
            or type(seal.payload) is not bytes
            or not 0 < len(seal.payload) <= _MAX_SEAL_BYTES
        ):
            raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_INVALID)
        digest = hashlib.sha256(seal.payload).hexdigest()
        ref = DomainResultReference(_RESULT_PREFIX + seal.result_key, digest)
        written = connection.execute(
            insert(_SEALS)
            .values(
                **principal_bound_values(
                    {
                        "result_key": seal.result_key,
                        "attempt_key": seal.attempt_key,
                        "role": seal.role.value,
                        "authorization_sha256": grant.authorization_sha256,
                        "seal_sha256": digest,
                        "seal": seal.payload,
                    },
                    _SEALS,
                    self._context,
                )
            )
            .on_conflict_do_nothing()
            .returning(_SEALS.c.result_key)
        ).scalar_one_or_none()
        if written is None and self.read_seal(connection, pair, ref) != (grant, seal):
            raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_INVALID)
        return ref
