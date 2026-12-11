"""Verify the optional constraint resolver against private Unix-only PostgreSQL."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import Column, Connection, Engine, MetaData, Table, func, insert, select, update
from sqlalchemy.pool import QueuePool
from sqlalchemy.schema import CreateSchema

from my_pa.application.constraint_semantic_signals import (
    ConstraintReviewBinding,
    ConstraintReviewSeed,
)
from my_pa.application.local_model_execution import (
    CitedVerdict,
    CurrentReviewSource,
    SealedReviewResult,
    execute_local_review,
)
from my_pa.bootstrap.constraint_local_model import (
    ConstraintHostAdmission,
    ConstraintPairGrant,
    ConstraintReviewOwner,
    ConstraintReviewProfile,
    constraint_review_receipt_digest,
    constraint_review_resolver,
)
from my_pa.contracts.local_model import RoutedOutputContract
from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    Capacity,
    ConsumerLimit,
    HostState,
    Lane,
)
from my_pa.domain.modeling.local_model_evidence import EvidenceCitation, EvidenceUnitIdentity
from my_pa.domain.modeling.local_model_policy import ObservedModel, Role, Task
from my_pa.domain.modeling.local_model_reconciliation import Disposition, Verdict
from my_pa.infrastructure.local_model.admitted_ollama import AdmittedOllama
from my_pa.infrastructure.local_model.ollama_controlled import OllamaHostLease
from my_pa.infrastructure.local_model.ollama_host_control import OllamaOwnerControl, ServingHost
from my_pa.infrastructure.persistence.local_model_admission import (
    DrainRecoveryTarget,
    RuntimeDrainKind,
    SqlLocalModelAdmissionBroker,
    VerifiedDrainRecovery,
    _lock_key,
)
from my_pa.infrastructure.persistence.local_model_execution_receipts import (
    _RECEIPTS,
    DomainResultReference,
)
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    constraint_signals,
    project_constraints,
)
from tests.contract.test_local_model_execution import _GRANT, _policy
from tests.database.test_local_model_admission_broker import _WINDOW
from tests.database.test_local_model_admission_broker import broker_engine as broker_engine
from tests.unit.test_local_model_ollama_controlled import (
    _chat_answer,
    _descriptor,
    _Fixture,
    _inventories,
    _Peer,
    _Reply,
    _wire,
    _Writer,
)
from tests.unit.test_local_model_ollama_controlled import fixture_store as fixture_store

pytestmark = pytest.mark.database


def _projection(metadata: MetaData, source: Table, fields: str) -> Table:
    # PostgreSQL fixture uses the exact canonical names, column types and SQL
    # queries, with only fields involved in these scopes and no production DDL.
    return Table(
        source.name,
        metadata,
        *(Column(name, source.c[name].type) for name in fields.split()),
        schema=source.schema,
    )


_METADATA = MetaData()
_MESSAGES = _projection(
    _METADATA,
    communication_messages,
    "message_id principal_id conversation_id search_text search_text_sha256 search_text_version "
    "text_snapshot_id text_record_ordinal source_unavailable identity_conflict",
)
_CONSTRAINTS = _projection(
    _METADATA,
    project_constraints,
    "constraint_id principal_id project_id lifecycle_state description current_update "
    "version current_revision_id",
)
_SIGNALS = _projection(
    _METADATA,
    constraint_signals,
    "signal_id principal_id project_id signal_kind item_kind item_ref state signal_source",
)
_GRANTS = Table(
    "fixture_constraint_local_grants", _METADATA, Column("principal", _MESSAGES.c.principal_id.type)
)
_SEALS = Table(
    "fixture_constraint_local_seals",
    _METADATA,
    Column("result_id", _MESSAGES.c.message_id.type),
    Column("digest", _MESSAGES.c.search_text_sha256.type),
)


@pytest.fixture(scope="module")
def composition_engine(broker_engine: Engine) -> Engine:
    with broker_engine.begin() as connection:
        for schema in {_MESSAGES.schema, _CONSTRAINTS.schema, _SIGNALS.schema} - {None}:
            connection.execute(CreateSchema(str(schema), if_not_exists=True))
        _METADATA.create_all(connection)
        _RECEIPTS.metadata.create_all(connection)
    return broker_engine


def _seed(connection: Connection, name: str) -> ConstraintPairGrant:
    variant = name.replace("-", "")
    principal = f"prn_Fixture{variant}"
    project = f"prj_Fixture{variant}"
    message_id = f"cmsg_Fixture{variant}"
    constraint_id = f"cst_Fixture{variant}"
    snapshot = f"isnap_Fixture{variant}"
    revision = f"crev_Fixture{variant}"
    mail = "Synthetic authorized window"
    digest = hashlib.sha256(mail.encode()).hexdigest()
    metadata = (
        b'{"current_update":"synthetic update","description":"synthetic scope",'
        b'"state":"identified"}'
    )
    pair = ConstraintReviewBinding(
        ConstraintReviewSeed(principal, project, message_id, digest, constraint_id),
        EvidenceUnitIdentity(
            message_id,
            snapshot + ":3:parsed-v1",
            "search-text",
            "communication.search_text",
            digest,
        ),
        EvidenceUnitIdentity(
            constraint_id,
            revision + ":4",
            "status",
            "constraint.description,current_update,lifecycle_state",
            hashlib.sha256(metadata).hexdigest(),
        ),
    )
    connection.execute(
        insert(_MESSAGES).values(
            principal_id=principal,
            message_id=message_id,
            conversation_id="fixture-conversation",
            search_text=mail,
            search_text_sha256=digest,
            search_text_version="parsed-v1",
            text_snapshot_id=snapshot,
            text_record_ordinal=3,
            source_unavailable=False,
            identity_conflict=False,
        )
    )
    connection.execute(
        insert(_CONSTRAINTS).values(
            principal_id=principal,
            constraint_id=constraint_id,
            project_id=project,
            lifecycle_state="identified",
            description="synthetic scope",
            current_update="synthetic update",
            version=4,
            current_revision_id=revision,
        )
    )
    connection.execute(
        insert(_SIGNALS).values(
            principal_id=principal,
            signal_id=f"csg_Fixture{variant}",
            project_id=project,
            signal_kind="match",
            item_kind="communication_message",
            item_ref=message_id,
            state="new",
            signal_source="rule",
        )
    )
    connection.execute(insert(_GRANTS).values(principal=principal))
    return ConstraintPairGrant(pair, _GRANT, Classification.SYNTHETIC_TEST)


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "closed",
        "cross-project",
        "revoked",
        "edited-mail",
        "changed-version",
        "dismissed",
        "revoked-at-release",
        "tampered-seal",
        "writer-substitutes-proof",
        "host-unavailable",
    ],
)
def test_constraint_composition_canonical_scope_and_advisory_receipts(
    scenario: str,
    composition_engine: Engine,
    fixture_store: _Fixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = composition_engine
    with engine.begin() as connection:
        approval = _seed(connection, scenario)
    seed = approval.binding.seed
    peer = _Peer(monkeypatch)
    installed = fixture_store.lease
    reviewer_tag = "reviewfixture:1b"
    reviewer_manifest = fixture_store.manifest.parents[1] / "reviewfixture" / "1b"
    reviewer_manifest.parent.mkdir()
    reviewer_layer = _descriptor(
        installed.model_root, b"independent synthetic weights", "application/vnd.ollama.image.model"
    )
    reviewer_raw = _wire({**fixture_store.content, "layers": [reviewer_layer]})
    reviewer_manifest.write_bytes(reviewer_raw)
    reviewer_digest = hashlib.sha256(reviewer_raw).hexdigest()
    both = {installed.tag: installed.model_digest, reviewer_tag: reviewer_digest}
    for tag, digest in both.items():
        answer = _chat_answer()
        answer["model"] = tag + ":local"
        answer["message"] = {"role": "assistant", "content": '{"affirmed":true}'}
        peer.replies.extend(
            [
                *_inventories(installed.model_digest)[:2],
                _Reply(_wire({"models": [{"model": tag, "name": tag, "digest": digest}]})),
                _Reply(_wire(answer)),
            ]
        )
    monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    host = ServingHost(
        "constraint-" + scenario,
        installed.origin,
        installed.address,
        installed.certificate_sha256,
        installed.model_root,
    )
    old_drain = _Writer.drain

    async def checked_write(writer: _Writer) -> None:
        assert cast(QueuePool, engine.pool).checkedout() == 0
        with engine.begin() as connection:
            assert connection.scalar(
                select(func.pg_try_advisory_xact_lock(_lock_key(host.host_id)))
            )
            assert (
                connection.scalar(
                    select(_MESSAGES.c.message_id)
                    .where(_MESSAGES.c.message_id == seed.message_id)
                    .with_for_update(nowait=True)
                )
                == seed.message_id
            )
            assert (
                connection.scalar(
                    select(_CONSTRAINTS.c.constraint_id)
                    .where(_CONSTRAINTS.c.constraint_id == seed.constraint_id)
                    .with_for_update(nowait=True)
                )
                == seed.constraint_id
            )
            if scenario == "revoked-at-release" and writer.contents.startswith(b"GET /api/tags "):
                connection.execute(_GRANTS.delete().where(_GRANTS.c.principal == seed.principal_id))
        await old_drain(writer)

    monkeypatch.setattr(_Writer, "drain", checked_write)
    pending_drain = False

    @contextmanager
    def protect(
        target: DrainRecoveryTarget,
        origin: str,
        tag: str,
        observed: ObservedModel,
        deadline: float,
        may_have_submitted: Callable[[], bool],
    ) -> Iterator[OllamaHostLease]:
        nonlocal pending_drain
        assert not pending_drain
        assert cast(QueuePool, engine.pool).checkedout() == 0
        assert target.runtime_incarnation_sha256 == installed.incarnation_sha256
        assert both[tag] == observed.digest
        try:
            yield replace(installed, tag=tag, model_digest=observed.digest)
        finally:
            pending_drain = may_have_submitted()

    @contextmanager
    def prove(
        *,
        target: DrainRecoveryTarget,
        recovery_id: str,
        deadline: float,
    ) -> Iterator[VerifiedDrainRecovery]:
        nonlocal pending_drain
        assert pending_drain and monotonic() < deadline
        assert cast(QueuePool, engine.pool).checkedout() == 0
        yield VerifiedDrainRecovery(
            target,
            recovery_id,
            "fixture-operator",
            "e" * 64,
            RuntimeDrainKind.FENCED_ABSENCE,
            monotonic(),
        )
        pending_drain = False

    directory = tmp_path.resolve() / "constraint-host-control"
    directory.mkdir(mode=0o700)
    controller = OllamaOwnerControl(directory, host, protect_runtime=protect, prove_drain=prove)
    controller.initialize()
    broker = SqlLocalModelAdmissionBroker(engine, host_id=host.host_id, window_ms=_WINDOW)
    base = _policy()
    task = Task.SUBSTANTIVE_JUDGMENT
    base_profile = base.profiles[task]
    primary, reviewer = (
        replace(base.allowed_models[tag], tag=new_tag, digest=new_digest)
        for tag, (new_tag, new_digest) in zip(
            (base_profile.primary, base_profile.independent), both.items(), strict=True
        )
        if tag is not None
    )
    policy = replace(
        base,
        incumbent_primary_tag=primary.tag,
        incumbent_primary_digest=primary.digest,
        profiles={task: replace(base_profile, primary=primary.tag, independent=reviewer.tag)},
        allowed_models={model.tag: model for model in (primary, reviewer)},
        observed={tag: ObservedModel(digest, "0.24.0", True) for tag, digest in both.items()},
        qualifications=tuple(
            replace(q, model_digest=primary.digest if q.role is Role.PRIMARY else reviewer.digest)
            for q in base.qualifications
        ),
    )
    output = RoutedOutputContract(
        base_profile.output_contract,
        base_profile.validator,
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"affirmed": {"type": "boolean"}},
            "required": ["affirmed"],
        },
        lambda _wire, answer: answer == {"affirmed": True},
    )
    runner = AdmittedOllama(
        broker,
        controller,
        host,
        policy=policy,
        outputs={base_profile.key: output},
        timeout_s=3,
    )
    results: dict[str, SealedReviewResult] = {}
    tamper = False

    def grant(
        connection: Connection, requested: ConstraintReviewSeed
    ) -> ConstraintPairGrant | None:
        active = connection.scalar(
            select(_GRANTS.c.principal)
            .where(_GRANTS.c.principal == requested.principal_id)
            .with_for_update(read=True, nowait=True)
        )
        return approval if active is not None else None

    def read(
        connection: Connection,
        requested: ConstraintReviewSeed,
        ref: DomainResultReference,
    ) -> SealedReviewResult | None:
        assert requested == seed
        digest = connection.scalar(
            select(_SEALS.c.digest).where(_SEALS.c.result_id == ref.result_id)
        )
        result = results.get(ref.result_id)
        if tamper and result is not None and digest == ref.content_sha256:
            (proof,) = result.citation_proofs
            return replace(result, citation_proofs=(replace(proof, start=1),))
        return result if digest == ref.content_sha256 else None

    def write(
        connection: Connection,
        requested: ConstraintReviewSeed,
        result: SealedReviewResult,
    ) -> DomainResultReference:
        assert connection.in_transaction() and requested == seed
        result_id = "role:" + result.attempt.attempt_id
        if scenario == "writer-substitutes-proof":
            (proof,) = result.citation_proofs
            # Another in-bounds span under the same intent and result key.
            result = replace(result, citation_proofs=(replace(proof, start=1),))
        digest = constraint_review_receipt_digest(result)
        connection.execute(insert(_SEALS).values(result_id=result_id, digest=digest))
        results[result_id] = result
        return DomainResultReference(result_id, digest)

    def decode(source: CurrentReviewSource, result: Mapping[str, object]) -> CitedVerdict:
        assert result == {"affirmed": True}
        return CitedVerdict(
            "constraint",
            Verdict.AFFIRMED,
            (EvidenceCitation("message", source.units[0].identity, 0, 9, "Synthetic"),),
        )

    budget = Capacity(1, 1000, 10, 4096)
    resolve = constraint_review_resolver(
        engine,
        broker,
        runner,
        owner=ConstraintReviewOwner(grant, read, write),
        profile=ConstraintReviewProfile(
            policy,
            base_profile.key,
            output,
            ("p-v1", "Read pair"),
            ("r-v1", "Review pair"),
            "normal-v1",
            "chunk-v1",
            "router-v1",
            decode,
        ),
        admission_policy=AdmissionPolicy(
            "constraint-budget",
            budget,
            Capacity(0, 0, 0, 0),
            2,
            (ConsumerLimit("constraint", Lane.BACKGROUND, budget),),
        ),
        consumer_id="constraint",
        read_host=lambda _request, _deadline: ConstraintHostAdmission(
            installed.incarnation_sha256,
            HostState.UNAVAILABLE if scenario == "host-unavailable" else HostState.READY,
            4096,
            0,
        ),
    )
    plan = resolve(seed, monotonic() + 20)
    assert plan is not None
    with engine.begin() as connection:
        if scenario == "closed":
            connection.execute(
                update(_CONSTRAINTS)
                .where(_CONSTRAINTS.c.constraint_id == seed.constraint_id)
                .values(lifecycle_state="closed")
            )
        elif scenario == "cross-project":
            connection.execute(
                update(_CONSTRAINTS)
                .where(_CONSTRAINTS.c.constraint_id == seed.constraint_id)
                .values(project_id="prj_FixtureOther")
            )
        elif scenario == "changed-version":
            connection.execute(
                update(_CONSTRAINTS)
                .where(_CONSTRAINTS.c.constraint_id == seed.constraint_id)
                .values(version=5)
            )
        elif scenario == "edited-mail":
            connection.execute(
                update(_MESSAGES)
                .where(_MESSAGES.c.message_id == seed.message_id)
                .values(search_text="different bytes")
            )
        elif scenario == "dismissed":
            connection.execute(
                update(_SIGNALS)
                .where(_SIGNALS.c.item_ref == seed.message_id)
                .values(state="dismissed")
            )
        elif scenario == "revoked":
            connection.execute(_GRANTS.delete().where(_GRANTS.c.principal == seed.principal_id))
    outcome = execute_local_review(plan.request, plan.policy, plan.effects)
    submits = [reply for reply in peer.requests if reply.startswith(b"POST ")]
    if scenario in ("success", "tampered-seal"):
        assert outcome.disposition is Disposition.AGREEMENT
        assert len(submits) == len(results) == 2
        with engine.begin() as connection:
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(_RECEIPTS)
                    .where(_RECEIPTS.c.principal_id == seed.principal_id)
                )
                == 2
            )
        second = resolve(seed, monotonic() + 20)
        assert second is not None
        tamper = scenario == "tampered-seal"
        repeated = execute_local_review(second.request, second.policy, second.effects)
        if tamper:
            assert repeated.disposition is Disposition.UNAVAILABLE
        else:
            assert repeated == outcome
        assert len([reply for reply in peer.requests if reply.startswith(b"POST ")]) == 2
    elif scenario == "writer-substitutes-proof":
        assert outcome.disposition is Disposition.UNAVAILABLE
        assert outcome.primary_attempt_id is None and outcome.independent_attempt_id is None
        # The owner writer was reached and returned a digest matching its altered
        # projection. Both its transaction and the generic receipt must roll back.
        assert submits and results
        assert all(result.citation_proofs[0].start == 1 for result in results.values())
        assert pending_drain
        with engine.begin() as connection:
            assert (
                connection.scalar(
                    select(func.count()).select_from(_SEALS).where(_SEALS.c.result_id.in_(results))
                )
                == 0
            )
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(_RECEIPTS)
                    .where(_RECEIPTS.c.principal_id == seed.principal_id)
                )
                == 0
            )
    elif scenario == "host-unavailable":
        assert outcome.disposition is Disposition.UNAVAILABLE
        assert not peer.requests and not results
    else:
        assert outcome.disposition is Disposition.STALE
        assert not submits and not results
        assert resolve(seed, monotonic() + 20) is None
