"""WP-ELR-3c: the apply pass for accepted `bind_constraint_party` proposals.

The rules (`binding_check`): a void or missing Constraint, a missing slot, a slot
already bound or otherwise resolved, wording that no longer hashes to the
evidence, an entity no longer active: each is one closed stale reason, and only a
slot passing all of them is replaced. The pass: an applied binding goes through
`ConstraintManagementService.update` (version-checked, keyed, system actor,
`entity_proposals.apply` Record Event); a stale one writes nothing to the
Constraint and closes the proposal; a receipt under the key is `already_applied`;
the budget defers the rest; a failure is one count. The step and the CLI: off
unless `MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED`, on their own lock.

Every name and label here is invented.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final

import apps.worker as worker
import pytest

import my_pa.bootstrap.entity_proposals as cli
from my_pa.application.entity_proposal_apply import ApplyReport, ConstraintPartyApplyPass
from my_pa.bootstrap.entity_proposals import (
    ENTITY_PROPOSAL_APPLY_LOCK_KEY,
    ENTITY_PROPOSALS_LOCK_KEY,
)
from my_pa.bootstrap.settings import Settings
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintOrigin,
    ProjectConstraint,
)
from my_pa.domain.project_controls.history import (
    ConstraintHistoryEntry,
    ConstraintMutationActor,
    ConstraintMutationOutcome,
)
from my_pa.domain.project_controls.party import PartyKind, PartyRef
from my_pa.domain.project_controls.revision import ConstraintRevision
from my_pa.domain.record_events import RecordEventDraft
from my_pa.domain.search.entity_proposal_apply import (
    APPLY_COUNTS,
    TRANSIENT_ATTEMPT_CAP,
    AcceptedBinding,
    PartySlot,
    PendingBindings,
    StaleReason,
    apply_key,
    binding_check,
    stale_reason_text,
)
from my_pa.domain.search.entity_proposals import party_evidence
from tests.conftest import FakeRecordEventStager

PRINCIPAL: Final = "prn_proposalapply001"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"
T0: Final = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
NOW: Final = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
CONSTRAINT: Final = "cst_applyconstraint1"
JO: Final = "ent_josample000001"
OTHER: Final = "ent_someoneelse0001"
PROPOSAL: Final = "eprp_applyproposal01"
SLOT_BIC_0: Final = "cpty_applybic0000000"
SLOT_RESP_0: Final = "cpty_applyresp000000"
SLOT_RESP_1: Final = "cpty_applyresp000001"


def _constraint(
    *responsible: PartyRef,
    state: ConstraintLifecycleState = ConstraintLifecycleState.IN_PROGRESS,
    version: int = 3,
) -> ProjectConstraint:
    return ProjectConstraint(
        constraint_id=CONSTRAINT,
        principal_id=PRINCIPAL,
        lifecycle_state=state,
        origin=ConstraintOrigin.PRODUCT,
        created_at=T0,
        updated_at=T0,
        version=version,
        constraint_code="1.01" if state is not ConstraintLifecycleState.DRAFT else None,
        published_at=T0 if state is not ConstraintLifecycleState.DRAFT else None,
        bic=(PartyRef(PartyKind.PRINCIPAL),),
        responsible=responsible,
        voided_date=T0.date() if state is ConstraintLifecycleState.VOID else None,
        void_reason="synthetic" if state is ConstraintLifecycleState.VOID else None,
    )


SLOTS: Final = [
    PartySlot(SLOT_BIC_0, "bic", 0),
    PartySlot(SLOT_RESP_0, "responsible", 0),
    PartySlot(SLOT_RESP_1, "responsible", 1),
]


def _binding(
    slot: str = SLOT_RESP_1, label: str = "Jo Sample", entity_id: str = JO
) -> AcceptedBinding:
    return AcceptedBinding(PROPOSAL, CONSTRAINT, slot, entity_id, party_evidence(label))


def _unresolved(label: str) -> PartyRef:
    return PartyRef(PartyKind.UNRESOLVED, label=label)


GOOD: Final = (_unresolved("Somebody Else"), _unresolved("Jo Sample"))


# --- the rules ------------------------------------------------------------------


def test_a_slot_passing_every_check_is_replaced() -> None:
    check = binding_check(_constraint(*GOOD), SLOTS, _binding(), lambda: True)
    assert check.stale is None
    assert (check.role, check.index) == ("responsible", 1)
    assert check.party == _unresolved("Jo Sample")


def test_the_evidence_is_the_label_rule_digest_and_ignores_case_and_spacing() -> None:
    assert party_evidence("Jo Sample") == party_evidence("  jo   SAMPLE ")
    assert party_evidence("Jo Sample") != party_evidence("Jo Sampleson")


@pytest.mark.parametrize(
    ("constraint", "binding", "active", "reason"),
    [
        (None, _binding(), True, StaleReason.CONSTRAINT_MISSING),
        (
            _constraint(*GOOD, state=ConstraintLifecycleState.VOID),
            _binding(),
            True,
            StaleReason.CONSTRAINT_VOID,
        ),
        (
            _constraint(*GOOD),
            _binding(slot="cpty_nosuchslot00000"),
            True,
            StaleReason.PARTY_MISSING,
        ),
        (_constraint(GOOD[0]), _binding(), True, StaleReason.PARTY_MISSING),
        (
            _constraint(GOOD[0], PartyRef(PartyKind.ENTITY, entity_id=JO, label="Jo Sample")),
            _binding(),
            True,
            StaleReason.PARTY_ALREADY_BOUND,
        ),
        (
            _constraint(GOOD[0], PartyRef(PartyKind.ENTITY, entity_id=OTHER)),
            _binding(),
            True,
            StaleReason.PARTY_RESOLVED,
        ),
        (
            _constraint(GOOD[0], PartyRef(PartyKind.PRINCIPAL)),
            _binding(),
            True,
            StaleReason.PARTY_RESOLVED,
        ),
        (
            _constraint(GOOD[0], _unresolved("Jo Sampleson")),
            _binding(),
            True,
            StaleReason.LABEL_CHANGED,
        ),
        (_constraint(*GOOD), _binding(), False, StaleReason.ENTITY_UNAVAILABLE),
    ],
)
def test_each_failed_precondition_is_one_closed_stale_reason(
    constraint: ProjectConstraint | None,
    binding: AcceptedBinding,
    active: bool,
    reason: StaleReason,
) -> None:
    check = binding_check(constraint, SLOTS, binding, lambda: active)
    assert check.stale is reason
    assert check.party is None


def test_the_stale_vocabulary_is_closed_and_bounded() -> None:
    assert stale_reason_text(StaleReason.LABEL_CHANGED) == "apply_stale:label_changed"
    assert {f"stale_{reason.value}" for reason in StaleReason} <= set(APPLY_COUNTS)
    assert all(len(stale_reason_text(reason)) <= 64 for reason in StaleReason)
    assert apply_key(PROPOSAL) == f"entity-proposal-apply-{PROPOSAL}"


# --- the pass, over fakes --------------------------------------------------------


@dataclass
class _World:
    constraint: ProjectConstraint | None
    accepted: dict[str, bool] = field(default_factory=lambda: {PROPOSAL: True})
    pending: list[AcceptedBinding] = field(default_factory=lambda: [_binding()])
    active: bool = True
    history: list[ConstraintHistoryEntry] = field(default_factory=list)
    revisions: list[ConstraintRevision] = field(default_factory=list)
    invalidated: dict[str, str] = field(default_factory=dict)
    events: list[RecordEventDraft] = field(default_factory=list)
    fail_list: bool = False
    fail_update: bool = False
    #: Proposals whose transaction always fails transiently (an unexpected error).
    broken: frozenset[str] = frozenset()
    corrected_missing: int = 0


class _Constraints:
    def __init__(self, world: _World) -> None:
        self._world = world

    def get_for_update(self, principal_id: str, constraint_id: str) -> ProjectConstraint | None:
        assert principal_id == PRINCIPAL
        return self._world.constraint

    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> ConstraintHistoryEntry | None:
        return next((e for e in self._world.history if e.idempotency_key == idempotency_key), None)

    def entity_labels(self, principal_id: str, entity_ids: Collection[str]) -> Mapping[str, str]:
        return {entity_id: "Jo Sample" for entity_id in entity_ids if self._world.active}

    def update_constraint(
        self, principal_id: str, constraint: ProjectConstraint, *, current_revision_id: str
    ) -> None:
        if self._world.fail_update:
            raise RuntimeError("synthetic failure")
        self._world.constraint = constraint

    def insert_history(self, principal_id: str, entry: ConstraintHistoryEntry) -> None:
        self._world.history.append(entry)

    def insert_revision(self, principal_id: str, revision: ConstraintRevision) -> None:
        self._world.revisions.append(revision)


class _Bindings:
    def __init__(self, world: _World) -> None:
        self._world = world

    def accepted_unapplied(self, principal_id: str) -> PendingBindings:
        if self._world.fail_list:
            raise RuntimeError("synthetic failure")
        return PendingBindings(tuple(self._world.pending), self._world.corrected_missing)

    def lock_accepted(self, principal_id: str, proposal_id: str) -> bool:
        if proposal_id in self._world.broken:
            raise RuntimeError("synthetic transient failure")
        return self._world.accepted.get(proposal_id, True)

    def party_slots(self, principal_id: str, constraint_id: str) -> list[PartySlot]:
        return list(SLOTS)

    def entity_active(self, principal_id: str, entity_id: str) -> bool:
        return self._world.active

    def invalidate_accepted(self, principal_id: str, proposal_id: str, *, reason: str) -> bool:
        if not self._world.accepted.get(proposal_id):
            return False
        self._world.accepted[proposal_id] = False
        self._world.invalidated[proposal_id] = reason
        return True


class _Work:
    def __init__(self, world: _World) -> None:
        self.constraints = _Constraints(world)
        self.bindings = _Bindings(world)
        self.projects: Any = None
        self.record_events = FakeRecordEventStager(world.events)


def _sessions(world: _World) -> Any:  # noqa: ANN401 - a fake session factory
    @contextmanager
    def session() -> Iterator[_Work]:
        snapshot = (world.constraint, list(world.history), list(world.revisions))
        work = _Work(world)
        try:
            yield work
        except BaseException:
            world.constraint, world.history, world.revisions = snapshot
            work.record_events.settle(committed=False)
            raise
        work.record_events.settle(committed=True)

    return session


def _pass(world: _World, max_per_pass: int = 50) -> ConstraintPartyApplyPass:
    return ConstraintPartyApplyPass(
        sessions=_sessions(world), max_per_pass=max_per_pass, clock=lambda: NOW
    )


def _run(
    world: _World, max_per_pass: int = 50, apply: ConstraintPartyApplyPass | None = None
) -> dict[str, int]:
    report = (apply or _pass(world, max_per_pass)).apply_accepted(PRINCIPAL)
    assert set(report.counts) == set(APPLY_COUNTS)
    return {name: n for name, n in report.counts.items() if n}


def test_an_accepted_binding_is_applied_through_constraint_management() -> None:
    world = _World(_constraint(*GOOD))
    assert _run(world) == {"accepted_unapplied": 1, "applied": 1}
    assert world.constraint is not None
    assert world.constraint.version == 4
    assert world.constraint.responsible == (
        GOOD[0],
        PartyRef(PartyKind.ENTITY, entity_id=JO, label="Jo Sample"),
    )
    assert world.constraint.bic == (PartyRef(PartyKind.PRINCIPAL),)
    [receipt] = world.history
    assert receipt.outcome is ConstraintMutationOutcome.APPLIED
    assert receipt.actor is ConstraintMutationActor.SYSTEM
    assert receipt.idempotency_key == apply_key(PROPOSAL)
    assert (receipt.before_version, receipt.after_version) == (3, 4)
    assert len(world.revisions) == 1
    [event] = world.events
    assert event.source_capability == "entity_proposals.apply"
    assert event.changed_fields == ("responsible",)
    assert world.invalidated == {}


def test_a_second_apply_is_a_no_op() -> None:
    world = _World(_constraint(*GOOD))
    _run(world)
    after = world.constraint
    assert _run(world) == {"accepted_unapplied": 1, "already_applied": 1}
    assert world.constraint == after
    assert len(world.history) == len(world.events) == 1


def test_a_stale_binding_applies_nothing_and_closes_the_proposal() -> None:
    before = _constraint(GOOD[0], _unresolved("Jo Sampleson"))
    world = _World(before)
    assert _run(world) == {"accepted_unapplied": 1, "stale_label_changed": 1}
    assert world.constraint == before
    assert world.history == [] and world.revisions == [] and world.events == []
    assert world.invalidated == {PROPOSAL: "apply_stale:label_changed"}


def test_a_retired_entity_is_not_applied() -> None:
    world = _World(_constraint(*GOOD), active=False)
    assert _run(world) == {"accepted_unapplied": 1, "stale_entity_unavailable": 1}
    assert world.history == []


def test_a_proposal_no_longer_accepted_is_left_alone() -> None:
    world = _World(_constraint(*GOOD), accepted={PROPOSAL: False})
    assert _run(world) == {"accepted_unapplied": 1, "not_accepted": 1}
    assert world.history == [] and world.invalidated == {}


def test_a_failed_write_rolls_back_and_is_one_count() -> None:
    before = _constraint(*GOOD)
    world = _World(before, fail_update=True)
    assert _run(world) == {"accepted_unapplied": 1, "apply_failed": 1}
    assert world.constraint == before
    assert world.history == [] and world.events == []


def test_a_failed_listing_is_one_count() -> None:
    assert _run(_World(_constraint(*GOOD), fail_list=True)) == {"lookup_failed": 1}


def test_the_budget_defers_the_rest() -> None:
    second = replace(_binding(slot=SLOT_RESP_0, label="Somebody Else"), proposal_id="eprp_x2")
    world = _World(_constraint(*GOOD), pending=[_binding(), second])
    assert _run(world, max_per_pass=1) == {"accepted_unapplied": 2, "applied": 1, "deferred": 1}


# --- the step and the CLI --------------------------------------------------------


def _settings(**values: object) -> Settings:
    return Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_the_apply_switch_defaults_off_and_composes_nothing() -> None:
    assert Settings.model_fields["entity_proposals_apply_enabled"].default is False
    assert worker.entity_proposal_apply_steps(_settings(), None, PRINCIPAL) == []  # type: ignore[arg-type]
    # The proposal step's own switch does not turn the apply on.
    on = _settings(entity_proposals_enabled=True)
    assert worker.entity_proposal_apply_steps(on, None, PRINCIPAL) == []  # type: ignore[arg-type]


def test_the_apply_step_runs_on_its_own_switch_and_lock() -> None:
    on = _settings(entity_proposals_apply_enabled=True, entity_proposals_interval_seconds=1800)
    [step] = worker.entity_proposal_apply_steps(on, None, PRINCIPAL)  # type: ignore[arg-type]
    assert step.name == "entity_proposal_apply"
    assert step.lock_key == ENTITY_PROPOSAL_APPLY_LOCK_KEY != ENTITY_PROPOSALS_LOCK_KEY
    assert step.interval_seconds == 1800


class _Apply:
    def __init__(self, report: ApplyReport | None) -> None:
        self._report = report

    def apply_accepted(self, principal_id: str) -> ApplyReport:
        if self._report is None:
            raise RuntimeError("synthetic failure")
        return self._report


def test_a_step_run_logs_one_counts_only_line_and_never_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ok = _Apply(ApplyReport({"applied": 2, "accepted_unapplied": 2}))
    assert worker._run_entity_proposal_apply(ok, PRINCIPAL) is True  # type: ignore[arg-type]
    assert worker._run_entity_proposal_apply(_Apply(None), PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {"event": "entity_proposal_apply.run", "counts": {"accepted_unapplied": 2, "applied": 2}},
        {"event": "entity_proposal_apply.run", "counts": {"run_failed": 1}},
    ]


def test_the_cli_apply_refuses_while_the_switch_is_off(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda: _settings())

    def apply_pass(*args: object, **kwargs: object) -> object:
        raise AssertionError("no apply while the switch is off")

    monkeypatch.setattr(cli, "create_database_engine", lambda *a, **k: _Engine())
    monkeypatch.setattr(cli, "entity_proposal_apply_pass", apply_pass)
    assert cli.main(["apply"]) == 1
    assert _lines(capsys) == [{"refused": "apply_disabled"}]


class _Engine:
    def dispose(self) -> None:
        return None


# --- failures never block the queue (review findings 1 and 2) --------------------


def test_a_missing_correction_is_counted_and_nothing_is_attempted() -> None:
    world = _World(_constraint(*GOOD), pending=[], corrected_missing=2)
    assert _run(world) == {"corrected_payload_missing": 2}
    assert world.history == []


def test_a_deterministic_refusal_closes_the_proposal_and_is_never_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Constraint Management refuses the entity (not in the partition) although the
    # binding store saw it active: `ConstraintPartyError`, raised before any write.
    world = _World(_constraint(*GOOD))
    monkeypatch.setattr(_Constraints, "entity_labels", lambda self, principal_id, ids: {})
    assert _run(world) == {"accepted_unapplied": 1, "apply_refused": 1}
    assert world.invalidated == {PROPOSAL: "apply_refused:constraint_party_entity_unavailable"}
    assert world.history == [] and world.events == []


def _many_broken(n: int) -> tuple[_World, list[AcceptedBinding]]:
    broken = [replace(_binding(), proposal_id=f"eprp_broken{index:08d}") for index in range(n)]
    good = replace(_binding(), proposal_id="eprp_goodone000001")
    world = _World(
        _constraint(*GOOD),
        pending=[*broken, good],  # the broken ones are older: listed first
        broken=frozenset(b.proposal_id for b in broken),
    )
    return world, broken


def test_permanently_failing_rows_never_starve_a_good_one() -> None:
    world, _ = _many_broken(60)
    apply = _pass(world, max_per_pass=50)
    first = _run(world, apply=apply)
    assert first == {"accepted_unapplied": 61, "apply_failed": 50, "deferred": 11}
    # Failed rows rotate behind the unattempted ones: the good row goes first.
    second = _run(world, apply=apply)
    assert second["applied"] == 1
    assert world.constraint is not None and world.constraint.version == 4


def test_a_row_that_keeps_failing_is_quarantined_and_spends_no_budget() -> None:
    world, broken = _many_broken(1)
    world.pending = broken
    apply = _pass(world)
    for _ in range(TRANSIENT_ATTEMPT_CAP):
        assert _run(world, apply=apply) == {"accepted_unapplied": 1, "apply_failed": 1}
    assert _run(world, apply=apply) == {"accepted_unapplied": 1, "quarantined": 1}
