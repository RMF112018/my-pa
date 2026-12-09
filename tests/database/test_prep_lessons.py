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
from my_pa.contracts.local_model import EmbedRequest, EmbedResult, LocalModelUnavailable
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
FIND_URL: Final = "https://example.invalid/sites/p/Budget-Overrun.xlsx"


@dataclass
class LessonWorld(GradeWorld):
    apply: bool = False

    def service(self, *, composed: bool = True) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.audit_engine)
        store = FilesystemFileWorkspaceStore(self.root)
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

    def lessons_pass(self, **policy: Any) -> dict[str, int]:  # noqa: ANN401
        audit = SqlAlchemyAuditSink(self.audit_engine)
        sweep = PrepLessonsSweep(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            model=self.model,
            index=index_reader(self.engine),
            policy=self.policy(**policy),
            budget=PrepLessonsBudget(
                max_embeds=20,
                daytime_max_embeds=0,
                max_seconds=600.0,
                window=(time(20), time(6)),
                zone=ZoneInfo("America/New_York"),
            ),
            clock=lambda: self.now,
        )
        return sweep.sweep(self.mine).counts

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

    def place(self, source_id: str, text: str, item_time: datetime) -> None:
        """One indexed Task chunk whose vector is `text`'s, dated `item_time`."""
        with self.engine.begin() as connection:
            SqlChunkRepository(connection).replace_source(
                self.mine,
                SourceDocument(
                    kind=SemanticSourceKind.TASK,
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


def test_a_run_with_a_grading_failure_yields_no_lesson_evidence(world: LessonWorld) -> None:
    run_id = world.settle("2026-12-01T15:00:00Z")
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
        "finds": [{"query_id": query["query_id"], "url": FIND_URL, "title": "Synthetic sheet"}],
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
    for query in due["due"][0]["sharepoint_queries"]:
        assert "Budget overrun" not in query["text"]  # terms only, never the topic text
    searched = world.ok(
        "prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT, withhold=withhold
    )
    assert all(subject["text"] is None for subject in searched["subjects"])
    listed = world.ok("prep.lessons.list", {}, client=GROK_CLIENT, withhold=withhold)
    spans = [e for lesson in listed["lessons"] for e in lesson["evidence"] if e["kind"] == "span"]
    assert spans and all(entry["quote"] is None for entry in spans)
    granted = world.ok("prep.lessons.list", {}, client=GROK_CLIENT)
    quoted = [e for lesson in granted["lessons"] for e in lesson["evidence"] if e["kind"] == "span"]
    assert any(entry["quote"] for entry in quoted)
    searched = world.ok("prep.gaps.search", {"run_id": run_id}, client=GROK_CLIENT)
    assert any(subject["text"] for subject in searched["subjects"])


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


def test_the_cap_drops_the_weakest_with_its_reason(world: LessonWorld) -> None:
    world.settle("2026-12-01T15:00:00Z", transcript=BAD)
    counts = world.lessons_pass(cap=1)
    live = [lesson for lesson in world.lessons() if lesson["status"] in ("shadow", "active")]
    assert len(live) == 1
    dropped = [lesson for lesson in world.lessons() if lesson["end_reason"] == "cap_overflow"]
    assert dropped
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
