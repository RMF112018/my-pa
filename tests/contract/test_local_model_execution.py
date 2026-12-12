"""Exercise the same source, model, and receipt boundaries as the material review caller."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import cast

import pytest

from my_pa.application import local_model_execution
from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    LocalReviewEffects,
    LocalReviewRequest,
    ReviewExecution,
    ReviewPrompt,
    SealedReviewResult,
    execute_local_review,
    review_evidence_digest,
)
from my_pa.contracts.local_model import (
    JudgeResult,
    LocalModelUnavailable,
    RoutedJudgeRequest,
    RoutedJudgeResult,
)
from my_pa.domain.common.classification import Classification
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.modeling.local_model_evidence import (
    VALIDATOR_VERSION,
    AuthorizedEvidenceUnit,
    EvidenceCitation,
    EvidenceCitationProof,
    EvidenceUnitIdentity,
)
from my_pa.domain.modeling.local_model_execution_identity import ExecutionIdentity, ExecutionKeys
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    Modality,
    Mode,
    Model,
    ModelState,
    ObservedModel,
    ProfileKey,
    Qualification,
    Role,
    RoutePolicy,
    RouteRequest,
    SourceKind,
    SourceScope,
    Task,
    TaskProfile,
    Think,
    Trigger,
)
from my_pa.domain.modeling.local_model_reconciliation import (
    Disposition,
    Reason,
    Verdict,
)

_PRINCIPAL = "prn_TestPrincipal1"
_GRANT = "1" * 64
_SOURCE = SourceScope(SourceKind.CONSTRAINT, Classification.SYNTHETIC_TEST)
_PROFILE = ProfileKey(Task.SUBSTANTIVE_JUDGMENT, "review-v1", "policy-v1")
_RUNTIME = "0.24.0"


def _unit(alias: str, version: str, body: bytes) -> AuthorizedEvidenceUnit:
    identity = EvidenceUnitIdentity(
        f"source:{alias}", version, f"unit:{alias}", "line:1", hashlib.sha256(body).hexdigest()
    )
    return AuthorizedEvidenceUnit(alias, identity, _GRANT, body)


def _plan(
    current: CurrentReviewSource,
    *,
    primary_id: str = "primary-0001",
    review_id: str = "review-0001",
) -> LocalReviewRequest:
    route = RouteRequest(
        _PROFILE,
        _SOURCE,
        Authority.PERMITTED,
        review_evidence_digest(current.units),
        len(current.units),
        2000,
        frozenset({Trigger.MATERIAL}),
    )
    return LocalReviewRequest(
        Principal(_PRINCIPAL, PrincipalKind.OPERATOR, authenticated=True),
        current.authorization_sha256,
        route,
        monotonic() + 10,
        "claim",
        ReviewPrompt("prompt-v1", "Judge the cited claim using the evidence.", primary_id),
        ReviewPrompt("review-v1", "Independently judge the authorized evidence.", review_id),
        "2" * 64,
        "normalization-v1",
        "chunking-v1",
        "router-v1",
    )


def _model(tag: str, digest: str, family: str) -> Model:
    return Model(
        tag,
        digest,
        family,
        "test-q",
        1000,
        frozenset({Modality.TEXT}),
        True,
        frozenset({Think.OFF}),
        1024,
        256,
        frozenset({_RUNTIME}),
        1000,
        10,
        ModelState.ENABLED,
    )


def _policy(review_family: str = "review-family") -> RoutePolicy:
    primary = _model("primary:v1", "3" * 64, "primary-family")
    independent = _model("review:v1", "4" * 64, review_family)
    profile = TaskProfile(
        _PROFILE,
        frozenset({_SOURCE}),
        "schema-v1",
        "validator-v1",
        1024,
        64,
        1,
        2000,
        2000,
        2,
        mode=Mode.ACTIVE,
        primary=primary.tag,
        independent=independent.tag,
    )
    models = {model.tag: model for model in (primary, independent)}
    return RoutePolicy(
        {_PROFILE.task: profile},
        models,
        {tag: ObservedModel(model.digest, _RUNTIME, True) for tag, model in models.items()},
        (
            Qualification(_PROFILE, _SOURCE, Role.PRIMARY, primary.digest, _RUNTIME, "5" * 64),
            Qualification(
                _PROFILE, _SOURCE, Role.INDEPENDENT, independent.digest, _RUNTIME, "6" * 64
            ),
        ),
        "embed:v1",
        "7" * 64,
        primary.tag,
        primary.digest,
    )


@dataclass
class _Owner:
    current: CurrentReviewSource | None = field(
        default_factory=lambda: CurrentReviewSource(
            _PRINCIPAL,
            _GRANT,
            _SOURCE,
            (
                _unit("claim", "v1", b"component constrained"),
                _unit("context", "v1", b"blocked by inspection"),
            ),
        )
    )
    seen: list[RoutedJudgeRequest] = field(default_factory=list)
    envelopes: list[tuple[ExecutionIdentity, ExecutionKeys]] = field(default_factory=list)
    receipts: dict[str, SealedReviewResult] = field(default_factory=dict)
    seal_calls: list[Role] = field(default_factory=list)
    revoked: str | None = None
    stale_lookup: bool = False
    quote: str = "blocked"
    independent_unavailable: bool = False
    review_verdict: Verdict = Verdict.AFFIRMED
    wrong_provenance: bool = False
    volatile_receipt: SealedReviewResult | None = None

    def read(self, principal_id: str, source: SourceScope) -> CurrentReviewSource | None:
        assert (principal_id, source) == (_PRINCIPAL, _SOURCE)
        return self.current

    def lookup(self, execution: ReviewExecution) -> SealedReviewResult | None:
        if self.revoked == "lookup":
            self.current = None
        if self.stale_lookup:
            assert self.volatile_receipt is not None
            return self.volatile_receipt
        assert execution.identity.principal_id == _PRINCIPAL
        return self.receipts.get(execution.keys.result_key)

    @contextmanager
    def invoke(
        self, execution: ReviewExecution, wire: RoutedJudgeRequest
    ) -> Iterator[RoutedJudgeResult]:
        identity, keys = execution.identity, execution.keys
        assert execution.attempt_id.startswith(("primary-", "review-"))
        self.seen.append(wire)
        self.envelopes.append((identity, keys))
        assert wire.role == identity.role
        if self.independent_unavailable and wire.role is Role.INDEPENDENT:
            raise LocalModelUnavailable("opaque denial")
        if self.revoked == "invoke":
            self.current = None
        verdict = self.review_verdict if wire.role is Role.INDEPENDENT else Verdict.AFFIRMED
        yield RoutedJudgeResult(
            JudgeResult(
                {"verdict": verdict, "private": "private-result-token"},
                identity.qualified.model.tag,
                wire.prompt_version,
                "0.0" if self.wrong_provenance else _RUNTIME,
                5,
                False,
            ),
            identity.qualified.qualification,
        )

    def seal(self, execution: ReviewExecution, sealed: SealedReviewResult) -> bool:
        identity, keys = execution.identity, execution.keys
        self.seal_calls.append(identity.role)
        assert self.current is not None
        assert sealed.result_key == keys.result_key
        assert sealed.attempt.attempt_id == keys.attempt_key
        assert sealed.attempt.verdicts[0].evidence_refs == frozenset(
            proof.reference_id for proof in sealed.citation_proofs
        )
        self.receipts[keys.result_key] = sealed
        return True

    def decode(self, output: Mapping[str, object]) -> CitedVerdict:
        unit = _unit("context", "v1", b"blocked by inspection")
        verdict = output["verdict"]
        assert type(verdict) is Verdict
        return CitedVerdict(
            "claim", verdict, (EvidenceCitation("context", unit.identity, 0, 7, self.quote),)
        )

    def effects(self) -> LocalReviewEffects:
        return LocalReviewEffects(self.read, self.lookup, self.invoke, self.seal, self.decode)


def test_sealed_review_compares_only_current_independent_output() -> None:
    owner = _Owner(review_verdict=Verdict.REFUTED)
    assert owner.current is not None
    plan = _plan(owner.current)
    result = execute_local_review(plan, _policy(), owner.effects())

    assert result.disposition is Disposition.CONFLICT
    assert result.reason is Reason.MATERIAL_CONFLICT
    assert result.needs_escalation
    primary, independent = owner.seen
    assert (primary.role, independent.role) == (Role.PRIMARY, Role.INDEPENDENT)
    expected_payload = {
        "claim_reference": "claim",
        "evidence": [
            {"reference": "claim", "text": "component constrained"},
            {"reference": "context", "text": "blocked by inspection"},
        ],
    }
    assert json.loads(primary.user) == expected_payload
    assert json.loads(independent.user) == expected_payload
    assert independent.system != primary.system
    assert "private-result-token" not in independent.system + independent.user + repr(result)
    assert "blocked by inspection" not in repr(plan) + repr(owner.current) + repr(result)
    assert owner.seal_calls == [Role.PRIMARY, Role.INDEPENDENT]
    assert result.primary_attempt_id != result.independent_attempt_id
    assert result.primary_attempt_id == owner.envelopes[0][1].attempt_key
    assert result.independent_attempt_id == owner.envelopes[1][1].attempt_key


def test_reuses_current_result_receipts_for_new_attempts() -> None:
    owner = _Owner()
    assert owner.current is not None
    result = execute_local_review(_plan(owner.current), _policy(), owner.effects())
    repeat = _plan(owner.current, primary_id="primary-0002", review_id="review-0002")
    repeated = execute_local_review(repeat, _policy(), owner.effects())

    assert result.disposition is Disposition.AGREEMENT
    assert repeated == result
    assert len(owner.seen) == 2
    assert owner.seal_calls == [Role.PRIMARY, Role.INDEPENDENT]


def test_old_receipt_is_a_miss_under_newly_authorized_version() -> None:
    owner = _Owner()
    assert owner.current is not None
    old_plan = _plan(owner.current)
    assert (
        execute_local_review(old_plan, _policy(), owner.effects()).disposition
        is Disposition.AGREEMENT
    )
    owner.volatile_receipt = next(iter(owner.receipts.values()))
    owner.stale_lookup = True
    current = replace(
        owner.current,
        units=(_unit("claim", "v2", b"component constrained"), owner.current.units[1]),
    )
    owner.current = current

    assert (
        execute_local_review(old_plan, _policy(), owner.effects()).disposition is Disposition.STALE
    )
    assert len(owner.seen) == 2
    result = execute_local_review(_plan(current), _policy(), owner.effects())

    assert result.disposition is Disposition.AGREEMENT
    assert len(owner.seen) == 4
    assert owner.envelopes[0][1].result_key != owner.envelopes[2][1].result_key
    assert owner.envelopes[1][1].result_key != owner.envelopes[3][1].result_key


@pytest.mark.parametrize("when", ["lookup", "invoke"])
def test_current_rights_rechecked_before_using_receipt_or_sealing_output(when: str) -> None:
    owner = _Owner()
    assert owner.current is not None
    plan = _plan(owner.current)
    if when == "lookup":
        assert (
            execute_local_review(plan, _policy(), owner.effects()).disposition
            is Disposition.AGREEMENT
        )
        owner.seen.clear()
        owner.seal_calls.clear()
    owner.revoked = when

    result = execute_local_review(plan, _policy(), owner.effects())

    assert result.disposition is Disposition.STALE
    assert result.primary_attempt_id is None
    assert result.independent_attempt_id is None
    assert len(owner.seen) == (1 if when == "invoke" else 0)
    assert not owner.seal_calls


@pytest.mark.parametrize(
    ("changes", "family", "disposition", "number_invoked"),
    [
        ({"independent_unavailable": True}, "review-family", Disposition.ONE_SIDED, 2),
        ({"quote": "unbound"}, "review-family", Disposition.UNAVAILABLE, 2),
        ({"wrong_provenance": True}, "review-family", Disposition.UNAVAILABLE, 2),
        ({}, "primary-family", Disposition.UNAVAILABLE, 0),
    ],
)
def test_unavailable_or_nonindependent_models_do_not_promote_a_result(
    changes: dict[str, object], family: str, disposition: Disposition, number_invoked: int
) -> None:
    owner = _Owner()
    for name, value in changes.items():
        setattr(owner, name, value)
    assert owner.current is not None

    result = execute_local_review(_plan(owner.current), _policy(family), owner.effects())

    assert result.disposition is disposition
    assert result.needs_escalation
    assert result.independent_attempt_id is None
    assert len(owner.seen) == number_invoked
    assert owner.seal_calls == ([Role.PRIMARY] if disposition is Disposition.ONE_SIDED else [])


def test_rejects_current_owner_mismatch_and_bound_content_mismatch_before_any_inference() -> None:
    owner = _Owner()
    assert owner.current is not None
    plan = _plan(owner.current)
    source = owner.current
    owner.current = replace(source, principal_id="prn_OtherPrincipal")

    assert execute_local_review(plan, _policy(), owner.effects()).disposition is Disposition.STALE
    owner.current = replace(
        source, units=(replace(source.units[0], utf8=b"changed bytes"), source.units[1])
    )
    assert execute_local_review(plan, _policy(), owner.effects()).disposition is Disposition.STALE
    assert not owner.seen
    assert not owner.seal_calls


@pytest.mark.parametrize("invalidate", ["revoked", "deadline"])
def test_denial_or_expiry_never_dispatches(
    invalidate: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _Owner()
    assert owner.current is not None
    plan = _plan(owner.current)
    effects = owner.effects()
    if invalidate == "revoked":
        plan = replace(plan, route=replace(plan.route, authority=Authority.REVOKED))

        def forbidden_read(principal: str, source: SourceScope) -> None:
            pytest.fail(f"policy denial attempted source read: {principal}, {source}")

        effects = replace(effects, read_current_source=forbidden_read)
    else:
        current_time = plan.deadline - 1
        monkeypatch.setattr(local_model_execution, "monotonic", lambda: current_time)

        def slow_lookup(_: ReviewExecution) -> None:
            nonlocal current_time
            current_time = plan.deadline + 1
            return None

        effects = replace(effects, lookup=slow_lookup)

    assert execute_local_review(plan, _policy(), effects).disposition is Disposition.UNAVAILABLE
    assert not owner.seen
    assert not owner.seal_calls


def test_remaining_budget_after_primary_must_fit_a_fresh_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _Owner()
    assert owner.current is not None
    plan = _plan(owner.current)
    current_time = plan.deadline - 1
    monkeypatch.setattr(local_model_execution, "monotonic", lambda: current_time)

    @contextmanager
    def consume_budget(
        execution: ReviewExecution, wire: RoutedJudgeRequest
    ) -> Iterator[RoutedJudgeResult]:
        nonlocal current_time
        with owner.invoke(execution, wire) as output:
            if wire.role is Role.PRIMARY:
                current_time = plan.deadline - 0.005
            yield output

    actual = execute_local_review(plan, _policy(), replace(owner.effects(), invoke=consume_budget))

    assert actual.disposition is Disposition.ONE_SIDED
    assert actual.independent_attempt_id is None
    assert [request.role for request in owner.seen] == [Role.PRIMARY]
    assert owner.seal_calls == [Role.PRIMARY]


def test_distinct_exact_spans_remain_in_the_sealed_role_receipt() -> None:
    owner = _Owner(review_verdict=Verdict.REFUTED)
    assert owner.current is not None
    source = owner.current
    unit = source.units[1]

    def decode(output: Mapping[str, object]) -> CitedVerdict:
        verdict = output["verdict"]
        assert type(verdict) is Verdict
        span = EvidenceCitation("context", unit.identity, 0, 7, "blocked")
        other = EvidenceCitation("context", unit.identity, 11, 21, "inspection")
        return CitedVerdict(
            "claim", verdict, (span, other) if verdict is Verdict.AFFIRMED else (other,)
        )

    effects = replace(owner.effects(), decode=decode)
    actual = execute_local_review(_plan(source), _policy(), effects)

    assert actual.disposition is Disposition.CONFLICT
    primary, independent = owner.receipts.values()
    assert primary.citation_proofs == (
        EvidenceCitationProof("context", unit.identity, 0, 7, _GRANT, VALIDATOR_VERSION),
        EvidenceCitationProof("context", unit.identity, 11, 21, _GRANT, VALIDATOR_VERSION),
    )
    assert independent.citation_proofs == primary.citation_proofs[1:]
    assert primary.attempt.verdicts[0].evidence_refs == {"context"}
    assert independent.attempt.verdicts[0].evidence_refs == {"context"}
    for proof in primary.citation_proofs:
        assert not hasattr(proof, "quote")
        assert not hasattr(proof, "utf8")
        assert "blocked" not in repr(proof)
        assert "inspection" not in repr(proof)
    repeat = _plan(source, primary_id="primary-0002", review_id="review-0002")
    assert execute_local_review(repeat, _policy(), effects) == actual
    assert len(owner.seen) == 2


@pytest.mark.parametrize(
    "alteration",
    [
        "changed_version",
        "changed_locator",
        "changed_hash",
        "changed_source",
        "changed_unit",
        "old_authority",
        "old_validator",
        "wrong_alias",
        "offset_outside_unit",
        "bool_offset",
        "duplicate",
        "too_many",
        "empty",
        "extra_reference",
        "mutable_container",
    ],
)
def test_malformed_or_stale_cached_citation_proof_is_not_reused(alteration: str) -> None:
    owner = _Owner()
    assert owner.current is not None
    source = owner.current
    original = execute_local_review(_plan(source), _policy(), owner.effects())
    assert original.disposition is Disposition.AGREEMENT
    primary_key = owner.envelopes[0][1].result_key
    receipt = owner.receipts[primary_key]
    (proof,) = receipt.citation_proofs
    source_identities = {
        "changed_version": replace(proof.identity, version_id="v0"),
        "changed_locator": replace(proof.identity, locator="line:2"),
        "changed_hash": replace(proof.identity, content_sha256="f" * 64),
        "changed_source": replace(proof.identity, source_id="source:other"),
        "changed_unit": replace(proof.identity, unit_id="unit:other"),
    }
    alternative_unit = source.units[0]
    modified = {
        "old_authority": (replace(proof, authorization_sha256="a" * 64),),
        "old_validator": (replace(proof, validator_version="old"),),
        "wrong_alias": (replace(proof, reference_id="absent"),),
        "offset_outside_unit": (replace(proof, end=999_999),),
        "bool_offset": (replace(proof, start=False),),
        "duplicate": (proof, proof),
        "too_many": (proof,) * 101,
        "empty": (),
        "extra_reference": (
            proof,
            replace(proof, reference_id="claim", identity=alternative_unit.identity),
        ),
        "mutable_container": cast("tuple[EvidenceCitationProof, ...]", [proof]),
    }
    replacement = (
        (replace(proof, identity=source_identities[alteration]),)
        if alteration in source_identities
        else modified[alteration]
    )
    owner.receipts[primary_key] = replace(receipt, citation_proofs=replacement)
    repeat = _plan(source, primary_id="primary-0002", review_id="review-0002")

    current = execute_local_review(repeat, _policy(), owner.effects())

    assert current.disposition is Disposition.AGREEMENT
    assert current.primary_attempt_id != original.primary_attempt_id
    assert current.independent_attempt_id == original.independent_attempt_id
    assert [wire.role for wire in owner.seen] == [Role.PRIMARY, Role.INDEPENDENT, Role.PRIMARY]
    assert owner.receipts[primary_key].citation_proofs == receipt.citation_proofs


def test_unsupported_without_evidence_refs_can_reuse_empty_proof_tuple() -> None:
    owner = _Owner()
    assert owner.current is not None
    source = owner.current

    def unsupported(_: Mapping[str, object]) -> CitedVerdict:
        return CitedVerdict("claim", Verdict.UNSUPPORTED, ())

    effects = replace(owner.effects(), decode=unsupported)
    first = execute_local_review(_plan(source), _policy(), effects)
    repeat = _plan(source, primary_id="primary-0002", review_id="review-0002")

    assert first.disposition is Disposition.UNSUPPORTED
    assert all(receipt.citation_proofs == () for receipt in owner.receipts.values())
    assert execute_local_review(repeat, _policy(), effects) == first
    assert len(owner.seen) == 2
