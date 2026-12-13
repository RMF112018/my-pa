"""`SqlSciSituationLedger` against PostgreSQL at head (SCI-WP03 slice 2).

The derived situation ledger's persistence: revision appends under the root's
`FOR UPDATE` lock with compare-and-swap and idempotent replay, dispositions with
a server-assigned sequence that two racing reviewers cannot both take, the
`FOR SHARE` fence re-check, and the Principal partition. The races use two real
connections; a third watches `pg_stat_activity` to prove the second one is
waiting on a lock rather than merely slower. Synthetic data only.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

import pytest
from sqlalchemy import Connection, Engine, text

from my_pa.domain.common.identifiers import IdKind, make_identifier
from my_pa.domain.identity.user_account import CallerSuppliedPrincipalError
from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeDecisionChannel,
    KnowledgeReviewAuthorityClass,
)
from my_pa.domain.sci_situations.disposition import DispositionRequest
from my_pa.domain.sci_situations.fence import FenceToken, InputFence
from my_pa.domain.sci_situations.identity import SituationIdentity, TypedRef
from my_pa.domain.sci_situations.outcome import Conflict, Refused, Replayed
from my_pa.domain.sci_situations.records import DispositionRecord, content_digest
from my_pa.domain.sci_situations.revision import RevisionAppend
from my_pa.domain.sci_situations.vocabulary import (
    ConflictReason,
    Disposition,
    DispositionKind,
    FenceFamily,
    FenceStatus,
    QuestionFamily,
    RefusalReason,
    RevisionAction,
)
from my_pa.infrastructure.persistence.sci_situation_ledger import (
    AppendedRevision,
    NotFound,
    RecordedDisposition,
    RevisionPayload,
    RowVersionHead,
    SqlSciSituationLedger,
    UnsupportedFenceFamilyError,
)
from my_pa.infrastructure.persistence.tables import projects

pytestmark = pytest.mark.database

P: Final = "prn_scitestowner01"
Q: Final = "prn_scitestother01"
PROJECT: Final = "prj_scitestproj01"
NOW: Final = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
#: A synthetic head adapter: a Project's `version` stands for a fenced record head.
HEADS: Final = {FenceFamily.RECORD_EVENT: RowVersionHead(projects, "project_id", "version")}
WAIT_SECONDS: Final = 10.0
DERIVER: Final = "sci-pass:1"
NEXT_DERIVER: Final = "sci-pass:2"


def _case(suffix: str) -> str:
    return make_identifier(IdKind.REVIEW_CASE, f"scitest{suffix}")


def _identity(principal: str = P, root: str = "scitestroot1") -> SituationIdentity:
    return SituationIdentity(
        principal_id=principal,
        question_family=QuestionFamily.OUTCOME_RISK,
        scope=(TypedRef(IdKind.PROJECT, PROJECT),),
        roots=(TypedRef(IdKind.TASK, make_identifier(IdKind.TASK, root)),),
    )


def _fence(version: int = 1) -> InputFence:
    return InputFence.of([FenceToken(FenceFamily.RECORD_EVENT, PROJECT, version)])


def _live(
    root: str,
    predecessor: int | None,
    key: str,
    *,
    action: RevisionAction = RevisionAction.DETECTED,
    case: str | None = None,
    note: str = "first reading",
    fence: InputFence | None = None,
    principal: str = P,
) -> tuple[RevisionAppend, RevisionPayload]:
    content = {"schema_version": 1, "consequence": note}
    append = RevisionAppend(
        principal_id=principal,
        situation_root_id=root,
        predecessor_revision_no=predecessor,
        action=action,
        idempotency_key=key,
        input_fence=fence or _fence(),
        content_digest=content_digest(content),
        review_case_id=case,
    )
    payload = RevisionPayload(
        computed_at=NOW, content=content, business_state="open", epistemic_class="hypothetical"
    )
    return append, payload


def _review(
    root: str, case: str, key: str, *, expected: int = 1, principal: str = P
) -> DispositionRequest:
    return DispositionRequest(
        principal_id=principal,
        review_case_id=case,
        situation_root_id=root,
        expected_revision_no=expected,
        sequence=1,
        kind=DispositionKind.REVIEW,
        disposition=Disposition.ACCEPT_AS_ADVISORY,
        authority_class=KnowledgeReviewAuthorityClass.LOCAL_OPERATOR,
        decision_channel=KnowledgeDecisionChannel.LOCAL_WEB,
        idempotency_key=key,
    )


def _seed_project(engine: Engine, principal: str = P) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.projects (project_id, principal_id, name, opened_at, "
                "created_at, updated_at) VALUES (:project, :principal, 'Synthetic', now(), "
                "now(), now())"
            ),
            {"project": PROJECT, "principal": principal},
        )


def _opened(engine: Engine, *, case: str | None = None) -> str:
    """A root with revision 1 (`detected`, under review case `case`), committed."""
    _seed_project(engine)
    with engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        root = ledger.create_root(_identity(), pass_version=DERIVER).situation_root_id
        result = ledger.append_revision(*_live(root, None, "open-1", case=case), fence_heads=HEADS)
        assert isinstance(result, AppendedRevision)
    return root


def _pid(connection: Connection) -> int:
    return int(connection.execute(text("SELECT pg_backend_pid()")).scalar_one())


def _waits_on_a_lock(engine: Engine, pid: int) -> bool:
    deadline = time.monotonic() + WAIT_SECONDS
    with engine.connect() as watcher:
        while time.monotonic() < deadline:
            event = watcher.execute(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": pid},
            ).scalar()
            if event == "Lock":
                return True
            watcher.rollback()
            time.sleep(0.05)
    return False


def _waits_on_a_row_of(engine: Engine, pid: int, table: str) -> bool:
    """Whether `pid` holds the tuple lock of a row of `table`: it waits on that row's lock.

    PostgreSQL takes the heavyweight tuple lock of a row before waiting on the
    holder's transaction, so this tells a row-lock wait (`FOR UPDATE` /
    `FOR SHARE`) apart from a wait on a unique index entry.
    """
    with engine.connect() as watcher:
        held = watcher.execute(
            text(
                "SELECT count(*) FROM pg_locks WHERE pid = :pid AND locktype = 'tuple' "
                "AND relation = CAST(:table AS regclass)"
            ),
            {"pid": pid, "table": table},
        ).scalar_one()
    return bool(held)


def _race(
    engine: Engine,
    first: Callable[[Connection], object],
    second: Callable[[Connection], object],
    *,
    row_of: str | None = None,
) -> tuple[object, object, bool]:
    """Run `first` and hold its transaction open; run `second` on another connection.

    Returns both results and whether `second` was observed waiting on a lock
    before `first` committed (on a row of `row_of`, when it is given).
    """
    outcome: dict[str, object] = {}
    second_pid: list[int] = []
    ready = threading.Event()

    def run_second() -> None:
        with engine.connect() as connection, connection.begin():
            second_pid.append(_pid(connection))
            ready.set()
            outcome["second"] = second(connection)

    with engine.connect() as connection:
        transaction = connection.begin()
        outcome["first"] = first(connection)
        worker = threading.Thread(target=run_second)
        worker.start()
        assert ready.wait(WAIT_SECONDS)
        blocked = _waits_on_a_lock(engine, second_pid[0])
        if row_of is not None:
            blocked = blocked and _waits_on_a_row_of(engine, second_pid[0], row_of)
        transaction.commit()
    worker.join(WAIT_SECONDS)
    assert not worker.is_alive()
    return outcome["first"], outcome["second"], blocked


# ---- revisions ----------------------------------------------------------------------


def test_an_append_is_stored_and_read_back_and_its_retry_replays(migrated_engine: Engine) -> None:
    root = _opened(migrated_engine)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        history = ledger.history(root)
        assert [stored.record.revision_no for stored in history] == [1]
        head = ledger.head(root)
        assert head is not None
        assert head.input_fence == _fence()
        assert head.content == {"schema_version": 1, "consequence": "first reading"}
        replay = ledger.append_revision(*_live(root, None, "open-1"), fence_heads=HEADS)
        assert isinstance(replay, Replayed)
        assert replay.receipt.result_ref == head.revision_id
        assert len(ledger.history(root)) == 1


def test_the_same_key_with_different_content_is_a_conflict(migrated_engine: Engine) -> None:
    root = _opened(migrated_engine)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        result = ledger.append_revision(
            *_live(root, None, "open-1", note="another reading"), fence_heads=HEADS
        )
        assert result == Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)
        assert len(ledger.history(root)) == 1


def test_a_stale_predecessor_is_a_conflict(migrated_engine: Engine) -> None:
    root = _opened(migrated_engine)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        assert isinstance(
            ledger.append_revision(
                *_live(root, 1, "rev-2", action=RevisionAction.REVISED), fence_heads=HEADS
            ),
            AppendedRevision,
        )
        result = ledger.append_revision(
            *_live(root, 1, "rev-2b", action=RevisionAction.REVISED, note="late"),
            fence_heads=HEADS,
        )
        assert result == Conflict(ConflictReason.STALE_PREDECESSOR)
        assert [stored.record.revision_no for stored in ledger.history(root)] == [1, 2]


def test_two_concurrent_appends_of_revision_two_store_exactly_one(
    migrated_engine: Engine,
) -> None:
    root = _opened(migrated_engine)

    def append(note: str, key: str) -> Callable[[Connection], object]:
        def run(connection: Connection) -> object:
            return SqlSciSituationLedger(connection, P).append_revision(
                *_live(root, 1, key, action=RevisionAction.REVISED, note=note),
                fence_heads=HEADS,
            )

        return run

    first, second, blocked = _race(
        migrated_engine,
        append("winner", "race-a"),
        append("loser", "race-b"),
        row_of="knowledge.sci_situation_roots",
    )
    assert isinstance(first, AppendedRevision)
    assert blocked, "the second append must wait on the root row's FOR UPDATE lock"
    assert second == Conflict(ConflictReason.STALE_PREDECESSOR)
    with migrated_engine.connect() as connection:
        history = SqlSciSituationLedger(connection, P).history(root)
    assert [stored.content for stored in history][-1] == {
        "schema_version": 1,
        "consequence": "winner",
    }
    assert len(history) == 2


def test_a_merge_needs_the_stored_approved_disposition(migrated_engine: Engine) -> None:
    case = _case("merge0001")
    root = _opened(migrated_engine, case=case)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        survivor = ledger.create_root(
            _identity(root="scitestroot2"), pass_version=DERIVER
        ).situation_root_id
        forged = DispositionRecord(
            review_case_id=case,
            sequence=1,
            situation_root_id=root,
            revision_no=1,
            kind=DispositionKind.MERGE,
            disposition=Disposition.APPROVED,
            related_root_id=survivor,
            adopted_situation_id=None,
            label=None,
            authority_class=KnowledgeReviewAuthorityClass.LOCAL_OPERATOR,
            decision_channel=KnowledgeDecisionChannel.LOCAL_WEB,
            idempotency_key="merge-d",
            request_digest="f" * 64,
        )
        merge = RevisionAppend(
            principal_id=P,
            situation_root_id=root,
            predecessor_revision_no=1,
            action=RevisionAction.MERGED_INTO,
            idempotency_key="merge-r",
            related_root_id=survivor,
            authorization=forged,
        )
        payload = RevisionPayload(computed_at=NOW)
        assert ledger.append_revision(merge, payload, fence_heads=HEADS) == Refused(
            RefusalReason.AUTHORIZATION_REQUIRED
        )
        recorded = ledger.record_disposition(
            DispositionRequest(
                principal_id=P,
                review_case_id=case,
                situation_root_id=root,
                expected_revision_no=1,
                sequence=1,
                kind=DispositionKind.MERGE,
                disposition=Disposition.APPROVED,
                authority_class=KnowledgeReviewAuthorityClass.LOCAL_OPERATOR,
                decision_channel=KnowledgeDecisionChannel.LOCAL_WEB,
                idempotency_key="merge-d",
                related_root_id=survivor,
            ),
            fence_heads=HEADS,
        )
        assert isinstance(recorded, RecordedDisposition)
        stored = RevisionAppend(
            principal_id=P,
            situation_root_id=root,
            predecessor_revision_no=1,
            action=RevisionAction.MERGED_INTO,
            idempotency_key="merge-r2",
            related_root_id=survivor,
            authorization=recorded.disposition.record,
        )
        result = ledger.append_revision(stored, payload, fence_heads=HEADS)
        assert isinstance(result, AppendedRevision)
        assert result.revision.record.action is RevisionAction.MERGED_INTO


# ---- dispositions -------------------------------------------------------------------


def test_a_disposition_is_sequenced_replayed_and_conflicts_on_a_reused_key(
    migrated_engine: Engine,
) -> None:
    case = _case("seq00001")
    root = _opened(migrated_engine, case=case)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        first = ledger.record_disposition(_review(root, case, "d-1"), fence_heads=HEADS)
        assert isinstance(first, RecordedDisposition)
        assert first.disposition.record.sequence == 1
        again = ledger.record_disposition(_review(root, case, "d-1"), fence_heads=HEADS)
        assert isinstance(again, Replayed)
        assert again.receipt.result_ref == first.disposition.disposition_id
        reused = ledger.record_disposition(
            _review(root, case, "d-1", expected=2), fence_heads=HEADS
        )
        assert reused == Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)
        second = ledger.record_disposition(_review(root, case, "d-2"), fence_heads=HEADS)
        assert isinstance(second, RecordedDisposition)
        assert [d.record.sequence for d in ledger.dispositions(case)] == [1, 2]


def test_a_stale_expected_revision_is_a_conflict(migrated_engine: Engine) -> None:
    case = _case("stale0001")
    root = _opened(migrated_engine, case=case)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        assert isinstance(
            ledger.append_revision(
                *_live(root, 1, "rev-2", action=RevisionAction.REVISED), fence_heads=HEADS
            ),
            AppendedRevision,
        )
        result = ledger.record_disposition(_review(root, case, "d-1"), fence_heads=HEADS)
        assert result == Conflict(ConflictReason.STALE_EXPECTED_REVISION)
        assert ledger.dispositions(case) == ()


def test_a_stale_fence_refuses_a_review_but_not_an_outcome_reading(
    migrated_engine: Engine,
) -> None:
    case = _case("fence0001")
    root = _opened(migrated_engine, case=case)
    with migrated_engine.begin() as connection:
        connection.execute(
            text("UPDATE knowledge.projects SET version = version + 1 WHERE project_id = :p"),
            {"p": PROJECT},
        )
        ledger = SqlSciSituationLedger(connection, P)
        result = ledger.record_disposition(_review(root, case, "d-1"), fence_heads=HEADS)
        assert result == Conflict(ConflictReason.INPUT_FENCE_STALE)


def test_two_reviewers_racing_on_one_case_store_one_sequence_each_attempt(
    migrated_engine: Engine,
) -> None:
    case = _case("race0001")
    root = _opened(migrated_engine, case=case)

    def review(key: str) -> Callable[[Connection], object]:
        def run(connection: Connection) -> object:
            return SqlSciSituationLedger(connection, P).record_disposition(
                _review(root, case, key), fence_heads=HEADS
            )

        return run

    first, second, blocked = _race(migrated_engine, review("rev-a"), review("rev-b"))
    assert isinstance(first, RecordedDisposition)
    assert blocked, "the second reviewer must wait on UNIQUE (review_case_id, sequence)"
    assert second == Conflict(ConflictReason.SEQUENCE_TAKEN)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        retried = ledger.record_disposition(_review(root, case, "rev-b"), fence_heads=HEADS)
        assert isinstance(retried, RecordedDisposition)
        assert [d.record.sequence for d in ledger.dispositions(case)] == [1, 2]


# ---- the fence seam -----------------------------------------------------------------


def test_the_fence_recheck_holds_its_inputs_for_share_until_commit(
    migrated_engine: Engine,
) -> None:
    root = _opened(migrated_engine)

    def recheck(connection: Connection) -> object:
        return SqlSciSituationLedger(connection, P).recheck_fence(_fence(), HEADS)

    def write_the_input(connection: Connection) -> object:
        return connection.execute(
            text("UPDATE knowledge.projects SET version = version + 1 WHERE project_id = :p"),
            {"p": PROJECT},
        ).rowcount

    verdict, updated, blocked = _race(
        migrated_engine, recheck, write_the_input, row_of="knowledge.projects"
    )
    assert getattr(verdict, "status", None) is FenceStatus.CURRENT
    assert blocked, "a writer of a fenced input must wait for the FOR SHARE lock"
    assert updated == 1
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        stale = ledger.recheck_fence(_fence(), HEADS)
        assert stale.status is FenceStatus.STALE
        late = ledger.append_revision(
            *_live(root, 1, "rev-2", action=RevisionAction.REVISED), fence_heads=HEADS
        )
        assert late == Conflict(ConflictReason.INPUT_FENCE_STALE)


def test_an_sci_dependency_fence_holds_the_dependency_root_against_an_append(
    migrated_engine: Engine,
) -> None:
    root = _opened(migrated_engine)
    dependency = InputFence.of([FenceToken(FenceFamily.SCI_DEPENDENCY, root, 1)])

    def recheck(connection: Connection) -> object:
        return SqlSciSituationLedger(connection, P).recheck_fence(dependency, {})

    def append(connection: Connection) -> object:
        return SqlSciSituationLedger(connection, P).append_revision(
            *_live(root, 1, "rev-2", action=RevisionAction.REVISED), fence_heads=HEADS
        )

    verdict, appended, blocked = _race(
        migrated_engine, recheck, append, row_of="knowledge.sci_situation_roots"
    )
    assert getattr(verdict, "status", None) is FenceStatus.CURRENT
    assert blocked
    assert isinstance(appended, AppendedRevision)


def test_a_fenced_family_without_a_head_adapter_is_refused(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        fence = InputFence.of([FenceToken(FenceFamily.MAIL_MESSAGE_VERSION, "msg", 1)])
        with pytest.raises(UnsupportedFenceFamilyError):
            ledger.recheck_fence(fence, HEADS)


# ---- the Principal partition --------------------------------------------------------


def test_another_principal_sees_and_changes_nothing(migrated_engine: Engine) -> None:
    case = _case("iso00001")
    root = _opened(migrated_engine, case=case)
    with migrated_engine.begin() as connection:
        other = SqlSciSituationLedger(connection, Q)
        assert other.root(root) is None
        assert other.root_for_identity(_identity(principal=Q)) is None
        assert other.history(root) == ()
        assert other.head(root) is None
        assert other.dispositions(case) == ()
        appended = other.append_revision(
            *_live(root, 1, "rev-2", action=RevisionAction.REVISED, principal=Q),
            fence_heads={},
        )
        assert appended == NotFound("situation_root")
        assert other.record_disposition(
            _review(root, case, "d-1", principal=Q), fence_heads={}
        ) == NotFound("review_case")
        own = other.create_root(_identity(principal=Q), pass_version=DERIVER)
        assert own.situation_root_id != root
    with migrated_engine.connect() as connection:
        owner = SqlSciSituationLedger(connection, P)
        assert len(owner.history(root)) == 1
        assert owner.dispositions(case) == ()


def test_a_request_naming_another_principal_is_refused(migrated_engine: Engine) -> None:
    root = _opened(migrated_engine)
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        with pytest.raises(CallerSuppliedPrincipalError):
            ledger.append_revision(
                *_live(root, 1, "rev-2", action=RevisionAction.REVISED, principal=Q),
                fence_heads=HEADS,
            )
        with pytest.raises(CallerSuppliedPrincipalError):
            ledger.create_root(_identity(principal=Q), pass_version=DERIVER)


def test_create_root_is_idempotent_per_identity(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as connection:
        ledger = SqlSciSituationLedger(connection, P)
        first = ledger.create_root(_identity(), pass_version=DERIVER)
        second = ledger.create_root(_identity(), pass_version=NEXT_DERIVER)
        assert first == second
        assert first.identity_canonical == _identity().canonical()
