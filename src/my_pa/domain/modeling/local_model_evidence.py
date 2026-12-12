"""Check citations against a bounded, caller-authorized snapshot of exact text units.

The consumer obtains current rights and source versions before supplying these
values. This module performs no authorization, extraction, or claim assessment.
Proofs attest only to identity and literal span equality in those supplied units.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

VALIDATOR_VERSION: Final = "local-model-text-evidence-v1"
_REFERENCE_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_MAX_ID_CHARS: Final = 512
_MAX_UNITS: Final = 100
_MAX_CITATIONS: Final = 100
_MAX_UNIT_BYTES: Final = 64 * 1024
_MAX_SNAPSHOT_BYTES: Final = 1024 * 1024
_MAX_QUOTE_BYTES: Final = 2048


class EvidenceRejection(StrEnum):
    AUTHORIZATION_MISMATCH = "authorization_mismatch"
    MALFORMED = "malformed"
    BOUNDS = "bounds"
    DUPLICATE_REFERENCE = "duplicate_reference"
    UNKNOWN_REFERENCE = "unknown_reference"
    UNIT_MISMATCH = "unit_mismatch"
    CONTENT_MISMATCH = "content_mismatch"
    INVALID_UTF8 = "invalid_utf8"
    INVALID_SPAN = "invalid_span"
    QUOTE_MISMATCH = "quote_mismatch"


class EvidenceValidationError(ValueError):
    """Carries a closed reason and never includes a source or model value."""

    def __init__(self, reason: EvidenceRejection) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True, repr=False)
class EvidenceUnitIdentity:
    """Consumer-defined exact source, version, unit and canonical locator."""

    source_id: str
    version_id: str
    unit_id: str
    locator: str
    content_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class AuthorizedEvidenceUnit:
    reference_id: str
    identity: EvidenceUnitIdentity
    authorization_sha256: str
    utf8: bytes


@dataclass(frozen=True, slots=True, repr=False)
class EvidenceCitation:
    """Untrusted citation with zero-based, half-open Unicode code-point offsets."""

    reference_id: str
    identity: EvidenceUnitIdentity
    start: int
    end: int
    quote: str


@dataclass(frozen=True, slots=True, repr=False)
class EvidenceCitationProof:
    """Advisory metadata. The proof carries neither source text nor quoted text."""

    reference_id: str
    identity: EvidenceUnitIdentity
    start: int
    end: int
    authorization_sha256: str
    validator_version: str = VALIDATOR_VERSION


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _is_identity_text(value: object) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= _MAX_ID_CHARS
        and value.isprintable()
        and value == value.strip()
    )


def _is_unit_identity(value: object) -> bool:
    return (
        type(value) is EvidenceUnitIdentity
        and all(
            _is_identity_text(part)
            for part in (value.source_id, value.version_id, value.unit_id, value.locator)
        )
        and _matches(value.content_sha256, _SHA256)
    )


def _typed_tuple(value: object, item_type: type[object], max_items: int) -> bool:
    return (
        type(value) is tuple
        and 0 < len(value) <= max_items
        and all(type(item) is item_type for item in value)
    )


def _is_unit_bytes(value: object) -> bool:
    return type(value) is bytes and 0 < len(value) <= _MAX_UNIT_BYTES


def _span_is_valid(start: object, end: object, text: str) -> bool:
    return type(start) is int and type(end) is int and 0 <= start < end <= len(text)


def _decode_unit(utf8: bytes) -> str | None:
    try:
        return utf8.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _verify_quote(quote: object, expected: str) -> None:
    if type(quote) is not str:
        raise EvidenceValidationError(EvidenceRejection.MALFORMED)
    if not quote or len(quote) > _MAX_QUOTE_BYTES:
        raise EvidenceValidationError(EvidenceRejection.BOUNDS)
    byte_count: int | None
    try:
        byte_count = len(quote.encode("utf-8"))
    except UnicodeEncodeError:
        byte_count = None
    if byte_count is None:
        raise EvidenceValidationError(EvidenceRejection.INVALID_UTF8)
    if byte_count > _MAX_QUOTE_BYTES:
        raise EvidenceValidationError(EvidenceRejection.BOUNDS)
    if quote != expected:
        raise EvidenceValidationError(EvidenceRejection.QUOTE_MISMATCH)


def validate_local_model_evidence(
    units: tuple[AuthorizedEvidenceUnit, ...],
    citations: tuple[EvidenceCitation, ...],
    *,
    current_authorization_sha256: str | None,
) -> tuple[EvidenceCitationProof, ...]:
    """Validate the complete citation set or raise a safe, typed rejection.

    The digest is a trusted consumer-supplied binding of current principal,
    source rights and scope. Pass None when no current binding is available.
    Unit identities and the digest of each unit's immutable UTF-8 bytes come
    from that same currently authorized source snapshot, never from model output.
    Each source unit has exactly one reference. Reusing that reference for a
    distinct span is valid; repeating the same span is rejected.
    """
    if current_authorization_sha256 is None or not _matches(current_authorization_sha256, _SHA256):
        raise EvidenceValidationError(EvidenceRejection.AUTHORIZATION_MISMATCH)
    if not _typed_tuple(units, AuthorizedEvidenceUnit, _MAX_UNITS) or not _typed_tuple(
        citations, EvidenceCitation, _MAX_CITATIONS
    ):
        raise EvidenceValidationError(EvidenceRejection.BOUNDS)

    authorized: dict[str, tuple[EvidenceUnitIdentity, str]] = {}
    identities: set[EvidenceUnitIdentity] = set()
    total_bytes = 0
    for unit in units:
        if (
            not _matches(unit.authorization_sha256, _SHA256)
            or unit.authorization_sha256 != current_authorization_sha256
        ):
            raise EvidenceValidationError(EvidenceRejection.AUTHORIZATION_MISMATCH)
        if not _matches(unit.reference_id, _REFERENCE_ID) or not _is_unit_identity(unit.identity):
            raise EvidenceValidationError(EvidenceRejection.MALFORMED)
        if unit.reference_id in authorized or unit.identity in identities:
            raise EvidenceValidationError(EvidenceRejection.DUPLICATE_REFERENCE)
        if not _is_unit_bytes(unit.utf8):
            raise EvidenceValidationError(EvidenceRejection.BOUNDS)
        total_bytes += len(unit.utf8)
        if total_bytes > _MAX_SNAPSHOT_BYTES:
            raise EvidenceValidationError(EvidenceRejection.BOUNDS)
        if hashlib.sha256(unit.utf8).hexdigest() != unit.identity.content_sha256:
            raise EvidenceValidationError(EvidenceRejection.CONTENT_MISMATCH)
        source_text = _decode_unit(unit.utf8)
        if source_text is None:
            raise EvidenceValidationError(EvidenceRejection.INVALID_UTF8)
        authorized[unit.reference_id] = (unit.identity, source_text)
        identities.add(unit.identity)

    seen: set[tuple[str, int, int]] = set()
    validated: list[EvidenceCitationProof] = []
    for citation in citations:
        if not _matches(citation.reference_id, _REFERENCE_ID) or not _is_unit_identity(
            citation.identity
        ):
            raise EvidenceValidationError(EvidenceRejection.MALFORMED)
        source = authorized.get(citation.reference_id)
        if source is None:
            raise EvidenceValidationError(EvidenceRejection.UNKNOWN_REFERENCE)
        identity, source_text = source
        if citation.identity != identity:
            raise EvidenceValidationError(EvidenceRejection.UNIT_MISMATCH)
        if not _span_is_valid(citation.start, citation.end, source_text):
            raise EvidenceValidationError(EvidenceRejection.INVALID_SPAN)
        span = (citation.reference_id, citation.start, citation.end)
        if span in seen:
            raise EvidenceValidationError(EvidenceRejection.DUPLICATE_REFERENCE)
        _verify_quote(citation.quote, source_text[citation.start : citation.end])
        seen.add(span)
        validated.append(
            EvidenceCitationProof(
                citation.reference_id,
                identity,
                citation.start,
                citation.end,
                current_authorization_sha256,
            )
        )
    return tuple(validated)
