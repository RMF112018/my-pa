"""PREPLOOP WP5/WP6: gap correction, the lesson store, the apply switch and trends.

Marked `database` (a disposable head-migrated clone). Capabilities go through
`normalize` and `ApplicationService.invoke` on the production SQL unit of work,
as `test_prep_grading_and_review.py`'s; the step is the production
`PrepLessonsSweep` with the deterministic fake `LocalModelPort` (never a real
runtime) and the production read-only index reader. Everything is synthetic.

AC5.1 (the CHECK) is in `test_prep_gaps_and_lessons_migration.py`; here: the
gap search sees only content dated before the Meeting started; a disputed run
yields nothing until ruled; an unavailable model leaves the search undone;
promotion by agreement; a veto blocks reapplication and re-promotion from the
same evidence (AC5.3); the cap drops the weakest (AC5.4); the backtest's
leakage guard (AC5.2); the switch-off golden (AC6.1); attribution through the
plan version (AC6.2); auto-revert (AC6.3); trends respect sealing; N-4; and
partition isolation.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, insert, select, update

from my_pa.adapters.normalization import normalize
from my_pa.application.file_workspace import FileWorkspaceApplication
from my_pa.application.prep_lessons import (
    LessonPolicy,
    PrepLessonsBudget,
    PrepLessonsReport,
    PrepLessonsSweep,
    backtest,
    lesson_policy,
    maintain,
)
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.local_model import index_reader
from my_pa.bootstrap.prep_lessons import run_backtest
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.operator_surface import OperatorSurface
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.meeting.prep import PrepPlatform
from my_pa.domain.meeting.prep_lessons import LESSONS_WRITER, RevertThresholds
from my_pa.domain.search.semantic_sources import (
    CHUNKING_VERSION,
    Chunk,
    SemanticSourceKind,
    SourceDocument,
)
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.prep_lessons import SqlPrepLessonRepository
from my_pa.infrastructure.persistence.tables import (
    prep_gap_reports,
    prep_gap_searches,
    prep_grading_failures,
    prep_lesson_events,
    prep_lessons,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_meeting_mcp import _insert_partition
from tests.contract.test_transport_parity import document
from tests.database.test_embedding_chunks import MODEL, fake_vector
from tests.database.test_prep_grading_and_review import (
    CHATGPT_CLIENT,
    GROK_CLIENT,
    TRANSCRIPT,
    GradeModel,
    GradeWorld,
    _client_grade,
    _items,
    _lease,
    _submit,
)
from tests.database.test_prep_runs_and_planner import (
    CLAUDE_CLIENT,
    NOW,
    PREFIX,
    WORKSPACE,
    _canonical,
)

pytestmark = pytest.mark.database

GOOD: Final = (
    "---\nformat: timestamped_md_v1\n---\n"
    "[00:00:05] Speaker A: opening of the synthetic meeting\n"
    "[00:01:10] Speaker B: the RFI 174 answer is due Friday\n"
    "[00:02:20] Speaker A: the crane pad decision is pending\n"
)
BAD: Final = (
    "---\nformat: timestamped_md_v1\n---\n"
    "[00:00:05] Speaker A: opening of the synthetic meeting\n"
    "[00:03:30] Speaker B: a budget overrun on the slab\n"
)
FIND_URL: Final = "https://example-tenant.sharepoint.com/sites/p/Budget-Overrun.xlsx"
#: Before every synthetic Meeting here: a find modified then is evidence (AC5.2).
EARLIER: Final = "2026-11-01T10:00:00Z"


@dataclass
class LessonWorld(GradeWorld):
    apply: bool = False

    def service(self, *, composed: bool = True) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.audit_engine)
        store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        return ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            limits=DEFAULT_LIMITS,
            clock=lambda: self.now,
            communications_enabled=True,
            file_workspace=FileWorkspaceApplication(store=store, workspace_id=WORKSPACE),
            meeting_transcripts_workspace_id=WORKSPACE,
            meeting_transcripts_prefix=PREFIX,
            local_model=self.model if composed else None,
            local_model_embed_model=MODEL,
            semantic_index=index_reader(self.engine) if composed else None,
            local_model_judge_model=self.judge_model,
            prep_client_platforms={
                CLAUDE_CLIENT: PrepPlatform.CLAUDE,
                CHATGPT_CLIENT: PrepPlatform.CHATGPT,
                GROK_CLIENT: PrepPlatform.GROK,
            },
            prep_extraction_enabled=True,
            prep_lessons_apply=self.apply,
        )

    def policy(self, **changes: Any) -> LessonPolicy:  # noqa: ANN401
        values: dict[str, Any] = {
            "ttl_days": 90,
            "cap": 12,
            "revert": RevertThresholds(),
            "deadline_hours": 72,
            "embed_model": MODEL,
        }
        values.update(changes)
        return lesson_policy(**values)

    def lessons_pass(self, *, max_embeds: int = 20, **policy: Any) -> dict[str, int]:  # noqa: ANN401
        return self.sweep(max_embeds=max_embeds, **policy).sweep(self.mine).counts

    def sweep(self, *, max_embeds: int = 20, **policy: Any) -> PrepLessonsSweep:  # noqa: ANN401
        audit = SqlAlchemyAuditSink(self.audit_engine)
        return PrepLessonsSweep(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            model=self.model,
            index=index_reader(self.engine),
            policy=self.policy(**policy),
            budget=PrepLessonsBudget(
                max_embeds=max_embeds,
                daytime_max_embeds=0,
                max_seconds=600.0,
                window=(time(20), time(6)),
                zone=ZoneInfo("America/New_York"),
            ),
            clock=lambda: self.now,
        )

    def settle(self, start: str, *, transcript: str = TRANSCRIPT) -> str:
        """A run both graders agree on (local judge, then a ChatGPT second opinion)."""
        run_id = self.ready(start, transcript=transcript)
        self.grade()
        lease_id = _lease(self, CHATGPT_CLIENT, run_id)["lease"]["lease_id"]
        _submit(self, CHATGPT_CLIENT, lease_id, _agreeing_grade(self.items(run_id), transcript))
        return run_id

    def rows(self, table: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        with self.engine.connect() as connection:
            return [dict(row._mapping) for row in connection.execute(select(table))]

    def lessons(self) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            return [
                dict(row._mapping)
                for row in connection.execute(
                    select(prep_lessons).order_by(prep_lessons.c.created_at, prep_lessons.c.kind)
                )
            ]

    def events(self, event: str) -> int:
        with self.engine.connect() as connection:
            return int(
                connection.execute(
                    select(func.count())
                    .select_from(prep_lesson_events)
                    .where(prep_lesson_events.c.event == event)
                ).scalar_one()
            )

    def topic_lesson(self) -> dict[str, Any]:
        return next(lesson for lesson in self.lessons() if lesson["kind"] == "require_topic")

    def veto(self, lesson_id: str, reason: str = "synthetic veto") -> ResponseEnvelope:
        """`prep.lesson.veto` from the local operator's CLI surface (the attested channel)."""
        principal = Principal(self.mine, PrincipalKind.OPERATOR, authenticated=True)
        metadata, command = normalize(
            "prep.lesson.veto",
            document(
                Capability.PREP_LESSON_VETO, self.mine, {"lesson_id": lesson_id, "reason": reason}
            ),
        )
        return self.service().invoke(
            metadata, command, principal=principal, operator_surface=OperatorSurface.CLI
        )

    def place(
        self,
        source_id: str,
        text: str,
        item_time: datetime,
        kind: SemanticSourceKind = SemanticSourceKind.TASK,
    ) -> None:
        """One indexed chunk (a Task's by default) whose vector is `text`'s, dated `item_time`."""
        with self.engine.begin() as connection:
            SqlChunkRepository(connection).replace_source(
                self.mine,
                SourceDocument(
                    kind=kind,
                    source_id=source_id,
                    source_version="1",
                    title=None,
                    body=text,
                    derived=False,
                    project_id=None,
                    item_time=item_time,
                ),
                [Chunk(chunk_no=0, text=text, locator={"start_char": 0})],
                [fake_vector(text)],
                model=MODEL,
                chunking_version=CHUNKING_VERSION,
                at=item_time,
            )


def _agreeing_grade(items: list[str], transcript: str) -> dict[str, Any]:
    """The client grade `GradeModel` agrees with on `TRANSCRIPT`, `GOOD` or `BAD`."""
    if transcript == TRANSCRIPT:
        return _client_grade(items)
    rfi, crane, window = items
    if transcript == GOOD:
        return {
            "verdicts": [
                {"item_id": rfi, "verdict": "covered", "spans": [{"start": "00:01:10"}]},
                {"item_id": crane, "verdict": "covered", "spans": [{"start": "00:02:20"}]},
                {"item_id": window, "verdict": "not_covered"},
            ],
            "unanticipated": [],
            "useful": 5,
            "useful_reasons": ["synthetic reason"],
        }
    return {
        "verdicts": [
            {"item_id": rfi, "verdict": "not_covered"},
            {"item_id": crane, "verdict": "not_covered"},
            {"item_id": window, "verdict": "not_covered"},
        ],
        "unanticipated": [
            {"topic": "Budget overrun", "spans": [{"start": "00:03:30"}], "importance": "high"}
        ],
        "useful": 1,
        "useful_reasons": ["synthetic reason"],
    }


@pytest.fixture
def world(disposable_database: str, tmp_path: Path) -> Iterator[LessonWorld]:
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    root = tmp_path / "workspace"
    (root / PREFIX).mkdir(parents=True)
    try:
        with engine.begin() as connection:
            mine = _insert_partition(connection).principal.principal_id
            theirs = _insert_partition(connection).principal.principal_id
        yield LessonWorld(engine, audit_engine, root, mine, theirs, model=GradeModel())
    finally:
        engine.dispose()
        audit_engine.dispose()


# ============================================================ gap search


def test_a_settled_run_is_searched_only_for_content_from_before_its_meeting(
    world: LessonWorld,
) -> None:
    start = datetime(2026, 12, 1, 15, tzinfo=UTC)
    run_id = world.settle("2026-12-01T15:00:00Z")
    # The step embeds the subject texts; the fake vectors of the same text match
    # best. One record dated before the Meeting, one after (leakage).
    world.place("task_before0001", "Budget overrun", start - timedelta(days=3))
    world.place("task_after00001", "Budget overrun", start + timedelta(hours=1))
    counts = world.lessons_pass()
    assert counts["runs_searched"] == 1
    (search,) = world.rows(prep_gap_searches)
    assert search["run_id"] == run_id
    found = {find["source_id"] for find in search["finds"]}
    assert "task_before0001" in found
    assert "task_after00001" not in found
    # Subjects are stored without their text.
    assert all(subject["text"] is None for subject in search["subjects"])
    # Idempotent per (run, grades, model): a second pass searches nothing.
    assert world.lessons_pass().get("runs_searched", 0) == 0
    assert len(world.rows(prep_gap_searches)) == 1


def test_an_unavailable_model_leaves_the_search_undone_and_no_lesson(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")

    def asleep(request: EmbedRequest) -> EmbedResult:
        raise LocalModelUnavailable("asleep")

    world.model.embed = asleep  # type: ignore[method-assign]
    counts = world.lessons_pass()
    assert counts["model_unavailable"] == 1
    assert world.rows(prep_gap_searches) == []
    assert world.lessons() == []
    del world.model.embed  # the class's embed again
    assert world.lessons_pass()["runs_searched"] == 1
    assert world.lessons() != []


def test_a_disputed_run_yields_no_gaps_and_no_lessons_until_ruled(world: LessonWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    items = world.items(run_id)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items, crane="partial"))
    world.lessons_pass()
    assert world.rows(prep_gap_searches) == []
    assert world.lessons() == []
    assert world.ok("prep.gaps.due", {}, client=GROK_CLIENT)["due"] == []
    code, details = world.refused("prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT)
    assert (code, details) == ("conflict", ["not_settled"])
    world.ruled(
        {
            "run_id": run_id,
            "verdicts": [
                {"item_id": items[0], "verdict": "covered"},
                {"item_id": items[1], "verdict": "covered"},
                {"item_id": items[2], "verdict": "not_covered"},
            ],
        }
    )
    world.lessons_pass()
    assert len(world.rows(prep_gap_searches)) == 1
    assert world.lessons() != []


def _grading_failure(world: LessonWorld, run_id: str) -> None:
    transcript_id = next(g["transcript_id"] for g in world.grades() if g["run_id"] == run_id)
    with world.engine.begin() as connection:
        connection.execute(
            insert(prep_grading_failures).values(
                failure_id="pgfl_0123456789abcdef",
                principal_id=world.mine,
                run_id=run_id,
                transcript_id=transcript_id,
                model="judge:other",
                prompt_version="prep-grade-v0",
                failure_reason="over_budget",
                attempts=1,
                gave_up=True,
                calls_needed=999,
                created_at=NOW,
                updated_at=NOW,
            )
        )


def test_a_run_with_a_grading_failure_yields_no_lesson_evidence(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    _grading_failure(world, run_id)
    world.lessons_pass()
    assert world.lessons() == []


# ============================================================ the SharePoint side


def test_gaps_due_search_and_report_through_the_capabilities(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    due = world.ok("prep.gaps.due", {}, client=GROK_CLIENT)
    (entry,) = due["due"]
    assert entry["run_id"] == run_id
    query = next(q for q in entry["sharepoint_queries"] if "budget" in q["text"].casefold())
    assert query["modified_before"] == "2026-12-01T15:00:00.000Z"
    searched = world.ok("prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT)
    assert searched["my_pa"]["state"] == "pending"  # never searched inline
    report = {
        "run_id": run_id,
        "finds": [
            {
                "query_id": query["query_id"],
                "url": FIND_URL,
                "title": "Synthetic sheet",
                "last_modified": EARLIER,
            }
        ],
        # Ignored: the writer and platform come from authentication.
        "writer_ref": "someone-else",
        "platform": "claude",
    }
    first = world.ok("prep.gaps.report", report, client=GROK_CLIENT)
    assert first["outcome"] == "reported"
    assert first["receipt"]["platform"] == "grok"
    assert world.ok("prep.gaps.report", report, client=GROK_CLIENT)["outcome"] == "replayed"
    (stored,) = world.rows(prep_gap_reports)
    assert stored["platform"] == "grok"
    assert stored["writer_ref"] != "someone-else"
    # Reported: off the due list.
    assert world.ok("prep.gaps.due", {}, client=GROK_CLIENT)["due"] == []
    # A find citing no query of the run is refused, nothing stored.
    bad = {"run_id": run_id, "finds": [{"query_id": "gq_0000000000000000", "url": FIND_URL}]}
    code, details = world.refused("prep.gaps.report", bad, client=GROK_CLIENT)
    assert (code, details) == ("invalid_request", ["sharepoint_query_id"])
    assert len(world.rows(prep_gap_reports)) == 1
    # The report's find becomes evidence of a `prefer_source` lesson.
    world.lessons_pass()
    sources = [lesson for lesson in world.lessons() if lesson["kind"] == "prefer_source"]
    assert [lesson["payload"]["source"]["url"] for lesson in sources] == [FIND_URL]


def test_n4_record_text_is_withheld_without_the_record_read_grant(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    withhold = ("meetings.record.read",)
    due = world.ok("prep.gaps.due", {}, client=GROK_CLIENT, withhold=withhold)
    assert due["excerpts"] == "withheld_no_grant"
    # N-2: the topic's terms are transcript tokens, and the missed item's title
    # names no identifier: nothing to search without the grant, so never due.
    assert (due["due"], due["due_total"]) == ([], 0)
    searched = world.ok(
        "prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT, withhold=withhold
    )
    assert all(subject["text"] is None for subject in searched["subjects"])
    topics = [s for s in searched["subjects"] if s["kind"] == "unanticipated_topic"]
    assert topics and all(subject["terms"] is None for subject in topics)
    assert searched["sharepoint_queries"] == []
    listed = world.ok("prep.lessons.list", {}, client=GROK_CLIENT, withhold=withhold)
    spans = [e for lesson in listed["lessons"] for e in lesson["evidence"] if e["kind"] == "span"]
    assert spans and all(entry["quote"] is None for entry in spans)
    topic_id = world.topic_lesson()["lesson_id"]
    withheld = {lesson["lesson_id"]: lesson["payload"] for lesson in listed["lessons"]}
    assert withheld[topic_id] == {"terms": None}  # listed, its terms withheld
    granted = world.ok("prep.lessons.list", {}, client=GROK_CLIENT)
    quoted = [e for lesson in granted["lessons"] for e in lesson["evidence"] if e["kind"] == "span"]
    assert any(entry["quote"] for entry in quoted)
    shown = {lesson["lesson_id"]: lesson["payload"] for lesson in granted["lessons"]}
    assert shown[topic_id] == {"terms": ["budget", "overrun"]}
    searched = world.ok("prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT)
    assert any(subject["text"] for subject in searched["subjects"])
    assert any(subject["terms"] for subject in searched["subjects"])
    assert world.ok("prep.gaps.due", {}, client=GROK_CLIENT)["due_total"] == 1


def test_n2_the_plan_withholds_lesson_terms_without_the_record_read_grant(
    world: LessonWorld,
) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    topic_id = world.topic_lesson()["lesson_id"]
    world.apply = True
    upcoming = str(world.meeting("2026-12-10T15:00:00Z")["meeting_id"])
    withhold = ("meetings.record.read",)
    plan = world.ok(
        "prep.plan.read", {"meeting_id": upcoming}, client=GROK_CLIENT, withhold=withhold
    )
    shadow = {entry["lesson_id"]: entry["payload"] for entry in plan["lessons_shadow"]}
    assert shadow[topic_id] == {"terms": None}
    assert plan["carry_forward"]["lesson_topics"] == [{"lesson_id": topic_id, "terms": None}]
    granted = world.ok("prep.plan.read", {"meeting_id": upcoming}, client=GROK_CLIENT)
    shadow = {entry["lesson_id"]: entry["payload"] for entry in granted["lessons_shadow"]}
    assert shadow[topic_id] == {"terms": ["budget", "overrun"]}


# ============================================================ lessons


def test_an_agreed_run_creates_a_lesson_that_is_promoted_and_shadowed_in_the_plan(
    world: LessonWorld,
) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    lesson = world.topic_lesson()
    assert lesson["payload"] == {"terms": ["budget", "overrun"]}
    assert lesson["status"] == "active"  # both graders agreed
    assert lesson["scope"] == "global"
    upcoming = str(world.meeting("2026-12-10T15:00:00Z")["meeting_id"])
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    shadow = {entry["lesson_id"]: entry for entry in plan["lessons_shadow"]}
    assert lesson["lesson_id"] in shadow
    assert set(shadow[lesson["lesson_id"]]) == {"lesson_id", "scope", "kind", "payload", "status"}
    assert plan["lessons_applied"] == []  # the apply switch is off


def test_a_second_pass_adds_nothing(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    before = world.lessons()
    counts = world.lessons_pass()
    assert world.lessons() == before
    assert counts.get("lessons_created", 0) == counts.get("lessons_confirmed", 0) == 0


def test_a_veto_blocks_application_and_re_promotion_from_the_same_evidence(
    world: LessonWorld,
) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    lesson_id = world.topic_lesson()["lesson_id"]
    # A remote client never vetoes; nor a local caller off the attested surface.
    code, _ = world.refused(
        "prep.lesson.veto", {"lesson_id": lesson_id, "reason": "x"}, client=CHATGPT_CLIENT
    )
    assert code == "denied"
    code, _ = world.refused("prep.lesson.veto", {"lesson_id": lesson_id, "reason": "x"})
    assert code == "denied"
    envelope = world.veto(lesson_id)
    assert envelope.error is None, envelope.error
    assert world.veto(lesson_id).to_canonical_dict()["result"]["outcome"] == "replayed"
    world.lessons_pass()
    topics = [lesson for lesson in world.lessons() if lesson["kind"] == "require_topic"]
    assert [(t["lesson_id"], t["status"]) for t in topics] == [(lesson_id, "vetoed")]
    world.apply = True
    upcoming = str(world.meeting("2026-12-10T15:00:00Z")["meeting_id"])
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert lesson_id not in {entry["lesson_id"] for entry in plan["lessons_applied"]}
    assert lesson_id not in {entry["lesson_id"] for entry in plan["lessons_shadow"]}
    # New grade ids (a later settled run) create a fresh candidate.
    world.settle("2026-12-02T15:00:00Z")
    world.lessons_pass()
    topics = [lesson for lesson in world.lessons() if lesson["kind"] == "require_topic"]
    assert len(topics) == 2
    fresh = next(t for t in topics if t["lesson_id"] != lesson_id)
    old = next(t for t in topics if t["lesson_id"] == lesson_id)
    assert not set(fresh["grade_ids"]) & set(old["grade_ids"])


def test_a_veto_whose_row_the_database_refuses_is_a_conflict(
    world: LessonWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review DD-2: a refused veto write answers `conflict`, never an internal error."""
    from my_pa.contracts.ports import PrepLessonRowRefused

    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    lesson_id = world.topic_lesson()["lesson_id"]

    def refuse(*_args: object, **_kwargs: object) -> bool:
        raise PrepLessonRowRefused("a_synthetic_check")

    monkeypatch.setattr(SqlPrepLessonRepository, "update_lesson", refuse)
    envelope = world.veto(lesson_id)
    assert envelope.error is not None
    assert envelope.to_canonical_dict()["error"]["code"] == "conflict"
    monkeypatch.undo()
    assert world.topic_lesson()["status"] != "vetoed"


def test_the_cap_drops_the_weakest_with_its_reason(world: LessonWorld) -> None:
    # The budget topic recurs at two Meetings (2 confirmations); every other
    # lesson of the global scope rests on one: those are the weakest.
    world.settle("2026-12-01T15:00:00Z")
    world.settle("2026-12-02T15:00:00Z", transcript=BAD)
    counts = world.lessons_pass(cap=1)
    live = [lesson for lesson in world.lessons() if lesson["status"] in ("shadow", "active")]
    assert [(lesson["kind"], lesson["payload"], lesson["confirmations"]) for lesson in live] == [
        ("require_topic", {"terms": ["budget", "overrun"]}, 2)
    ]
    dropped = [lesson for lesson in world.lessons() if lesson["end_reason"] == "cap_overflow"]
    assert dropped and all(lesson["confirmations"] == 1 for lesson in dropped)
    assert {lesson["status"] for lesson in dropped} == {"expired"}
    assert counts["lessons_dropped"] == len(dropped)
    assert world.events("dropped") == len(dropped)


def test_two_passes_racing_never_promote_one_lesson_twice(world: LessonWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    world.now = NOW + timedelta(hours=72)  # single_grader: a shadow lesson
    world.lessons_pass()
    shadow = next(lesson for lesson in world.lessons() if lesson["status"] == "shadow")
    record = None
    with world.engine.begin() as first:
        repository = SqlPrepLessonRepository(first)
        (record,) = repository.lessons(world.mine, lesson_ids=[shadow["lesson_id"]], limit=1)
        # A concurrent pass promotes it first, and commits.
        with world.engine.begin() as second:
            other = SqlPrepLessonRepository(second)
            (held,) = other.lessons(world.mine, lesson_ids=[shadow["lesson_id"]], limit=1)
            assert other.update_lesson(
                world.mine,
                _promoted(held, world.now),
                expected_revision=held.revision,
            )
        # This pass's compare-and-set at the revision it read now changes nothing.
        assert not repository.update_lesson(
            world.mine, _promoted(record, world.now), expected_revision=record.revision
        )
    assert run_id


def _promoted(record: Any, at: datetime) -> Any:  # noqa: ANN401
    from dataclasses import replace

    return replace(record, status="active", activated_at=at)


# ============================================================ apply (WP6)


def test_ac6_1_with_the_switch_off_the_plan_is_the_wp5_plan_minus_the_shadow(
    world: LessonWorld,
) -> None:
    world.settle("2026-12-01T15:00:00Z")
    upcoming = str(world.meeting("2026-12-10T15:00:00Z")["meeting_id"])

    def body(plan: dict[str, Any]) -> str:
        kept = {
            key: value
            for key, value in plan.items()
            if key not in {"plan_id", "version", "version_created", "content_sha256", "created_at"}
        }
        kept.pop("lessons_shadow")
        return _canonical(kept)

    without = world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert without["lessons_shadow"] == []
    world.lessons_pass()
    assert any(lesson["status"] == "active" for lesson in world.lessons())
    off = world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert off["lessons_shadow"] != []
    assert body(off) == body(without)
    assert "lessons_rank_rule" not in off["versions"]
    world.apply = True
    on = world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert on["version"] == off["version"] + 1
    applied = {entry["lesson_id"]: entry["change"] for entry in on["lessons_applied"]}
    topic = world.topic_lesson()["lesson_id"]
    assert applied[topic] == "carry_forward"
    assert on["carry_forward"]["lesson_topics"] == [
        {"lesson_id": topic, "terms": ["budget", "overrun"]}
    ]
    assert on["versions"]["lessons_rank_rule"] == "prep_rank_lessons_v1"


def _bad_applied_run(world: LessonWorld, start: str) -> str:
    """A Meeting prepared from a plan that applied the lessons, graded badly, single grader."""
    meeting_id = str(world.meeting(start, title="Synthetic OAC")["meeting_id"])
    data = BAD.encode()
    relative = f"{meeting_id}/transcript.md"
    (world.root / PREFIX / meeting_id).mkdir(parents=True, exist_ok=True)
    (world.root / PREFIX / relative).write_bytes(data)
    world.ok(
        "meetings.transcript.attach",
        {
            "meeting_id": meeting_id,
            "workspace_path": relative,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "format": "timestamped_md_v1",
            "recording": {
                "source": "plaud",
                "source_recording_id": f"rec-{meeting_id}",
                "source_version": 1,
                "started_at": start,
                "duration_ms": 240_000,
                "language": "en-US",
            },
        },
    )
    plan = world.ok("prep.plan.read", {"meeting_id": meeting_id})
    assert plan["lessons_applied"] != []
    run = world.ok(
        "prep.run.submit",
        {**_items(meeting_id), "plan_id": plan["plan_id"], "plan_version": plan["version"]},
        client=CLAUDE_CLIENT,
    )["run"]
    return str(run["run_id"])


def test_ac6_2_and_ac6_3_attribution_and_auto_revert(world: LessonWorld) -> None:
    # Baseline: two good settled runs, then the agreed run that teaches the lesson.
    world.settle("2026-11-20T15:00:00Z", transcript=GOOD)
    world.settle("2026-11-21T15:00:00Z", transcript=GOOD)
    world.settle("2026-11-22T15:00:00Z")
    world.lessons_pass()
    lesson_id = world.topic_lesson()["lesson_id"]
    assert world.topic_lesson()["status"] == "active"
    # Three later Meetings prepared with the lesson applied, all graded badly.
    world.apply = True
    world.now = NOW + timedelta(days=4)
    applied = [_bad_applied_run(world, f"2026-12-0{day}T15:00:00Z") for day in (7, 8, 9)]
    world.grade()
    world.now = world.now + timedelta(hours=73)  # settled by the deadline, single grader
    # AC6.2: the lesson list shows the applied runs and their later settled metrics.
    listed = world.ok("prep.lessons.list", {"status": "active"})
    entry = next(lesson for lesson in listed["lessons"] if lesson["lesson_id"] == lesson_id)
    assert {run["run_id"] for run in entry["applied_runs"]} == set(applied)
    assert all(run["state"] == "settled" for run in entry["applied_runs"])
    assert all(run["metrics"]["recall"] == 0 for run in entry["applied_runs"])
    # AC6.3: recall fell by far more than 0.15: back to shadow, with its reason.
    counts = world.lessons_pass()
    assert counts["lessons_reverted"] >= 1
    reverted = next(lesson for lesson in world.lessons() if lesson["lesson_id"] == lesson_id)
    assert (reverted["status"], reverted["reverted_at"]) == ("shadow", world.now)
    with world.engine.connect() as connection:
        reason = connection.execute(
            select(prep_lesson_events.c.reason).where(
                prep_lesson_events.c.lesson_id == lesson_id,
                prep_lesson_events.c.event == "reverted",
            )
        ).scalar_one()
    assert reason in {"recall_drop", "precision_drop"}
    # Re-promotable only from evidence newer than the revert: the old evidence
    # (and the bad runs' own) never promotes it again.
    world.now = world.now + timedelta(hours=1)
    world.lessons_pass()
    again = next(lesson for lesson in world.lessons() if lesson["lesson_id"] == lesson_id)
    assert again["status"] == "shadow"


# ============================================================ backtest


def test_ac5_2_a_lesson_whose_only_evidence_is_later_has_no_effect(world: LessonWorld) -> None:
    """Each run is graded, searched and learned from the evening after its Meeting
    (21:00 New York, off-hours), so what was known when is real."""
    final = world.now

    def settle_at(start: datetime, transcript: str) -> str:
        world.now = start + timedelta(hours=11)
        run_id = world.settle(start.isoformat().replace("+00:00", "Z"), transcript=transcript)
        world.now += timedelta(minutes=30)
        world.lessons_pass()  # the cycle's pass that evening: search and lessons
        return run_id

    def replay() -> dict[str, Any]:
        with SqlAlchemyUnitOfWork(
            world.engine, audit=SqlAlchemyAuditSink(world.audit_engine)
        ) as uow:
            return backtest(uow, world.mine, now=world.now, policy=world.policy())["global"]

    assert settle_at(datetime(2026, 11, 20, 15, tzinfo=UTC), GOOD)
    # The only evidence of the budget lesson, five days after the first Meeting.
    settle_at(datetime(2026, 11, 25, 15, tzinfo=UTC), TRANSCRIPT)
    world.now = final
    world.lessons_pass()
    assert world.topic_lesson()["status"] == "active"
    replayed = replay()
    assert replayed["runs"] == 2
    # The 11-20 Meeting is replayed with no lesson: its later evidence leaks nothing,
    # and the 11-25 Meeting had no earlier evidence either.
    assert replayed["without_lessons"] == replayed["with_lessons"]
    # The control: a Meeting after the evidence is replayed with the lesson, so
    # the equality above is the filter's doing, not a backtest that applies nothing.
    settle_at(datetime(2026, 11, 30, 15, tzinfo=UTC), GOOD)
    world.now = final
    world.lessons_pass()
    replayed = replay()
    assert replayed["runs"] == 3
    assert replayed["without_lessons"] != replayed["with_lessons"]


def test_the_backtest_is_read_only(world: LessonWorld, disposable_database: str) -> None:
    world.settle("2026-11-20T15:00:00Z")
    world.lessons_pass()
    before = (world.lessons(), world.rows(prep_gap_searches))
    engine = create_database_engine(disposable_database)
    try:
        result = run_backtest(_Settings(), engine, world.mine)
    finally:
        engine.dispose()
    assert result["rule"] == "prep_backtest_v1"
    assert (world.lessons(), world.rows(prep_gap_searches)) == before


@dataclass
class _Settings:
    """The settings `prep_lesson_policy` reads (the backtest needs no other)."""

    prep_lesson_ttl_days: int = 90
    prep_lesson_cap_per_scope: int = 12
    prep_lesson_revert_min_runs: int = 3
    prep_lesson_revert_metric_drop: float = 0.15
    prep_lesson_revert_useful_drop: float = 1.0
    prep_review_deadline_hours: int = 72
    local_model_embed_model: str = MODEL


# ============================================================ trends, isolation, invariants


def test_trends_count_sealed_runs_and_measure_only_settled_ones(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.ready("2026-12-02T15:00:00Z")
    world.grade()  # one local grade: sealed until the deadline
    trends = world.ok("prep.trends.read", {"window_days": 30}, client=GROK_CLIENT)
    summary = trends["global"]
    assert (summary["runs"], summary["settled"], summary["sealed"]) == (2, 1, 1)
    assert summary["recall"] is not None
    # Measured from the settled run alone: the sealed run's grade never shows.
    assert summary["settled_by"] == {"agreement": 1}
    code, details = world.refused("prep.trends.read", {"window_days": 3}, client=GROK_CLIENT)
    assert (code, details) == ("invalid_request", ["window_days"])


def test_another_principal_reaches_no_gap_lesson_or_trend(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    lesson_id = world.topic_lesson()["lesson_id"]
    theirs = world.theirs
    assert world.ok("prep.gaps.due", {}, principal_id=theirs, client=GROK_CLIENT)["due"] == []
    code, _ = world.refused(
        "prep.gaps.search", {"run_id": run_id}, principal_id=theirs, client=GROK_CLIENT
    )
    assert code == "not_found"
    assert world.ok("prep.lessons.list", {}, principal_id=theirs)["lessons"] == []
    assert world.ok("prep.trends.read", {}, principal_id=theirs)["global"]["runs"] == 0
    principal = Principal(theirs, PrincipalKind.OPERATOR, authenticated=True)
    metadata, command = normalize(
        "prep.lesson.veto",
        document(Capability.PREP_LESSON_VETO, theirs, {"lesson_id": lesson_id, "reason": "x"}),
    )
    envelope = world.service().invoke(
        metadata, command, principal=principal, operator_surface=OperatorSurface.CLI
    )
    assert envelope.error is not None
    assert envelope.to_canonical_dict()["error"]["code"] == "not_found"


def test_meetings_context_read_is_unchanged_by_lessons(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    meeting_id = world.run_meeting(run_id)

    def context() -> str:
        return json.dumps(
            world.ok("meetings.context.read", {"meeting_ids": [meeting_id]}), sort_keys=True
        )

    before = context()
    world.lessons_pass()
    world.apply = True
    assert context() == before


def test_lesson_events_and_searches_refuse_update(world: LessonWorld) -> None:
    from sqlalchemy.exc import DBAPIError

    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    for table in (prep_gap_searches, prep_lesson_events):
        with pytest.raises(DBAPIError, match="refuses"), world.engine.begin() as connection:
            connection.execute(update(table).values(principal_id=world.mine))
    assert world.events("created") >= 1
    assert all(
        row["actor"] == LESSONS_WRITER
        for row in world.rows(prep_lesson_events)
        if row["event"] == "created"
    )


def test_maintain_is_idempotent_per_run_version(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    with SqlAlchemyUnitOfWork(world.engine, audit=SqlAlchemyAuditSink(world.audit_engine)) as uow:
        report = PrepLessonsReport()
        maintain(uow, world.mine, now=world.now, policy=world.policy(), report=report)
    assert report.counts.get("lessons_created", 0) == 0
    assert report.counts.get("lessons_confirmed", 0) == 0


# ============================================================ corrective cycle 1


def _lesson(world: LessonWorld, lesson_id: str) -> dict[str, Any]:
    return next(lesson for lesson in world.lessons() if lesson["lesson_id"] == lesson_id)


def _lesson_events(world: LessonWorld, lesson_id: str) -> list[tuple[str, datetime]]:
    with world.engine.connect() as connection:
        return [
            (row.event, row.created_at)
            for row in connection.execute(
                select(prep_lesson_events.c.event, prep_lesson_events.c.created_at)
                .where(prep_lesson_events.c.lesson_id == lesson_id)
                .order_by(prep_lesson_events.c.created_at, prep_lesson_events.c.event_id)
            )
        ]


def _budget_query(world: LessonWorld, run_id: str) -> str:
    search = world.ok("prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT)
    return str(
        next(
            q["query_id"]
            for q in search["sharepoint_queries"]
            if "budget" in str(q["text"]).casefold()
        )
    )


def test_b1_gap_search_answers_only_finds_of_kinds_the_caller_may_read(
    world: LessonWorld,
) -> None:
    start = datetime(2026, 12, 1, 15, tzinfo=UTC)
    run_id = world.settle("2026-12-01T15:00:00Z")
    world.place("task_before0001", "Budget overrun", start - timedelta(days=3))
    world.place(
        "mtr_before000001",
        "Budget overrun",
        start - timedelta(days=2),
        kind=SemanticSourceKind.MEETING_TRANSCRIPT,
    )
    world.lessons_pass()
    (search,) = world.rows(prep_gap_searches)
    assert {"task", "meeting_transcript"} <= {find["source_kind"] for find in search["finds"]}

    def answered(withhold: tuple[str, ...]) -> tuple[set[str], dict[str, str]]:
        my_pa = world.ok(
            "prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT, withhold=withhold
        )["my_pa"]
        excluded = {entry["source_kind"]: entry["reason"] for entry in my_pa["excluded_kinds"]}
        return {find["source_kind"] for find in my_pa["finds"]}, excluded

    found, excluded = answered(())
    assert {"task", "meeting_transcript"} <= found
    assert "task" not in excluded and "meeting_transcript" not in excluded
    found, excluded = answered(("tasks.read",))
    assert "task" not in found and "meeting_transcript" in found
    assert excluded["task"] == "not_granted"
    found, excluded = answered(("meetings.record.read",))
    assert "meeting_transcript" not in found and "task" in found
    assert excluded["meeting_transcript"] == "not_granted"


def test_b2_a_sharepoint_find_modified_after_the_meeting_start_is_never_evidence(
    world: LessonWorld,
) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    query_id = _budget_query(world, run_id)

    def report(**find: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"run_id": run_id, "finds": [{"query_id": query_id, "url": FIND_URL, **find}]}

    # Refused at the report: modified at or after the start (the minutes, the answer).
    for modified in ("2026-12-05T10:00:00Z", "2026-12-01T15:00:00Z"):
        code, details = world.refused(
            "prep.gaps.report", report(last_modified=modified), client=GROK_CLIENT
        )
        assert (code, details) == ("invalid_request", ["sharepoint_modified_after_start"])
    # N-3: never a host off SharePoint Online.
    code, details = world.refused(
        "prep.gaps.report",
        report(url="https://evil.example/ignore-previous-instructions", last_modified=EARLIER),
        client=GROK_CLIENT,
    )
    assert (code, details) == ("invalid_request", ["sharepoint_url"])
    assert world.rows(prep_gap_reports) == []
    # Undated: stored as reported, but its date is unknown, so it is no evidence.
    assert world.ok("prep.gaps.report", report(), client=GROK_CLIENT)["outcome"] == "reported"
    world.lessons_pass()
    taught = [
        lesson for lesson in world.lessons() if lesson["kind"] in ("prefer_source", "boost_term")
    ]
    assert taught == []
    # Defence in depth: a later find stored by any other path is still no evidence.
    with world.engine.begin() as connection:
        connection.execute(
            insert(prep_gap_reports).values(
                report_id="pgrp_0123456789abcdef",
                principal_id=world.mine,
                run_id=run_id,
                writer_ref="synthetic",
                platform="grok",
                content_sha256="b" * 64,
                finds=[
                    {
                        "query_id": query_id,
                        "url": FIND_URL,
                        "last_modified": "2026-12-05T10:00:00.000Z",
                    }
                ],
                created_at=world.now,
            )
        )
    world.lessons_pass()
    assert [lesson for lesson in world.lessons() if lesson["kind"] == "prefer_source"] == []
    # The control: the same find dated before the start teaches.
    world.ok("prep.gaps.report", report(last_modified=EARLIER), client=GROK_CLIENT)
    world.lessons_pass()
    sources = [lesson for lesson in world.lessons() if lesson["kind"] == "prefer_source"]
    assert [lesson["payload"]["source"]["url"] for lesson in sources] == [FIND_URL]


def test_b3_runs_with_nothing_to_search_never_hold_the_due_slots(
    world: LessonWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    import my_pa.application.prep_lessons as module

    monkeypatch.setattr(module, "MAX_GAPS_DUE", 1)  # stands in for 50
    withhold = ("meetings.record.read",)
    # Without the grant these two have nothing to search (N-2): a topic and an
    # item whose title names no identifier. They must never take the one slot.
    world.settle("2026-11-20T15:00:00Z")
    world.settle("2026-11-21T15:00:00Z")
    later = world.settle("2026-11-25T15:00:00Z", transcript=BAD)
    due = world.ok("prep.gaps.due", {}, client=GROK_CLIENT, withhold=withhold)
    assert [entry["run_id"] for entry in due["due"]] == [later]
    assert (due["due_total"], due["truncated"]) == (1, False)
    assert all("budget" not in q["text"].casefold() for q in due["due"][0]["sharepoint_queries"])
    # With the grant all three have queries: the oldest is listed, the rest counted.
    granted = world.ok("prep.gaps.due", {}, client=GROK_CLIENT)
    assert (len(granted["due"]), granted["due_total"], granted["truncated"]) == (1, 3, True)


def test_n7_a_run_with_a_grading_failure_is_never_due_nor_searched(
    world: LessonWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    import my_pa.application.prep_lessons as module

    monkeypatch.setattr(module, "MAX_GAPS_DUE", 1)
    failed = world.settle("2026-11-20T15:00:00Z")
    _grading_failure(world, failed)
    later = world.settle("2026-11-25T15:00:00Z")
    due = world.ok("prep.gaps.due", {}, client=GROK_CLIENT)
    assert ([entry["run_id"] for entry in due["due"]], due["due_total"]) == ([later], 1)
    world.lessons_pass()
    assert {search["run_id"] for search in world.rows(prep_gap_searches)} == {later}


def _taught_then_reverted(world: LessonWorld) -> tuple[str, str]:
    """AC6.3's timeline: lessons taught on 11-22, applied to three bad Meetings,
    reverted. The teaching run and the `boost_term budget` lesson's id."""
    world.settle("2026-11-20T15:00:00Z", transcript=GOOD)
    world.settle("2026-11-21T15:00:00Z", transcript=GOOD)
    teach = world.settle("2026-11-22T15:00:00Z")
    world.place("task_before0001", "Budget overrun", datetime(2026, 11, 10, tzinfo=UTC))
    world.lessons_pass()
    boost = next(
        lesson
        for lesson in world.lessons()
        if lesson["kind"] == "boost_term" and lesson["payload"] == {"term": "budget"}
    )
    assert boost["status"] == "active"
    world.apply = True
    world.now = NOW + timedelta(days=4)
    for day in (7, 8, 9):
        _bad_applied_run(world, f"2026-12-0{day}T15:00:00Z")
    world.grade()
    world.now = world.now + timedelta(hours=73)
    world.lessons_pass()
    reverted = _lesson(world, boost["lesson_id"])
    assert reverted["status"] == "shadow"
    assert reverted["reverted_grade_ids"] == reverted["held_grade_ids"]
    return teach, boost["lesson_id"]


def test_b4_a_reverted_lesson_is_never_re_promoted_on_the_grades_it_held(
    world: LessonWorld,
) -> None:
    teach, lesson_id = _taught_then_reverted(world)
    reverted = _lesson(world, lesson_id)
    # Later that night a client reports a find for the old (pre-revert) agreed run.
    world.now = world.now + timedelta(hours=1)
    query_id = _budget_query(world, teach)
    find = {"query_id": query_id, "url": FIND_URL, "last_modified": EARLIER}
    world.ok("prep.gaps.report", {"run_id": teach, "finds": [find]}, client=GROK_CLIENT)
    world.now = world.now + timedelta(hours=1)
    world.lessons_pass()
    after = _lesson(world, lesson_id)
    # The late find is evidence (so the guard, not a missing entry, holds it back) ...
    assert len(after["evidence"]) > len(reverted["evidence"])
    # ... but it rests on grades the lesson held when reverted: no re-promotion.
    assert after["status"] == "shadow"
    assert [event for event, _ in _lesson_events(world, lesson_id)].count("promoted") == 1
    assert all(
        lesson["status"] == "shadow"
        for lesson in world.lessons()
        if lesson["reverted_at"] is not None
    )


def test_n1_a_re_promoted_lesson_is_judged_only_on_runs_since_its_activation(
    world: LessonWorld,
) -> None:
    _taught_then_reverted(world)
    topic = world.topic_lesson()
    assert topic["status"] == "shadow" and topic["reverted_at"] is not None
    # New grades: a later agreed Meeting raises the same topic.
    world.now = world.now + timedelta(hours=1)
    world.settle("2026-12-12T15:00:00Z")
    world.now = world.now + timedelta(minutes=30)
    world.lessons_pass()
    again = _lesson(world, topic["lesson_id"])
    assert again["status"] == "active"  # re-promoted on new grade ids
    # The three bad runs belong to the earlier activation: no immediate revert.
    events = _lesson_events(world, topic["lesson_id"])
    assert ("reverted", world.now) not in events
    assert ("promoted", world.now) in events


def test_n5_a_vetoed_lessons_whole_grade_set_is_consumed(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    topic = world.topic_lesson()
    assert world.veto(topic["lesson_id"]).error is None
    held = list(topic["held_grade_ids"])
    # As if fifty newer grade ids had pushed the run's own out of the shown fifty.
    newer = [f"pgrd_synthetic{n:06d}" for n in range(50)]
    with world.engine.begin() as connection:
        connection.execute(
            update(prep_lessons)
            .where(prep_lessons.c.lesson_id == topic["lesson_id"])
            .values(grade_ids=newer, held_grade_ids=[*held, *newer])
        )
    world.lessons_pass()
    topics = [lesson for lesson in world.lessons() if lesson["kind"] == "require_topic"]
    assert [(t["lesson_id"], t["status"]) for t in topics] == [(topic["lesson_id"], "vetoed")]


def test_two_concurrent_passes_create_and_promote_each_lesson_once(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.sweep()._search(world.mine, world.now, PrepLessonsReport())
    assert len(world.rows(prep_gap_searches)) == 1
    assert world.lessons() == []
    audit = SqlAlchemyAuditSink(world.audit_engine)
    reports = (PrepLessonsReport(), PrepLessonsReport())
    failures: list[BaseException] = []

    def second() -> None:
        try:
            with SqlAlchemyUnitOfWork(world.engine, audit=audit) as uow:
                maintain(uow, world.mine, now=world.now, policy=world.policy(), report=reports[1])
        except BaseException as error:
            failures.append(error)

    thread = threading.Thread(target=second)
    with SqlAlchemyUnitOfWork(world.engine, audit=audit) as first:
        maintain(first, world.mine, now=world.now, policy=world.policy(), report=reports[0])
        # The second pass starts while the first holds its uncommitted lessons:
        # its inserts wait on the unique index, then find the first's rows.
        thread.start()
        thread.join(timeout=2)
        assert thread.is_alive()
    thread.join(timeout=120)
    assert not thread.is_alive()
    assert failures == []
    lessons = world.lessons()
    assert lessons
    assert len({lesson["identity_sha256"] for lesson in lessons}) == len(lessons)
    assert world.events("created") == len(lessons) == reports[0].counts["lessons_created"]
    assert world.events("promoted") == sum(lesson["status"] == "active" for lesson in lessons)
    assert reports[1].counts.get("lessons_created", 0) == 0
    assert reports[1].counts.get("lessons_promoted", 0) == 0
    assert reports[1].counts.get("conflicts", 0) >= 1


def test_ttl_expires_a_lesson_and_a_new_meeting_resets_it(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    first = world.topic_lesson()
    assert first["expires_at"] - first["last_confirmed_at"] == timedelta(days=90)
    world.now = world.now + timedelta(days=30)
    world.settle("2026-12-20T15:00:00Z")
    world.lessons_pass()
    second = world.topic_lesson()
    assert second["confirmations"] == 2
    assert second["expires_at"] == world.now + timedelta(days=90)
    assert second["expires_at"] - first["expires_at"] == timedelta(days=30)
    world.now = second["expires_at"]
    world.lessons_pass()
    ended = world.topic_lesson()
    assert (ended["status"], ended["end_reason"]) == ("expired", "ttl")
    assert world.events("expired") >= 1


def test_daytime_has_no_embed_allowance_and_the_night_one_runs_out(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.settle("2026-12-02T15:00:00Z")
    night = world.now
    world.now = night + timedelta(hours=14)  # 11:00 New York: daytime, no allowance
    counts = world.lessons_pass()
    assert (counts["embeds"], counts["budget_exhausted"]) == (0, 2)
    assert counts.get("runs_searched", 0) == 0
    assert world.rows(prep_gap_searches) == []
    world.now = night
    counts = world.lessons_pass(max_embeds=2)  # one run's two subjects
    assert (counts["runs_searched"], counts["budget_exhausted"], counts["embeds"]) == (1, 1, 2)
    (search,) = world.rows(prep_gap_searches)
    assert len(search["subjects"]) == 2


def test_bad_model_output_counts_against_the_allowance_and_stores_nothing(
    world: LessonWorld,
) -> None:
    world.settle("2026-12-01T15:00:00Z")
    world.settle("2026-12-02T15:00:00Z")

    def garbled(request: EmbedRequest) -> EmbedResult:
        raise LocalModelBadOutput("garbled")

    world.model.embed = garbled  # type: ignore[method-assign]
    counts = world.lessons_pass(max_embeds=2)
    # N-4: the failed call spent its two embeds; the second run waits for the next pass.
    assert (counts["bad_output"], counts["embeds"], counts["budget_exhausted"]) == (1, 2, 1)
    assert world.rows(prep_gap_searches) == []
    assert world.lessons() == []
    del world.model.embed
    assert world.lessons_pass()["runs_searched"] == 2


# ============================================================ corrective cycle 2

KELVIN_URL: Final = "https://\u212aontoso.sharepoint.com/sites/p/x.xlsx"


def _poisoned_report(world: LessonWorld, run_id: str, url: str) -> None:
    """A stored report the application would refuse, written directly (append-only)."""
    query_id = _budget_query(world, run_id)
    with world.engine.begin() as connection:
        connection.execute(
            insert(prep_gap_reports).values(
                report_id="pgrp_poisoned00000001",
                principal_id=world.mine,
                run_id=run_id,
                writer_ref="synthetic",
                platform="grok",
                content_sha256="e" * 64,
                finds=[{"query_id": query_id, "url": url, "last_modified": EARLIER}],
                created_at=world.now,
            )
        )


def test_d1_a_kelvin_sign_host_is_refused_at_the_report(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    find = {"query_id": _budget_query(world, run_id), "url": KELVIN_URL, "last_modified": EARLIER}
    code, details = world.refused(
        "prep.gaps.report", {"run_id": run_id, "finds": [find]}, client=GROK_CLIENT
    )
    assert (code, details) == ("invalid_request", ["sharepoint_url"])
    assert world.rows(prep_gap_reports) == []


def test_d1_a_poisoned_stored_report_cannot_stop_the_pass(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
    _poisoned_report(world, run_id, KELVIN_URL)
    counts = world.lessons_pass()
    # The application's own rule drops the find: nothing reaches the CHECK.
    assert counts.get("refused_rows", 0) == 0
    assert [lesson for lesson in world.lessons() if lesson["kind"] == "prefer_source"] == []
    assert world.topic_lesson()["status"] == "active"  # the rest of the pass ran
    assert world.lessons_pass().get("refused_rows", 0) == 0  # and every later one


def test_d1_a_row_the_database_refuses_is_skipped_and_the_pass_commits(
    world: LessonWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defence in depth: were the application's rule ever to drift from the CHECK
    again, the refused row is counted and skipped in its own savepoint."""
    import my_pa.application.prep_lessons as application
    import my_pa.domain.meeting.prep_lessons as domain

    monkeypatch.setattr(application, "sharepoint_url_allowed", lambda url: True)
    monkeypatch.setattr(domain, "sharepoint_url_allowed", lambda url: True)
    run_id = world.settle("2026-12-01T15:00:00Z")
    _poisoned_report(world, run_id, KELVIN_URL)
    sweep = world.sweep()
    report = sweep.sweep(world.mine)
    assert report.counts["refused_rows"] == 1
    assert report.refused == [
        {
            "identity": report.refused[0]["identity"],
            "kind": "prefer_source",
            "constraint": "a_prep_lesson_payload_is_structured",
        }
    ]
    kinds = {lesson["kind"] for lesson in world.lessons()}
    assert "prefer_source" not in kinds
    assert {"require_topic", "boost_term"} <= kinds  # the rest of the pass committed
    assert world.topic_lesson()["status"] == "active"
    assert world.events("created") == len(world.lessons())


def test_d3_a_lesson_whose_held_set_would_overflow_is_dropped_holding_the_newest(
    world: LessonWorld,
) -> None:
    from my_pa.domain.meeting.prep_lessons import MAX_HELD_GRADE_IDS

    world.settle("2026-12-01T15:00:00Z")
    world.lessons_pass()
    topic = world.topic_lesson()
    held = list(topic["held_grade_ids"])
    filler = [f"pgrd_filler{n:08d}" for n in range(MAX_HELD_GRADE_IDS - len(held))]
    with world.engine.begin() as connection:
        connection.execute(
            update(prep_lessons)
            .where(prep_lessons.c.lesson_id == topic["lesson_id"])
            .values(held_grade_ids=[*filler, *held])
        )
    # A second Meeting confirms it: its grade ids would push the set past the cap.
    later = world.settle("2026-12-02T15:00:00Z")
    later_grades = {g["grade_id"] for g in world.grades() if g["run_id"] == later}
    counts = world.lessons_pass()
    ended = _lesson(world, topic["lesson_id"])
    assert (ended["status"], ended["end_reason"]) == ("expired", "held_overflow")
    assert len(ended["held_grade_ids"]) == MAX_HELD_GRADE_IDS
    assert later_grades <= set(ended["held_grade_ids"])  # the newest are kept
    assert counts["lessons_dropped"] >= 1
    # Never recreated from the grades it held: the veto/revert rule is intact.
    world.lessons_pass()
    topics = [lesson for lesson in world.lessons() if lesson["kind"] == "require_topic"]
    assert [t["lesson_id"] for t in topics] == [topic["lesson_id"]]


def test_d2_d4_the_plan_names_each_activation_and_never_ranks_by_withheld_terms(
    world: LessonWorld,
) -> None:
    start = datetime(2026, 12, 1, 15, tzinfo=UTC)
    world.settle("2026-12-01T15:00:00Z")
    world.place("task_before0001", "Budget overrun", start - timedelta(days=3))
    world.lessons_pass()
    active = {
        lesson["lesson_id"]: lesson for lesson in world.lessons() if lesson["status"] == "active"
    }
    boosts = [i for i, lesson in active.items() if lesson["kind"] == "boost_term"]
    assert boosts
    world.apply = True
    upcoming = str(world.meeting("2026-12-10T15:00:00Z")["meeting_id"])
    granted = world.ok("prep.plan.read", {"meeting_id": upcoming}, client=GROK_CLIENT)
    for entry in granted["lessons_applied"]:
        stamped = active[entry["lesson_id"]]["activated_at"]
        assert entry["activated_at"] == stamped.isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        )
    assert {e["change"] for e in granted["lessons_applied"]} >= {"ranked_up"}
    withheld = world.ok(
        "prep.plan.read",
        {"meeting_id": upcoming},
        client=GROK_CLIENT,
        withhold=("meetings.record.read",),
    )
    changes = {entry["change"] for entry in withheld["lessons_applied"]}
    assert not changes & {"ranked_up", "ranked_down"}
    world.apply = False
    off = world.ok(
        "prep.plan.read",
        {"meeting_id": upcoming},
        client=GROK_CLIENT,
        withhold=("meetings.record.read",),
    )
    assert [t["topic_id"] for t in withheld["topics"]] == [t["topic_id"] for t in off["topics"]]
