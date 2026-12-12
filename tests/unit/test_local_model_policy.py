"""Synthetic cases for source-scoped offline model routing."""

from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    Modality,
    Mode,
    Model,
    ModelState,
    ObservedModel,
    ProfileKey,
    Qualification,
    Reason,
    Role,
    RoutePolicy,
    RouteRequest,
    SourceKind,
    SourceScope,
    Status,
    Task,
    TaskProfile,
    Think,
    Trigger,
)

_SCOPE = SourceScope(SourceKind.MEETING, Classification.SYNTHETIC_TEST)
_KEY = ProfileKey(Task.PREP_EXTRACTION, "profile-v1", "policy-v1")
_PRIMARY = Model(
    tag="gpt-oss:20b",
    digest="a" * 64,
    family="gpt-oss",
    quantization="q4",
    weight_bytes=14_000,
    modalities=frozenset({Modality.TEXT}),
    supports_schema=True,
    thinking=frozenset({Think.OFF, Think.LOW}),
    max_context_tokens=4096,
    max_output_tokens=1024,
    runtimes=frozenset({"0.16.0"}),
    peak_memory_bytes=20_000,
    compute_ms=50,
    state=ModelState.ENABLED,
)
_SUPPORT = replace(_PRIMARY, tag="lfm2.5:8b", digest="b" * 64, family="lfm", compute_ms=10)
_REVIEWER = replace(_PRIMARY, tag="qwen3.5:9b", digest="c" * 64, family="qwen", compute_ms=30)
_EMBED = replace(
    _PRIMARY,
    tag="qwen3-embedding:0.6b",
    digest="d" * 64,
    family="qwen",
    modalities=frozenset({Modality.EMBEDDING}),
    supports_schema=False,
    thinking=frozenset(),
    max_output_tokens=0,
    compute_ms=10,
)
_MODELS = (_PRIMARY, _SUPPORT, _REVIEWER, _EMBED)


def _profile(key: ProfileKey = _KEY, *, mode: Mode | None = Mode.ACTIVE) -> TaskProfile:
    profile = TaskProfile(
        key=key,
        sources=frozenset({_SCOPE}),
        output_contract="prep-output-v1",
        validator="prep-validator-v1",
        context_tokens=512,
        output_tokens=0 if key.task is Task.EMBEDDING else 128,
        max_attempts=2,
        max_latency_ms=100,
        max_peak_memory_bytes=22_000,
        min_evidence=1,
        primary=None if key.task is Task.EMBEDDING else _PRIMARY.tag,
        support=_SUPPORT.tag if key.task is Task.PREP_EXTRACTION else None,
        independent=_REVIEWER.tag if key.task is Task.PREP_EXTRACTION else None,
    )
    return replace(profile, mode=mode) if mode is not None else profile


def _policy(profile: TaskProfile | None = None) -> RoutePolicy:
    profile = profile or _profile()
    return RoutePolicy(
        profiles={profile.key.task: profile},
        allowed_models={model.tag: model for model in _MODELS},
        observed={model.tag: ObservedModel(model.digest, "0.16.0", True) for model in _MODELS},
        qualifications=tuple(
            Qualification(profile.key, _SCOPE, role, model.digest, "0.16.0", "f" * 64)
            for role, model in zip(
                (Role.PRIMARY, Role.SUPPORT, Role.INDEPENDENT, Role.EMBEDDING),
                _MODELS,
                strict=True,
            )
        ),
        incumbent_embedding_tag=_EMBED.tag,
        incumbent_embedding_digest=_EMBED.digest,
        incumbent_primary_tag=_PRIMARY.tag,
        incumbent_primary_digest=_PRIMARY.digest,
    )


def _request(key: ProfileKey = _KEY) -> RouteRequest:
    return RouteRequest(key, _SCOPE, Authority.PERMITTED, "1" * 64, 1, 100)


def test_eligible_support_stays_advisory_and_review_provenance_is_exact() -> None:
    decision = _policy().decide(_request())
    assert decision.status is Status.ROUTED
    assert decision.advisory is True
    assert decision.selected is not None
    assert decision.selected.model == _SUPPORT
    assert decision.selected.qualification == Qualification(
        _KEY, _SCOPE, Role.SUPPORT, _SUPPORT.digest, "0.16.0", "f" * 64
    )


def test_default_legacy_and_shadow_keep_incumbent_output() -> None:
    profile = _profile(mode=None)
    legacy = _policy(profile).decide(_request())
    assert (legacy.status, legacy.reason, legacy.selected, legacy.shadow) == (
        Status.LEGACY,
        Reason.LEGACY_DEFAULT,
        None,
        None,
    )
    shadow = _policy(replace(profile, mode=Mode.SHADOW)).decide(_request())
    assert shadow.status is Status.LEGACY
    assert shadow.selected is None
    assert shadow.shadow is not None and shadow.shadow.model == _SUPPORT


@pytest.mark.parametrize("authority", [Authority.UNKNOWN, Authority.REVOKED, "permitted"])
def test_unconfirmed_authority_fails_closed_even_in_legacy(authority: Authority) -> None:
    policy = _policy(_profile(mode=Mode.LEGACY))
    decision = policy.decide(replace(_request(), authority=authority))
    assert (decision.status, decision.reason) == (Status.ABSTAIN, Reason.AUTHORITY_UNVERIFIED)


def test_stale_scope_revision_and_insufficient_evidence_are_explicit() -> None:
    policy = _policy()
    assert (
        policy.decide(_request(replace(_KEY, policy_revision="policy-v2"))).reason
        is Reason.PROFILE_MISMATCH
    )
    assert (
        policy.decide(replace(_request(), source=replace(_SCOPE, kind=SourceKind.ENTITY))).reason
        is Reason.SOURCE_OUTSIDE_PROFILE
    )
    assert (
        policy.decide(replace(_request(), evidence_count=0)).reason is Reason.INSUFFICIENT_EVIDENCE
    )


@pytest.mark.parametrize(
    ("observation", "reason"),
    [
        (ObservedModel("e" * 64, "0.16.0", True), Reason.MODEL_IDENTITY_DRIFT),
        (ObservedModel(_SUPPORT.digest, "0.16.1", True), Reason.MODEL_IDENTITY_DRIFT),
        (ObservedModel(_SUPPORT.digest, "0.16.0", False), Reason.MODEL_UNAVAILABLE),
    ],
)
def test_untrusted_or_drifted_support_falls_back_only_to_qualified_primary(
    observation: ObservedModel, reason: Reason
) -> None:
    policy = _policy()
    changed = replace(policy, observed={**policy.observed, _SUPPORT.tag: observation})
    decision = changed.decide(_request())
    assert decision.selected is not None
    assert decision.selected.model == _PRIMARY
    assert (decision.reason, decision.fallback_reason) == (Reason.PRIMARY_FALLBACK, reason)
    without_primary = replace(changed, observed={_SUPPORT.tag: observation}).decide(_request())
    assert (without_primary.status, without_primary.selected) == (Status.UNAVAILABLE, None)


def test_missing_exact_qualification_disallows_new_candidate() -> None:
    policy = _policy()
    primary, support, independent, embed = policy.qualifications
    changed_scope = SourceScope(SourceKind.MEETING, Classification.PRIVATE_LOCAL)
    alternatives = (
        replace(support, profile=replace(_KEY, revision="profile-v2")),
        replace(support, profile=replace(_KEY, policy_revision="policy-v2")),
        replace(support, source=changed_scope),
        replace(support, model_digest="9" * 64),
        replace(support, runtime="0.16.1"),
        replace(support, role=Role.INDEPENDENT),
    )
    for wrong in alternatives:
        decision = replace(policy, qualifications=(primary, wrong, independent, embed)).decide(
            _request()
        )
        assert decision.selected is not None and decision.selected.model == _PRIMARY
        assert decision.fallback_reason is Reason.ROLE_NOT_QUALIFIED


def test_material_negative_bypasses_support_and_requires_distinct_reviewer() -> None:
    policy = _policy()
    material = replace(_request(), triggers=frozenset({Trigger.MATERIAL}))
    result = policy.decide(material)
    assert result.reason is Reason.MATERIAL_OVERRIDE
    assert result.selected is not None and result.selected.model == _PRIMARY
    assert result.reviewer is not None and result.reviewer.model == _REVIEWER
    assert not result.review_pending
    same_family = replace(_REVIEWER, family=_PRIMARY.family)
    blocked = replace(
        policy, allowed_models={**policy.allowed_models, same_family.tag: same_family}
    ).decide(material)
    assert blocked.reviewer is None and blocked.review_pending
    assert blocked.review_reason is Reason.ROLE_NOT_QUALIFIED
    short = policy.decide(replace(material, remaining_ms=75))
    assert short.reviewer is None and short.review_pending
    assert short.review_reason is Reason.DEADLINE


def test_sampled_qa_bypasses_support_deterministically() -> None:
    policy = _policy(replace(_profile(), qa_permyriad=10_000))
    a = policy.decide(_request())
    assert a == policy.decide(_request())
    assert a.selected is not None and a.selected.model == _PRIMARY
    assert a.reason is Reason.SAMPLED_QA


def test_embedding_stays_in_incumbent_space_and_never_switches_on_drift() -> None:
    key = replace(_KEY, task=Task.EMBEDDING)
    profile = _profile(key)
    policy = _policy(profile)
    request = _request(key)
    correct = policy.decide(request)
    assert correct.selected is not None and correct.selected.model == _EMBED
    changed = replace(
        policy, observed={**policy.observed, _EMBED.tag: ObservedModel("9" * 64, "0.16.0", True)}
    )
    wrong = changed.decide(request)
    assert (wrong.status, wrong.reason, wrong.selected) == (
        Status.UNAVAILABLE,
        Reason.MODEL_IDENTITY_DRIFT,
        None,
    )
    with pytest.raises(ValueError, match="cannot override"):
        replace(profile, primary=_PRIMARY.tag)


def test_native_and_model_capability_limit_paths() -> None:
    native_key = replace(_KEY, task=Task.NORMALIZATION)
    native = _policy(_profile(native_key)).decide(_request(native_key))
    assert (native.status, native.reason, native.selected) == (
        Status.NATIVE,
        Reason.NATIVE_TASK,
        None,
    )
    blocked = _policy(replace(_profile(), think=Think.HIGH)).decide(_request())
    assert (blocked.status, blocked.reason) == (Status.UNAVAILABLE, Reason.CAPABILITY_MISMATCH)
    expired = _policy().decide(replace(_request(), remaining_ms=0))
    assert (expired.status, expired.reason) == (Status.UNAVAILABLE, Reason.DEADLINE)


def test_local_tags_and_closed_modes_are_validated() -> None:
    for invalid in ("example.com/runner:q4", "qwen3:cloud", "remote:20b"):
        with pytest.raises(ValueError, match="local name"):
            replace(_PRIMARY, tag=invalid)
    with pytest.raises(ValueError, match="profile requires"):
        replace(_profile(), mode=cast(Mode, "active"))


def test_no_shadow_request_duplicates_incumbent() -> None:
    key = replace(_KEY, task=Task.EMBEDDING)
    result = _policy(_profile(key, mode=Mode.SHADOW)).decide(_request(key))
    assert result.status is Status.LEGACY
    assert result.shadow is None and result.fallback_reason is Reason.SHADOW_NO_DISTINCT_MODEL

    profile = replace(_profile(mode=Mode.SHADOW), support=None)
    result = _policy(profile).decide(_request())
    assert result.status is Status.LEGACY
    assert result.shadow is None and result.fallback_reason is Reason.SHADOW_NO_DISTINCT_MODEL


def test_registry_observations_are_a_read_only_snapshot() -> None:
    source = _policy()
    profiles = dict(source.profiles)
    models = dict(source.allowed_models)
    observations = dict(source.observed)
    policy = replace(source, profiles=profiles, allowed_models=models, observed=observations)
    expected = policy.decide(_request())
    profiles.clear()
    models.clear()
    observations.clear()
    assert policy.decide(_request()) == expected
