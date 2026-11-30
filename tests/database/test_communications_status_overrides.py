"""WP-MS3: the mail status overrides end to end on PostgreSQL (D0 sections 3, 4, 6 and 9).

The `database` tier, on a disposable head-migrated clone, over the WP-MS2
synthetic workspace (`tests/database/test_communications_status.py`).
Proved here:

* **set, unchanged, clear, not_set and replay** through
  `apply_override` and the SQL repository, with the recompute of the
  target's conversation inside the write's transaction (a rolled back write
  leaves neither the event nor the projection);
* **the compare-and-swap race** on two connections: two first sets of one
  target, and two successors of one tip, each leave exactly one event and the
  loser answers `conflict` `override`; the same key racing replays;
* **`restatus --verify` covers the overrides** (0 mismatches, a planted one
  found) and a row whose override is not its target's active one is due;
* **SQL stage B against `finalize_conversation` with overrides** (the STOP
  condition), for every status and three sender lists;
* **the statement count** with overrides present: a computed search or read
  still runs exactly 2 statements that name a status table;
* **fake parity** -- the same overrides over the in-memory world give the
  same projection.

Synthetic only (example.com / example.org; the fixture builder's ids are
example.invalid).
"""

from __future__ import annotations

import itertools
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from apps.cli import communications_ingest as cli
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.pool import StaticPool

from my_pa.application.communications_search import (
    CommunicationsReads,
    ReadRequest,
    SearchRequest,
)
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.communications_status_overrides import (
    OVERRIDE_LOCK_TIMEOUT_MS,
    OverrideAnswer,
    OverrideOutcome,
    OverrideRequest,
    apply_override,
    chain_idempotency_key,
)
from my_pa.application.errors import ConflictError, NotFoundError, SafeDetail
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.contracts.ports import CommunicationStatusOverrideEventRecord
from my_pa.domain.communications.mail_status import (
    FinalStatus,
    MailStatus,
    MessageStatus,
    OverrideAction,
    StatusBasis,
    finalize_conversation,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.communications import (
    COMMUNICATIONS_STATUS_LOCK_CLASS,
    SqlCommunicationsRepository,
)
from tests.database.test_communications_ingest_cli import Operator, _lock, _unlock
from tests.database.test_communications_status import (
    ALICE,
    BOT,
    FILES,
    FOLDER,
    _ingested,
    _sql_filtered,
    _statements,
    _window,
    imid,
    rec,
    workspace,
)
from tests.fixtures.communications_evidence import synthetic as s
from tests.unit.communications_ingest_fakes import (
    IngestUnitOfWork,
    IngestWorld,
    unit_of_work_factory,
)
from tests.unit.test_communications_ingest import P as FAKE_P
from tests.unit.test_communications_ingest import Scene

pytestmark = pytest.mark.database

__all__ = ["workspace"]  # the WP-MS2 workspace fixture, re-exported for this module

NOW: Final = datetime(2026, 11, 30, 12, tzinfo=UTC)
CORR: Final = "corr_msovdbtest0000001"


def _message(engine: Engine, n: int) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text(
                    "SELECT message_id FROM knowledge.communication_messages"
                    " WHERE identity_value = :i"
                ),
                {"i": imid(n)},
            ).scalar_one()
        )


def _write(
    engine: Engine,
    principal: str,
    *,
    action: OverrideAction = OverrideAction.SET,
    message: str | None = None,
    conversation: str | None = None,
    status: str | None = "no_action_needed",
    reason: str = "Handled by phone.",
    key: str = "k-1",
    now: datetime = NOW,
) -> OverrideAnswer:
    request = OverrideRequest(
        action=action,
        message_id=message,
        conversation_id=conversation,
        status=status if action is OverrideAction.SET else None,
        reason=reason,
        idempotency_key=key,
    )
    with ingest_unit_of_work(engine)() as unit:
        return apply_override(unit, principal, request, now=now, correlation_id=CORR)


def _events(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM knowledge.communication_status_override_events")
            ).scalar_one()
        )


def _row(engine: Engine, message_id: str) -> tuple[Any, ...]:
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                text(
                    "SELECT status, basis, active_override_event_id, newer_activity_since_override"
                    " FROM knowledge.communication_status_messages WHERE message_id = :m"
                ),
                {"m": message_id},
            ).one()
        )


def _conversation_row(engine: Engine, conversation_id: str) -> tuple[Any, ...]:
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                text(
                    "SELECT status, basis, active_override_event_id, newer_activity_since_override"
                    " FROM knowledge.communication_status_conversations"
                    " WHERE conversation_id = :c"
                ),
                {"c": conversation_id},
            ).one()
        )


@pytest.fixture
def ingested(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[Engine, str, Operator]:
    operator = Operator(migrated_engine, capsys)
    principal = _ingested(operator)
    assert operator("restatus")[0] == cli.EXIT_OK
    return migrated_engine, principal, operator


# ---- the outcomes end to end ----------------------------------------------------------------


def test_set_unchanged_clear_not_set_and_a_retry(ingested: tuple[Engine, str, Operator]) -> None:
    engine, principal, _ = ingested
    target = _message(engine, 3)  # waiting on me (the automated sender's)
    assert _row(engine, target)[:2] == ("waiting_on_me", "inferred")
    first = _write(engine, principal, message=target)
    assert first.outcome is OverrideOutcome.SET and first.event is not None
    assert first.event.idempotency_key == chain_idempotency_key("k-1", None)
    assert _row(engine, target) == ("no_action_needed", "override", first.event.event_id, False)
    assert _conversation_row(engine, "conv-3")[:2] == ("no_action_needed", "override")
    unchanged = _write(engine, principal, message=target, reason="Again.", key="k-2")
    assert unchanged.outcome is OverrideOutcome.UNCHANGED and _events(engine) == 1
    # Ruling I-1: the identical retry reads its own event as the tip.
    retry = _write(engine, principal, message=target)
    assert retry.outcome is OverrideOutcome.UNCHANGED and _events(engine) == 1
    cleared = _write(engine, principal, action=OverrideAction.CLEAR, message=target, key="k-3")
    assert cleared.outcome is OverrideOutcome.CLEARED
    assert cleared.event is not None and cleared.event.supersedes_event_id == first.event.event_id
    assert _row(engine, target) == ("waiting_on_me", "inferred", None, False)
    not_set = _write(engine, principal, action=OverrideAction.CLEAR, message=target, key="k-3")
    assert not_set.outcome is OverrideOutcome.NOT_SET and _events(engine) == 2
    # The first set's key, after the clear: a new request, and it applies.
    again = _write(engine, principal, message=target)
    assert again.outcome is OverrideOutcome.SET and again.event is not None
    assert again.event.supersedes_event_id == cleared.event.event_id
    assert _row(engine, target)[:3] == ("no_action_needed", "override", again.event.event_id)
    # Two targets without a chain share the tip "none": one key on both conflicts.
    with pytest.raises(ConflictError) as raised:
        _write(engine, principal, message=_message(engine, 4))
    assert raised.value.safe_details == (SafeDetail.IDEMPOTENCY_KEY,)
    assert _events(engine) == 3


def test_a_rolled_back_write_leaves_neither_the_event_nor_the_projection(
    ingested: tuple[Engine, str, Operator],
) -> None:
    engine, principal, _ = ingested
    target = _message(engine, 3)
    before = _row(engine, target)
    request = OverrideRequest(OverrideAction.SET, target, None, "replied", "Why.", "k-roll")
    with pytest.raises(RuntimeError), ingest_unit_of_work(engine)() as unit:
        apply_override(unit, principal, request, now=NOW, correlation_id=CORR)
        assert unit.communications.list_message_statuses(principal, [target])[0].status == (
            "replied"
        )
        raise RuntimeError("roll back")
    assert _events(engine) == 0 and _row(engine, target) == before


def test_a_conversation_override_and_newer_activity(
    ingested: tuple[Engine, str, Operator],
) -> None:
    engine, principal, _ = ingested
    early = datetime(2026, 11, 17, 12, 30, tzinfo=UTC)  # before conv-1's 13:00:30 forward
    answer = _write(engine, principal, conversation="conv-1", status="waiting_on_me", now=early)
    assert answer.event is not None
    status, basis, event_id, newer = _conversation_row(engine, "conv-1")
    assert (status, basis, event_id, newer) == (
        "waiting_on_me",
        "override",
        answer.event.event_id,
        True,
    )
    calm = _write(engine, principal, conversation="conv-3", status="replied", key="k-2")
    assert calm.event is not None and _conversation_row(engine, "conv-3")[3] is False


def test_unknown_and_foreign_targets_are_alike_not_found(
    ingested: tuple[Engine, str, Operator],
) -> None:
    engine, principal, _ = ingested
    stranger = "prn_msovdbstranger0001"
    target = _message(engine, 3)
    for who, message, conversation in (
        (principal, "cmsg_msovunknown0001", None),
        (principal, None, "conv-404"),
        (stranger, target, None),
        (stranger, None, "conv-3"),
    ):
        with pytest.raises(NotFoundError):
            _write(engine, who, message=message, conversation=conversation)
    assert _events(engine) == 0


# ---- the compare-and-swap race on two connections ---------------------------------------


def _blocked(engine: Engine, deadline: float = 10.0) -> bool:
    end = time.monotonic() + deadline
    with engine.connect() as watcher:
        while time.monotonic() < end:
            waiting = watcher.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                    " AND datname = current_database()"
                )
            ).scalar_one()
            watcher.commit()
            if waiting:
                return True
            time.sleep(0.05)
    return False


def _race(
    engine: Engine, principal: str, first: OverrideRequest, second: OverrideRequest
) -> tuple[OverrideAnswer, OverrideAnswer | BaseException]:
    """`first` holds its uncommitted event while `second` reaches the same uniques."""
    outcome: list[OverrideAnswer | BaseException] = []
    with ingest_unit_of_work(engine)() as unit:
        won = apply_override(unit, principal, first, now=NOW, correlation_id=CORR)

        def contender() -> None:
            try:
                with ingest_unit_of_work(engine)() as other:
                    outcome.append(
                        apply_override(
                            other,
                            principal,
                            second,
                            now=NOW + timedelta(seconds=1),
                            correlation_id="corr_msovdbtest0000002",
                        )
                    )
            except BaseException as error:
                outcome.append(error)

        thread = threading.Thread(target=contender)
        thread.start()
        assert _blocked(engine), "the contender never waited on the first writer's row"
    thread.join(timeout=30)
    assert not thread.is_alive()
    return won, outcome[0]


@pytest.fixture
def lockless(monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer that does not take the status writer lock: the uniques alone arbitrate."""
    monkeypatch.setattr(
        SqlCommunicationsRepository, "lock_status_writers", lambda self, *a, **k: True
    )


@pytest.mark.parametrize("prior", [False, True], ids=["first_set", "successor"])
def test_the_lock_serializes_two_override_writers(
    ingested: tuple[Engine, str, Operator], prior: bool
) -> None:
    """Ruling I-2: the second writer waits on the lock, then reads the first's tip."""
    engine, principal, _ = ingested
    target = _message(engine, 4)
    if prior:
        _write(engine, principal, message=target, status="replied", key="k-0")
    before = _events(engine)
    a = OverrideRequest(OverrideAction.SET, target, None, "waiting_on_me", "Mine.", "k-a")
    b = OverrideRequest(OverrideAction.SET, target, None, "no_action_needed", "Mine.", "k-b")
    won, second = _race(engine, principal, a, b)
    assert won.outcome is OverrideOutcome.SET and won.event is not None
    assert isinstance(second, OverrideAnswer) and second.outcome is OverrideOutcome.SET
    assert second.event is not None and second.event.supersedes_event_id == won.event.event_id
    assert _events(engine) == before + 2
    assert _row(engine, target)[:3] == ("no_action_needed", "override", second.event.event_id)
    same, retry = _race(
        engine,
        principal,
        replace(a, status="replied", idempotency_key="k-c"),
        replace(a, status="replied", idempotency_key="k-c"),
    )
    assert same.outcome is OverrideOutcome.SET
    assert isinstance(retry, OverrideAnswer) and retry.outcome is OverrideOutcome.UNCHANGED


@pytest.mark.usefixtures("lockless")
@pytest.mark.parametrize("prior", [False, True], ids=["first_set", "successor"])
def test_the_compare_and_swap_race_leaves_one_event(
    ingested: tuple[Engine, str, Operator], prior: bool
) -> None:
    engine, principal, _ = ingested
    target = _message(engine, 4)
    if prior:
        _write(engine, principal, message=target, status="replied", key="k-0")
    before = _events(engine)
    a = OverrideRequest(OverrideAction.SET, target, None, "waiting_on_me", "Mine.", "k-a")
    b = OverrideRequest(OverrideAction.SET, target, None, "no_action_needed", "Mine.", "k-b")
    won, lost = _race(engine, principal, a, b)
    assert won.outcome is OverrideOutcome.SET
    assert isinstance(lost, ConflictError) and lost.safe_details == (SafeDetail.OVERRIDE,)
    assert _events(engine) == before + 1
    assert _row(engine, target)[:3] == ("waiting_on_me", "override", won.event.event_id)  # type: ignore[union-attr]
    # The loser retries and reads the new tip.
    retried = _write(engine, principal, message=target, status="no_action_needed", key="k-b")
    assert retried.event is not None
    assert retried.event.supersedes_event_id == won.event.event_id  # type: ignore[union-attr]


@pytest.mark.usefixtures("lockless")
def test_the_same_key_racing_replays(ingested: tuple[Engine, str, Operator]) -> None:
    """Both read the same tip, so one stored key: the loser's `ON CONFLICT` replays."""
    engine, principal, _ = ingested
    target = _message(engine, 4)
    a = OverrideRequest(OverrideAction.SET, target, None, "replied", "Mine.", "k-same")
    won, again = _race(engine, principal, a, a)
    assert isinstance(again, OverrideAnswer) and again.outcome is OverrideOutcome.REPLAYED
    assert again.event == won.event and _events(engine) == 1


def _hold_status_lock(engine: Engine, principal: str) -> Connection:
    """Another transaction holding the Principal's status writer lock (the caller ends it)."""
    holder = engine.connect()
    holder.execute(
        text("SELECT pg_advisory_xact_lock(CAST(:k AS integer), hashtext(:p))"),
        {"k": COMMUNICATIONS_STATUS_LOCK_CLASS, "p": principal},
    )
    return holder


def test_a_lock_timeout_answers_conflict_override_and_writes_nothing(
    ingested: tuple[Engine, str, Operator],
) -> None:
    engine, principal, _ = ingested
    target = _message(engine, 3)
    before = _row(engine, target), _conversation_row(engine, "conv-3")
    holder = _hold_status_lock(engine, principal)
    try:
        started = time.monotonic()
        with pytest.raises(ConflictError) as raised:
            _write(engine, principal, message=target)
        waited = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    assert raised.value.safe_details == (SafeDetail.OVERRIDE,)
    assert OVERRIDE_LOCK_TIMEOUT_MS / 1000 - 0.5 <= waited < OVERRIDE_LOCK_TIMEOUT_MS / 1000 + 5
    assert _events(engine) == 0
    assert (_row(engine, target), _conversation_row(engine, "conv-3")) == before
    assert _write(engine, principal, message=target).outcome is OverrideOutcome.SET


def test_the_lock_timeout_is_transaction_local(ingested: tuple[Engine, str, Operator]) -> None:
    """A committed override write leaves its connection's `lock_timeout` as it found it.

    One pooled connection, so the write and the check share a session: a
    session-scoped `set_config(..., false)` would survive the commit and bound
    every later unbounded writer on that connection (ingest, rederive, restatus).
    """
    engine, principal, _ = ingested
    single = create_engine(engine.url, poolclass=StaticPool)
    try:
        with single.connect() as connection:
            default = connection.execute(text("SHOW lock_timeout")).scalar_one()
        assert default == "0"
        written = _write(single, principal, message=_message(engine, 3))
        assert written.outcome is OverrideOutcome.SET
        with single.connect() as connection:
            assert connection.execute(text("SHOW lock_timeout")).scalar_one() == default
    finally:
        single.dispose()


def test_a_row_lock_timeout_answers_conflict_override_and_writes_nothing(
    ingested: tuple[Engine, str, Operator],
) -> None:
    """Ruling N-b (WP-MS3 C2): the bound covers every lock wait in the write, not only the
    writer lock. Another transaction holds the target message `FOR UPDATE` (no status
    lock), so the write's foreign-key share lock waits out the `lock_timeout`."""
    engine, principal, _ = ingested
    target = _message(engine, 3)
    before = _row(engine, target), _conversation_row(engine, "conv-3")
    holder = engine.connect()
    holder.execute(
        text("SELECT 1 FROM knowledge.communication_messages WHERE message_id = :m FOR UPDATE"),
        {"m": target},
    )
    try:
        started = time.monotonic()
        with pytest.raises(ConflictError) as raised:
            _write(engine, principal, message=target)
        waited = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    assert raised.value.safe_details == (SafeDetail.OVERRIDE,)
    assert raised.value.__context__ is None and raised.value.__cause__ is None
    assert OVERRIDE_LOCK_TIMEOUT_MS / 1000 - 0.5 <= waited < OVERRIDE_LOCK_TIMEOUT_MS / 1000 + 5
    assert _events(engine) == 0
    assert (_row(engine, target), _conversation_row(engine, "conv-3")) == before
    assert _write(engine, principal, message=target).outcome is OverrideOutcome.SET


# ---- ruling I-2: a projection writer racing the override write, both directions -----------


def _blocked_or_done(engine: Engine, thread: threading.Thread, deadline: float = 10.0) -> None:
    end = time.monotonic() + deadline
    with engine.connect() as watcher:
        while time.monotonic() < end and thread.is_alive():
            waiting = watcher.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                    " AND datname = current_database()"
                )
            ).scalar_one()
            watcher.commit()
            if waiting:
                return
            time.sleep(0.05)


def _held_at_the_tips(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> tuple[threading.Event, threading.Event]:
    """In thread `name`, pause just after the recompute read the chain tips."""
    read, go = threading.Event(), threading.Event()
    original = SqlCommunicationsRepository.list_status_override_tips

    def hooked(
        self: SqlCommunicationsRepository,
        principal_id: str,
        *,
        message_ids: Sequence[str] = (),
        conversation_ids: Sequence[str] = (),
    ) -> tuple[CommunicationStatusOverrideEventRecord, ...]:
        out = original(
            self, principal_id, message_ids=message_ids, conversation_ids=conversation_ids
        )
        if threading.current_thread().name == name and not read.is_set():
            read.set()
            go.wait(30)
        return out

    monkeypatch.setattr(SqlCommunicationsRepository, "list_status_override_tips", hooked)
    return read, go


def _race_a_writer(
    engine: Engine, principal: str, writer: Callable[[], object], override: dict[str, Any]
) -> OverrideAnswer | BaseException:
    """`writer` reads the tips and pauses; the override write runs; then both finish."""
    with pytest.MonkeyPatch.context() as patch:
        return _raced(
            engine, principal, writer, override, *_held_at_the_tips(patch, "projection-writer")
        )


def _raced(
    engine: Engine,
    principal: str,
    writer: Callable[[], object],
    override: dict[str, Any],
    read: threading.Event,
    go: threading.Event,
) -> OverrideAnswer | BaseException:
    errors: list[BaseException] = []
    answers: list[OverrideAnswer | BaseException] = []

    def run_writer() -> None:
        try:
            writer()
        except BaseException as error:
            errors.append(error)
            read.set()

    def run_override() -> None:
        try:
            answers.append(_write(engine, principal, **override))
        except BaseException as error:
            answers.append(error)

    first = threading.Thread(target=run_writer, name="projection-writer")
    first.start()
    assert read.wait(30) and not errors, errors
    second = threading.Thread(target=run_override, name="override-writer")
    second.start()
    _blocked_or_done(engine, second)  # with the lock it waits; without, it commits
    go.set()
    first.join(60)
    second.join(60)
    assert not first.is_alive() and not second.is_alive() and not errors, errors
    return answers[0]


def _settled(operator: Operator) -> None:
    """Nothing is due and every stored row is what a recompute gives."""
    code, dry, _ = operator("restatus", "--dry-run")
    assert (code, dry.get("counts", {}).get("keys_checked")) == (cli.EXIT_OK, 0), dry
    code, verify, _ = operator("restatus", "--verify")
    assert (code, verify["counts"]["verify_mismatches"]) == (cli.EXIT_OK, 0)


def test_a_recompute_that_read_the_tips_first_keeps_the_override(
    ingested: tuple[Engine, str, Operator],
) -> None:
    """Direction A: a restatus batch read the tips before the override committed."""
    engine, principal, operator = ingested
    target = _message(engine, 3)
    with engine.begin() as connection:  # conv-3 due, so the batch recomputes it
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_messages SET self_fingerprint = :f"
                " WHERE conversation_id = 'conv-3'"
            ),
            {"f": "0" * 64},
        )
    restatus = CommunicationsRestatus(unit_of_work=ingest_unit_of_work(engine))
    answer = _race_a_writer(
        engine, principal, lambda: restatus.restatus(principal), {"message": target}
    )
    assert isinstance(answer, OverrideAnswer) and answer.outcome is OverrideOutcome.SET
    assert answer.event is not None
    assert _row(engine, target)[:3] == ("no_action_needed", "override", answer.event.event_id)
    assert _conversation_row(engine, "conv-3")[:2] == ("no_action_needed", "override")
    _settled(operator)


def test_an_override_racing_an_ingest_that_adds_a_member_leaves_no_stale_row(
    ingested: tuple[Engine, str, Operator],
    workspace: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Direction B: the ingest adds a conv-3 member and read the tips before the override."""
    engine, principal, operator = ingested
    later = rec(12, conv="conv-3", when="2026-11-19T09:00:00Z")
    data = s.encode(s.publication([later], _window(19), rich=True, version="2.1.0"))
    _unlock(workspace)
    (workspace / FOLDER / "20261119-comms.json").write_bytes(data)
    _lock(workspace)
    with engine.connect() as connection:
        source = str(
            connection.execute(
                text("SELECT ingest_source_id FROM knowledge.ingest_sources")
            ).scalar_one()
        )
    answer = _race_a_writer(
        engine,
        principal,
        lambda: cli.main([*operator.expect, "backfill", "--source", source]),
        {"conversation": "conv-3", "status": "replied"},
    )
    capsys.readouterr()
    assert isinstance(answer, OverrideAnswer) and answer.outcome is OverrideOutcome.SET
    assert answer.event is not None
    assert _conversation_row(engine, "conv-3")[:3] == ("replied", "override", answer.event.event_id)
    with engine.connect() as connection:
        members = connection.execute(
            text(
                "SELECT count(*) FROM knowledge.communication_status_messages"
                " WHERE conversation_id = 'conv-3'"
            )
        ).scalar_one()
    assert members == 2  # the new member has its row
    _settled(operator)


# ---- restatus, verify and the due set -------------------------------------------------------


def test_restatus_verify_covers_the_overrides(ingested: tuple[Engine, str, Operator]) -> None:
    engine, principal, operator = ingested
    _write(engine, principal, message=_message(engine, 3))
    _write(engine, principal, conversation="conv-1", status="replied", key="k-2")
    code, verify, raw = operator("restatus", "--verify")
    assert (code, verify["counts"]["verify_mismatches"]) == (cli.EXIT_OK, 0)
    assert "Handled by phone." not in raw
    code, rerun, _ = operator("restatus")
    assert (code, rerun["counts"]["keys_checked"]) == (cli.EXIT_OK, 0)
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_conversations"
                " SET newer_activity_since_override = true WHERE conversation_id = 'conv-1'"
            )
        )
    code, planted, _ = operator("restatus", "--verify")
    assert (code, planted["counts"]["verify_mismatches"]) == (cli.EXIT_RUN_INCOMPLETE, 1)
    # A row stripped of its override is due, and restatus restores it.
    target = _message(engine, 3)
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_messages SET status = 'waiting_on_me',"
                " basis = 'inferred', active_override_event_id = NULL,"
                " active_override_recorded_at = NULL WHERE message_id = :m"
            ),
            {"m": target},
        )
    code, dry, _ = operator("restatus", "--dry-run")
    assert dry["counts"]["keys_checked"] == 1
    code, fixed, _ = operator("restatus")
    assert code == cli.EXIT_OK and fixed["counts"]["keys_checked"] >= 1
    assert _row(engine, target)[:2] == ("no_action_needed", "override")


def test_a_conversation_row_stripped_of_its_override_is_due(
    ingested: tuple[Engine, str, Operator],
) -> None:
    """C1 I-3 (R1 `sql_due_conv_clause`): the conversation row's own override is compared."""
    engine, principal, operator = ingested
    _write(engine, principal, conversation="conv-3", status="replied")
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_conversations SET status = 'waiting_on_me',"
                " basis = 'inferred', active_override_event_id = NULL,"
                " active_override_recorded_at = NULL, newer_activity_since_override = false"
                " WHERE conversation_id = 'conv-3'"
            )
        )
    code, dry, _ = operator("restatus", "--dry-run")
    assert (code, dry["counts"]["keys_checked"]) == (cli.EXIT_OK, 1)
    assert operator("restatus")[0] == cli.EXIT_OK
    assert _conversation_row(engine, "conv-3")[:2] == ("replied", "override")


def test_nothing_is_due_after_a_clear(ingested: tuple[Engine, str, Operator]) -> None:
    """C1 I-3 (R1 `sql_active_ignores_action`): a cleared tip is no active override."""
    engine, principal, operator = ingested
    target = _message(engine, 3)
    _write(engine, principal, message=target)
    _write(engine, principal, action=OverrideAction.CLEAR, message=target, key="k-2")
    _write(engine, principal, conversation="conv-3", status="replied", key="k-3")
    _write(engine, principal, action=OverrideAction.CLEAR, conversation="conv-3", key="k-4")
    code, dry, _ = operator("restatus", "--dry-run")
    assert (code, dry["counts"]["keys_checked"]) == (cli.EXIT_OK, 0)


# ---- SQL stage B against the Python reference, with overrides -----------------------------


def _python_final(engine: Engine, automated: frozenset[str]) -> dict[str, str]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT s.message_id, s.conversation_id, s.status, s.basis, s.reasons,"
                " s.evidence_message_ids, s.automation_sensitive, m.message_time,"
                " m.sender_address, c.status, c.basis, c.reasons, c.evidence_message_ids,"
                " c.active_override_event_id"
                " FROM knowledge.communication_status_messages s"
                " JOIN knowledge.communication_messages m USING (principal_id, message_id)"
                " LEFT JOIN knowledge.communication_status_conversations c"
                "  ON c.principal_id = s.principal_id AND c.conversation_id = s.conversation_id"
            )
        ).all()
    groups: dict[str, list[tuple[MessageStatus, Any, str | None]]] = {}
    overrides: dict[str, FinalStatus] = {}
    lone: dict[str, tuple[MessageStatus, Any, str | None]] = {}
    for row in rows:
        stored = MessageStatus(
            row[0],
            row[1],
            MailStatus(row[2]),
            StatusBasis(row[3]),
            tuple(row[4]),
            tuple(row[5]),
            row[6],
        )
        if row[1] is None:
            lone[row[0]] = (stored, row[7], row[8])
            continue
        groups.setdefault(row[1], []).append((stored, row[7], row[8]))
        if row[13] is not None:
            overrides[row[1]] = FinalStatus(
                MailStatus(row[9]), StatusBasis(row[10]), tuple(row[11]), tuple(row[12])
            )
    final: dict[str, str] = {}
    for conversation, members in groups.items():
        whole = finalize_conversation(
            members, automated=automated, override=overrides.get(conversation)
        )
        for stored, _, _ in members:
            final[stored.message_id] = whole.status.value
    for message_id, member in lone.items():
        final[message_id] = finalize_conversation([member], automated=automated).status.value
    return final


def _plant_overrides(engine: Engine, principal: str) -> None:
    # A message override on the automated sender's waiting mail (stage B must not knock it).
    _write(engine, principal, message=_message(engine, 3), status="waiting_on_me", key="o-1")
    # A conversation override over a waiting member.
    _write(engine, principal, conversation="conv-5", status="no_action_needed", key="o-2")
    # A conversation override set and then superseded.
    _write(engine, principal, conversation="conv-9", status="forwarded", key="o-3")
    _write(engine, principal, conversation="conv-9", status="waiting_on_others", key="o-4")
    # A message override on the latest member of a conversation.
    _write(engine, principal, message=_message(engine, 10), status="no_action_needed", key="o-5")
    # A cleared one, and one on the message without a conversation.
    _write(engine, principal, message=_message(engine, 4), status="waiting_on_me", key="o-6")
    _write(engine, principal, action=OverrideAction.CLEAR, message=_message(engine, 4), key="o-7")
    _write(engine, principal, message=_message(engine, 8), status="replied", key="o-8")


@pytest.mark.parametrize("automated", [(), (BOT,), (BOT, ALICE)])
def test_sql_stage_b_equals_python_finalize_with_overrides(
    ingested: tuple[Engine, str, Operator], automated: tuple[str, ...]
) -> None:
    engine, principal, _ = ingested
    _plant_overrides(engine, principal)
    final = _python_final(engine, frozenset(automated))
    assert len(final) == 11
    disagreements = {}
    for status in MailStatus:
        expected = {m for m, value in final.items() if value == status.value}
        got = _sql_filtered(engine, principal, (status.value,), automated)
        if got != expected:
            disagreements[status.value] = (sorted(got - expected), sorted(expected - got))
    assert not disagreements, disagreements
    assert final[_message(engine, 3)] == "waiting_on_me"
    assert final[_message(engine, 5)] == "no_action_needed"
    assert final[_message(engine, 8)] == "replied"
    # The displayed status agrees with both.
    reads = CommunicationsReads(
        unit_of_work=ingest_unit_of_work(engine), automated_senders=automated
    )
    answer = reads.read(principal, ReadRequest(message_ids=tuple(final)[:25]))
    for message in answer.messages:
        assert message.status is not None and message.status.conversation is not None
        assert message.status.conversation.status == final[message.message_id]


# ---- the statement count ----------------------------------------------------------------


def test_a_computed_read_with_overrides_costs_at_most_two_more_statements(
    ingested: tuple[Engine, str, Operator],
) -> None:
    engine, principal, _ = ingested
    _plant_overrides(engine, principal)
    reads = CommunicationsReads(unit_of_work=ingest_unit_of_work(engine), automated_senders=(BOT,))

    def status_statements(seen: list[str]) -> list[str]:
        return [q for q in seen if "communication_status_" in q]

    with _statements(engine) as plain:
        answer = reads.search(principal, SearchRequest(limit=20))
    assert len(status_statements(plain)) == 2
    with _statements(engine) as filtered:
        reads.search(principal, SearchRequest(limit=20, status=("no_action_needed",)))
    assert len(filtered) == len(plain)
    ids = [r.message_id for r in answer.results][:25]
    with _statements(engine) as read:
        reads.read(principal, ReadRequest(message_ids=tuple(ids)))
    assert len(status_statements(read)) == 2


def test_a_member_override_that_decides_its_conversation_is_named_within_the_bound(
    ingested: tuple[Engine, str, Operator],
) -> None:
    """C1 N-2: the conversation part names the deciding member's event, in the same 2 statements."""
    engine, principal, _ = ingested
    target = _message(engine, 3)
    answer = _write(engine, principal, message=target, reason="Handled by phone.")
    assert answer.event is not None
    assert _conversation_row(engine, "conv-3")[1:3] == ("override", None)
    reads = CommunicationsReads(unit_of_work=ingest_unit_of_work(engine))
    with _statements(engine) as seen:
        (message,) = reads.read(principal, ReadRequest(message_ids=(target,))).messages
    assert len([q for q in seen if "communication_status_" in q]) == 2
    conversation = message.status.conversation  # type: ignore[union-attr]
    assert conversation is not None and conversation.basis == "override"
    assert conversation.override is not None
    assert (
        conversation.override.event_id,
        conversation.override.status,
        conversation.override.recorded_at,
        conversation.override.reason,
    ) == (answer.event.event_id, "no_action_needed", answer.event.recorded_at, "Handled by phone.")
    searched = reads.search(principal, SearchRequest(limit=20))
    (hit,) = [r for r in searched.results if r.message_id == target]
    assert hit.status.conversation.override is not None  # type: ignore[union-attr]
    assert hit.status.conversation.override.event_id == answer.event.event_id  # type: ignore[union-attr]
    assert hit.status.conversation.override.reason is None  # type: ignore[union-attr]


# ---- fake parity -----------------------------------------------------------------------------


def _sql_shape(engine: Engine) -> list[tuple[Any, ...]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT m.identity_value, s.status, s.basis, s.reasons,"
                " s.active_override_event_id IS NOT NULL, s.newer_activity_since_override"
                " FROM knowledge.communication_status_messages s"
                " JOIN knowledge.communication_messages m USING (principal_id, message_id)"
            )
        ).all()
    return sorted((r[0], r[1], r[2], list(r[3]), r[4], r[5]) for r in rows)


def test_the_fake_and_postgresql_agree_with_overrides(
    ingested: tuple[Engine, str, Operator],
) -> None:
    engine, principal, _ = ingested
    _plant_overrides(engine, principal)
    sql = _sql_shape(engine)
    for order in itertools.permutations(FILES.items()):
        scene = Scene()
        for name, data in order:
            assert scene.ingest(name, data).counts["snapshots_ingested"] == 1
        CommunicationsRestatus(unit_of_work=unit_of_work_factory(scene.world)).restatus(FAKE_P)
        by_number = {
            int(m.identity_value[11:15]): m.message_id for m in scene.world.messages.values()
        }

        def write(
            key: str,
            *,
            message: str | None = None,
            conversation: str | None = None,
            status: str | None = None,
            action: OverrideAction = OverrideAction.SET,
            world: IngestWorld = scene.world,
        ) -> None:
            with IngestUnitOfWork(world) as unit:
                apply_override(
                    unit,
                    FAKE_P,
                    OverrideRequest(
                        action, message, conversation, status, "Handled by phone.", key
                    ),
                    now=NOW,
                    correlation_id=CORR,
                    issue_id=issue_identifier,
                )

        write("o-1", message=by_number[3], status="waiting_on_me")
        write("o-2", conversation="conv-5", status="no_action_needed")
        write("o-3", conversation="conv-9", status="forwarded")
        write("o-4", conversation="conv-9", status="waiting_on_others")
        write("o-5", message=by_number[10], status="no_action_needed")
        write("o-6", message=by_number[4], status="waiting_on_me")
        write("o-7", message=by_number[4], action=OverrideAction.CLEAR)
        write("o-8", message=by_number[8], status="replied")
        fake = sorted(
            (
                next(
                    m.identity_value
                    for m in scene.world.messages.values()
                    if m.message_id == r.message_id
                ),
                r.status,
                r.basis,
                list(r.reasons),
                r.active_override_event_id is not None,
                r.newer_activity_since_override,
            )
            for r in scene.world.statuses.values()
        )
        assert fake == sql
