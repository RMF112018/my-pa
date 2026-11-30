"""WP-MS3: the override writes over the fakes (FAST; D0 section 6, rulings Q5, Q12, Q15).

`application.communications_status_overrides.apply_override` inside one
unit of work, over the modelled override table (its uniques and CHECKs:
`tests/unit/communications_ingest_fakes.py`; the database twin is
`tests/database/test_communications_status_overrides.py`). Proved here: every
outcome (`set`, `unchanged`, `cleared`, `not_set`, `replayed`, conflict
`idempotency_key`, conflict `override`) and which of them write an event; the
validation; unknown and foreign targets alike `not_found`; the recompute of the
target's conversation in the write; the read surface (search without the
reason, read with it); restatus `--verify` over overrides; the due set; any
ingest order with overrides gives the same projection. Every address is
synthetic (example.com / example.org).
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.application.communications_search import (
    CommunicationsReads,
    ReadRequest,
    SearchRequest,
    read_payload,
    search_payload,
)
from my_pa.application.communications_status import CommunicationsRestatus, recompute_keys
from my_pa.application.communications_status_overrides import (
    OVERRIDE_LOCK_TIMEOUT_MS,
    OverrideAnswer,
    OverrideOutcome,
    OverrideRequest,
    apply_override,
    chain_idempotency_key,
    check_override_request,
    override_request_sha256,
)
from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.contracts.ports import CommunicationStatusOverrideEventRecord
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.mail_status import OverrideAction
from tests.unit.communications_ingest_fakes import (
    FakeCommunications,
    IngestUnitOfWork,
    unit_of_work_factory,
)
from tests.unit.test_communications_ingest import P, Scene
from tests.unit.test_communications_status import ALICE, BOT, OWNER, _search_row, imid, pub, rec

NOW: Final = datetime(2026, 11, 30, 12, tzinfo=UTC)
CORR: Final = "corr_msovtest00000001"


def _ids() -> Iterator[str]:
    for n in itertools.count(1):
        yield f"csov_test{n:08d}"


class Writer:
    """`apply_override` in its own unit of work, with deterministic ids and clock."""

    def __init__(self, scene: Scene) -> None:
        self.scene = scene
        self._ids = _ids()
        self.now = NOW

    def __call__(
        self,
        *,
        action: OverrideAction = OverrideAction.SET,
        message_id: str | None = None,
        conversation_id: str | None = None,
        status: str | None = "no_action_needed",
        reason: str = "Handled by phone.",
        key: str = "k-1",
        principal: str = P,
    ) -> OverrideAnswer:
        request = OverrideRequest(
            action=action,
            message_id=message_id,
            conversation_id=conversation_id,
            status=status if action is OverrideAction.SET else None,
            reason=reason,
            idempotency_key=key,
        )
        self.now += timedelta(minutes=1)
        with IngestUnitOfWork(self.scene.world) as unit:
            return apply_override(
                unit,
                principal,
                request,
                now=self.now,
                correlation_id=CORR,
                issue_id=lambda kind: (
                    next(self._ids) if kind is IdKind.COMMUNICATION_STATUS_OVERRIDE_EVENT else ""
                ),
            )


def _id(scene: Scene, n: int) -> str:
    return next(m.message_id for m in scene.world.messages.values() if m.identity_value == imid(n))


def _thread(scene: Scene) -> None:
    """conv-1: inbound 1 (waiting on me), owner reply 2 (waiting on others); conv-2: inbound 3."""
    scene.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(1, when="2026-11-17T10:00:00Z"),
                rec(3, conv="conv-2", when="2026-11-17T11:00:00Z", sender=BOT),
                # An owner message elsewhere, so the self set is derived.
                rec(
                    9,
                    folder="sent",
                    sender=OWNER,
                    to=(ALICE,),
                    conv="conv-9",
                    subject="Hello",
                    when="2026-11-16T09:00:00Z",
                ),
            ],
        ),
    )
    CommunicationsRestatus(
        unit_of_work=unit_of_work_factory(scene.world), clock=lambda: NOW
    ).restatus(P)


def _status(scene: Scene, n: int) -> tuple[str, str, str | None]:
    row = scene.world.statuses[(P, _id(scene, n))]
    return row.status, row.basis, row.active_override_event_id


def _conversation(scene: Scene, conversation_id: str) -> tuple[str, str, str | None]:
    row = scene.world.conversation_statuses[(P, conversation_id)]
    return row.status, row.basis, row.active_override_event_id


def _events(scene: Scene) -> list[str]:
    return [e.event_id for e in scene.world.overrides.values()]


# --- outcomes -------------------------------------------------------------------------


def test_set_writes_one_event_and_recomputes_the_conversation_in_the_write() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    assert _status(scene, 1)[0] == "waiting_on_me"
    answer = write(message_id=_id(scene, 1))
    assert answer.outcome is OverrideOutcome.SET
    assert answer.event is not None and _events(scene) == [answer.event.event_id]
    assert answer.event.supersedes_event_id is None
    assert answer.event.correlation_id == CORR
    assert _status(scene, 1) == ("no_action_needed", "override", answer.event.event_id)
    # The conversation follows its member in the same transaction.
    assert _conversation(scene, "conv-1")[0] == "no_action_needed"
    assert _conversation(scene, "conv-1")[2] is None


def test_unchanged_writes_no_event_whatever_the_reason() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    first = write(message_id=_id(scene, 1))
    writes = len(scene.world.writes)
    again = write(message_id=_id(scene, 1), reason="Another reason.", key="k-2")
    assert again.outcome is OverrideOutcome.UNCHANGED and again.event is None
    assert _events(scene) == [first.event.event_id]  # type: ignore[union-attr]
    assert len(scene.world.writes) == writes


def test_a_different_status_supersedes_the_tip() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    first = write(message_id=_id(scene, 1))
    second = write(message_id=_id(scene, 1), status="forwarded_for_action", key="k-2")
    assert second.outcome is OverrideOutcome.SET
    assert second.event is not None and second.event.supersedes_event_id == first.event.event_id  # type: ignore[union-attr]
    assert _status(scene, 1) == ("forwarded_for_action", "override", second.event.event_id)


def test_clear_then_not_set_and_the_rule_returns() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    first = write(message_id=_id(scene, 1))
    cleared = write(action=OverrideAction.CLEAR, message_id=_id(scene, 1), key="k-2")
    assert cleared.outcome is OverrideOutcome.CLEARED
    assert cleared.event is not None and cleared.event.status is None
    assert cleared.event.supersedes_event_id == first.event.event_id  # type: ignore[union-attr]
    assert _status(scene, 1) == ("waiting_on_me", "inferred", None)
    writes = len(scene.world.writes)
    again = write(action=OverrideAction.CLEAR, message_id=_id(scene, 1), key="k-3")
    assert again.outcome is OverrideOutcome.NOT_SET and again.event is None
    assert len(scene.world.writes) == writes and len(_events(scene)) == 2
    # A set after the clear continues the one chain.
    third = write(message_id=_id(scene, 1), key="k-4")
    assert third.event is not None and third.event.supersedes_event_id == cleared.event.event_id


def test_not_set_on_a_target_that_never_had_one() -> None:
    scene = Scene()
    _thread(scene)
    answer = Writer(scene)(action=OverrideAction.CLEAR, conversation_id="conv-2")
    assert answer.outcome is OverrideOutcome.NOT_SET and _events(scene) == []


def test_a_retry_after_its_own_success_answers_unchanged_and_not_set() -> None:
    """Ruling I-1: the retry reads its own event as the tip, so it is a new request."""
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    first = write(message_id=_id(scene, 1), key="k-set")
    writes = len(scene.world.writes)
    again = write(message_id=_id(scene, 1), key="k-set")
    assert again.outcome is OverrideOutcome.UNCHANGED and again.event is None
    assert len(scene.world.writes) == writes and _events(scene) == [first.event.event_id]  # type: ignore[union-attr]
    cleared = write(action=OverrideAction.CLEAR, message_id=_id(scene, 1), key="k-clear")
    assert cleared.outcome is OverrideOutcome.CLEARED
    retried = write(action=OverrideAction.CLEAR, message_id=_id(scene, 1), key="k-clear")
    assert retried.outcome is OverrideOutcome.NOT_SET and retried.event is None
    assert len(_events(scene)) == 2


def test_the_stored_key_is_bound_to_the_tip_it_was_written_against() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    first = write(message_id=_id(scene, 1), key="k-1")
    second = write(message_id=_id(scene, 1), status="replied", key="k-1")
    assert first.event is not None and second.event is not None
    assert first.event.idempotency_key == chain_idempotency_key("k-1", None)
    assert second.event.idempotency_key == chain_idempotency_key("k-1", first.event.event_id)
    assert chain_idempotency_key("k-1", None) != chain_idempotency_key("k-1", "none-ish")
    assert len(chain_idempotency_key("k" * 128, "csov_x")) == 64


def _stale_tips(
    monkeypatch: pytest.MonkeyPatch, tip: CommunicationStatusOverrideEventRecord | None
) -> None:
    """Answer `tip` as every target's chain tip: a writer that read before another committed."""
    monkeypatch.setattr(
        FakeCommunications,
        "list_status_override_tips",
        lambda self, principal_id, **kw: () if tip is None else (tip,),
    )


def test_an_identical_request_against_the_same_tip_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The concurrent duplicate: it read the tip its twin wrote against, so the append's
    unique refuses its one stored key and it replays the twin; nothing is written."""
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    first = write(message_id=_id(scene, 1))
    _stale_tips(monkeypatch, None)
    writes = len(scene.world.writes)
    replay = write(message_id=_id(scene, 1))
    assert replay.outcome is OverrideOutcome.REPLAYED and replay.event == first.event
    assert scene.world.writes[writes:] == ["append_status_override_event"]  # refused
    assert len(_events(scene)) == 1


def test_the_same_key_with_another_request_against_the_same_tip_is_a_key_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    write(message_id=_id(scene, 1))
    _stale_tips(monkeypatch, None)
    for changed in (
        {"status": "replied"},
        {"reason": "Other."},
        {"message_id": _id(scene, 3)},
    ):
        arguments = {"message_id": _id(scene, 1), **changed}
        with pytest.raises(ConflictError) as raised:
            write(**arguments)  # type: ignore[arg-type]
        assert raised.value.safe_details == (SafeDetail.IDEMPOTENCY_KEY,)
    assert len(_events(scene)) == 1


def test_one_explicit_key_against_another_tip_is_a_new_request() -> None:
    """Ruling I-1.4 (accepted): reusing a key after any write is not a key conflict."""
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    write(message_id=_id(scene, 1), key="k-1")
    other = write(message_id=_id(scene, 1), status="replied", reason="Other.", key="k-1")
    assert other.outcome is OverrideOutcome.SET
    cleared = write(action=OverrideAction.CLEAR, message_id=_id(scene, 1), key="k-1")
    assert cleared.outcome is OverrideOutcome.CLEARED
    # Two targets without a chain share the tip "none": one key on both is a key conflict.
    with pytest.raises(ConflictError) as raised:
        write(message_id=_id(scene, 3), key="k-1")
    assert raised.value.safe_details == (SafeDetail.IDEMPOTENCY_KEY,)
    assert len(_events(scene)) == 3


def test_every_projection_writer_takes_the_unbounded_lock_before_a_tip_or_a_write() -> None:
    """Ruling I-2, over the fakes: a tip read or a status write without the lock fails.

    The fake models the rule (`FakeCommunications._locked`), so every fake test of
    the ingest, the rederives, restatus, verify and the override write proves it;
    here the ingest and restatus record unbounded acquisitions, and a recompute
    outside a writer is refused.
    """
    scene = Scene()
    _thread(scene)
    assert scene.world.status_locks and all(t is None for _, t in scene.world.status_locks)
    # restatus's first transaction writes the state row under the lock too.
    scene.world.status_state.clear()
    CommunicationsRestatus(
        unit_of_work=unit_of_work_factory(scene.world), clock=lambda: NOW
    ).restatus(P)
    assert scene.world.status_state
    with (
        pytest.raises(AssertionError, match="before lock_status_writers"),
        IngestUnitOfWork(scene.world) as unit,
    ):
        recompute_keys(unit, P, [("conv-1", None)], now=NOW)
    assert scene.world.status_lock_held is False


def test_the_write_takes_the_status_writer_lock_bounded_first() -> None:
    """Ruling I-2: one bounded acquisition per write; a timeout writes nothing."""
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    scene.world.status_locks.clear()
    write(message_id=_id(scene, 1))
    assert scene.world.status_locks == [(P, OVERRIDE_LOCK_TIMEOUT_MS)]
    scene.world.status_lock_busy = True
    writes, events = len(scene.world.writes), len(_events(scene))
    with pytest.raises(ConflictError) as raised:
        write(message_id=_id(scene, 1), status="replied", key="k-2")
    assert raised.value.safe_details == (SafeDetail.OVERRIDE,)
    assert len(scene.world.writes) == writes and len(_events(scene)) == events
    assert 1_000 <= OVERRIDE_LOCK_TIMEOUT_MS <= 10_000


class _DriverError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


class _WrappedError(Exception):
    """A SQLAlchemy `DBAPIError`'s shape: the driver exception as `.orig`."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__("statement")
        self.orig = _DriverError(sqlstate)


@pytest.mark.parametrize("hidden", [False, True], ids=["direct", "in_context"])
def test_a_lock_timeout_anywhere_in_the_write_is_a_retryable_override_conflict(
    monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """WP-MS3 C2 N-b: SQLSTATE 55P03 past the writer lock (a row lock the append or the
    recompute waited on) is `conflict` `override`, with no driver error kept."""
    scene = Scene()
    _thread(scene)
    write = Writer(scene)

    def timed_out(self: FakeCommunications, *args: object, **kwargs: object) -> bool:
        if not hidden:
            raise _WrappedError("55P03")
        try:
            raise _WrappedError("55P03")
        except _WrappedError:
            raise RuntimeError("port") from None

    monkeypatch.setattr(FakeCommunications, "append_status_override_event", timed_out)
    with pytest.raises(ConflictError) as raised:
        write(message_id=_id(scene, 1))
    assert raised.value.safe_details == (SafeDetail.OVERRIDE,)
    assert raised.value.__context__ is None and raised.value.__cause__ is None
    assert _events(scene) == []


def test_another_driver_failure_in_the_write_is_not_a_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene = Scene()
    _thread(scene)

    def failed(self: FakeCommunications, *args: object, **kwargs: object) -> bool:
        raise _WrappedError("57014")  # query_canceled (statement_timeout), not a lock timeout

    monkeypatch.setattr(FakeCommunications, "append_status_override_event", failed)
    with pytest.raises(_WrappedError):
        Writer(scene)(message_id=_id(scene, 1))


def test_a_lost_compare_and_swap_is_a_retryable_override_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer that read the old tip loses the one-successor unique; nothing is written."""
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    first = write(message_id=_id(scene, 1))
    stale_tips = FakeCommunications.list_status_override_tips

    def stale(
        self: FakeCommunications,
        principal_id: str,
        *,
        message_ids: Sequence[str] = (),
        conversation_ids: Sequence[str] = (),
    ) -> tuple[CommunicationStatusOverrideEventRecord, ...]:
        tips = stale_tips(
            self, principal_id, message_ids=message_ids, conversation_ids=conversation_ids
        )
        assert first.event is not None
        return tuple(t for t in tips if t.event_id != "csov_test00000002") or (first.event,)

    write(message_id=_id(scene, 1), status="replied", key="k-2")  # the winner
    monkeypatch.setattr(FakeCommunications, "list_status_override_tips", stale)
    before = list(scene.world.overrides)
    with pytest.raises(ConflictError) as raised:
        write(message_id=_id(scene, 1), status="waiting_on_others", key="k-3")
    assert raised.value.safe_details == (SafeDetail.OVERRIDE,)
    assert list(scene.world.overrides) == before


def test_a_racing_first_set_loses_the_one_head_unique(monkeypatch: pytest.MonkeyPatch) -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    write(conversation_id="conv-2", key="k-1")
    monkeypatch.setattr(
        FakeCommunications, "list_status_override_tips", lambda self, principal_id, **kw: ()
    )
    with pytest.raises(ConflictError) as raised:
        write(conversation_id="conv-2", status="replied", key="k-2")
    assert raised.value.safe_details == (SafeDetail.OVERRIDE,)


# --- validation and targets -------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_fields", "field"),
    [
        ({"message_id": None, "conversation_id": None}, SafeDetail.TARGET),
        ({"message_id": "cmsg_test00000001", "conversation_id": "conv-1"}, SafeDetail.TARGET),
        ({"message_id": "msg-1"}, SafeDetail.MESSAGE_ID),
        ({"message_id": None, "conversation_id": "   "}, SafeDetail.CONVERSATION_ID),
        ({"message_id": None, "conversation_id": "c" * 2049}, SafeDetail.CONVERSATION_ID),
        ({"status": "unknown"}, SafeDetail.STATUS),
        ({"status": "snoozed"}, SafeDetail.STATUS),
        ({"status": None}, SafeDetail.STATUS),
        ({"reason": "   "}, SafeDetail.REASON),
        ({"reason": "r" * 501}, SafeDetail.REASON),
        ({"reason": 7}, SafeDetail.REASON),
        ({"idempotency_key": ""}, SafeDetail.IDEMPOTENCY_KEY),
        ({"idempotency_key": "k" * 129}, SafeDetail.IDEMPOTENCY_KEY),
    ],
)
def test_validation_names_one_field(request_fields: dict[str, object], field: SafeDetail) -> None:
    fields: dict[str, object] = {
        "action": OverrideAction.SET,
        "message_id": "cmsg_test00000001",
        "conversation_id": None,
        "status": "replied",
        "reason": "Because.",
        "idempotency_key": "k-1",
        **request_fields,
    }
    with pytest.raises(InvalidRequestError) as raised:
        check_override_request(OverrideRequest(**fields))  # type: ignore[arg-type]
    assert raised.value.safe_details == (field,)


def test_the_reason_is_trimmed_into_the_digest_and_the_key_is_not() -> None:
    base = OverrideRequest(
        OverrideAction.SET, "cmsg_test00000001", None, "replied", "  Why.  ", "k1"
    )
    trimmed = replace(base, reason="Why.", idempotency_key="k2")
    assert check_override_request(base).reason == "Why."
    assert override_request_sha256(check_override_request(base)) == override_request_sha256(
        check_override_request(trimmed)
    )
    clear = OverrideRequest(OverrideAction.CLEAR, "cmsg_test00000001", None, None, "Why.", "k1")
    assert override_request_sha256(check_override_request(clear)) != override_request_sha256(
        check_override_request(base)
    )


def test_unknown_and_foreign_targets_are_alike_not_found() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    for target in (
        {"message_id": "cmsg_unknown0001"},
        {"conversation_id": "conv-404"},
        {"message_id": _id(scene, 1), "principal": "prn_another000001"},
        {"conversation_id": "conv-1", "principal": "prn_another000001"},
    ):
        with pytest.raises(NotFoundError):
            write(**target)  # type: ignore[arg-type]
    assert _events(scene) == []


# --- the conversation override, stage B and the reads -------------------------------------


def test_a_conversation_override_wins_over_a_waiting_member_and_stage_b() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    answer = write(conversation_id="conv-1", status="waiting_on_others")
    assert _conversation(scene, "conv-1") == (
        "waiting_on_others",
        "override",
        answer.event.event_id,  # type: ignore[union-attr]
    )
    assert _status(scene, 1)[0] == "waiting_on_me"  # the member keeps its own
    fake = FakeCommunications(scene.world)
    assert fake.final_conversation_status(P, _id(scene, 1), ()) == "waiting_on_others"


def _reads(scene: Scene, automated: tuple[str, ...] = ()) -> CommunicationsReads:
    return CommunicationsReads(
        unit_of_work=unit_of_work_factory(scene.world),
        clock=lambda: NOW,
        automated_senders=automated,
    )


def test_the_read_answers_the_override_with_its_reason_and_the_search_without() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    target = _id(scene, 1)
    answer = write(message_id=target, reason="Handled by phone.")
    assert answer.event is not None
    read = read_payload(_reads(scene).read(P, ReadRequest(message_ids=(target,))))
    (message,) = read["messages"]  # type: ignore[misc]
    override = message["status"]["message"]["override"]
    assert override == {
        "event_id": answer.event.event_id,
        "status": "no_action_needed",
        "recorded_at": "2026-11-30T12:01:00.000Z",
        "newer_activity_since_override": False,
        "reason": "Handled by phone.",
    }
    assert message["status"]["message"]["basis"] == "override"
    # N-2: the conversation's basis is `override` through its member's message
    # override, and its `override` names that deciding event.
    assert message["status"]["conversation"]["basis"] == "override"
    assert message["status"]["conversation"]["override"] == override
    scene.world.search_rows = [_search_row(scene.world, 1)]
    searched = search_payload(_reads(scene).search(P, SearchRequest(query="budget")))
    (result,) = searched["results"]  # type: ignore[misc]
    searched_override = result["status"]["message"]["override"]
    assert "reason" not in searched_override
    assert searched_override["event_id"] == answer.event.event_id
    assert result["status"]["conversation"]["override"] == searched_override


def test_newer_activity_is_answered_after_a_later_message_arrives() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    write.now = datetime(2026, 11, 17, 10, 30, tzinfo=UTC)
    write(conversation_id="conv-1", status="no_action_needed")
    assert scene.world.conversation_statuses[(P, "conv-1")].newer_activity_since_override is False
    scene.ingest("b-comms.json", pub(18, [rec(5, when="2026-11-18T09:00:00Z")]))
    row = scene.world.conversation_statuses[(P, "conv-1")]
    assert (row.status, row.basis, row.newer_activity_since_override) == (
        "no_action_needed",
        "override",
        True,
    )


# --- restatus, verify and the due set --------------------------------------------------


def _restatus(scene: Scene) -> CommunicationsRestatus:
    return CommunicationsRestatus(unit_of_work=unit_of_work_factory(scene.world), clock=lambda: NOW)


def test_verify_covers_the_overrides() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    write(message_id=_id(scene, 1))
    write(conversation_id="conv-2", status="replied", key="k-2")
    clean = _restatus(scene).restatus(P, verify=True)
    assert clean.counts["verify_mismatches"] == 0
    key = (P, _id(scene, 1))
    scene.world.statuses[key] = replace(
        scene.world.statuses[key], newer_activity_since_override=True
    )
    assert _restatus(scene).restatus(P, verify=True).counts["verify_mismatches"] == 1


def test_a_row_whose_override_is_not_the_active_one_is_due() -> None:
    scene = Scene()
    _thread(scene)
    write = Writer(scene)
    answer = write(message_id=_id(scene, 1))
    fake = FakeCommunications(scene.world)
    state = scene.world.status_state[(P,)]
    due = fake.count_status_due(
        P, rule_version=state.rule_version, self_fingerprint=state.self_fingerprint
    )
    assert due == 0
    key = (P, _id(scene, 1))
    scene.world.statuses[key] = replace(
        scene.world.statuses[key],
        status="waiting_on_me",
        basis="inferred",
        active_override_event_id=None,
        active_override_recorded_at=None,
    )
    assert (
        fake.count_status_due(
            P, rule_version=state.rule_version, self_fingerprint=state.self_fingerprint
        )
        == 1
    )
    report = _restatus(scene).restatus(P)
    assert report.counts["messages_written"] >= 1
    assert _status(scene, 1)[2] == answer.event.event_id  # type: ignore[union-attr]


def test_any_ingest_order_with_overrides_gives_the_same_projection() -> None:
    """Determinism: the projection with overrides is independent of snapshot order."""
    files = [
        ("a-comms.json", pub(17, [rec(1, when="2026-11-17T10:00:00Z")])),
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
                        subject="RE: Budget",
                        when="2026-11-18T10:00:00Z",
                    )
                ],
            ),
        ),
    ]
    scene_a, scene_b = Scene(), Scene()
    for scene, ordered in ((scene_a, files), (scene_b, list(reversed(files)))):
        for name, data in ordered:
            scene.ingest(name, data)
        write = Writer(scene)
        write.now = datetime(2026, 11, 19, tzinfo=UTC)
        write(message_id=_id(scene, 1))
        _restatus(scene).restatus(P)

    def shape(scene: Scene) -> list[tuple[str | None, str, str, bool, bool]]:
        return sorted(
            (
                r.conversation_id,
                r.status,
                r.basis,
                r.active_override_event_id is not None,
                r.newer_activity_since_override,
            )
            for r in scene.world.statuses.values()
        )

    assert shape(scene_a) == shape(scene_b)
    for scene in (scene_a, scene_b):
        assert _restatus(scene).restatus(P, verify=True).counts["verify_mismatches"] == 0
