"""Offline local-model selection over authorized, prevalidated routing metadata.

The caller resolves source authority and observes model identities. A decision
does not reserve compute, invoke a model, or authorize source access.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.common.classification import Classification

_DIGEST: Final = re.compile(r"[a-f0-9]{64}")
_TOKEN: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_TAG: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}:[a-z0-9][a-z0-9._-]{0,63}")
_NONLOCAL: Final = re.compile(r"(?:^|[.:_-])(?:cloud|remote)(?:$|[.:_-])")
_SAMPLE_SCALE: Final = 10_000


class Task(StrEnum):
    EMBEDDING = "embedding"
    NORMALIZATION = "normalization"
    ROLE_CLASSIFICATION = "role_classification"
    ROUTINE_EXTRACTION = "routine_extraction"
    ENTITY_AMBIGUITY = "entity_ambiguity"
    SUBSTANTIVE_JUDGMENT = "substantive_judgment"
    PREP_EXTRACTION = "prep_extraction"
    PREP_GRADING = "prep_grading"
    VISUAL_OBSERVATION = "visual_observation"
    MATERIAL_CONFLICT = "material_conflict"


class SourceKind(StrEnum):
    COMMUNICATION = "communication"
    MEETING = "meeting"
    CONSTRAINT = "constraint"
    STANDUP = "standup"
    PROJECT_DOCUMENT = "project_document"
    NOTEBOOK = "notebook"
    ENTITY = "entity"
    INDEXED_SOURCE = "indexed_source"


class Role(StrEnum):
    EMBEDDING = "embedding"
    PRIMARY = "primary"
    SUPPORT = "support"
    INDEPENDENT = "independent"
    VISION = "vision"


class Modality(StrEnum):
    EMBEDDING = "embedding"
    TEXT = "text"
    IMAGE = "image"


class Think(StrEnum):
    OFF = "off"
    ON = "on"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ModelState(StrEnum):
    CANDIDATE = "candidate"
    QUALIFIED = "qualified"
    SHADOW = "shadow"
    ENABLED = "enabled"
    RETIRED = "retired"
    BLOCKED = "blocked"


class Mode(StrEnum):
    LEGACY = "legacy"
    SHADOW = "shadow"
    ACTIVE = "active"


class Authority(StrEnum):
    PERMITTED = "permitted"
    UNKNOWN = "unknown"
    REVOKED = "revoked"


class Trigger(StrEnum):
    MATERIAL = "material"
    AMBIGUOUS = "ambiguous"
    UNRESOLVED_IDENTITY = "unresolved_identity"
    VALIDATION_FAILED = "validation_failed"
    LOW_CONFIDENCE = "low_confidence"


class Status(StrEnum):
    LEGACY = "legacy"
    NATIVE = "native"
    ROUTED = "routed"
    ABSTAIN = "abstain"
    UNAVAILABLE = "unavailable"


class Reason(StrEnum):
    LEGACY_DEFAULT = "legacy_default"
    LEGACY_UNAVAILABLE = "legacy_unavailable"
    NATIVE_TASK = "native_task"
    AUTHORITY_UNVERIFIED = "authority_unverified"
    PROFILE_MISMATCH = "profile_mismatch"
    SOURCE_OUTSIDE_PROFILE = "source_outside_profile"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    QUALIFIED_ROUTE = "qualified_route"
    MODEL_UNAVAILABLE = "model_unavailable"
    MODEL_IDENTITY_DRIFT = "model_identity_drift"
    ROLE_NOT_QUALIFIED = "role_not_qualified"
    CAPABILITY_MISMATCH = "capability_mismatch"
    DEADLINE = "deadline"
    PRIMARY_FALLBACK = "primary_fallback"
    MATERIAL_OVERRIDE = "material_override"
    SAMPLED_QA = "sampled_qa"
    SHADOW_ONLY = "shadow_only"
    SHADOW_NO_DISTINCT_MODEL = "shadow_no_distinct_model"


_SUPPORT_TASKS: Final = frozenset(
    {
        Task.ROLE_CLASSIFICATION,
        Task.ROUTINE_EXTRACTION,
        Task.ENTITY_AMBIGUITY,
        Task.PREP_EXTRACTION,
    }
)
_LEGACY_TASKS: Final = frozenset(
    {
        Task.EMBEDDING,
        Task.SUBSTANTIVE_JUDGMENT,
        Task.PREP_EXTRACTION,
        Task.PREP_GRADING,
    }
)
_ROLE_MODALITY: Final = {
    Role.EMBEDDING: Modality.EMBEDDING,
    Role.PRIMARY: Modality.TEXT,
    Role.SUPPORT: Modality.TEXT,
    Role.INDEPENDENT: Modality.TEXT,
    Role.VISION: Modality.IMAGE,
}


@dataclass(frozen=True, slots=True)
class SourceScope:
    kind: SourceKind
    classification: Classification

    def __post_init__(self) -> None:
        if type(self.kind) is not SourceKind or type(self.classification) is not Classification:
            raise ValueError("source scope requires closed source and data classes")


@dataclass(frozen=True, slots=True)
class Model:
    tag: str
    digest: str
    family: str
    quantization: str
    weight_bytes: int
    modalities: frozenset[Modality]
    supports_schema: bool
    thinking: frozenset[Think]
    max_context_tokens: int
    max_output_tokens: int
    runtimes: frozenset[str]
    peak_memory_bytes: int
    compute_ms: int
    state: ModelState

    def __post_init__(self) -> None:
        if not _TAG.fullmatch(self.tag) or _NONLOCAL.search(self.tag):
            raise ValueError("model tag requires a local name and explicit version")
        if not _DIGEST.fullmatch(self.digest):
            raise ValueError("model artifact identity must be a SHA-256 digest")
        if not _TOKEN.fullmatch(self.family) or not _TOKEN.fullmatch(self.quantization):
            raise ValueError("model family and quantization require canonical identities")
        if (
            type(self.state) is not ModelState
            or any(type(item) is not Modality for item in self.modalities)
            or any(type(item) is not Think for item in self.thinking)
        ):
            raise ValueError("model states and capabilities must be closed values")
        if not self.modalities or not self.runtimes or any(not name for name in self.runtimes):
            raise ValueError("model must declare modalities and compatible runtimes")
        if (
            min(self.weight_bytes, self.max_context_tokens, self.peak_memory_bytes, self.compute_ms)
            < 1
        ):
            raise ValueError("model limits must be positive")
        if not 0 <= self.max_output_tokens <= self.max_context_tokens:
            raise ValueError("invalid model output bound")


@dataclass(frozen=True, slots=True)
class ObservedModel:
    digest: str
    runtime: str
    local: bool


@dataclass(frozen=True, slots=True)
class ProfileKey:
    task: Task
    revision: str
    policy_revision: str

    def __post_init__(self) -> None:
        if (
            type(self.task) is not Task
            or not _TOKEN.fullmatch(self.revision)
            or not _TOKEN.fullmatch(self.policy_revision)
        ):
            raise ValueError("profile and policy require exact revisions")


@dataclass(frozen=True, slots=True)
class Qualification:
    profile: ProfileKey
    source: SourceScope
    role: Role
    model_digest: str
    runtime: str
    evidence_digest: str

    def __post_init__(self) -> None:
        if (
            type(self.role) is not Role
            or not _DIGEST.fullmatch(self.model_digest)
            or not _DIGEST.fullmatch(self.evidence_digest)
        ):
            raise ValueError("qualification requires model and evidence digests")


@dataclass(frozen=True, slots=True)
class TaskProfile:
    key: ProfileKey
    sources: frozenset[SourceScope]
    output_contract: str
    validator: str
    context_tokens: int
    output_tokens: int
    max_attempts: int
    max_latency_ms: int
    max_peak_memory_bytes: int
    min_evidence: int
    think: Think = Think.OFF
    qa_permyriad: int = 0
    mode: Mode = Mode.LEGACY
    primary: str | None = None
    support: str | None = None
    independent: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.mode) is not Mode
            or type(self.think) is not Think
            or not self.sources
            or not _TOKEN.fullmatch(self.output_contract)
            or not _TOKEN.fullmatch(self.validator)
        ):
            raise ValueError("profile requires source scopes, an output contract and a validator")
        if (
            min(
                self.context_tokens,
                self.max_attempts,
                self.max_latency_ms,
                self.max_peak_memory_bytes,
            )
            < 1
        ):
            raise ValueError("profile bounds must be positive")
        if not 0 <= self.output_tokens <= self.context_tokens or self.min_evidence < 0:
            raise ValueError("invalid profile output or evidence limits")
        if not 0 <= self.qa_permyriad <= _SAMPLE_SCALE:
            raise ValueError("QA sample rate is outside its range")
        if self.support is not None and self.key.task not in _SUPPORT_TASKS:
            raise ValueError("task does not support advisory routing")
        if self.independent is not None and self.key.task in {Task.EMBEDDING, Task.NORMALIZATION}:
            raise ValueError("this task cannot invoke a reviewer")
        if self.key.task is Task.EMBEDDING and (
            self.primary is not None or self.output_tokens or self.think is not Think.OFF
        ):
            raise ValueError("this task cannot override model, request generated output or think")


@dataclass(frozen=True, slots=True)
class RouteRequest:
    profile: ProfileKey
    source: SourceScope
    authority: Authority
    evidence_digest: str
    evidence_count: int
    remaining_ms: int
    triggers: frozenset[Trigger] = frozenset()

    def __post_init__(self) -> None:
        if (
            not _DIGEST.fullmatch(self.evidence_digest)
            or self.evidence_count < 0
            or any(type(trigger) is not Trigger for trigger in self.triggers)
        ):
            raise ValueError("routing requires validated evidence identity and count")


@dataclass(frozen=True, slots=True)
class QualifiedModel:
    model: Model
    qualification: Qualification


@dataclass(frozen=True, slots=True)
class RouteDecision:
    status: Status
    reason: Reason
    selected: QualifiedModel | None = None
    reviewer: QualifiedModel | None = None
    shadow: QualifiedModel | None = None
    review_pending: bool = False
    advisory: bool = False
    fallback_reason: Reason | None = None
    review_reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    """An owner-curated allowlist and current independently supplied observations."""

    profiles: Mapping[Task, TaskProfile]
    allowed_models: Mapping[str, Model]
    observed: Mapping[str, ObservedModel]
    qualifications: tuple[Qualification, ...]
    incumbent_embedding_tag: str
    incumbent_embedding_digest: str
    incumbent_primary_tag: str
    incumbent_primary_digest: str

    def __post_init__(self) -> None:
        for name in ("profiles", "allowed_models", "observed"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))

    def _resolve(
        self,
        tag: str | None,
        role: Role,
        profile: TaskProfile,
        request: RouteRequest,
        *,
        primary: QualifiedModel | None = None,
    ) -> tuple[QualifiedModel | None, Reason]:
        if tag is None:
            return None, Reason.MODEL_UNAVAILABLE
        model = self.allowed_models.get(tag)
        actual = self.observed.get(tag)
        if model is None or actual is None or actual.local is not True or model.tag != tag:
            return None, Reason.MODEL_UNAVAILABLE
        if role is Role.EMBEDDING and (
            tag != self.incumbent_embedding_tag or model.digest != self.incumbent_embedding_digest
        ):
            return None, Reason.MODEL_IDENTITY_DRIFT
        if role is Role.PRIMARY and (
            tag != self.incumbent_primary_tag or model.digest != self.incumbent_primary_digest
        ):
            return None, Reason.MODEL_IDENTITY_DRIFT
        if actual.digest != model.digest or actual.runtime not in model.runtimes:
            return None, Reason.MODEL_IDENTITY_DRIFT
        allowed_states = {ModelState.ENABLED}
        if profile.mode is Mode.SHADOW:
            allowed_states.add(ModelState.SHADOW)
        if model.state not in allowed_states:
            return None, Reason.ROLE_NOT_QUALIFIED
        if primary is not None and (
            primary.model.digest == model.digest or primary.model.family == model.family
        ):
            return None, Reason.ROLE_NOT_QUALIFIED
        modality = (
            Modality.IMAGE
            if role is Role.INDEPENDENT and profile.key.task is Task.VISUAL_OBSERVATION
            else _ROLE_MODALITY[role]
        )
        if (
            modality not in model.modalities
            or profile.context_tokens > model.max_context_tokens
            or profile.output_tokens > model.max_output_tokens
            or model.peak_memory_bytes > profile.max_peak_memory_bytes
            or (
                role is not Role.EMBEDDING
                and (not model.supports_schema or profile.think not in model.thinking)
            )
        ):
            return None, Reason.CAPABILITY_MISMATCH
        total_compute_ms = model.compute_ms + (primary.model.compute_ms if primary else 0)
        if total_compute_ms > min(profile.max_latency_ms, request.remaining_ms):
            return None, Reason.DEADLINE
        matches = [
            receipt
            for receipt in self.qualifications
            if (
                receipt.profile == profile.key
                and receipt.source == request.source
                and receipt.role is role
                and receipt.model_digest == model.digest
                and receipt.runtime == actual.runtime
            )
        ]
        if len(matches) != 1:
            return None, Reason.ROLE_NOT_QUALIFIED
        return QualifiedModel(model, matches[0]), Reason.QUALIFIED_ROUTE

    def _choose(
        self, profile: TaskProfile, request: RouteRequest
    ) -> tuple[QualifiedModel | None, Reason, Reason | None]:
        task = profile.key.task
        if task is Task.EMBEDDING:
            choice, reason = self._resolve(
                self.incumbent_embedding_tag, Role.EMBEDDING, profile, request
            )
            return choice, reason, None
        if task is Task.VISUAL_OBSERVATION:
            choice, reason = self._resolve(profile.primary, Role.VISION, profile, request)
            return choice, reason, None
        sampled = (
            int(
                hashlib.sha256(
                    f"{task}:{profile.key.revision}:{profile.key.policy_revision}:{request.evidence_digest}".encode()
                ).hexdigest()[:16],
                16,
            )
            % _SAMPLE_SCALE
            < profile.qa_permyriad
        )
        override = Reason.MATERIAL_OVERRIDE if request.triggers else None
        if sampled and override is None:
            override = Reason.SAMPLED_QA
        rejected_support = None
        if profile.support is not None and override is None:
            selected, rejected_support = self._resolve(
                profile.support, Role.SUPPORT, profile, request
            )
            if selected is not None:
                return selected, Reason.QUALIFIED_ROUTE, None
        selected, reason = self._resolve(profile.primary, Role.PRIMARY, profile, request)
        if selected is None:
            return None, reason, rejected_support
        if override is not None:
            return selected, override, None
        if rejected_support is not None:
            return selected, Reason.PRIMARY_FALLBACK, rejected_support
        return selected, reason, None

    def _shadow(
        self,
        selected: QualifiedModel | None,
        reason: Reason,
        fallback_reason: Reason | None,
        *,
        has_legacy: bool,
    ) -> RouteDecision:
        if selected is None:
            fallback_reason = reason
        elif selected.model.digest in {
            self.incumbent_embedding_digest,
            self.incumbent_primary_digest,
        }:
            selected = None
            fallback_reason = Reason.SHADOW_NO_DISTINCT_MODEL
        return RouteDecision(
            Status.LEGACY if has_legacy else Status.UNAVAILABLE,
            Reason.SHADOW_ONLY,
            shadow=selected,
            fallback_reason=fallback_reason,
        )

    def decide(self, route_request: RouteRequest) -> RouteDecision:
        if route_request.authority is not Authority.PERMITTED:
            return RouteDecision(Status.ABSTAIN, Reason.AUTHORITY_UNVERIFIED)
        profile = self.profiles.get(route_request.profile.task)
        if profile is None or profile.key != route_request.profile:
            return RouteDecision(Status.ABSTAIN, Reason.PROFILE_MISMATCH)
        if route_request.source not in profile.sources:
            return RouteDecision(Status.ABSTAIN, Reason.SOURCE_OUTSIDE_PROFILE)
        if route_request.evidence_count < profile.min_evidence:
            return RouteDecision(Status.ABSTAIN, Reason.INSUFFICIENT_EVIDENCE)
        if route_request.profile.task is Task.NORMALIZATION:
            return RouteDecision(Status.NATIVE, Reason.NATIVE_TASK)
        if route_request.remaining_ms <= 0:
            return RouteDecision(Status.UNAVAILABLE, Reason.DEADLINE)
        has_legacy = route_request.profile.task in _LEGACY_TASKS
        if profile.mode is Mode.LEGACY:
            return RouteDecision(
                Status.LEGACY if has_legacy else Status.UNAVAILABLE,
                Reason.LEGACY_DEFAULT if has_legacy else Reason.LEGACY_UNAVAILABLE,
            )
        selected, reason, fallback_reason = self._choose(profile, route_request)
        if profile.mode is Mode.SHADOW:
            return self._shadow(selected, reason, fallback_reason, has_legacy=has_legacy)
        if selected is None:
            return RouteDecision(Status.UNAVAILABLE, reason, fallback_reason=fallback_reason)
        reviewer = None
        review_reason = None
        needs_review = selected.qualification.role is not Role.EMBEDDING and (
            bool(route_request.triggers) or route_request.profile.task is Task.MATERIAL_CONFLICT
        )
        if needs_review:
            reviewer, review_reason = self._resolve(
                profile.independent, Role.INDEPENDENT, profile, route_request, primary=selected
            )
        return RouteDecision(
            Status.ROUTED,
            reason,
            selected=selected,
            reviewer=reviewer,
            review_pending=needs_review and reviewer is None,
            advisory=selected.qualification.role is Role.SUPPORT,
            fallback_reason=fallback_reason,
            review_reason=review_reason,
        )
