"""Deterministic identity for qualified local-model results and attempts.

The caller authenticates the current source scope, model observation, and
qualification receipt. The key is an equality token, not a reuse decision.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    Mode,
    Model,
    ModelState,
    ObservedModel,
    ProfileKey,
    Qualification,
    QualifiedModel,
    Role,
    RouteRequest,
    SourceScope,
)

KEY_VERSION: Final = "lmo-execution-v1"
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_REVISION: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}")
_ATTEMPT_ID: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{7,127}")


class IdentityRejection(StrEnum):
    AUTHORIZATION_MISMATCH = "authorization_mismatch"
    INVALID_PROVENANCE = "invalid_provenance"
    QUALIFICATION_MISMATCH = "qualification_mismatch"
    MODEL_IDENTITY_MISMATCH = "model_identity_mismatch"


class ExecutionIdentityError(ValueError):
    """A safe, closed reason for refusing to derive an identity."""

    def __init__(self, reason: IdentityRejection) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionIdentity:
    """Exact, caller-verified metadata for a single qualified role.

    The request's evidence digest must bind source/object identities, current
    source versions, exact locators, and content digests. The normalized
    payload digest binds the exact ordered model input, independently of how
    the caller canonicalizes its authorized evidence set. A profile revision
    must change when output or context parameters change.
    """

    principal_id: str
    authorization_sha256: str
    request: RouteRequest
    mode: Mode
    role: Role
    qualified: QualifiedModel
    observed: ObservedModel
    normalization_revision: str
    chunking_revision: str
    router_revision: str
    prompt_sha256: str
    schema_sha256: str
    payload_sha256: str

    def matches_principal(self, principal_id: str) -> bool:
        """Check this intent against the authenticated owner's partition."""
        return self.principal_id == principal_id

    def partition_key(self) -> str:
        """Return a validated key component, which alone grants no source rights."""
        if not _is_principal(self.principal_id):
            raise ExecutionIdentityError(IdentityRejection.INVALID_PROVENANCE)
        return self.principal_id


@dataclass(frozen=True, slots=True)
class ExecutionKeys:
    result_key: str
    attempt_key: str
    version: str = KEY_VERSION


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _is_principal(value: str) -> bool:
    try:
        validate_identifier(value, IdKind.PRINCIPAL)
    except InvalidIdentifierError:
        return False
    return True


def _validate_input(
    identity: ExecutionIdentity, *, current_authorization_sha256: str | None, attempt_id: str
) -> str:
    if type(identity) is not ExecutionIdentity:
        raise ExecutionIdentityError(IdentityRejection.INVALID_PROVENANCE)
    request = identity.request
    if type(request) is not RouteRequest or request.authority is not Authority.PERMITTED:
        raise ExecutionIdentityError(IdentityRejection.AUTHORIZATION_MISMATCH)
    if (
        not _matches(current_authorization_sha256, _SHA256)
        or not _matches(identity.authorization_sha256, _SHA256)
        or identity.authorization_sha256 != current_authorization_sha256
    ):
        raise ExecutionIdentityError(IdentityRejection.AUTHORIZATION_MISMATCH)
    principal_id = identity.partition_key()

    if (
        type(identity.role) is not Role
        or type(identity.mode) is not Mode
        or identity.mode is Mode.LEGACY
        or type(request.profile) is not ProfileKey
        or type(request.source) is not SourceScope
        or not _matches(attempt_id, _ATTEMPT_ID)
        or not all(
            _matches(digest, _SHA256)
            for digest in (
                request.evidence_digest,
                identity.prompt_sha256,
                identity.schema_sha256,
                identity.payload_sha256,
            )
        )
        or not all(
            _matches(revision, _REVISION)
            for revision in (
                identity.normalization_revision,
                identity.chunking_revision,
                identity.router_revision,
            )
        )
    ):
        raise ExecutionIdentityError(IdentityRejection.INVALID_PROVENANCE)
    return principal_id


def _validate_model(identity: ExecutionIdentity) -> None:
    qualified = identity.qualified
    if type(qualified) is not QualifiedModel or type(qualified.qualification) is not Qualification:
        raise ExecutionIdentityError(IdentityRejection.QUALIFICATION_MISMATCH)
    receipt = qualified.qualification
    if (
        type(receipt.profile) is not ProfileKey
        or type(receipt.source) is not SourceScope
        or receipt.profile != identity.request.profile
        or receipt.source != identity.request.source
        or receipt.role is not identity.role
    ):
        raise ExecutionIdentityError(IdentityRejection.QUALIFICATION_MISMATCH)

    model, actual = qualified.model, identity.observed
    eligible_states = (
        (ModelState.ENABLED, ModelState.SHADOW)
        if identity.mode is Mode.SHADOW
        else (ModelState.ENABLED,)
    )
    if (
        type(model) is not Model
        or type(actual) is not ObservedModel
        or actual.local is not True
        or not _matches(actual.digest, _SHA256)
        or not _matches(actual.runtime, _REVISION)
        or not _matches(receipt.runtime, _REVISION)
        or actual.digest != model.digest
        or actual.digest != receipt.model_digest
        or actual.runtime != receipt.runtime
        or actual.runtime not in model.runtimes
        or model.state not in eligible_states
    ):
        raise ExecutionIdentityError(IdentityRejection.MODEL_IDENTITY_MISMATCH)


def _digest(record: dict[str, str]) -> str:
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def derive_execution_keys(
    identity: ExecutionIdentity, *, current_authorization_sha256: str | None, attempt_id: str
) -> ExecutionKeys:
    """Fail closed on incomplete provenance. Use one stable opaque ID per attempt.

    Different retries of the same qualified role share a result key but use
    separate attempt IDs. Independent review uses its own role/model and its
    own attempt ID. The caller verifies paired model-family independence before
    requesting review. Recompute with current rights before comparing result keys.
    """
    principal_id = _validate_input(
        identity, current_authorization_sha256=current_authorization_sha256, attempt_id=attempt_id
    )
    _validate_model(identity)
    profile, source = identity.request.profile, identity.request.source
    model, receipt = identity.qualified.model, identity.qualified.qualification
    result_key = _digest(
        {
            "version": KEY_VERSION,
            "kind": "result",
            "principal": principal_id,
            "authorization": identity.authorization_sha256,
            "task": profile.task.value,
            "profile": profile.revision,
            "policy": profile.policy_revision,
            "source_kind": source.kind.value,
            "source_classification": source.classification.value,
            "evidence": identity.request.evidence_digest,
            "normalized_payload": identity.payload_sha256,
            "normalization": identity.normalization_revision,
            "chunking": identity.chunking_revision,
            "router": identity.router_revision,
            "prompt": identity.prompt_sha256,
            "schema": identity.schema_sha256,
            "model_digest": model.digest,
            "family": model.family,
            "quantization": model.quantization,
            "runtime": receipt.runtime,
            "qualification": receipt.evidence_digest,
            "mode": identity.mode.value,
            "role": identity.role.value,
        }
    )
    attempt_key = _digest(
        {"version": KEY_VERSION, "kind": "attempt", "result": result_key, "attempt": attempt_id}
    )
    return ExecutionKeys(result_key, attempt_key)
