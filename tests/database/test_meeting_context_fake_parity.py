"""WP5-S3: the FAST fakes the context assembler is tested over answer as PostgreSQL does.

`tests/unit/test_meeting_context_assembly.py` runs `MeetingContextReads` over
the conftest Meeting fake (`read_context_inputs`) and `FakeCommunications`
(`context_self_addresses`, `bridge_participant_addresses`,
`list_message_identifiers`; the candidate statement is canned there). Here the
same inputs go to both and the answers are compared:

* the communications rows are written to PostgreSQL through the real
  repositories, read back, and copied into the fake, so both hold the same rows;
* the Meetings are made by the same `MeetingApplication.create_meeting` calls
  over the fake unit of work and over the SQL one, and compared with their
  generated ids aligned.

Every identifier, address and text here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from sqlalchemy import Engine, insert

from my_pa.application.meetings import MeetingApplication
from my_pa.contracts.ports import MeetingContextInput, MeetingProviderReviewMarkRecord
from my_pa.domain.communications.addresses import bridge_pattern
from my_pa.domain.communications.identifiers import IDENTIFIER_VERSION
from my_pa.domain.meeting.context import IDENTIFIER_SCAN_CHARACTERS
from my_pa.domain.meeting.model import MeetingCreateRequest, normalize_attendee
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.tables import meeting_provider_review_marks
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import FakeUnitOfWork, World
from tests.contract.test_meeting_mcp import _insert_partition
from tests.database.communications_search_world import World as MailWorld
from tests.database.communications_search_world import at
from tests.unit.communications_ingest_fakes import FakeCommunications, IngestWorld

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 11, 21, 12, tzinfo=UTC)
APP: Final = MeetingApplication()
PATTERN: Final = bridge_pattern()


def _unit(engine: Engine) -> SqlAlchemyUnitOfWork:
    return SqlAlchemyUnitOfWork(engine, audit=SqlAlchemyAuditSink(engine))


@pytest.fixture
def principal(migrated_engine: Engine) -> Iterator[str]:
    with migrated_engine.begin() as connection:
        yield _insert_partition(connection).principal.principal_id


def _copy_into_fake(engine: Engine, principal_id: str, message_ids: list[str]) -> IngestWorld:
    world = IngestWorld()
    fake = FakeCommunications(world)
    with _unit(engine) as unit:
        sql = unit.communications
        for message in sql.list_messages(principal_id, message_ids):
            fake.insert_message(principal_id, message)
            for item in sql.list_items(principal_id, message.message_id):
                fake.insert_item(principal_id, item)
            for observation in sql.list_observations(principal_id, message.message_id):
                fake.insert_observation(principal_id, observation)
            fake.insert_participants(
                principal_id, sql.list_participants(principal_id, message.message_id)
            )
            fake.insert_identifiers(
                principal_id, sql.list_identifiers(principal_id, message.message_id)
            )
    return world


def test_the_communications_context_reads_answer_alike(
    migrated_engine: Engine, principal: str
) -> None:
    mail = MailWorld(migrated_engine, principal_id=principal, tag="p")
    other = MailWorld(migrated_engine, tag="q")
    ids = [
        mail.message(
            1,
            subject="RFI 7",
            text="RFI 8 and CO 2",
            when=at(17, 10),
            participants=(("from", "owner.b@example.test"), ("to", "straße@example.test")),
            lanes=(("sent", "verified"),),
        ),
        mail.message(
            2,
            subject="Plain",
            text="RFI 7",
            when=at(17, 11),
            participants=(("from", "owner.a@example.test"),),
            lanes=(("inbox", "verified"), ("sent", "unverified_lane_claim")),
        ),
        mail.message(
            3,
            subject="Plain",
            text="x",
            when=at(17, 12),
            participants=(
                ("from", "ꭰꭱ@example.test"),
                ("cc", "οδος@example.test"),
                # Needs no bridge (its casefold is itself): read by neither (F-4).
                ("cc", "café@example.test"),
            ),
        ),
        mail.message(
            4,
            subject="Plain",
            text="x",
            when=at(17, 13),
            participants=(("from", "inbox.only@example.test"),),
        ),
    ]
    other.message(
        1,
        subject="Foreign",
        text="RFI 7",
        when=at(17, 10),
        participants=(("from", "foreign@example.test"),),
        lanes=(("sent", "verified"),),
    )
    fake = FakeCommunications(_copy_into_fake(migrated_engine, principal, ids))
    with _unit(migrated_engine) as unit:
        sql = unit.communications
        for limit in (1, 2, 20):
            assert fake.context_self_addresses(principal, limit=limit) == (
                sql.context_self_addresses(principal, limit=limit)
            )
            assert fake.bridge_participant_addresses(principal, pattern=PATTERN, limit=limit) == (
                sql.bridge_participant_addresses(principal, pattern=PATTERN, limit=limit)
            )
        # Ruling B-3: a verified sent lane exists, so only its sender is the owner.
        owner = sql.context_self_addresses(principal, limit=20)
        assert (owner.addresses, owner.total, owner.verified) == (
            ("owner.b@example.test",),
            1,
            True,
        )
        assert sql.bridge_participant_addresses(principal, pattern=PATTERN, limit=20) == (
            "straße@example.test",
            "οδος@example.test",
            "ꭰꭱ@example.test",
        )
        for kind in ("rfi", "co", "gmp"):
            assert dict(
                fake.list_message_identifiers(principal, ids, kind=kind, version=IDENTIFIER_VERSION)
            ) == dict(
                sql.list_message_identifiers(principal, ids, kind=kind, version=IDENTIFIER_VERSION)
            )


@pytest.mark.parametrize(
    ("lanes", "expected"),
    [
        pytest.param(
            (("sent", "unverified_lane_claim"),),
            (("owner.a@example.test", "owner.b@example.test", "owner.c@example.test"), 3, False),
            id="unverified-only",
        ),
        pytest.param((("inbox", "verified"),), ((), 0, False), id="none"),
    ],
)
def test_the_self_address_tiers_answer_alike(
    migrated_engine: Engine,
    principal: str,
    lanes: tuple[tuple[str, str], ...],
    expected: tuple[tuple[str, ...], int, bool],
) -> None:
    """`self_from_sent_lane_v3` with no verified sent lane: the fallback tier, or none."""
    mail = MailWorld(migrated_engine, principal_id=principal, tag="t")
    ids = [
        mail.message(
            n,
            subject="Plain",
            text="x",
            when=at(17, 10 + n),
            participants=(("from", f"owner.{letter}@example.test"), ("to", "to@example.test")),
            lanes=lanes,
        )
        for n, letter in enumerate("cab", start=1)
    ]
    fake = FakeCommunications(_copy_into_fake(migrated_engine, principal, ids))
    with _unit(migrated_engine) as unit:
        sql = unit.communications
        owner = sql.context_self_addresses(principal, limit=20)
        assert (owner.addresses, owner.total, owner.verified) == expected
        for limit in (1, 2, 20):
            assert fake.context_self_addresses(principal, limit=limit) == (
                sql.context_self_addresses(principal, limit=limit)
            )


@pytest.mark.parametrize("verification", ["verified", "unverified_lane_claim"])
def test_the_self_set_is_the_acting_address_of_the_sent_lane(
    migrated_engine: Engine, principal: str, verification: str
) -> None:
    """WP-SELFADDR (`self_from_sent_lane_v3`): `sender` when present, else `from`.

    A send on behalf of a colleague (`from` the colleague, `sender` the owner)
    adds the owner, never the colleague; a message with no `sender` row falls
    back to its `from`; the colleague's own mail is not in the sent lane.
    """
    owner, alias, colleague = (
        "owner.self@example.test",
        "owner.alias@example.test",
        "colleague@example.test",
    )
    mail = MailWorld(migrated_engine, principal_id=principal, tag="o")
    sent = (("sent", verification),)
    shapes: list[tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]] = [
        ((("from", colleague), ("sender", owner), ("to", "to@example.test")), sent),
        ((("from", alias), ("to", "to@example.test")), sent),
        ((("from", colleague), ("sender", colleague), ("to", owner)), (("inbox", "verified"),)),
    ]
    ids = [
        mail.message(
            n, subject="Plain", text="x", when=at(17, 10 + n), participants=shape, lanes=lanes
        )
        for n, (shape, lanes) in enumerate(shapes, start=1)
    ]
    fake = FakeCommunications(_copy_into_fake(migrated_engine, principal, ids))
    with _unit(migrated_engine) as unit:
        sql = unit.communications
        found = sql.context_self_addresses(principal, limit=20)
        assert (found.addresses, found.total, found.verified) == (
            (alias, owner),
            2,
            verification == "verified",
        )
        for limit in (1, 20):
            assert fake.context_self_addresses(principal, limit=limit) == (
                sql.context_self_addresses(principal, limit=limit)
            )


_OWNER: Final = "owner.self@example.test"
_COLLEAGUE: Final = "colleague@example.test"
_BOUNCE: Final = "list-bounces@lists.example.test"
_SENT_V: Final = ("sent", "verified")
_SENT_U: Final = ("sent", "unverified_lane_claim")
_INBOX: Final = ("inbox", "verified")


@pytest.mark.parametrize(
    ("lanes", "participants", "carriers", "expected"),
    [
        pytest.param(  # the sent copy's `sender`; the echo's bounce is never read
            (_SENT_V, _INBOX),
            (("from", _OWNER), ("sender", _OWNER), ("sender", _BOUNCE)),
            ((0, 1), (0,), (1,)),
            ((_OWNER,), 1, True),
            id="echo_after_sent_with_sender",
        ),
        pytest.param(  # the echo stored first; the sent copy carries its own `sender`
            (_INBOX, _SENT_V),
            (("from", _OWNER), ("sender", _BOUNCE), ("sender", _OWNER)),
            ((0, 1), (0,), (1,)),
            ((_OWNER,), 1, True),
            id="echo_before_sent_with_sender",
        ),
        pytest.param(  # the sent copy has no `sender`: its own `from`
            (_SENT_V, _INBOX),
            (("from", _OWNER), ("sender", _BOUNCE)),
            ((0, 1), (1,)),
            ((_OWNER,), 1, True),
            id="echo_after_sent_without_sender",
        ),
        pytest.param(  # the echo first, the sent copy no `sender`: its own `from`
            (_INBOX, _SENT_U),
            (("from", _OWNER), ("sender", _BOUNCE)),
            ((0, 1), (0,)),
            ((_OWNER,), 1, False),
            id="echo_before_sent_without_sender",
        ),
        pytest.param(  # the prod pattern: on behalf, the inbox copy stored first (all its rows)
            (_INBOX, _SENT_V),
            (("from", _COLLEAGUE), ("sender", _OWNER)),
            ((0, 1), (0, 1)),
            ((_OWNER,), 1, True),
            id="on_behalf_inbox_copy_first",
        ),
        pytest.param(  # the tier is the sent observation's, not the row's contributor
            (_SENT_U, _SENT_V),
            (("from", _OWNER), ("sender", _OWNER)),
            ((0, 1), (0, 1)),
            ((_OWNER,), 1, True),
            id="verified_tier_though_an_unverified_copy_contributed",
        ),
        pytest.param(  # ... and an inbox copy contributed the row
            (_INBOX, _SENT_V),
            (("from", _OWNER),),
            ((0, 1),),
            ((_OWNER,), 1, True),
            id="verified_tier_though_an_inbox_copy_contributed",
        ),
    ],
)
def test_the_self_set_reads_each_sent_observation_s_own_participants(
    migrated_engine: Engine,
    principal: str,
    lanes: tuple[tuple[str, str], ...],
    participants: tuple[tuple[str, str], ...],
    carriers: tuple[tuple[int, ...], ...],
    expected: tuple[tuple[str, ...], int, bool],
) -> None:
    """C2: per sent observation, its own `sender` else `from`, in its own tier; fake alike."""
    mail = MailWorld(migrated_engine, principal_id=principal, tag="e")
    ids = [
        mail.message(
            1,
            subject="Agenda",
            text="x",
            when=at(17, 10),
            participants=participants,
            lanes=lanes,
            carriers=carriers,
        )
    ]
    fake = FakeCommunications(_copy_into_fake(migrated_engine, principal, ids))
    with _unit(migrated_engine) as unit:
        sql = unit.communications
        found = sql.context_self_addresses(principal, limit=20)
        assert (found.addresses, found.total, found.verified) == expected
        for limit in (1, 20):
            assert fake.context_self_addresses(principal, limit=limit) == (
                sql.context_self_addresses(principal, limit=limit)
            )
        facts = sql.list_status_facts(principal, message_ids=ids)
        assert facts == fake.list_status_facts(principal, message_ids=ids)
        assert (facts[0].sent_lane, facts[0].sent_acting) == (True, (_OWNER,))


def _requests(project_id: str | None) -> list[MeetingCreateRequest]:
    long_text = "RFI 1 " + "z" * IDENTIFIER_SCAN_CHARACTERS
    start = NOW - timedelta(hours=3)
    return [
        MeetingCreateRequest(
            title="Slab pour RFI 5",
            start_at=start,
            end_at=start + timedelta(hours=1),
            timezone_name="UTC",
            series_title="Synthetic parity series",
            description=long_text,
            project_id=project_id,
            attendees=(
                normalize_attendee(email="Straße@Example.TEST", is_organizer=True),
                normalize_attendee(email="b.parity@example.test"),
                normalize_attendee(display_name="Synthetic guest"),
            ),
            notes_markdown="Notes CO 3",
            prep_markdown=long_text,
        ),
        MeetingCreateRequest(title="Bare", start_at=start, timezone_name="UTC"),
    ]


def _aligned(answers: tuple[MeetingContextInput, ...]) -> list[MeetingContextInput]:
    """The answers with their generated ids and instants replaced by positions."""
    out = []
    for index, answer in enumerate(answers):
        out.append(
            replace(
                answer,
                meeting_id=f"m{index}",
                meeting_series_id=None if answer.meeting_series_id is None else "s",
                # Both order by the organizer, then the generated attendee id:
                # aligned here by a content order instead.
                attendees=tuple(
                    attendee.model_copy(update={"attendee_id": "a"})
                    for attendee in sorted(
                        answer.attendees,
                        key=lambda a: (not a.is_organizer, a.email or "", a.display_name or ""),
                    )
                ),
            )
        )
    return out


def test_the_meeting_context_inputs_answer_alike(migrated_engine: Engine, principal: str) -> None:
    fake_world = World()
    fake_unit = FakeUnitOfWork(fake_world)
    fake_ids = [
        APP.create_meeting(fake_unit, principal, request, f"par-{n}", NOW).meeting.meeting_id
        for n, request in enumerate(_requests(None))
    ]
    sql_ids = []
    for n, request in enumerate(_requests(None)):
        with _unit(migrated_engine) as unit:
            sql_ids.append(
                APP.create_meeting(unit, principal, request, f"par-{n}", NOW).meeting.meeting_id
            )
    fake_world.meeting_provider_review_marks[(principal, fake_ids[1])] = (
        MeetingProviderReviewMarkRecord(meeting_id=fake_ids[1], marked_at=NOW)
    )
    with migrated_engine.begin() as connection:
        connection.execute(
            insert(meeting_provider_review_marks).values(
                principal_id=principal, meeting_id=sql_ids[1], marked_at=NOW
            )
        )
    unknown = "mtg_" + "0" * 26
    fake = fake_unit.meetings.read_context_inputs(
        principal, [fake_ids[1], unknown, fake_ids[0], fake_ids[1]]
    )
    with _unit(migrated_engine) as unit:
        sql = unit.meetings.read_context_inputs(
            principal, [sql_ids[1], unknown, sql_ids[0], sql_ids[1]]
        )
    assert len(sql) == 2
    assert _aligned(fake) == _aligned(sql)
    assert sql[1].prep is not None and sql[1].prep.truncated
    assert sql[0].review_marked


def test_the_title_term_frequencies_answer_alike(migrated_engine: Engine, principal: str) -> None:
    """WP-RANK: the fake's whole-word model agrees with the `english` count on unstemmed words."""
    mail = MailWorld(migrated_engine, principal_id=principal, tag="f")
    other = MailWorld(migrated_engine, tag="g")
    shapes = [
        ("Girder", "girder and plinth"),
        ("Plinth", "PLINTH only"),
        ("Plain", "louver"),
        (None, "girder"),
        ("Plain", None),
    ]
    ids = [
        mail.message(n, subject=subject, text=text, when=at(17, 10 + n))
        for n, (subject, text) in enumerate(shapes, start=1)
    ]
    other.message(1, subject="Girder", text="girder", when=at(17, 10))
    fake = FakeCommunications(_copy_into_fake(migrated_engine, principal, ids))
    terms = ["Girder", "plinth", "Louver", "Corbel"]
    with _unit(migrated_engine) as unit:
        sql = unit.communications.title_term_frequencies(principal, terms)
    assert sql == fake.title_term_frequencies(principal, terms)
    assert (sql.total, dict(sql.by_term)) == (
        5,
        {"Girder": 2, "plinth": 2, "Louver": 1, "Corbel": 0},
    )


def _history_requests(series_id: str | None) -> list[MeetingCreateRequest]:
    """WP-SERIESCTX: a series, same-titled Meetings, a non-ASCII title, notes and prep."""
    start = NOW - timedelta(days=1)

    def at_day(days: int, title: str, **fields: object) -> MeetingCreateRequest:
        return MeetingCreateRequest(
            title=title,
            start_at=start - timedelta(days=days),
            timezone_name="UTC",
            **fields,  # type: ignore[arg-type]
        )

    guest = (normalize_attendee(email="Guest.Parity@Example.TEST"),)
    return [
        at_day(3, "Canceled:  weekly OAC", attendees=guest, notes_markdown="Notes one"),
        at_day(4, "Straße review", attendees=guest, prep_markdown="Prep one"),
        at_day(5, "Weekly OAC 2", attendees=guest),
        at_day(200, "Weekly OAC", attendees=guest),
        at_day(2, "Other title", meeting_series_id=series_id, notes_markdown="Notes two"),
    ]


def test_the_history_reads_answer_alike(migrated_engine: Engine, principal: str) -> None:
    """The fake's candidate prefilter and heads agree with the statements (WP-SERIESCTX)."""
    from my_pa.domain.meeting.context import (
        HistoryTarget,
        history_window,
        normalized_meeting_title,
    )

    seed = MeetingCreateRequest(
        title="Weekly OAC",
        start_at=NOW - timedelta(days=10),
        timezone_name="UTC",
        series_title="Synthetic history series",
    )
    fake_world = World()
    fake_unit = FakeUnitOfWork(fake_world)
    fake_seed = APP.create_meeting(fake_unit, principal, seed, "hist-seed", NOW).meeting
    with _unit(migrated_engine) as unit:
        sql_seed = APP.create_meeting(unit, principal, seed, "hist-seed", NOW).meeting
    fake_ids = [fake_seed.meeting_id] + [
        APP.create_meeting(fake_unit, principal, request, f"hist-{n}", NOW).meeting.meeting_id
        for n, request in enumerate(_history_requests(fake_seed.meeting_series_id))
    ]
    sql_ids = [sql_seed.meeting_id]
    for n, request in enumerate(_history_requests(sql_seed.meeting_series_id)):
        with _unit(migrated_engine) as unit:
            sql_ids.append(
                APP.create_meeting(unit, principal, request, f"hist-{n}", NOW).meeting.meeting_id
            )

    def targets(series_id: str | None) -> list[HistoryTarget]:
        return [
            HistoryTarget(
                meeting_id="mtg_" + "0" * 26,
                meeting_series_id=series_id,
                title_key=normalized_meeting_title(title),
                window=history_window(NOW, NOW),
                entity_ids=frozenset(),
                emails=frozenset(),
            )
            for title in ("Weekly OAC", "STRASSE REVIEW", "Canceled:")
        ]

    def aligned(ids: list[str], rows: tuple[object, ...]) -> list[tuple[object, ...]]:
        position = {meeting_id: n for n, meeting_id in enumerate(ids)}
        return [
            (
                row.ordinal,  # type: ignore[attr-defined]
                position[row.occurrence.meeting_id],  # type: ignore[attr-defined]
                row.occurrence.meeting_series_id is not None,  # type: ignore[attr-defined]
                row.occurrence.title,  # type: ignore[attr-defined]
                row.occurrence.start_at,  # type: ignore[attr-defined]
                sorted(row.occurrence.emails),  # type: ignore[attr-defined]
            )
            for row in rows
        ]

    fake_rows = fake_unit.meetings.context_history_candidates(
        principal, targets(fake_seed.meeting_series_id)
    )
    with _unit(migrated_engine) as unit:
        sql_rows = unit.meetings.context_history_candidates(
            principal, targets(sql_seed.meeting_series_id)
        )
    assert aligned(sql_ids, sql_rows) == aligned(fake_ids, fake_rows)
    # The series' seed and other occurrence; the same title; the non-ASCII title
    # passed to both targets; never `Weekly OAC 2`, nor one 201 days back.
    assert sorted({row[1] for row in aligned(sql_ids, sql_rows)}) == [0, 1, 2, 5]

    def heads(ids: list[str], found: tuple[object, ...]) -> list[tuple[object, ...]]:
        position = {meeting_id: n for n, meeting_id in enumerate(ids)}
        return sorted(
            (
                position[head.meeting_id],  # type: ignore[attr-defined]
                None if head.prep is None else head.prep.version_number,  # type: ignore[attr-defined]
                None
                if head.note is None  # type: ignore[attr-defined]
                else (head.note.version_number, head.note.character_count, head.note.is_current),  # type: ignore[attr-defined]
            )
            for head in found
        )

    fake_heads = fake_unit.meetings.context_history_heads(principal, fake_ids)
    with _unit(migrated_engine) as unit:
        sql_heads = unit.meetings.context_history_heads(principal, sql_ids)
    assert heads(sql_ids, sql_heads) == heads(fake_ids, fake_heads)
    assert heads(sql_ids, sql_heads) == [
        (1, None, (1, len("Notes one"), True)),
        (2, 1, None),
        (5, None, (1, len("Notes two"), True)),
    ]
