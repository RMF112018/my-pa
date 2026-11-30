"""WP-MS2: the status projection over the ingest, restatus, verify, the sweep and the reads (FAST).

The fakes model the status reads, the upserts and the stage-B filter
(`tests/unit/communications_ingest_fakes.py`; the database parity is
`tests/database/test_communications_status.py`). Proved here: the ingest
recomputes the touched conversations and the Q11 cross-links in the snapshot's
transaction; an `out_of_window` supplementary record moves a status while
coverage and the record totals do not; a self-set change makes the other rows
stale until `restatus` (or the sweep) recomputes them and records the full
pass; `--verify` finds no mismatch, and finds a planted one; a dry run writes
nothing; any ingest order gives the same projection; the reads answer status,
outlook, `status_state` and the versions, and filter before collapse. Every
address is synthetic (example.com / example.org).
"""

from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Final

import pytest

from my_pa.application.communications_search import (
    CommunicationsReads,
    ReadRequest,
    SearchRequest,
    read_payload,
    search_payload,
)
from my_pa.application.communications_status import (
    RESTATUS_COUNT_KEYS,
    CommunicationsRestatus,
    current_self,
)
from my_pa.application.errors import ConflictError, InvalidRequestError, SafeDetail
from my_pa.contracts.ports import CommunicationMessageStatusRecord, CommunicationSearchRow
from my_pa.domain.communications.mail_status import RULE_VERSION
from tests.fixtures.communications_evidence import synthetic as s
from tests.unit.communications_ingest_fakes import (
    FakeCommunications,
    IngestWorld,
    unit_of_work_factory,
)
from tests.unit.test_communications_ingest import P, Scene, day_window

OWNER: Final = "owner@example.com"
ALICE: Final = "alice@example.org"
BOT: Final = "noreply@example.org"
NOW: Final = datetime(2026, 11, 30, 12, tzinfo=UTC)
GRANTS: Final = (("communications.search", "communications_read"),)


def rec(
    n: int,
    *,
    folder: str = "inbox",
    sender: str = ALICE,
    to: tuple[str, ...] = (OWNER,),
    cc: tuple[str, ...] = (),
    subject: str = "Budget",
    conv: str = "conv-1",
    when: str = "2026-11-17T12:00:00Z",
    content: str = "<p>Synthetic body.</p>",
    **signals: object,
) -> dict[str, Any]:
    record = s.message(n, folder=folder, selected=when, sender=sender, subject=subject)
    record["conversation_id"] = conv
    record["to"] = s.field([s.person(a) for a in to])
    record["cc"] = s.field([s.person(a) for a in cc])
    record = s.richen(record)
    record["body"] = s.body(content)
    record["unique_body"].update(
        content=content, sha256=record["body"]["sha256"], utf8_bytes=record["body"]["utf8_bytes"]
    )
    if signals:
        defaults: dict[str, object] = {"verb": None, "verb_name": None, "verb_time": None}
        record = s.with_signals(record, **{**defaults, **signals})
    return record


def imid(n: int) -> str:
    return f"<synthetic-{n:04d}@example.invalid>"


def pub(day: int, records: list[dict[str, Any]]) -> bytes:
    return s.encode(s.publication(records, day_window(day), rich=True, version="2.1.0"))


def status_of(scene: Scene, n: int) -> str:
    message = next(m for m in scene.world.messages.values() if m.identity_value == imid(n))
    return scene.world.statuses[(P, message.message_id)].status


def row_of(scene: Scene, n: int) -> CommunicationMessageStatusRecord:
    message = next(m for m in scene.world.messages.values() if m.identity_value == imid(n))
    return scene.world.statuses[(P, message.message_id)]


def restatus(scene: Scene) -> CommunicationsRestatus:
    return CommunicationsRestatus(unit_of_work=unit_of_work_factory(scene.world), clock=lambda: NOW)


# --- the ingest recomputes in the snapshot's transaction ----------------------------------


def test_the_ingest_writes_the_touched_conversations_status() -> None:
    scene = Scene()
    scene.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(1),
                rec(
                    2,
                    folder="sent",
                    sender=OWNER,
                    to=(ALICE,),
                    subject="RE: Budget",
                    when="2026-11-17T13:00:00Z",
                ),
            ],
        ),
    )
    assert status_of(scene, 1) == "replied"
    assert row_of(scene, 1).basis == "inferred"
    assert status_of(scene, 2) == "waiting_on_others"
    (conversation,) = scene.world.conversation_statuses.values()
    assert conversation.status == "waiting_on_others"
    state = scene.world.status_state[(P,)]
    assert (state.rule_version, state.self_state, state.full_pass_rule_version) == (
        RULE_VERSION,
        "derived",
        None,
    )
    assert state.self_fingerprint == current_self(FakeCommunications(scene.world), P).fingerprint


def test_a_cross_conversation_reply_recomputes_the_named_conversation_q11() -> None:
    scene = Scene()
    scene.ingest("a-comms.json", pub(17, [rec(1)]))
    # The self set is unknown before any sent message: every status is unknown.
    assert status_of(scene, 1) == "unknown"
    scene.ingest(
        "b-comms.json",
        pub(
            18,
            [
                rec(
                    2,
                    folder="sent",
                    sender=OWNER,
                    to=(ALICE,),
                    conv="conv-2",
                    subject="Budget",
                    when="2026-11-18T09:00:00Z",
                    in_reply_to=imid(1),
                )
            ],
        ),
    )
    assert status_of(scene, 1) == "replied"
    assert row_of(scene, 1).basis == "threaded"
    assert row_of(scene, 1).reasons[0] == "threaded_in_reply_to"


def test_an_out_of_window_supplementary_record_moves_status_not_coverage() -> None:
    scene = Scene()
    scene.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(9, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-9", subject="Hi"),
                rec(1, flag_status="flagged"),
            ],
        ),
    )
    assert status_of(scene, 1) == "waiting_on_me"
    coverage_before = sorted(scene.world.coverage.items())
    observations_before = len(scene.world.observations)
    late = rec(1, flag_status="complete", modified="2026-11-18T08:00:00Z", supplementary=True)
    late["in_window"] = False
    report = scene.ingest("b-comms.json", pub(18, [late]))
    assert report.counts["snapshots_ingested"] == 1
    assert status_of(scene, 1) == "no_action_needed"
    assert row_of(scene, 1).reasons[0] == "flag_complete"
    # The earlier window is untouched and the new file adds its declared window only.
    assert all(scene.world.coverage[key] == window for key, window in coverage_before)
    assert len(scene.world.coverage) == len(coverage_before) + 1
    assert len(scene.world.observations) == observations_before + 1
    classifications = {o.classification for o in scene.world.observations.values()}
    assert "out_of_window" in classifications


# --- self change, restatus, verify, the sweep ------------------------------------------


def _two_conversations(scene: Scene) -> None:
    scene.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(9, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-9", subject="Hi"),
                rec(1),
            ],
        ),
    )
    # A second owner address joins the self set: the fingerprint moves.
    scene.ingest(
        "b-comms.json",
        pub(
            18,
            [
                rec(
                    5,
                    folder="sent",
                    sender="owner2@example.com",
                    to=(ALICE,),
                    conv="conv-5",
                    subject="Other",
                    when="2026-11-18T09:00:00Z",
                )
            ],
        ),
    )


def test_a_self_change_leaves_other_rows_stale_until_restatus() -> None:
    scene = Scene()
    _two_conversations(scene)
    state = scene.world.status_state[(P,)]
    stale = [
        r for r in scene.world.statuses.values() if r.self_fingerprint != state.self_fingerprint
    ]
    assert stale  # conv-1 and conv-9 were computed under the earlier self set
    service = restatus(scene)
    dry = service.restatus(P, dry_run=True)
    assert dry.counts["keys_checked"] == 2 and dry.counts["messages_written"] == 0
    writes = len(scene.world.writes)
    service.restatus(P, dry_run=True)
    assert len(scene.world.writes) == writes  # a dry run writes nothing
    done = service.restatus(P)
    assert set(done.counts) == set(RESTATUS_COUNT_KEYS)
    assert done.counts["keys_recomputed"] == 2 and done.counts["full_pass_recorded"] == 1
    assert scene.world.status_state[(P,)].full_pass_rule_version == RULE_VERSION
    assert all(r.self_fingerprint == state.self_fingerprint for r in scene.world.statuses.values())
    again = service.restatus(P)
    assert again.counts["keys_checked"] == 0 and again.counts["messages_written"] == 0
    assert service.restatus(P, verify=True).counts["verify_mismatches"] == 0


def test_verify_finds_a_planted_mismatch_and_writes_nothing() -> None:
    scene = Scene()
    _two_conversations(scene)
    service = restatus(scene)
    service.restatus(P)
    key = next(iter(scene.world.statuses))
    scene.world.statuses[key] = replace(scene.world.statuses[key], status="unknown")
    writes = len(scene.world.writes)
    report = service.restatus(P, verify=True)
    assert report.counts["verify_mismatches"] == 1
    assert len(scene.world.writes) == writes


def test_the_sweep_is_bounded_and_resumes() -> None:
    scene = Scene()
    _two_conversations(scene)
    service = restatus(scene)
    first = service.sweep(P, limit=1)
    assert (first.counts["keys_checked"], first.counts["keys_deferred"]) == (1, 1)
    assert first.counts["full_pass_recorded"] == 0
    second = service.sweep(P, limit=1)
    assert second.counts["keys_checked"] == 1 and second.counts["full_pass_recorded"] == 1


def test_a_failed_batch_rolls_back_alone() -> None:
    scene = Scene()
    _two_conversations(scene)
    scene.world.fail_on.add("upsert_message_statuses")
    report = restatus(scene).restatus(P)
    assert report.counts["batches_failed"] == 1
    assert scene.world.status_state[(P,)].full_pass_rule_version is None


# --- determinism: any arrival order, the same projection -------------------------------


def _files() -> list[tuple[str, bytes]]:
    return [
        ("a-comms.json", pub(17, [rec(1), rec(3, sender=BOT, conv="conv-3")])),
        (
            "b-comms.json",
            pub(
                18,
                [
                    rec(
                        2,
                        folder="sent",
                        sender=OWNER,
                        to=(ALICE,),
                        subject="FW: Budget",
                        when="2026-11-18T09:00:00Z",
                        content="<p>FYI, below.</p>",
                        in_reply_to=imid(1),
                    )
                ],
            ),
        ),
        (
            "c-comms.json",
            pub(
                19,
                [
                    rec(
                        4,
                        subject="RE: Budget",
                        when="2026-11-19T10:00:00Z",
                        cc=(OWNER,),
                        to=("carol@example.org",),
                    ),
                    rec(1, flag_status="complete", modified="2026-11-19T11:00:00Z"),
                ],
            ),
        ),
    ]


def _projection(scene: Scene) -> dict[str, tuple[object, ...]]:
    by_id = {m.message_id: m.identity_value for m in scene.world.messages.values()}
    return {
        by_id[r.message_id]: (
            r.status,
            r.basis,
            r.reasons,
            tuple(by_id[e] for e in r.evidence_message_ids),
            r.automation_sensitive,
            r.outlook_flag_status,
        )
        for r in scene.world.statuses.values()
    }


def test_any_ingest_order_gives_an_identical_projection() -> None:
    files = _files()
    results = []
    for order in itertools.permutations(files):
        scene = Scene()
        for name, data in order:
            assert scene.ingest(name, data).counts["snapshots_ingested"] == 1
        restatus(scene).restatus(P)
        results.append(_projection(scene))
    assert all(result == results[0] for result in results)
    assert results[0][imid(1)][0] == "no_action_needed"  # the newest flag wins
    assert results[0][imid(4)][0] == "no_action_needed"  # CC only


# --- the reads ----------------------------------------------------------------------------


def _reads(world: IngestWorld, automated: tuple[str, ...] = ()) -> CommunicationsReads:
    return CommunicationsReads(
        unit_of_work=unit_of_work_factory(world), clock=lambda: NOW, automated_senders=automated
    )


def _search_row(world: IngestWorld, n: int) -> CommunicationSearchRow:
    m = next(m for m in world.messages.values() if m.identity_value == imid(n))
    return CommunicationSearchRow(
        message_id=m.message_id,
        conversation_id=m.conversation_id,
        message_time=m.message_time,
        subject=m.subject,
        sender_address=m.sender_address,
        has_attachments=False,
        body_state="present",
        search_text_version="comms_search_text_v2",
        search_text_flags=(),
        identity_conflict=False,
        participants_reconciled=False,
        participants_disagreed=False,
        source_unavailable=False,
        tier=3,
        rank=0,
        overlap=0,
        matched_identifier_kinds=(),
        conversation_hits=1,
        snippet=None,
    )


@pytest.fixture
def scene() -> Scene:
    built = Scene()
    built.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(9, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-9", subject="Hi"),
                rec(1, verb=102, verb_name="reply", verb_time="2026-11-17T12:30:00Z"),
                rec(3, sender=BOT, conv="conv-3"),
            ],
        ),
    )
    restatus(built).restatus(P)
    built.world.search_rows = [_search_row(built.world, n) for n in (1, 3, 9)]
    return built


def test_the_search_answers_status_state_and_versions(scene: Scene) -> None:
    payload = search_payload(_reads(scene.world, (BOT,)).search(P, SearchRequest(), grants=GRANTS))
    assert payload["status_state"] == "ready" and payload["status_stale"] == 0
    versions = payload["versions"]
    assert versions["status_rule"] == "mail_status_v1"  # type: ignore[index]
    assert versions["forward_keywords"] == "mail_forward_keywords_v1"  # type: ignore[index]
    assert versions["automated_senders_count"] == 1  # type: ignore[index]
    results = {r["message_id"]: r for r in payload["results"]}  # type: ignore[attr-defined]
    bot = results[_search_row(scene.world, 3).message_id]["status"]
    assert bot["message"]["status"] == "no_action_needed"  # stage B at read time
    assert bot["message"]["reasons"][-1] == "automated_sender"
    assert bot["conversation"]["status"] == "no_action_needed"
    assert bot["message"]["override"] is None and bot["message"]["stale"] is False
    replied = results[_search_row(scene.world, 1).message_id]["status"]
    assert replied["message"]["status"] == "replied"
    assert replied["message"]["basis"] == "outlook"
    # Stored, the bot's message is still waiting: stage B is never written.
    assert row_of(scene, 3).status == "waiting_on_me"


def test_the_status_filter_applies_stage_b(scene: Scene) -> None:
    reads = _reads(scene.world, (BOT,))
    waiting = reads.search(P, SearchRequest(status=("waiting_on_me",)), grants=GRANTS)
    assert waiting.results == ()
    unlisted = _reads(scene.world).search(
        P, SearchRequest(status=("waiting_on_me",)), grants=GRANTS
    )
    assert [r.message_id for r in unlisted.results] == [_search_row(scene.world, 3).message_id]
    call = scene.world.search_calls[-1]
    assert call.statuses == ("waiting_on_me",) and call.automated_senders == ()


def test_the_status_filter_is_bounded_and_closed(scene: Scene) -> None:
    reads = _reads(scene.world)
    for bad in (("snoozed",), ("replied", "replied"), tuple(["replied"] * 9), "replied"):
        with pytest.raises(InvalidRequestError) as refused:
            reads.search(P, SearchRequest(status=bad), grants=GRANTS)  # type: ignore[arg-type]
        assert refused.value.safe_details == (SafeDetail.STATUS,)


def test_the_cursor_binds_the_status_filter(scene: Scene) -> None:
    reads = _reads(scene.world)
    first = reads.search(P, SearchRequest(limit=1), grants=GRANTS)
    assert first.next_cursor is not None
    with pytest.raises(ConflictError):
        reads.search(
            P, SearchRequest(limit=1, status=("replied",), cursor=first.next_cursor), grants=GRANTS
        )


def test_the_read_answers_status_and_outlook(scene: Scene) -> None:
    message_id = _search_row(scene.world, 1).message_id
    payload = read_payload(_reads(scene.world).read(P, ReadRequest(message_ids=(message_id,))))
    (message,) = payload["messages"]  # type: ignore[misc]
    assert message["status"]["message"]["status"] == "replied"
    assert message["outlook"]["last_action"] == {
        "verb": "reply",
        "at": "2026-11-17T12:30:00.000Z",
    }
    assert message["outlook"]["flag"]["status"] == "not_flagged"
    assert payload["status_state"] == "ready"
    assert payload["status_versions"] == {
        "status_rule": "mail_status_v1",
        "forward_keywords": "mail_forward_keywords_v1",
        "automated_senders_count": 0,
    }


def test_before_a_full_pass_statuses_are_null_and_a_filter_matches_nothing() -> None:
    scene = Scene()
    scene.ingest(
        "a-comms.json",
        pub(17, [rec(9, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-9"), rec(1)]),
    )
    scene.world.search_rows = [_search_row(scene.world, 1)]
    reads = _reads(scene.world)
    answer = reads.search(P, SearchRequest(), grants=GRANTS)
    assert answer.status_state.state == "not_computed"
    assert answer.results[0].status is None
    filtered = reads.search(P, SearchRequest(status=("waiting_on_me",)), grants=GRANTS)
    assert filtered.results == () and scene.world.search_calls[-1].statuses == ()


def test_a_stale_row_reads_partial_stale(scene: Scene) -> None:
    key = next(iter(scene.world.statuses))
    scene.world.statuses[key] = replace(scene.world.statuses[key], self_fingerprint="0" * 64)
    answer = _reads(scene.world).search(P, SearchRequest(), grants=GRANTS)
    assert (answer.status_state.state, answer.status_state.stale) == ("partial_stale", 1)
    stale = [r for r in answer.results if r.status and r.status.message and r.status.message.stale]
    assert len(stale) == 1


# --- the worker's post-poll sweep ---------------------------------------------------------


def test_the_comms_poll_step_sweeps_after_the_apply(capsys: pytest.CaptureFixture[str]) -> None:
    from apps import worker as worker_app

    from my_pa.application.meeting_sync_apply import MeetingSyncApplier

    scene = Scene()
    _two_conversations(scene)
    unit = unit_of_work_factory(scene.world)
    step = worker_app._comms_ingest_step(
        scene.lifecycle, MeetingSyncApplier(unit_of_work=unit), P, 900, None, restatus(scene)
    )
    assert step.run_once() is True
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["event"] for line in lines] == [
        "comms_ingest.run",
        "meeting_sync.apply",
        "comms_status.sweep",
    ]
    sweep = lines[-1]
    assert sweep["rule_version"] == "mail_status_v1"
    assert sweep["counts"]["keys_recomputed"] == 2 and sweep["counts"]["full_pass_recorded"] == 1
    assert scene.world.status_state[(P,)].full_pass_rule_version == RULE_VERSION


# --- WP-MS2 C1: the collector's new-only declaration reaches the rule (F4) ---------------


def test_a_sent_forward_declared_new_only_reads_its_keyword_note() -> None:
    """The text pointer's `unique_body_new_only IS TRUE` alone makes the note readable."""
    scene = Scene()
    forward = rec(
        2,
        folder="sent",
        sender=OWNER,
        to=("carol@example.org",),
        subject="FW: Budget",
        when="2026-11-17T13:00:30Z",
        content="<p>Please handle this today.</p>",
        in_reply_to=imid(1),
    )
    # Body-mirror form: no separate new-only content, only the declaration.
    forward["unique_body"].update(
        content="",
        sha256=hashlib.sha256(b"").hexdigest(),
        utf8_bytes=0,
        derivation="html_to_text_new_only_v1",
    )
    inbound = rec(1, verb=104, verb_name="forward", verb_time="2026-11-17T13:00:00Z")
    assert (
        scene.ingest("a-comms.json", pub(17, [inbound, forward])).counts["snapshots_ingested"] == 1
    )
    sent = next(m for m in scene.world.messages.values() if m.identity_value == imid(2))
    # Neither the basis nor a cut chain would make the note readable on its own.
    assert sent.projection.search_text_basis == "body_content"
    assert "quoted_chain_removed" not in sent.projection.search_text_flags
    signal = next(g for g in scene.world.signals.values() if g.unique_body_new_only is not None)
    assert signal.unique_body_new_only is True
    assert (status_of(scene, 1), row_of(scene, 1).reasons) == (
        "forwarded_for_action",
        ("verb_forward", "keyword_for_action"),
    )
    assert status_of(scene, 2) == "forwarded_for_action"


# --- WP-MS2 C1: the read-time coverage reasons on a search (F3, Q13) ---------------------


def test_the_search_answers_outside_coverage_and_coverage_incomplete_since() -> None:
    """Windows 17 and 19 (a gap on the 18th), compared at the stored whole-second precision."""
    scene = Scene()
    before = rec(1, conv="conv-1", when="2026-11-17T04:59:59.500000Z")  # just before the window
    first = rec(2, conv="conv-2", when="2026-11-17T05:00:00.500000Z")  # in its first second
    asked = rec(3, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-3", subject="Q1")
    scene.ingest("a-comms.json", pub(17, [before, first, asked]))
    last = rec(  # in the last covered second
        4,
        folder="sent",
        sender=OWNER,
        to=(ALICE,),
        conv="conv-4",
        subject="Q2",
        when="2026-11-20T04:59:59.500000Z",
    )
    later = rec(
        5,
        folder="sent",
        sender=OWNER,
        to=(ALICE,),
        conv="conv-5",
        subject="Q3",
        when="2026-11-19T12:00:00Z",
    )
    scene.ingest("b-comms.json", pub(19, [last, later]))
    restatus(scene).restatus(P)
    scene.world.search_rows = [_search_row(scene.world, n) for n in (1, 2, 3, 4, 5)]
    answer = _reads(scene.world).search(P, SearchRequest(), grants=GRANTS)
    reasons = {}
    for result in answer.results:
        assert result.status is not None
        assert result.status.message is not None and result.status.conversation is not None
        number = next(
            int(m.identity_value[11:15])
            for m in scene.world.messages.values()
            if m.message_id == result.message_id
        )
        reasons[number] = (result.status.message.reasons, result.status.conversation.reasons)
    outside, incomplete = "outside_coverage", "coverage_incomplete_since"
    for part in reasons[1]:
        assert outside in part
    for n in (2, 3, 4, 5):
        assert all(outside not in part for part in reasons[n]), n
    assert status_of(scene, 3) == "waiting_on_others"
    for part in reasons[3]:  # the 18th is not covered since
        assert incomplete in part
    for n in (4, 5):
        assert status_of(scene, n) == "waiting_on_others"
        assert all(incomplete not in part for part in reasons[n]), n
    # A waiting-on-me message never carries the waiting-on-others reason.
    assert all(incomplete not in part for part in reasons[1])


def test_the_status_write_chunk_stays_well_below_the_bind_limit() -> None:
    """WP-MS2 C1 F1: the widest status row times the chunk is far from 65,535 parameters."""
    from my_pa.infrastructure.persistence.communications import (
        POSTGRESQL_MAX_BIND_PARAMETERS,
        STATUS_WRITE_CHUNK,
    )
    from my_pa.infrastructure.persistence.tables import (
        communication_status_conversations,
        communication_status_messages,
    )

    widest = max(len(communication_status_messages.c), len(communication_status_conversations.c))
    assert widest * STATUS_WRITE_CHUNK <= POSTGRESQL_MAX_BIND_PARAMETERS // 2
