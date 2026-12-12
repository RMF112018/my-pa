"""Opt-in composition for owner-authorized constraint relevance review."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from time import monotonic
from typing import cast
from uuid import uuid4

from sqlalchemy import Connection, Engine, func, select

from my_pa.application.constraint_semantic_signals import (
    ConstraintReviewBinding,
    ConstraintReviewPlan,
    ConstraintReviewSeed,
)
from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    LocalReviewEffects,
    LocalReviewRequest,
    ReviewExecution,
    ReviewPrompt,
    SealedReviewResult,
    review_evidence_digest,
)
from my_pa.contracts.local_model import (
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedJudgeResult,
    RoutedModelProvenance,
    RoutedOutputContract,
)
from my_pa.domain.common.classification import Classification
from my_pa.domain.identity.principal import Principal
from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    HostState,
    PendingRequest,
    Reason,
)
from my_pa.domain.modeling.local_model_evidence import (
    VALIDATOR_VERSION,
    AuthorizedEvidenceUnit,
    EvidenceCitationProof,
    EvidenceUnitIdentity,
)
from my_pa.domain.modeling.local_model_execution_identity import ExecutionIdentity
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    ProfileKey,
    RoutePolicy,
    RouteRequest,
    SourceKind,
    SourceScope,
    Status,
    Task,
    Trigger,
)
from my_pa.domain.modeling.local_model_reconciliation import (
    AttemptRole,
    AttemptState,
    ClaimVerdict,
    ReviewAttempt,
    ReviewScope,
    Verdict,
)
from my_pa.infrastructure.local_model.admitted_stock_ollama import (
    _STOCK_ROUTER_PREFIX,
    AdmittedJudgment,
    AdmittedStockOllama,
)
from my_pa.infrastructure.local_model.ollama_stock import StockOllamaTransport
from my_pa.infrastructure.persistence.constraint_local_model_owner import (
    _MAX_SEAL_BYTES,
    ConstraintReviewPair,
    SqlConstraintReviewOwnerStore,
    StoredConstraintReviewGrant,
    StoredConstraintReviewSeal,
)
from my_pa.infrastructure.persistence.constraint_signals import _OPEN_STATES, _linking_signals
from my_pa.infrastructure.persistence.local_model_admission import (
    BrokerStatus,
    SqlLocalModelAdmissionBroker,
    VerifyDrainRecovery,
    _now_ms,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    CurrentExecutionScope,
    DomainResultReference,
    ExecutionReceiptError,
    ReceiptRejection,
    find_completed_local_model_result,
)
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    partition_criterion,
)
from my_pa.infrastructure.persistence.tables import communication_messages, project_constraints

_SHA256 = re.compile(r"[a-f0-9]{64}")
_ROUTER_REVISION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}")
_UNIT_LIMIT = 65_536


@dataclass(frozen=True, slots=True, repr=False)
class ConstraintPairGrant:
    """Current authenticated local-processing authority for two exact units."""

    binding: ConstraintReviewBinding
    authorization_sha256: str
    classification: Classification
    principal: Principal


@dataclass(frozen=True, slots=True)
class ConstraintHostAdmission:
    """Fresh measured host state for the selected role."""

    runtime_incarnation_sha256: str
    state: HostState
    available_memory_bytes: int
    setup_ms: int


@dataclass(frozen=True, slots=True, repr=False)
class ConstraintReviewProfile:
    """Reviewed policy, exact typed wire contract, and owner prompts."""

    policy: RoutePolicy
    profile: ProfileKey
    output: RoutedOutputContract
    primary_prompt: tuple[str, str]
    independent_prompt: tuple[str, str]
    normalization_revision: str
    chunking_revision: str
    router_revision: str
    decode: Callable[[CurrentReviewSource, Mapping[str, object]], CitedVerdict]


@dataclass(frozen=True, slots=True, repr=False)
class ConstraintReviewOwner:
    """Adapters for the real owner authorization and advisory result ledger.

    The grant reader authenticates and locks the current project, material use,
    classification, both unit entitlements, and protected local-only processing
    purpose on the supplied transaction. Return None when no such grant exists.
    A source read grant or a legacy signal alone grants no processing. Ledger
    reads and writes use this same transaction; writes cannot promote evidence.
    A writer binds every field using `constraint_review_receipt_digest`.
    """

    read_grant: Callable[[Connection, ConstraintReviewSeed], ConstraintPairGrant | None]
    read: Callable[
        [Connection, ConstraintReviewSeed, DomainResultReference], SealedReviewResult | None
    ]
    write: Callable[[Connection, ConstraintReviewSeed, SealedReviewResult], DomainResultReference]


def _json_default(value: object) -> object:
    if isinstance(value, frozenset):
        return sorted(cast("frozenset[str]", value))
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError("constraint_review_invalid_receipt_metadata")


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
        default=_json_default,
    ).encode("ascii")


def _seal_bytes(result: SealedReviewResult) -> bytes:
    payload = asdict(result)
    if result.provenance is RoutedModelProvenance.UNSPECIFIED:
        # The older seal digest did not carry a provenance field.
        del payload["provenance"]
    return _canonical(payload)


def constraint_review_receipt_digest(result: SealedReviewResult) -> str:
    """Bind the entire sealed envelope, including every text-free proof field."""
    return hashlib.sha256(_seal_bytes(result)).hexdigest()


def _valid_persisted_seal(result: SealedReviewResult, grant: StoredConstraintReviewGrant) -> bool:
    attempt = result.attempt
    scope = attempt.scope
    identities = {"message": grant.message, "constraint": grant.constraint}
    authorization = grant.authorization_sha256
    evidence = tuple(
        AuthorizedEvidenceUnit(alias, identity, authorization, b"")
        for alias, identity in identities.items()
    )
    if (
        type(result.result_key) is not str
        or not _SHA256.fullmatch(result.result_key)
        or not _SHA256.fullmatch(attempt.attempt_id)
        or result.provenance is not RoutedModelProvenance.STOCK_OBSERVED
        or attempt.state is not AttemptState.COMPLETE
        or scope.authorization_digest != authorization
        or scope.source_versions_digest != review_evidence_digest(evidence)
        or scope.evidence_refs != frozenset(identities)
        or len(attempt.verdicts) != 1
        or attempt.verdicts[0].claim_id != "constraint"
        or attempt.verdicts[0].evidence_refs
        != frozenset(proof.reference_id for proof in result.citation_proofs)
    ):
        return False
    return all(
        proof.identity == identities.get(proof.reference_id)
        and proof.authorization_sha256 == authorization
        and proof.validator_version == VALIDATOR_VERSION
        and type(proof.start) is int
        and type(proof.end) is int
        and 0 <= proof.start < proof.end <= _UNIT_LIMIT
        for proof in result.citation_proofs
    )


def _decode_seal(payload: bytes) -> SealedReviewResult | None:
    if not 0 < len(payload) <= _MAX_SEAL_BYTES:
        return None
    try:
        value = json.loads(payload)
        attempt = value["attempt"]
        scope = attempt["scope"]
        decoded = SealedReviewResult(
            value["result_key"],
            ReviewAttempt(
                **{
                    **attempt,
                    "role": AttemptRole(attempt["role"]),
                    "scope": ReviewScope(
                        **{**scope, "evidence_refs": frozenset(scope["evidence_refs"])}
                    ),
                    "state": AttemptState(attempt["state"]),
                    "verdicts": tuple(
                        ClaimVerdict(
                            **{
                                **verdict,
                                "verdict": Verdict(verdict["verdict"]),
                                "evidence_refs": frozenset(verdict["evidence_refs"]),
                            }
                        )
                        for verdict in attempt["verdicts"]
                    ),
                }
            ),
            tuple(
                EvidenceCitationProof(
                    **{**proof, "identity": EvidenceUnitIdentity(**proof["identity"])}
                )
                for proof in value["citation_proofs"]
            ),
            RoutedModelProvenance(value["provenance"]),
        )
        # Exact canonical bytes reject extra fields, duplicate keys, and alternate encodings.
        return decoded if _seal_bytes(decoded) == payload else None
    except (KeyError, TypeError, ValueError, RecursionError):
        return None


def persisted_constraint_review_owner(principal: Principal) -> ConstraintReviewOwner:
    """Bind the dormant exact-grant and advisory-seal store to an authenticated owner."""
    if type(principal) is not Principal or not principal.may_hold_authority:
        raise ValueError("constraint_review_authenticated_owner_required")
    store = SqlConstraintReviewOwnerStore(capture_context(principal.principal_id))

    def owner_pair(seed: ConstraintReviewSeed) -> ConstraintReviewPair | None:
        if not seed.matches_principal(principal.principal_id):
            return None
        return ConstraintReviewPair(
            seed.project_id, seed.message_id, seed.constraint_id, seed.scan_digest
        )

    def read_grant(
        connection: Connection, seed: ConstraintReviewSeed
    ) -> ConstraintPairGrant | None:
        pair = owner_pair(seed)
        stored = store.read_current_grant(connection, pair) if pair is not None else None
        if stored is None:
            return None
        binding = ConstraintReviewBinding(seed, stored.message, stored.constraint)
        return ConstraintPairGrant(
            binding, stored.authorization_sha256, stored.classification, principal
        )

    def read_seal(
        connection: Connection, seed: ConstraintReviewSeed, ref: DomainResultReference
    ) -> SealedReviewResult | None:
        pair = owner_pair(seed)
        stored = store.read_seal(connection, pair, ref) if pair is not None else None
        if stored is None:
            return None
        grant, seal = stored
        result = _decode_seal(seal.payload)
        if (
            result is None
            or result.result_key != seal.result_key
            or result.attempt.attempt_id != seal.attempt_key
            or result.attempt.role is not seal.role
            or not _valid_persisted_seal(result, grant)
        ):
            return None
        return result

    def append_seal(
        connection: Connection, seed: ConstraintReviewSeed, result: SealedReviewResult
    ) -> DomainResultReference:
        pair = owner_pair(seed)
        grant = store.read_current_grant(connection, pair) if pair is not None else None
        if pair is None or grant is None:
            raise ExecutionReceiptError(ReceiptRejection.SCOPE_CHANGED)
        if type(result) is not SealedReviewResult:
            raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_INVALID)
        payload = _seal_bytes(result)
        decoded = _decode_seal(payload)
        if decoded is None or decoded != result or not _valid_persisted_seal(decoded, grant):
            raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_INVALID)
        return store.append_seal(
            connection,
            pair,
            StoredConstraintReviewSeal(
                decoded.result_key,
                decoded.attempt.attempt_id,
                decoded.attempt.role,
                grant.authorization_sha256,
                payload,
            ),
        )

    return ConstraintReviewOwner(read_grant, read_seal, append_seal)


def _source_pair(
    connection: Connection,
    seed: ConstraintReviewSeed,
    owner: ConstraintReviewOwner,
) -> tuple[Principal, PrincipalContext, ConstraintReviewBinding, CurrentReviewSource] | None:
    grant = owner.read_grant(connection, seed)
    if (
        type(grant) is not ConstraintPairGrant
        or type(grant.binding) is not ConstraintReviewBinding
        or grant.binding.seed != seed
        or type(grant.classification) is not Classification
        or type(grant.authorization_sha256) is not str
        or not _SHA256.fullmatch(grant.authorization_sha256)
        or not connection.in_transaction()
    ):
        return None
    principal = grant.principal
    if (
        type(principal) is not Principal
        or not principal.may_hold_authority
        or not seed.matches_principal(principal.principal_id)
    ):
        return None
    context = capture_context(principal.principal_id)
    messages = communication_messages
    constraints = project_constraints
    message = messages.c
    constraint = constraints.c

    # Pin the two exact owner rows and an active title-rule link for this
    # transaction only. No lock or connection crosses inference.
    mail = connection.execute(
        select(
            message.search_text,
            message.search_text_sha256,
            message.search_text_version,
            message.text_snapshot_id,
            message.text_record_ordinal,
        )
        .where(
            partition_criterion(messages, context),
            message.message_id == seed.message_id,
            message.search_text_sha256 == seed.scan_digest,
            message.search_text.is_not(None),
            func.octet_length(message.search_text) <= _UNIT_LIMIT,
            message.source_unavailable.is_(False),
            message.identity_conflict.is_(False),
        )
        .with_for_update(read=True, nowait=True)
    ).one_or_none()
    observed = connection.execute(
        select(
            constraint.current_revision_id,
            constraint.version,
            constraint.description,
            constraint.current_update,
            constraint.lifecycle_state,
        )
        .where(
            partition_criterion(constraints, context),
            constraint.constraint_id == seed.constraint_id,
            constraint.project_id == seed.project_id,
            constraint.lifecycle_state.in_(_OPEN_STATES),
            constraint.current_revision_id.is_not(None),
            constraint.description.is_not(None),
            func.octet_length(constraint.description) <= _UNIT_LIMIT,
            func.octet_length(func.coalesce(constraint.current_update, "")) <= _UNIT_LIMIT,
        )
        .with_for_update(read=True, nowait=True)
    ).one_or_none()
    if mail is None or observed is None:
        return None
    linked, signal, predicate = _linking_signals(messages)
    link = connection.scalar(
        select(signal.c.signal_id)
        .select_from(messages.join(linked, predicate))
        .where(
            partition_criterion(messages, context),
            message.message_id == seed.message_id,
            signal.c.project_id == seed.project_id,
        )
        .order_by(signal.c.signal_id)
        .limit(1)
        .with_for_update(read=True, nowait=True, of=[signal.c.signal_id, linked.right.c.message_id])
    )
    if link is None:
        return None
    mail_bytes = mail.search_text.encode("utf-8")
    if not mail_bytes or hashlib.sha256(mail_bytes).hexdigest() != seed.scan_digest:
        return None
    constraint_bytes = _canonical(
        {
            "description": observed.description,
            "current_update": observed.current_update,
            "state": observed.lifecycle_state,
        }
    )
    if len(constraint_bytes) > _UNIT_LIMIT:
        return None
    mail_identity = EvidenceUnitIdentity(
        seed.message_id,
        f"{mail.text_snapshot_id}:{mail.text_record_ordinal}:{mail.search_text_version}",
        "search-text",
        "communication.search_text",
        seed.scan_digest,
    )
    constraint_identity = EvidenceUnitIdentity(
        seed.constraint_id,
        f"{observed.current_revision_id}:{observed.version}",
        "status",
        "constraint.description,current_update,lifecycle_state",
        hashlib.sha256(constraint_bytes).hexdigest(),
    )
    binding = ConstraintReviewBinding(seed, mail_identity, constraint_identity)
    if binding != grant.binding:
        return None
    authorization = grant.authorization_sha256
    return (
        principal,
        context,
        binding,
        CurrentReviewSource(
            principal.principal_id,
            authorization,
            SourceScope(SourceKind.CONSTRAINT, grant.classification),
            (
                AuthorizedEvidenceUnit("message", mail_identity, authorization, mail_bytes),
                AuthorizedEvidenceUnit(
                    "constraint", constraint_identity, authorization, constraint_bytes
                ),
            ),
        ),
    )


def constraint_review_resolver(
    engine: Engine,
    broker: SqlLocalModelAdmissionBroker,
    runner: AdmittedStockOllama,
    *,
    owner: ConstraintReviewOwner,
    profile: ConstraintReviewProfile,
    admission_policy: AdmissionPolicy,
    consumer_id: str,
    read_host: Callable[[ReviewExecution, float], ConstraintHostAdmission | None],
) -> Callable[[ConstraintReviewSeed, float], ConstraintReviewPlan | None]:
    """Create the legacy sweep's optional resolver without enabling it anywhere."""
    configured = profile.policy.profiles.get(profile.profile.task)
    if (
        profile.profile.task is not Task.SUBSTANTIVE_JUDGMENT
        or configured is None
        or configured.key != profile.profile
        or configured.output_contract != profile.output.output_contract
        or configured.validator != profile.output.validator
        or not any(consumer.consumer_id == consumer_id for consumer in admission_policy.consumers)
    ):
        raise ValueError("constraint_review_profile_unavailable")
    schema_sha256 = hashlib.sha256(_canonical(dict(profile.output.schema))).hexdigest()
    if type(profile.router_revision) is not str or not _ROUTER_REVISION.fullmatch(
        profile.router_revision
    ):
        raise ValueError("constraint_review_profile_unavailable")
    # Keep observed results distinct from historical attested results.
    router_revision = (
        _STOCK_ROUTER_PREFIX + hashlib.sha256(profile.router_revision.encode("ascii")).hexdigest()
    )

    def resolve(seed: ConstraintReviewSeed, deadline: float) -> ConstraintReviewPlan | None:
        if type(deadline) is not float or not math.isfinite(deadline) or deadline <= monotonic():
            return None
        try:
            with engine.begin() as connection:
                initial = _source_pair(connection, seed, owner)
        except Exception:
            # Owner/SQL errors may contain source or authority details.
            return None
        remaining_ms = min(configured.max_latency_ms, int((deadline - monotonic()) * 1000))
        if initial is None or remaining_ms <= 0:
            return None
        principal, context, binding, source = initial
        route = RouteRequest(
            profile.profile,
            source.source,
            Authority.PERMITTED,
            review_evidence_digest(source.units),
            len(source.units),
            remaining_ms,
            frozenset({Trigger.MATERIAL}),
        )
        if profile.policy.decide(route_request=route).status is not Status.ROUTED:
            return None
        request = LocalReviewRequest(
            principal,
            source.authorization_sha256,
            route,
            deadline,
            "constraint",
            ReviewPrompt(*profile.primary_prompt, uuid4().hex),
            ReviewPrompt(*profile.independent_prompt, uuid4().hex),
            schema_sha256,
            profile.normalization_revision,
            profile.chunking_revision,
            router_revision,
        )
        open_attempt: tuple[ReviewExecution, AdmittedJudgment] | None = None

        def current_source(connection: Connection) -> CurrentReviewSource | None:
            current = _source_pair(connection, seed, owner)
            return source if current == initial else None

        def read_binding() -> ConstraintReviewBinding | None:
            with engine.begin() as connection:
                return binding if current_source(connection) is not None else None

        def read_source(principal_id: str, scope: SourceScope) -> CurrentReviewSource | None:
            if principal_id != principal.principal_id or scope != source.source:
                return None
            with engine.begin() as connection:
                return current_source(connection)

        def owner_scope(
            connection: Connection, identity: ExecutionIdentity
        ) -> CurrentExecutionScope | None:
            if (
                current_source(connection) is None
                or not identity.matches_principal(principal.principal_id)
                or identity.authorization_sha256 != source.authorization_sha256
                or identity.request.evidence_digest != route.evidence_digest
                or identity.request.source != route.source
                or identity.request.profile != route.profile
            ):
                return None
            return CurrentExecutionScope(
                context,
                source.authorization_sha256,
                route.evidence_digest,
                route.profile,
                identity.role,
            )

        def read_sealed(
            connection: Connection,
            reference: DomainResultReference,
            execution: ReviewExecution,
        ) -> SealedReviewResult | None:
            result = owner.read(connection, seed, reference)
            if (
                type(result) is not SealedReviewResult
                or result.result_key != execution.keys.result_key
                or result.provenance is not RoutedModelProvenance.STOCK_OBSERVED
                or constraint_review_receipt_digest(result) != reference.content_sha256
            ):
                return None
            return result

        def lookup(execution: ReviewExecution) -> SealedReviewResult | None:
            with engine.begin() as connection:
                verified: SealedReviewResult | None = None
                invalid_receipt = False

                def verify(active: Connection, reference: DomainResultReference) -> bool:
                    nonlocal verified, invalid_receipt
                    verified = read_sealed(active, reference, execution)
                    invalid_receipt = verified is None
                    return not invalid_receipt

                reference = find_completed_local_model_result(
                    connection,
                    execution.identity,
                    attempt_id=execution.attempt_id,
                    read_current_scope=lambda active: owner_scope(active, execution.identity),
                    verify_domain_result=verify,
                )
                if invalid_receipt:
                    raise LocalModelUnavailable("constraint_review_receipt_unverifiable")
                return verified if reference is not None else None

        @contextmanager
        def invoke(
            execution: ReviewExecution, wire: RoutedJudgeRequest
        ) -> Iterator[RoutedJudgeResult]:
            nonlocal open_attempt
            host = read_host(execution, wire.deadline)
            if (
                open_attempt is not None
                or type(host) is not ConstraintHostAdmission
                or host.state is not HostState.READY
                or type(host.runtime_incarnation_sha256) is not str
                or not _SHA256.fullmatch(host.runtime_incarnation_sha256)
                or type(host.setup_ms) is not int
                or host.setup_ms < 0
                or type(host.available_memory_bytes) is not int
                or host.available_memory_bytes < 1
            ):
                raise LocalModelUnavailable("constraint_review_host_unavailable")
            model = execution.identity.qualified.model
            with engine.begin() as connection:
                if owner_scope(connection, execution.identity) is None:
                    raise LocalModelUnavailable("constraint_review_scope_unavailable")
                db_now = _now_ms(connection)
            remaining = int((wire.deadline - monotonic()) * 1000)
            if remaining < host.setup_ms + model.compute_ms:
                raise LocalModelUnavailable("constraint_review_deadline")
            pending = PendingRequest(
                execution.attempt_id,
                consumer_id,
                db_now,
                db_now + remaining,
                model.compute_ms,
                1,
                host.setup_ms,
                model.peak_memory_bytes,
            )
            if (
                broker.enqueue(admission_policy, pending, intent_sha256=execution.keys.attempt_key)
                is not BrokerStatus.ENQUEUED
            ):
                raise LocalModelUnavailable("constraint_review_admission_unavailable")
            reservation = broker.reserve(
                admission_policy,
                request_id=execution.attempt_id,
                intent_sha256=execution.keys.attempt_key,
                state=host.state,
                available_memory_bytes=host.available_memory_bytes,
                lease_ms=remaining,
                runtime_incarnation_sha256=host.runtime_incarnation_sha256,
            )
            if reservation.status is not Reason.ADMIT or reservation.lease is None:
                raise LocalModelUnavailable("constraint_review_admission_unavailable")

            def read_active_scope(
                connection: Connection,
                identity: ExecutionIdentity,
                proposed: RoutedJudgeRequest,
            ) -> CurrentExecutionScope | None:
                if identity != execution.identity or proposed != wire:
                    return None
                return owner_scope(connection, identity)

            with runner.invoke_admitted(
                reservation.lease,
                execution.identity,
                wire,
                attempt_id=execution.attempt_id,
                runtime_incarnation_sha256=host.runtime_incarnation_sha256,
                completion_id="constraint-" + execution.attempt_id,
                read_owner_scope=read_active_scope,
                verify_domain_result=lambda active, ref: (
                    read_sealed(active, ref, execution) is not None
                ),
            ) as admitted:
                if admitted.output.provenance is not RoutedModelProvenance.STOCK_OBSERVED:
                    raise LocalModelUnavailable("constraint_review_stock_provenance_unavailable")
                open_attempt = execution, admitted
                try:
                    yield admitted.output
                finally:
                    open_attempt = None

        def seal(execution: ReviewExecution, result: SealedReviewResult) -> bool:
            if open_attempt is None or open_attempt[0] != execution:
                return False
            expected_digest = constraint_review_receipt_digest(result)

            def write_exact(connection: Connection) -> DomainResultReference:
                reference = owner.write(connection, seed, result)
                if (
                    type(reference) is not DomainResultReference
                    or reference.content_sha256 != expected_digest
                ):
                    # The owner write and LMO receipt share this rollback boundary.
                    raise ExecutionReceiptError(ReceiptRejection.DOMAIN_REFERENCE_INVALID)
                return reference

            return open_attempt[1].settle(write_exact) is BrokerStatus.DRAINED

        return ConstraintReviewPlan(
            binding,
            request,
            profile.policy,
            LocalReviewEffects(
                read_source, lookup, invoke, seal, lambda output: profile.decode(source, output)
            ),
            read_binding,
        )

    return resolve


def stock_constraint_review_resolver(
    engine: Engine,
    transport: StockOllamaTransport,
    *,
    owner: ConstraintReviewOwner,
    profile: ConstraintReviewProfile,
    admission_policy: AdmissionPolicy,
    consumer_id: str,
    read_host: Callable[[ReviewExecution, float], ConstraintHostAdmission | None],
    host_id: str,
    window_ms: int,
    timeout_s: float,
    verify_recovery: VerifyDrainRecovery | None = None,
) -> Callable[[ConstraintReviewSeed, float], ConstraintReviewPlan | None]:
    """Compose the dormant sweep resolver for an expressly configured stock host.

    The caller supplies the approved origin, current host observations, real
    owner grant and ledger, and qualified role policy. Source and result
    callbacks share the broker's engine. The sweep receives this factory's
    result through its existing opt-in resolver argument.
    """
    broker = SqlLocalModelAdmissionBroker(
        engine, host_id=host_id, window_ms=window_ms, verify_recovery=verify_recovery
    )
    runner = AdmittedStockOllama(
        broker,
        transport,
        policy=profile.policy,
        outputs={profile.profile: profile.output},
        timeout_s=timeout_s,
    )
    return constraint_review_resolver(
        engine,
        broker,
        runner,
        owner=owner,
        profile=profile,
        admission_policy=admission_policy,
        consumer_id=consumer_id,
        read_host=read_host,
    )
