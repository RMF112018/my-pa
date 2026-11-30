"""WP-MCS: mail status in `meetings.context.read`, over the FAST fakes.

`MeetingContextReads` over `IngestUnitOfWork`: the mail is ingested and
restatused through the real WP-MS2 path (`tests/unit/test_communications_status`'s
synthetic records), the Meetings are made through `MeetingApplication`, and the
candidate statement is canned (its SQL is the database tier's,
`tests/database/test_meeting_context_status.py`). Proved here:

* each returned message's `status` is exactly the part `communications.search`
  answers for it (stage B under the configured automated senders, the
  search's coverage reasons, an override's event but never its reason), and
  agrees with `communications.read` on every level;
* `status_summary` counts the final conversation status of every matched
  conversation, not only the returned ones; `truncated_waiting_on_me` says a
  waiting conversation was cut;
* `status_state` (`ready`, `partial_stale`, `not_computed`), `status_stale` and
  `versions.status_rule`; before a full pass every status and summary is null;
* the returned messages and their order are the candidate rows', whatever the
  statuses.

Every address, subject and identifier is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any, Final

import pytest

from my_pa.application.communications_search import (
    CommunicationsReads,
    ReadRequest,
    SearchRequest,
    read_payload,
    search_payload,
    status_view_payload,
)
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.communications_status_overrides import OverrideRequest, apply_override
from my_pa.application.meeting_context import (
    MeetingContextAnswer,
    MeetingContextReads,
    MeetingContextRequest,
    context_payload,
)
from my_pa.application.meetings import MeetingApplication
from my_pa.contracts.ports import MeetingContextCandidateRow
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.mail_status import MailStatus, OverrideAction
from my_pa.domain.meeting.model import MeetingCreateRequest
from tests.conftest import World
from tests.unit.communications_ingest_fakes import (
    IngestUnitOfWork,
    IngestWorld,
    unit_of_work_factory,
)
from tests.unit.test_communications_ingest import P, Scene
from tests.unit.test_communications_status import (
    ALICE,
    BOT,
    GRANTS,
    NOW,
    OWNER,
    _search_row,
    imid,
    pub,
    rec,
)

APP: Final = MeetingApplication()
REASON: Final = "Settled on the site walk."
#: The read-time reasons a search adds and a read never does (WP-MS2, `_part`).
COVERAGE_REASONS: Final = frozenset({"outside_coverage", "coverage_incomplete_since"})


class Mail:
    """The status world: ingested, restatused, one message override set."""

    def __init__(self) -> None:
        self.scene = Scene()
        self.scene.ingest(
            "a-comms.json",
            pub(
                17,
                [
                    # The owner's sent message: the self set; waiting on others.
                    rec(9, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-9", subject="Hi"),
                    # conv-1: replied by the mail client.
                    rec(1, verb=102, verb_name="reply", verb_time="2026-11-17T12:30:00Z"),
                    # conv-3: an automated sender's, waiting on me until stage B.
                    rec(3, sender=BOT, conv="conv-3"),
                    # conv-4: two matched messages, one conversation, waiting on me.
                    rec(4, conv="conv-4", when="2026-11-17T10:00:00Z"),
                    rec(5, conv="conv-4", to=(), cc=(OWNER,), when="2026-11-17T11:00:00Z"),
                    # conv-6 and conv-7: waiting on me; conv-7's message is overridden.
                    rec(6, conv="conv-6", when="2026-11-17T09:00:00Z"),
                    rec(7, conv="conv-7", when="2026-11-17T08:00:00Z"),
                ],
            ),
        )
        # A later day, so day 18 is a coverage gap after conv-9's owner message.
        self.scene.ingest(
            "b-comms.json",
            pub(19, [rec(8, conv="conv-8", when="2026-11-19T12:00:00Z")]),
        )
        self.restatus()
        self.override(7)

    @property
    def world(self) -> IngestWorld:
        return self.scene.world

    def restatus(self) -> None:
        CommunicationsRestatus(
            unit_of_work=unit_of_work_factory(self.world), clock=lambda: NOW
        ).restatus(P)

    def id(self, n: int) -> str:
        return _search_row(self.world, n).message_id

    def override(self, n: int) -> None:
        with IngestUnitOfWork(self.world) as unit:
            apply_override(
                unit,
                P,
                OverrideRequest(
                    action=OverrideAction.SET,
                    message_id=self.id(n),
                    conversation_id=None,
                    status=MailStatus.NO_ACTION_NEEDED.value,
                    reason=REASON,
                    idempotency_key=f"mcs-{n}",
                ),
                now=NOW,
                correlation_id="corr_mcstest000000001",
                issue_id=lambda kind: (
                    f"csov_mcs{n:010d}"
                    if kind is IdKind.COMMUNICATION_STATUS_OVERRIDE_EVENT
                    else ""
                ),
            )

    def row(self, ordinal: int, n: int, **fields: object) -> MeetingContextCandidateRow:
        message = next(m for m in self.world.messages.values() if m.identity_value == imid(n))
        values: dict[str, object] = {
            "ordinal": ordinal,
            "message_id": message.message_id,
            "conversation_id": message.conversation_id,
            "message_time": message.message_time,
            "subject": message.subject,
            "sender_address": message.sender_address,
            "has_attachments": False,
            "body_state": "present",
            "search_text_version": "comms_search_text_v2",
            "search_text_flags": (),
            "identity_conflict": False,
            "participants_reconciled": False,
            "participants_disagreed": False,
            "source_unavailable": False,
            "tier": 4,
            "overlap": 1,
            "rank": 0,
            "matched_keys": (ALICE,),
            "matched_identifiers": (),
            "title_hit": False,
            "project_number_hit": False,
            "conversation_hits": 1,
            "matched_total": 1,
            "snippet": None,
        }
        values.update(fields)
        return MeetingContextCandidateRow(**values)  # type: ignore[arg-type]

    def page(
        self, ordinal: int, returned: list[int], matched: list[int]
    ) -> list[MeetingContextCandidateRow]:
        """A Meeting's canned page: `returned` in order; the first row names `matched`."""
        ids = tuple(self.id(n) for n in matched)
        return [
            self.row(
                ordinal,
                n,
                matched_total=len(matched),
                matched_message_ids=ids if position == 0 else (),
            )
            for position, n in enumerate(returned)
        ]

    def read(
        self, rows: list[MeetingContextCandidateRow], meetings: int = 1, **fields: object
    ) -> MeetingContextAnswer:
        self.world.context_rows = rows
        unit = IngestUnitOfWork(self.world, meetings=World())
        ids = [
            APP.create_meeting(
                unit,
                P,
                MeetingCreateRequest(
                    title="Budget review",
                    start_at=NOW - timedelta(hours=3),
                    timezone_name="UTC",
                ),
                f"mcs-meeting-{k}",
                NOW,
            ).meeting.meeting_id
            for k in range(meetings)
        ]
        reads = MeetingContextReads(
            unit_of_work=lambda: unit, clock=lambda: NOW, automated_senders=(BOT,)
        )
        return reads.read(P, MeetingContextRequest(meeting_ids=ids, **fields))  # type: ignore[arg-type]

    def search(self, numbers: list[int]) -> dict[str, Any]:
        self.world.search_rows = [_search_row(self.world, n) for n in numbers]
        reads = CommunicationsReads(
            unit_of_work=unit_of_work_factory(self.world),
            clock=lambda: NOW,
            automated_senders=(BOT,),
        )
        payload = search_payload(reads.search(P, SearchRequest(limit=50), grants=GRANTS))
        return {r["message_id"]: r["status"] for r in payload["results"]}  # type: ignore[attr-defined]

    def read_statuses(self, numbers: list[int]) -> dict[str, Any]:
        reads = CommunicationsReads(
            unit_of_work=unit_of_work_factory(self.world),
            clock=lambda: NOW,
            automated_senders=(BOT,),
        )
        payload = read_payload(
            reads.read(P, ReadRequest(message_ids=tuple(self.id(n) for n in numbers)))
        )
        return {m["message_id"]: m["status"] for m in payload["messages"]}  # type: ignore[attr-defined]


@pytest.fixture
def mail() -> Mail:
    return Mail()


RETURNED: Final = [1, 3, 4, 7, 9]
MATCHED: Final = [1, 3, 4, 6, 7, 9]


def _messages(payload: dict[str, Any], meeting: int = 0) -> dict[str, Any]:
    section = payload["meetings"][meeting]["communications"]
    return {m["message_id"]: m["status"] for m in section["messages"]}


# ---- the parts are the search's ------------------------------------------------------


def test_each_returned_message_carries_exactly_the_search_status(mail: Mail) -> None:
    payload = context_payload(mail.read(mail.page(0, RETURNED, MATCHED)))
    context = _messages(payload)
    searched = mail.search(RETURNED)
    assert set(context) == {mail.id(n) for n in RETURNED}
    assert all(context[message_id] is not None for message_id in context)
    for message_id, status in context.items():
        assert status == searched[message_id], message_id
    # Stage B under the configured automated senders: the bot's message is no action.
    bot = context[mail.id(3)]
    assert bot["message"]["status"] == bot["conversation"]["status"] == "no_action_needed"
    assert "automated_sender" in bot["message"]["reasons"]
    assert mail.world.statuses[(P, mail.id(3))].status == "waiting_on_me"  # stored, never staged
    # Both levels: conv-4's waiting is its conversation's; the replied message is outlook's.
    assert context[mail.id(4)]["conversation"]["status"] == "waiting_on_me"
    replied = context[mail.id(1)]["message"]
    assert (replied["status"], replied["basis"]) == ("replied", "outlook")
    assert context[mail.id(9)]["message"]["status"] == "waiting_on_others"
    # The search's read-time coverage reason (never stored, never on a read).
    assert "coverage_incomplete_since" in context[mail.id(9)]["message"]["reasons"]


def test_the_status_agrees_with_the_read_and_never_answers_the_override_reason(
    mail: Mail,
) -> None:
    payload = context_payload(mail.read(mail.page(0, RETURNED, MATCHED)))
    context = _messages(payload)
    read = mail.read_statuses(RETURNED)
    for message_id, status in context.items():
        for level in ("conversation", "message"):
            mine, theirs = status[level], read[message_id][level]
            assert {k: v for k, v in mine.items() if k not in {"reasons", "override"}} == {
                k: v for k, v in theirs.items() if k not in {"reasons", "override"}
            }, (message_id, level)
            assert [r for r in mine["reasons"] if r not in COVERAGE_REASONS] == theirs["reasons"]
            if theirs["override"] is None:
                assert mine["override"] is None
            else:
                assert mine["override"] == {
                    k: v for k, v in theirs["override"].items() if k != "reason"
                }
    overridden = context[mail.id(7)]["message"]
    assert (overridden["status"], overridden["basis"]) == ("no_action_needed", "override")
    assert overridden["override"]["event_id"] == "csov_mcs0000000007"
    assert read[mail.id(7)]["message"]["override"]["reason"] == REASON  # the read answers it
    assert REASON not in repr(payload)
    assert "reason" not in overridden["override"]


# ---- the summary over the whole matched set -----------------------------------------------


def test_the_summary_counts_every_matched_conversation_and_states_the_cut(mail: Mail) -> None:
    # Meeting 0 returns 2 of its 6 conversations; meeting 1 returns its only 2.
    rows = mail.page(0, [1, 4], MATCHED) + mail.page(1, [4, 9], [4, 9])
    payload = context_payload(mail.read(rows, meetings=2))
    first, second = (m["communications"]["status_summary"] for m in payload["meetings"])
    # conv-1 replied; conv-3 no action (stage B); conv-4 (two messages, one
    # conversation), conv-6 waiting; conv-7 no action (override); conv-9 waiting on others.
    assert first == {
        "conversations_total": 6,
        "by_status": {
            "replied": 1,
            "forwarded_for_action": 0,
            "forwarded_for_reference": 0,
            "forwarded": 0,
            "waiting_on_me": 2,
            "waiting_on_others": 1,
            "no_action_needed": 2,
            "unknown": 0,
        },
        "without_status": 0,
        "stale": 0,
        "waiting_on_me_conversations_total": 2,
        "truncated_waiting_on_me": True,  # conv-6 is matched, not returned
    }
    assert first["conversations_total"] == payload["meetings"][0]["communications"]["matched_total"]
    assert second["conversations_total"] == 2
    assert second["waiting_on_me_conversations_total"] == 1
    assert second["truncated_waiting_on_me"] is False  # conv-4 is returned


def test_a_cut_without_a_waiting_conversation_is_not_truncated_waiting(mail: Mail) -> None:
    rows = mail.page(0, [4, 6], MATCHED)
    summary = context_payload(mail.read(rows))["meetings"][0]["communications"]["status_summary"]
    assert summary["waiting_on_me_conversations_total"] == 2
    assert summary["truncated_waiting_on_me"] is False


def test_a_meeting_that_matched_nothing_has_an_empty_summary(mail: Mail) -> None:
    payload = context_payload(mail.read([]))
    summary = payload["meetings"][0]["communications"]["status_summary"]
    assert summary["conversations_total"] == 0
    assert set(summary["by_status"].values()) == {0}
    assert summary["truncated_waiting_on_me"] is False


def test_a_matched_message_without_a_status_row_is_counted_without_status(mail: Mail) -> None:
    del mail.world.statuses[(P, mail.id(6))]
    summary = context_payload(mail.read(mail.page(0, [1], MATCHED)))["meetings"][0][
        "communications"
    ]["status_summary"]
    assert (summary["conversations_total"], summary["without_status"]) == (6, 1)
    assert sum(summary["by_status"].values()) == 5


# ---- answer-level state and versions --------------------------------------------------------


def test_the_answer_states_status_state_and_the_rule(mail: Mail) -> None:
    payload = context_payload(mail.read(mail.page(0, RETURNED, MATCHED)))
    assert (payload["status_state"], payload["status_stale"]) == ("ready", 0)
    assert payload["versions"]["status_rule"] == "mail_status_v1"


def test_a_stale_row_reads_partial_stale_and_is_counted(mail: Mail) -> None:
    key = (P, mail.id(6))
    mail.world.statuses[key] = replace(mail.world.statuses[key], rule_version="mail_status_v0")
    payload = context_payload(mail.read(mail.page(0, RETURNED, MATCHED)))
    assert (payload["status_state"], payload["status_stale"]) == ("partial_stale", 1)
    assert _messages(payload) == mail.search(RETURNED)


def test_before_a_full_pass_every_status_and_summary_is_null() -> None:
    scene = Mail.__new__(Mail)
    scene.scene = Scene()
    scene.scene.ingest(
        "a-comms.json",
        pub(17, [rec(9, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-9"), rec(1)]),
    )
    answer = scene.read(scene.page(0, [1], [1, 9]))
    payload = context_payload(answer)
    assert payload["status_state"] == "not_computed"
    scene.world.search_rows = [_search_row(scene.world, 1)]
    searched = search_payload(
        CommunicationsReads(
            unit_of_work=unit_of_work_factory(scene.world), clock=lambda: NOW
        ).search(P, SearchRequest(), grants=GRANTS)
    )
    assert (payload["status_state"], payload["status_stale"]) == (
        searched["status_state"],
        searched["status_stale"],
    )
    section = payload["meetings"][0]["communications"]
    assert section["status_summary"] is None
    assert [m["status"] for m in section["messages"]] == [None]
    assert section["matched_total"] == 2  # the context itself is answered as before
    assert status_view_payload(None) is None


# ---- ranking and selection are the statement's -----------------------------------------------


def test_the_returned_messages_and_their_order_are_the_candidate_rows(mail: Mail) -> None:
    order = [9, 7, 4, 3, 1]
    answer = mail.read(mail.page(0, order, MATCHED))
    assert [m.message_id for m in answer.meetings[0].communications.messages] == [
        mail.id(n) for n in order
    ]
    # Without any status the same rows answer the same ids in the same order.
    mail.world.statuses.clear()
    bare = mail.read(mail.page(0, order, MATCHED))
    assert [m.message_id for m in bare.meetings[0].communications.messages] == [
        m.message_id for m in answer.meetings[0].communications.messages
    ]
