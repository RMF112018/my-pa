"""Compare validated, independently produced local-model claim verdicts.

This is a pure comparison over evidence identities. Callers must enforce source
rights, validated verdicts and sealed review before calling it. A comparison
never confers canonical authority.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_FAMILY: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_MAX_EVIDENCE_REFS: Final = 100
_MAX_CLAIMS: Final = 100


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _typed_metadata(*fields: tuple[object, type[object]]) -> bool:
    return all(isinstance(value, expected_type) for value, expected_type in fields)


def _bounded_ids(values: object, limit: int) -> bool:
    return (
        isinstance(values, frozenset)
        and len(values) <= limit
        and all(_matches(value, _ID) for value in values)
    )


class AttemptRole(StrEnum):
    PRIMARY = "primary"
    INDEPENDENT = "independent"


class AttemptState(StrEnum):
    COMPLETE = "complete"
    PENDING = "pending"
    TIMED_OUT = "timed_out"
    UNAVAILABLE = "unavailable"


class Verdict(StrEnum):
    AFFIRMED = "affirmed"
    REFUTED = "refuted"
    UNSUPPORTED = "unsupported"


class Disposition(StrEnum):
    AGREEMENT = "agreement"
    PARTIAL_AGREEMENT = "partial_agreement"
    CONFLICT = "conflict"
    EVIDENCE_MISMATCH = "evidence_mismatch"
    UNSUPPORTED = "unsupported"
    ONE_SIDED = "one_sided"
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    NOT_APPLICABLE = "not_applicable"


class Reason(StrEnum):
    REVIEW_NOT_REQUIRED = "review_not_required"
    AUTHORIZED_SCOPE_CHANGED = "authorized_scope_changed"
    SOURCE_OR_CRITERIA_CHANGED = "source_or_criteria_changed"
    INPUT_EVIDENCE_DIFFERS = "input_evidence_differs"
    ATTEMPTS_NOT_INDEPENDENT = "attempts_not_independent"
    ATTEMPT_PENDING = "attempt_pending"
    ATTEMPT_TIMED_OUT = "attempt_timed_out"
    ATTEMPT_UNAVAILABLE = "attempt_unavailable"
    EQUIVALENT_VERDICTS = "equivalent_verdicts"
    SOME_VERDICTS_MISSING = "some_verdicts_missing"
    OPPOSING_VERDICTS = "opposing_verdicts"
    MATERIAL_CONFLICT = "material_conflict"
    CLAIM_EVIDENCE_DIFFERS = "claim_evidence_differs"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


@dataclass(frozen=True, slots=True)
class ReviewScope:
    """Current authorized evidence and compatibility identity supplied by the consumer."""

    authorization_digest: str
    source_versions_digest: str
    comparison_profile: str
    evidence_refs: frozenset[str]

    def __post_init__(self) -> None:
        if not all(
            _matches(value, _SHA256)
            for value in (self.authorization_digest, self.source_versions_digest)
        ):
            raise ValueError("review scope requires authorization and source-version digests")
        if not _matches(self.comparison_profile, _ID):
            raise ValueError("review scope requires a comparison profile revision")
        if not _bounded_ids(self.evidence_refs, _MAX_EVIDENCE_REFS):
            raise ValueError("review scope evidence references must be bounded identifiers")


@dataclass(frozen=True, slots=True)
class ClaimVerdict:
    claim_id: str
    verdict: Verdict
    evidence_refs: frozenset[str]

    def __post_init__(self) -> None:
        if not _matches(self.claim_id, _ID):
            raise ValueError("claim verdict requires a normalized claim identifier")
        if not _typed_metadata((self.verdict, Verdict)):
            raise ValueError("claim verdict must be a closed value")
        if not _bounded_ids(self.evidence_refs, _MAX_EVIDENCE_REFS):
            raise ValueError("claim evidence references must be bounded identifiers")
        if self.verdict is not Verdict.UNSUPPORTED and not self.evidence_refs:
            raise ValueError("affirmed or refuted claims require evidence")


@dataclass(frozen=True, slots=True)
class ReviewAttempt:
    attempt_id: str
    role: AttemptRole
    model_family: str
    model_digest: str
    scope: ReviewScope
    state: AttemptState
    verdicts: tuple[ClaimVerdict, ...] = ()

    def __post_init__(self) -> None:
        if not _matches(self.attempt_id, _ID):
            raise ValueError("review attempt requires a normalized identifier")
        if not _matches(self.model_family, _FAMILY) or not _matches(self.model_digest, _SHA256):
            raise ValueError("review attempt requires a canonical family and a pinned model digest")
        if not _typed_metadata(
            (self.role, AttemptRole), (self.state, AttemptState), (self.scope, ReviewScope)
        ):
            raise ValueError("review attempt requires typed role, state, and scope")
        if (
            not _typed_metadata((self.verdicts, tuple))
            or len(self.verdicts) > _MAX_CLAIMS
            or not all(_typed_metadata((value, ClaimVerdict)) for value in self.verdicts)
        ):
            raise ValueError("review verdicts must be bounded and typed")
        if self.state is not AttemptState.COMPLETE and self.verdicts:
            raise ValueError("unfinished attempts cannot disclose verdicts")
        if len({value.claim_id for value in self.verdicts}) != len(self.verdicts):
            raise ValueError("review attempt has duplicate normalized claims")
        if any(value.evidence_refs - self.scope.evidence_refs for value in self.verdicts):
            raise ValueError("claim references are outside the authorized evidence set")


@dataclass(frozen=True, slots=True)
class ClaimComparison:
    claim_id: str
    disposition: Disposition
    primary_evidence_refs: tuple[str, ...]
    independent_evidence_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """An advisory result. Attempt references are absent for rejected comparison scope."""

    disposition: Disposition
    reason: Reason
    needs_escalation: bool
    pending: bool = False
    primary_attempt_id: str | None = None
    independent_attempt_id: str | None = None
    claims: tuple[ClaimComparison, ...] = ()


def _compare_claim(
    claim_id: str, primary: ClaimVerdict | None, independent: ClaimVerdict | None
) -> ClaimComparison:
    if (primary is None and independent is None) or any(
        value is not None and value.verdict is Verdict.UNSUPPORTED
        for value in (primary, independent)
    ):
        disposition = Disposition.UNSUPPORTED
    elif primary is None or independent is None:
        disposition = Disposition.ONE_SIDED
    elif primary.verdict is not independent.verdict:
        disposition = Disposition.CONFLICT
    elif primary.evidence_refs != independent.evidence_refs:
        disposition = Disposition.EVIDENCE_MISMATCH
    else:
        disposition = Disposition.AGREEMENT
    return ClaimComparison(
        claim_id,
        disposition,
        tuple(sorted(primary.evidence_refs)) if primary is not None else (),
        tuple(sorted(independent.evidence_refs)) if independent is not None else (),
    )


def _summarize(
    claims: tuple[ClaimComparison, ...], material_claim_ids: frozenset[str]
) -> tuple[Disposition, Reason]:
    dispositions = {claim.disposition for claim in claims}
    if Disposition.CONFLICT in dispositions:
        material = any(
            claim.disposition is Disposition.CONFLICT and claim.claim_id in material_claim_ids
            for claim in claims
        )
        return Disposition.CONFLICT, (
            Reason.MATERIAL_CONFLICT if material else Reason.OPPOSING_VERDICTS
        )
    if Disposition.EVIDENCE_MISMATCH in dispositions:
        return Disposition.EVIDENCE_MISMATCH, Reason.CLAIM_EVIDENCE_DIFFERS
    if Disposition.UNSUPPORTED in dispositions or not claims:
        return Disposition.UNSUPPORTED, Reason.INSUFFICIENT_EVIDENCE
    if Disposition.ONE_SIDED in dispositions:
        disposition = (
            Disposition.PARTIAL_AGREEMENT
            if Disposition.AGREEMENT in dispositions
            else Disposition.ONE_SIDED
        )
        return disposition, Reason.SOME_VERDICTS_MISSING
    return Disposition.AGREEMENT, Reason.EQUIVALENT_VERDICTS


def reconcile_local_model_review(
    primary: ReviewAttempt | None,
    independent: ReviewAttempt | None,
    *,
    current_scope: ReviewScope,
    review_required: bool,
    material_claim_ids: frozenset[str] = frozenset(),
) -> Reconciliation:
    """Compare closed, scope-bound verdicts after review is sealed and released.

    The consumer supplies the current authorization and source-version scope.
    Review attempts must be separate, and their model families must be canonical
    family identities resolved by the trusted registry.
    """
    if not _typed_metadata(
        (current_scope, ReviewScope), (review_required, bool)
    ) or not _bounded_ids(material_claim_ids, _MAX_CLAIMS):
        raise ValueError("reconciliation requires typed review policy and authorized scope")
    if not review_required:
        return Reconciliation(Disposition.NOT_APPLICABLE, Reason.REVIEW_NOT_REQUIRED, False)
    if (primary is not None and primary.role is not AttemptRole.PRIMARY) or (
        independent is not None and independent.role is not AttemptRole.INDEPENDENT
    ):
        raise ValueError("reconciliation requires primary and independent roles in order")

    scopes = tuple(attempt.scope for attempt in (primary, independent) if attempt is not None)
    if any(scope.authorization_digest != current_scope.authorization_digest for scope in scopes):
        return Reconciliation(Disposition.STALE, Reason.AUTHORIZED_SCOPE_CHANGED, True)
    if any(
        scope.source_versions_digest != current_scope.source_versions_digest
        or scope.comparison_profile != current_scope.comparison_profile
        for scope in scopes
    ):
        return Reconciliation(Disposition.STALE, Reason.SOURCE_OR_CRITERIA_CHANGED, True)
    if any(scope.evidence_refs != current_scope.evidence_refs for scope in scopes):
        return Reconciliation(Disposition.EVIDENCE_MISMATCH, Reason.INPUT_EVIDENCE_DIFFERS, True)
    if (
        primary is not None
        and independent is not None
        and (
            primary.attempt_id == independent.attempt_id
            or primary.model_family == independent.model_family
            or primary.model_digest == independent.model_digest
        )
    ):
        return Reconciliation(Disposition.UNAVAILABLE, Reason.ATTEMPTS_NOT_INDEPENDENT, True)

    if (
        primary is None
        or independent is None
        or primary.state is not AttemptState.COMPLETE
        or independent.state is not AttemptState.COMPLETE
    ):
        states = {attempt.state for attempt in (primary, independent) if attempt is not None}
        if AttemptState.TIMED_OUT in states:
            reason = Reason.ATTEMPT_TIMED_OUT
        elif AttemptState.PENDING in states:
            reason = Reason.ATTEMPT_PENDING
        else:
            reason = Reason.ATTEMPT_UNAVAILABLE
        return Reconciliation(
            Disposition.ONE_SIDED if AttemptState.COMPLETE in states else Disposition.UNAVAILABLE,
            reason,
            needs_escalation=True,
            pending=reason is not Reason.ATTEMPT_UNAVAILABLE,
            primary_attempt_id=primary.attempt_id if primary is not None else None,
            independent_attempt_id=independent.attempt_id if independent is not None else None,
        )

    primary_by_id = {claim.claim_id: claim for claim in primary.verdicts}
    independent_by_id = {claim.claim_id: claim for claim in independent.verdicts}
    claims = tuple(
        _compare_claim(claim_id, primary_by_id.get(claim_id), independent_by_id.get(claim_id))
        for claim_id in sorted(primary_by_id.keys() | independent_by_id.keys() | material_claim_ids)
    )
    disposition, reason = _summarize(claims, material_claim_ids)
    return Reconciliation(
        disposition,
        reason,
        needs_escalation=disposition is not Disposition.AGREEMENT,
        primary_attempt_id=primary.attempt_id,
        independent_attempt_id=independent.attempt_id,
        claims=claims,
    )
