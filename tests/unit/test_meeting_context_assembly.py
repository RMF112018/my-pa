"""WP5-S3: the `meetings.context.read` assembler over the FAST fakes.

`MeetingContextReads` over `IngestUnitOfWork`: the Meeting plane is the conftest
fake (Meetings made through `MeetingApplication.create_meeting`), the
communications plane `FakeCommunications`, whose candidate statement is canned
(the statement itself is the database tier's,
`tests/database/test_meeting_context_communications.py`). Proved here:

* the request bounds and their SafeDetail tokens; duplicates dropped;
* what the one candidate query asks: the owner's keys excluded, the bridged
  non-ASCII spellings added under their attendee key, `gmp` never asked, a
  Meeting with nothing to ask not asked at all, one call for the whole batch;
* how a returned row is rendered: `matched_by`, the matched attendees and
  identifiers in the Meeting's own order, the limit, `matched_total` and
  `truncated`, and **never a snippet of a withheld or truncated body** (the
  assembler's own guard, whatever the statement returns);
* the provider binding states and `not_found`;
* (WP-RANK) every title term of the batch classed in one frequency read, only
  the distinctive and common terms asked, the distinctive ones named, and the
  per-class counts (never the words) answered.

Every value is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.application.errors import InvalidRequestError, SafeDetail
from my_pa.application.meeting_context import (
    MeetingContextReads,
    MeetingContextRequest,
    context_payload,
)
from my_pa.application.meetings import MeetingApplication
from my_pa.contracts.ports import (
    CommunicationMailboxItemRecord,
    CommunicationMessageRecord,
    CommunicationObservationRecord,
    CommunicationParticipantRecord,
    CommunicationProjection,
    MeetingContextCandidateRow,
    MeetingProviderReviewMarkRecord,
    TitleTermFrequencies,
)
from my_pa.domain.meeting.model import MeetingCreateRequest, normalize_attendee
from tests.conftest import World
from tests.unit.communications_ingest_fakes import IngestUnitOfWork, IngestWorld

P: Final = "prn_ctxassembly0001"
NOW: Final = datetime(2026, 11, 21, 12, tzinfo=UTC)
START: Final = NOW - timedelta(hours=3)
APP: Final = MeetingApplication()
A: Final = "alpha.ctx@example.test"
B: Final = "bravo.ctx@example.test"
SELF: Final = "owner.ctx@example.test"
#: Stored `lower`, attendee `casefold` (ruling D11).
SHARP_STORED: Final = "straße.ctx@example.test"
SHARP_KEY: Final = "strasse.ctx@example.test"


class Fixture:
    def __init__(self) -> None:
        self.meetings = World()
        self.mail = IngestWorld()
        self.unit = IngestUnitOfWork(self.mail, meetings=self.meetings)
        self._n = 0

    def meeting(
        self, *, title: str = "Coordination", emails: tuple[str, ...] = (), **fields: object
    ) -> str:
        self._n += 1
        request = MeetingCreateRequest(
            title=title,
            start_at=START,
            timezone_name="UTC",
            attendees=tuple(normalize_attendee(email=email) for email in emails),
            **fields,  # type: ignore[arg-type]
        )
        created = APP.create_meeting(self.unit, P, request, f"ctx-{self._n}", NOW)
        return created.meeting.meeting_id

    def participant(
        self,
        n: int,
        address: str,
        *,
        sent: bool = False,
        verification: str = "verified",
        sender: str | None = None,
    ) -> None:
        """One synthetic message whose `from` is `address` (in the sent lane when `sent`).

        `sender`, when given, is its `sender` participant (a send on behalf of `address`).
        """
        message_id, item_id, observation_id = (
            f"cmsg_ctxfast{n:06d}",
            f"cmitm_ctxfast{n:06d}",
            f"cobs_ctxfast{n:06d}",
        )
        communications = self.unit.communications
        communications.insert_message(
            P,
            CommunicationMessageRecord(
                message_id=message_id,
                mailbox_ref="mbx-synthetic",
                identity_kind="provider_returned",
                identity_value=f"<{n}@example.invalid>",
                conversation_id=None,
                subject="Plain",
                sender_address=address,
                message_time=START - timedelta(days=1),
                message_time_basis="sent",
                has_attachments=False,
                projection=CommunicationProjection(
                    body_state="present",
                    body_sha256="0" * 64,
                    body_utf8_bytes=1,
                    content_type="text",
                    search_text="x",
                    search_text_sha256="1" * 64,
                    search_text_version="comms_search_text_v2",
                    search_text_basis="body_content",
                    search_text_flags=(),
                    text_snapshot_id="isnp_ctxfast000001",
                    text_record_ordinal=n,
                ),
                first_snapshot_id="isnp_ctxfast000001",
                latest_snapshot_id="isnp_ctxfast000001",
            ),
        )
        communications.insert_item(
            P,
            CommunicationMailboxItemRecord(
                item_id=item_id,
                message_id=message_id,
                mailbox_ref="mbx-synthetic",
                provider_id=f"AAMk-{n}",
                provider_id_format="mutable",
                first_snapshot_id="isnp_ctxfast000001",
            ),
        )
        communications.insert_observation(
            P,
            CommunicationObservationRecord(
                observation_id=observation_id,
                item_id=item_id,
                snapshot_id="isnp_ctxfast000001",
                record_ordinal=n,
                classification="accepted",
                reasons=(),
                folder_role="sent" if sent else "inbox",
                lane_verification=verification,
                selected_field="sent",
                selected_utc=START,
                received_utc=None,
                received_state="absent",
                sent_utc=START,
                sent_state="present",
                body_sha256="0" * 64,
                unique_body_sha256=None,
                participants={
                    "from": (address,),
                    "sender": () if sender is None else (sender,),
                },
            ),
        )
        rows = [CommunicationParticipantRecord(message_id, "from", address, observation_id)]
        if sender is not None:
            rows.append(
                CommunicationParticipantRecord(message_id, "sender", sender, observation_id)
            )
        communications.insert_participants(P, rows)

    def reads(self) -> MeetingContextReads:
        return MeetingContextReads(unit_of_work=lambda: self.unit, clock=lambda: NOW)

    def read(self, ids: list[str], **fields: object) -> object:
        return self.reads().read(P, MeetingContextRequest(meeting_ids=ids, **fields))  # type: ignore[arg-type]


def _row(ordinal: int, n: int, **fields: object) -> MeetingContextCandidateRow:
    values: dict[str, object] = {
        "ordinal": ordinal,
        "message_id": f"cmsg_ctxrow{n:06d}",
        "conversation_id": None,
        "message_time": START - timedelta(hours=n),
        "subject": "Synthetic subject",
        "sender_address": A,
        "has_attachments": False,
        "body_state": "present",
        "search_text_version": "comms_search_text_v2",
        "search_text_flags": (),
        "identity_conflict": False,
        "participants_reconciled": False,
        "participants_disagreed": False,
        "source_unavailable": False,
        "tier": 3,
        "overlap": 1,
        "rank": 0,
        "matched_keys": (A,),
        "matched_identifiers": (),
        "title_hit": False,
        "project_number_hit": False,
        "conversation_hits": 1,
        "matched_total": 1,
        "snippet": "synthetic snippet",
    }
    values.update(fields)
    return MeetingContextCandidateRow(**values)  # type: ignore[arg-type]


# ---- the request ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "token"),
    [
        # WP5-2 V2-3: each token names the field and the rule it broke.
        ({"meeting_ids": []}, SafeDetail.MEETING_IDS_COUNT),
        ({"meeting_ids": "mtg_" + "0" * 26}, SafeDetail.MEETING_IDS_FORMAT),
        ({"meeting_ids": ["mtg_" + "0" * 26] * 11}, SafeDetail.MEETING_IDS_COUNT),
        ({"meeting_ids": ["mser_" + "0" * 26]}, SafeDetail.MEETING_IDS_FORMAT),
        ({"lookback_days": 0}, SafeDetail.LOOKBACK_DAYS_RANGE),
        ({"lookback_days": 91}, SafeDetail.LOOKBACK_DAYS_RANGE),
        ({"lookback_days": True}, SafeDetail.LOOKBACK_DAYS_RANGE),
        ({"per_meeting_limit": 0}, SafeDetail.PER_MEETING_LIMIT_RANGE),
        ({"per_meeting_limit": 51}, SafeDetail.PER_MEETING_LIMIT_RANGE),
    ],
)
def test_the_request_bounds(fields: dict[str, object], token: SafeDetail) -> None:
    values: dict[str, object] = {"meeting_ids": ["mtg_" + "0" * 26]}
    values.update(fields)
    with pytest.raises(InvalidRequestError) as refused:
        Fixture().reads().read(P, MeetingContextRequest(**values))  # type: ignore[arg-type]
    assert refused.value.safe_details == (token,)


# ---- what is asked ----------------------------------------------------------------


def test_one_query_for_the_batch_with_self_excluded_and_the_bridge_added() -> None:
    f = Fixture()
    f.participant(1, SELF, sent=True)
    f.participant(2, SHARP_STORED)
    asking = f.meeting(emails=(A, SELF, "Straße.ctx@example.test"), description="RFI 7 and GMP")
    nothing = f.meeting(title="Weekly sync")
    third = f.meeting(emails=(B,))
    answer = f.read([asking, nothing, third, asking])
    assert len(f.mail.context_calls) == 1
    (query,) = f.mail.context_calls
    assert [m.ordinal for m in query.meetings] == [0, 2]
    first = query.meetings[0]
    assert set(first.addresses) == {(A, A), (SHARP_KEY, SHARP_KEY), (SHARP_STORED, SHARP_KEY)}
    assert first.identifiers == (("rfi", "7"),)
    # WP-RANK: "Coordination" is in no message of the fake: absent, asked, not distinctive.
    assert (first.title_terms, first.distinctive_title_terms) == (("Coordination",), ())
    assert (query.limit, query.identifier_version) == (15, "comms_identifiers_v2")
    contexts = answer.meetings  # type: ignore[attr-defined]
    assert [c.meeting.meeting_id for c in contexts] == [asking, nothing, third]
    assert contexts[1].communications.state.value == "no_inputs"
    assert [a.is_self for a in contexts[0].attendees].count(True) == 1


def test_an_unverified_lane_is_self_only_without_a_verified_one() -> None:
    """Ruling B-3 (`self_from_sent_lane_v3`) over the FAST fake."""
    f = Fixture()
    f.participant(1, A, sent=True, verification="unverified_lane_claim")
    meeting = f.meeting(emails=(A, B))
    answer = f.read([meeting])
    (context,) = answer.meetings  # type: ignore[attr-defined]
    assert answer.self_addresses.state.value == "derived_unverified"  # type: ignore[attr-defined]
    assert {a.email: a.is_self for a in context.attendees} == {A: True, B: False}
    assert context.communications.missing[-1].value == "self_unverified"
    f.participant(2, SELF, sent=True)
    answer = f.read([meeting])
    (context,) = answer.meetings  # type: ignore[attr-defined]
    assert answer.self_addresses.state.value == "derived"  # type: ignore[attr-defined]
    assert {a.email: a.is_self for a in context.attendees} == {A: False, B: False}
    assert "self_unverified" not in [c.value for c in context.communications.missing]
    assert set(f.mail.context_calls[-1].meetings[0].addresses) == {(A, A), (B, B)}


@pytest.mark.parametrize("verification", ["verified", "unverified_lane_claim"])
def test_a_send_on_behalf_makes_the_sender_self_never_the_colleague(verification: str) -> None:
    """WP-SELFADDR: the acting address (`sender`, else `from`) of the sent lane is self."""
    f = Fixture()
    f.participant(1, A, sent=True, verification=verification, sender=SELF)
    f.participant(2, A, sender=A)  # the colleague's own inbound mail
    meeting = f.meeting(emails=(A, B, SELF))
    answer = f.read([meeting])
    (context,) = answer.meetings  # type: ignore[attr-defined]
    owner = answer.self_addresses  # type: ignore[attr-defined]
    assert (owner.count, owner.used) == (1, 1)
    assert {a.email: a.is_self for a in context.attendees} == {A: False, B: False, SELF: True}
    assert context_payload(answer)["self_addresses"]["rule"] == "self_from_sent_lane_v3"  # type: ignore[arg-type,index]
    assert set(f.mail.context_calls[-1].meetings[0].addresses) == {(A, A), (B, B)}


def test_nothing_to_ask_issues_no_candidate_statement() -> None:
    f = Fixture()
    answer = f.read([f.meeting(title="Weekly sync")])
    assert f.mail.context_calls == []
    assert f.mail.title_frequency_calls == []  # WP-RANK: no term, no frequency read
    assert answer.meetings[0].communications.messages == ()  # type: ignore[attr-defined]


# ---- how rows are rendered --------------------------------------------------------------


def test_a_withheld_or_truncated_body_never_has_a_snippet() -> None:
    """The assembler's own guard (prove-red m10): the statement's row is not trusted."""
    f = Fixture()
    meeting = f.meeting(emails=(A,))
    f.mail.context_rows = [
        _row(0, 1, body_state="withheld", snippet="leaked withheld text", matched_total=3),
        _row(0, 2, body_state="truncated", snippet="leaked truncated text", matched_total=3),
        _row(0, 3, snippet="s" * 400, matched_total=3),
    ]
    (context,) = f.read([meeting]).meetings  # type: ignore[attr-defined]
    assert [m.snippet for m in context.communications.messages] == [None, None, "s" * 300]
    assert "leaked" not in repr(context_payload(f.read([meeting])))  # type: ignore[arg-type]


def test_reasons_attendees_identifiers_limit_and_total() -> None:
    f = Fixture()
    meeting = f.meeting(title="RFI 9 slab", emails=(A, B), description="CO 2")
    f.mail.context_rows = [
        _row(
            0,
            n,
            tier=1,
            overlap=2,
            matched_keys=(A, B),
            matched_identifiers=(("co", "2"), ("rfi", "9")),
            title_hit=True,
            project_number_hit=True,
            matched_total=4,
        )
        for n in range(1, 5)
    ]
    answer = f.read([meeting], per_meeting_limit=2)
    (context,) = answer.meetings  # type: ignore[attr-defined]
    section = context.communications
    assert len(section.messages) == 2
    assert (section.matched_total, section.truncated) == (4, True)
    first = section.messages[0]
    assert [r.value for r in first.matched_by] == [
        "participants",
        "identifiers",
        "project_number",
        "title_terms",
    ]
    ids = {a.email: a.attendee_id for a in context.attendees}
    assert set(first.matched_attendee_ids) == {ids[A], ids[B]}
    # The Meeting's order: the title's RFI 9 before the description's CO 2.
    assert first.matched_identifiers == ("rfi:9", "co:2")


def test_the_binding_states_and_not_found() -> None:
    f = Fixture()
    meeting = f.meeting(emails=(A,))
    unknown = "mtg_" + "0" * 26
    answer = f.read([unknown, meeting])
    (context,) = answer.meetings  # type: ignore[attr-defined]
    assert context.provider_binding_state.value == "unbound"
    assert "provider_unbound" in [c.value for c in context.communications.missing]
    assert answer.not_found == (unknown,)  # type: ignore[attr-defined]
    f.meetings.meeting_provider_review_marks[(P, meeting)] = MeetingProviderReviewMarkRecord(
        meeting_id=meeting, marked_at=NOW
    )
    (marked,) = f.read([meeting]).meetings  # type: ignore[attr-defined]
    assert marked.provider_binding_state.value == "no_provider_event"


def test_the_payload_has_no_input_address_or_term() -> None:
    f = Fixture()
    f.participant(1, SELF, sent=True)
    meeting = f.meeting(title="Curtain wall", emails=(A, SELF))
    f.mail.context_rows = [replace(_row(0, 1), subject=None)]
    payload = context_payload(f.read([meeting]))  # type: ignore[arg-type]
    rendered = repr(payload["self_addresses"]) + repr(payload["versions"])
    assert SELF not in rendered
    (entry,) = payload["meetings"]  # type: ignore[misc]
    assert "curtain" not in repr(entry["communications"]["inputs"]).lower()  # type: ignore[index]


def test_an_all_not_found_answer_still_has_an_empty_meetings_array() -> None:
    """WP5-2 V2-3 (F3): every id unknown answers `meetings: []`, never omits it."""
    unknown = ["mtg_" + "0" * 26, "mtg_" + "1" * 26]
    payload = context_payload(Fixture().read(unknown))  # type: ignore[arg-type]
    assert payload["meetings"] == []
    assert payload["not_found"] == unknown


def test_automated_senders_reach_the_query_and_only_their_count_the_answer() -> None:
    """WP5-2 V2-2: case-folded and distinct in the query; the answer states the count."""
    f = Fixture()
    meeting = f.meeting(emails=(A,))
    reads = MeetingContextReads(
        unit_of_work=lambda: f.unit,
        clock=lambda: NOW,
        automated_senders=("Robot@Example.org", "robot@example.org", "b@example.com"),
    )
    answer = reads.read(P, MeetingContextRequest(meeting_ids=[meeting]))
    (query,) = f.mail.context_calls
    assert query.automated_senders == ("b@example.com", "robot@example.org")
    versions = context_payload(answer)["versions"]
    assert isinstance(versions, dict)
    assert versions["automated_senders_count"] == 2
    assert versions["ranking_rule"] == "meeting_context_rank_v2"
    assert "robot" not in repr(context_payload(answer)).lower()


# ---- WP-RANK: the title-term classes ----------------------------------------------------


def test_title_terms_are_classed_once_per_batch_and_only_counted_ones_are_asked() -> None:
    f = Fixture()
    # Of 1,000 visible messages: a distinctive, a ubiquitous, a common and an absent word.
    f.mail.title_frequencies = TitleTermFrequencies(
        total=1000, by_term={"Harbor": 5, "Acme": 900, "Pier": 100, "Zinc": 0}
    )
    rich = f.meeting(title="Acme Harbor Pier Zinc")
    common = f.meeting(title="Acme Pier", emails=(A,))
    ubiquitous = f.meeting(title="Acme weekly")
    answer = f.read([rich, common, ubiquitous])
    assert f.mail.title_frequency_calls == [("Acme", "Harbor", "Pier", "Zinc")]
    (query,) = f.mail.context_calls
    asked = {m.ordinal: (m.title_terms, m.distinctive_title_terms) for m in query.meetings}
    assert asked == {
        0: (("Harbor", "Pier", "Zinc"), ("Harbor",)),
        1: (("Pier",), ()),
        2: ((), ()),
    }
    contexts = answer.meetings  # type: ignore[attr-defined]
    classes = [c.communications.inputs.title_term_classes for c in contexts]
    assert [(k.distinctive, k.common, k.ubiquitous, k.absent) for k in classes] == [
        (1, 1, 1, 1),
        (0, 1, 1, 0),
        (0, 0, 1, 0),
    ]
    # The raw count is unchanged; an all-ubiquitous title still asks (its state is `ok`).
    assert [c.communications.inputs.title_terms for c in contexts] == [4, 2, 1]
    assert contexts[2].communications.state.value == "ok"
    payload = context_payload(answer)  # type: ignore[arg-type]
    first = payload["meetings"][0]["communications"]["inputs"]  # type: ignore[index]
    assert first["title_term_classes"] == {  # type: ignore[index]
        "distinctive": 1,
        "common": 1,
        "ubiquitous": 1,
        "absent": 1,
    }
    rendered = repr(
        [m["communications"]["inputs"] for m in payload["meetings"]]  # type: ignore[index,union-attr]
    ).lower()
    for word in ("acme", "harbor", "pier", "zinc"):
        assert word not in rendered
    assert context_payload(answer)["versions"]["title_terms_rule"] == "meeting_title_terms_v2"  # type: ignore[index]


# ---- history (WP-SERIESCTX) ----------------------------------------------------------------


def _at(f: Fixture, title: str, days: int, **fields: object) -> str:
    f._n += 1
    request = MeetingCreateRequest(
        title=title,
        start_at=START - timedelta(days=days),
        timezone_name="UTC",
        **fields,  # type: ignore[arg-type]
    )
    return APP.create_meeting(f.unit, P, request, f"hist-{f._n}", NOW).meeting.meeting_id


def test_the_history_answers_metadata_only_and_never_a_body() -> None:
    f = Fixture()
    body, prep_body = "SECRET-NOTE-BODY decisions", "SECRET-PREP-BODY agenda"
    first = _at(
        f,
        "Weekly OAC",
        14,
        series_title="Synthetic OAC series",
        notes_markdown=body,
        prep_markdown=prep_body,
    )
    series_id = f.unit.meetings.read_meeting(P, first).meeting_series_id  # type: ignore[union-attr]
    plain = _at(f, "Weekly OAC", 7, meeting_series_id=series_id)
    titled = _at(f, "Updated: weekly oac", 3, attendees=(normalize_attendee(email=A.upper()),))
    # Same title, but only the owner in common: never a match.
    _at(f, "Weekly OAC", 2, attendees=(normalize_attendee(email=SELF),))
    target = _at(
        f,
        "Weekly OAC",
        0,
        meeting_series_id=series_id,
        attendees=(normalize_attendee(email=A), normalize_attendee(email=SELF)),
    )
    f.participant(1, SELF, sent=True)
    answer = f.read([target])
    (context,) = answer.meetings  # type: ignore[attr-defined]
    history = context.history
    assert [o.meeting_id for o in history.occurrences] == [titled, plain, first]
    assert [o.basis.value for o in history.occurrences] == [
        "title_and_attendees",
        "series",
        "series",
    ]
    assert (history.basis.value, history.occurrences_total, history.truncated) == (
        "series",
        3,
        False,
    )
    payload = context_payload(answer)  # type: ignore[arg-type]
    rendered = payload["meetings"][0]["history"]  # type: ignore[index]
    oldest = rendered["occurrences"][2]  # type: ignore[index]
    assert set(oldest) == {"meeting_id", "title", "start_at", "basis", "prep", "notes"}
    assert set(oldest["prep"]) == {"prep_version_id", "version_number"}
    assert set(oldest["notes"]) == {
        "note_version_id",
        "version_number",
        "supersedes_note_version_id",
        "character_count",
        "recorded_at",
        "is_current",
    }
    assert oldest["notes"]["character_count"] == len(body)
    assert oldest["notes"]["is_current"] is True
    assert rendered["occurrences"][0]["notes"] is None  # type: ignore[index]
    assert rendered["occurrences"][0]["prep"] is None  # type: ignore[index]
    text = repr(payload)
    assert "SECRET-NOTE-BODY" not in text and "SECRET-PREP-BODY" not in text
    assert "body_markdown" not in text
    assert payload["versions"]["history_rule"] == "meeting_history_v1"  # type: ignore[index]


def test_a_meeting_without_history_answers_basis_none() -> None:
    f = Fixture()
    lone = f.meeting(title="One-off walkthrough", emails=(A,))
    payload = context_payload(f.read([lone]))  # type: ignore[arg-type]
    assert payload["meetings"][0]["history"] == {  # type: ignore[index]
        "basis": "none",
        "occurrences": [],
        "occurrences_total": 0,
        "truncated": False,
    }
