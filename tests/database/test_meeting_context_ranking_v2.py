"""WP5-2: ranking `meeting_context_rank_v2` and the automated-sender demotion on PostgreSQL.

The `database` tier, run on the C and the en_US.UTF-8 clusters alike, through
`MeetingContextReads` over the real unit of work (the scene of
`test_meeting_context_communications.py`). Proved here (rulings V2-1, V2-2, V2-5):

* the digest scenario: the owner's automated digests match on the Project
  number, yet every participant thread ranks above them once their sender is
  listed (and only the count of listed senders is stated);
* the two-term title scenario: mail holding both words of a two-word title
  beats a Project-number-only match;
* the weak/strong boundary: one of several terms is weak, two are strong, a
  Meeting's only term is strong, and two spellings of one stem are one term;
* the per-tier order, one message per rung of the seven;
* an automated message sorts last, even at tier 1;
* an empty setting answers the v2 order with no message automated;
* the collapse by conversation is kept, its representative chosen by v2.

Every identifier, subject, text, address and number here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Final

import pytest

from my_pa.application.meeting_context import (
    MeetingContext,
    MeetingContextAnswer,
    MeetingContextReads,
    MeetingContextRequest,
    context_payload,
)
from tests.database.communications_search_world import NOW, at, unit_of_work
from tests.database.test_meeting_context_communications import (
    NUMBER,
    A,
    B,
    Scene,
    scene_for,
)

pytestmark = pytest.mark.database

#: The owner's own digest sender (a no-reply address; synthetic).
DIGEST: Final = "digest.noreply@example.org"


@pytest.fixture
def scene(disposable_database: str) -> Iterator[Scene]:
    yield from scene_for(disposable_database)


def _read(
    scene: Scene, ids: list[str], *, automated: tuple[str, ...] = (), **fields: object
) -> MeetingContextAnswer:
    reads = MeetingContextReads(
        unit_of_work=unit_of_work(scene.engine), clock=lambda: NOW, automated_senders=automated
    )
    return reads.read(
        scene.principal_id,
        MeetingContextRequest(meeting_ids=ids, **fields),  # type: ignore[arg-type]
    )


def _one(scene: Scene, meeting_id: str, **fields: object) -> MeetingContext:
    (context,) = _read(scene, [meeting_id], **fields).meetings  # type: ignore[arg-type]
    return context


def _ids(context: MeetingContext) -> list[str]:
    return [message.message_id for message in context.communications.messages]


def _tiers(context: MeetingContext) -> list[int]:
    return [message.tier for message in context.communications.messages]


def test_listed_digests_rank_after_every_participant_thread(scene: Scene) -> None:
    """F1: digests matching the Project number no longer crowd out the attendees' mail."""
    w = scene.mail
    digests = [
        w.message(
            n,
            subject=f"Daily digest {n}",
            text=f"Project {NUMBER} daily digest.",
            when=at(17, n),
            participants=(("from", DIGEST),),
        )
        for n in range(1, 6)
    ]
    threads = [
        w.message(
            10 + n,
            subject="Coordination question",
            text="Can we confirm the sequence?",
            when=at(16, n),
            participants=(("from", A), ("to", B)),
        )
        for n in range(1, 4)
    ]
    meeting = scene.meeting(
        "digest", title="Coordination", emails=(A, B), project_id=scene.mine.project_id
    )
    # The setting empty: v2 alone puts participants (4) above the number (5).
    plain = _one(scene, meeting)
    assert _ids(plain) == [*reversed(threads), *reversed(digests)]
    assert not any(m.automated for m in plain.communications.messages)
    # A digest that also names an attendee would be tier 1; listed, it still sorts last.
    w.message(
        30,
        subject="Digest with attendee",
        text=f"Project {NUMBER} digest.",
        when=at(18, 1),
        participants=(("from", DIGEST), ("to", A)),
    )
    answer = _read(scene, [meeting], automated=(DIGEST.upper(),), per_meeting_limit=5)
    (context,) = answer.meetings
    section = context.communications
    assert _ids(context)[:3] == list(reversed(threads))
    assert [m.automated for m in section.messages] == [False] * 3 + [True] * 2
    assert section.messages[3].tier == 1 and section.messages[3].automated
    assert (section.matched_total, section.truncated) == (9, True)
    versions = context_payload(answer)["versions"]
    assert isinstance(versions, dict)
    assert (versions["ranking_rule"], versions["automated_senders_count"]) == (
        "meeting_context_rank_v2",
        1,
    )
    assert DIGEST not in repr(versions)


def test_mail_with_both_title_words_beats_a_number_only_match(scene: Scene) -> None:
    """F2: a two-word title matched whole is strong; with an attendee it outranks the number."""
    w = scene.mail
    number_only = w.message(1, subject="Invoice", text=f"Job {NUMBER} invoice.", when=at(17, 14))
    on_topic = w.message(
        2,
        subject="Harbor Point access",
        text="The Harbor Point gate opens Monday.",
        when=at(17, 10),
        participants=(("from", A),),
    )
    on_topic_numbered = w.message(
        3, subject="Harbor Point", text=f"Harbor Point, job {NUMBER}.", when=at(17, 9)
    )
    half = w.message(4, subject="Harbor crane", text="The harbor crane.", when=at(17, 13))
    meeting = scene.meeting(
        "two-terms", title="Harbor Point", emails=(A,), project_id=scene.mine.project_id
    )
    context = _one(scene, meeting)
    assert _ids(context) == [on_topic, on_topic_numbered, number_only, half]
    assert _tiers(context) == [2, 3, 5, 7]
    assert [m.title_match.value for m in context.communications.messages] == [
        "strong",
        "strong",
        "none",
        "weak",
    ]


def test_the_weak_strong_boundary(scene: Scene) -> None:
    w = scene.mail
    one = w.message(1, subject="Façade", text="Façade only.", when=at(17, 10))
    two = w.message(2, subject="Façade mockup", text="Façade mockup.", when=at(17, 9))
    three = w.message(3, subject="Façade mockup sealant", text="All three.", when=at(17, 8))
    several = scene.meeting("three-terms", title="Façade mockup sealant")
    context = _one(scene, several)
    by_id = {m.message_id: m for m in context.communications.messages}
    assert {k: (v.title_match.value, v.tier) for k, v in by_id.items()} == {
        one: ("weak", 7),
        two: ("strong", 6),
        three: ("strong", 6),
    }
    assert _ids(context) == [three, two, one]  # title rank, then time
    # A Meeting's only term matched is strong.
    single = _one(scene, scene.meeting("one-term", title="Façade review"))
    assert {m.message_id: m.title_match.value for m in single.communications.messages} == {
        one: "strong",
        two: "strong",
        three: "strong",
    }
    # Two spellings of one stem are one term: matching it is the whole title.
    stems = _one(scene, scene.meeting("one-stem", title="Mockup mockups"))
    assert stems.communications.inputs.title_terms == 2
    assert {m.message_id: m.title_match.value for m in stems.communications.messages} == {
        two: "strong",
        three: "strong",
    }


def _ladder(scene: Scene) -> tuple[str, list[str]]:
    """One message per rung, each a minute apart so time never decides."""
    w = scene.mail
    p = (("from", A),)
    rows = [
        (1, "Lunch", f"Per {NUMBER}.", p),  # participant + number
        (2, "Curtain wall", "Curtain wall.", p),  # participant + strong title
        (3, "Curtain wall", f"Curtain wall {NUMBER}.", ()),  # number + strong title
        (4, "Curtain", "Curtain only.", p),  # participant + weak title
        (5, "Curtain", f"Curtain {NUMBER}.", ()),  # number + weak title
        (6, "Curtain wall", "Curtain wall mockup.", ()),  # strong title only
        (7, "Curtain", "Curtain mockup.", ()),  # weak title only
    ]
    ids = [
        w.message(
            n,
            subject=subject,
            text=text,
            when=at(17, 10 + n),
            participants=participants or (("from", "other.ctx@example.org"),),
        )
        for n, subject, text, participants in rows
    ]
    meeting = scene.meeting(
        "ladder", title="Curtain wall", emails=(A,), project_id=scene.mine.project_id
    )
    return meeting, ids


def test_one_message_per_tier_in_the_v2_order(scene: Scene) -> None:
    meeting, ids = _ladder(scene)
    context = _one(scene, meeting)
    assert _ids(context) == ids
    assert _tiers(context) == [1, 2, 3, 4, 5, 6, 7]
    assert [m.title_match.value for m in context.communications.messages] == [
        "none",
        "strong",
        "strong",
        "weak",
        "weak",
        "strong",
        "weak",
    ]
    # An empty setting: the v2 order, nothing automated, the count 0.
    answer = _read(scene, [meeting])
    assert not any(m.automated for m in answer.meetings[0].communications.messages)
    versions = context_payload(answer)["versions"]
    assert isinstance(versions, dict)
    assert versions["automated_senders_count"] == 0


def test_every_reason_at_once_is_tier_1(scene: Scene) -> None:
    """A participant, the number and a strong title: the first rung wins over the second."""
    meeting, _ids_ = _ladder(scene)
    everything = scene.mail.message(
        41,
        subject="Curtain wall",
        text=f"Curtain wall {NUMBER}.",
        when=at(17, 5),
        participants=(("from", A),),
    )
    context = _one(scene, meeting)
    (message,) = [m for m in context.communications.messages if m.message_id == everything]
    assert (message.tier, message.title_match.value) == (1, "strong")
    assert _ids(context)[0] == everything  # tier 1, overlap 1, the higher title rank


def test_an_automated_message_sorts_last_even_at_tier_1(scene: Scene) -> None:
    meeting, ids = _ladder(scene)
    robot = "robot.ctx@example.org"
    automated = scene.mail.message(
        40,
        subject="Automated",
        text=f"Notice {NUMBER}.",
        when=at(17, 20),
        participants=(("from", robot), ("to", A)),
    )
    context = _one(scene, meeting, automated=(robot,))
    assert _ids(context) == [*ids, automated]
    assert _tiers(context) == [1, 2, 3, 4, 5, 6, 7, 1]
    assert [m.automated for m in context.communications.messages] == [False] * 7 + [True]
    # Unlisted, it is the best tier 1 (newest), first.
    plain = _one(scene, meeting)
    assert _ids(plain)[0] == automated and not plain.communications.messages[0].automated


def test_the_collapse_is_kept_and_chooses_by_v2(scene: Scene) -> None:
    w = scene.mail
    robot = "robot.ctx@example.org"
    listed = w.message(
        1,
        subject="RFI 9",
        text="RFI 9 notice.",
        when=at(17, 12),
        conversation="conv-v2",
        participants=(("from", robot), ("to", A)),
    )
    person = w.message(
        2,
        subject="Re: RFI 9",
        text="Thanks.",
        when=at(17, 11),
        conversation="conv-v2",
        participants=(("from", A),),
    )
    alone = w.message(3, subject="Plain", text="x", when=at(17, 9), participants=(("from", A),))
    meeting = scene.meeting("collapse-v2", emails=(A,), description="RFI 9")
    plain = _one(scene, meeting)
    assert _ids(plain) == [listed, alone]
    assert [m.conversation_hits for m in plain.communications.messages] == [2, 1]
    demoted = _one(scene, meeting, automated=(robot,))
    # The conversation is still one row; its best non-automated message represents it.
    assert sorted(_ids(demoted)) == sorted([person, alone])
    assert [m.conversation_hits for m in demoted.communications.messages] == [2, 1]
    assert demoted.communications.matched_total == 2
