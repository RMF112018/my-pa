"""WP-SUS-2: standup update signals against a live server.

The `database` tier, on a disposable head-migrated clone, with the deterministic
fake embedder of the WP-LMR-1 tests and a scripted fake judge (no runtime needed).
What only a database can show: the whole pass over a real snapshot, transcript,
index and files workspace; that a second pass over the same inputs is a no-op;
that an interrupted pass resumes where it stopped; that a decision is permanent
for its Meeting, item and kind across later runs; the review state machine; that
each Principal sees and decides only its own signals; and the storage rules.

Every row, title, name and transcript line here is synthetic.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, insert, text
from sqlalchemy.exc import IntegrityError

from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError
from my_pa.application.standup_signals import (
    StandupSignalPass,
    StandupSignalSettings,
    _BadAnswer,
    list_payload,
    pack_payload,
    review_payload,
)
from my_pa.bootstrap.gateway import standup_signal_sessions
from my_pa.bootstrap.standup_signals import export_document
from my_pa.contracts.local_model import (
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.meeting.standup_list import NewSnapshot, parse_standup_csv
from my_pa.domain.meeting.standup_notebook import parse_project_map
from my_pa.domain.meeting.standup_signals import (
    ITEM_JUDGE_TASK,
    MAIL_JUDGE_TASK,
    NEW_ITEMS_JUDGE_TASK,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.standup_signals import SqlStandupSignalStore
from my_pa.infrastructure.persistence.standup_snapshots import SqlStandupSnapshotStore
from my_pa.infrastructure.persistence.tables import entities, meeting_transcripts, meetings
from tests.contract.test_meeting_mcp import _insert_partition
from tests.database.test_embedding_chunks import MODEL, fake_vector, sweeper
from tests.database.test_embedding_chunks import FakeModel as FakeEmbedder
from tests.database.test_semantic_search import World as SearchWorld

pytestmark = pytest.mark.database

PRINCIPAL_A: Final = "prn_standupsignalsa01"
PRINCIPAL_B: Final = "prn_standupsignalsb01"
NOW: Final = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
STARTS: Final = datetime(2026, 12, 4, 13, 0, tzinfo=UTC)
LIST: Final = "synthetic-standup-tracking"
FOLDER: Final = "My PA/Meetings/20261204-Synthetic Standup"
NOTEBOOK_PATH: Final = "My PA/Notebooks/Annotated/20261204/synthetic-standup.transcription.md"
HEADER: Final = (
    "ItemKey,Title,Team Member,Project,Status,Due Date,Latest Update,"
    "Blocker / Help Needed,Raised Date,Closed Date,Completion Requested By,"
    "Completion Requested On,Completion Approved By,Source,Modified\r\n"
)
ROWS: Final = (
    "K-1,Pump room ATP,Jo Sample,North,Open,,11/27: drafting,,2026-11-20,,,,,Synthetic,"
    "2026-11-27T10:00:00Z\r\n"
    "K-2,Fence permit,Avery Example,TBD,Open,,,,2026-11-20,,,,,Synthetic,2026-11-27T10:00:00Z\r\n"
    "K-3,Crane date,Avery Example,North,Open,,,,2026-11-20,,,,,Synthetic,2026-11-27T10:00:00Z\r\n"
    "K-5,Site lighting,Jo Sample,North,Open,,,,2026-11-20,,,,,Synthetic,2026-11-27T10:00:00Z\r\n"
)
EARLIER: Final = (HEADER + ROWS.replace("11/27: drafting", "11/20: scoping")).encode()
LATER: Final = (
    HEADER + ROWS + "K-4,Old item,Jo Sample,North,Closed,,,,2026-11-01,2026-12-01,,,,Synthetic,"
    "2026-12-04T10:00:00Z\r\n"
).encode()
TRANSCRIPT: Final = (
    "[00:00:05] Avery Example: Morning everyone.\n"
    "[00:00:20] Jo Sample: The pump room ATP went to the owner yesterday.\n"
    "[00:00:40] Avery Example: Thanks, next.\n"
)
NOTEBOOK: Final = (
    "# Standup — handwritten transcription\n\n"
    "## Page 1 — Avery Example\n\n### Daily objectives\n\n"
    "- Row 01 · `K-3`: (checkbox only) | BLOCKED: no | DONE: yes | CANCEL: no "
    "| Confidence: high\n"
    "- Row 02 · ALPHA: Fence permit to city | BLOCKED: no | DONE: no | CANCEL: no "
    "| Confidence: high\n"
    "- Row 03 · Call the glazier about the mockup | BLOCKED: no | DONE: no | CANCEL: no "
    "| Confidence: high\n\n### Notes\n\n"
    "- Row 01 · Owner liked the mockup | BLOCKED: no | DONE: no | CANCEL: no\n"
)
_SECONDS: Final = re.compile(r"= seconds (\d+)-(\d+)")


class FakeJudge(FakeEmbedder):
    """The fake embedder plus a scripted judge that only ever quotes what it was shown."""

    def __init__(self) -> None:
        super().__init__()
        self.tasks: Counter[str] = Counter()
        self.fail: Callable[[JudgeRequest], None] | None = None
        self.fresh = True

    def available(self, *, fresh: bool = False) -> bool:
        self.probes += 1
        return self.fresh if fresh else self.up

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.tasks[request.task] += 1
        if self.fail is not None:
            self.fail(request)
        output: dict[str, object]
        if request.task == ITEM_JUDGE_TASK:
            shown = _SECONDS.search(request.user)
            if "Item K-1:" in request.user and shown is not None:
                output = {
                    "mentioned": True,
                    "status_hint": "pending_completion_review",
                    "update_text": "ATP sent to the owner",
                    "blocker": None,
                    "quote_start_seconds": int(shown.group(1)),
                    "quote_end_seconds": int(shown.group(2)),
                    "confidence": "high",
                }
            else:
                output = {"mentioned": False}
        elif request.task == MAIL_JUDGE_TASK:
            output = {"relevant": False}
        else:
            assert request.task == NEW_ITEMS_JUDGE_TASK
            output = {"items": []}
        return JudgeResult(output, "judge:test", request.prompt_version, "t", 1, False)


class _CountingIndex:
    """The index, counting each method called on it (the batched-read guard)."""

    def __init__(self, inner: SqlChunkRepository, calls: Counter[str]) -> None:
        self._inner, self._calls = inner, calls

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        found = getattr(self._inner, name)

        def counted(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            self._calls[name] += 1
            return found(*args, **kwargs)

        return counted


@dataclass
class World:
    engine: Engine
    root: Path
    model: FakeJudge
    meeting_id: str
    index_calls: Counter[str] = field(default_factory=Counter)
    ticks: int = 0

    def sessions(self) -> Callable[[], AbstractContextManager[Any]]:
        calls = self.index_calls

        @contextmanager
        def session() -> Iterator[Any]:
            with self.engine.begin() as connection:

                class _Session:
                    store = SqlStandupSignalStore(connection)
                    index = _CountingIndex(SqlChunkRepository(connection), calls)

                yield _Session()

        return session

    def standup_pass(
        self,
        *,
        judge_model: str = "judge:test",
        max_items: int = 40,
        match_threshold: float = 0.6,
    ) -> Any:  # noqa: ANN401
        files = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)

        def stores(workspace: str) -> FilesystemFileWorkspaceStore:
            if workspace != "mcp":
                raise LookupError(workspace)
            return files

        return StandupSignalPass(
            sessions=self.sessions(),
            files=stores,
            model=self.model,
            embed_model=MODEL,
            judge_model=judge_model,
            settings=StandupSignalSettings(
                workspace_id="mcp",
                notebook_prefix="My PA/Notebooks/Annotated",
                vocabulary=parse_project_map("North=ALPHA|north wing;South=BETA|south"),
                series_ids=(),
                max_items=max_items,
                match_threshold=match_threshold,
            ),
            clock=self.tick,
        )

    def tick(self) -> datetime:
        """`NOW`, a microsecond later at every call: runs are ordered by when they completed."""
        self.ticks += 1
        return NOW + timedelta(microseconds=self.ticks)

    def reads(self) -> Callable[[], AbstractContextManager[SqlStandupSignalStore]]:
        return standup_signal_sessions(self.engine)


def _meeting(engine: Engine, principal: str, starts: datetime = STARTS) -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=principal,
                title="Synthetic Standup",
                start_at=starts,
                timezone_name="UTC",
                status="scheduled",
                version=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        connection.execute(
            insert(meeting_transcripts).values(
                transcript_id=issue_identifier(IdKind.MEETING_TRANSCRIPT),
                principal_id=principal,
                meeting_id=meeting_id,
                version_number=1,
                is_current=True,
                workspace_id="mcp",
                path=f"{FOLDER}/transcript.md",
                sha256=hashlib.sha256(TRANSCRIPT.encode()).hexdigest(),
                size_bytes=len(TRANSCRIPT),
                format="timestamped_md_v1",
                utterance_count=3,
                last_offset_seconds=40,
                character_count=len(TRANSCRIPT),
                content_text=TRANSCRIPT,
                attached_by=principal,
                attached_at=NOW,
            )
        )
    return meeting_id


def _snapshot(engine: Engine, principal: str, data: bytes, on: date, meeting: str | None) -> str:
    with engine.begin() as connection:
        snapshot_id = SqlStandupSnapshotStore(connection).record(
            principal,
            NewSnapshot(
                list_name=LIST,
                sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
                workspace_id="mcp",
                path=f"{FOLDER}/{LIST}-{on:%Y%m%d}.csv",
                meeting_id=meeting,
                meeting_link=None if meeting is None else "transcript_folder",
                as_of_date=on,
                exported_at=datetime(on.year, on.month, on.day, 15, tzinfo=UTC),
                ingested_at=NOW,
                parsed=parse_standup_csv(data),
            ),
        )
    assert snapshot_id is not None
    return snapshot_id


@pytest.fixture
def world(migrated_engine: Engine, tmp_path: Path) -> World:
    meeting_id = _meeting(migrated_engine, PRINCIPAL_A)
    _snapshot(migrated_engine, PRINCIPAL_A, EARLIER, date(2026, 11, 27), None)
    _snapshot(migrated_engine, PRINCIPAL_A, LATER, date(2026, 12, 4), meeting_id)
    notebook = tmp_path / "workspace" / NOTEBOOK_PATH
    notebook.parent.mkdir(parents=True)
    notebook.write_text(NOTEBOOK, encoding="utf-8")
    model = FakeJudge()
    sweeper(migrated_engine, model).sweep(PRINCIPAL_A)
    return World(migrated_engine, tmp_path / "workspace", model, meeting_id)


def _signals(world: World, principal: str = PRINCIPAL_A, **filters: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    page = list_payload(world.reads(), principal, limit=50, **filters)
    return list(page["signals"])  # type: ignore[call-overload]


def _by(signals: list[dict[str, Any]]) -> dict[tuple[str | None, str], dict[str, Any]]:
    return {(s["item_key"], s["signal_kind"]): s for s in signals}


def test_one_pass_drafts_the_pack_from_notebook_transcript_and_prior(world: World) -> None:
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["runs_completed"] == 1
    assert report.counts["notebooks_read"] == 1
    assert report.counts["transcript_mentions"] == 1
    assert world.model.tasks[ITEM_JUDGE_TASK] >= 1
    signals = _by(_signals(world))
    k1 = signals[("K-1", "item_update")]
    assert k1["suggested_status"] == "pending_completion_review"
    assert k1["draft_update"] == "12/04: ATP sent to the owner"
    assert k1["confidence"] == "judge_high"
    kinds = [entry["kind"] for entry in k1["evidence"]]
    assert "transcript_span" in kinds and "prior_update" in kinds
    k3 = signals[("K-3", "item_update")]
    assert (k3["suggested_status"], k3["confidence"]) == ("closed", "notebook_confirmed")
    # A handwritten title matched to the item is a judgement, not a confirmation.
    assert signals[("K-2", "item_update")]["confidence"] == "notebook_title_match"
    suggestion = signals[("K-2", "project_suggestion")]
    assert (suggestion["project_suggestion"], suggestion["confidence"]) == (
        "North",
        "notebook_title_match",
    )
    # A Notes row that is not an action item is a note, never a draft.
    assert report.counts["notes_rows_skipped"] == 1
    assert ("K-5", "unaddressed") in signals
    assert not any(key == "K-4" for key, _ in signals)  # a closed item is never read
    (new,) = [s for (key, kind), s in signals.items() if kind == "new_item"]
    assert new["item_key"] is None
    row = new["draft_row"]
    assert row["title"] == "Call the glazier about the mockup"
    assert row["team_member"] == "Avery Example" and row["status"] == "Open"
    assert (row["raised_date"], row["due_date"]) == ("2026-12-04", "2026-12-11")
    # The pack shows the same, compactly.
    pack = pack_payload(world.reads(), PRINCIPAL_A)
    assert pack["meeting"]["meeting_id"] == world.meeting_id  # type: ignore[index]
    assert [entry["item_key"] for entry in pack["items"]] == ["K-1", "K-2", "K-3"]  # type: ignore[union-attr]
    assert [entry["item_key"] for entry in pack["unaddressed"]] == ["K-5"]  # type: ignore[union-attr]
    assert len(pack["new_items"]) == 1  # type: ignore[arg-type]
    first = pack_payload(world.reads(), PRINCIPAL_A, limit=2)
    assert len(first["items"]) == 2 and first["next_cursor"] is not None  # type: ignore[arg-type]
    rest = pack_payload(world.reads(), PRINCIPAL_A, limit=10, cursor=first["next_cursor"])  # type: ignore[arg-type]
    assert rest["next_cursor"] is None
    assert len(rest["items"]) + len(rest["new_items"]) + len(rest["unaddressed"]) == 3  # type: ignore[arg-type]
    only_jo = pack_payload(world.reads(), PRINCIPAL_A, team_member="jo sample")
    assert [entry["item_key"] for entry in only_jo["items"]] == ["K-1"]  # type: ignore[union-attr]
    # A first name alone is the same person; a different given name is not.
    only_avery = pack_payload(world.reads(), PRINCIPAL_A, team_member="Avery")
    assert [entry["item_key"] for entry in only_avery["items"]] == ["K-2", "K-3"]  # type: ignore[union-attr]
    assert pack_payload(world.reads(), PRINCIPAL_A, team_member="Ave")["items"] == []


def test_a_second_pass_over_the_same_inputs_does_nothing(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    calls = sum(world.model.tasks.values())
    before = _signals(world)
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts.get("standups_current") == 1
    assert "runs_opened" not in report.counts
    assert sum(world.model.tasks.values()) == calls
    assert _signals(world) == before


def test_a_pass_whose_standups_are_all_current_never_touches_the_model(world: World) -> None:
    """Idle passes make no model call and no probe (owner, 2026-12-21: no useless loads)."""
    world.standup_pass().sweep(PRINCIPAL_A)
    world.model.probes = 0
    world.model.up = False  # an asleep model is not even noticed when nothing needs it
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts.get("standups_current") == 1
    assert "skipped_unavailable" not in report.counts
    assert world.model.probes == 0


def test_an_interrupted_pass_resumes_where_it_stopped(world: World) -> None:
    def outage(request: JudgeRequest) -> None:
        if world.model.tasks[ITEM_JUDGE_TASK] >= 2:
            raise LocalModelUnavailable

    world.model.fail = outage
    world.model.fresh = False
    first = world.standup_pass().sweep(PRINCIPAL_A)
    assert first.counts["model_unavailable"] == 1
    assert "runs_completed" not in first.counts
    done_before = first.counts["items_read"]
    world.model.fail, world.model.fresh = None, True
    world.model.tasks.clear()
    second = world.standup_pass().sweep(PRINCIPAL_A)
    assert second.counts["runs_resumed"] == 1 and second.counts["runs_completed"] == 1
    assert second.counts["items_read"] == 4 - done_before
    assert ("K-1", "item_update") in _by(_signals(world))


def test_a_unit_the_judge_keeps_garbling_finishes_after_three_attempts(world: World) -> None:
    def garble(request: JudgeRequest) -> None:
        if "Item K-1:" in request.user:
            raise LocalModelBadOutput

    world.model.fail = garble
    counts: Counter[str] = Counter()
    for _ in range(3):
        counts.update(world.standup_pass().sweep(PRINCIPAL_A).counts)
    assert counts["items_retry"] == 2 and counts["runs_left_open"] == 2
    assert counts["judge_gave_up"] == 1
    assert counts["runs_completed"] == 1
    # A judge that gave up is no evidence the item went unaddressed: no signal at all.
    assert not any(key == "K-1" for key, _ in _by(_signals(world)))


def test_the_budget_stops_a_pass_and_the_next_one_continues(world: World) -> None:
    first = world.standup_pass(max_items=2).sweep(PRINCIPAL_A)
    assert first.counts["budget_exhausted"] == 1 and first.counts["items_read"] == 2
    second = world.standup_pass(max_items=40).sweep(PRINCIPAL_A)
    assert second.counts["items_read"] == 2 and second.counts["runs_completed"] == 1


def test_the_review_state_machine(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    signals = _by(_signals(world))
    k1 = signals[("K-1", "item_update")]
    k5 = signals[("K-5", "unaddressed")]

    def review(*reviews: dict[str, object], principal: str = PRINCIPAL_A) -> list[Any]:
        answer = review_payload(world.reads(), principal, reviews, origin="client", at=NOW)
        return [entry["outcome"] for entry in answer["reviews"]]  # type: ignore[attr-defined]

    apply = {"signal_id": k1["signal_id"], "decision": "apply", "expected_version": 1}
    dismiss_stale = {"signal_id": k5["signal_id"], "decision": "dismiss", "expected_version": 7}
    assert review(apply, dismiss_stale, principal=PRINCIPAL_B) == ["not_found", "not_found"]
    assert review(apply, dismiss_stale) == ["applied", "stale"]
    assert review(apply) == ["unchanged"]
    assert review({**apply, "decision": "dismiss", "expected_version": 2}) == ["already_decided"]
    assert review({**dismiss_stale, "expected_version": 1}) == ["dismissed"]
    decided = _by(_signals(world, state=None))
    assert decided[("K-1", "item_update")]["state"] == "applied"
    assert decided[("K-1", "item_update")]["version"] == 2
    assert decided[("K-1", "item_update")]["reviewed_at"] is not None
    assert ("K-1", "item_update") not in _by(_signals(world))  # the default lists `new` only


def test_a_decision_is_permanent_across_later_runs(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    k1 = _by(_signals(world))[("K-1", "item_update")]
    review_payload(
        world.reads(),
        PRINCIPAL_A,
        [{"signal_id": k1["signal_id"], "decision": "dismiss", "expected_version": 1}],
        origin="client",
        at=NOW,
    )
    # A new judge model is a new run over the same standup.
    report = world.standup_pass(judge_model="judge:other").sweep(PRINCIPAL_A)
    assert report.counts["runs_opened"] == 1
    assert report.counts["signals_kept_decided"] == 1
    every = _signals(world, state=None)
    k1_rows = [s for s in every if (s["item_key"], s["signal_kind"]) == ("K-1", "item_update")]
    assert [s["state"] for s in k1_rows] == ["dismissed"]
    # The first run's undecided signals were superseded, not duplicated.
    assert len([s for s in every if s["item_key"] == "K-5"]) == 1
    pack = pack_payload(world.reads(), PRINCIPAL_A)
    assert "K-1" not in [entry["item_key"] for entry in pack["items"]]  # type: ignore[union-attr]


def test_each_principal_sees_only_its_own_signals(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    assert world.standup_pass().sweep(PRINCIPAL_B).counts.get("standups_seen", 0) == 0
    empty = pack_payload(world.reads(), PRINCIPAL_B)
    assert empty["run"] is None and empty["items"] == []
    with pytest.raises(NotFoundError):
        pack_payload(world.reads(), PRINCIPAL_B, meeting_id=world.meeting_id)
    assert list_payload(world.reads(), PRINCIPAL_B)["signals"] == []


def test_the_storage_rules_refuse_what_the_pass_never_writes(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    (signal,) = [s for s in _signals(world) if s["signal_kind"] == "unaddressed"]
    insert_signal = (
        "INSERT INTO knowledge.standup_signals (signal_id, principal_id, run_id, meeting_id, "
        "snapshot_id, subject_key, item_key, signal_kind, confidence, evidence, state, version, "
        "created_at, updated_at) VALUES (:id, :p, :run, :meeting, :snapshot, :subject, :item, "
        ":kind, :confidence, CAST(:evidence AS jsonb), 'new', 1, now(), now())"
    )
    good = {
        "p": PRINCIPAL_A,
        "run": signal["run_id"],
        "meeting": signal["meeting_id"],
        "snapshot": signal["snapshot_id"],
        "subject": "K-9",
        "item": "K-9",
        "kind": "unaddressed",
        "confidence": "judge_low",
        "evidence": "[]",
    }
    for change, rule in (
        ({"kind": "done"}, "a_standup_signal_kind_is_known"),
        ({"confidence": "sure"}, "a_standup_signal_confidence_is_known"),
        ({"evidence": '{"a": 1}'}, "a_standup_signal_evidence_is_a_bounded_list"),
        ({"evidence": "[" + ",".join(["{}"] * 7) + "]"}, "a_standup_signal_evidence_is_a_bounded"),
        ({"item": "K-8"}, "a_standup_signal_item_is_its_subject"),
        ({"kind": "new_item"}, "a_standup_signal_carries_what_its_kind_needs"),
        ({"p": PRINCIPAL_B}, "a_standup_signal_belongs_to_a_run_of_its_principal"),
        ({"subject": "K-5", "item": "K-5"}, "one_standup_signal_per_run_subject_and_kind"),
    ):
        with pytest.raises(IntegrityError, match=rule), world.engine.begin() as connection:
            connection.execute(
                text(insert_signal),
                {**good, **change, "id": issue_identifier(IdKind.STANDUP_SIGNAL)},
            )
    with world.engine.begin() as connection:
        connection.execute(
            text(insert_signal), {**good, "id": issue_identifier(IdKind.STANDUP_SIGNAL)}
        )


def test_the_index_only_vectors_reach_the_judge_never_other_text(world: World) -> None:
    """The fake embedder saw only indexed source text (and no query): the pass embeds nothing."""
    world.model.texts.clear()
    world.standup_pass().sweep(PRINCIPAL_A)
    assert world.model.texts == []
    assert fake_vector("x")  # the deterministic embedder the index was built with


@pytest.fixture
def search_world(disposable_database: str) -> Iterator[SearchWorld]:
    """The WP-LMR-2 search world: a partitioned Principal and the production service."""
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    try:
        with engine.begin() as connection:
            mine = _insert_partition(connection).principal.principal_id
        yield SearchWorld(engine, audit_engine, mine, FakeEmbedder())
    finally:
        engine.dispose()
        audit_engine.dispose()


def test_a_caller_without_the_pack_read_never_reaches_a_standup_item_in_search(
    search_world: SearchWorld,
) -> None:
    """`standup_item` is searchable only with `standup_signals.pack` granted."""
    _snapshot(search_world.engine, search_world.mine, LATER, date(2026, 12, 4), None)
    sweeper(search_world.engine, search_world.model).sweep(search_world.mine)
    search = (Capability.KNOWLEDGE_SEMANTIC_SEARCH, Purpose.SEMANTIC_SEARCH_READ)
    query = {"query": "Pump room ATP\n\n11/27: drafting", "limit": 5}

    tasks_only = search_world.ok(
        query, grants=frozenset({search, (Capability.TASKS_READ, Purpose.TASK_READ)})
    )
    assert "standup_item" not in tasks_only["searched_kinds"]
    assert {"source_kind": "standup_item", "reason": "not_granted"} in tasks_only["excluded_kinds"]
    assert all(hit["source_kind"] != "standup_item" for hit in tasks_only["hits"])

    pack = (Capability.STANDUP_SIGNALS_PACK, Purpose.STANDUP_SIGNALS_READ)
    reader = search_world.ok(query, grants=frozenset({search, pack}))
    assert reader["searched_kinds"] == ["standup_item"]
    assert reader["hits"][0]["source_id"] == f"{LIST}:K-1"
    local = search_world.ok({**query, "source_kinds": ["standup_item"]})
    assert local["hits"][0]["source_id"] == f"{LIST}:K-1"


def test_a_second_decision_for_the_same_meeting_item_and_kind_is_refused(world: World) -> None:
    """The partial UNIQUE index alone, without the pass's own skip: decisions are permanent."""
    world.standup_pass().sweep(PRINCIPAL_A)
    world.standup_pass(judge_model="judge:other").sweep(PRINCIPAL_A)
    rows = [
        s
        for s in _signals(world, state=None)
        if (s["item_key"], s["signal_kind"]) == ("K-5", "unaddressed")
    ]
    (current,) = rows
    with world.engine.begin() as connection:
        older = connection.execute(
            text(
                "SELECT run_id FROM knowledge.standup_signal_runs WHERE principal_id = :p "
                "AND run_id <> :run"
            ),
            {"p": PRINCIPAL_A, "run": current["run_id"]},
        ).scalar_one()
    decide = (
        "INSERT INTO knowledge.standup_signals (signal_id, principal_id, run_id, meeting_id, "
        "snapshot_id, subject_key, item_key, signal_kind, confidence, evidence, state, version, "
        "created_at, updated_at, reviewed_at, reviewed_origin) VALUES (:id, :p, :run, :meeting, "
        ":snapshot, 'K-5', 'K-5', 'unaddressed', 'judge_low', '[]'::jsonb, 'dismissed', 2, "
        "now(), now(), now(), 'client')"
    )
    values = {
        "p": PRINCIPAL_A,
        "meeting": current["meeting_id"],
        "snapshot": current["snapshot_id"],
    }
    with world.engine.begin() as connection:
        connection.execute(
            text(decide), {**values, "id": issue_identifier(IdKind.STANDUP_SIGNAL), "run": older}
        )
    with (
        pytest.raises(IntegrityError, match="one_standup_decision_per_meeting_subject_and_kind"),
        world.engine.begin() as connection,
    ):
        connection.execute(
            text(
                "UPDATE knowledge.standup_signals SET state = 'applied', version = 2, "
                "reviewed_at = now(), reviewed_origin = 'client' WHERE signal_id = :id"
            ),
            {"id": current["signal_id"]},
        )


def test_a_mail_judge_that_gives_up_keeps_the_transcript_judgement(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = StandupSignalPass._mail

    def failing(self: StandupSignalPass, standup: Any, item: Any, *rest: Any) -> Any:  # noqa: ANN401
        if item.item_key == "K-1":
            raise _BadAnswer
        return original(self, standup, item, *rest)

    monkeypatch.setattr(StandupSignalPass, "_mail", failing)
    counts: Counter[str] = Counter()
    for _ in range(3):
        counts.update(world.standup_pass().sweep(PRINCIPAL_A).counts)
    assert counts["judge_gave_up"] == 1 and counts["runs_completed"] == 1
    k1 = _by(_signals(world))[("K-1", "item_update")]
    assert k1["draft_update"] == "12/04: ATP sent to the owner"


def _runs(world: World) -> int:
    with world.engine.begin() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM knowledge.standup_signal_runs WHERE principal_id = :p"),
                {"p": PRINCIPAL_A},
            ).scalar_one()
        )


def _drop_chunks(world: World, kind: str, source_id: str | None = None) -> None:
    with world.engine.begin() as connection:
        connection.execute(
            text(
                "DELETE FROM knowledge.embedding_chunks WHERE principal_id = :p "
                "AND source_kind = :kind AND (CAST(:id AS text) IS NULL OR source_id = :id)"
            ),
            {"p": PRINCIPAL_A, "kind": kind, "id": source_id},
        )


def test_no_run_opens_until_the_index_has_embedded_the_standup(world: World) -> None:
    """A half-built index never yields a run, so never a permanent false `unaddressed`."""
    _drop_chunks(world, "standup_item", f"{LIST}:K-5")
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["skipped_not_indexed"] == 1 and "runs_opened" not in report.counts
    assert _runs(world) == 0
    sweeper(world.engine, world.model).sweep(PRINCIPAL_A)
    _drop_chunks(world, "meeting_transcript")
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["skipped_not_indexed"] == 1 and _runs(world) == 0
    sweeper(world.engine, world.model).sweep(PRINCIPAL_A)
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["runs_completed"] == 1
    assert ("K-1", "item_update") in _by(_signals(world))


def test_a_notebook_that_cannot_be_read_skips_the_standup(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: FilesystemFileWorkspaceStore, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        raise OSError("synthetic read failure")

    monkeypatch.setattr(FilesystemFileWorkspaceStore, "list_directory", broken)
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["notebook_read_failed"] == 1
    assert "runs_opened" not in report.counts and _runs(world) == 0


PERSON_PAGES_NOTEBOOK: Final = (
    "# Standup \u2014 Handwritten notes \u2014 2026-12-04\n\n"
    "## Avery Example \u2014 page 3\n\n"
    "- 01 \u00b7 `K-3` \u00b7 Crane date \u00b7 **DONE \u2713**\n"
    "- 02 \u00b7 `K-2` \u00b7 Fence permit: Permit filed 12/3\n"
    "- 03: Call the glazier about the mockup\n"
)


def test_the_person_page_layout_confirms_marks_and_keeps_only_the_handwriting(
    world: World,
) -> None:
    (world.root / NOTEBOOK_PATH).write_text(PERSON_PAGES_NOTEBOOK, encoding="utf-8")
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["runs_completed"] == 1
    assert "notebook_no_rows" not in report.counts
    signals = _by(_signals(world))
    done = signals[("K-3", "item_update")]
    assert (done["suggested_status"], done["confidence"]) == ("closed", "notebook_confirmed")
    # The printed title is context: only the handwriting after it is the ink.
    ink = signals[("K-2", "item_update")]
    assert ink["draft_update"].endswith("Permit filed 12/3")
    assert "Fence permit" not in ink["draft_update"]
    (new,) = [s for (key, kind), s in signals.items() if kind == "new_item"]
    assert new["draft_row"]["title"] == "Call the glazier about the mockup"


def test_a_notebook_that_yields_no_row_is_counted_never_silent(world: World) -> None:
    (world.root / NOTEBOOK_PATH).write_text(
        "# Standup\n\nA layout nobody parses.\n", encoding="utf-8"
    )
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["notebook_no_rows"] == 1
    assert report.counts["runs_completed"] == 1


def test_an_absent_notebook_is_no_notebook(world: World) -> None:
    (world.root / NOTEBOOK_PATH).unlink()
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert "notebooks_read" not in report.counts and "notebook_read_failed" not in report.counts
    assert report.counts["runs_completed"] == 1
    assert ("K-1", "item_update") in _by(_signals(world))


def test_the_pack_keeps_serving_the_last_complete_run_while_a_new_one_runs(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    before = pack_payload(world.reads(), PRINCIPAL_A)
    first_run = before["run"]["run_id"]  # type: ignore[index]
    k1 = _by(_signals(world))[("K-1", "item_update")]
    report = world.standup_pass(judge_model="judge:other", max_items=1).sweep(PRINCIPAL_A)
    assert report.counts["runs_opened"] == 1 and "runs_completed" not in report.counts
    during = pack_payload(world.reads(), PRINCIPAL_A)
    assert during == before
    # Decided while the new run is in flight (after it already drafted K-1 again).
    review_payload(
        world.reads(),
        PRINCIPAL_A,
        [{"signal_id": k1["signal_id"], "decision": "dismiss", "expected_version": 1}],
        origin="client",
        at=NOW,
    )
    world.standup_pass(judge_model="judge:other").sweep(PRINCIPAL_A)
    after = pack_payload(world.reads(), PRINCIPAL_A)
    assert after["run"]["run_id"] != first_run and after["run"]["complete"]  # type: ignore[index]
    undecided = _signals(world)
    assert {signal["run_id"] for signal in undecided} == {after["run"]["run_id"]}  # type: ignore[index]
    assert ("K-1", "item_update") not in _by(undecided)
    assert "K-1" not in [entry["item_key"] for entry in after["items"]]  # type: ignore[union-attr]
    assert [entry["item_key"] for entry in after["unaddressed"]] == ["K-5"]  # type: ignore[union-attr]


def _shown(page: dict[str, Any]) -> list[str]:
    return [
        str(entry.get("item_key") or entry["signal_id"])
        for section in ("items", "new_items", "unaddressed")
        for entry in page[section]
    ]


def test_paging_survives_reviews_and_refuses_a_superseded_run(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    everything = _shown(pack_payload(world.reads(), PRINCIPAL_A, limit=100))
    first = pack_payload(world.reads(), PRINCIPAL_A, limit=2)
    review_payload(
        world.reads(),
        PRINCIPAL_A,
        [
            {"signal_id": entry["signal_id"], "decision": "apply", "expected_version": 1}
            for entry in first["items"]  # type: ignore[attr-defined]
        ],
        origin="client",
        at=NOW,
    )
    rest = pack_payload(world.reads(), PRINCIPAL_A, limit=100, cursor=first["next_cursor"])  # type: ignore[arg-type]
    assert _shown(first) + _shown(rest) == everything
    world.standup_pass(judge_model="judge:other").sweep(PRINCIPAL_A)
    with pytest.raises(ConflictError):
        pack_payload(world.reads(), PRINCIPAL_A, cursor=first["next_cursor"])  # type: ignore[arg-type]
    with pytest.raises(InvalidRequestError):
        pack_payload(world.reads(), PRINCIPAL_A, cursor="o2")


def test_the_index_is_read_a_bounded_number_of_times_per_standup(world: World) -> None:
    """One batched read per kind per standup, whatever the number of items."""
    world.index_calls.clear()
    world.standup_pass().sweep(PRINCIPAL_A)
    four = dict(world.index_calls)
    more = (
        HEADER
        + ROWS
        + "".join(
            f"K-{n},Extra item {n},Jo Sample,North,Open,,,,2026-11-20,,,,,Synthetic,"
            "2026-12-04T10:00:00Z\r\n"
            for n in range(10, 30)
        )
    )
    _snapshot(world.engine, PRINCIPAL_A, more.encode(), date(2026, 12, 5), world.meeting_id)
    sweeper(world.engine, world.model).sweep(PRINCIPAL_A)
    world.index_calls.clear()
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert report.counts["items_read"] == 24 and report.counts["runs_completed"] == 1
    assert dict(world.index_calls) == four
    assert sum(four.values()) <= 5


def test_one_failing_standup_never_starves_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = _meeting(world.engine, PRINCIPAL_A, datetime(2026, 12, 3, 13, 0, tzinfo=UTC))
    other = LATER.replace(b"2026-12-04T10:00:00Z", b"2026-12-03T10:00:00Z")
    _snapshot(world.engine, PRINCIPAL_A, other, date(2026, 12, 3), earlier)
    sweeper(world.engine, world.model).sweep(PRINCIPAL_A)
    original = StandupSignalPass._standup
    seen: list[str] = []

    def first_fails(self: StandupSignalPass, principal: str, meeting: Any, *rest: Any) -> None:  # noqa: ANN401
        seen.append(meeting.meeting_id)
        if len(seen) == 1:
            raise RuntimeError("synthetic")
        original(self, principal, meeting, *rest)

    monkeypatch.setattr(StandupSignalPass, "_standup", first_fails)
    report = world.standup_pass().sweep(PRINCIPAL_A)
    assert seen == [world.meeting_id, earlier]
    assert report.counts["standup_failed"] == 1 and report.counts["runs_completed"] == 1


def test_the_export_carries_every_state_of_the_run(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    k5 = _by(_signals(world))[("K-5", "unaddressed")]
    review_payload(
        world.reads(),
        PRINCIPAL_A,
        [{"signal_id": k5["signal_id"], "decision": "dismiss", "expected_version": 1}],
        origin="client",
        at=NOW,
    )
    with world.reads()() as store:
        document = export_document(store, PRINCIPAL_A, None)
    assert document is not None
    states = {(s["item_key"], s["signal_kind"]): s["state"] for s in document["signals"]}  # type: ignore[attr-defined]
    assert states[("K-5", "unaddressed")] == "dismissed"
    assert states[("K-1", "item_update")] == "new"


def test_a_standup_without_a_run_answers_only_its_id(world: World) -> None:
    pack = pack_payload(world.reads(), PRINCIPAL_A, meeting_id=world.meeting_id)
    assert pack["meeting"] == {"meeting_id": world.meeting_id}
    assert pack["run"] is None and pack["items"] == []


def test_new_settings_are_a_new_run(world: World) -> None:
    world.standup_pass().sweep(PRINCIPAL_A)
    report = world.standup_pass(match_threshold=0.7).sweep(PRINCIPAL_A)
    assert report.counts["runs_opened"] == 1 and report.counts["runs_completed"] == 1


def _directory_entity(engine: Engine, principal: str, name: str, kind: str = "person") -> str:
    entity_id = issue_identifier(IdKind.ENTITY)
    with engine.begin() as connection:
        connection.execute(
            insert(entities).values(
                entity_id=entity_id,
                principal_id=principal,
                entity_type=kind,
                canonical_name=name.casefold(),
                display_name=name,
            )
        )
    return entity_id


def test_the_pack_resolves_members_and_flags_near_names(world: World) -> None:
    """WP-ELR-2b: `member_entity` by the exact member rule, `name_checks` for an
    unresolved member and a near-miss name, read from this Principal's directory
    only, with the link pass's mention exclusions applied."""
    avery = _directory_entity(world.engine, PRINCIPAL_A, "Avery Example")
    jo_typo = _directory_entity(world.engine, PRINCIPAL_A, "Jo Sampel")
    fencer = _directory_entity(world.engine, PRINCIPAL_A, "Fencer", "organization")
    # Another Principal's exact "Jo Sample" never resolves this one's member.
    _directory_entity(world.engine, PRINCIPAL_B, "Jo Sample")
    world.standup_pass().sweep(PRINCIPAL_A)
    pack = pack_payload(world.reads(), PRINCIPAL_A, now=NOW)
    items = {entry["item_key"]: entry for entry in pack["items"]}  # type: ignore[union-attr]
    assert items["K-3"]["member_entity"] == {"entity_id": avery, "display_name": "Avery Example"}
    assert items["K-3"]["name_checks"] == []
    assert items["K-2"]["name_checks"] == [
        {
            "kind": "name_near_match",
            "text": "Fence",
            "suggestion": {"entity_id": fencer, "display_name": "Fencer"},
        }
    ]
    assert items["K-1"]["member_entity"] is None
    assert items["K-1"]["name_checks"] == [
        {
            "kind": "member_unresolved",
            "text": "Jo Sample",
            "suggestion": {"entity_id": jo_typo, "display_name": "Jo Sampel"},
        }
    ]
    (left,) = pack["unaddressed"]  # type: ignore[misc]
    assert left["member_entity"] is None and left["name_checks"][0]["kind"] == "member_unresolved"
    # The link pass's exclusions apply: an excluded organization is never suggested.
    excluded = standup_signal_sessions(world.engine, mention_exclude=frozenset({fencer}))
    again = pack_payload(excluded, PRINCIPAL_A, now=NOW)
    k2 = next(e for e in again["items"] if e["item_key"] == "K-2")  # type: ignore[union-attr]
    assert k2["name_checks"] == []
    # A caller who may not read entities gets neither field filled.
    hidden = pack_payload(world.reads(), PRINCIPAL_A, now=NOW, entity_names=False)
    entries = [*hidden["items"], *hidden["unaddressed"]]  # type: ignore[misc]
    assert entries
    assert all(e["member_entity"] is None and e["name_checks"] == [] for e in entries)
    assert all("member_entity" not in e for e in hidden["new_items"])  # type: ignore[union-attr]
