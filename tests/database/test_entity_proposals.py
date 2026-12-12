"""WP-ELR-3a: the deterministic entity proposal pass against a live server.

The `database` tier, on a disposable head-migrated clone. What only a database can
show: that one pass files exactly the unambiguous constraint-party and attendee
bindings as `needs_review` proposals with review cases on the canonical Review
surface (`_Reviews.cases`, the router `review.list` runs); that it writes no
identity row (entities, communication methods, constraint parties, attendees are
byte-for-byte unchanged); that a second pass files nothing; that a rejected
proposal is not raised again until its evidence moves; that an accepted binding
promotes nothing; and that the per-pass bound defers the rest. WP-ELR-3b: that
attendee rows collapse to one proposal per (entity, address), idempotently as
meetings accrue, and that `MY_PA_ENTITY_PROPOSALS_KINDS` can enable parties alone.

Every name, address and label here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from sqlalchemy import Connection, Engine, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from my_pa.application.entity_governance import EntityProposalReviewService
from my_pa.application.entity_proposals import (
    ALL_PROPOSAL_KINDS,
    DEFAULT_PROPOSAL_KINDS,
    EntityProposalPass,
    EntityProposalSettings,
    EntityProposalStore,
)
from my_pa.bootstrap.entity_proposals import coverage_lines, entity_proposal_sessions
from my_pa.contracts.ports import ReviewDecisionRequest
from my_pa.domain.capture.proposal import ProposalState
from my_pa.domain.capture.review import Disposition, EntityProposalReviewCase
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintOrigin,
    ConstraintRecordQuality,
)
from my_pa.domain.relationship.proposal_payload import EntityProposalKind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.entity import SqlEntityRepository
from my_pa.infrastructure.persistence.entity_proposals import SqlEntityProposalStore
from my_pa.infrastructure.persistence.tables import (
    entities,
    entity_aliases,
    entity_communication_methods,
    entity_proposals,
    meeting_attendees,
    meetings,
    project_constraint_parties,
    project_constraints,
    projects,
)
from my_pa.infrastructure.persistence.unit_of_work import _Reviews

pytestmark = pytest.mark.database

P: Final = "prn_entityproposals01"
OTHER: Final = "prn_entityproposals02"
PROJECT: Final = "prj_entityproposals1"
T0: Final = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
NOW: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _pass(
    engine: Engine,
    *,
    max_proposals: int = 50,
    exclude: frozenset[str] = frozenset(),
    kinds: frozenset[EntityProposalKind] = frozenset(ALL_PROPOSAL_KINDS),
) -> EntityProposalPass:
    return EntityProposalPass(
        sessions=entity_proposal_sessions(engine),
        settings=EntityProposalSettings(max_proposals=max_proposals, exclude=exclude, kinds=kinds),
        clock=lambda: NOW,
    )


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


def _email(engine: Engine, entity_id: str, address: str, *, principal: str = P) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(entity_communication_methods).values(
                communication_method_id=issue_identifier(IdKind.ENTITY_COMMUNICATION_METHOD),
                entity_id=entity_id,
                principal_id=principal,
                method_type_code="email",
                usage_context_code="corporate",
                normalized_value=address,
                display_value=address,
            )
        )


def _alias(engine: Engine, entity_id: str, value: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(entity_aliases).values(
                alias_id=issue_identifier(IdKind.ENTITY_ALIAS),
                entity_id=entity_id,
                principal_id=P,
                alias_type="preferred_name",
                normalized_value=value.lower(),
                display_value=value,
            )
        )


def _constraint(engine: Engine, state: ConstraintLifecycleState) -> str:
    constraint_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
    with engine.begin() as connection:
        if not connection.execute(
            select(func.count()).where(projects.c.project_id == PROJECT)
        ).scalar_one():
            connection.execute(
                insert(projects).values(
                    project_id=PROJECT,
                    principal_id=P,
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
                principal_id=P,
                project_id=PROJECT,
                constraint_code=f"9.{state.value}",
                description="Synthetic constraint",
                lifecycle_state=state.value,
                origin=ConstraintOrigin.LEGACY_WORKBOOK_IMPORT.value,
                record_quality=ConstraintRecordQuality.LEGACY_INCOMPLETE.value,
                version=1,
                created_at=T0,
                updated_at=T0,
            )
        )
    return constraint_id


def _party(
    engine: Engine,
    constraint_id: str,
    role: str,
    ordinal: int,
    label: str,
    *,
    original: str | None = None,
) -> str:
    party_id = issue_identifier(IdKind.CONSTRAINT_PARTY_ASSIGNMENT)
    with engine.begin() as connection:
        connection.execute(
            insert(project_constraint_parties).values(
                party_assignment_id=party_id,
                principal_id=P,
                constraint_id=constraint_id,
                role=role,
                ordinal=ordinal,
                party_kind="unresolved",
                entity_id=None,
                display_label=label,
                original_label=label if original is None else original,
                resolved_at=None,
                created_at=T0,
                updated_at=T0,
            )
        )
    return party_id


def _meeting(engine: Engine, attendees: list[tuple[str, bool]], start: datetime) -> list[str]:
    """A meeting; `(address, removed)` per attendee. Returns the attendee ids."""
    meeting_id = issue_identifier(IdKind.MEETING)
    ids: list[str] = []
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=P,
                title="Synthetic sync",
                start_at=start,
                timezone_name="UTC",
                status="scheduled",
                version=1,
                created_at=T0,
                updated_at=T0,
            )
        )
        for address, removed in attendees:
            attendee_id = issue_identifier(IdKind.MEETING_ATTENDEE)
            ids.append(attendee_id)
            connection.execute(
                insert(meeting_attendees).values(
                    attendee_id=attendee_id,
                    principal_id=P,
                    meeting_id=meeting_id,
                    display_name="Someone",
                    email_normalized=address,
                    is_organizer=False,
                    added_at=T0,
                    removed_at=T0 + timedelta(days=1) if removed else None,
                )
            )
    return ids


def _identity_snapshot(engine: Engine) -> tuple[object, ...]:
    with engine.connect() as connection:
        return tuple(
            tuple(sorted(tuple(row) for row in connection.execute(select(table))))
            for table in (
                entities,
                entity_aliases,
                entity_communication_methods,
                project_constraint_parties,
                meeting_attendees,
            )
        )


def _proposals(engine: Engine) -> list[dict[str, object]]:
    with engine.connect() as connection:
        rows = connection.execute(select(entity_proposals).order_by(entity_proposals.c.proposal_id))
        return [dict(row._mapping) for row in rows]


def _reviews(connection: Connection) -> _Reviews:
    return _Reviews(
        connection, relationship_memory_enabled=False, relationship_intelligence_enabled=True
    )


@contextmanager
def _store(engine: Engine) -> Iterator[EntityProposalStore]:
    with engine.begin() as connection:
        yield SqlEntityProposalStore(connection)


@pytest.fixture
def world(migrated_engine: Engine) -> dict[str, str]:
    """Jo (person, address), Example Glazing Co. (organization), two Pat Twins, an
    address two entities share, the owner (excluded), a live and a void constraint,
    and two meetings."""
    engine = migrated_engine
    jo = _entity(engine, "Jo Sample")
    _email(engine, jo, "jo@example.test")
    glazing = _entity(engine, "Example Glazing Co.", kind="organization")
    _entity(engine, "Pat Twin")
    _entity(engine, "Pat Twin")
    shared_a = _entity(engine, "Sam Shared")
    shared_b = _entity(engine, "Sam Other")
    _email(engine, shared_a, "shared@example.test")
    _email(engine, shared_b, "shared@example.test")
    owner = _entity(engine, "Owner Person")
    _email(engine, owner, "owner@example.test")
    # Another Principal's Jo: never a holder for this Principal.
    other_jo = _entity(engine, "Jo Sample", principal=OTHER)
    _email(engine, other_jo, "jo@example.test", principal=OTHER)

    live = _constraint(engine, ConstraintLifecycleState.IN_PROGRESS)
    bic = _party(engine, live, "bic", 0, "Example Glazing Co")
    jo_party = _party(engine, live, "responsible", 0, "Jo Sample")
    _party(engine, live, "responsible", 1, "Pat Twin")
    _party(engine, live, "responsible", 2, "Somebody Unknown")
    void = _constraint(engine, ConstraintLifecycleState.VOID)
    _party(engine, void, "responsible", 0, "Jo Sample")

    older = _meeting(
        engine,
        [("jo@example.test", False), ("shared@example.test", False)],
        datetime(2026, 12, 1, 13, tzinfo=UTC),
    )
    newer = _meeting(
        engine,
        [
            ("jo@example.test", False),
            ("owner@example.test", False),
            ("nobody@example.test", False),
            ("jo@example.test", True),
        ],
        datetime(2026, 12, 8, 13, tzinfo=UTC),
    )
    return {
        "jo": jo,
        "glazing": glazing,
        "owner": owner,
        "live": live,
        "bic": bic,
        "jo_party": jo_party,
        "older_jo": older[0],
        "newer_jo": newer[0],
    }


def test_one_pass_files_exactly_the_unambiguous_bindings_and_writes_no_identity_row(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    before = _identity_snapshot(migrated_engine)
    report = _pass(migrated_engine, exclude=frozenset({w["owner"]})).run(P)

    assert _identity_snapshot(migrated_engine) == before
    rows = _proposals(migrated_engine)
    filed = {
        (row["kind"], row["payload"]["entity_id"], row["payload"].get("party_assignment_id"))  # type: ignore[index, union-attr]
        for row in rows
    }
    assert filed == {
        ("bind_constraint_party", w["glazing"], w["bic"]),
        ("bind_constraint_party", w["jo"], w["jo_party"]),
        ("bind_meeting_attendee", w["jo"], None),
    }
    # One collapsed proposal for Jo's address: the newest meeting's row stands
    # for both rows (the removed one is never read) across both meetings.
    [attendee] = [row["payload"] for row in rows if row["kind"] == "bind_meeting_attendee"]
    assert attendee["attendee_id"] == w["newer_jo"]  # type: ignore[index]
    assert attendee["attendee_count"] == "2"  # type: ignore[index]
    assert attendee["meeting_count"] == "2"  # type: ignore[index]
    for row in rows:
        assert row["principal_id"] == P
        assert row["state"] == "needs_review"
        assert row["method"] == "deterministic"
        assert row["method_version"] == "elr-3a.1"
        assert row["proposed_by"] == "entity_proposals"
        assert row["review_case_id"] is not None
    counts = report.counts
    assert counts["parties_seen"] == 4
    assert counts["attendees_seen"] == 5  # the removed attendee is never read
    assert counts["attendee_rows_matched"] == 2
    assert counts["candidates"] == 3
    assert counts["proposed"] == 3
    assert counts["ambiguous"] == 2  # Pat Twin, the shared address
    assert counts["no_match"] == 2  # Somebody Unknown, nobody@
    assert counts["excluded"] == 1  # the owner
    assert counts["propose_failed"] == counts["lookup_failed"] == 0

    # The canonical Review surface lists them, about the entity they would bind.
    with migrated_engine.connect() as connection:
        cases = _reviews(connection).cases(limit=50, principal_id=P)
    entity_cases = [case for case in cases if isinstance(case, EntityProposalReviewCase)]
    assert len(entity_cases) == 3
    assert {case.proposed_kind.value for case in entity_cases} == {
        "bind_constraint_party",
        "bind_meeting_attendee",
    }
    assert {case.target_entity_id for case in entity_cases} == {w["jo"], w["glazing"]}
    assert all(case.proposal_state is ProposalState.NEEDS_REVIEW for case in entity_cases)


def test_a_second_pass_files_nothing(migrated_engine: Engine, world: dict[str, str]) -> None:
    _pass(migrated_engine).run(P)
    first = _proposals(migrated_engine)
    second = _pass(migrated_engine).run(P)
    assert second.counts["proposed"] == 0
    assert second.counts["already_raised"] == second.counts["candidates"]
    assert _proposals(migrated_engine) == first


def test_a_rejected_proposal_returns_only_on_new_evidence(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    _pass(migrated_engine).run(P)
    jo_party = next(
        row
        for row in _proposals(migrated_engine)
        if row["payload"].get("party_assignment_id") == w["jo_party"]  # type: ignore[union-attr]
    )
    with migrated_engine.begin() as connection:
        decision = EntityProposalReviewService(
            SqlEntityRepository(connection), _reviews(connection)
        ).decide(_request(str(jo_party["review_case_id"]), Disposition.REJECT), decided_by="me")
    assert decision.disposition is Disposition.REJECT

    again = _pass(migrated_engine).run(P)
    assert again.counts["proposed"] == 0
    # A label that normalizes to the same key is the same evidence.
    with migrated_engine.begin() as connection:
        connection.execute(
            update(project_constraint_parties)
            .where(project_constraint_parties.c.party_assignment_id == w["jo_party"])
            .values(display_label="  jo   SAMPLE ")
        )
    assert _pass(migrated_engine).run(P).counts["proposed"] == 0
    # A label naming Jo by an alias is new evidence: raised again, once.
    _alias(migrated_engine, w["jo"], "Joanna Sample")
    with migrated_engine.begin() as connection:
        connection.execute(
            update(project_constraint_parties)
            .where(project_constraint_parties.c.party_assignment_id == w["jo_party"])
            .values(display_label="Joanna Sample")
        )
    renewed = _pass(migrated_engine).run(P)
    assert renewed.counts["proposed"] == 1
    states = sorted(
        str(row["state"])
        for row in _proposals(migrated_engine)
        if row["payload"].get("party_assignment_id") == w["jo_party"]  # type: ignore[union-attr]
    )
    assert states == ["needs_review", "rejected"]


def test_an_accepted_binding_promotes_nothing_and_binds_no_row(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    _pass(migrated_engine).run(P)
    before = _identity_snapshot(migrated_engine)
    bic = next(
        row
        for row in _proposals(migrated_engine)
        if row["payload"].get("party_assignment_id") == w["bic"]  # type: ignore[union-attr]
    )
    with migrated_engine.begin() as connection:
        decision = EntityProposalReviewService(
            SqlEntityRepository(connection), _reviews(connection)
        ).decide(_request(str(bic["review_case_id"]), Disposition.ACCEPT), decided_by="me")
    assert decision.disposition is Disposition.ACCEPT
    accepted = next(
        row for row in _proposals(migrated_engine) if row["proposal_id"] == bic["proposal_id"]
    )
    assert accepted["state"] == "accepted"
    assert accepted["accepted_record_id"] is None
    assert _identity_snapshot(migrated_engine) == before
    # Accepted is raised: the pass never files it again.
    assert _pass(migrated_engine).run(P).counts["proposed"] == 0


def test_the_bound_defers_the_rest_to_later_passes(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    exclude = frozenset({world["owner"]})
    first = _pass(migrated_engine, max_proposals=2, exclude=exclude).run(P)
    assert first.counts["proposed"] == 2
    assert first.counts["deferred"] == 1
    # Parties first.
    assert {row["kind"] for row in _proposals(migrated_engine)} == {"bind_constraint_party"}
    second = _pass(migrated_engine, max_proposals=2, exclude=exclude).run(P)
    assert second.counts["proposed"] == 1
    assert second.counts["already_raised"] == 2
    assert second.counts["deferred"] == 0


def test_a_bound_party_or_attendee_is_never_proposed(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    with migrated_engine.begin() as connection:
        connection.execute(
            update(project_constraint_parties)
            .where(project_constraint_parties.c.party_assignment_id == w["bic"])
            .values(party_kind="entity", entity_id=w["glazing"], resolved_at=T0)
        )
        connection.execute(
            update(meeting_attendees)
            .where(meeting_attendees.c.attendee_id == w["newer_jo"])
            .values(entity_id=w["jo"])
        )
    report = _pass(migrated_engine).run(P)
    assert report.counts["parties_seen"] == 3
    assert report.counts["attendees_seen"] == 4
    named = {
        row["payload"].get("party_assignment_id") or row["payload"].get("attendee_id")  # type: ignore[union-attr]
        for row in _proposals(migrated_engine)
    }
    assert w["bic"] not in named
    assert w["newer_jo"] not in named


def test_the_label_is_the_non_blank_display_label_else_the_original(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """The display label wins over the original; a blank one never stands in.

    The schema already refuses a blank or absent display label on an unresolved
    party, so the store's `nullif(trim(display_label), '')` is defence in depth;
    this pins both halves of why a blank label can never become a match key.
    """
    w = world
    relabelled = _party(
        migrated_engine, w["live"], "responsible", 3, "Jo Sample", original="Unknown Typist"
    )
    with _store(migrated_engine) as store:
        labels = {row.party_assignment_id: row.label for row in store.unresolved_parties(P)}
    assert labels[relabelled] == "Jo Sample"
    for blank in ("   ", None):
        with pytest.raises(IntegrityError):
            _party(migrated_engine, w["live"], "responsible", 4, blank, original="Jo Sample")  # type: ignore[arg-type]


def test_coverage_is_counts_only_and_writes_nothing(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    _pass(migrated_engine, max_proposals=1).run(P)
    before = _proposals(migrated_engine)
    with _store(migrated_engine) as store:
        assert isinstance(store, SqlEntityProposalStore)
        lines = coverage_lines(store, P, frozenset({w["owner"]}), NOW, DEFAULT_PROPOSAL_KINDS)
    assert _proposals(migrated_engine) == before
    rows, enabled, dry, proposals, apply = lines
    assert rows["rows"] == {
        "attendee_bound": 0,
        "attendee_current": 5,
        "attendee_rows": 6,
        "party_bound": 0,
        "party_rows": 5,
        "party_unresolved": 5,
    }
    # Both kinds are derived whatever is enabled; only parties are enabled.
    assert enabled == {"enabled_kinds": ["bind_constraint_party"]}
    assert dry["dry_run"] == {
        "bind_constraint_party": {
            "parties_seen": 4,
            "candidates": 2,
            "ambiguous": 1,
            "no_match": 1,
            "already_raised": 1,
            "enabled": True,
        },
        "bind_meeting_attendee": {
            "attendees_seen": 5,
            "attendee_rows_matched": 2,
            "candidates": 1,
            "ambiguous": 1,
            "no_match": 1,
            "excluded": 1,
            "already_raised": 0,
            "enabled": False,
        },
    }
    assert proposals["proposals"] == {
        "bind_constraint_party": {"needs_review": 1},
        "bind_meeting_attendee": {},
    }
    # WP-ELR-3c: the apply line, counts only (nothing accepted yet).
    assert apply == {"apply": {"enabled": False, "accepted_unapplied": 0}}
    text = repr(lines)
    for secret in ("Jo Sample", "example.test", "Glazing", w["jo"], w["live"]):
        assert secret not in text


def _attendee_proposals(engine: Engine) -> list[dict[str, object]]:
    return [row for row in _proposals(engine) if row["kind"] == "bind_meeting_attendee"]


def test_many_meetings_of_one_address_are_one_proposal_and_drift_raises_nothing(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """WP-ELR-3b: the review flood collapses, and accruing meetings re-raise nothing."""
    for day in range(12):
        _meeting(
            migrated_engine,
            [("jo@example.test", False)],
            datetime(2026, 11, 1 + day, 9, tzinfo=UTC),
        )
    attendees = frozenset({EntityProposalKind.BIND_MEETING_ATTENDEE})
    owner = frozenset({world["owner"]})
    first = _pass(migrated_engine, kinds=attendees, exclude=owner).run(P)
    assert first.counts["proposed"] == 1
    [held] = _attendee_proposals(migrated_engine)
    assert held["payload"]["attendee_count"] == "14"  # type: ignore[index]
    assert held["payload"]["meeting_count"] == "14"  # type: ignore[index]

    again = _pass(migrated_engine, kinds=attendees, exclude=owner).run(P)
    assert again.counts["proposed"] == 0
    assert again.counts["already_raised"] == 1

    with migrated_engine.begin() as connection:
        EntityProposalReviewService(SqlEntityRepository(connection), _reviews(connection)).decide(
            _request(str(held["review_case_id"]), Disposition.REJECT), decided_by="me"
        )
    # A newer meeting moves the representative and every count; not the digest.
    _meeting(migrated_engine, [("jo@example.test", False)], datetime(2026, 12, 9, 9, tzinfo=UTC))
    drifted = _pass(migrated_engine, kinds=attendees, exclude=owner).run(P)
    assert drifted.counts["proposed"] == 0
    assert drifted.counts["already_raised"] == 1
    assert [row["state"] for row in _attendee_proposals(migrated_engine)] == ["rejected"]


def test_a_proposal_whose_representative_row_is_gone_still_reviews_cleanly(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """The payload's attendee is a pointer for the reviewer, not the binding target.

    Once the representative row is removed the proposal still lists on the
    Review surface and still decides; the (future) apply step must re-resolve
    the rows by (entity, address) rather than trust the payload's row.
    """
    w = world
    _pass(migrated_engine, exclude=frozenset({w["owner"]})).run(P)
    [held] = _attendee_proposals(migrated_engine)
    assert held["payload"]["attendee_id"] == w["newer_jo"]  # type: ignore[index]
    with migrated_engine.begin() as connection:
        connection.execute(
            update(meeting_attendees)
            .where(meeting_attendees.c.attendee_id == w["newer_jo"])
            .values(removed_at=NOW)
        )
    with migrated_engine.connect() as connection:
        cases = _reviews(connection).cases(limit=50, principal_id=P)
    [case] = [
        case
        for case in cases
        if isinstance(case, EntityProposalReviewCase)
        and case.proposed_kind.value == "bind_meeting_attendee"
    ]
    assert case.target_entity_id == w["jo"]
    with migrated_engine.begin() as connection:
        decision = EntityProposalReviewService(
            SqlEntityRepository(connection), _reviews(connection)
        ).decide(_request(str(held["review_case_id"]), Disposition.ACCEPT), decided_by="me")
    assert decision.disposition is Disposition.ACCEPT
    [accepted] = _attendee_proposals(migrated_engine)
    assert accepted["state"] == "accepted"
    # The remaining row of the address is still covered: the pass raises nothing new.
    assert _pass(migrated_engine, exclude=frozenset({w["owner"]})).run(P).counts["proposed"] == 0


def test_two_addresses_of_one_entity_are_two_proposals(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    _email(migrated_engine, w["jo"], "jo@other.test")
    _meeting(
        migrated_engine,
        [("jo@other.test", False), ("jo@example.test", False)],
        datetime(2026, 12, 9, 9, tzinfo=UTC),
    )
    report = _pass(
        migrated_engine,
        exclude=frozenset({w["owner"]}),
        kinds=frozenset({EntityProposalKind.BIND_MEETING_ATTENDEE}),
    ).run(P)
    assert report.counts["proposed"] == 2
    held = _attendee_proposals(migrated_engine)
    assert {row["payload"]["entity_id"] for row in held} == {w["jo"]}  # type: ignore[index]
    assert sorted(row["payload"]["attendee_count"] for row in held) == ["1", "3"]  # type: ignore[index]
    assert len({row["dedupe_sha256"] for row in held}) == 2


def test_the_default_kinds_file_constraint_parties_alone(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    report = _pass(migrated_engine, kinds=DEFAULT_PROPOSAL_KINDS).run(P)
    assert report.counts["proposed"] == 2
    assert report.counts["attendees_seen"] == 0
    assert {row["kind"] for row in _proposals(migrated_engine)} == {"bind_constraint_party"}
    # Enabling attendees later files only them; the parties are already raised.
    later = _pass(migrated_engine, exclude=frozenset({world["owner"]})).run(P)
    assert later.counts["proposed"] == 1
    assert later.counts["already_raised"] == 2


def test_the_owner_is_excludable_from_attendee_proposals(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    _pass(migrated_engine, exclude=frozenset({w["owner"]})).run(P)
    excluded = {row["payload"]["entity_id"] for row in _attendee_proposals(migrated_engine)}  # type: ignore[index]
    assert excluded == {w["jo"]}
    # The same world without the exclusion raises the owner's address.
    _pass(migrated_engine).run(P)
    included = {row["payload"]["entity_id"] for row in _attendee_proposals(migrated_engine)}  # type: ignore[index]
    assert included == {w["jo"], w["owner"]}


def _request(review_case_id: str, disposition: Disposition) -> ReviewDecisionRequest:
    return ReviewDecisionRequest(
        review_case_id=review_case_id,
        expected_review_version=0,
        disposition=disposition,
        principal_id=P,
        correlation_id=issue_identifier(IdKind.CORRELATION),
        audit_id=issue_identifier(IdKind.AUDIT),
        policy_version="policy-v1",
        decided_at=NOW + timedelta(hours=1),
        reason="not this one" if disposition is Disposition.REJECT else None,
    )
