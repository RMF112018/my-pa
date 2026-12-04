"""WP-CSIG: constraint signals against a live server.

The `database` tier, on a disposable head-migrated clone. What only a database
can show: that the sweep flags the mail and meeting notes it should and reads
each item once, that a rescan under a new rule version refreshes an undecided
signal but never touches a decided one (so a dismissal is permanent), that a
confirmation writes exactly one evidence link behind a no-op receipt and leaves
the Constraint's version alone, that a refusal is one decision's outcome, and
that another Principal sees nothing.

Every identifier, subject and body here is synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, Table, func, select, update
from sqlalchemy.engine import Connection

from my_pa.application import constraint_signals as sweep_module
from my_pa.application.constraint_signals import ConstraintSignalSweep
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.model import note_content_sha256
from my_pa.domain.project_controls.signals import RULE_VERSION
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.constraints import (
    SqlAlchemyConstraintManagementUnitOfWork,
    SqlConstraintManagementRepository,
)
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    constraint_signal_scans,
    constraint_signals,
    meeting_history,
    meeting_note_versions,
    meetings,
    project_constraint_evidence_links,
    project_constraint_history,
    project_constraints,
)
from tests.database.communications_search_world import World
from tests.database.test_constraint_persistence_adapter import (
    CATEGORY_A,
    PRINCIPAL_A,
    PRINCIPAL_B,
    PROJECT_A,
    _published,
    _seed_all,
)

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
LATER: Final = NOW + timedelta(hours=1)
DIGEST: Final = "a" * 64

TRAILER: Final = "cst_signalaaaa0001aaaa"
FENCE: Final = "cst_signalaaaa0002aaaa"
SWITCHGEAR: Final = "cst_signalaaaa0003aaaa"
CLOSED: Final = "cst_signalaaaa0004aaaa"


def _sweeper(engine: Engine, *, clock: datetime = NOW) -> ConstraintSignalSweep:
    return ConstraintSignalSweep(
        unit_of_work=lambda: SqlAlchemyConstraintManagementUnitOfWork(engine), clock=lambda: clock
    )


def _seed(connection: Connection) -> SqlConstraintManagementRepository:
    repository = _seed_all(connection)
    assert isinstance(repository, SqlConstraintManagementRepository)
    repository.insert_constraint(
        PRINCIPAL_A,
        _published(
            constraint_id=TRAILER,
            constraint_code="PRMT.03",
            description="Construction Trailer Permit",
            reference="BPC-2026-01107 REV 1",
        ),
    )
    repository.insert_constraint(
        PRINCIPAL_A,
        _published(
            constraint_id=FENCE,
            constraint_code="PRMT.05",
            description="Temp Fence Permit",
            reference=None,
        ),
    )
    repository.insert_constraint(
        PRINCIPAL_A,
        _published(
            constraint_id=SWITCHGEAR,
            constraint_code="DSGN.07",
            description="Switchgear Submittal Review",
            reference="RFI-114",
        ),
    )
    return repository


def _signals(engine: Engine, **where: object) -> list[Any]:
    statement = select(constraint_signals).order_by(
        constraint_signals.c.created_at, constraint_signals.c.signal_id
    )
    for column, value in where.items():
        statement = statement.where(constraint_signals.c[column] == value)
    with engine.begin() as connection:
        return list(connection.execute(statement).all())


def _count(engine: Engine, table: Table) -> int:
    with engine.begin() as connection:
        return int(connection.execute(select(func.count()).select_from(table)).scalar_one())


def _mail(
    world: World, n: int, subject: str, text: str, *, day: int = 20, conversation: str | None = None
) -> str:
    return world.message(
        n,
        subject=subject,
        text=text,
        when=datetime(2026, 11, day, 9, n % 50, tzinfo=UTC),
        conversation=conversation,
    )


def _note(engine: Engine, *, title: str, body: str, project_id: str | None, when: datetime) -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    history_id = issue_identifier(IdKind.MEETING_HISTORY)
    note_id = issue_identifier(IdKind.MEETING_NOTE_VERSION)
    with engine.begin() as connection:
        connection.execute(
            meetings.insert().values(
                meeting_id=meeting_id,
                principal_id=PRINCIPAL_A,
                project_id=project_id,
                title=title,
                status="scheduled",
                start_at=when,
                timezone_name="UTC",
                created_at=when,
                updated_at=when,
            )
        )
        connection.execute(
            meeting_history.insert().values(
                history_id=history_id,
                principal_id=PRINCIPAL_A,
                meeting_id=meeting_id,
                action="create",
                actor="principal",
                outcome="applied",
                before_version=0,
                after_version=1,
                idempotency_key="signal-note-key",
                request_digest=DIGEST,
                occurred_at=when,
                recorded_at=when,
            )
        )
        connection.execute(
            meeting_note_versions.insert().values(
                note_version_id=note_id,
                principal_id=PRINCIPAL_A,
                meeting_id=meeting_id,
                version_number=1,
                content_markdown=body,
                content_sha256=note_content_sha256(body),
                meeting_history_id=history_id,
                recorded_at=when,
            )
        )
    return note_id


@pytest.fixture
def staged(migrated_engine: Engine) -> Engine:
    with migrated_engine.begin() as connection:
        _seed(connection)
    return migrated_engine


# --- the sweep: mail -----------------------------------------------------------------


def test_the_sweep_flags_mail_that_cites_a_permit_number_and_reads_it_once(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sa")
    ref = _mail(
        world, 1, "Trailer permit", "BPC-2026-01107 was approved by the building department."
    )
    _mail(world, 2, "Lunch", "Pizza at noon on Thursday, bring drinks.")

    report = _sweeper(staged).sweep(PRINCIPAL_A)
    assert report.rule_version == RULE_VERSION
    assert report.counts["messages_scanned"] == 2
    assert report.counts["signals_created"] == 1
    flagged = _signals(staged)
    assert len(flagged) == 1
    signal = flagged[0]
    assert (signal.signal_kind, signal.state, signal.item_ref, signal.constraint_id) == (
        "match",
        "new",
        ref,
        TRAILER,
    )
    assert "reference" in signal.reasons and signal.score >= 85
    assert signal.project_id == PROJECT_A
    assert _count(staged, constraint_signal_scans) == 2

    again = _sweeper(staged, clock=LATER).sweep(PRINCIPAL_A)
    assert again.counts.get("messages_scanned", 0) == 0
    assert _count(staged, constraint_signals) == 1


def test_changed_text_is_read_again_and_the_signal_refreshed(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sb")
    ref = _mail(world, 1, "Update", "Nothing to report on the fence this week.")
    _sweeper(staged).sweep(PRINCIPAL_A)
    assert _signals(staged) == []

    with staged.begin() as connection:
        connection.execute(
            update(communication_messages)
            .where(communication_messages.c.message_id == ref)
            .values(
                search_text="The Temp Fence Permit was issued today.",
                search_text_sha256="b" * 64,
            )
        )
    report = _sweeper(staged, clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["messages_scanned"] == 1
    assert [s.constraint_id for s in _signals(staged)] == [FENCE]


def test_a_reply_that_names_nothing_is_not_flagged_even_in_a_matched_conversation(
    staged: Engine,
) -> None:
    """Thread carry was measured at 6% relevant and removed: a silent reply is not evidence."""
    world = World(staged, principal_id=PRINCIPAL_A, tag="sc")
    first = _mail(
        world,
        1,
        "Re: Construction Trailer Permit",
        "BPC-2026-01107 approved.",
        conversation="conv-trailer",
    )
    _mail(world, 2, "Re: thanks", "Thanks, will do.", day=21, conversation="conv-trailer")
    _sweeper(staged).sweep(PRINCIPAL_A)
    assert [s.item_ref for s in _signals(staged)] == [first]


def test_a_calendar_acceptance_is_skipped_and_counted(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="cal")
    _mail(world, 1, "Accepted: Construction Trailer Permit review", "BPC-2026-01107")
    report = _sweeper(staged).sweep(PRINCIPAL_A)
    assert report.counts["calendar_skipped"] == 1
    assert _signals(staged) == []


def test_mail_with_no_project_signal_is_never_a_candidate(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sd")
    _mail(world, 1, "RFI 55 delayed", "Still outstanding and blocked, awaiting the engineer.")
    report = _sweeper(staged).sweep(PRINCIPAL_A)
    assert report.counts["messages_scanned"] == 1
    assert _signals(staged) == []


def test_a_blocker_reply_in_a_matched_conversation_is_a_candidate(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="se")
    _mail(
        world, 1, "Construction Trailer Permit", "BPC-2026-01107 approved.", conversation="conv-x"
    )
    _mail(
        world,
        2,
        "Hydrant relocation RFI",
        "This is on hold and still outstanding.",
        day=21,
        conversation="conv-x",
    )
    _sweeper(staged).sweep(PRINCIPAL_A)
    kinds = sorted((s.signal_kind, s.constraint_id) for s in _signals(staged))
    assert ("match", TRAILER) in kinds
    assert ("candidate", None) in kinds
    candidate = next(s for s in _signals(staged) if s.signal_kind == "candidate")
    assert candidate.project_id == PROJECT_A


def test_mail_older_than_the_window_is_not_read(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sf")
    world.message(
        1,
        subject="Construction Trailer Permit",
        text="BPC-2026-01107 approved.",
        when=NOW - timedelta(days=90),
    )
    report = _sweeper(staged).sweep(PRINCIPAL_A)
    assert report.counts.get("messages_scanned", 0) == 0
    assert _signals(staged) == []


def test_a_digest_message_naming_many_constraints_is_flagged_for_none(staged: Engine) -> None:
    with staged.begin() as connection:
        repository = SqlConstraintManagementRepository(connection)
        for index, title in enumerate(
            ("Roof Drainage Review", "Elevator Pit Waterproofing", "Stair Pressurization Study")
        ):
            repository.insert_constraint(
                PRINCIPAL_A,
                _published(
                    constraint_id=f"cst_signalaaaa001{index}aaaa",
                    constraint_code=f"DSGN.2{index}",
                    description=title,
                    reference=None,
                ),
            )
    world = World(staged, principal_id=PRINCIPAL_A, tag="sx")
    _mail(
        world,
        1,
        "Constraints Log Update",
        "Open items: Construction Trailer Permit; Temp Fence Permit; Switchgear Submittal "
        "Review; Roof Drainage Review; Elevator Pit Waterproofing; Stair Pressurization Study.",
    )
    report = _sweeper(staged).sweep(PRINCIPAL_A)
    assert report.counts["digest_messages"] == 1
    assert report.counts["digest_hits_dropped"] >= 5
    assert _signals(staged) == []


def test_a_rescan_retires_an_undecided_signal_the_text_no_longer_supports(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sy")
    ref = _mail(world, 1, "Update", "The Temp Fence Permit was issued today.")
    _sweeper(staged).sweep(PRINCIPAL_A)
    assert [s.constraint_id for s in _signals(staged)] == [FENCE]

    with staged.begin() as connection:
        connection.execute(
            update(communication_messages)
            .where(communication_messages.c.message_id == ref)
            .values(search_text="Lunch is at noon.", search_text_sha256="c" * 64)
        )
    report = _sweeper(staged, clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["signals_retired"] == 1
    assert _signals(staged) == []


def test_a_rescan_under_a_new_rule_version_retires_what_the_new_rule_drops_but_not_decisions(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sz")
    ref = _mail(world, 1, "Trailer", "BPC-2026-01107 approved. Also the Temp Fence Permit.")
    _sweeper(staged).sweep(PRINCIPAL_A)
    by_constraint = {s.constraint_id: s for s in _signals(staged)}
    assert set(by_constraint) == {TRAILER, FENCE}
    assert _decide(staged, by_constraint[TRAILER].signal_id, "confirm")[0]["outcome"] == "confirmed"

    # The item's text no longer supports either pair, and the rule version moves.
    with staged.begin() as connection:
        connection.execute(
            update(communication_messages)
            .where(communication_messages.c.message_id == ref)
            .values(search_text="Nothing relevant now.", search_text_sha256="d" * 64)
        )
    monkeypatch.setattr(sweep_module, "RULE_VERSION", "constraint_signal_v4")
    _sweeper(staged, clock=LATER + timedelta(days=1)).sweep(PRINCIPAL_A)
    remaining = {s.constraint_id: s.state for s in _signals(staged)}
    assert remaining == {TRAILER: "confirmed"}  # the undecided one went; the decision stayed


def test_an_undecided_old_rule_signal_whose_item_left_the_window_is_removed(
    staged: Engine,
) -> None:
    """Only an undecided signal of an older rule for an item older than the window goes.

    Such an item is never rescanned, so nothing else could ever clear it. A
    current-rule signal stays however old its item, and a decided one is kept.
    """
    world = World(staged, principal_id=PRINCIPAL_A, tag="ex")
    _mail(world, 1, "Trailer", "BPC-2026-01107 approved. Also the Temp Fence Permit.")
    _mail(world, 2, "Fence", "The Temp Fence Permit is issued.", day=21)
    _sweeper(staged).sweep(PRINCIPAL_A)
    rows = _signals(staged)
    assert len(rows) == 3
    first, second, third = rows
    assert _decide(staged, second.signal_id, "dismiss")[0]["outcome"] == "dismissed"
    with staged.begin() as connection:
        old = NOW - timedelta(days=200)
        connection.execute(
            update(constraint_signals)
            .where(constraint_signals.c.signal_id.in_([first.signal_id, second.signal_id]))
            .values(rule_version="constraint_signal_v0", item_time=old, created_at=old)
        )
        connection.execute(
            update(constraint_signals)
            .where(constraint_signals.c.signal_id == third.signal_id)
            .values(item_time=old, created_at=old)
        )
    report = _sweeper(staged, clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["signals_expired"] == 1
    remaining = {s.signal_id: (s.state, s.rule_version) for s in _signals(staged)}
    assert first.signal_id not in remaining  # undecided, older rule, outside the window
    assert remaining[second.signal_id] == ("dismissed", "constraint_signal_v0")  # decided
    assert remaining[third.signal_id] == ("new", RULE_VERSION)  # current rule, kept


# --- the sweep: meeting notes ---------------------------------------------------------


def test_a_meeting_note_that_discusses_a_constraint_is_flagged(staged: Engine) -> None:
    note = _note(
        staged,
        title="OAC weekly",
        body="Discussed the switchgear submittal review; RFI-114 response due Friday.",
        project_id=PROJECT_A,
        when=NOW - timedelta(days=2),
    )
    report = _sweeper(staged).sweep(PRINCIPAL_A)
    assert report.counts["notes_scanned"] == 1
    signal = _signals(staged)[0]
    assert (signal.item_kind, signal.item_ref, signal.constraint_id) == (
        "meeting_note_version",
        note,
        SWITCHGEAR,
    )


def test_a_project_meeting_note_that_reads_like_a_constraint_is_a_candidate(staged: Engine) -> None:
    _note(
        staged,
        title="Site coordination",
        body="The generator pad is blocked by the gas line conflict, still unresolved.",
        project_id=PROJECT_A,
        when=NOW - timedelta(days=1),
    )
    _sweeper(staged).sweep(PRINCIPAL_A)
    candidate = _signals(staged)[0]
    assert (candidate.signal_kind, candidate.constraint_id, candidate.project_id) == (
        "candidate",
        None,
        PROJECT_A,
    )
    assert candidate.reasons == ["candidate_language"]


def test_a_note_of_a_meeting_with_no_project_is_never_a_candidate(staged: Engine) -> None:
    _note(
        staged,
        title="Coordination",
        body="Blocked and delayed, still outstanding and unresolved.",
        project_id=None,
        when=NOW - timedelta(days=1),
    )
    _sweeper(staged).sweep(PRINCIPAL_A)
    assert _signals(staged) == []


# --- a decision is final --------------------------------------------------------------


def _decide(
    engine: Engine, signal_id: str, decision: str, version: int = 1, principal: str = PRINCIPAL_A
) -> list[dict[str, object]]:
    with SqlAlchemyConstraintManagementUnitOfWork(engine) as work:
        repository = work.constraints
        assert isinstance(repository, SqlConstraintManagementRepository)
        return repository.review_signals(
            principal,
            PROJECT_A,
            [{"signal_id": signal_id, "decision": decision, "expected_version": version}],
            origin="client",
            actor="assistant",
            at=LATER,
        )


def test_a_dismissed_pair_is_never_flagged_again_even_under_a_new_rule_version(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sg")
    _mail(world, 1, "Trailer", "BPC-2026-01107 approved.")
    _sweeper(staged).sweep(PRINCIPAL_A)
    signal = _signals(staged)[0]
    assert _decide(staged, signal.signal_id, "dismiss")[0]["outcome"] == "dismissed"

    monkeypatch.setattr(sweep_module, "RULE_VERSION", "constraint_signal_v4")
    report = _sweeper(staged, clock=LATER + timedelta(days=1)).sweep(PRINCIPAL_A)
    assert report.counts["messages_scanned"] == 1  # the new rule version rescans it
    after = _signals(staged)
    assert len(after) == 1
    assert (after[0].state, after[0].version, after[0].rule_version) == (
        "dismissed",
        signal.version + 1,
        RULE_VERSION,
    )
    assert report.counts.get("signals_created", 0) == 0


def test_an_undecided_signal_is_refreshed_by_a_new_rule_version(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="sh")
    _mail(world, 1, "Trailer", "BPC-2026-01107 approved.")
    _sweeper(staged).sweep(PRINCIPAL_A)
    monkeypatch.setattr(sweep_module, "RULE_VERSION", "constraint_signal_v4")
    report = _sweeper(staged, clock=LATER + timedelta(days=1)).sweep(PRINCIPAL_A)
    assert report.counts["signals_refreshed"] == 1
    assert _signals(staged)[0].rule_version == "constraint_signal_v4"


# --- review -----------------------------------------------------------------------------


def _flag_one(engine: Engine) -> tuple[Any, str]:
    world = World(engine, principal_id=PRINCIPAL_A, tag="sr")
    ref = _mail(world, 1, "Trailer", "BPC-2026-01107 approved.")
    _sweeper(engine).sweep(PRINCIPAL_A)
    return _signals(engine)[0], ref


def test_a_confirmation_links_the_item_as_evidence_and_leaves_the_constraint_alone(
    staged: Engine,
) -> None:
    signal, ref = _flag_one(staged)
    with staged.begin() as connection:
        before = connection.execute(
            select(project_constraints.c.version).where(
                project_constraints.c.constraint_id == TRAILER
            )
        ).scalar_one()
        receipts_before = connection.execute(
            select(func.count()).select_from(project_constraint_history)
        ).scalar_one()

    answer = _decide(staged, signal.signal_id, "confirm")[0]
    assert answer["outcome"] == "confirmed"
    assert answer["version"] == 2
    link_id = answer["evidence_link_id"]

    with staged.begin() as connection:
        link = connection.execute(
            select(project_constraint_evidence_links).where(
                project_constraint_evidence_links.c.evidence_link_id == link_id
            )
        ).one()
        assert (link.constraint_id, link.evidence_kind, link.evidence_ref, link.role) == (
            TRAILER,
            "communication_message",
            ref,
            "reference",
        )
        receipt = connection.execute(
            select(project_constraint_history).where(
                project_constraint_history.c.history_id == link.created_by_history_id
            )
        ).one()
        assert (
            receipt.operation,
            receipt.outcome,
            receipt.before_version,
            receipt.after_version,
        ) == (
            "update",
            "no_op",
            before,
            before,
        )
        assert receipt.revision_id is None
        assert receipt.actor == "assistant"
        assert (
            connection.execute(
                select(func.count()).select_from(project_constraint_history)
            ).scalar_one()
            == receipts_before + 1
        )
        assert (
            connection.execute(
                select(project_constraints.c.version).where(
                    project_constraints.c.constraint_id == TRAILER
                )
            ).scalar_one()
            == before
        )

    stored = _signals(staged)[0]
    assert (stored.state, stored.evidence_link_id, stored.reviewed_origin) == (
        "confirmed",
        link_id,
        "client",
    )


def test_a_repeated_or_opposite_decision_is_an_outcome_not_a_second_write(staged: Engine) -> None:
    signal, _ = _flag_one(staged)
    assert _decide(staged, signal.signal_id, "confirm")[0]["outcome"] == "confirmed"
    assert _decide(staged, signal.signal_id, "confirm", version=2)[0]["outcome"] == "unchanged"
    assert (
        _decide(staged, signal.signal_id, "dismiss", version=2)[0]["outcome"] == "already_decided"
    )
    assert _count(staged, project_constraint_evidence_links) == 1


def test_a_stale_version_or_a_missing_signal_is_that_decisions_outcome(staged: Engine) -> None:
    signal, _ = _flag_one(staged)
    assert _decide(staged, signal.signal_id, "dismiss", version=7)[0]["outcome"] == "stale"
    assert _signals(staged)[0].state == "new"
    absent = issue_identifier(IdKind.CONSTRAINT_SIGNAL)
    assert _decide(staged, absent, "dismiss")[0]["outcome"] == "not_found"


def test_a_batch_decides_each_signal_on_its_own(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="ss")
    _mail(world, 1, "Trailer", "BPC-2026-01107 approved.")
    _mail(world, 2, "Fence", "The Temp Fence Permit is issued.", day=21)
    _sweeper(staged).sweep(PRINCIPAL_A)
    first, second = _signals(staged)
    with SqlAlchemyConstraintManagementUnitOfWork(staged) as work:
        repository = work.constraints
        assert isinstance(repository, SqlConstraintManagementRepository)
        answers = repository.review_signals(
            PRINCIPAL_A,
            PROJECT_A,
            [
                {"signal_id": first.signal_id, "decision": "confirm", "expected_version": 9},
                {"signal_id": second.signal_id, "decision": "dismiss", "expected_version": 1},
            ],
            origin="operator",
            actor="principal",
            at=LATER,
        )
    assert [a["outcome"] for a in answers] == ["stale", "dismissed"]
    assert {s.signal_id: s.state for s in _signals(staged)} == {
        first.signal_id: "new",
        second.signal_id: "dismissed",
    }


def test_confirming_a_candidate_marks_it_without_linking_anything(staged: Engine) -> None:
    _note(
        staged,
        title="Site coordination",
        body="The generator pad is blocked by the gas line conflict, still unresolved.",
        project_id=PROJECT_A,
        when=NOW - timedelta(days=1),
    )
    _sweeper(staged).sweep(PRINCIPAL_A)
    candidate = _signals(staged)[0]
    answer = _decide(staged, candidate.signal_id, "confirm")[0]
    assert answer["outcome"] == "confirmed"
    assert "evidence_link_id" not in answer
    assert _count(staged, project_constraint_evidence_links) == 0


def test_a_confirmation_of_an_item_the_constraint_already_links_reuses_that_link(
    staged: Engine,
) -> None:
    signal, ref = _flag_one(staged)
    receipt = issue_identifier(IdKind.PROJECT_CONSTRAINT_HISTORY)
    link = issue_identifier(IdKind.PROJECT_CONSTRAINT_EVIDENCE_LINK)
    with staged.begin() as connection:
        connection.execute(
            project_constraint_history.insert().values(
                history_id=receipt,
                principal_id=PRINCIPAL_A,
                project_id=PROJECT_A,
                constraint_id=TRAILER,
                operation="update",
                actor="principal",
                outcome="no_op",
                before_version=2,
                after_version=2,
                occurred_at=NOW,
                recorded_at=NOW,
            )
        )
        connection.execute(
            project_constraint_evidence_links.insert().values(
                evidence_link_id=link,
                principal_id=PRINCIPAL_A,
                project_id=PROJECT_A,
                constraint_id=TRAILER,
                evidence_kind="communication_message",
                evidence_ref=ref,
                role="reference",
                created_by_history_id=receipt,
                created_at=NOW,
            )
        )
        receipts = connection.execute(
            select(func.count()).select_from(project_constraint_history)
        ).scalar_one()
    answer = _decide(staged, signal.signal_id, "confirm")[0]
    assert (answer["outcome"], answer["evidence_link_id"]) == ("confirmed", link)
    assert _count(staged, project_constraint_evidence_links) == 1
    assert _count(staged, project_constraint_history) == receipts


# --- list ------------------------------------------------------------------------------


def _list(
    engine: Engine, principal: str = PRINCIPAL_A, **kwargs: object
) -> dict[str, object] | None:
    values: dict[str, object] = {
        "state": "new",
        "signal_kind": None,
        "constraint_id": None,
        "limit": 50,
        "cursor": None,
    }
    values.update(kwargs)
    with SqlAlchemyConstraintManagementUnitOfWork(engine) as work:
        repository = work.constraints
        assert isinstance(repository, SqlConstraintManagementRepository)
        return repository.list_signals(principal, PROJECT_A, **values)  # type: ignore[arg-type]


def test_list_defaults_to_undecided_and_carries_the_item_and_constraint(staged: Engine) -> None:
    signal, ref = _flag_one(staged)
    page = _list(staged)
    assert page is not None
    [listed] = page["signals"]  # type: ignore[misc]
    assert listed["signal_id"] == signal.signal_id
    assert listed["item"]["item_ref"] == ref  # type: ignore[index]
    assert listed["item"]["title"] == "Trailer"  # type: ignore[index]
    assert listed["constraint"]["constraint_code"] == "PRMT.03"  # type: ignore[index]
    assert listed["reasons"] and "text" not in listed

    _decide(staged, signal.signal_id, "dismiss")
    assert _list(staged)["signals"] == []  # type: ignore[index]
    assert len(_list(staged, state=None)["signals"]) == 1  # type: ignore[index,arg-type]
    assert len(_list(staged, state="dismissed")["signals"]) == 1  # type: ignore[index,arg-type]


def test_list_pages_newest_item_first_and_filters(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="st")
    _mail(world, 1, "Trailer", "BPC-2026-01107 approved.", day=18)
    _mail(world, 2, "Fence", "The Temp Fence Permit is issued.", day=19)
    _mail(world, 3, "Switchgear", "RFI-114 is open.", day=20)
    _sweeper(staged).sweep(PRINCIPAL_A)
    first = _list(staged, limit=2)
    assert first is not None and first["next_cursor"] is not None
    assert [s["constraint"]["constraint_code"] for s in first["signals"]] == ["DSGN.07", "PRMT.05"]  # type: ignore[index,union-attr]
    second = _list(staged, limit=2, cursor=first["next_cursor"])
    assert second is not None and second["next_cursor"] is None
    assert [s["constraint"]["constraint_code"] for s in second["signals"]] == ["PRMT.03"]  # type: ignore[index,union-attr]
    only = _list(staged, constraint_id=FENCE)
    assert only is not None and len(only["signals"]) == 1  # type: ignore[arg-type]
    assert _list(staged, cursor=issue_identifier(IdKind.CONSTRAINT_SIGNAL)) is None


# --- isolation --------------------------------------------------------------------------


def test_another_principal_sees_nothing_and_decides_nothing(staged: Engine) -> None:
    signal, _ = _flag_one(staged)
    page = _list(staged, principal=PRINCIPAL_B)
    assert page is not None and page["signals"] == []
    assert (
        _decide(staged, signal.signal_id, "dismiss", principal=PRINCIPAL_B)[0]["outcome"]
        == "not_found"
    )
    assert _signals(staged)[0].state == "new"


def test_the_sweep_for_another_principal_reads_none_of_these_items(staged: Engine) -> None:
    World(staged, principal_id=PRINCIPAL_A, tag="su").message(
        1,
        subject="Trailer",
        text="BPC-2026-01107 approved.",
        when=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
    )
    report = _sweeper(staged).sweep(PRINCIPAL_B)
    assert report.counts.get("messages_scanned", 0) == 0
    assert _signals(staged) == []


def test_the_fixture_constants_are_the_ones_the_adapter_uses() -> None:
    assert _published().category_id == CATEGORY_A
