"""WP-MCS: mail status in `meetings.context.read` on PostgreSQL.

The `database` tier, on a disposable current-head clone, through
`MeetingContextReads` over the real unit of work; the statuses are computed by
the real `restatus` and the overrides written by the real `apply_override`.
Proved here (the WP-MCS brief's design items 1, 2 and 4):

* every returned message's `status` is exactly what `communications.search`
  answers for it, and agrees with `communications.read` on every level,
  overrides (of a message and of a conversation) included; the override's
  reason text is never in the context;
* each Meeting's `status_summary` is over its whole matched set: the same at a
  limit of 2 as at 50, counting conversations (a two-message conversation
  once, a lone message as its own), and `truncated_waiting_on_me` says the cut;
* before any status pass the statuses and summaries are null, and before the
  first full pass no final status is evaluated (WP-MCS C1, F-2);
* over a coverage gap, the search's read-time coverage reasons are in the
  context's parts exactly as the search answers them (WP-MCS C1, F-4);
* ranking and selection are unchanged: the candidate statement answers row for
  row, in order, what the statement as it stood before WP-MCS answers
  (`_before_statement`, its outer select kept verbatim from `4917905d0`), here
  and on the WP5 statement-count world. The WP4 latency seed's check is in
  `test_meeting_context_latency.py`.

Every identifier, address and text is synthetic.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, Select, Text, and_, case, func, literal, select, text

from my_pa.application.communications_search import (
    ReadRequest,
    SearchRequest,
    read_payload,
    search_payload,
)
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.communications_status_overrides import OverrideRequest, apply_override
from my_pa.application.meeting_context import (
    MeetingContextAnswer,
    MeetingContextReads,
    MeetingContextRequest,
    context_payload,
)
from my_pa.contracts.ports import (
    CommunicationStatusSummary,
    MeetingContextCandidateInput,
    MeetingContextCandidateQuery,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.identifiers import IDENTIFIER_VERSION
from my_pa.domain.communications.mail_status import RULE_VERSION, OverrideAction
from my_pa.infrastructure.persistence.communications import (
    _NO_TEXT_BODY_STATES,
    SNIPPET_CHARACTERS,
    SqlCommunicationsRepository,
    _context_order,
    _context_parts,
    _messages_alias,
    _mine,
    _to_candidate,
)
from tests.database.communications_search_world import NOW, at, reads, unit_of_work
from tests.database.test_meeting_context_communications import (
    SELF,
    Scene,
    _count_world,
    scene_for,
)

pytestmark = pytest.mark.database

A: Final = "alpha.status@example.test"
BOT: Final = "robot.status@example.test"
REASON: Final = "Agreed on the site walk."
COVERAGE_REASONS: Final = frozenset({"outside_coverage", "coverage_incomplete_since"})
GRANTS: Final = (("communications.search", "communications_read"),)


@pytest.fixture
def scene(disposable_database: str) -> Iterator[Scene]:
    yield from scene_for(disposable_database)


def _mail(scene: Scene) -> dict[str, str]:
    """Six conversations of two messages each, three lone messages; all match "Slab pour".

    c-0, c-1: A writes, the owner replies (no longer waiting on the owner);
    c-2..c-4: A writes twice (waiting on me); c-5: an automated sender (stage B);
    lone.bot: a lone message from the automated sender (stage B on its own key).
    """
    w, ids = scene.mail, {}
    n = 100
    for c in range(6):
        sender = BOT if c == 5 else A
        for k in range(2):
            n += 1
            ids[f"c{c}.{k}"] = w.message(
                n,
                subject="Slab pour",
                text=f"Slab pour note {n}",
                when=at(15 + k, 8 + c),
                conversation=f"c-{c}",
                participants=(("from", sender), ("to", SELF)),
            )
        if c < 2:
            n += 1
            ids[f"c{c}.reply"] = w.message(
                n,
                subject="RE: Slab pour",
                text="Thanks, on it.",
                when=at(18, 8 + c),
                conversation=f"c-{c}",
                participants=(("from", SELF), ("to", A)),
                lanes=(("sent", "verified"),),
            )
    ids["lone.to"] = w.message(
        150,
        subject="Slab pour",
        text="lone",
        when=at(19, 9),
        participants=(("from", A), ("to", SELF)),
    )
    ids["lone.cc"] = w.message(
        151,
        subject="Slab pour",
        text="lone cc",
        when=at(19, 10),
        participants=(("from", A), ("cc", SELF)),
    )
    ids["lone.bot"] = w.message(
        152,
        subject="Slab pour",
        text="lone bot",
        when=at(19, 11),
        participants=(("from", BOT), ("to", SELF)),
    )
    return ids


def _restatus(scene: Scene) -> None:
    CommunicationsRestatus(unit_of_work=unit_of_work(scene.engine), clock=lambda: NOW).restatus(
        scene.principal_id
    )


def _override(
    scene: Scene, *, message_id: str | None = None, conversation: str | None = None
) -> None:
    with unit_of_work(scene.engine)() as unit:
        apply_override(
            unit,
            scene.principal_id,
            OverrideRequest(
                action=OverrideAction.SET,
                message_id=message_id,
                conversation_id=conversation,
                status="no_action_needed" if conversation is None else "waiting_on_others",
                reason=REASON,
                idempotency_key=f"mcs-{message_id or conversation}",
            ),
            now=NOW,
            correlation_id="corr_mcsdatabase000001",
            issue_id=lambda kind: (
                f"csov_mcs{(message_id or conversation or '')[-6:].replace('-', 'x')}00"
                if kind is IdKind.COMMUNICATION_STATUS_OVERRIDE_EVENT
                else ""
            ),
        )


def _read(scene: Scene, meeting: str, **fields: object) -> MeetingContextAnswer:
    service = MeetingContextReads(
        unit_of_work=unit_of_work(scene.engine), clock=lambda: NOW, automated_senders=(BOT,)
    )
    return service.read(
        scene.principal_id,
        MeetingContextRequest(meeting_ids=[meeting], **fields),  # type: ignore[arg-type]
    )


def _world(scene: Scene) -> tuple[dict[str, str], str]:
    ids = _mail(scene)
    meeting = scene.meeting("status", title="Slab pour", emails=(A,), start_at=NOW)
    _restatus(scene)
    _override(scene, message_id=ids["c2.1"])
    _override(scene, conversation="c-3")
    return ids, meeting


# ---- parity -----------------------------------------------------------------------------


def test_every_returned_status_is_the_searchs_and_agrees_with_the_read(scene: Scene) -> None:
    ids, meeting = _world(scene)
    payload = context_payload(_read(scene, meeting, per_meeting_limit=50))
    assert payload["status_state"] == "ready"
    messages = payload["meetings"][0]["communications"]["messages"]
    context = {m["message_id"]: m["status"] for m in messages}
    assert len(context) == 9 and all(status is not None for status in context.values())
    searched = search_payload(
        reads(scene.engine, automated_senders=(BOT,)).search(
            scene.principal_id, SearchRequest(collapse="none", limit=50), grants=GRANTS
        )
    )
    by_search = {r["message_id"]: r["status"] for r in searched["results"]}
    read = read_payload(
        reads(scene.engine, automated_senders=(BOT,)).read(
            scene.principal_id, ReadRequest(message_ids=tuple(context), include_text=False)
        )
    )
    by_read = {m["message_id"]: m["status"] for m in read["messages"]}
    overrides = 0
    for message_id, status in context.items():
        assert status == by_search[message_id], message_id
        for level in ("conversation", "message"):
            mine, theirs = status[level], by_read[message_id][level]
            assert {k: v for k, v in mine.items() if k not in {"reasons", "override"}} == {
                k: v for k, v in theirs.items() if k not in {"reasons", "override"}
            }, (message_id, level)
            assert [r for r in mine["reasons"] if r not in COVERAGE_REASONS] == theirs["reasons"]
            if theirs["override"] is not None:
                overrides += 1
                assert theirs["override"]["reason"] == REASON
                assert mine["override"] == {
                    k: v for k, v in theirs["override"].items() if k != "reason"
                }
            else:
                assert mine["override"] is None
    assert overrides >= 2  # a message override and a conversation override are returned
    assert REASON not in repr(payload)
    # Stage B: the automated sender's conversation is no action, its stored rows waiting.
    bot = [s for s in context.values() if "automated_sender" in s["message"]["reasons"]]
    assert bot and all(s["conversation"]["status"] == "no_action_needed" for s in bot)
    assert context[ids["lone.bot"]] in bot  # the lone automated message, on its own key


# ---- the summary over the whole matched set ------------------------------------------------


def test_the_summary_is_over_the_matched_set_whatever_the_limit(scene: Scene) -> None:
    ids, _meeting = _world(scene)
    meeting = scene.meeting("status-2", title="Slab pour", emails=(A,), start_at=NOW)
    full = context_payload(_read(scene, meeting, per_meeting_limit=50))["meetings"][0]
    cut = context_payload(_read(scene, meeting, per_meeting_limit=2))["meetings"][0]
    section, cut_section = full["communications"], cut["communications"]
    # 6 conversations and 3 lone messages: 9 conversations of 17 matched messages.
    assert section["matched_total"] == cut_section["matched_total"] == 9
    assert len(cut_section["messages"]) == 2
    # At 50 every conversation is returned: count them from their returned parts.
    counted = Counter(m["status"]["conversation"]["status"] for m in section["messages"])
    summary = section["status_summary"]
    assert summary["conversations_total"] == 9
    assert {k: v for k, v in summary["by_status"].items() if v} == dict(counted)
    assert summary["waiting_on_me_conversations_total"] == counted["waiting_on_me"] == 3
    # Stage B on a lone key: the lone automated message (stored waiting on me) is
    # counted no action, with c-5, by its own sender (WP-MCS C2, F-B).
    lone_bot = next(m for m in section["messages"] if m["message_id"] == ids["lone.bot"])
    assert lone_bot["status"]["conversation"]["status"] == "no_action_needed"
    assert "automated_sender" in lone_bot["status"]["message"]["reasons"]
    assert summary["by_status"]["no_action_needed"] == counted["no_action_needed"] == 3
    assert summary["truncated_waiting_on_me"] is False
    cut_summary = cut_section["status_summary"]
    assert {k: v for k, v in cut_summary.items() if k != "truncated_waiting_on_me"} == {
        k: v for k, v in summary.items() if k != "truncated_waiting_on_me"
    }
    returned_waiting = [
        m
        for m in cut_section["messages"]
        if m["status"]["conversation"]["status"] == "waiting_on_me"
    ]
    assert len(returned_waiting) < 3 and cut_summary["truncated_waiting_on_me"] is True
    # A stale conversation row and a stale lone row: counted as the parts say.
    with scene.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_conversations "
                "SET self_fingerprint = repeat('0', 64) "
                "WHERE principal_id = :p AND conversation_id = 'c-4'"
            ),
            {"p": scene.principal_id},
        )
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_messages "
                "SET self_fingerprint = repeat('0', 64) "
                "WHERE principal_id = :p AND conversation_id IS NULL AND message_id = :m"
            ),
            {"p": scene.principal_id, "m": ids["lone.to"]},
        )
    stale = context_payload(_read(scene, meeting, per_meeting_limit=50))["meetings"][0][
        "communications"
    ]
    parts = [m["status"]["conversation"] for m in stale["messages"]]
    assert stale["status_summary"]["stale"] == sum(p["stale"] for p in parts) == 2


def test_before_any_status_pass_statuses_and_summaries_are_null(scene: Scene) -> None:
    _mail(scene)
    meeting = scene.meeting("status-3", title="Slab pour", emails=(A,), start_at=NOW)
    payload = context_payload(_read(scene, meeting))
    assert payload["status_state"] == "not_computed"
    section = payload["meetings"][0]["communications"]
    assert section["status_summary"] is None and section["messages"]
    assert {m["status"] is None for m in section["messages"]} == {True}


def test_no_final_status_is_evaluated_before_the_first_full_pass(scene: Scene) -> None:
    """WP-MCS C1 (F-2): a state row but no full pass: no summary, so no finals."""
    ids = _mail(scene)
    meeting = scene.meeting("status-4", title="Slab pour", emails=(A,), start_at=NOW)
    restatus = CommunicationsRestatus(unit_of_work=unit_of_work(scene.engine), clock=lambda: NOW)
    restatus.restatus(scene.principal_id, limit=1)

    def recorded() -> CommunicationStatusSummary:
        with unit_of_work(scene.engine)() as unit:
            return unit.communications.status_summary(
                scene.principal_id,
                rule_version=RULE_VERSION,
                finals_of=list(ids.values()),
                automated_senders=(BOT,),
            )

    partial = recorded()
    assert partial.state is not None and partial.state.full_pass_rule_version is None
    assert partial.finals == {}
    payload = context_payload(_read(scene, meeting))
    assert payload["status_state"] == "not_computed"
    assert payload["meetings"][0]["communications"]["status_summary"] is None
    # After the full pass the same call answers every asked message.
    restatus.restatus(scene.principal_id)
    assert set(recorded().finals) == set(ids.values())


def test_the_coverage_reasons_are_the_searchs_over_a_coverage_gap(scene: Scene) -> None:
    """WP-MCS C1 (F-4): the context's parts carry the search's read-time coverage reasons.

    A message before the earliest covered day (`outside_coverage`) and a reply
    of the owner's followed by uncovered days (`coverage_incomplete_since`, on
    its message and on its conversation).
    """
    _mail(scene)
    w = scene.mail
    w.snapshot(8, covered=False)
    w.snapshot(12, covered=False)
    early = w.message(
        160,
        subject="Slab pour",
        text="Slab pour early",
        when=at(8, 9),
        participants=(("from", A), ("to", SELF)),
    )
    sent = w.message(
        161,
        subject="Slab pour",
        text="Slab pour sent",
        when=at(12, 9),
        conversation="c-gap",
        participants=(("from", SELF), ("to", A)),
        lanes=(("sent", "verified"),),
    )
    meeting = scene.meeting("status-gap", title="Slab pour", emails=(A,), start_at=NOW)
    _restatus(scene)
    payload = context_payload(_read(scene, meeting, per_meeting_limit=50))
    context = {
        m["message_id"]: m["status"] for m in payload["meetings"][0]["communications"]["messages"]
    }
    assert {early, sent} <= set(context)
    searched = search_payload(
        reads(scene.engine, automated_senders=(BOT,)).search(
            scene.principal_id, SearchRequest(collapse="none", limit=50), grants=GRANTS
        )
    )
    by_search = {r["message_id"]: r["status"] for r in searched["results"]}
    for message_id, status in context.items():
        assert status == by_search[message_id], message_id
    assert "outside_coverage" in context[early]["message"]["reasons"]
    for level in ("message", "conversation"):
        assert "coverage_incomplete_since" in context[sent][level]["reasons"], level


# ---- ranking and selection are unchanged ----------------------------------------------------


def _before_statement(principal_id: str, query: MeetingContextCandidateQuery) -> Select[Any]:
    """`_context_statement`'s outer select verbatim as of `4917905d0` (before WP-MCS)."""
    candidates = _context_parts(principal_id, query)
    page_messages = _messages_alias("page_messages")
    representatives = (
        select(candidates)
        .distinct(candidates.c.ord, candidates.c.group_key)
        .order_by(candidates.c.ord, candidates.c.group_key, *_context_order(candidates.c))
        .subquery("representatives")
    )
    numbered = select(
        representatives,
        func.row_number()
        .over(partition_by=representatives.c.ord, order_by=_context_order(representatives.c))
        .label("position"),
        func.count().over(partition_by=representatives.c.ord).label("matched_total"),
    ).subquery("numbered")
    page = select(numbered).where(numbered.c.position <= query.limit).subquery("page")
    snippet = case(
        (page_messages.c.body_state.in_(_NO_TEXT_BODY_STATES), literal(None, Text)),
        else_=func.left(page_messages.c.search_text, SNIPPET_CHARACTERS),
    )
    return (
        select(
            page,
            page_messages.c.subject,
            page_messages.c.sender_address,
            page_messages.c.has_attachments,
            page_messages.c.body_state,
            page_messages.c.search_text_version,
            page_messages.c.search_text_flags,
            page_messages.c.identity_conflict,
            page_messages.c.participants_reconciled,
            page_messages.c.participants_disagreed,
            page_messages.c.source_unavailable,
            snippet.label("snippet"),
        )
        .select_from(
            page.join(
                page_messages,
                and_(
                    _mine(page_messages, principal_id),
                    page_messages.c.message_id == page.c.message_id,
                ),
            )
        )
        .order_by(page.c.ord, page.c.position)
    )


def assert_selection_unchanged(
    engine: Engine, principal_id: str, query: MeetingContextCandidateQuery
) -> int:
    """The statement's rows equal the pre-WP-MCS statement's, field for field, in order.

    Also: the first row of each Meeting names exactly its representatives (the
    pre-WP-MCS statement's page at an unbounded limit). Answers the rows compared.
    """
    from dataclasses import replace

    with engine.connect() as connection:
        after = SqlCommunicationsRepository(connection).context_candidates(principal_id, query)
        before = tuple(
            _to_candidate(row) for row in connection.execute(_before_statement(principal_id, query))
        )
        everything = tuple(
            _to_candidate(row)
            for row in connection.execute(
                _before_statement(principal_id, replace(query, limit=1_000_000))
            )
        )
    assert [replace(row, matched_message_ids=()) for row in after] == list(before)
    seen: set[int] = set()
    for row in after:
        if row.ordinal in seen:
            assert row.matched_message_ids == ()
            continue
        seen.add(row.ordinal)
        representatives = sorted(r.message_id for r in everything if r.ordinal == row.ordinal)
        assert sorted(row.matched_message_ids) == representatives
        assert len(row.matched_message_ids) == row.matched_total
    return len(after)


def _queries(scene: Scene, *keys: tuple[str, ...]) -> list[MeetingContextCandidateQuery]:
    meetings = tuple(
        MeetingContextCandidateInput(
            ordinal=ordinal,
            window_start=NOW - timedelta(days=30),
            window_end=NOW,
            addresses=tuple((key, key) for key in addresses),
            identifiers=(("rfi", "3"),) if ordinal % 2 else (),
            title_terms=("slab", "pour"),
            project_number="SYN-4417" if ordinal == 0 else None,
            distinctive_title_terms=("slab", "pour"),
        )
        for ordinal, addresses in enumerate(keys)
    )
    return [
        MeetingContextCandidateQuery(
            meetings=meetings,
            identifier_version=IDENTIFIER_VERSION,
            limit=limit,
            automated_senders=automated,
        )
        for limit in (1, 2, 15, 50)
        for automated in ((), (BOT,))
    ]


def test_the_selection_and_order_are_unchanged(scene: Scene) -> None:
    _world(scene)
    _count_world(scene)
    compared = 0
    for query in _queries(
        scene,
        (A,),
        (A, "charlie.ctx@example.test"),
        (),
        ("alpha.ctx@example.test", "bravo.ctx@example.test"),
    ):
        compared += assert_selection_unchanged(scene.engine, scene.principal_id, query)
    assert compared > 100
