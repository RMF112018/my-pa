"""Optional material review runs separately from the legacy constraint scan."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from time import monotonic
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import Engine
from tests.contract.test_local_model_execution import (
    _GRANT,
    _SOURCE,
    _Owner,
    _plan,
    _policy,
)
from tests.unit.test_constraint_semantic_signals import (
    DIGEST,
    NOW,
    OPEN,
    PRINCIPAL,
    PROJECT,
    _hits,
    _Index,
    _Model,
    _Row,
    _Session,
    _store,
)

from my_pa.application.constraint_semantic_signals import (
    ConstraintReviewBinding,
    ConstraintReviewPlan,
    ConstraintReviewSeed,
    SemanticSignalBudget,
    SemanticSignalReport,
    SemanticSignalSweep,
)
from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    ReviewExecution,
    SealedReviewResult,
)
from my_pa.bootstrap import local_model as local_model_bootstrap
from my_pa.bootstrap.settings import Settings
from my_pa.contracts.local_model import RoutedJudgeRequest, RoutedJudgeResult
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.modeling.local_model_evidence import (
    AuthorizedEvidenceUnit,
    EvidenceCitation,
    EvidenceUnitIdentity,
)
from my_pa.domain.modeling.local_model_policy import Role, SourceScope
from my_pa.domain.modeling.local_model_reconciliation import Verdict

_MESSAGE = "cmsg_unit00000001"
_OTHER_MESSAGE = "cmsg_unit00000002"
_CONSTRAINT = next(iter(OPEN))
_LEGACY_TEXT = "Synthetic legacy body, not eligible for review"
_OWNER_MESSAGE = b"Owner-authorized message unit"
_OWNER_CONSTRAINT = b"Owner-authorized constraint unit"
_SEED = ConstraintReviewSeed(PRINCIPAL, PROJECT, _MESSAGE, DIGEST, _CONSTRAINT)

type _Resolve = Callable[[ConstraintReviewSeed, float], ConstraintReviewPlan | None]


class _Legacy:
    def __init__(self, *, two_messages: bool = True, participant_only: bool = False) -> None:
        rows = [_Row(_MESSAGE, "Subject")]
        if two_messages:
            rows.append(_Row(_OTHER_MESSAGE, "Second subject"))
        self.store = _store(*rows)
        for row in rows:
            self.store.texts[row.message_id] = (row.subject, _LEGACY_TEXT)
            if participant_only:
                self.store.linked[row.message_id] = []
                self.store.participants[row.message_id] = [PROJECT]
        self.model = _Model(answers=[{"relevant": ["PRMT.02", "XXXX.01"]}, {"relevant": []}])
        self.index = _Index(hits=_hits())
        self.active_transactions = 0
        self.start = monotonic()

    @contextmanager
    def session(self) -> Iterator[_Session]:
        self.active_transactions += 1
        try:
            yield _Session(self.store, self.index)
        finally:
            self.active_transactions -= 1

    def run(
        self, resolver: _Resolve | None = None, *, expire_after_scan: bool = False
    ) -> SemanticSignalReport:
        def clock() -> float:
            return self.start + 6.0 if expire_after_scan and self.store.scans else self.start

        return SemanticSignalSweep(
            session=self.session,
            model=self.model,
            embed_model="vec:1",
            judge_model="judge:1",
            budget=SemanticSignalBudget(max_seconds=5.0),
            clock=lambda: NOW,
            monotonic=clock,
            resolve_constraint_review=resolver,
        ).sweep(PRINCIPAL)

    def parity(self, report: SemanticSignalReport) -> tuple[object, ...]:
        return (
            report,
            tuple(
                json.dumps(asdict(request), sort_keys=True, separators=(",", ":"))
                for request in self.model.requests
            ),
            self.store.scans,
            self.store.upserts,
            self.store.retired,
            self.store.candidate_reads,
            self.index.queried,
            self.model.fresh_probes,
        )


def _evidence(ref: str, source_id: str, version: str, body: bytes) -> AuthorizedEvidenceUnit:
    return AuthorizedEvidenceUnit(
        ref,
        EvidenceUnitIdentity(
            source_id, version, "unit-1", "line:1", hashlib.sha256(body).hexdigest()
        ),
        _GRANT,
        body,
    )


@dataclass
class _Review:
    legacy: _Legacy
    failure: str = ""
    calls: list[tuple[ConstraintReviewSeed, float]] = field(default_factory=list)
    owner: _Owner = field(default_factory=_Owner)
    source_read: bool = False

    def resolve(self, seed: ConstraintReviewSeed, deadline: float) -> ConstraintReviewPlan | None:
        assert self.legacy.active_transactions == 0
        assert len(self.legacy.store.scans) == len(self.legacy.store.rows)
        self.calls.append((seed, deadline))
        if self.failure == "declined":
            return None
        if self.failure == "resolver_failure":
            raise RuntimeError("unredacted owner callback exception")
        message = _evidence("context", seed.message_id, "message-v1", _OWNER_MESSAGE)
        constraint = _evidence("claim", seed.constraint_id, "constraint-v1", _OWNER_CONSTRAINT)
        source = CurrentReviewSource(PRINCIPAL, _GRANT, _SOURCE, (message, constraint))
        binding = ConstraintReviewBinding(seed, message.identity, constraint.identity)
        self.owner.current = source
        effects = replace(
            self.owner.effects(),
            read_current_source=self.current_source,
            lookup=self.lookup,
            invoke=self.invoke,
            seal=self.seal,
            decode=self.decode,
        )

        def current_binding() -> ConstraintReviewBinding | None:
            assert self.legacy.active_transactions == 0
            if self.failure == "stale_scan":
                return replace(binding, seed=replace(seed, scan_digest="1" * 64))
            if self.failure == "foreign_project":
                return replace(binding, seed=replace(seed, project_id="prj_unrelated0001"))
            if self.failure == "unknown_current_binding" or (
                self.failure == "revoked_during_source" and self.source_read
            ):
                return None
            return binding

        return ConstraintReviewPlan(
            binding,
            replace(
                _plan(source),
                principal=Principal(PRINCIPAL, PrincipalKind.OPERATOR, authenticated=True),
                deadline=deadline + 60,
            ),
            _policy(),
            effects,
            current_binding,
        )

    def current_source(
        self, principal: str, source_scope: SourceScope
    ) -> CurrentReviewSource | None:
        assert (principal, source_scope) == (PRINCIPAL, _SOURCE)
        assert self.legacy.active_transactions == 0
        self.source_read = True
        current = self.owner.current
        assert current is not None
        if self.failure == "revoked":
            return None
        message, constraint = current.units
        if self.failure == "changed_message":
            return replace(
                current,
                units=(
                    replace(message, identity=replace(message.identity, version_id="v2")),
                    constraint,
                ),
            )
        if self.failure == "changed_constraint":
            return replace(
                current,
                units=(
                    message,
                    replace(constraint, identity=replace(constraint.identity, version_id="v2")),
                ),
            )
        if self.failure == "changed_locator":
            return replace(
                current,
                units=(
                    message,
                    replace(constraint, identity=replace(constraint.identity, locator="line:2")),
                ),
            )
        if self.failure == "changed_content":
            return replace(
                current, units=(message, replace(constraint, utf8=b"changed exact bytes"))
            )
        return current

    def lookup(self, execution: ReviewExecution) -> SealedReviewResult | None:
        return self.owner.receipts.get(execution.keys.result_key)

    @contextmanager
    def invoke(
        self, execution: ReviewExecution, request: RoutedJudgeRequest
    ) -> Iterator[RoutedJudgeResult]:
        assert self.legacy.active_transactions == 0
        assert len(self.legacy.store.scans) == len(self.legacy.store.rows)
        if self.failure == "invoke_failure":
            raise RuntimeError("unredacted runtime exception")
        if self.failure:
            pytest.fail("unverified evidence reached model admission")
        with self.owner.invoke(execution, request) as result:
            yield result

    def seal(self, execution: ReviewExecution, result: SealedReviewResult) -> bool:
        assert self.legacy.active_transactions == 0
        return self.owner.seal(execution, result)

    def decode(self, output: Mapping[str, object]) -> CitedVerdict:
        assert self.owner.current is not None
        message = self.owner.current.units[0]
        verdict = output["verdict"]
        assert type(verdict) is Verdict
        return CitedVerdict(
            "claim", verdict, (EvidenceCitation("context", message.identity, 0, 5, "Owner"),)
        )


def test_bootstrap_uses_owner_review_only_when_explicitly_supplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        database_url="postgresql+psycopg://fixture@db.invalid/my_pa",
        local_model_embed_model="vec:1",
        local_model_judge_model="judge:1",
        constraint_semantic_signals_max_seconds=10,
    )

    def run(legacy: _Legacy, resolver: _Resolve | None = None) -> SemanticSignalReport:
        engine = cast(Engine, SimpleNamespace(begin=legacy.session))
        monkeypatch.setattr(local_model_bootstrap, "local_model", lambda _settings: legacy.model)
        monkeypatch.setattr(local_model_bootstrap, "_SemanticSession", lambda session: session)
        if resolver is None:
            sweep = local_model_bootstrap.semantic_signal_sweep(settings, engine)
        else:
            sweep = local_model_bootstrap.semantic_signal_sweep(
                settings, engine, resolve_constraint_review=resolver
            )
        monkeypatch.setattr(sweep, "_clock", lambda: NOW)
        monkeypatch.setattr(sweep, "_monotonic", lambda: legacy.start)
        return sweep.sweep(PRINCIPAL)

    baseline = _Legacy()
    baseline_report = run(baseline)

    legacy = _Legacy()
    review = _Review(legacy)
    report = run(legacy, review.resolve)

    assert legacy.parity(report) == baseline.parity(baseline_report)
    assert report.prompt_version == "csig-judge-v2.1"
    assert review.calls == [(_SEED, legacy.start + 10.0)]
    assert review.owner.seal_calls == [Role.PRIMARY, Role.INDEPENDENT]
    assert all(request.deadline == legacy.start + 10.0 for request in review.owner.seen)


def test_default_parity_and_owner_advisory_on_one_pair_after_all_legacy_writes() -> None:
    baseline = _Legacy()
    baseline_report = baseline.run()
    legacy = _Legacy()
    review = _Review(legacy)
    report = legacy.run(review.resolve)

    assert legacy.parity(report) == baseline.parity(baseline_report)
    assert report.prompt_version == "csig-judge-v2.1"
    assert review.calls == [(_SEED, legacy.start + 5.0)]
    primary, independent = review.owner.seen
    assert (primary.role, independent.role) == (Role.PRIMARY, Role.INDEPENDENT)
    assert primary.deadline == independent.deadline == legacy.start + 5.0
    assert (
        json.loads(primary.user)
        == json.loads(independent.user)
        == {
            "claim_reference": "claim",
            "evidence": [
                {"reference": "context", "text": _OWNER_MESSAGE.decode()},
                {"reference": "claim", "text": _OWNER_CONSTRAINT.decode()},
            ],
        }
    )
    assert _LEGACY_TEXT in legacy.model.requests[0].user
    assert "PRMT.02" in legacy.model.requests[0].user
    for request in review.owner.seen:
        assert _LEGACY_TEXT not in request.user
        assert "PRMT.02" not in request.user
        assert "private-result-token" not in request.user + request.system
    assert review.owner.seal_calls == [Role.PRIMARY, Role.INDEPENDENT]
    assert all(len(receipt.citation_proofs) == 1 for receipt in review.owner.receipts.values())
    assert legacy.store.upserts[0]["constraint_id"] != _CONSTRAINT


@pytest.mark.parametrize(
    "failure",
    [
        "declined",
        "resolver_failure",
        "stale_scan",
        "foreign_project",
        "unknown_current_binding",
        "revoked_during_source",
        "revoked",
        "changed_message",
        "changed_constraint",
        "changed_locator",
        "changed_content",
        "invoke_failure",
    ],
)
def test_owner_denial_or_optional_failure_does_not_change_legacy_effects(failure: str) -> None:
    baseline = _Legacy()
    baseline_report = baseline.run()
    legacy = _Legacy()
    review = _Review(legacy, failure=failure)

    report = legacy.run(review.resolve)

    assert legacy.parity(report) == baseline.parity(baseline_report)
    assert len(review.calls) == 1
    assert not review.owner.seen and not review.owner.seal_calls
    assert "unredacted" not in repr(report)


@pytest.mark.parametrize("ineligible", ["deadline", "participant_only"])
def test_no_optional_owner_read_for_expired_or_participant_only_candidate(ineligible: str) -> None:
    legacy = _Legacy(two_messages=False, participant_only=ineligible == "participant_only")

    def unexpected(_seed: ConstraintReviewSeed, _deadline: float) -> None:
        pytest.fail("no eligible optional review seed")

    report = legacy.run(unexpected, expire_after_scan=ineligible == "deadline")

    assert report.counts["messages_judged"] == 1
    assert len(legacy.store.scans) == 1
