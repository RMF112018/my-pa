"""WP-CTXPAGE: paging a Meeting's matched mail in `meetings.context.read` over the FAST fakes.

The candidate statement is canned (`FakeCommunications`: the canned rows stand
for the representatives in rank order, and a cursor resumes after the row it
names); the SQL seek itself is the database tier's
(`tests/database/test_meeting_context_paging.py`). Proved here:

* the request: a cursor only with exactly one Meeting
  (`cursor_requires_single_meeting`), a malformed one `invalid_request` /
  `cursor`, another Principal's, Meeting's, lookback's or automated-sender
  set's `conflict` / `cursor`;
* the scope: changed grants, or a changed resolved input of the Meeting,
  answer `scope_changed_restart_required` with no message;
* the pages: every canned row once, in order; `next_cursor` exactly when more
  remain; `matched_total` constant; the cursor's key reaches the query; the
  first page's window is frozen in the token; a continuation answers no
  `pulse` and no `history`, and says so in `page`;
* the token format: the context position round-trips; a search token, a
  thread token and out-of-range keys are malformed to it.

Every value is synthetic.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta
from typing import Final

import pytest

from my_pa.application.errors import ConflictError, InvalidRequestError, SafeDetail
from my_pa.application.meeting_context import (
    MeetingContextAnswer,
    MeetingContextReads,
    MeetingContextRequest,
    context_payload,
)
from my_pa.contracts.ports import TitleTermFrequencies
from my_pa.domain.communications.cursor import (
    CommunicationsCursor,
    ContextPosition,
    CursorMalformedError,
    SearchPosition,
    context_position,
    decode_cursor,
    encode_cursor,
    scope_digest,
)
from my_pa.domain.meeting.model import MeetingCreateRequest, normalize_attendee
from tests.unit.test_meeting_context_assembly import APP, NOW, A, B, Fixture, P, _row

OTHER: Final = "prn_ctxpagingother01"
GRANTS: Final = (("meetings.context.read", None),)
TOTAL: Final = 7
T: Final = "2026-11-21T12:00:00.000000Z"


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class Paging:
    """A Meeting with `TOTAL` canned representatives and a movable clock."""

    def __init__(self, *, start: datetime | None = None) -> None:
        self.f = Fixture()
        self.clock = Clock(NOW)
        self.meeting = self._meeting(start)
        self.f.mail.context_rows = [
            _row(
                0,
                n,
                tier=1 + n // 3,
                overlap=1,
                matched_total=TOTAL,
                matched_message_ids=tuple(f"cmsg_ctxrow{k:06d}" for k in range(1, TOTAL + 1))
                if n == 1
                else (),
            )
            for n in range(1, TOTAL + 1)
        ]

    def _meeting(self, start: datetime | None) -> str:
        if start is None:
            return self.f.meeting(emails=(A,))
        request = MeetingCreateRequest(
            title="Coordination",
            start_at=start,
            timezone_name="UTC",
            attendees=(normalize_attendee(email=A),),
        )
        return APP.create_meeting(self.f.unit, P, request, "ctx-future", NOW).meeting.meeting_id

    def reads(self, *, automated: tuple[str, ...] = ()) -> MeetingContextReads:
        return MeetingContextReads(
            unit_of_work=lambda: self.f.unit, clock=self.clock, automated_senders=automated
        )

    def read(
        self,
        cursor: str | None = None,
        *,
        principal: str = P,
        ids: tuple[str, ...] | None = None,
        grants: tuple[tuple[str, str | None], ...] | None = GRANTS,
        reads: MeetingContextReads | None = None,
        **fields: object,
    ) -> MeetingContextAnswer:
        request = MeetingContextRequest(
            meeting_ids=ids or (self.meeting,),
            cursor=cursor,
            **fields,  # type: ignore[arg-type]
        )
        return (reads or self.reads()).read(principal, request, grants=grants)


def _cursor_of(answer: MeetingContextAnswer) -> str | None:
    (context,) = answer.meetings
    return context.communications.next_cursor


def _ids(answer: MeetingContextAnswer) -> list[str]:
    (context,) = answer.meetings
    return [message.message_id for message in context.communications.messages]


# ---- the request -------------------------------------------------------------------------


def test_a_cursor_needs_exactly_one_meeting() -> None:
    paging = Paging()
    other = paging.f.meeting(emails=(B,))
    token = _cursor_of(paging.read(per_meeting_limit=2))
    assert token is not None
    with pytest.raises(InvalidRequestError) as refused:
        paging.read(token, ids=(paging.meeting, other))
    assert refused.value.safe_details == (SafeDetail.CURSOR_REQUIRES_SINGLE_MEETING,)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "x" * 2049,
        "not base64!",
        base64.urlsafe_b64encode(b'{"v":1}').decode().rstrip("="),
        12,
    ],
)
def test_a_malformed_cursor_is_invalid(token: object) -> None:
    paging = Paging()
    with pytest.raises(InvalidRequestError) as refused:
        paging.read(token)  # type: ignore[arg-type]
    assert refused.value.safe_details == (SafeDetail.CURSOR,)


def test_a_search_cursor_is_malformed_here() -> None:
    paging = Paging()
    token = _cursor_of(paging.read(per_meeting_limit=2))
    assert token is not None
    decoded = decode_cursor(token, context_position)
    search = encode_cursor(
        CommunicationsCursor(
            decoded.binding,
            decoded.scope,
            SearchPosition(1, 0, 1, NOW, "cmsg_ctxrow000001"),
        )
    )
    with pytest.raises(InvalidRequestError) as refused:
        paging.read(search)
    assert refused.value.safe_details == (SafeDetail.CURSOR,)


def test_another_principal_meeting_lookback_or_sender_set_is_a_conflict() -> None:
    paging = Paging()
    token = _cursor_of(paging.read(per_meeting_limit=2))
    assert token is not None
    other = paging.f.meeting(emails=(A,))
    for attempt in (
        lambda: paging.read(token, principal=OTHER),
        lambda: paging.read(token, ids=(other,)),
        lambda: paging.read(token, lookback_days=30),
        lambda: paging.read(token, reads=paging.reads(automated=("robot@example.org",))),
    ):
        with pytest.raises(ConflictError) as refused:
            attempt()
        assert refused.value.safe_details == (SafeDetail.CURSOR,)


def test_a_tampered_read_instant_is_a_conflict() -> None:
    """The read instant rides in the position, and the binding covers it."""
    paging = Paging()
    token = _cursor_of(paging.read(per_meeting_limit=2))
    assert token is not None
    decoded = decode_cursor(token, context_position)
    position = decoded.position
    assert isinstance(position, ContextPosition)
    moved = encode_cursor(
        CommunicationsCursor(
            decoded.binding,
            decoded.scope,
            ContextPosition(
                position.automated,
                position.tier,
                position.overlap,
                position.rank,
                position.message_time,
                position.message_id,
                position.read_at + timedelta(days=1),
            ),
        )
    )
    with pytest.raises(ConflictError):
        paging.read(moved)


# ---- the scope ---------------------------------------------------------------------------


def test_changed_grants_restart_with_no_message() -> None:
    paging = Paging()
    token = _cursor_of(paging.read(per_meeting_limit=2))
    calls = len(paging.f.mail.context_calls)
    answer = paging.read(
        token, grants=(("meetings.context.read", None), ("meetings.context.read", "prep"))
    )
    assert answer.page.cursor_state == "scope_changed_restart_required"
    assert answer.page.continuation
    (context,) = answer.meetings
    assert context.communications.messages == ()
    assert context.communications.next_cursor is None
    assert len(paging.f.mail.context_calls) == calls  # nothing asked
    # A grant on another name is not this read's scope.
    same = paging.read(token, grants=(*GRANTS, ("communications.search", None)))
    assert same.page.cursor_state is None


def test_a_changed_resolved_input_restarts() -> None:
    """A title term reclassed between pages re-ranks the set: restart, never a gap."""
    paging = Paging()
    paging.f.mail.title_frequencies = TitleTermFrequencies(total=100, by_term={"Coordination": 1})
    token = _cursor_of(paging.read(per_meeting_limit=2))
    paging.f.mail.title_frequencies = TitleTermFrequencies(total=100, by_term={"Coordination": 10})
    answer = paging.read(token)
    assert answer.page.cursor_state == "scope_changed_restart_required"
    assert answer.meetings[0].communications.messages == ()


def test_the_scope_document_is_unchanged_without_inputs() -> None:
    """The search and thread tokens' `s` is what it was (no `inputs` key)."""
    unchanged = hashlib.sha256(b'{"generation":1,"grant_digest":null}').hexdigest()
    assert scope_digest(None) == scope_digest(None, inputs=None) == unchanged
    assert scope_digest(None) != scope_digest(None, inputs="0" * 64)


# ---- the pages ---------------------------------------------------------------------------


def test_pages_cover_the_matched_set_once_in_order() -> None:
    paging = Paging()
    first = paging.read(per_meeting_limit=3)
    assert first.page.continuation is False
    pages = [_ids(first)]
    answers = [first]
    token = _cursor_of(first)
    while token is not None:
        answer = paging.read(token, per_meeting_limit=3)
        answers.append(answer)
        pages.append(_ids(answer))
        token = _cursor_of(answer)
    expected = [f"cmsg_ctxrow{n:06d}" for n in range(1, TOTAL + 1)]
    assert [m for page in pages for m in page] == expected
    assert [len(page) for page in pages] == [3, 3, 1]
    sections = [answer.meetings[0].communications for answer in answers]
    assert [s.matched_total for s in sections] == [TOTAL] * 3
    assert [s.truncated for s in sections] == [True, True, False]
    assert [s.next_cursor is None for s in sections] == [False, False, True]
    # The cursor's key reaches the query: the last emitted row's.
    asked = paging.f.mail.context_calls[1].after
    assert asked is not None
    last = paging.f.mail.context_rows[2]
    assert asked == (
        False,
        last.tier,
        last.overlap,
        last.rank,
        last.message_time,
        "cmsg_ctxrow000003",
    )
    for answer in answers[1:]:
        (context,) = answer.meetings
        assert (context.pulse, context.history) == (None, None)
        assert answer.page.continuation is True
        payload = context_payload(answer)
        assert payload["page"] == {"continuation": True, "cursor_state": None}
        (entry,) = payload["meetings"]  # type: ignore[misc]
        assert (entry["pulse"], entry["history"]) == (None, None)  # type: ignore[index]


def test_the_page_size_may_change_between_pages() -> None:
    paging = Paging()
    first = paging.read(per_meeting_limit=2)
    second = paging.read(_cursor_of(first), per_meeting_limit=50)
    assert _ids(first) + _ids(second) == [f"cmsg_ctxrow{n:06d}" for n in range(1, TOTAL + 1)]
    assert _cursor_of(second) is None


def test_no_cursor_when_nothing_remains() -> None:
    paging = Paging()
    answer = paging.read(per_meeting_limit=TOTAL)
    assert _cursor_of(answer) is None
    assert answer.meetings[0].communications.truncated is False


def test_a_batch_answer_hands_out_one_cursor_per_cut_meeting() -> None:
    paging = Paging()
    other = paging.f.meeting(emails=(B,))
    batch = paging.read(ids=(other, paging.meeting), per_meeting_limit=2)
    # The canned rows are ordinal 0 (the first Meeting asked).
    first, second = batch.meetings
    assert first.communications.next_cursor is not None
    assert second.communications.next_cursor is None
    alone = paging.read(first.communications.next_cursor, ids=(other,), per_meeting_limit=50)
    assert _ids(alone) == [f"cmsg_ctxrow{n:06d}" for n in range(3, TOTAL + 1)]


def test_the_first_page_window_is_frozen_in_the_cursor() -> None:
    """A Meeting still ahead: its window ends now; later pages keep page 1's end."""
    paging = Paging(start=NOW + timedelta(days=2))
    first = paging.read(per_meeting_limit=2)
    window = first.meetings[0].communications.window
    assert window.clipped_to_now and window.end == NOW
    paging.clock.at = NOW + timedelta(hours=5)
    second = paging.read(_cursor_of(first), per_meeting_limit=2)
    assert second.meetings[0].communications.window == window
    (_, query) = paging.f.mail.context_calls
    assert query.meetings[0].window_end == NOW
    # The token carries page 1's instant, so the third page reads it too.
    third = paging.read(_cursor_of(second), per_meeting_limit=2)
    assert third.meetings[0].communications.window == window


def test_the_first_page_payload_adds_only_next_cursor_and_page() -> None:
    paging = Paging()
    payload = context_payload(paging.read(per_meeting_limit=2))
    assert payload["page"] == {"continuation": False, "cursor_state": None}
    (entry,) = payload["meetings"]  # type: ignore[misc]
    assert isinstance(entry["communications"]["next_cursor"], str)  # type: ignore[index]
    assert entry["pulse"] is not None and entry["history"] is not None  # type: ignore[index]


# ---- the token format --------------------------------------------------------------------


def test_the_context_position_round_trips() -> None:
    position = ContextPosition(True, 7, 3, 12345, NOW, "cmsg_ctxrow000009", NOW)
    token = encode_cursor(CommunicationsCursor("a" * 64, "b" * 64, position))
    assert decode_cursor(token, context_position).position == position


@pytest.mark.parametrize(
    "document",
    [
        [0, 1, 1, 0, T, "cmsg_ctxrow000001"],
        [
            2,
            1,
            1,
            0,
            T,
            "cmsg_ctxrow000001",
            T,
        ],
        [
            True,
            1,
            1,
            0,
            T,
            "cmsg_ctxrow000001",
            T,
        ],
        [
            0,
            8,
            1,
            0,
            T,
            "cmsg_ctxrow000001",
            T,
        ],
        [
            0,
            1,
            -1,
            0,
            T,
            "cmsg_ctxrow000001",
            T,
        ],
        [0, 1, 1, 0, "2026-11-21T12:00:00Z", "cmsg_ctxrow000001", T],
        [0, 1, 1, 0, T, "nope", T],
        [0, 1, 1, 0, T, "cmsg_ctxrow000001", None],
        [T, "cmsg_ctxrow000001"],
    ],
)
def test_a_malformed_context_position(document: object) -> None:
    raw = json.dumps({"b": "a" * 64, "p": document, "s": "b" * 64, "v": 1}).encode()
    token = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    with pytest.raises(CursorMalformedError):
        decode_cursor(token, context_position)


# ---- corrective cycle 1 --------------------------------------------------------------------


def test_a_continuation_that_finds_nothing_knows_no_total() -> None:
    """N-2: an empty continuation page answers `matched_total` null, never 0."""
    paging = Paging()
    first = paging.read(per_meeting_limit=TOTAL - 1)
    token = _cursor_of(first)
    paging.f.mail.context_rows = paging.f.mail.context_rows[:-1]  # the last moved away
    (context,) = paging.read(token).meetings
    section = context.communications
    assert (section.messages, section.matched_total, section.status_summary) == ((), None, None)
    assert (section.truncated, section.next_cursor) == (False, None)
    (entry,) = context_payload(paging.read(token))["meetings"]  # type: ignore[misc]
    assert entry["communications"]["matched_total"] is None  # type: ignore[index]


def test_a_restart_knows_no_total() -> None:
    """N-2: `scope_changed_restart_required` answers `matched_total` null."""
    paging = Paging()
    token = _cursor_of(paging.read(per_meeting_limit=2))
    answer = paging.read(token, grants=())
    assert answer.page.cursor_state == "scope_changed_restart_required"
    assert answer.meetings[0].communications.matched_total is None


def test_a_search_text_rederivation_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    """N-3: the Principal's search-text versions are in `s`."""
    paging = Paging()
    token = _cursor_of(paging.read(per_meeting_limit=2))
    communications = type(paging.f.unit.communications)
    monkeypatch.setattr(
        communications,
        "list_search_text_versions",
        lambda self, principal_id: ("comms_search_text_v2", "comms_search_text_v3"),
    )
    answer = paging.read(token)
    assert answer.page.cursor_state == "scope_changed_restart_required"


def test_a_future_read_instant_is_clamped_to_now() -> None:
    """N-6: a client can recompute `b`; its instant never widens the window past now."""
    paging = Paging(start=NOW + timedelta(days=2))
    token = _cursor_of(paging.read(per_meeting_limit=2))
    assert token is not None
    decoded = decode_cursor(token, context_position)
    position = decoded.position
    assert isinstance(position, ContextPosition)
    future = NOW + timedelta(days=1)
    reads = paging.reads()
    forged = encode_cursor(
        CommunicationsCursor(
            reads._binding(P, paging.meeting, 14, future),
            decoded.scope,
            ContextPosition(
                position.automated,
                position.tier,
                position.overlap,
                position.rank,
                position.message_time,
                position.message_id,
                future,
            ),
        )
    )
    paging.clock.at = NOW + timedelta(hours=1)
    answer = paging.read(forged, reads=reads)
    window = answer.meetings[0].communications.window
    assert window.end == NOW + timedelta(hours=1)
