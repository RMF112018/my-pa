"""WP-CTXPAGE: paging a Meeting's matched mail in `meetings.context.read` on PostgreSQL.

The `database` tier, through `MeetingContextReads` over the real unit of work
(the scene of `test_meeting_context_communications.py`). One Meeting matches
more than 120 conversations: ties on the instant (several messages share one
minute and one key up to the id), conversations of three messages, and listed
automated senders. Proved here:

* pages of 50 cover the whole matched set once, in exactly the order of one
  unbounded call of the same statement (`limit` beyond the set): no gap, no
  repeat, `matched_total` constant, `next_cursor` null on the last page only,
  and no conversation on two pages;
* the seek's order is the statement's total order: every key up to the id
  ties for a group of messages, and the id breaks the tie identically in both;
* mail stored after page 1 does not shift page 2 (a message dated inside the
  window that ranks first is absent from it; page 2 is unchanged);
* a Meeting still ahead keeps page 1's window: mail dated after page 1's read
  instant never reaches a later page;
* the first page is the answer of `main` but for `communications.next_cursor`
  and `page`: its rows are the unbounded call's first 50 and its payload, with
  those two removed, equals the golden captured from `main` at `bb4690644`
  (`tests/fixtures/meeting_context_first_page_golden.json`, identifiers normalized).

Every identifier, subject, text, address and number here is synthetic.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.commands import UpdateMeeting
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.meeting_context import (
    MeetingContext,
    MeetingContextAnswer,
    MeetingContextReads,
    MeetingContextRequest,
    context_payload,
)
from my_pa.contracts.ports import (
    IngestSnapshotRecord,
    IngestSnapshotStatus,
    MeetingContextCandidateQuery,
    MeetingContextCandidateRow,
)
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from tests.database.communications_search_world import NOW, at, unit_of_work
from tests.database.test_meeting_context_communications import (
    NUMBER,
    SELF,
    A,
    B,
    Scene,
    scene_for,
)

pytestmark = pytest.mark.database

DIGEST: Final = "digest.noreply@example.org"
#: Messages in the window: 30 of them in 10 conversations of 3, so 140 representatives.
MESSAGES: Final = 160
REPRESENTATIVES: Final = 140
PAGE: Final = 50
GOLDEN: Final = Path(__file__).parents[1] / "fixtures" / "meeting_context_first_page_golden.json"


@pytest.fixture
def scene(disposable_database: str) -> Iterator[Scene]:
    # No padding: the corpus is the window's own mail (the order needs no rarity).
    yield from scene_for(disposable_database, background=0)


def seed(scene: Scene) -> str:
    """The Meeting and its matched mail: ties, conversations and automated senders."""
    w = scene.mail
    for n in range(1, MESSAGES + 1):
        automated = n % 10 == 0
        sender = DIGEST if automated else A
        to = ((("to", B),) if n % 4 == 0 else ()) + ((("to", A),) if automated else ())
        named = f" Project {NUMBER}." if n % 7 == 0 else ""
        w.message(
            n,
            subject=f"Coordination item {n % 5}",
            text=f"Synthetic body {n}.{named}",
            # Eleven days, three minutes: many messages share one instant.
            when=at(8 + n % 11, 10, n % 3),
            conversation=f"conv-{(n - 100) // 3}" if 100 <= n < 130 else None,
            participants=(("from", sender), *to),
        )
    return scene.meeting(
        "paging", title="Coordination", emails=(A, B), project_id=scene.mine.project_id
    )


def reads(scene: Scene, *, clock: Callable[[], datetime] | None = None) -> MeetingContextReads:
    return MeetingContextReads(
        unit_of_work=unit_of_work(scene.engine),
        clock=clock or (lambda: NOW),
        automated_senders=(DIGEST,),
    )


def read(
    scene: Scene,
    meeting: str,
    cursor: str | None = None,
    *,
    clock: Callable[[], datetime] | None = None,
    **fields: int,
) -> MeetingContextAnswer:
    return reads(scene, clock=clock).read(
        scene.principal_id,
        MeetingContextRequest(meeting_ids=(meeting,), cursor=cursor, **fields),
        grants=(("meetings.context.read", None),),
    )


def one(answer: MeetingContextAnswer) -> MeetingContext:
    (context,) = answer.meetings
    return context


def ids(answer: MeetingContextAnswer) -> list[str]:
    return [m.message_id for m in one(answer).communications.messages]


def every_page(scene: Scene, meeting: str, *, limit: int = PAGE) -> list[MeetingContextAnswer]:
    answers = [read(scene, meeting, per_meeting_limit=limit)]
    while (token := one(answers[-1]).communications.next_cursor) is not None:
        answers.append(read(scene, meeting, token, per_meeting_limit=limit))
        assert len(answers) < 50
    return answers


def unbounded(
    scene: Scene, meeting: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[MeetingContextCandidateRow, ...]:
    """The statement's whole ranked set: the first page's own query, with no limit in reach."""
    asked: list[MeetingContextCandidateQuery] = []
    original = SqlCommunicationsRepository.context_candidates

    def recording(
        self: SqlCommunicationsRepository, principal: str, query: MeetingContextCandidateQuery
    ) -> tuple[MeetingContextCandidateRow, ...]:
        asked.append(query)
        return original(self, principal, query)

    with monkeypatch.context() as patch:
        patch.setattr(SqlCommunicationsRepository, "context_candidates", recording)
        read(scene, meeting, per_meeting_limit=PAGE)
    (query,) = asked
    with scene.engine.connect() as connection:
        return SqlCommunicationsRepository(connection).context_candidates(
            scene.principal_id, replace(query, limit=100_000, after=None)
        )


def test_pages_of_50_are_the_unbounded_order_with_no_gap_or_repeat(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    meeting = seed(scene)
    whole = unbounded(scene, meeting, monkeypatch)
    assert len(whole) == REPRESENTATIVES > 120
    answers = every_page(scene, meeting)
    assert [len(ids(a)) for a in answers] == [50, 50, 40]
    paged = [m for a in answers for m in ids(a)]
    assert paged == [row.message_id for row in whole]
    assert len(set(paged)) == len(paged)
    sections = [one(a).communications for a in answers]
    assert {s.matched_total for s in sections} == {REPRESENTATIVES}
    assert [s.truncated for s in sections] == [True, True, False]
    assert [s.next_cursor is None for s in sections] == [False, False, True]
    assert [a.page.continuation for a in answers] == [False, True, True]
    # The whole-set summary on every page, from the page's first row.
    summaries = [s.status_summary for s in sections]
    assert all(s is None or s.conversations_total == REPRESENTATIVES for s in summaries)
    # A conversation is one representative: never on two pages.
    conversations = [
        m.conversation_id for s in sections for m in s.messages if m.conversation_id is not None
    ]
    assert len(conversations) == len(set(conversations)) == 10
    # The automated senders' mail is last.
    automated = [m.automated for s in sections for m in s.messages]
    assert automated == sorted(automated)
    assert sum(automated) == sum(row.automated for row in whole) > PAGE // 5
    # Continuation pages read neither pulse nor history.
    assert all((one(a).pulse, one(a).history) == (None, None) for a in answers[1:])


def test_every_page_summarizes_the_whole_matched_set(scene: Scene) -> None:
    """The whole-set ids ride on the page's first row, so a continuation's summary is page 1's."""
    meeting = seed(scene)
    CommunicationsRestatus(unit_of_work=unit_of_work(scene.engine), clock=lambda: NOW).restatus(
        scene.principal_id
    )
    answers = every_page(scene, meeting)
    assert answers[0].status_state.state != "not_computed"
    summaries = [one(a).communications.status_summary for a in answers]
    assert all(summary is not None for summary in summaries)
    first = summaries[0]
    assert first is not None and first.conversations_total == REPRESENTATIVES
    for summary in summaries[1:]:
        assert summary is not None
        assert (summary.conversations_total, dict(summary.by_status), summary.without_status) == (
            first.conversations_total,
            dict(first.by_status),
            first.without_status,
        )
    # Every returned message on every page answers its status.
    assert all(m.status is not None for a in answers for m in one(a).communications.messages)


def test_ties_up_to_the_id_page_in_the_statements_order(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Groups that tie on every key but the id: the seek breaks them as the order does."""
    meeting = seed(scene)
    whole = unbounded(scene, meeting, monkeypatch)
    keys = [(r.automated, r.tier, r.overlap, r.rank, r.message_time) for r in whole]
    tied = [k for k in set(keys) if keys.count(k) > 1]
    assert tied, "the scene must tie on every key but the id"
    # Small pages put many page boundaries inside a tie group.
    answers = every_page(scene, meeting, limit=7)
    assert [m for a in answers for m in ids(a)] == [r.message_id for r in whole]
    boundaries = [(keys[i - 1], keys[i]) for i in range(7, len(keys), 7) if keys[i - 1] == keys[i]]
    assert boundaries, "a page boundary must fall inside a tie"


def test_mail_stored_after_page_one_does_not_shift_page_two(scene: Scene) -> None:
    meeting = seed(scene)
    first = read(scene, meeting, per_meeting_limit=PAGE)
    token = one(first).communications.next_cursor
    before = ids(read(scene, meeting, token, per_meeting_limit=PAGE))
    # Dated inside the window, tier 1 with both attendees: it ranks first.
    late = scene.mail.message(
        500,
        subject="Late coordination",
        text=f"Late synthetic body. Project {NUMBER}.",
        when=at(20, 23, 59),
        participants=(("from", A), ("to", B)),
    )
    assert ids(read(scene, meeting, per_meeting_limit=PAGE))[0] == late
    after = read(scene, meeting, token, per_meeting_limit=PAGE)
    assert ids(after) == before
    assert late not in ids(after)


def test_a_meeting_ahead_keeps_page_ones_window(scene: Scene) -> None:
    """Mail dated after page 1's read instant never reaches a later page."""
    seed(scene)
    ahead = scene.meeting(
        "ahead",
        title="Coordination",
        emails=(A, B),
        start_at=NOW + timedelta(days=3),
    )
    first = read(scene, ahead, per_meeting_limit=PAGE)
    window = one(first).communications.window
    assert window.clipped_to_now and window.end == NOW
    fresh = scene.mail.message(
        501,
        subject="Fresh coordination",
        text="Fresh synthetic body.",
        when=NOW + timedelta(hours=1),
        participants=(("from", A), ("to", B)),
    )
    later = NOW + timedelta(hours=2)
    pages = [first]
    while (token := one(pages[-1]).communications.next_cursor) is not None:
        pages.append(read(scene, ahead, token, clock=lambda: later, per_meeting_limit=PAGE))
    assert all(one(p).communications.window == window for p in pages)
    assert fresh not in [m for p in pages for m in ids(p)]
    # A new first page, read later, does see it.
    assert fresh in ids(read(scene, ahead, clock=lambda: later, per_meeting_limit=PAGE))


def _normalized(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload with its generated identifiers made stable.

    An attendee id becomes `matt_<its email>`, and the attendee lists (whose
    order follows the generated ids) are sorted; every other generated id
    (Meeting, project) is numbered by first occurrence.
    """
    text = json.dumps(payload, sort_keys=True)
    for entry in payload["meetings"]:
        for attendee in entry["meeting"]["attendees"]:
            text = text.replace(attendee["attendee_id"], f"matt_<{attendee['email']}>")
    seen: dict[str, str] = {}

    def stable(match: re.Match[str]) -> str:
        found = match.group(0)
        prefix = found.split("_", 1)[0]
        return seen.setdefault(found, f"{prefix}_{len(seen):04d}")

    text = re.sub(r"\b(?:mtg|prj|ent|prn|mser)_[A-Za-z0-9]{8,64}\b", stable, text)
    normalized: dict[str, Any] = json.loads(text)
    for entry in normalized["meetings"]:
        entry["meeting"]["attendees"].sort(key=lambda attendee: attendee["attendee_id"])
        for message in entry["communications"]["messages"]:
            message["matched_attendee_ids"].sort()
    return normalized


def test_the_first_page_is_mains_answer_but_next_cursor_and_page(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    meeting = seed(scene)
    whole = unbounded(scene, meeting, monkeypatch)
    answer = read(scene, meeting, per_meeting_limit=PAGE)
    assert ids(answer) == [row.message_id for row in whole[:PAGE]]
    payload = context_payload(answer)
    assert payload.pop("page") == {"continuation": False, "cursor_state": None}
    (entry,) = payload["meetings"]  # type: ignore[misc]
    assert isinstance(entry["communications"].pop("next_cursor"), str)  # type: ignore[index]
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert _normalized(payload) == golden


# ---- corrective cycle 1 ----------------------------------------------------------------------

#: Page 1 is read at NOW; mail stored between pages is first seen here; later pages read at LATER.
STORED: Final = NOW + timedelta(minutes=5)
LATER: Final = NOW + timedelta(minutes=10)


def stored_late(scene: Scene, day: int) -> None:
    """Every message dated on `day` from now on is in a snapshot first seen at `STORED`."""
    w = scene.mail
    snapshot_id = f"isnp_srch{w.tag}late{day:02d}"
    with unit_of_work(scene.engine)() as unit:
        unit.ingestion.insert_snapshot(
            w.principal_id,
            IngestSnapshotRecord(
                snapshot_id=snapshot_id,
                ingest_source_id=w.source_id,
                file_sha256="0" * 63 + str(day % 10),
                byte_count=1024,
                observed_version_token=None,
                first_seen_at=STORED,
            ),
        )
        unit.ingestion.finalize_snapshot(
            w.principal_id,
            snapshot_id,
            status=IngestSnapshotStatus.INGESTED,
            rejection_code=None,
            parser_version="evidence_v2-1.0",
        )
    w.days[day] = snapshot_id


def later_pages(
    scene: Scene, meeting: str, first: MeetingContextAnswer
) -> list[MeetingContextAnswer]:
    answers = [first]
    while (token := one(answers[-1]).communications.next_cursor) is not None:
        answers.append(read(scene, meeting, token, clock=lambda: LATER, per_meeting_limit=PAGE))
        assert len(answers) < 50
    return answers


def test_a_reply_stored_between_pages_never_drops_its_conversation(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-1: a reply into a conversation still ahead neither replaces it nor hides it."""
    meeting = seed(scene)
    whole = unbounded(scene, meeting, monkeypatch)
    first = read(scene, meeting, per_meeting_limit=PAGE)
    emitted = set(ids(first))
    pending = [r for r in whole if r.conversation_id and r.message_id not in emitted]
    target = pending[-1]
    assert [r.message_id for r in whole].index(target.message_id) >= 2 * PAGE  # page 3
    stored_late(scene, 20)
    reply = scene.mail.message(
        600,
        subject="Re: Coordination reply",
        text=f"Reply. Project {NUMBER}.",
        when=at(20, 23, 59),  # inside the window, ahead of every other message
        conversation=target.conversation_id,
        participants=(("from", A), ("to", B)),
    )
    # A fresh first page sees it (tier 1, both attendees) as its conversation's representative.
    assert ids(read(scene, meeting, clock=lambda: LATER, per_meeting_limit=PAGE))[0] == reply
    answers = later_pages(scene, meeting, first)
    paged = [m for a in answers for m in ids(a)]
    assert paged == [row.message_id for row in whole]
    assert len(paged) == len(set(paged)) == one(first).communications.matched_total
    assert target.message_id in paged and reply not in paged
    assert {one(a).communications.matched_total for a in answers} == {REPRESENTATIVES}


def test_truncated_waiting_on_me_is_per_page(scene: Scene) -> None:
    """N-1: a waiting conversation remains after this page; false on the last page."""
    meeting = seed(scene)
    for n in range(1, 9):
        scene.mail.message(
            700 + n,
            subject=f"Question {n}",
            # Half name the Project number (tier 1: the first page), half do not (the last).
            text=f"Can you confirm by Friday? Project {NUMBER}." if n % 2 else "Can you confirm?",
            when=at(8, 9, n),
            participants=(("from", A), ("to", SELF)),
        )
    CommunicationsRestatus(unit_of_work=unit_of_work(scene.engine), clock=lambda: NOW).restatus(
        scene.principal_id
    )
    answers = every_page(scene, meeting)
    sections = [one(a).communications for a in answers]

    def waiting(section: Any) -> int:  # noqa: ANN401
        return sum(
            1
            for m in section.messages
            if m.status is not None and m.status.conversation.status == "waiting_on_me"
        )

    per_page = [waiting(s) for s in sections]
    assert per_page[0] > 0 and per_page[-1] > 0, per_page
    for k, section in enumerate(sections):
        summary = section.status_summary
        assert summary is not None
        assert summary.waiting_on_me_conversations_total == sum(per_page)
        assert summary.truncated_waiting_on_me == (sum(per_page[k + 1 :]) > 0)
    assert sections[-1].status_summary.truncated_waiting_on_me is False  # type: ignore[union-attr]


def test_a_batch_cursor_continues_alone(scene: Scene) -> None:
    """N-7: a batch answer's cursor continues with its Meeting alone, on PostgreSQL."""
    meeting = seed(scene)
    other = scene.meeting("other", title="Unrelated", emails=("nobody.ctx@example.test",))
    batch = reads(scene).read(
        scene.principal_id,
        MeetingContextRequest(meeting_ids=(other, meeting), per_meeting_limit=PAGE),
        grants=(("meetings.context.read", None),),
    )
    quiet, cut = batch.meetings
    assert quiet.communications.next_cursor is None
    token = cut.communications.next_cursor
    assert token is not None
    alone = every_page(scene, meeting)
    second = read(scene, meeting, token, per_meeting_limit=PAGE)
    assert second.page.cursor_state is None
    assert ids(second) == ids(alone[1])


def test_changed_grants_restart_on_postgres(scene: Scene) -> None:
    """N-7: another grant set answers `scope_changed_restart_required`, nothing read."""
    meeting = seed(scene)
    token = one(read(scene, meeting, per_meeting_limit=PAGE)).communications.next_cursor
    answer = reads(scene).read(
        scene.principal_id,
        MeetingContextRequest(meeting_ids=(meeting,), cursor=token),
        grants=(("meetings.context.read", "prep"),),
    )
    assert answer.page.cursor_state == "scope_changed_restart_required"
    section = one(answer).communications
    assert (section.messages, section.matched_total, section.status_summary) == ((), None, None)


def test_a_meeting_edited_between_pages_restarts(scene: Scene) -> None:
    """N-7: a new identifier in the description changes the inputs digest: restart."""
    meeting = seed(scene)
    token = one(read(scene, meeting, per_meeting_limit=PAGE)).communications.next_cursor
    scene.ok(
        UpdateMeeting(
            meeting_id=meeting,
            expected_version=1,
            idempotency_key="paging-edit",
            description="RFI 42 is open.",
        )
    )
    answer = read(scene, meeting, token, per_meeting_limit=PAGE)
    assert answer.page.cursor_state == "scope_changed_restart_required"
    assert ids(answer) == []
