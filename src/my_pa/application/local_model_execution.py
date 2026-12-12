"""Execute one material text review using existing local-model ownership boundaries."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from time import monotonic

from my_pa.contracts.local_model import (
    RoutedJudgeRequest,
    RoutedJudgeResult,
    RoutedModelProvenance,
)
from my_pa.domain.identity.principal import Principal
from my_pa.domain.modeling.local_model_evidence import (
    VALIDATOR_VERSION,
    AuthorizedEvidenceUnit,
    EvidenceCitation,
    EvidenceCitationProof,
    EvidenceUnitIdentity,
    EvidenceValidationError,
    validate_local_model_evidence,
)
from my_pa.domain.modeling.local_model_execution_identity import (
    ExecutionIdentity,
    ExecutionKeys,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import (
    QualifiedModel,
    Role,
    RoutePolicy,
    RouteRequest,
    SourceScope,
    Status,
    Task,
    Trigger,
)
from my_pa.domain.modeling.local_model_reconciliation import (
    AttemptRole,
    AttemptState,
    ClaimVerdict,
    Disposition,
    Reason,
    Reconciliation,
    ReviewAttempt,
    ReviewScope,
    Verdict,
    reconcile_local_model_review,
)

_SHA256 = re.compile(r"[0-9a-f]{64}")
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_ATTEMPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")


@dataclass(frozen=True, slots=True, repr=False)
class ReviewPrompt:
    """Owner-curated prompt and a fresh broker request ID for this role."""

    version: str
    system: str
    attempt_id: str


@dataclass(frozen=True, slots=True, repr=False)
class LocalReviewRequest:
    principal: Principal
    authorization_sha256: str
    route: RouteRequest
    deadline: float
    claim_reference: str
    primary: ReviewPrompt
    independent: ReviewPrompt
    schema_sha256: str
    normalization_revision: str
    chunking_revision: str
    router_revision: str


@dataclass(frozen=True, slots=True, repr=False)
class CurrentReviewSource:
    """Verified by the source owner for this principal and exact current grants."""

    principal_id: str
    authorization_sha256: str
    source: SourceScope
    units: tuple[AuthorizedEvidenceUnit, ...]

    def matches_principal(self, principal_id: str) -> bool:
        """Check the exact owner of this reread against authenticated scope."""
        return self.principal_id == principal_id


@dataclass(frozen=True, slots=True, repr=False)
class CitedVerdict:
    """The owner's decoder projects one routed output into a closed verdict."""

    claim_reference: str
    verdict: Verdict
    citations: tuple[EvidenceCitation, ...]


@dataclass(frozen=True, slots=True, repr=False)
class SealedReviewResult:
    """A sealed role result with exact, text-free citation spans."""

    result_key: str
    attempt: ReviewAttempt
    citation_proofs: tuple[EvidenceCitationProof, ...]
    provenance: RoutedModelProvenance = RoutedModelProvenance.UNSPECIFIED


@dataclass(frozen=True, slots=True)
class ReviewExecution:
    """Identifiers for the existing broker, receipt lookup and fenced publication."""

    identity: ExecutionIdentity = field(repr=False)
    keys: ExecutionKeys
    attempt_id: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LocalReviewEffects:
    """Existing owner and admission operations, supplied by the consumer.

    The owner rechecks disclosure rights and exact current source versions on
    every read. Lookup verifies current scope and the sealed ledger digest,
    including the complete citation proofs, in one transaction. Invoke holds a
    broker admission and owner-controlled, source-authorized serving scope,
    rechecks rights at payload release,
    and preserves an uncertain fence on interrupted submission. It holds no
    DB transaction across inference. Seal writes the complete sealed result and
    its receipt atomically through the same attempt's fence. Its digest binds
    every field, including each citation proof. Seal rechecks rights and source
    versions on the write transaction. It cannot promote a claim.
    """

    read_current_source: Callable[[str, SourceScope], CurrentReviewSource | None] = field(
        repr=False
    )
    lookup: Callable[[ReviewExecution], SealedReviewResult | None] = field(repr=False)
    invoke: Callable[
        [ReviewExecution, RoutedJudgeRequest], AbstractContextManager[RoutedJudgeResult]
    ] = field(repr=False)
    seal: Callable[[ReviewExecution, SealedReviewResult], bool] = field(repr=False)
    decode: Callable[[Mapping[str, object]], CitedVerdict] = field(repr=False)


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def review_evidence_digest(units: tuple[AuthorizedEvidenceUnit, ...]) -> str:
    """Bind ordered aliases, exact versions, locations, and unit content digests."""
    return _digest(
        [
            (
                unit.reference_id,
                unit.identity.source_id,
                unit.identity.version_id,
                unit.identity.unit_id,
                unit.identity.locator,
                unit.identity.content_sha256,
            )
            for unit in units
        ]
    )


def _valid_identity(identity: EvidenceUnitIdentity) -> bool:
    return (
        type(identity) is EvidenceUnitIdentity
        and all(
            type(part) is str
            and 0 < len(part) <= 512
            and part.isprintable()
            and part == part.strip()
            for part in (
                identity.source_id,
                identity.version_id,
                identity.unit_id,
                identity.locator,
            )
        )
        and _matches(identity.content_sha256, _SHA256)
    )


def _valid_unit(unit: AuthorizedEvidenceUnit, authorization: str) -> bool:
    return (
        type(unit) is AuthorizedEvidenceUnit
        and _valid_identity(unit.identity)
        and unit.authorization_sha256 == authorization
        and _matches(unit.reference_id, _ALIAS)
        and type(unit.utf8) is bytes
        and 0 < len(unit.utf8) <= 65_536
        and hashlib.sha256(unit.utf8).hexdigest() == unit.identity.content_sha256
    )


def _read_current(
    plan: LocalReviewRequest, effects: LocalReviewEffects
) -> CurrentReviewSource | None:
    principal = plan.principal
    try:
        current = effects.read_current_source(principal.principal_id, plan.route.source)
    except Exception:
        return None
    if (
        type(current) is not CurrentReviewSource
        or not current.matches_principal(principal.principal_id)
        or current.authorization_sha256 != plan.authorization_sha256
        or current.source != plan.route.source
        or type(current.units) is not tuple
        or not 0 < len(current.units) <= 100
        or len(current.units) != plan.route.evidence_count
        or not all(_valid_unit(unit, plan.authorization_sha256) for unit in current.units)
        or sum(len(unit.utf8) for unit in current.units) > 1_048_576
        or len({unit.identity for unit in current.units}) != len(current.units)
        or len({unit.reference_id for unit in current.units}) != len(current.units)
        or plan.claim_reference not in {unit.reference_id for unit in current.units}
        or review_evidence_digest(current.units) != plan.route.evidence_digest
    ):
        return None
    return current


def _wire_input(plan: LocalReviewRequest, source: CurrentReviewSource) -> str:
    return _canonical(
        {
            "claim_reference": plan.claim_reference,
            "evidence": [
                {"reference": unit.reference_id, "text": unit.utf8.decode("utf-8")}
                for unit in source.units
            ],
        }
    ).decode("ascii")


def _still_authorized(
    plan: LocalReviewRequest, effects: LocalReviewEffects, source: CurrentReviewSource
) -> bool:
    return (
        monotonic() < plan.deadline
        and _read_current(plan, effects) == source
        and monotonic() < plan.deadline
    )


def _seal(
    output: RoutedJudgeResult,
    execution: ReviewExecution,
    scope: ReviewScope,
    wire: RoutedJudgeRequest,
    plan: LocalReviewRequest,
    source: CurrentReviewSource,
    effects: LocalReviewEffects,
) -> ReviewAttempt | None:
    identity = execution.identity
    result = output.result
    if (
        output.qualification != identity.qualified.qualification
        or result.model != identity.qualified.model.tag
        or result.runtime_version != identity.observed.runtime
        or result.prompt_version != wire.prompt_version
        or result.input_truncated is not False
    ):
        return None
    decoded = effects.decode(result.output)
    if (
        type(decoded) is not CitedVerdict
        or decoded.claim_reference != plan.claim_reference
        or type(decoded.verdict) is not Verdict
        or type(decoded.citations) is not tuple
    ):
        return None
    proofs: tuple[EvidenceCitationProof, ...] = ()
    if decoded.citations:
        proofs = validate_local_model_evidence(
            source.units, decoded.citations, current_authorization_sha256=plan.authorization_sha256
        )
    refs = frozenset(proof.reference_id for proof in proofs)
    attempt = ReviewAttempt(
        execution.keys.attempt_key,
        _review_role(identity.role),
        identity.qualified.model.family,
        identity.qualified.model.digest,
        scope,
        AttemptState.COMPLETE,
        (ClaimVerdict(decoded.claim_reference, decoded.verdict, refs),),
    )
    if not _still_authorized(plan, effects, source):
        return None
    # Older strict/manual seals predate stored runtime provenance. Record the
    # stock observation explicitly without claiming attestation in the ledger.
    provenance = (
        RoutedModelProvenance.STOCK_OBSERVED
        if output.provenance is RoutedModelProvenance.STOCK_OBSERVED
        else RoutedModelProvenance.UNSPECIFIED
    )
    sealed = SealedReviewResult(execution.keys.result_key, attempt, proofs, provenance)
    return attempt if effects.seal(execution, sealed) is True else None


def _review_role(role: Role) -> AttemptRole:
    return AttemptRole.PRIMARY if role is Role.PRIMARY else AttemptRole.INDEPENDENT


def _proofs_current(
    proofs: tuple[EvidenceCitationProof, ...], claim: ClaimVerdict, source: CurrentReviewSource
) -> bool:
    # Bound candidate reconstruction before calling the existing evidence validator.
    if type(proofs) is not tuple or len(proofs) > 100:
        return False
    if not proofs:
        return claim.verdict is Verdict.UNSUPPORTED and not claim.evidence_refs

    units = {unit.reference_id: (unit.identity, unit.utf8.decode("utf-8")) for unit in source.units}
    reconstructed: list[EvidenceCitation] = []
    for proof in proofs:
        if (
            type(proof) is not EvidenceCitationProof
            or not _matches(proof.reference_id, _ALIAS)
            or not _valid_identity(proof.identity)
            or not _matches(proof.authorization_sha256, _SHA256)
            or proof.authorization_sha256 != source.authorization_sha256
            or type(proof.validator_version) is not str
            or proof.validator_version != VALIDATOR_VERSION
            or type(proof.start) is not int
            or type(proof.end) is not int
        ):
            return False
        unit = units.get(proof.reference_id)
        if unit is None:
            return False
        identity, text = unit
        if proof.identity != identity:
            return False
        if not 0 <= proof.start < proof.end <= len(text):
            return False
        reconstructed.append(
            EvidenceCitation(
                proof.reference_id,
                identity,
                proof.start,
                proof.end,
                text[proof.start : proof.end],
            )
        )
    if frozenset(citation.reference_id for citation in reconstructed) != claim.evidence_refs:
        return False
    try:
        current = validate_local_model_evidence(
            source.units,
            tuple(reconstructed),
            current_authorization_sha256=source.authorization_sha256,
        )
    except EvidenceValidationError:
        return False
    return current == proofs


def _reuse(
    cached: SealedReviewResult | None,
    identity: ExecutionIdentity,
    keys: ExecutionKeys,
    scope: ReviewScope,
    claim: str,
    source: CurrentReviewSource,
) -> ReviewAttempt | None:
    if type(cached) is not SealedReviewResult or cached.result_key != keys.result_key:
        return None
    attempt = cached.attempt
    if (
        type(attempt) is ReviewAttempt
        and attempt.scope == scope
        and attempt.role is _review_role(identity.role)
        and attempt.model_digest == identity.qualified.model.digest
        and attempt.model_family == identity.qualified.model.family
        and attempt.state is AttemptState.COMPLETE
        and _matches(attempt.attempt_id, _SHA256)
        and len(attempt.verdicts) == 1
        and attempt.verdicts[0].claim_id == claim
        and _proofs_current(cached.citation_proofs, attempt.verdicts[0], source)
    ):
        return attempt
    return None


def _attempt(
    plan: LocalReviewRequest,
    route: RouteRequest,
    scope: ReviewScope,
    source: CurrentReviewSource,
    selected: QualifiedModel,
    prompt: ReviewPrompt,
    payload: str,
    policy: RoutePolicy,
    effects: LocalReviewEffects,
) -> ReviewAttempt | None:
    role = selected.qualification.role
    principal = plan.principal
    identity = ExecutionIdentity(
        principal.principal_id,
        plan.authorization_sha256,
        route,
        policy.profiles[route.profile.task].mode,
        role,
        selected,
        policy.observed[selected.model.tag],
        plan.normalization_revision,
        plan.chunking_revision,
        plan.router_revision,
        _digest((prompt.version, prompt.system)),
        plan.schema_sha256,
        _digest(payload),
    )
    wire = RoutedJudgeRequest(
        route,
        plan.authorization_sha256,
        plan.deadline,
        role,
        prompt.version,
        prompt.system,
        payload,
    )
    try:
        if not _still_authorized(plan, effects, source):
            return None
        keys = derive_execution_keys(
            identity,
            current_authorization_sha256=source.authorization_sha256,
            attempt_id=prompt.attempt_id,
        )
        execution = ReviewExecution(identity, keys, prompt.attempt_id)
        cached = _reuse(
            effects.lookup(execution), identity, keys, scope, plan.claim_reference, source
        )
        if not _still_authorized(plan, effects, source):
            return None
        if cached is not None:
            return cached
        # The routed adapter rechecks the original joint budget to select the
        # same model. Here bound this new dispatch by its own remaining cost.
        if (plan.deadline - monotonic()) * 1000 < selected.model.compute_ms:
            return None
        with effects.invoke(execution, wire) as output:
            if monotonic() >= plan.deadline:
                return None
            return _seal(output, execution, scope, wire, plan, source, effects)
    except Exception:
        # Effect errors may carry protected input or output text.
        return None


def _unavailable() -> Reconciliation:
    return Reconciliation(Disposition.UNAVAILABLE, Reason.ATTEMPT_UNAVAILABLE, True)


def _valid_plan(plan: LocalReviewRequest) -> bool:
    principal = plan.principal
    return (
        type(principal) is Principal
        and principal.may_hold_authority
        and type(plan.deadline) is float
        and math.isfinite(plan.deadline)
        and plan.deadline > monotonic()
        and _matches(plan.authorization_sha256, _SHA256)
        and _matches(plan.schema_sha256, _SHA256)
        and _matches(plan.claim_reference, _ALIAS)
        and plan.route.profile.task in (Task.SUBSTANTIVE_JUDGMENT, Task.MATERIAL_CONFLICT)
        and (
            Trigger.MATERIAL in plan.route.triggers
            or plan.route.profile.task is Task.MATERIAL_CONFLICT
        )
        and plan.primary.attempt_id != plan.independent.attempt_id
        and all(
            _matches(prompt.version, _REVISION)
            and _matches(prompt.attempt_id, _ATTEMPT_ID)
            and type(prompt.system) is str
            and 0 < len(prompt.system) <= 8192
            for prompt in (plan.primary, plan.independent)
        )
    )


def execute_local_review(
    plan: LocalReviewRequest, policy: RoutePolicy, effects: LocalReviewEffects
) -> Reconciliation:
    """Run a material review of one cited claim. The result is always advisory."""
    if not _valid_plan(plan):
        return _unavailable()
    route = replace(
        plan.route,
        remaining_ms=min(plan.route.remaining_ms, int((plan.deadline - monotonic()) * 1000)),
    )
    decision = policy.decide(route_request=route)
    if (
        decision.status is not Status.ROUTED
        or decision.selected is None
        or decision.selected.qualification.role is not Role.PRIMARY
        or decision.reviewer is None
        or decision.reviewer.qualification.role is not Role.INDEPENDENT
        or decision.selected.model.family == decision.reviewer.model.family
        or decision.selected.model.digest == decision.reviewer.model.digest
    ):
        return _unavailable()
    source = _read_current(plan, effects)
    if source is None:
        return Reconciliation(Disposition.STALE, Reason.AUTHORIZED_SCOPE_CHANGED, True)
    try:
        payload = _wire_input(plan, source)
    except UnicodeDecodeError:
        return _unavailable()
    scope = ReviewScope(
        plan.authorization_sha256,
        route.evidence_digest,
        _digest((route.profile.task.value, route.profile.revision, route.profile.policy_revision)),
        frozenset(unit.reference_id for unit in source.units),
    )
    primary = _attempt(
        plan, route, scope, source, decision.selected, plan.primary, payload, policy, effects
    )
    independent = _attempt(
        plan, route, scope, source, decision.reviewer, plan.independent, payload, policy, effects
    )
    if _read_current(plan, effects) != source:
        return Reconciliation(Disposition.STALE, Reason.AUTHORIZED_SCOPE_CHANGED, True)
    if monotonic() >= plan.deadline:
        return _unavailable()
    return reconcile_local_model_review(
        primary,
        independent,
        current_scope=scope,
        review_required=True,
        material_claim_ids=frozenset({plan.claim_reference}),
    )
