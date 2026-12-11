"""WP-ELR-3c: applying accepted `bind_constraint_party` proposals against a live server.

The `database` tier, on a disposable head-migrated clone. What only a database can
show: that an accepted proposal binds its party through Constraint Management
(the party row becomes an `entity` party, the Constraint's version moves once
with a revision, an `applied` receipt under the apply key and one `updated`
Record Event from `entity_proposals.apply`), and that the sibling slots keep
their identities; that a second pass changes nothing; that a stale label, a
retired entity or a void Constraint applies nothing and closes the proposal with
its closed reason; that a rejected proposal is never applied; that with the
switch off accepting stays intent only; and that one Principal's pass never
reaches another's proposals.

Every name and label here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from sqlalchemy import Connection, Engine, insert, select, text, update
from sqlalchemy.exc import OperationalError

from my_pa.application.entity_governance import EntityProposalReviewService
from my_pa.application.entity_proposal_apply import ConstraintPartyApplyPass
from my_pa.application.entity_proposals import EntityProposalPass, EntityProposalSettings
from my_pa.bootstrap.entity_proposals import (
    coverage_lines,
    entity_proposal_apply_sessions,
    entity_proposal_sessions,
)
from my_pa.contracts.ports import ReviewDecisionRequest
from my_pa.domain.capture.review import CorrectionPatch, Disposition
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintOrigin,
    ConstraintRecordQuality,
)
from my_pa.domain.search.entity_proposal_apply import apply_key
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.constraints import _party_assignment_id
from my_pa.infrastructure.persistence.entity import SqlEntityRepository
from my_pa.infrastructure.persistence.entity_proposals import (
    SqlConstraintPartyBindingStore,
    SqlEntityProposalStore,
)
from my_pa.infrastructure.persistence.tables import (
    entities,
    entity_proposal_review_decisions,
    entity_proposals,
    project_constraint_history,
    project_constraint_parties,
    project_constraint_revisions,
    project_constraints,
    projects,
    record_events,
)
from my_pa.infrastructure.persistence.unit_of_work import _Reviews

pytestmark = pytest.mark.database

P: Final = "prn_proposalapply01"
OTHER: Final = "prn_proposalapply02"
T0: Final = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
NOW: Final = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def _entity(engine: Engine, name: str, *, kind: str = "person", principal: str = P) -> str:
    entity_id = issue_identifier(IdKind.ENTITY)
    with engine.begin() as connection:
        connection.execute(
            insert(entities).values(
                entity_id=entity_id,
                principal_id=principal,
                entity_type=kind,
                canonical_name=name.lower(),
                display_name=name,
            )
        )
    return entity_id


def _constraint(engine: Engine, parties: list[tuple[str, str]], *, principal: str = P) -> str:
    """An in-progress Constraint whose `(role, label)` parties are all unresolved.

    Slot identities are derived exactly as the Constraint repository derives them,
    so a rewrite through Constraint Management keeps every slot's identity.
    """
    constraint_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
    project_id = f"prj_apply{principal[-2:]}project"
    with engine.begin() as connection:
        if (
            connection.execute(
                select(projects.c.project_id).where(projects.c.project_id == project_id)
            ).first()
            is None
        ):
            connection.execute(
                insert(projects).values(
                    project_id=project_id,
                    principal_id=principal,
                    name="Synthetic project",
                    state="active",
                    participants=[],
                    opened_at=T0,
                    created_at=T0,
                    updated_at=T0,
                )
            )
        connection.execute(
            insert(project_constraints).values(
                constraint_id=constraint_id,
                principal_id=principal,
                project_id=project_id,
                constraint_code=f"7.{constraint_id[-6:]}",
                description="Synthetic constraint",
                lifecycle_state=ConstraintLifecycleState.IN_PROGRESS.value,
                origin=ConstraintOrigin.LEGACY_WORKBOOK_IMPORT.value,
                record_quality=ConstraintRecordQuality.LEGACY_INCOMPLETE.value,
                published_at=T0,
                version=1,
                created_at=T0,
                updated_at=T0,
            )
        )
        ordinals: dict[str, int] = {}
        for role, label in parties:
            ordinal = ordinals.get(role, 0)
            ordinals[role] = ordinal + 1
            connection.execute(
                insert(project_constraint_parties).values(
                    party_assignment_id=_party_assignment_id(constraint_id, role, ordinal),
                    principal_id=principal,
                    constraint_id=constraint_id,
                    role=role,
                    ordinal=ordinal,
                    party_kind="unresolved",
                    display_label=label,
                    original_label=label,
                    created_at=T0,
                    updated_at=T0,
                )
            )
    return constraint_id


def _reviews(connection: Connection) -> _Reviews:
    return _Reviews(
        connection, relationship_memory_enabled=False, relationship_intelligence_enabled=True
    )


def _file(engine: Engine, principal: str = P) -> None:
    EntityProposalPass(
        sessions=entity_proposal_sessions(engine),
        settings=EntityProposalSettings(),
        clock=lambda: NOW,
    ).run(principal)


def _apply(engine: Engine, principal: str = P) -> dict[str, int]:
    report = ConstraintPartyApplyPass(
        sessions=entity_proposal_apply_sessions(engine), clock=lambda: NOW
    ).apply_accepted(principal)
    return {name: n for name, n in report.counts.items() if n}


def _proposal(engine: Engine, entity_id: str) -> dict[str, object]:
    with engine.connect() as connection:
        rows = [
            dict(row._mapping)
            for row in connection.execute(select(entity_proposals))
            if row.payload.get("entity_id") == entity_id
        ]
    [row] = rows
    return row


def _decide(
    engine: Engine,
    entity_id: str,
    disposition: Disposition,
    principal: str = P,
    correction: dict[str, str] | None = None,
) -> None:
    case = str(_proposal(engine, entity_id)["review_case_id"])
    with engine.begin() as connection:
        EntityProposalReviewService(SqlEntityRepository(connection), _reviews(connection)).decide(
            ReviewDecisionRequest(
                review_case_id=case,
                expected_review_version=0,
                disposition=disposition,
                principal_id=principal,
                correlation_id=issue_identifier(IdKind.CORRELATION),
                audit_id=issue_identifier(IdKind.AUDIT),
                policy_version="policy-v1",
                decided_at=NOW + timedelta(hours=1),
                reason="not this one" if disposition is Disposition.REJECT else None,
                correction_patch=None if correction is None else CorrectionPatch.of(correction),
            ),
            decided_by="me",
        )


def _parties(engine: Engine, constraint_id: str) -> list[tuple[object, ...]]:
    p = project_constraint_parties
    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                select(
                    p.c.party_assignment_id,
                    p.c.role,
                    p.c.ordinal,
                    p.c.party_kind,
                    p.c.entity_id,
                    p.c.display_label,
                )
                .where(p.c.constraint_id == constraint_id)
                .order_by(p.c.role, p.c.ordinal)
            )
        ]


def _version(engine: Engine, constraint_id: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                select(project_constraints.c.version).where(
                    project_constraints.c.constraint_id == constraint_id
                )
            ).scalar_one()
        )


def _snapshot(engine: Engine) -> tuple[object, ...]:
    with engine.connect() as connection:
        return tuple(
            tuple(sorted(tuple(row) for row in connection.execute(select(table))))
            for table in (
                project_constraints,
                project_constraint_parties,
                project_constraint_history,
                project_constraint_revisions,
                record_events,
            )
        )


@pytest.fixture
def world(migrated_engine: Engine) -> Iterator[dict[str, str]]:
    """Jo (person) and Example Glazing Co. (organization), each named by one
    unresolved party of one live Constraint, both proposals filed."""
    engine = migrated_engine
    jo = _entity(engine, "Jo Sample")
    glazing = _entity(engine, "Example Glazing Co.", kind="organization")
    live = _constraint(
        engine,
        [
            ("bic", "Example Glazing Co"),
            ("responsible", "Somebody Unknown"),
            ("responsible", "Jo Sample"),
        ],
    )
    _file(engine)
    yield {"jo": jo, "glazing": glazing, "live": live}


def test_an_accepted_binding_is_applied_through_constraint_management(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    engine, w = migrated_engine, world
    before = _parties(engine, w["live"])
    _decide(engine, w["jo"], Disposition.ACCEPT)
    proposal_id = str(_proposal(engine, w["jo"])["proposal_id"])

    assert _apply(engine) == {"accepted_unapplied": 1, "applied": 1}

    after = _parties(engine, w["live"])
    # Every slot keeps its identity; only Jo's slot moved, to an entity party
    # that keeps the preserved wording as its label.
    assert [row[:3] for row in after] == [row[:3] for row in before]
    assert after[2][3:] == ("entity", w["jo"], "Jo Sample")
    assert after[:2] == before[:2]
    assert _version(engine, w["live"]) == 2
    h = project_constraint_history
    with engine.connect() as connection:
        [receipt] = connection.execute(select(h).where(h.c.constraint_id == w["live"])).mappings()
        [event] = connection.execute(
            select(record_events).where(record_events.c.record_id == w["live"])
        ).mappings()
        revisions = connection.execute(
            select(project_constraint_revisions).where(
                project_constraint_revisions.c.constraint_id == w["live"]
            )
        ).all()
    assert receipt["outcome"] == "applied"
    assert receipt["actor"] == "system"
    assert receipt["operation"] == "update"
    assert receipt["idempotency_key"] == apply_key(proposal_id)
    assert (receipt["before_version"], receipt["after_version"]) == (1, 2)
    assert len(revisions) == 1
    assert event["source_capability"] == "entity_proposals.apply"
    assert event["event_kind"] == "updated"
    assert list(event["changed_fields"]) == ["responsible"]
    # The proposal stays accepted: the applied marker is the receipt.
    assert _proposal(engine, w["jo"])["state"] == "accepted"

    # The sibling slot's proposal, accepted later, still finds its slot.
    _decide(engine, w["glazing"], Disposition.ACCEPT)
    assert _apply(engine) == {"accepted_unapplied": 1, "applied": 1}
    assert _parties(engine, w["live"])[0][3:] == ("entity", w["glazing"], "Example Glazing Co")
    assert _version(engine, w["live"]) == 3


def test_a_second_apply_is_a_no_op(migrated_engine: Engine, world: dict[str, str]) -> None:
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.ACCEPT)
    _apply(engine)
    before = _snapshot(engine)
    assert _apply(engine) == {}
    assert _snapshot(engine) == before


def test_a_changed_label_applies_nothing_and_invalidates_the_proposal(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.ACCEPT)
    p = project_constraint_parties
    with engine.begin() as connection:
        connection.execute(
            update(p)
            .where(p.c.constraint_id == w["live"], p.c.display_label == "Jo Sample")
            .values(display_label="Jo Sampleson")
        )
    before = _snapshot(engine)
    assert _apply(engine) == {"accepted_unapplied": 1, "stale_label_changed": 1}
    assert _snapshot(engine) == before
    proposal = _proposal(engine, w["jo"])
    assert proposal["state"] == "invalidated"
    assert proposal["invalidated_reason"] == "apply_stale:label_changed"
    # The reviewer's acceptance is kept.
    assert proposal["decided_by"] == "me"
    assert _apply(engine) == {}


def test_a_retired_entity_is_not_applied(migrated_engine: Engine, world: dict[str, str]) -> None:
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.ACCEPT)
    with engine.begin() as connection:
        connection.execute(
            update(entities).where(entities.c.entity_id == w["jo"]).values(status="inactive")
        )
    before = _snapshot(engine)
    assert _apply(engine) == {"accepted_unapplied": 1, "stale_entity_unavailable": 1}
    assert _snapshot(engine) == before
    assert _proposal(engine, w["jo"])["invalidated_reason"] == "apply_stale:entity_unavailable"


def test_a_void_constraint_is_not_applied(migrated_engine: Engine, world: dict[str, str]) -> None:
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.ACCEPT)
    with engine.begin() as connection:
        connection.execute(
            update(project_constraints)
            .where(project_constraints.c.constraint_id == w["live"])
            .values(lifecycle_state="void", voided_date=NOW.date(), void_reason="synthetic")
        )
    before = _snapshot(engine)
    assert _apply(engine) == {"accepted_unapplied": 1, "stale_constraint_void": 1}
    assert _snapshot(engine) == before


def test_a_party_resolved_meanwhile_is_not_applied(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.ACCEPT)
    p = project_constraint_parties
    with engine.begin() as connection:
        connection.execute(
            update(p)
            .where(p.c.constraint_id == w["live"], p.c.display_label == "Jo Sample")
            .values(party_kind="entity", entity_id=w["glazing"])
        )
    assert _apply(engine) == {"accepted_unapplied": 1, "stale_party_resolved": 1}


def test_a_rejected_proposal_changes_nothing(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.REJECT)
    before = _snapshot(engine)
    assert _apply(engine) == {}
    assert _snapshot(engine) == before
    assert _proposal(engine, w["jo"])["state"] == "rejected"


def test_with_the_switch_off_accepting_stays_intent_only(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """Off, nothing composes the apply pass: the decision alone binds nothing, and
    `coverage` shows the accepted proposal waiting for the first pass."""
    engine, w = migrated_engine, world
    before = _snapshot(engine)
    _decide(engine, w["jo"], Disposition.ACCEPT)
    assert _snapshot(engine) == before
    with engine.begin() as connection:
        lines = coverage_lines(SqlEntityProposalStore(connection), P, frozenset(), NOW)
    assert lines[-1] == {"apply": {"enabled": False, "accepted_unapplied": 1}}
    # Turning it on later applies what was accepted before.
    assert _apply(engine) == {"accepted_unapplied": 1, "applied": 1}
    with engine.begin() as connection:
        lines = coverage_lines(
            SqlEntityProposalStore(connection), P, frozenset(), NOW, apply_enabled=True
        )
    assert lines[-1] == {"apply": {"enabled": True, "accepted_unapplied": 0}}


def test_one_principals_pass_never_reaches_anothers(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.ACCEPT)
    other_jo = _entity(engine, "Jo Sample", principal=OTHER)
    theirs = _constraint(engine, [("responsible", "Jo Sample")], principal=OTHER)
    _file(engine, OTHER)
    _decide(engine, other_jo, Disposition.ACCEPT, principal=OTHER)

    before_mine = _parties(engine, w["live"])
    assert _apply(engine, OTHER) == {"accepted_unapplied": 1, "applied": 1}
    assert _parties(engine, w["live"]) == before_mine
    assert _parties(engine, theirs)[0][3:] == ("entity", other_jo, "Jo Sample")
    assert _apply(engine) == {"accepted_unapplied": 1, "applied": 1}
    assert _parties(engine, w["live"])[2][3:] == ("entity", w["jo"], "Jo Sample")


# --- review findings: corrections, and the entity lock ---------------------------


def _correct_to(engine: Engine, w: dict[str, str], name: str) -> str:
    """Correct-and-accept Jo's proposal onto another entity; that entity's id."""
    other = _entity(engine, name)
    payload = _proposal(engine, w["jo"])["payload"]
    assert isinstance(payload, dict)
    corrected = {str(k): str(v) for k, v in payload.items()} | {"entity_id": other}
    _decide(engine, w["jo"], Disposition.CORRECT_AND_ACCEPT, correction=corrected)
    return other


def test_a_corrected_acceptance_binds_the_corrected_entity(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    engine, w = migrated_engine, world
    other = _correct_to(engine, w, "Joanne Sample")
    assert _proposal(engine, w["jo"])["state"] == "corrected_accepted"
    assert _apply(engine) == {"accepted_unapplied": 1, "applied": 1}
    assert _parties(engine, w["live"])[2][3:] == ("entity", other, "Jo Sample")


@pytest.mark.parametrize(
    "broken",
    [None, {"entity_id": 7}, "not a payload", {}],
    ids=["missing", "entity-not-text", "not-an-object", "empty"],
)
def test_a_missing_or_malformed_correction_never_falls_back_to_the_original(
    migrated_engine: Engine, world: dict[str, str], broken: object
) -> None:
    """The ledger is append only, so a bad correction cannot be produced by an edit;
    the state is forced to `corrected_accepted` over a plain acceptance (no
    correction at all), plus, for the malformed cases, an appended correction row
    carrying the bad payload."""
    engine, w = migrated_engine, world
    _decide(engine, w["jo"], Disposition.ACCEPT)
    proposal = _proposal(engine, w["jo"])
    with engine.begin() as connection:
        connection.execute(
            update(entity_proposals)
            .where(entity_proposals.c.proposal_id == proposal["proposal_id"])
            .values(state="corrected_accepted")
        )
        if broken is not None:
            connection.execute(
                insert(entity_proposal_review_decisions).values(
                    decision_id=issue_identifier(IdKind.REVIEW_DECISION),
                    proposal_id=proposal["proposal_id"],
                    review_case_id=proposal["review_case_id"],
                    principal_id=P,
                    sequence=2,
                    disposition="correct_and_accept",
                    corrected_payload=broken,
                    correlation_id=issue_identifier(IdKind.CORRELATION),
                    audit_id=issue_identifier(IdKind.AUDIT),
                    decided_at=NOW + timedelta(hours=2),
                )
            )
    before = _snapshot(engine)
    assert _apply(engine) == {"corrected_payload_missing": 1}
    assert _snapshot(engine) == before
    assert _parties(engine, w["live"])[2][3] == "unresolved"


def test_the_entity_row_is_locked_from_check_to_commit(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """A concurrent archive or merge (an UPDATE of the entity) waits for the apply."""
    engine, w = migrated_engine, world
    with engine.begin() as holding:
        assert SqlConstraintPartyBindingStore(holding).entity_active(P, w["jo"]) is True
        with engine.connect() as other:
            other.execute(text("SET lock_timeout = '200ms'"))
            with pytest.raises(OperationalError):
                other.execute(
                    update(entities)
                    .where(entities.c.entity_id == w["jo"])
                    .values(status="inactive")
                )
            other.rollback()
