"""Synthetic coverage for version-pinned local-model execution keys."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Final

import pytest

from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_execution_identity import (
    KEY_VERSION,
    ExecutionIdentity,
    ExecutionIdentityError,
    ExecutionKeys,
    IdentityRejection,
    derive_execution_keys,
)
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    Modality,
    Mode,
    Model,
    ModelState,
    ObservedModel,
    ProfileKey,
    Qualification,
    QualifiedModel,
    Role,
    RouteRequest,
    SourceKind,
    SourceScope,
    Task,
    Think,
    Trigger,
)

_SCOPE: Final = "a" * 64
_SOURCE = SourceScope(SourceKind.MEETING, Classification.SYNTHETIC_TEST)
_PROFILE = ProfileKey(Task.SUBSTANTIVE_JUDGMENT, "profile-v1", "policy-v1")
_RUNTIME = "0.1.0"


def _identity(
    *,
    profile: ProfileKey = _PROFILE,
    source: SourceScope = _SOURCE,
    role: Role = Role.PRIMARY,
    runtime: str = _RUNTIME,
    model_digest: str = "b" * 64,
    family: str = "test-family",
    quantization: str = "test-quant",
    qualification_digest: str = "c" * 64,
    state: ModelState = ModelState.ENABLED,
) -> ExecutionIdentity:
    model = Model(
        tag="test-local:v1",
        digest=model_digest,
        family=family,
        quantization=quantization,
        weight_bytes=1000,
        modalities=frozenset({Modality.TEXT}),
        supports_schema=True,
        thinking=frozenset({Think.OFF}),
        max_context_tokens=1024,
        max_output_tokens=256,
        runtimes=frozenset({runtime}),
        peak_memory_bytes=1000,
        compute_ms=10,
        state=state,
    )
    receipt = Qualification(profile, source, role, model_digest, runtime, qualification_digest)
    return ExecutionIdentity(
        principal_id="prn_TestPrincipal1",
        authorization_sha256=_SCOPE,
        request=RouteRequest(profile, source, Authority.PERMITTED, "d" * 64, 2, 100),
        mode=Mode.ACTIVE,
        role=role,
        qualified=QualifiedModel(model, receipt),
        observed=ObservedModel(model_digest, runtime, True),
        normalization_revision="normalization-v1",
        chunking_revision="chunking-v1",
        router_revision="router-v1",
        prompt_sha256="e" * 64,
        schema_sha256="f" * 64,
        payload_sha256="1" * 64,
    )


def _keys(
    identity: ExecutionIdentity, *, scope: str | None = _SCOPE, attempt: str = "attempt-0001"
) -> ExecutionKeys:
    return derive_execution_keys(identity, current_authorization_sha256=scope, attempt_id=attempt)


def test_retry_preserves_only_the_logical_result_key() -> None:
    identity = _identity()
    first = _keys(identity)
    retry = _keys(identity, attempt="attempt-0002")
    assert first == _keys(_identity())
    assert first.version == KEY_VERSION
    assert first.result_key == retry.result_key
    assert first.attempt_key != retry.attempt_key
    assert first.result_key != first.attempt_key


def test_scheduler_metadata_does_not_change_compatible_identity() -> None:
    identity = _identity()
    request = replace(identity.request, remaining_ms=10, triggers=frozenset({Trigger.MATERIAL}))
    assert _keys(replace(identity, request=request)) == _keys(identity)


@pytest.mark.parametrize(
    "changed",
    [
        lambda original: replace(original, principal_id="prn_TestPrincipal2"),
        lambda original: replace(original, authorization_sha256="2" * 64),
        lambda original: replace(
            original, request=replace(original.request, evidence_digest="2" * 64)
        ),
        lambda original: replace(original, payload_sha256="2" * 64),
        lambda original: replace(original, normalization_revision="normalization-v2"),
        lambda original: replace(original, chunking_revision="chunking-v2"),
        lambda original: replace(original, router_revision="router-v2"),
        lambda original: replace(original, prompt_sha256="2" * 64),
        lambda original: replace(original, schema_sha256="2" * 64),
        lambda original: replace(original, mode=Mode.SHADOW),
        lambda _: _identity(profile=replace(_PROFILE, revision="profile-v2")),
        lambda _: _identity(profile=replace(_PROFILE, policy_revision="policy-v2")),
        lambda _: _identity(profile=replace(_PROFILE, task=Task.PREP_GRADING)),
        lambda _: _identity(source=replace(_SOURCE, kind=SourceKind.STANDUP)),
        lambda _: _identity(source=replace(_SOURCE, classification=Classification.PRIVATE_LOCAL)),
        lambda _: _identity(model_digest="2" * 64),
        lambda _: _identity(family="different-family"),
        lambda _: _identity(quantization="different-quantization"),
        lambda _: _identity(runtime="0.2.0"),
        lambda _: _identity(qualification_digest="2" * 64),
    ],
)
def test_changed_compatible_provenance_produces_a_different_identity(
    changed: Callable[[ExecutionIdentity], ExecutionIdentity],
) -> None:
    original = _identity()
    updated = changed(original)
    assert (
        _keys(updated, scope=updated.authorization_sha256).result_key != _keys(original).result_key
    )


def test_independent_review_cannot_reuse_the_primary_keys() -> None:
    original = _identity()
    independent = _identity(role=Role.INDEPENDENT, family="review-family", model_digest="5" * 64)
    primary_keys = _keys(original)
    independent_keys = _keys(independent)
    assert independent_keys.result_key != primary_keys.result_key
    assert independent_keys.attempt_key != primary_keys.attempt_key


@pytest.mark.parametrize("scope", [None, "", "b" * 64])
def test_no_new_key_without_current_matching_authority(scope: str | None) -> None:
    with pytest.raises(ExecutionIdentityError, match=r"^authorization_mismatch$"):
        _keys(_identity(), scope=scope)


@pytest.mark.parametrize("authority", [Authority.REVOKED, Authority.UNKNOWN])
def test_revoked_or_unknown_authority_fails_closed(authority: Authority) -> None:
    original = _identity()
    denied = replace(original, request=replace(original.request, authority=authority))
    with pytest.raises(ExecutionIdentityError) as error:
        _keys(denied)
    assert error.value.reason is IdentityRejection.AUTHORIZATION_MISMATCH


@pytest.mark.parametrize(
    "identity",
    [
        replace(_identity(), principal_id="private secret source"),
        replace(_identity(), payload_sha256="private secret source"),
        replace(_identity(), prompt_sha256=""),
        replace(_identity(), chunking_revision=""),
        replace(_identity(), mode=Mode.LEGACY),
    ],
)
def test_incomplete_or_legacy_input_cannot_produce_an_identity(identity: ExecutionIdentity) -> None:
    with pytest.raises(ExecutionIdentityError) as error:
        _keys(identity)
    assert error.value.reason is IdentityRejection.INVALID_PROVENANCE
    assert str(error.value) == "invalid_provenance"
    assert error.value.__context__ is None


def test_untrusted_attempt_id_does_not_appear_in_error() -> None:
    with pytest.raises(ExecutionIdentityError, match=r"^invalid_provenance$"):
        _keys(_identity(), attempt="secret source content")


@pytest.mark.parametrize(
    "observed",
    [
        replace(_identity().observed, digest=""),
        replace(_identity().observed, digest="2" * 64),
        replace(_identity().observed, runtime="0.2.0"),
        replace(_identity().observed, local=False),
    ],
)
def test_unattested_or_changed_model_is_rejected(observed: ObservedModel) -> None:
    with pytest.raises(ExecutionIdentityError, match=r"^model_identity_mismatch$"):
        _keys(replace(_identity(), observed=observed))


def test_shadow_only_model_cannot_produce_active_identity() -> None:
    original = _identity(state=ModelState.SHADOW)
    with pytest.raises(ExecutionIdentityError, match=r"^model_identity_mismatch$"):
        _keys(original)
    assert _keys(replace(original, mode=Mode.SHADOW)).result_key


def test_qualification_role_must_match_requested_role() -> None:
    original = _identity()
    with pytest.raises(ExecutionIdentityError, match=r"^qualification_mismatch$"):
        _keys(replace(original, role=Role.INDEPENDENT))


@pytest.mark.parametrize(
    "receipt",
    [
        replace(_identity().qualified.qualification, profile=replace(_PROFILE, revision="new-v2")),
        replace(
            _identity().qualified.qualification,
            source=replace(_SOURCE, classification=Classification.PRIVATE_LOCAL),
        ),
    ],
)
def test_qualification_cannot_cross_profile_or_source_scope(receipt: Qualification) -> None:
    original = _identity()
    wrong_scope = replace(original, qualified=replace(original.qualified, qualification=receipt))
    with pytest.raises(ExecutionIdentityError, match=r"^qualification_mismatch$"):
        _keys(wrong_scope)
