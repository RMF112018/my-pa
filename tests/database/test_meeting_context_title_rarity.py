"""WP-RANK: title-terms rule v2 (`meeting_title_terms_v2`) on PostgreSQL.

The `database` tier, run on the C and the en_US.UTF-8 clusters alike, through
`MeetingContextReads` over the real unit of work (the scene of
`test_meeting_context_communications.py`, whose corpus is padded with 500
neutral messages outside every window). Proved here:

* the signature scenario: a company word in most messages, a project code in
  some, two rare topic words in the title. The unrelated same-project email no
  longer matches `strong` and ranks below the Meeting's own invite and its
  topic emails;
* each class boundary, exactly: 2% distinctive, just over common, 20% common,
  just over ubiquitous;
* stemming parity: the rarity count is the number of messages the title match
  finds, under the same `english` normalization;
* a retired fixture message is in neither the count nor the total;
* an all-common title matches `weak` only, below a participant-only match;
  an all-ubiquitous title matches nothing by its title;
* a one-term title: strong when the term is distinctive, weak when common;
  a distinctive word beside an absent one is not the whole title (weak);
* the rarity counts cost one statement per call, for 1 Meeting as for 10.

Every word, subject, text, address and number here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Final

import pytest
from sqlalchemy import select

from my_pa.application.meeting_context import MeetingContext
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from my_pa.infrastructure.persistence.tables import smoke_fixture_retirements
from tests.database.communications_search_world import at
from tests.database.test_meeting_context_communications import (
    BACKGROUND,
    A,
    B,
    Scene,
    _statements,
    scene_for,
)

pytestmark = pytest.mark.database

#: The scene's visible messages before a test adds any: the owner's sent note
#: and the padding.
BASE_TOTAL: Final = 1 + BACKGROUND


@pytest.fixture
def scene(disposable_database: str) -> Iterator[Scene]:
    yield from scene_for(disposable_database)


def _ids(context: MeetingContext) -> list[str]:
    return [message.message_id for message in context.communications.messages]


def _classes(context: MeetingContext) -> tuple[int, int, int, int]:
    found = context.communications.inputs.title_term_classes
    return (found.distinctive, found.common, found.ubiquitous, found.absent)


def _frequencies(scene: Scene, terms: list[str]) -> tuple[int, dict[str, int]]:
    with scene.engine.connect() as connection:
        answer = SqlCommunicationsRepository(connection).title_term_frequencies(
            scene.principal_id, terms
        )
    return answer.total, dict(answer.by_term)


# ---- the signature scenario ---------------------------------------------------------------


def test_a_company_word_in_every_signature_no_longer_makes_a_match_strong(
    scene: Scene,
) -> None:
    """The prod shape, rebuilt: "<PROJ> - <Company> <Topic1> <Topic2>"."""
    w = scene.mail
    signature = "Regards, Zenkor Builders."
    # The company in every padding message's signature too: 80% and more of the corpus.
    w.background(450, text=f"Routine note. {signature}")
    # The project code in about 10% of it: common.
    w.background(60, subject="Larchmont", text=f"Larchmont routine. {signature}")
    invite = w.message(
        1,
        subject="Larchmont - Zenkor Bollard Soffit",
        text=f"Invitation: Larchmont bollard and soffit review. {signature}",
        when=at(17, 9),
        participants=(("from", A),),
    )
    topic = w.message(
        2,
        subject="Bollard spacing",
        text=f"The Larchmont bollard spacing is revised. {signature}",
        when=at(17, 8),
        participants=(("from", A),),
    )
    unrelated = w.message(
        3,
        subject="Larchmont standup workbook",
        text=f"The standup workbook is attached. {signature}",
        when=at(17, 12),  # the newest: under v1 it led the strong tier
        participants=(("from", A),),
    )
    stray = w.message(
        4,
        subject="Bollard sample",
        text="A bollard sample from another sender.",
        when=at(17, 7),
        participants=(("from", B),),
    )
    meeting = scene.meeting("signature", title="Larchmont - Zenkor Bollard Soffit", emails=(A,))
    context = scene.one(meeting)
    # Larchmont common, Zenkor ubiquitous, Bollard and Soffit distinctive.
    assert _classes(context) == (2, 1, 1, 0)
    by_id = {m.message_id: m for m in context.communications.messages}
    assert {k: (v.title_match.value, v.tier) for k, v in by_id.items()} == {
        invite: ("strong", 2),
        topic: ("strong", 2),
        unrelated: ("weak", 4),  # the project code alone, with the participant
        stray: ("weak", 7),  # one distinctive term of several, and no participant
    }
    order = _ids(context)
    assert order.index(unrelated) > max(order.index(invite), order.index(topic))
    assert order == [invite, topic, unrelated, stray]


# ---- the class boundaries -------------------------------------------------------------------


def test_each_class_boundary_is_exact(scene: Scene) -> None:
    """Of exactly 1,000 visible messages: 20 (2%), 21, 200 (20%) and 201."""
    w = scene.mail
    w.background(20, text="Alder note.")
    w.background(21, text="Birch note.")
    w.background(200, text="Cedar note.")
    w.background(201, text="Dogwood note.")
    w.background(1000 - BASE_TOTAL - 442)
    total, found = _frequencies(scene, ["Alder", "Birch", "Cedar", "Dogwood", "Elm"])
    assert (total, found) == (
        1000,
        {"Alder": 20, "Birch": 21, "Cedar": 200, "Dogwood": 201, "Elm": 0},
    )
    meetings = [
        scene.meeting(word.lower(), title=word)
        for word in ("Alder", "Birch", "Cedar", "Dogwood", "Elm")
    ]
    contexts = scene.read(meetings).meetings
    assert [_classes(c) for c in contexts] == [
        (1, 0, 0, 0),  # 2%: distinctive
        (0, 1, 0, 0),  # 2.1%: common
        (0, 1, 0, 0),  # 20%: common
        (0, 0, 1, 0),  # 20.1%: ubiquitous
        (0, 0, 0, 1),  # in none: absent
    ]


# ---- normalization and visibility -----------------------------------------------------------


def test_the_rarity_count_uses_the_match_s_normalization(scene: Scene) -> None:
    """`Inspections` is counted on the stem the match uses: every form, any case."""
    w = scene.mail
    forms = ["inspection", "Inspected", "INSPECTIONS", "inspecting"]
    ids = [
        w.message(n, subject="Site", text=f"The {form} is noted.", when=at(17, 10 + n))
        for n, form in enumerate(forms, start=1)
    ]
    w.message(9, subject="Site", text="An inspector's note.", when=at(17, 9))  # another stem
    total, found = _frequencies(scene, ["Inspections"])
    assert total == BASE_TOTAL + 5
    meeting = scene.meeting("stems", title="Inspections")
    context = scene.one(meeting)
    matched = {m.message_id for m in context.communications.messages}
    assert found == {"Inspections": len(matched)}
    assert matched == set(ids)


def test_a_retired_fixture_is_in_neither_the_count_nor_the_total(scene: Scene) -> None:
    w = scene.mail
    retired = w.message(1, subject="Gantry", text="Gantry notice.", when=at(17, 10))
    w.message(2, subject="Gantry", text="Gantry notice.", when=at(17, 11))
    assert _frequencies(scene, ["Gantry"]) == (BASE_TOTAL + 2, {"Gantry": 2})
    with scene.engine.begin() as connection:
        connection.execute(
            smoke_fixture_retirements.insert().values(
                principal_id=scene.principal_id, record_id=retired, plan_sha256="b" * 64
            )
        )
        assert connection.execute(
            select(smoke_fixture_retirements.c.record_id).where(
                smoke_fixture_retirements.c.record_id == retired
            )
        ).scalar_one()
    assert _frequencies(scene, ["Gantry"]) == (BASE_TOTAL + 1, {"Gantry": 1})


# ---- titles without a rare word, and one-term titles ----------------------------------------


def test_an_all_common_title_is_weak_and_never_outranks_a_participant_only_match(
    scene: Scene,
) -> None:
    w = scene.mail
    # Both words in about 5% of the corpus: common.
    w.background(30, text="Paving schedule.")
    both = w.message(1, subject="Paving schedule", text="Paving schedule.", when=at(17, 12))
    attendee_only = w.message(
        2, subject="Lunch", text="Nothing related.", when=at(17, 8), participants=(("from", A),)
    )
    common = scene.one(scene.meeting("common", title="Paving schedule", emails=(A,)))
    assert _classes(common) == (0, 2, 0, 0)
    by_id = {m.message_id: m for m in common.communications.messages}
    assert {k: (v.title_match.value, v.tier) for k, v in by_id.items()} == {
        attendee_only: ("none", 4),
        both: ("weak", 7),  # both words, yet weak: neither is distinctive
    }
    assert _ids(common) == [attendee_only, both]
    # Every word ubiquitous: the title asks nothing; the attendee still does.
    w.background(300, text="Paving schedule.")
    ubiquitous = scene.one(scene.meeting("ubiquitous", title="Paving schedule", emails=(A,)))
    assert _classes(ubiquitous) == (0, 0, 2, 0)
    assert _ids(ubiquitous) == [attendee_only]
    assert ubiquitous.communications.state.value == "ok"
    assert ubiquitous.communications.inputs.title_terms == 2


def test_a_one_term_title_is_strong_when_distinctive_and_weak_when_common(
    scene: Scene,
) -> None:
    w = scene.mail
    w.background(60, text="Rebar delivery.")  # rebar about 11%: common
    rare = w.message(1, subject="Formwork", text="Formwork check.", when=at(17, 10))
    rebar = w.message(2, subject="Rebar", text="Rebar check.", when=at(17, 11))
    distinctive = scene.one(scene.meeting("rare", title="Formwork"))
    assert _classes(distinctive) == (1, 0, 0, 0)
    assert [
        (m.message_id, m.title_match.value, m.tier) for m in distinctive.communications.messages
    ] == [(rare, "strong", 6)]
    common = scene.one(scene.meeting("common-one", title="Rebar"))
    assert _classes(common) == (0, 1, 0, 0)
    assert [
        (m.message_id, m.title_match.value, m.tier) for m in common.communications.messages
    ] == [(rebar, "weak", 7)]


def test_an_absent_word_keeps_a_distinctive_word_from_being_the_whole_title(
    scene: Scene,
) -> None:
    """WP-RANK C1 F4: an absent term counts, so the distinctive word alone is weak."""
    w = scene.mail
    alone = w.message(1, subject="Formwork", text="Formwork check.", when=at(17, 10))
    context = scene.one(scene.meeting("with-absent", title="Formwork Quoin"))
    assert _classes(context) == (1, 0, 0, 1)  # Formwork distinctive, Quoin in no message
    assert [
        (m.message_id, m.title_match.value, m.tier) for m in context.communications.messages
    ] == [(alone, "weak", 7)]


# ---- statements -----------------------------------------------------------------------------


def test_the_rarity_counts_are_one_statement_per_call(scene: Scene) -> None:
    w = scene.mail
    for n in range(1, 11):
        w.message(n, subject=f"Topic{n} note", text=f"Topic{n} detail.", when=at(17, 10))
    meetings = [scene.meeting(f"t{n}", title=f"Topic{n} Crane Hoist") for n in range(1, 11)]
    for batch in (meetings[:1], meetings):
        with _statements(scene.engine) as seen:
            assert len(scene.read(batch).meetings) == len(batch)
        counting = [s for s, _ in seen if "term_messages" in s]
        assert len(counting) == 1, len(counting)
    # Without any title term there is no rarity statement at all.
    bare = scene.meeting("bare", title="Weekly sync", emails=(A,))
    with _statements(scene.engine) as seen:
        scene.read([bare])
    assert not [s for s, _ in seen if "term_messages" in s]
